# NixOS / Home-Manager module for the Observer v1 Nix delivery adapter.
#
# Scope: it ships the Observer CLI, the six-operation Nix adapter, and the
# units that run them.  It NEVER switches zapret generations, NEVER runs
# nixos-rebuild and NEVER touches /var/lib/zapret/{current,previous,state,
# generations}.  The dedicated Observer profile
# (/var/lib/zapret-observer/nix/profile) is the only profile the adapter
# switches; its generations and GC roots are managed by the adapter.
{ config, lib, pkgs, ... }:

let
  cfg = config.services.zapret-observer;
  observerPkg = cfg.package;
  stateDir = cfg.stateDir;
  adapter = "${observerPkg}/bin/zapret-observer-nix-adapter";
  adapterState = "${stateDir}/nix";
  # The Observer core lives at the repository root (observer/), two levels up
  # from this nix/ directory.  Refuse the bare path: copy of contrib/nix where
  # ../.. escapes the flake source (pure-eval pathExists is false).
  repoRoot = ../..;
  observerSrc =
    if builtins.pathExists (repoRoot + "/observer")
    then repoRoot
    else throw "zapret-observer: observer/ not found at ../.. from the module; use the flake from its git repository (dir=contrib/nix), not a standalone path: copy of contrib/nix";
in {
  options.services.zapret-observer = {
    enable = lib.mkEnableOption "Observer v1 with the Nix delivery adapter";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { inherit observerSrc; };
      defaultText = lib.literalExpression "pkgs.callPackage ./package.nix { observerSrc = ../..; }";
      description = "Observer v1 package (with the Nix adapter).";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/zapret-observer";
      description = "Adapter-owned state directory (dedicated profile, GC roots, staging).";
    };

    observerStateRoot = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/zapret";
      description = "Observer state root; owned by the Observer, never written by this module.";
    };

    observerConfigRoot = lib.mkOption {
      type = lib.types.str;
      default = "/etc/zapret";
      description = "Administrator policy and manual lists (Observer-owned).";
    };

    autoActivate = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Let the observer activate a tested candidate automatically (default: no).";
    };

    timerInterval = lib.mkOption {
      type = lib.types.str;
      default = "6h";
      description = "How often the observer runs the update/health cycle.";
    };
  };

  config = lib.mkIf cfg.enable {
    # The adapter state directory must exist before the first select; the
    # observer creates /var/lib/zapret itself (not owned by this module).
    systemd.tmpfiles.rules = [
      "d ${adapterState} 0750 root root -"
      "d ${adapterState}/candidates 0750 root root -"
      "d ${adapterState}/claims 0750 root root -"
      "d ${adapterState}/staging 0750 root root -"
      "d ${adapterState}/gc-roots 0750 root root -"
      "d ${adapterState}/locks 0750 root root -"
      "d ${adapterState}/notifications 0750 root root -"
    ];

    environment.systemPackages = [ observerPkg ];

    systemd.services.zapret-observer = {
      description = "Observer v1 (external zapret version observer)";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      path = [ pkgs.python3 pkgs.nix ];
      environment = {
        OBSERVER_STATE_ROOT = cfg.observerStateRoot;
        OBSERVER_CONFIG_ROOT = cfg.observerConfigRoot;
        ZAPRET_OBSERVER_NIX_STATE = adapterState;
        ZAPRET_OBSERVER_NIX_PROFILE = "${adapterState}/profile";
        ZAPRET_OBSERVER_NIX_GC_ROOTS = "${adapterState}/gc-roots";
      };
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${observerPkg}/bin/zapret-observer update";
        RemainAfterExit = false;
        # Never touch zapret.service: the observer is a separate unit.
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ReadWritePaths = [ stateDir cfg.observerStateRoot "/var/cache/zapret" "/run/zapret" ];
      };
    };

    systemd.timers.zapret-observer = {
      description = "Periodic Observer v1 update/health cycle";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "5min";
        OnUnitActiveSec = cfg.timerInterval;
        RandomizedDelaySec = "10min";
        Persistent = true;
      };
    };

    # The adapter's operations are invoked by the observer core through the
    # stable wrapper.  Nothing here selects, activates, restarts or rolls
    # back zapret; a running zapret process is never touched by this module.
    assertions = [
      {
        assertion = cfg.observerStateRoot != adapterState;
        message = "services.zapret-observer.observerStateRoot must differ from the adapter state dir";
      }
    ];
  };
}
