#!/usr/bin/env python3
"""Plan or apply retention of the two newest complete release backups."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys

KEEP = 2
BACKUP_NAME = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{16}\Z")
DATABASES = ("jobs.db", "cache-catalog.sqlite")
FILES = frozenset(("receipt.json", "data.tar", *(name + ".snapshot" for name in DATABASES)))
AUXILIARY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:json|ya?ml|stderr|snapshot(?:\.partial)?(?:-(?:shm|wal))?)\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
FLAGS = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
DIR_FLAGS = FLAGS | os.O_DIRECTORY


@dataclass(frozen=True)
class FileMetadata:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Backup:
    name: str
    created_at: datetime
    identity: tuple
    files: tuple
    declared: tuple


def identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def open_root(path):
    # Walk every component without following symlinks, including intermediate ones.
    absolute = os.path.abspath(path)
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in absolute.split("/"):
            if not part:
                continue
            next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_file(directory, name, maximum=None):
    fd = os.open(name, FLAGS | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"{name} is not a regular file")
        if maximum is not None and before.st_size > maximum:
            raise ValueError(f"{name} is too large")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            if maximum is not None and sum(map(len, chunks)) > maximum:
                raise ValueError(f"{name} is too large")
        if identity(before) != identity(os.fstat(fd)):
            raise ValueError(f"{name} changed while reading")
        return b"".join(chunks), identity(before)
    finally:
        os.close(fd)


def declaration(name, value):
    if not isinstance(value, dict):
        raise ValueError("invalid file declaration")
    size, digest = value.get("bytes"), value.get("sha256")
    if type(size) is not int or size < 0 or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("invalid file size or checksum")
    return FileMetadata(name, size, digest)


def inspect_backup(root, name):
    if not BACKUP_NAME.fullmatch(name):
        raise ValueError("unrecognized name")
    directory = os.open(name, DIR_FLAGS, dir_fd=root)
    try:
        before = identity(os.fstat(directory))
        entries = set(os.listdir(directory))
        if "archive-relocation.json" in entries or "archive-relocation-complete.json" in entries:
            raise ValueError("relocated/nonresident backup")
        if not FILES <= entries or any(not AUXILIARY.fullmatch(entry) for entry in entries - FILES):
            raise ValueError("missing or unrecognized files")
        raw, receipt_identity = read_file(directory, "receipt.json", 1024 * 1024)
        receipt = json.loads(raw)
        if not isinstance(receipt, dict) or not isinstance(receipt.get("target_release"), str) or not receipt["target_release"]:
            raise ValueError("invalid receipt")
        if not isinstance(receipt.get("created_at"), str):
            raise ValueError("invalid timestamp")
        created = datetime.fromisoformat(receipt["created_at"].replace("Z", "+00:00"))
        if created.tzinfo is None:
            raise ValueError("timestamp has no timezone")
        created = created.astimezone(timezone.utc)
        snapshots = receipt["sqlite_snapshots"]
        if not isinstance(snapshots, dict) or set(snapshots) != set(DATABASES):
            raise ValueError("invalid snapshot names")
        if "archive" in receipt:
            archive = declaration("data.tar", receipt["archive"])
            if (not isinstance(receipt.get("archive_verification"), dict)
                    or type(receipt["archive_verification"].get("verified_entries")) is not int
                    or type(receipt.get("source_entries")) is not int
                    or receipt["source_entries"] < 0
                    or receipt["archive_verification"]["verified_entries"] != receipt["source_entries"]):
                raise ValueError("incomplete legacy receipt")
        else:
            archive = declaration("data.tar", {"sha256": receipt["archive_sha256"], "bytes": receipt["archive_bytes"]})
            if type(receipt.get("non_database_entries")) is not int or receipt["non_database_entries"] < 0:
                raise ValueError("incomplete receipt")
        declared = (archive,) + tuple(declaration(db + ".snapshot", snapshots[db]) for db in DATABASES)
        files = [("receipt.json", receipt_identity)]
        for filename in sorted(entries - {"receipt.json"}):
            st = os.stat(filename, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{filename} is not a regular file")
            files.append((filename, identity(st)))
        if before != identity(os.fstat(directory)):
            raise ValueError("directory changed during inspection")
        return Backup(name, created, before, tuple(files), declared)
    finally:
        os.close(directory)


def unchanged(root, backup):
    directory = os.open(backup.name, DIR_FLAGS, dir_fd=root)
    try:
        if identity(os.fstat(directory)) != backup.identity or set(os.listdir(directory)) != {name for name, _ in backup.files}:
            raise ValueError(f"{backup.name} changed")
        for name, expected in backup.files:
            if identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != expected:
                raise ValueError(f"{backup.name}/{name} changed")
    finally:
        os.close(directory)


def validate(root, backup):
    directory = os.open(backup.name, DIR_FLAGS, dir_fd=root)
    try:
        if identity(os.fstat(directory)) != backup.identity:
            raise ValueError(f"{backup.name} changed")
        expected = dict(backup.files)
        for item in backup.declared:
            fd = os.open(item.name, FLAGS | os.O_NONBLOCK, dir_fd=directory)
            try:
                before = identity(os.fstat(fd))
                if before != expected[item.name] or before[3] != item.size:
                    raise ValueError(f"{backup.name}/{item.name}: size or identity mismatch")
                digest = hashlib.sha256()
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                if digest.hexdigest() != item.sha256:
                    raise ValueError(f"{backup.name}/{item.name}: checksum mismatch")
                if item.name.endswith(".snapshot"):
                    db = sqlite3.connect(f"file:/proc/self/fd/{fd}?mode=ro&immutable=1", uri=True)
                    try:
                        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                            raise ValueError(f"{backup.name}/{item.name}: SQLite quick_check failed")
                    finally:
                        db.close()
                if identity(os.fstat(fd)) != before:
                    raise ValueError(f"{backup.name}/{item.name} changed during validation")
            finally:
                os.close(fd)
    finally:
        os.close(directory)
    unchanged(root, backup)


def remove_backup(root, backup):
    unchanged(root, backup)
    directory = os.open(backup.name, DIR_FLAGS, dir_fd=root)
    try:
        if identity(os.fstat(directory)) != backup.identity:
            raise ValueError(f"{backup.name} changed")
        for name, expected in backup.files:
            if identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != expected:
                raise ValueError(f"{backup.name}/{name} changed")
            os.unlink(name, dir_fd=directory)
        # Never remove a substituted child directory.
        current = os.stat(backup.name, dir_fd=root, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != backup.identity[:2]:
            raise ValueError(f"{backup.name} changed")
        os.rmdir(backup.name, dir_fd=root)
    finally:
        os.close(directory)


def run(path, apply):
    try:
        root = open_root(path)
    except FileNotFoundError:
        return {"mode": "applied" if apply else "plan", "keep": [], "remove": [], "skipped": []}
    try:
        root_stat = os.fstat(root)
        if root_stat.st_uid != os.geteuid() or root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError("backup root must be owned by the current user and not group/other-writable")
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        candidates, skipped = [], []
        for name in sorted(os.listdir(root)):
            try:
                candidates.append(inspect_backup(root, name))
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, OverflowError) as error:
                skipped.append({"name": name, "reason": str(error)})
        candidates.sort(key=lambda backup: (backup.created_at, backup.name), reverse=True)
        keep, remove = candidates[:KEEP], candidates[KEEP:]
        result = {"mode": "applied" if apply else "plan", "keep": [b.name for b in keep],
                  "remove": [b.name for b in remove], "skipped": skipped}
        if remove:
            for backup in keep:
                validate(root, backup)
            # Recheck the entire snapshot before the first removal, including receipts.
            for backup in candidates:
                unchanged(root, backup)
            if apply:
                for backup in remove:
                    for keeper in keep:
                        unchanged(root, keeper)
                    remove_backup(root, backup)
        return result
    finally:
        os.close(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.directory, args.apply)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(json.dumps({"mode": "applied" if args.apply else "plan", "error": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
