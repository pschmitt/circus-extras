{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.circus-extras;
  adapter = cfg.autoscaler;
  webhook = cfg.githubWebhook;
  common = {
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
  };
  serviceConfig = {
    DynamicUser = true;
    NoNewPrivileges = true;
    ProtectHome = true;
    ProtectSystem = "strict";
    Restart = "on-failure";
  };
  credentials = lib.optional (cfg.apiKeyFile != null) "api:${cfg.apiKeyFile}";
  command =
    port: args:
    lib.escapeShellArgs (
      [
        (lib.getExe cfg.package)
        "--circus-url"
        cfg.circusUrl
        "--port"
        (toString port)
      ]
      ++ lib.optionals (cfg.apiKeyFile != null) [
        "--api-key-file"
        "%d/api"
      ]
      ++ args
    );
in
{
  options.services.circus-extras = {
    enable = lib.mkEnableOption "the standalone Circus dashboard";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      description = "The circus-extras package to run.";
    };
    circusUrl = lib.mkOption {
      type = lib.types.str;
      description = "Circus API origin, without /api/v1.";
      example = "https://circus.example.com";
    };
    apiKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Read-only Circus API key.";
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 8900;
      description = "Dashboard port on loopback.";
    };
    effectsDirectory = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Directory with public publishing-effect summaries.";
    };
    effectsGroup = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Supplementary group that can read the effect summaries.";
    };
    userSessions = lib.mkEnableOption "dashboard authentication with existing Circus browser sessions";

    githubWebhook = {
      enable = lib.mkEnableOption "GitHub App webhook routing by repository";
      port = lib.mkOption {
        type = lib.types.port;
        default = 8902;
        description = "GitHub App webhook port on loopback.";
      };
      secretFile = lib.mkOption {
        type = lib.types.str;
        description = "Shared GitHub App and Circus project webhook signing secret.";
      };
    };

    autoscaler = {
      enable = lib.mkEnableOption "the separate Circus autoscaler API";
      port = lib.mkOption {
        type = lib.types.port;
        default = 8901;
        description = "Autoscaler API port on loopback.";
      };
      workerKeyFile = lib.mkOption {
        type = lib.types.str;
        description = "Circus admin key used only for the complete worker inventory.";
      };
      keyFile = lib.mkOption {
        type = lib.types.str;
        description = "Bearer key accepted from rworker by the autoscaler API.";
      };
      extraArgs = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Extra demand adapter arguments.";
        example = [
          "--ready-target"
          "9"
        ];
      };
    };
  };

  config.assertions = lib.optional webhook.enable {
    assertion = cfg.apiKeyFile != null;
    message = "The Circus Extras GitHub App webhook requires a read-only Circus API key.";
  };

  config.systemd.services = lib.mkMerge [
    (lib.mkIf webhook.enable {
      circus-extras-github-webhook = common // {
        description = "Circus GitHub App webhook router";
        serviceConfig = serviceConfig // {
          LoadCredential = credentials ++ [ "webhook:${webhook.secretFile}" ];
          ExecStart = lib.escapeShellArgs [
            (lib.getExe' cfg.package "circus-github-webhook")
            "--circus-url"
            cfg.circusUrl
            "--port"
            (toString webhook.port)
            "--api-key-file"
            "%d/api"
            "--webhook-secret-file"
            "%d/webhook"
          ];
        };
      };
    })
    (lib.mkIf cfg.enable {
      circus-extras = common // {
        description = "Circus dashboard";
        serviceConfig = serviceConfig // {
          SupplementaryGroups = lib.optional (cfg.effectsGroup != null) cfg.effectsGroup;
          LoadCredential = credentials;
          ExecStart = command cfg.port (
            lib.optionals (cfg.effectsDirectory != null) [
              "--effects-directory"
              cfg.effectsDirectory
            ]
            ++ lib.optional cfg.userSessions "--user-sessions"
          );
        };
      };
    })
    (lib.mkIf adapter.enable {
      circus-extras-autoscaler = common // {
        description = "Circus autoscaler API";
        serviceConfig = serviceConfig // {
          LoadCredential = credentials ++ [
            "workers:${adapter.workerKeyFile}"
            "autoscaler:${adapter.keyFile}"
          ];
          ExecStart = command adapter.port (
            [
              "--adapter-only"
              "--worker-key-file"
              "%d/workers"
              "--autoscaler-key-file"
              "%d/autoscaler"
            ]
            ++ adapter.extraArgs
          );
        };
      };
    })
  ];
}
