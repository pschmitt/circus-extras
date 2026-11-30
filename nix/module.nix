{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.circus-extras;
  adapter = cfg.autoscaler;
  inherit (adapter) nativeArm;
  comments = cfg.githubComments;
  webhook = cfg.githubWebhook;
  nativeName = "circus-extras-native-capacity";
  nativeState = "/run/${nativeName}/overflow.json";
  webhookUser = "circus-extras-github-webhook";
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
      approvalAuthorFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "JSON list of GitHub account IDs allowed to use the native ARM PR pool.";
      };
      approvalDatabase = lib.mkOption {
        type = lib.types.str;
        default = "circus";
        description = "Local database with the Circus Extras worker policy and a peer role for the webhook user.";
      };
    };

    githubComments = {
      enable = lib.mkEnableOption "GitHub pull request status comments";
      tokenFile = lib.mkOption {
        type = lib.types.str;
        description = "Rotating GitHub App installation token with permission to update PR comments.";
      };
      author = lib.mkOption {
        type = lib.types.str;
        description = "GitHub App bot login that owns existing Circus comments.";
      };
      publicUrl = lib.mkOption {
        type = lib.types.str;
        description = "Public Circus URL for evaluation links in comments.";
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
      nativeArm = {
        enable = lib.mkEnableOption "external native ARM scheduling for stock Circus";
        repository = lib.mkOption {
          type = lib.types.str;
          description = "GitHub repository hosting the trusted native worker workflow.";
        };
        workflow = lib.mkOption {
          type = lib.types.str;
          default = "circus-native-stock.yml";
          description = "GitHub Actions workflow file for stock native workers.";
        };
        githubTokenFile = lib.mkOption {
          type = lib.types.str;
          description = "GitHub App token with Actions write access for the worker workflow.";
        };
        workerJoinTokenFile = lib.mkOption {
          type = lib.types.str;
          description = "Native pool registration token also used to authenticate worker liveness requests.";
        };
      };
    };
  };

  config = {
    assertions =
      lib.optional (webhook.enable || comments.enable || nativeArm.enable) {
        assertion = cfg.apiKeyFile != null;
        message = "The Circus Extras GitHub App services require a read-only Circus API key.";
      }
      ++ lib.optional nativeArm.enable {
        assertion = adapter.enable;
        message = "The native ARM capacity service requires the Circus Extras autoscaler API.";
      };
    users = lib.mkIf (webhook.enable && webhook.approvalAuthorFile != null) {
      users.${webhookUser} = {
        isSystemUser = true;
        group = webhookUser;
      };
      groups.${webhookUser} = { };
    };

    systemd = {
      timers = {
        ${nativeName} = lib.mkIf nativeArm.enable {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "30s";
            OnUnitInactiveSec = "25s";
          };
        };

        circus-extras-pr-comments = lib.mkIf comments.enable {
          description = "Synchronize Circus pull request status comments";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "2min";
            OnUnitInactiveSec = "45s";
          };
        };

      };
      services = lib.mkMerge [
        (lib.mkIf nativeArm.enable {
          ${nativeName} = {
            description = "Reconcile native ARM workers for stock Circus";
            after = [ "network-online.target" ];
            wants = [ "network-online.target" ];
            serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
              Type = "oneshot";
              StateDirectory = nativeName;
              StateDirectoryMode = "0700";
              RuntimeDirectory = nativeName;
              RuntimeDirectoryMode = "0755";
              RuntimeDirectoryPreserve = "yes";
              LoadCredential = credentials ++ [
                "workers:${adapter.workerKeyFile}"
                "github:${nativeArm.githubTokenFile}"
              ];
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' cfg.package "circus-native-capacity")
                "--circus-url"
                cfg.circusUrl
                "--api-key-file"
                "%d/api"
                "--worker-key-file"
                "%d/workers"
                "--github-token-file"
                "%d/github"
                "--repository"
                nativeArm.repository
                "--workflow"
                nativeArm.workflow
                "--directory"
                "%S/${nativeName}"
                "--overflow-state"
                nativeState
              ];
            };
          };
        })
        (lib.mkIf comments.enable {
          circus-extras-pr-comments = {
            description = "Synchronize Circus pull request status comments";
            after = [ "network-online.target" ];
            wants = [ "network-online.target" ];
            serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
              Type = "oneshot";
              StateDirectory = "circus-extras-pr-comments";
              LoadCredential = credentials ++ [ "github:${comments.tokenFile}" ];
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' cfg.package "circus-pr-comments")
                "--circus-url"
                cfg.circusUrl
                "--api-key-file"
                "%d/api"
                "--github-token-file"
                "%d/github"
                "--author"
                comments.author
                "--public-url"
                comments.publicUrl
                "--state-file"
                "%S/circus-extras-pr-comments/comments.json"
              ];
            };
          };
        })
        (lib.mkIf webhook.enable {
          circus-extras-github-webhook = common // {
            description = "Circus GitHub App webhook router";
            serviceConfig =
              serviceConfig
              // lib.optionalAttrs (webhook.approvalAuthorFile != null) {
                DynamicUser = false;
                User = webhookUser;
              }
              // {
                LoadCredential =
                  credentials
                  ++ [ "webhook:${webhook.secretFile}" ]
                  ++ lib.optional (webhook.approvalAuthorFile != null) "authors:${webhook.approvalAuthorFile}";
                ExecStart = lib.escapeShellArgs (
                  [
                    (lib.getExe' cfg.package "circus-github-webhook")
                    "--circus-url"
                    cfg.circusUrl
                    "--port"
                    (toString webhook.port)
                    "--api-key-file"
                    "%d/api"
                    "--webhook-secret-file"
                    "%d/webhook"
                  ]
                  ++ lib.optionals (webhook.approvalAuthorFile != null) [
                    "--approval-database"
                    webhook.approvalDatabase
                    "--approval-author-file"
                    "%d/authors"
                    "--psql"
                    (lib.getExe' config.services.postgresql.package "psql")
                  ]
                );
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
              LoadCredential =
                credentials
                ++ [
                  "workers:${adapter.workerKeyFile}"
                  "autoscaler:${adapter.keyFile}"
                ]
                ++ lib.optional nativeArm.enable "native:${nativeArm.workerJoinTokenFile}";
              ExecStart = command adapter.port (
                [
                  "--adapter-only"
                  "--worker-key-file"
                  "%d/workers"
                  "--autoscaler-key-file"
                  "%d/autoscaler"
                ]
                ++ lib.optionals nativeArm.enable [
                  "--native-worker-key-file"
                  "%d/native"
                  "--stock-arm-state-file"
                  nativeState
                ]
                ++ adapter.extraArgs
              );
            };
          };
        })
      ];
    };
  };
}
