{ pkgs, sops-nix, ... }:
{
  # Use sops-nix's pre-built binary (cached at cache.thalheim.io) instead of
  # letting the module compile against our top-level unstable nixpkgs.
  sops.package = sops-nix.packages.${pkgs.stdenv.hostPlatform.system}.sops-install-secrets;
  sops.validationPackage = sops-nix.packages.${pkgs.stdenv.hostPlatform.system}.sops-install-secrets;

  sops.age.keyFile = "/etc/age/keys.txt";
  sops.defaultSopsFile = ../secrets.yaml;
  sops.secrets."ehpc-public-key" = { };
  sops.secrets."server-ip" = { };
  sops.secrets."kawaii" = { };
  sops.secrets."tailscale-client-id" = { };
  sops.secrets."tailscale-client-secret" = { };
  sops.secrets."ipv4-address" = { };
  sops.secrets."ipv6-address" = { };
  sops.secrets."ipv4-gateway" = { };
  sops.secrets."ipv6-gateway" = { };
  sops.secrets."ngf-root-ca-base64-crt" = { };
  sops.secrets."ngf-root-ca-base64.key" = { };
  sops.secrets."telegram-bot-token" = { };
  sops.secrets."telegram-chat-id" = { };
  sops.secrets."gandi-domain-pat" = { };
  sops.secrets."modal-token-id" = { };
  sops.secrets."modal-token-secret" = { };
  sops.secrets."openrouter-api-key" = { };
  sops.secrets."audio-auth-otp-secret" = { };
  sops.secrets."audio-auth-invite-secret" = { };
  sops.secrets."audio-youtube-cookies-base64" = {
    sopsFile = ./audio-youtube-session.enc.yaml;
  };
}
