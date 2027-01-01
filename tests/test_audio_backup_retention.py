"""Recovery backup retention protects resident and nonresident data."""
from contextlib import closing
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "home-manager/audio-backup-retention.py"
SPEC = importlib.util.spec_from_file_location("audio_backup_retention", SCRIPT)
retention = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = retention
SPEC.loader.exec_module(retention)


def metadata(path):
    data = path.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "backups"
        self.root.mkdir()

    def backup(self, number, legacy=False):
        name = f"202611{number:02d}T120000Z-{number:016x}"
        directory = self.root / name
        directory.mkdir()
        with tarfile.open(directory / "data.tar", "w") as archive:
            data = b"backup data"
            entry = tarfile.TarInfo("data/file")
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
        snapshots = {}
        for db_name in retention.DATABASES:
            path = directory / (db_name + ".snapshot")
            with closing(sqlite3.connect(path)) as db:
                db.execute("create table data (value text)")
                db.execute("insert into data values ('backup')")
                db.commit()
            snapshots[db_name] = metadata(path)
        archive = metadata(directory / "data.tar")
        receipt = {"target_release": "release", "created_at": f"2026-11-{number:02d}T12:00:00Z",
                   "sqlite_snapshots": snapshots}
        if legacy:
            receipt.update(archive=archive, source_entries=1, archive_verification={"verified_entries": 1})
        else:
            receipt.update(archive_sha256=archive["sha256"], archive_bytes=archive["bytes"], non_database_entries=1)
        (directory / "receipt.json").write_text(json.dumps(receipt))
        return directory

    def cli(self, *args):
        process = subprocess.run([sys.executable, str(SCRIPT), "--directory", str(self.root), *args],
                                 capture_output=True, text=True, check=False)
        self.assertEqual(process.stderr, "")
        return process.returncode, json.loads(process.stdout)

    def test_plan_and_apply_keep_newest_resident_and_preserve_unknowns(self):
        old = self.backup(1, legacy=True)
        middle = self.backup(2)
        newest = self.backup(3, legacy=True)
        incomplete = self.root / "20261104T120000Z-0000000000000004"
        incomplete.mkdir()
        (incomplete / "receipt.json").write_text("{}")
        relocated = self.backup(5)
        (relocated / "data.tar").unlink()
        (relocated / "archive-relocation.json").write_text('{"destination": "/do/not/follow"}')
        unknown = self.root / "notes"
        unknown.write_text("keep")
        code, plan = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(plan["keep"], [newest.name, middle.name])
        self.assertEqual(plan["remove"], [old.name])
        self.assertTrue(old.exists())
        skipped = {entry["name"]: entry["reason"] for entry in plan["skipped"]}
        self.assertEqual(set(skipped), {incomplete.name, relocated.name, unknown.name})
        self.assertIn("relocated/nonresident", skipped[relocated.name])
        code, applied = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(applied["mode"], "applied")
        self.assertFalse(old.exists())
        for path in (middle, newest, incomplete, relocated, unknown):
            self.assertTrue(path.exists())

    def test_real_resident_auxiliaries_and_unrecognized_artifacts(self):
        old, middle, newest = [self.backup(i, legacy=(i == 1)) for i in range(1, 4)]
        names = (
            "archive-verification.stderr", "archive.stderr", "cache-catalog.sqlite.stderr",
            "deployment-before.json", "gitops-deployment-before.yaml", "inventory-after.stderr",
            "inventory-before.stderr", "jobs.db.snapshot.partial-shm", "jobs.db.snapshot.partial-wal",
            "jobs.db.stderr", "source-inventory-after.json", "source-inventory-before.json",
            "proof.json", "other.db.snapshot",
        )
        for directory in (old, middle, newest):
            for name in names:
                (directory / name).write_text("auxiliary")
        unknown = self.backup(4)
        (unknown / "unrecognized.bin").write_text("preserve")
        subdir = self.backup(5)
        (subdir / "proof.json").mkdir()
        linked = self.backup(6)
        (linked / "proof.json").symlink_to(old / "proof.json")
        code, result = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(result["remove"], [old.name])
        self.assertEqual(result["keep"], [newest.name, middle.name])
        self.assertFalse(old.exists())
        self.assertTrue(all(path.exists() for path in (middle, newest, unknown, subdir, linked)))
        self.assertEqual({item["name"] for item in result["skipped"]},
                         {unknown.name, subdir.name, linked.name})

    def test_changed_auxiliary_aborts_before_any_delete(self):
        backups = [self.backup(i) for i in range(1, 4)]
        auxiliary = backups[0] / "deployment-before.json"
        auxiliary.write_text("initial")
        original = retention.validate
        def change_auxiliary(root, backup):
            original(root, backup)
            auxiliary.write_text("changed")
        with mock.patch.object(retention, "validate", side_effect=change_auxiliary):
            with self.assertRaises(ValueError):
                retention.run(str(self.root), True)
        self.assertTrue(all(path.exists() for path in backups))

    def test_each_keeper_corruption_prevents_all_removals(self):
        for bad, filename in ((3, "data.tar"), (4, "jobs.db.snapshot")):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                backups = [self.backup(i, legacy=(i % 2 == 0)) for i in range(1, 5)]
                path = backups[bad - 1] / filename
                data = bytearray(path.read_bytes())
                data[0] ^= 1
                path.write_bytes(data)
                code, result = self.cli("--apply")
                self.assertNotEqual(code, 0)
                self.assertIn("checksum mismatch", result["error"])
                self.assertTrue(all(path.exists() for path in backups))

    def test_invalid_sqlite_with_matching_checksum_blocks_deletion(self):
        old, middle, newest = [self.backup(i) for i in range(1, 4)]
        snapshot = newest / "jobs.db.snapshot"
        snapshot.write_bytes(b"not a sqlite database")
        receipt_path = newest / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["sqlite_snapshots"]["jobs.db"] = metadata(snapshot)
        receipt_path.write_text(json.dumps(receipt))
        code, result = self.cli("--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("error", result)
        self.assertTrue(all(path.exists() for path in (old, middle, newest)))

    def test_symlinks_and_traversal_are_never_followed_or_removed(self):
        old, middle, newest = [self.backup(i) for i in range(1, 4)]
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        marker = outside / "marker"
        marker.write_text("protected")
        link = self.root / "20261104T120000Z-0000000000000004"
        link.symlink_to(outside, target_is_directory=True)
        unsafe = self.backup(5)
        receipt_path = unsafe / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["sqlite_snapshots"]["../../outside/marker"] = receipt["sqlite_snapshots"].pop("jobs.db")
        receipt_path.write_text(json.dumps(receipt))
        symlink_file = self.backup(6)
        (symlink_file / "data.tar").unlink()
        (symlink_file / "data.tar").symlink_to(marker)
        code, result = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertFalse(old.exists())
        self.assertTrue(middle.exists() and newest.exists())
        self.assertEqual(marker.read_text(), "protected")
        self.assertTrue(link.is_symlink() and unsafe.exists() and symlink_file.exists())
        self.assertEqual({x["name"] for x in result["skipped"]}, {link.name, unsafe.name, symlink_file.name})
        root_link = Path(self.temp.name) / "root-link"
        root_link.symlink_to(self.root, target_is_directory=True)
        self.root = root_link
        code, result = self.cli("--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("error", result)
        self.assertEqual(marker.read_text(), "protected")

    def test_missing_root_is_empty_but_dangling_symlink_is_error(self):
        self.root = self.root / "not-created" / "backups"
        for args, mode in (((), "plan"), (("--apply",), "applied")):
            code, result = self.cli(*args)
            self.assertEqual(code, 0)
            self.assertEqual(result, {"mode": mode, "keep": [], "remove": [], "skipped": []})
        self.root = Path(self.temp.name) / "dangling"
        self.root.symlink_to(Path(self.temp.name) / "missing", target_is_directory=True)
        code, result = self.cli("--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("error", result)

    def test_unsafe_root_permissions_or_owner_prevent_all_deletions(self):
        backups = [self.backup(i) for i in range(1, 4)]
        for mode in (0o720, 0o702):
            with self.subTest(mode=mode):
                self.root.chmod(mode)
                code, result = self.cli("--apply")
                self.assertNotEqual(code, 0)
                self.assertIn("error", result)
                self.assertTrue(all(path.exists() for path in backups))
        self.root.chmod(0o700)
        with mock.patch.object(retention.os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(ValueError):
                retention.run(str(self.root), True)
        self.assertTrue(all(path.exists() for path in backups))

    def test_inconsistent_entry_counts_are_preserved_and_not_ranked(self):
        backups = [self.backup(i, legacy=(i in (3, 4))) for i in range(1, 6)]
        for directory, mutate in (
            (backups[2], lambda r: r["archive_verification"].update(verified_entries=0)),
            (backups[3], lambda r: r.update(source_entries=-1)),
            (backups[4], lambda r: r.update(non_database_entries=-1)),
        ):
            receipt_path = directory / "receipt.json"
            receipt = json.loads(receipt_path.read_text())
            mutate(receipt)
            receipt_path.write_text(json.dumps(receipt))
        code, result = self.cli("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(result["keep"], [backups[1].name, backups[0].name])
        self.assertEqual(result["remove"], [])
        self.assertEqual({x["name"] for x in result["skipped"]}, {p.name for p in backups[2:]})
        self.assertTrue(all(path.exists() for path in backups))

    def test_no_pruning_does_not_open_archives(self):
        self.backup(1)
        self.backup(2)
        original = retention.os.open
        def checked_open(path, *args, **kwargs):
            if path == "data.tar":
                raise AssertionError("archive opened on no-op")
            return original(path, *args, **kwargs)
        with mock.patch.object(retention.os, "open", side_effect=checked_open):
            result = retention.run(str(self.root), True)
        self.assertEqual(result["remove"], [])

    def test_lock_and_changed_candidate_block_deletion(self):
        backups = [self.backup(i) for i in range(1, 4)]
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, result = self.cli("--apply")
            self.assertNotEqual(code, 0)
            self.assertIn("error", result)
        finally:
            os.close(root_fd)
        original = retention.validate
        def change_old_after_validation(root, backup):
            original(root, backup)
            (backups[0] / "receipt.json").write_text("changed")
        with mock.patch.object(retention, "validate", side_effect=change_old_after_validation):
            with self.assertRaises(ValueError):
                retention.run(str(self.root), True)
        self.assertTrue(all(path.exists() for path in backups))


if __name__ == "__main__":
    unittest.main()
