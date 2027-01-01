{ pkgs }:

pkgs.writeShellScriptBin "audio-backup-retention" ''
  exec ${pkgs.python3}/bin/python3 ${./audio-backup-retention.py} "$@"
''
