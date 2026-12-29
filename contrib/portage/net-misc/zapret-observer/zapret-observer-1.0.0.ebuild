# Copyright 2026 zapret-discord-youtube-linux contributors
# Distributed under the terms of the GNU General Public License v2
#
# zapret-observer: Portage delivery adapter for Observer v1 (TASK.md section 4).
#
# SLOT semantics (TASK.md section 3, Portage row): every release -- including a
# patch release -- gets its own SLOT (the full package version, e.g. 1.0.0 or
# 1.0.1) and its own path /usr/libexec/zapret-observer/portage/<version>/,
# so Portage can hold several Observer releases side by side and installing
# 1.0.1 never replaces the 1.0.0 slot.  Portage NEVER switches the active
# Observer pointer on install: pkg_postinst only records a notification for the
# launcher.  The launcher/observer self-tests the new release and atomically
# switches
#   /var/lib/zapret-observer/observer-current -> /usr/libexec/zapret-observer/portage/<version>
# itself.  This package never touches /var/lib/zapret/current, /var/lib/zapret/state,
# /var/lib/zapret/generations or /Applications/zapret.

EAPI=8

inherit tmpfiles

DESCRIPTION="Observer v1 for zapret-discord-youtube-linux (Portage delivery adapter)"
HOMEPAGE="https://github.com/zavorateam/zapret-discord-youtube-linux"
SRC_URI=""

LICENSE="MIT"
# One SLOT per release, including every patch version: 1.0.0 and 1.0.1 are
# separate slots with separate paths and coexisting installs.
SLOT="${PV}"
KEYWORDS="~amd64 ~arm64 ~x86"
IUSE=""

# Observer v1 is pure Python standard library: only the interpreter is needed.
RDEPEND="dev-lang/python"
BDEPEND=""

# The tree is a source checkout next to this overlay: no distfile, no network.
S="${WORKDIR}/observer-src"

# Slot directory for this release; the launcher pointer is NOT managed here.
OBSERVER_SLOT_ROOT="/usr/libexec/zapret-observer/portage"
OBSERVER_META_ROOT="/usr/share/zapret-observer/portage"

# Resolve the Observer source tree from the overlay checkout (this ebuild lives
# at <checkout>/contrib/portage/net-misc/zapret-observer/, the package at
# <checkout>/observer).
_observer_src() {
	local candidate
	for candidate in \
		"${PORTAGE_OVERLAY}/observer" \
		"${PORTAGE_OVERLAY}/../observer" \
		"${PORTAGE_OVERLAY}/../../observer" \
		"${PORTAGE_OVERLAY}/../../../observer" \
		"${FILESDIR}/../../../observer" \
		"${FILESDIR}/../../../../observer" \
		"${FILESDIR}/../../../../../observer"; do
		if [[ -n ${candidate} && -f ${candidate}/core/adapter.py ]]; then
			printf '%s\n' "${candidate}"
			return 0
		fi
	done
	return 1
}

src_unpack() {
	# No distfiles: copy the Observer source tree shipped next to this overlay.
	local src
	if ! src=$(_observer_src); then
		eerror "observer/ source tree not found; point PORTAGE_OVERLAY at the checkout"
		die "observer source tree missing"
	fi
	mkdir -p "${S}" || die
	cp -a "${src}/." "${S}/" || die "failed to copy observer sources"
	# Drop caches and test-only bytecode from the installed tree.
	find "${S}" -type d -name __pycache__ -prune -exec rm -rf {} + || die
	find "${S}" -name '*.pyc' -delete || die
}

src_compile() {
	# Pure Python (stdlib only): nothing to compile.
	:
}

src_install() {
	local slotdir="${OBSERVER_SLOT_ROOT}/${PV}"
	local metadir="${OBSERVER_META_ROOT}/${PV}"
	local libdir="${slotdir}/lib"

	# The importable package for this slot: <slot>/lib/observer/.  The entry
	# script puts <slot>/lib first on sys.path, so ``observer.core`` and
	# ``observer.cli`` always resolve to THIS slot's copy.
	insinto "${libdir}/observer"
	doins "${S}/__init__.py" || die
	insinto "${libdir}/observer/core"
	doins "${S}/core/"*.py || die
	insinto "${libdir}/observer/cli"
	doins "${S}/cli/"*.py || die

	# Adapter (delivery contract) is installed once per slot so a release
	# never depends on another slot's adapter.
	insinto "${slotdir}/adapter"
	doins "${FILESDIR}/adapter.py" || die

	# Package-level notification helper (also used by pkg_postinst/pkg_postrm).
	exeinto "${OBSERVER_SLOT_ROOT}"
	doexe "${FILESDIR}/notify.sh" || die

	# Launcher entry for this release.  It resolves the observer package in
	# this slot only; it never follows observer-current by itself.
	exeinto "${slotdir}"
	newexe "${FILESDIR}/observer-entry" "observer" || die

	# Slot marker with the exact version (patch releases included).
	printf '%s\n' "${PV}" > "${T}/SLOT" || die
	insinto "${slotdir}"
	doins "${T}/SLOT" || die

	# Candidate metadata for the launcher (read-only, per slot).
	local digest
	digest=$(sha256sum "${S}/core/adapter.py" "${S}/core/engine.py" | sha256sum | cut -d' ' -f1)
	insinto "${metadir}"
	cat > "${T}/meta.json" <<-EOF || die
	{
	  "api": 1,
	  "protocol": 1,
	  "adapter": "portage",
	  "package": "net-misc/zapret-observer",
	  "version": "${PV}",
	  "slot": "${SLOT}",
	  "slot_dir": "${slotdir}",
	  "entrypoint": "${slotdir}/observer",
	  "digest": "${digest}",
	  "source": "portage"
	}
	EOF
	doins "${T}/meta.json" || die

	# tmpfiles: adapter/launcher state directories only; never /var/lib/zapret.
	newtmpfiles "${FILESDIR}/zapret-observer-portage.tmpfiles.conf" zapret-observer-portage.conf || die

	docinto zapret-observer
	dodoc "${FILESDIR}/README.portage" || die
}

pkg_postinst() {
	# Notification only: record that a new Observer release is available in its
	# own slot and wake the launcher if it is running.  NEVER switch
	# /var/lib/zapret-observer/observer-current here, never touch
	# /var/lib/zapret/current, never restart zapret or any service.
	local notifier="${EROOT}/usr/libexec/zapret-observer/portage/notify.sh"
	if [[ -x ${notifier} ]]; then
		"${notifier}" install "${PV}" || ewarn "zapret-observer: notification could not be recorded"
	else
		ewarn "zapret-observer: ${notifier} missing; launcher will reconcile on next start"
	fi
	tmpfiles_process zapret-observer-portage.conf || ewarn "zapret-observer: tmpfiles processing failed"
	elog "zapret-observer ${PV} installed in slot ${SLOT}; launcher must self-test before switching"
}

pkg_prerm() {
	# Package files go away with the slot directory; the launcher pointer and
	# /var/lib/zapret are not package-owned and are left intact.
	:
}

pkg_postrm() {
	# Leave observer-current and /var/lib/zapret alone: the launcher repairs a
	# dangling pointer on next reconcile.
	local notifier="${EROOT}/usr/libexec/zapret-observer/portage/notify.sh"
	if [[ -x ${notifier} ]]; then
		"${notifier}" remove "${PV}" || true
	fi
}
