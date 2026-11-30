{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.circus-extras;
  keyOptions = {
    apiKeyFile = "Read-only Circus API key.";
    workerKeyFile = "Circus admin key used only to read the full internal worker inventory.";
    autoscalerKeyFile = "Bearer key accepted by the local rworker adapter.";
  };
in
{
  options.services.circus-extras = {
    enable = lib.mkEnableOption "the standalone Circus dashboard and autoscaler API";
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
    port = lib.mkOption {
      type = lib.types.port;
      default = 8900;
      description = "Port on loopback.";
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
    autoscalerArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Optional demand adapter flags to pass after the credential arguments.";
      example = [
        "--ready-target"
        "9"
      ];
    };
  }
  // lib.mapAttrs (
    _: description:
    lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      inherit description;
    }
  ) keyOptions;

  config = lib.mkIf cfg.enable {
    systemd.services.circus-extras = {
      description = "Circus dashboard and autoscaler API";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        DynamicUser = true;
        SupplementaryGroups = lib.optional (cfg.effectsGroup != null) cfg.effectsGroup;
        LoadCredential =
          lib.optional (cfg.apiKeyFile != null) "api:${cfg.apiKeyFile}"
          ++ lib.optional (cfg.workerKeyFile != null) "workers:${cfg.workerKeyFile}"
          ++ lib.optional (cfg.autoscalerKeyFile != null) "autoscaler:${cfg.autoscalerKeyFile}";
        ExecStart = lib.escapeShellArgs (
          [
            (lib.getExe cfg.package)
            "--circus-url"
            cfg.circusUrl
            "--port"
            (toString cfg.port)
          ]
          ++ lib.optionals (cfg.apiKeyFile != null) [
            "--api-key-file"
            "%d/api"
          ]
          ++ lib.optionals (cfg.workerKeyFile != null) [
            "--worker-key-file"
            "%d/workers"
          ]
          ++ lib.optionals (cfg.autoscalerKeyFile != null) [
            "--autoscaler-key-file"
            "%d/autoscaler"
          ]
          ++ lib.optionals (cfg.effectsDirectory != null) [
            "--effects-directory"
            cfg.effectsDirectory
          ]
          ++ lib.optional cfg.userSessions "--user-sessions"
          ++ cfg.autoscalerArgs
        );
        NoNewPrivileges = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        Restart = "on-failure";
      };
    };
  };
}
