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
  statuses = cfg.githubStatuses;
  cache = cfg.s3Cache;
  webhook = cfg.githubWebhook;
  nudger = cfg.priorityNudger;
  tuning = cfg.serverTuning;
  nativeName = "circus-extras-native-capacity";
  kvmName = "circus-extras-native-kvm-capacity";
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
  capacityService = kind: name: {
    description = "Reconcile native ${kind} workers for stock Circus";
    # Timer jobs: a system switch must not start them while it restarts
    # circus-server; the timer runs them again shortly.
    restartIfChanged = false;
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
      Type = "oneshot";
      StateDirectory = name;
      StateDirectoryMode = "0700";
      RuntimeDirectory = name;
      RuntimeDirectoryMode = "0755";
      RuntimeDirectoryPreserve = "yes";
      LoadCredential = credentials ++ [
        "workers:${adapter.workerKeyFile}"
        "github:${nativeArm.githubTokenFile}"
      ];
      ExecStart = lib.escapeShellArgs (
        [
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
          "%S/${name}"
          "--kind"
          kind
        ]
        # Builds bumped on the dashboard may start workers beyond the cap.
        ++ lib.optionals (cfg.enable && cfg.bumpKeyFile != null) [
          "--boost-url"
          "http://127.0.0.1:${toString cfg.port}/board/boosts"
        ]
        ++ lib.optionals (kind == "arm") [
          "--overflow-state"
          nativeState
          "--max-workers"
          (toString nativeArm.maxWorkers)
        ]
      );
    };
  };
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
    circusLogs = {
      directory = lib.mkOption {
        type = lib.types.str;
        default = "/var/lib/circus/logs";
        description = "Circus's build log directory, read for builds that reused another build's log.";
      };
      group = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "circus-logs";
        description = ''
          Group that can read the build logs. A build whose output an earlier build produced
          points at that build's log, which Circus stops serving once the earlier build is
          pruned; with this group the dashboard serves the file itself.
        '';
      };
    };
    userSessions = lib.mkEnableOption "dashboard authentication with existing Circus browser sessions";
    publicBadges = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Serve README badges at /badge/<repository>.svg, and a link to the
        repository's evaluations at /badge/<repository>, to anyone. They show
        only the result of the latest push, read with apiKeyFile. Also serves
        /badge/evaluation/<id>.svg, the build chart of pull request comments
        (counts and jobset names of that evaluation, for anyone who has its id).
      '';
    };

    bumpKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Circus API key with the bump-to-front role. Lets signed-in users whose
        own Circus role is admin or bump-to-front move queued builds to the
        front from the dashboard. Requires userSessions.
      '';
    };

    forceDatabase = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "circus";
      description = ''
        Local database with the Circus Extras worker policy. Lets users who may
        bump release a pull request's held builds onto the ARM and KVM runners
        for its current commit ("Approve and build"). The dashboard then runs as the
        `circus-extras` system user, which needs a peer role in that database;
        the worker policy grants it the force function. Requires bumpKeyFile.
      '';
    };

    githubStatuses = {
      enable = lib.mkEnableOption "rotating GitHub App commit statuses";
      port = lib.mkOption {
        type = lib.types.port;
        default = 8906;
        description = "Commit status notification receiver on loopback.";
      };
      tokenFile = lib.mkOption {
        type = lib.types.str;
        description = "Rotating GitHub App installation token.";
      };
      tokenGroup = lib.mkOption {
        type = lib.types.str;
        description = "Group allowed to read the rotating GitHub token.";
      };
      dashboardUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Circus Extras dashboard origin the circus/jobset/* statuses link to.";
      };
      checks = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Also keep a GitHub check run per jobset and commit, shown in the Checks tab.
          Needs the App's Checks (read and write) permission; skipped without it.
        '';
      };
    };

    s3Cache = {
      enable = lib.mkEnableOption "HTTP reads from a private S3 Nix cache";
      port = lib.mkOption {
        type = lib.types.port;
        default = 8905;
        description = "Read-only binary cache on loopback.";
      };
      endpoint = lib.mkOption {
        type = lib.types.str;
        description = "S3 endpoint of the existing Nix cache.";
      };
      bucket = lib.mkOption {
        type = lib.types.str;
        description = "S3 bucket serving the Nix cache.";
      };
      region = lib.mkOption {
        type = lib.types.str;
        description = "S3 region for request signing.";
      };
      profile = lib.mkOption {
        type = lib.types.str;
        description = "Profile in the AWS shared credentials file.";
      };
      credentialsFile = lib.mkOption {
        type = lib.types.str;
        description = "AWS shared credentials file with read-only S3 access.";
      };
    };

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
      dashboardUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "https://build.example.com";
        description = "Circus Extras dashboard origin; when set, comments link there (with a link to the failed jobs) instead of to Circus.";
      };
    };

    priorityNudger = {
      enable = lib.mkEnableOption "priority steering: branch builds before pull-request builds, and ready builds for idle x86 and KVM builders";
      keyFile = lib.mkOption {
        type = lib.types.str;
        description = "Circus API key with the bump-to-front role.";
      };
      psiThreshold = lib.mkOption {
        type = lib.types.number;
        default = 60;
        description = "Maximum worker CPU, memory or I/O pressure for steering.";
      };
    };

    serverTuning = {
      enable = lib.mkEnableOption ''
        fixes for a stock Circus server on this host: an index that lets its
        binary cache answer narinfo lookups without scanning the whole
        narinfo_cache table, and a higher open-files limit for circus-server
      '';
      database = lib.mkOption {
        type = lib.types.str;
        default = "circus";
        description = "Local PostgreSQL database of the Circus server.";
      };
      openFilesLimit = lib.mkOption {
        type = lib.types.ints.positive;
        default = 65536;
        description = "LimitNOFILE for circus-server.service; every cache and API client holds a socket.";
      };
      requeueOrphanedEvaluations = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Before circus-evaluator starts, requeue the evaluations a crashed or
          restarted evaluator left running, instead of waiting for Circus's
          own sweep (git_timeout + nix_timeout + 5 min). Assumes this is the
          only evaluator using the database.
        '';
      };
      databaseUser = lib.mkOption {
        type = lib.types.str;
        default = "circus";
        description = "PostgreSQL role circus-evaluator connects as (over the local socket).";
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
        kvm = lib.mkEnableOption "external native x86 KVM scheduling for stock Circus";
        repository = lib.mkOption {
          type = lib.types.str;
          description = "GitHub repository hosting the trusted native worker workflow.";
        };
        workflow = lib.mkOption {
          type = lib.types.str;
          default = "circus-native-stock.yml";
          description = "GitHub Actions workflow file for stock native workers.";
        };
        maxWorkers = lib.mkOption {
          type = lib.types.ints.positive;
          default = 4;
          description = ''
            Most native ARM GitHub workers running at once.
          '';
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
      lib.optional (webhook.enable || comments.enable || statuses.enable || nativeArm.enable) {
        assertion = cfg.apiKeyFile != null;
        message = "The Circus Extras GitHub App services require a read-only Circus API key.";
      }
      ++ lib.optional nativeArm.enable {
        assertion = adapter.enable;
        message = "The native ARM capacity service requires the Circus Extras autoscaler API.";
      }
      ++ lib.optional nudger.enable {
        assertion = cfg.apiKeyFile != null && adapter.enable;
        message = "Circus priority steering requires read-only API access and the worker inventory.";
      }
      ++ lib.optional cfg.publicBadges {
        assertion = cfg.apiKeyFile != null;
        message = "Public badges read Circus with apiKeyFile, never with a visitor's session.";
      }
      ++ lib.optional (cfg.bumpKeyFile != null) {
        assertion = cfg.userSessions;
        message = "Bumping builds from the dashboard requires userSessions to know who may bump.";
      }
      ++ lib.optional (cfg.forceDatabase != null) {
        assertion = cfg.bumpKeyFile != null;
        message = "Forcing held builds from the dashboard requires bumpKeyFile: only users who may bump may force.";
      };
    users = lib.mkMerge [
      (lib.mkIf (webhook.enable && webhook.approvalAuthorFile != null) {
        users.${webhookUser} = {
          isSystemUser = true;
          group = webhookUser;
        };
        groups.${webhookUser} = { };
      })
      (lib.mkIf (cfg.enable && cfg.forceDatabase != null) {
        users.circus-extras = {
          isSystemUser = true;
          group = "circus-extras";
        };
        groups.circus-extras = { };
      })
    ];

    systemd = {
      timers = {
        circus-extras-priority-nudger = lib.mkIf nudger.enable {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "1min";
            OnUnitInactiveSec = "10s";
            AccuracySec = "1s";
          };
        };
        ${nativeName} = lib.mkIf nativeArm.enable {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "30s";
            OnUnitInactiveSec = "25s";
          };
        };

        ${kvmName} = lib.mkIf (nativeArm.enable && nativeArm.kvm) {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "40s";
            OnUnitInactiveSec = "25s";
          };
        };
        circus-extras-jobset-statuses = lib.mkIf statuses.enable {
          description = "Post Circus jobset commit statuses";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "90s";
            OnUnitInactiveSec = "45s";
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
        (lib.mkIf nudger.enable {
          circus-extras-priority-nudger = {
            description = "Run branch builds before PR builds; steer ready builds toward idle x86 and KVM workers";
            after = [ "circus-server.service" ];
            restartIfChanged = false;
            serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
              Type = "oneshot";
              StateDirectory = "circus-extras-priority-nudger";
              StateDirectoryMode = "0700";
              # Waits up to 30 s for a restarting Circus before it skips the run.
              TimeoutStartSec = "2min";
              LoadCredential = credentials ++ [
                "workers:${adapter.workerKeyFile}"
                "priority:${nudger.keyFile}"
              ];
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' cfg.package "circus-priority-nudger")
                "--circus-url"
                cfg.circusUrl
                "--api-key-file"
                "%d/api"
                "--worker-key-file"
                "%d/workers"
                "--priority-key-file"
                "%d/priority"
                "--state-dir"
                "%S/circus-extras-priority-nudger"
                "--psi-threshold"
                (toString nudger.psiThreshold)
              ];
            };
          };
        })
        (lib.mkIf statuses.enable {
          # Circus sends circus/jobset/* statuses only through its static-token GitHub channel.
          circus-extras-jobset-statuses = {
            description = "Post Circus jobset commit statuses";
            restartIfChanged = false;
            after = [ "network-online.target" ];
            wants = [ "network-online.target" ];
            serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
              Type = "oneshot";
              StateDirectory = "circus-extras-jobset-statuses";
              LoadCredential = credentials;
              SupplementaryGroups = [ statuses.tokenGroup ];
              ExecStart = lib.escapeShellArgs (
                [
                  (lib.getExe' cfg.package "circus-jobset-status")
                  "--circus-url"
                  cfg.circusUrl
                  "--api-key-file"
                  "%d/api"
                  "--github-token-file"
                  statuses.tokenFile
                  "--state-file"
                  "%S/circus-extras-jobset-statuses/statuses.json"
                ]
                ++ lib.optionals (statuses.dashboardUrl != null) [
                  "--dashboard-url"
                  statuses.dashboardUrl
                ]
                ++ lib.optional statuses.checks "--checks"
              );
            };
          };
          circus-extras-github-statuses = common // {
            description = "GitHub App commit status notifications";
            serviceConfig = serviceConfig // {
              LoadCredential = credentials;
              SupplementaryGroups = [ statuses.tokenGroup ];
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' cfg.package "circus-github-status")
                "--circus-url"
                cfg.circusUrl
                "--api-key-file"
                "%d/api"
                "--github-token-file"
                statuses.tokenFile
                "--port"
                (toString statuses.port)
              ];
            };
          };
        })
        (lib.mkIf cache.enable {
          circus-extras-s3-cache = common // {
            description = "Private S3 Nix binary cache reader";
            serviceConfig = serviceConfig // {
              LoadCredential = [ "aws:${cache.credentialsFile}" ];
              Environment = [
                "AWS_SHARED_CREDENTIALS_FILE=%d/aws"
                "AWS_CONFIG_FILE=/dev/null"
                "AWS_EC2_METADATA_DISABLED=true"
              ];
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' cfg.package "circus-s3-cache")
                "--endpoint-url"
                cache.endpoint
                "--bucket"
                cache.bucket
                "--region"
                cache.region
                "--profile"
                cache.profile
                "--port"
                (toString cache.port)
              ];
            };
          };
        })
        (lib.mkIf nativeArm.enable {
          ${nativeName} = capacityService "arm" nativeName;
        })
        (lib.mkIf (nativeArm.enable && nativeArm.kvm) {
          ${kvmName} = capacityService "kvm" kvmName;
        })
        (lib.mkIf comments.enable {
          circus-extras-pr-comments = {
            description = "Synchronize Circus pull request status comments";
            restartIfChanged = false;
            after = [ "network-online.target" ];
            wants = [ "network-online.target" ];
            serviceConfig = builtins.removeAttrs serviceConfig [ "Restart" ] // {
              Type = "oneshot";
              StateDirectory = "circus-extras-pr-comments";
              LoadCredential = credentials ++ [ "github:${comments.tokenFile}" ];
              ExecStart = lib.escapeShellArgs (
                [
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
                ]
                ++ lib.optionals (comments.dashboardUrl != null) [
                  "--dashboard-url"
                  comments.dashboardUrl
                ]
                # The chart is served by the dashboard's public badge routes.
                ++ lib.optional (comments.dashboardUrl != null && cfg.publicBadges) "--chart"
              );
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
                # Deliveries Circus has not accepted yet survive restarts here.
                StateDirectory = "circus-extras-github-webhook";
                StateDirectoryMode = "0700";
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
                    "--spool-dir"
                    "%S/circus-extras-github-webhook"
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
            serviceConfig =
              serviceConfig
              # A static user: its peer role in the policy database may force held builds.
              // lib.optionalAttrs (cfg.forceDatabase != null) {
                DynamicUser = false;
                User = "circus-extras";
              }
              // {
                # The rotating GitHub App token, when there is one, gives hover cards
                # their commit and pull request details for private repositories too.
                SupplementaryGroups =
                  lib.optional (cfg.effectsGroup != null) cfg.effectsGroup
                  ++ lib.optional (cfg.circusLogs.group != null) cfg.circusLogs.group
                  ++ lib.optional statuses.enable statuses.tokenGroup;
                LoadCredential = credentials ++ lib.optional (cfg.bumpKeyFile != null) "bump:${cfg.bumpKeyFile}";
                # Repository logos survive restarts here.
                CacheDirectory = "circus-extras";
                CacheDirectoryMode = "0700";
                ExecStart = command cfg.port (
                  [
                    "--logo-cache-dir"
                    "%C/circus-extras/logos"
                  ]
                  ++ lib.optionals (cfg.effectsDirectory != null) [
                    "--effects-directory"
                    cfg.effectsDirectory
                  ]
                  ++ lib.optionals statuses.enable [
                    "--github-token-file"
                    statuses.tokenFile
                  ]
                  ++ lib.optionals (cfg.circusLogs.group != null) [
                    "--circus-logs-dir"
                    cfg.circusLogs.directory
                  ]
                  # Build logs niks3 pushed with outputs built elsewhere.
                  ++ lib.optionals cache.enable [
                    "--nix-cache-url"
                    "http://127.0.0.1:${toString cache.port}"
                  ]
                  ++ lib.optional cfg.userSessions "--user-sessions"
                  ++ lib.optional cfg.publicBadges "--public-badges"
                  ++ lib.optionals (cfg.bumpKeyFile != null) [
                    "--bump-key-file"
                    "%d/bump"
                  ]
                  ++ lib.optionals (cfg.forceDatabase != null) [
                    "--force-database"
                    cfg.forceDatabase
                    "--psql"
                    (lib.getExe' config.services.postgresql.package "psql")
                  ]
                );
              };
          };
        })
        (lib.mkIf adapter.enable {
          circus-extras-autoscaler = common // {
            description = "Circus autoscaler API";
            serviceConfig =
              serviceConfig
              // lib.optionalAttrs nativeArm.enable {
                # The native ARM state lives in the capacity unit's runtime
                # directory. With DynamicUser that is below the root-only
                # /run/private, so this unit names the same directory to get
                # it mounted into its namespace; otherwise every read fails
                # and the ARM queue answers 502.
                RuntimeDirectory = nativeName;
                RuntimeDirectoryMode = "0755";
                RuntimeDirectoryPreserve = "yes";
              }
              // {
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
        (lib.mkIf (tuning.enable && tuning.requeueOrphanedEvaluations) {
          # As the evaluator's own user and role. "-": a failure (for example
          # a Circus schema change) must not keep the evaluator down.
          circus-evaluator.serviceConfig.ExecStartPre = [
            "-${
              lib.escapeShellArgs [
                (lib.getExe' config.services.postgresql.package "psql")
                "-X"
                "--no-password"
                "--quiet"
                "--set"
                "ON_ERROR_STOP=1"
                "--host"
                "/run/postgresql"
                "--username"
                tuning.databaseUser
                "--dbname"
                tuning.database
                "--file"
                "${../ops/requeue-orphaned-evaluations.sql}"
              ]
            }"
          ];
        })
        (lib.mkIf tuning.enable {
          circus-server.serviceConfig.LimitNOFILE = tuning.openFilesLimit;
          circus-extras-narinfo-index = {
            description = "Index Circus binary cache lookups";
            # circus-server creates narinfo_cache in its migrations.
            after = [
              "postgresql-setup.service"
              "circus-server.service"
            ];
            requires = [ "postgresql-setup.service" ];
            wantedBy = [ "circus-server.service" ];
            serviceConfig = {
              Type = "oneshot";
              User = "postgres";
              RemainAfterExit = true;
              Restart = "on-failure";
              RestartSec = "30s";
              ExecStart = lib.escapeShellArgs [
                (lib.getExe' config.services.postgresql.package "psql")
                "-X"
                "--no-password"
                "--quiet"
                "--set"
                "ON_ERROR_STOP=1"
                "--dbname"
                tuning.database
                "--file"
                "${../ops/narinfo-index.sql}"
                "--file"
                "${../ops/build-output-index.sql}"
              ];
            };
          };
        })
      ];
    };
  };
}
