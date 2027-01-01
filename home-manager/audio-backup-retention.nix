{ pkgs, ... }:

let
  retention = import ./audio-backup-retention-package.nix { inherit pkgs; };
in
{
  home.packages = [ retention ];

  xdg.configFile."systemd/user/audio-backup-retention.service".force = true;
  xdg.configFile."systemd/user/audio-backup-retention.timer".force = true;
  xdg.configFile."systemd/user/timers.target.wants/audio-backup-retention.timer".force = true;

  systemd.user.services.audio-backup-retention = {
    Unit.Description = "Trim old audio release recovery backups";
    Service = {
      Type = "oneshot";
      ExecStart = "${retention}/bin/audio-backup-retention --directory %h/.local/state/audio-reviewed-release-backups --apply";
      Nice = 19;
      IOSchedulingClass = "idle";
      UMask = "0077";
    };
  };

  systemd.user.timers.audio-backup-retention = {
    Unit.Description = "Trim old audio release recovery backups hourly";
    Timer = {
      OnCalendar = "hourly";
      Persistent = true;
    };
    Install.WantedBy = [ "timers.target" ];
  };
}
