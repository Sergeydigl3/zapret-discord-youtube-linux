# zapret-observer Nix package derivation (Observer v1, Nix adapter).
#
# Builds the Observer CLI from the checkout (observer/ at the repository root)
# and installs the Nix delivery adapter next to it.  The result is a normal
# immutable Nix store path: a candidate for the dedicated Observer profile.
#
#   nix build .#zapret-observer
#   nix profile install .#zapret-observer
#
# The derivation never touches /var/lib/zapret, /etc/zapret or systemd units;
# those are created at runtime by the Observer and by the NixOS module.
{ pkgs, version ? "1.0.0", observerSrc }:

let
  # The adapter lives next to the flake root (contrib/nix/zapret-observer-adapter),
  # i.e. one level above this nix/ directory.
  adapterDir = ../zapret-observer-adapter;
in pkgs.stdenv.mkDerivation {
  pname = "zapret-observer";
  inherit version;

  # The checkout root is the only input; observer/ is copied, not fetched.
  src = observerSrc;
  sourceRoot = ".";

  nativeBuildInputs = [ pkgs.makeWrapper ];
  buildInputs = [ pkgs.python3 ];

  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall

    # Observer core + CLI (pure Python, stdlib only).
    mkdir -p $out/lib/zapret-observer
    cp -r observer $out/lib/zapret-observer/observer
    find $out/lib/zapret-observer -type d -name __pycache__ -prune -exec rm -rf {} +
    find $out/lib/zapret-observer -name '*.pyc' -delete

    # Stable launcher for the Observer CLI.
    mkdir -p $out/bin
    cat > $out/bin/zapret-observer <<EOF
    #!${pkgs.python3}/bin/python3
    import os, sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib", "zapret-observer"))
    from observer.cli.main import main
    sys.exit(main())
    EOF
    chmod +x $out/bin/zapret-observer

    # Nix delivery adapter (six operations; dedicated profile generations).
    mkdir -p $out/share/zapret-observer/nix $out/bin
    cp -r ${adapterDir} $out/share/zapret-observer/nix/adapter
    find $out/share/zapret-observer/nix/adapter -type d -name __pycache__ -prune -exec rm -rf {} +
    find $out/share/zapret-observer/nix/adapter -name '*.pyc' -delete
    chmod +x $out/share/zapret-observer/nix/adapter/adapter.sh \
      $out/share/zapret-observer/nix/adapter/adapter.py \
      $out/share/zapret-observer/nix/adapter/*.sh

    # NOTE: unquoted heredoc so $out is expanded at build time; the runtime
    # wrapper must not depend on $out being set in the caller's environment.
    cat > $out/bin/zapret-observer-nix-adapter <<EOF
    #!/usr/bin/env bash
    # Stable entry point for the Observer v1 Nix delivery adapter.
    set -euo pipefail
    exec "$out/share/zapret-observer/nix/adapter/adapter.sh" "\$@"
    EOF
    chmod +x $out/bin/zapret-observer-nix-adapter
    wrapProgram $out/bin/zapret-observer-nix-adapter \
      --prefix PATH : ${pkgs.lib.makeBinPath [ pkgs.python3 pkgs.nix ]} \
      --set ZAPRET_OBSERVER_NIX_BIN "''${ZAPRET_OBSERVER_NIX_BIN:-${pkgs.nix}/bin/nix}"

    runHook postInstall
  '';

  meta = with pkgs.lib; {
    description = "Observer v1 for zapret-discord-youtube-linux (Nix delivery adapter)";
    homepage = "https://github.com/zavorateam/zapret-discord-youtube-linux";
    license = licenses.mit;
    mainProgram = "zapret-observer";
    platforms = platforms.linux;
  };
}
