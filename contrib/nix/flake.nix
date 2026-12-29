{
  description = "zapret-discord-youtube-linux Observer v1 — Nix delivery adapter";

  # Standalone flake for the Nix adapter of Observer v1 (contrib/nix).
  # It packages the Observer core from the checkout (../observer), ships the
  # Nix adapter (six operations, dedicated profile generations, GC roots),
  # and provides a NixOS / Home-Manager module that wires the units.
  #
  # Scope (TASK.md section 3, Nix row):
  #   * candidate = immutable Nix store path with its dependencies
  #   * generations = generations of the DEDICATED Observer profile
  #     (/var/lib/zapret-observer/nix/profile), never the system profile
  #   * GC roots for candidate and reserve live under
  #     /var/lib/zapret-observer/nix/gc-roots
  #   * the module never runs nixos-rebuild, never rolls back the system,
  #     never switches zapret generations and never writes /var/lib/zapret

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    let
      version = "1.0.0";
      observerSrc = ../..;
      # Per-system outputs: packages.default, packages.zapret-observer,
      # packages.zapretObserver and a shell check.
      perSystem = flake-utils.lib.eachDefaultSystem (system:
        let
          pkgs = import nixpkgs { inherit system; };
          zapretObserver = import ./nix/package.nix {
            inherit pkgs version observerSrc;
          };
        in {
          packages = {
            inherit zapretObserver;
            default = zapretObserver;
            zapret-observer = zapretObserver;
          };

          checks.zapret-observer-adapter = pkgs.runCommand "zapret-observer-adapter-check" {
            nativeBuildInputs = [ pkgs.bash pkgs.python3 ];
          } ''
            # Shell-level check only: the adapter's own test suite is run by CI
            # (ci/observer.sh), which sandboxes the store root itself.
            test -x ${zapretObserver}/bin/zapret-observer-nix-adapter
            test -f ${zapretObserver}/share/zapret-observer/nix/adapter.py
            touch $out
          '';
        });
    in
    perSystem // {
      # Module outputs are system-independent.
      nixosModules.zapret-observer = import ./nix/module.nix;
      nixosModules.default = self.nixosModules.zapret-observer;
      homeManagerModules.zapret-observer = import ./nix/module.nix;
    };
}
