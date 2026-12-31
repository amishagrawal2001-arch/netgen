#!/bin/bash
# =============================================================================
# install_rdma.sh — RDMA stack installer (separated from DPDK in v0.5.27)
# =============================================================================
# Operator request (v0.5.27):
#
#   "rdma install should be separate, it should not be part of dpdk install"
#
# Rationale:
#   - DPDK runs on any NIC (Intel, Broadcom, Mellanox, etc.); the RDMA
#     stack is only required for Mellanox PMDs in DPDK AND for netgen's
#     perftest orchestrator (ib_send_bw / ib_read_bw / ib_write_bw).
#   - An operator on Intel hardware shouldn't have to pull in
#     libibverbs + rdma-core to get DPDK working.
#   - An operator wanting JUST RDMA performance testing (no DPDK)
#     shouldn't have to invoke the multi-step DPDK build.
#
# What this script does:
#   1. Installs the RDMA packages (rdma-core, perftest, ibverbs-utils, the
#      files that DPDK needs for NVIDIA cards, and some extras). It replaces and
#      removes no other software of the server.
#   2. Loads the kernel modules, now and at every start
#   3. Enables the rdma-core service if there is one
#   4. Looks whether RDMA tests can run
#
# The last line of the output always says how it ended:
#   RDMA-RESULT ok|failed reason=<one sentence>
# "ok" can have a reason too: something that is still missing. Exit code 0: RDMA
# tests can run; 1: they can't.
#
# What this script does NOT do:
#   - Touch DPDK source / build / drivers (that's install_dpdk.sh)
#   - Touch hugepages or VFIO (DPDK runtime concerns, not RDMA)
#   - Configure IOMMU (DPDK + VFIO concern)
#
# Invoked by:
#   - admin console: Install RDMA tools; client: Tools → RDMA → Setup RDMA
#     (POST /api/admin/install_rdma)
#   - install_dpdk.sh, on a server with an NVIDIA/Mellanox card
#   - by hand: sudo install_rdma.sh [--auto] [--reinstall]
#
# --reinstall: the packages that are here are installed once more, in the same
# version. For a server where a file of them is damaged or was deleted.
# =============================================================================

set -euo pipefail

# Colours only for a person at a terminal: in a log file they are noise.
if [[ -t 1 ]]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    BLUE='\033[0;34m'
    NC='\033[0m'
else
    RED='' GREEN='' YELLOW='' BLUE='' NC=''
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# v0.5.21 lesson — HOME may be unbound when spawned from systemd.
: "${HOME:=/root}"
AUTO_MODE="${AUTO_MODE:-0}"
REINSTALL=0

log_info()    { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[✓]${NC} $1"; }
log_warning() { echo -e "${YELLOW}[!]${NC} $1"; }
log_error()   { echo -e "${RED}[✗]${NC} $1"; }
log_step() {
    echo ""
    echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
    echo -e "${BLUE}  $1${NC}"
    echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
}

# Whatever happens, the last line says how it ended.
RESULT_STATE="failed"
RESULT_REASON="The RDMA install was stopped before its end."
SAY_RESULT=0
WORK=""
on_exit() {
    local rc="${1:-$?}"
    trap '' TERM INT        # this is to be finished, also when a part of it fails
    trap - EXIT
    set +e
    if [[ -n "${APT_PART:-}" ]]; then rm -f "$APT_PART"; fi
    if [[ -n "$WORK" ]]; then rm -rf "$WORK"; fi
    if declare -F allow_cancel >/dev/null; then allow_cancel; fi    # install_dpdk.sh can go on
    if [[ $SAY_RESULT -eq 1 ]]; then
        echo "RDMA-RESULT $RESULT_STATE reason=$(printf '%s' "$RESULT_REASON" | tr '\r\n\t' '   ')"
    fi
    exit "$rc"
}
trap on_exit EXIT
# The code of the last command can be 0. Not "exit 143": when the script was
# ending by itself in that moment, that would leave out the rest of on_exit.
trap 'on_exit 143' TERM
trap 'on_exit 130' INT

# CLI flag parsing
for arg in "$@"; do
    case "$arg" in
        --auto) AUTO_MODE=1 ;;
        --reinstall) REINSTALL=1 ;;
        --help|-h)
            echo "Usage: $0 [--auto] [--reinstall]"
            echo "  --auto        Non-interactive, no prompts"
            echo "  --reinstall   Also install the packages again that are here"
            exit 0 ;;
    esac
done

SAY_RESULT=1
# Step 0: root check
if [[ "$(id -u)" -ne 0 ]]; then
    RESULT_REASON="This script must be run as root (use sudo)."
    log_error "$RESULT_REASON"
    exit 1
fi

# Step 1: distro check (we currently support apt-based hosts only)
if ! command -v apt-get >/dev/null 2>&1; then
    RESULT_REASON="netgen can install the RDMA tools only on Ubuntu and Debian (apt-get is missing here)."
    log_error "$RESULT_REASON"
    log_error "On RHEL/CentOS/Fedora install manually:"
    log_error "  dnf install -y libibverbs-devel rdma-core perftest \\"
    log_error "                 libibverbs-utils infiniband-diags"
    exit 1
fi

# Packages must not open a dialog, and must not restart services of other
# software on this server.
export DEBIAN_FRONTEND=noninteractive DEBIAN_PRIORITY=critical
export APT_LISTCHANGES_FRONTEND=none NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1

log_step "RDMA, part 1 of 4: Packages"

# RDMA tests need these.
needed_packages="rdma-core ibverbs-utils perftest"
# DPDK needs these to be built for an NVIDIA/Mellanox card.
dpdk_packages="libibverbs-dev librdmacm-dev"
# Good to have:
#   rdmacm-utils     — rping, ucmatose: does RDMA work at all?
#   numactl          — binds a test program to the CPU next to its card
#   infiniband-diags — ibstat, ibportstate, iblinkinfo
#   libib*-dev       — to build tools of one's own
#   python3-pyverbs  — RDMA from Python scripts
#   opensm           — InfiniBand subnet manager. For an InfiniBand network
#                      without one in its switches. Installed but turned off;
#                      one that was here before stays as it was.
#   mstflint         — firmware tools for NVIDIA/Mellanox cards
extra_packages="rdmacm-utils numactl infiniband-diags libibumad-dev libibmad-dev libibnetdisc-dev python3-pyverbs opensm mstflint"
core_packages="$needed_packages $dpdk_packages $extra_packages"

# v0.5.31: APT::Sandbox::User=root is needed when this runs from
# netgen-server.service (systemd blocks apt's change to its _apt user).
# --no-remove: apt stops rather than take a package away. --fix-missing: one
# file that can't be had must not stop the rest.
apt_quiet="-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -o APT::Sandbox::User=root -o Acquire::http::Timeout=30 -o DPkg::Lock::Timeout=600"
core_apt_cmd="DEBIAN_FRONTEND=noninteractive apt-get install -y $apt_quiet --no-remove --fix-missing"

# apt_run: an apt command that waits when another program installs packages.
source "$SCRIPT_DIR/apt_wait.sh"

# NVIDIA's package source can have another version than the one that is
# installed here: its files then give 404, or would replace the network software
# in use. install_checks.py knows where NVIDIA keeps the version that fits.
WORK="$(mktemp -d)"
ask_checks() {
    python3 "$SCRIPT_DIR/install_checks.py" "$@" 2>/dev/null || true
}
APT_SOURCES=""
while IFS= read -r line; do
    case "$line" in
        "SAY "*)     log_info "${line#SAY }" ;;
        "OPTIONS "*) APT_SOURCES="${line#OPTIONS }" ;;
    esac
done < <(ask_checks sources "$WORK")

RDMA_APT_LOG=/tmp/rdma_deps_install.log
APT_UPDATE_LOG=/tmp/rdma_apt_update.log
log_info "Updating the package lists (the apt log is $RDMA_APT_LOG)..."
# v0.5.369 (audit rdma-install-must-not-fail): one broken package source must
# not stop the install. The other sources still work.
APT_LOG="$APT_UPDATE_LOG"
(umask 077 && : > "$APT_LOG")
_apt_update_rc=0
APT_QUIET=1 apt_run "apt-get update -o APT::Sandbox::User=root -o Acquire::http::Timeout=30 $APT_SOURCES" || _apt_update_rc=$?
tail -3 "$APT_UPDATE_LOG"
if [[ $_apt_update_rc -ne 0 ]]; then
    log_warning "Not every package source of this server works. Going on with the others."
    # v0.5.369 (audit rdma-install-must-not-fail): say which one.
    { grep -E 'NO_PUBKEY|no longer signed|404 +Not Found|^E: ' "$APT_UPDATE_LOG" || true; } | sort -u | head -5
fi

# An InfiniBand network can depend on the opensm of this server.
opensm_was_there=0
if systemctl list-unit-files 2>/dev/null | grep -q '^opensm\.service' || \
       command -v opensm >/dev/null 2>&1; then
    opensm_was_there=1
fi

# Which packages are missing, and which of them can be installed without
# replacing or removing other software?
WANTED=""
LEFT_OUT=""
AGAIN=""
if [[ $REINSTALL -eq 1 ]]; then
    answer="$(ask_checks packages "$WORK" --again)"
else
    answer="$(ask_checks packages "$WORK")"
fi
if [[ "$answer" == INSTALL* ]]; then
    while IFS= read -r line; do
        case "$line" in
            "INSTALL "*) WANTED="${line#INSTALL }" ;;
            "AGAIN "*)   AGAIN="${line#AGAIN }" ;;
            "KEEP "*)
                line="${line#KEEP }"
                log_warning "${line%% *} stays as it is: ${line#* }" ;;
            "LEAVE "*)
                LEFT_OUT="$LEFT_OUT${line#LEAVE }"$'\n'
                line="${line#LEAVE }"
                log_warning "${line%% *} can't be installed: ${line#* }" ;;
        esac
    done <<< "$answer"
else
    WANTED="$core_packages"
fi

APT_LOG="$RDMA_APT_LOG"
(umask 077 && : > "$APT_LOG")
KEPT_BUSY=0           # another program was installing packages all the time
if [[ -z "$WANTED" ]]; then
    log_success "Nothing to install"
else
    log_info "Installing: $WANTED"
    # v0.5.369 (audit rdma-install-must-not-fail): all at once, else one by
    # one, so that one bad package can't stop the others.
    if ! apt_run "$core_apt_cmd $APT_SOURCES $WANTED"; then
        KEPT_BUSY=$APT_LOCKED
        if [[ $KEPT_BUSY -eq 0 ]]; then
            log_warning "Not everything could be installed at once. Trying the packages one by one..."
        fi
        for pkg in $WANTED; do
            if [[ $KEPT_BUSY -eq 1 ]]; then
                log_warning "Another program kept the package system of this server busy. Not installed: $pkg and what comes after it."
                break
            fi
            if ! apt_run "$core_apt_cmd $APT_SOURCES --no-install-recommends $pkg"; then
                KEPT_BUSY=$APT_LOCKED
                log_warning "$pkg could not be installed (see $RDMA_APT_LOG)"
            fi
        done
    fi
fi

# An InfiniBand network that uses the opensm of this server must not lose it.
if [[ -n "$AGAIN" ]] && systemctl is-active --quiet opensm.service 2>/dev/null && \
        [[ " $AGAIN" == *" opensm="* ]]; then
    log_info "opensm is at work here: not installed again."
    AGAIN="$(printf '%s\n' $AGAIN | grep -v '^opensm=' | tr '\n' ' ' || true)"
fi
AGAIN_FAILED=""
if [[ -n "${AGAIN// /}" ]]; then
    log_info "Installing again: $AGAIN"
    # --force-confmiss: brings back a settings file that was deleted. Without
    # --fix-missing apt says so when it could not get a file.
    again_cmd="${core_apt_cmd/ --fix-missing/} --reinstall -o Dpkg::Options::=--force-confmiss $APT_SOURCES"
    if ! apt_run "$again_cmd $AGAIN"; then
        log_warning "Not all of them could be installed again at once. Trying them one by one..."
        for pkg in $AGAIN; do
            if ! apt_run "$again_cmd $pkg"; then
                log_warning "${pkg%%=*} could not be installed again (see $RDMA_APT_LOG)"
                AGAIN_FAILED="$AGAIN_FAILED ${pkg%%=*}"
            fi
        done
    fi
elif [[ $REINSTALL -eq 1 && -z "$WANTED" ]]; then
    log_warning "No package could be installed again. Going on with the kernel modules."
    AGAIN_FAILED="all"
fi

# v0.5.28: opensm ships with an enabled-by-default service on some
# distros. On RoCE-only / Soft-RoCE / no-RDMA-hardware hosts, an
# unwanted opensm daemon is at best wasted memory, at worst takes
# over fabric management from a switch-resident SM. Disable + stop
# it; operators with native IB fabrics that need OpenSM can
# explicitly `systemctl enable --now opensm`.
if [[ "$opensm_was_there" -eq 1 ]]; then
    log_info "opensm was on this server before: left as it is."
elif systemctl list-unit-files 2>/dev/null | grep -q '^opensm\.service'; then
    if systemctl is-enabled opensm.service 2>/dev/null | grep -q 'enabled'; then
        log_info "Disabling opensm.service (operator must enable explicitly if needed)"
        systemctl disable --now opensm.service 2>&1 | tail -2 || true
    else
        log_info "opensm.service is installed but disabled (correct default)"
    fi
fi

# Since rdma-core 15 the files for NVIDIA/Mellanox cards are in libibverbs-dev.
# Older NVIDIA package sources have them in packages of their own.
mlx5_apt_cmd="$core_apt_cmd $APT_SOURCES libmlx5-dev libmlx4-dev"
if [[ ! -f /usr/include/infiniband/mlx5dv.h ]] && \
        apt-cache policy libmlx5-dev 2>/dev/null | grep -q 'Candidate: [0-9]'; then
    # v0.5.369 (audit rdma-install-must-not-fail): only good to have.
    if apt_run "$mlx5_apt_cmd"; then
        log_success "libmlx5-dev installed."
    else
        log_warning "libmlx5-dev install failed. RDMA tests work without it."
    fi
fi

hold_cancel     # the rest takes some seconds
# Step 2: load kernel modules
log_step "RDMA, part 2 of 4: Kernel modules"

# v0.5.28: expanded kernel module list.
#   ib_uverbs  — userspace verbs interface (libibverbs needs this)
#   rdma_cm    — kernel-side RDMA Connection Manager
#   rdma_ucm   — userspace bridge to rdma_cm (librdmacm needs this;
#                without it, ib_send_bw / rping / any RDMA-CM
#                client call fails with EBADF on /dev/infiniband/rdma_cm)
#   ib_umad    — userspace MAD interface (ibstat / ibportstate
#                use this)
#   iw_cm      — iWARP connection manager. Mostly harmless on hosts
#                without iWARP hardware (Chelsio, Intel-some); load
#                anyway so the userspace stack is universal.
rdma_modules=("ib_uverbs" "rdma_cm" "rdma_ucm" "ib_umad" "iw_cm")
# v0.5.369 (audit rdma-install-must-not-fail): track load count
# so we can report "N/M modules loaded" at the end — matches the
# summary shape the admin console's RDMA card renders.
_mods_loaded=0
_mods_total=${#rdma_modules[@]}
for mod in "${rdma_modules[@]}"; do
    if lsmod 2>/dev/null | awk '{print $1}' | grep -qx "$mod"; then
        log_success "$mod already loaded"
        _mods_loaded=$((_mods_loaded + 1))
    elif modprobe "$mod" 2>/dev/null; then
        log_success "$mod loaded"
        _mods_loaded=$((_mods_loaded + 1))
    else
        log_warning "modprobe $mod failed (kernel may not have it)"
    fi
done
log_info "RDMA kernel modules: ${_mods_loaded}/${_mods_total} loaded"

# Persist module loading across reboots.
# v0.5.62 (audit M9): pre-fix the script skipped this write
# entirely when the file already existed — so an upgrade from
# v0.5.27 (which had only "ib_uverbs rdma_cm ib_umad") to v0.5.28+
# (which added "rdma_ucm" + "iw_cm" to the array above) NEVER
# refreshed the boot-time module list. Step 2's modprobe loop
# still loaded everything for the current session, but on the
# next reboot rdma_ucm-needing tools (`ib_send_bw`, `rping`)
# failed with EBADF on /dev/infiniband/rdma_cm until the operator
# noticed and manually modprobe'd. Always rewrite the file —
# it's owned by us, ~80 bytes, and we know the canonical set.
modules_load_file="/etc/modules-load.d/netgen-rdma.conf"
desired_content=$( {
    echo "# netgen install_rdma.sh — auto-load RDMA modules at boot"
    printf '%s\n' "${rdma_modules[@]}"
} )
current_content=""
[[ -f "$modules_load_file" ]] && current_content=$(cat "$modules_load_file" 2>/dev/null || true)
if [[ "$desired_content" != "$current_content" ]]; then
    log_info "Updating $modules_load_file with current RDMA module set"
    if mkdir -p "${modules_load_file%/*}" 2>/dev/null && \
            { printf '%s\n' "$desired_content" > "$modules_load_file"; } 2>/dev/null; then
        log_success "Wrote $modules_load_file"
    else
        log_warning "Could not write $modules_load_file. After a reboot the modules have to be loaded again."
    fi
else
    log_info "$modules_load_file already matches current module set"
fi

# Step 3: enable rdma-core service
log_step "RDMA, part 3 of 4: Service"

if systemctl list-unit-files 2>/dev/null | grep -q '^rdma-hw\.target'; then
    if systemctl enable rdma-hw.target 2>&1 | tail -3; then
        log_success "rdma-hw.target enabled"
    else
        log_warning "Failed to enable rdma-hw.target (rdma-core may not be systemd-managed)"
    fi
elif systemctl list-unit-files 2>/dev/null | grep -q '^rdma\.service'; then
    if systemctl enable --now rdma.service 2>&1 | tail -3; then
        log_success "rdma.service enabled + started"
    else
        log_warning "Failed to enable rdma.service"
    fi
else
    log_info "No rdma systemd unit found (Ubuntu 24.04 doesn't ship one)"
    log_info "Userspace ib_verbs works via the kernel modules loaded above."
fi

# Step 4: verify
log_step "RDMA, part 4 of 4: Check"

if command -v ibv_devices >/dev/null 2>&1; then
    log_info "RDMA devices of this server:"
    # Only a look: it can fail on a server without a card.
    ibv_devices 2>&1 || log_warning "ibv_devices could not list them"
    dev_count=$({ ibv_devices 2>/dev/null || true; } | awk 'NR>2 && /[a-z_]/' | wc -l | tr -d ' ')
    if [[ "$dev_count" -gt 0 ]]; then
        log_success "Found $dev_count RDMA device(s)."
    else
        log_warning "No RDMA device was found. The server has no card for RDMA, or its driver is not loaded."
    fi
fi

# Why a package is missing, from the check before the install.
why_left_out() {
    local why
    why="$(printf '%s' "$LEFT_OUT" | sed -n "s/^$1 //p" | head -1)"
    if [[ -z "$why" && $KEPT_BUSY -eq 1 ]]; then
        why="another program was installing packages on this server all the time, try again when it has finished"
    fi
    echo "${why:-see the apt log $RDMA_APT_LOG}"
}

# v0.5.369 (audit rdma-install-must-not-fail): the install goes on whatever is
# missing. But what counts is what is here now, and the user has to be told.
lost=""
command -v ibv_devices >/dev/null 2>&1 || lost="$lost ibverbs-utils"
command -v ib_send_bw >/dev/null 2>&1 || lost="$lost perftest"
if [[ -n "$lost" ]]; then
    RESULT_REASON="Not installed:"
    for pkg in $lost; do
        RESULT_REASON="$RESULT_REASON $pkg ($(why_left_out "$pkg")),"
    done
    RESULT_REASON="${RESULT_REASON%,}."
    if [[ " $lost " == *" perftest "* ]]; then
        RESULT_REASON="$RESULT_REASON RDMA tests can't run without it."
    else
        RESULT_REASON="$RESULT_REASON RDMA tests can run, but netgen can't show what the cards can do."
    fi
    log_step "RDMA Is Not Ready"
    log_info "Kernel modules: ${_mods_loaded}/${_mods_total} loaded"
    log_error "$RESULT_REASON"
    exit 1
fi

RESULT_STATE="ok"
RESULT_REASON=""
if [[ ! -f /usr/include/infiniband/verbs.h || ! -f /usr/include/rdma/rdma_cma.h ]]; then
    RESULT_REASON="RDMA tests can run. DPDK can't be built for NVIDIA cards yet: libibverbs-dev is missing ($(why_left_out libibverbs-dev))."
elif [[ ${_mods_loaded} -lt ${_mods_total} ]]; then
    RESULT_REASON="The tools are installed, but the kernel of this server has not all RDMA modules (${_mods_loaded} of ${_mods_total}). On cloud images they are in the package linux-modules-extra-$(uname -r)."
fi
if [[ -z "$RESULT_REASON" && "$AGAIN_FAILED" == "all" ]]; then
    RESULT_REASON="The RDMA tools work, but no package could be installed again. The log says why."
elif [[ -z "$RESULT_REASON" && -n "$AGAIN_FAILED" ]]; then
    RESULT_REASON="The RDMA tools work. Not installed again:$(printf '%s' "$AGAIN_FAILED" | sed 's/ /, /g; s/^,//')."
fi
log_step "RDMA Is Ready"
log_success "The test tools are installed (ib_send_bw, ib_write_bw, ib_read_bw)."
log_info "Kernel modules: ${_mods_loaded}/${_mods_total} loaded"
if [[ -n "$RESULT_REASON" ]]; then log_warning "$RESULT_REASON"; fi
exit 0
