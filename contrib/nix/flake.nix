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
      # The Observer core lives at the repository root (observer/), one level
      # above the flake directory (contrib/nix).  In the git layout
      # (git+file://...?dir=contrib/nix, or a github: flake with ?dir=) the
      # flake source is the whole repo, so ../.. resolves to it and contains
      # observer/.  A bare path:.../contrib/nix flake copies only this
      # subdirectory, ../.. would escape the flake source and (in pure eval)
      # pathExists is false -- refuse that with a clear message instead of
      # silently packaging an unrelated parent directory.
      repoRoot = ../..;
      observerSrc =
        if builtins.pathExists (repoRoot + "/observer")
        then repoRoot
        else throw ("zapret-observer: the Observer core (observer/) was not found at ../.. from the flake. "
          + "Use the flake from its git repository (nix build 'git+file://<repo>?dir=contrib/nix#zapret-observer') "
          + "or as a flake input pointing at the repository, not as a standalone path: copy of contrib/nix.");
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
            test -f ${zapretObserver}/share/zapret-observer/nix/adapter/adapter.py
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
