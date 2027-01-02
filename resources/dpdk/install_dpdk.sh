#!/bin/bash
# =============================================================================
# install_dpdk.sh - DPDK Installation Script
# =============================================================================
# Installs what netgen needs to send and receive with DPDK: build tools and
# libraries, DPDK itself, netgen's tx_worker and rx_worker, hugepages and the
# VFIO drivers. A DPDK that is already here is used when it works.
#
# --auto asks nothing. It is also used when there is no terminal to ask on. It
# leaves alone what can cut a server off or break other software on it: it hands
# no network card to DPDK, doesn't touch the boot settings, doesn't reboot, and
# installs no package that would remove, downgrade or replace another one. What
# is left to do is listed at the end.
#
# The last line of the output always says how it ended:
#   DPDK-RESULT ok|failed|no-internet|skipped reason=<one sentence>
# The sentence is shown on its own, and after "DPDK: not ready, because ".
# "ok" can have a reason too: a card of this server that DPDK can't use yet.
#
# With an NVIDIA/Mellanox card DPDK needs the RDMA files first. --with-rdma sets
# RDMA up when they are missing (install_rdma.sh).
# Exit code: 0 DPDK is ready to use, 3 no internet, 4 only the packages were
# installed (--skip-build), 75 ready after a reboot (only when run by hand),
# anything else: DPDK is not ready.
# =============================================================================

set -euo pipefail
# The ERR trap below must also see what fails inside functions.
set -E

# Colours only for a person at a terminal: in a log file they are noise.
if [[ -t 1 ]]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    BLUE='\033[0;34m'
    NC='\033[0m' # No Color
else
    RED='' GREEN='' YELLOW='' BLUE='' NC=''
fi

# v0.5.371 (audit install-dpdk-must-not-fail): state of every part, shown
# at the end and when the script is stopped.
NETGEN_DPDK_STATUS=(
    "source_ready=unknown"
    "deps_ready=unknown"
    "dpdk_built=unknown"
    "tx_worker_built=unknown"
    "rx_worker_built=unknown"
    "hugepages_configured=unknown"
    "iommu_configured=unknown"
    "vfio_ready=unknown"
)
_netgen_dpdk_set() {
    local key="$1" val="$2"
    local i
    for i in "${!NETGEN_DPDK_STATUS[@]}"; do
        if [[ "${NETGEN_DPDK_STATUS[$i]}" == "${key}="* ]]; then
            NETGEN_DPDK_STATUS[$i]="${key}=${val}"
            return
        fi
    done
}

# How it ended, for the last line of the output.
RESULT_STATE="failed"
FAIL_REASON=""
OK_NOTE=""            # DPDK works, but not with every card of this server
RDMA_NOTE=""          # DPDK works, but not all of the RDMA tools could be installed
INSTALLING=0          # 1 once the work starts: --help needs no result line
SUMMARY_DONE=0
CURRENT_STEP="the start"
LAST_ERR_CMD=""
LAST_ERR_RC=0
LAST_ERR_LINE=0

# fail STATE REASON: remember why DPDK is not ready, and say it.
fail() {
    RESULT_STATE="$1"
    FAIL_REASON="$2"
    log_error "$2"
}

# What is left for the user to do, in plain words, for the end of the output.
TODO=()
add_todo() {
    TODO+=("$1")
}

# v0.5.371 (audit install-dpdk-must-not-fail): Ctrl-C, or a stop by the
# installer, must end the script and still say where it was. The EXIT trap
# prints the state of every part (NETGEN_DPDK_STATUS).
_netgen_dpdk_trap() {
    local sig="$1" code="$2"
    FAIL_REASON="The DPDK installation was stopped (signal $sig) at: $CURRENT_STEP. Run it again to go on."
    RESULT_STATE="failed"
    exit "$code"
}
trap '_netgen_dpdk_trap INT 130'  INT
trap '_netgen_dpdk_trap TERM 143' TERM

# The script must never end without a reason, whatever command failed.
_netgen_dpdk_on_exit() {
    local rc=$?
    trap - EXIT ERR INT TERM
    set +eE
    if [[ -n "${SOURCES_DIR:-}" ]]; then rm -rf "$SOURCES_DIR"; fi
    if [[ -n "${APT_PART:-}" ]]; then rm -f "$APT_PART"; fi
    if declare -F allow_cancel >/dev/null; then allow_cancel; fi
    [[ $INSTALLING -eq 1 ]] || exit "$rc"
    if [[ $rc -eq 0 || $rc -eq 75 ]]; then
        RESULT_STATE="ok"
        FAIL_REASON="${OK_NOTE:-$RDMA_NOTE}"
    else
        [[ "$RESULT_STATE" == "ok" ]] && RESULT_STATE="failed"
        if [[ -z "$FAIL_REASON" ]]; then
            FAIL_REASON="The DPDK installation stopped at: $CURRENT_STEP. This command ended with code $LAST_ERR_RC: $LAST_ERR_CMD"
            log_error "$FAIL_REASON (line $LAST_ERR_LINE of install_dpdk.sh)"
        fi
        [[ $SUMMARY_DONE -eq 1 ]] || (step_summary)
        [[ "$RESULT_STATE" == "no-internet" ]] && rc=3
    fi
    # One line, whatever the reason holds.
    FAIL_REASON="$(printf '%s' "$FAIL_REASON" | tr '\r\n\t' '   ')"
    echo "DPDK-RESULT $RESULT_STATE reason=$FAIL_REASON"
    exit "$rc"
}
trap 'LAST_ERR_RC=$? LAST_ERR_CMD=$BASH_COMMAND LAST_ERR_LINE=$LINENO' ERR
trap '_netgen_dpdk_on_exit' EXIT

# Script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# A service or a detached install gives no HOME, TERM or full PATH. git, pip and
# meson read HOME, so it is exported and not only set here.
: "${HOME:=/root}"
: "${TERM:=dumb}"
export HOME TERM
export PATH="$PATH:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

DPDK_DIR="${DPDK_DIR:-/opt/dpdk-build}"
# Only this folder is ours to clean up. One given with --dpdk-dir is not.
OWN_DPDK_DIR="/opt/dpdk-build"
# DPDK 23.11. On Ubuntu after 24.04 its maintenance version, which has the same
# ABI: 23.11 itself can't be compiled there, two of its network drivers define
# types that the system defines now too. dpdk_version() in install_checks.py
# says the same.
DPDK_VERSION="23.11"
DPDK_REPO="dpdk"
UBUNTU="$(sed -n 's/^ID="\{0,1\}ubuntu"\{0,1\}$/yes/p' /etc/os-release 2>/dev/null || true)"
UBUNTU="${UBUNTU:+$(sed -n 's/^VERSION_ID="\{0,1\}\([0-9]*\)\..*/\1/p' /etc/os-release)}"
if [[ "${UBUNTU:-0}" -gt 24 ]]; then
    DPDK_VERSION="23.11.8"
    DPDK_REPO="dpdk-stable"
fi
AUTO_MODE="${AUTO_MODE:-0}"
SKIP_BUILD="${SKIP_BUILD:-0}"
REBUILD=0
WORKERS_ONLY=0
WITH_RDMA=0
MULTIARCH="$(uname -m)-linux-gnu"
# pkg-config folder of the DPDK in use; empty while there is none.
DPDK_PC=""
# 1 when a program needs no build: it was just built, or the one that is here fits.
TX_WORKER_DONE=0
RX_WORKER_DONE=0
# Ours, on a server where somebody else's DPDK has the usual place.
OWN_DPDK_PREFIX="/opt/netgen-dpdk"
# From what the programs and the DPDK in /usr/local were made.
STAMP_DIR=/usr/local/share/netgen
APT_LOG=/tmp/dpdk_deps_install.log

# Helper functions
log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[✓]${NC} $1"
}

log_warning() {
    echo -e "${YELLOW}[!]${NC} $1"
}

log_error() {
    echo -e "${RED}[✗]${NC} $1"
}

log_step() {
    CURRENT_STEP="$1"
    echo ""
    echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
    echo -e "${BLUE}  $1${NC}"
    echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
}

# Check if running as root
check_root() {
    if [[ "$(id -u)" != "0" ]]; then
        fail failed "This script must be run as root (use sudo)."
        exit 1
    fi
}

# v0.3.11: packages are installed with apt only. Say so at once on another
# distribution instead of failing later with "apt-get: command not found".
check_supported_distro() {
    local id="" id_like=""
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        id="${ID:-}"
        id_like="${ID_LIKE:-}"
    fi
    case "$id" in
        ubuntu|debian)
            log_info "Detected ${PRETTY_NAME:-$id} — supported."
            return 0
            ;;
        "")
            log_info "Could not read /etc/os-release. Going on as for Ubuntu."
            return 0
            ;;
    esac
    # Some downstream Debian derivatives set ID_LIKE=debian.
    case "$id_like" in
        *debian*|*ubuntu*)
            log_info "Detected ${PRETTY_NAME:-$id} (Debian-family) — supported."
            return 0
            ;;
    esac
    fail failed "netgen can install DPDK only on Ubuntu and Debian. This server runs ${PRETTY_NAME:-$id}."
    log_info "To do it by hand: install DPDK and its build packages with the package"
    log_info "manager of this server (RHEL/Fedora: dpdk-devel pkgconf-pkg-config meson"
    log_info "ninja-build numactl-devel elfutils-libelf-devel libpcap-devel rdma-core-devel),"
    log_info "then run this script with --workers-only."
    exit 1
}

# Ask only when somebody can answer. When the input ends, the default counts.
prompt_yes_no() {
    local prompt="$1"
    local default="${2:-y}"
    local hint="Y/n"
    local response
    [[ "$default" == "y" ]] || hint="y/N"

    if [[ "$AUTO_MODE" == "1" ]]; then
        echo "$default"
        return
    fi

    while true; do
        read -r -p "$prompt [$hint]: " response || response=""
        response="${response:-$default}"
        case "$response" in
            [Yy]* ) echo "y"; return;;
            [Nn]* ) echo "n"; return;;
            # The caller reads stdout: this line is for the person.
            * ) echo "Please answer yes or no." >&2;;
        esac
    done
}

# Prompt for input with default
prompt_input() {
    local prompt="$1"
    local default="$2"
    local response

    if [[ "$AUTO_MODE" == "1" ]]; then
        echo "$default"
        return
    fi

    read -r -p "$prompt [$default]: " response || response=""
    echo "${response:-$default}"
}

# ─── what is on this server ──────────────────────────────────────────────────

# pkg-config folders of every DPDK found here: netgen's own first, then the
# usual places. /opt/mellanox/dpdk is the one that comes with NVIDIA DOCA.
dpdk_pc_dirs() {
    local d
    for d in "$OWN_DPDK_PREFIX/lib/$MULTIARCH" "$OWN_DPDK_PREFIX/lib64" \
             "/usr/local/lib/$MULTIARCH" /usr/local/lib /usr/local/lib64 \
             "/usr/lib/$MULTIARCH" /usr/lib64 \
             "/opt/mellanox/dpdk/lib/$MULTIARCH" /opt/mellanox/dpdk/lib64; do
        if [[ -f "$d/pkgconfig/libdpdk.pc" ]]; then
            echo "$d/pkgconfig"
        fi
    done
    return 0
}

# The library folder that belongs to a pkg-config folder.
dpdk_libdir() {
    dirname "$(dirname "$(readlink -f "$1/libdpdk.pc")")"
}

dpdk_version() {
    sed -n 's/^Version: *//p' "$1/libdpdk.pc" 2>/dev/null || true
}

# A DPDK that somebody else put into a usual place. Ours is known there by the
# note that the build leaves, or it is a link of ours to one in /opt.
other_dpdk_here() {
    local d pc
    while IFS= read -r d; do
        pc="$d/libdpdk.pc"
        case "$d" in /opt/*) continue ;; esac
        case "$(readlink "$pc" || true)" in /opt/netgen-dpdk/*|/opt/mellanox/dpdk/*) continue ;; esac
        if [[ "$(cksum < "$pc")" == "$(cat "$STAMP_DIR/dpdk.installed" 2>/dev/null || true)" ]]; then
            continue
        fi
        return 0
    done < <(dpdk_pc_dirs)
    return 1
}

# Can this DPDK drive an NVIDIA/Mellanox card?
dpdk_has_mlx5() {
    local libdir f
    libdir="$(dpdk_libdir "$1")"
    for f in "$libdir"/librte_net_mlx5.* "$libdir"/dpdk/pmds-*/librte_net_mlx5.*; do
        if [[ -e "$f" ]]; then return 0; fi
    done
    return 1
}

# An Ethernet card. One in InfiniBand mode (class 0x0207) is no port for netgen.
mellanox_card_present() {
    local dev
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" ]] || continue
        if [[ "$(cat "$dev/vendor")" == "0x15b3" && "$(cat "$dev/class")" == 0x0200* ]]; then return 0; fi
    done
    return 1
}

# A card that DPDK can only use after it was handed to vfio-pci.
vfio_card_present() {
    local dev
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" ]] || continue
        [[ "$(cat "$dev/class")" == 0x02* ]] || continue
        case "$(cat "$dev/vendor")" in
            0x8086|0x14e4) return 0 ;;
        esac
    done
    return 1
}

# Files that a DPDK build needs to include the driver for NVIDIA/Mellanox cards.
mlx5_build_files_present() {
    [[ -f /usr/include/infiniband/mlx5dv.h ]]
}

RDMA_FIRST="Press 'Install RDMA tools' in the admin console, or 'Setup RDMA' in the client"

set_up_rdma_first() {
    local out reason state
    log_info "Setting up RDMA first..."
    out="$(mktemp)"
    # fd 9 is the lock of this script: a service that a package starts must not
    # keep it.
    bash "$SCRIPT_DIR/install_rdma.sh" --auto </dev/null 2>&1 9>&- | tee "$out" || true
    reason="$(sed -n 's/^RDMA-RESULT [a-z]* reason=//p' "$out" | tail -1)"
    state="$(sed -n 's/^RDMA-RESULT \([a-z]*\) reason=.*/\1/p' "$out" | tail -1)"
    rm -f "$out"
    if mlx5_build_files_present; then
        if [[ "$state" == "ok" ]]; then
            log_success "RDMA is set up. Going on with DPDK."
        else
            RDMA_NOTE="Not all of the RDMA tools could be installed. ${reason:-The reason is in the log.} To try it again: the button for the RDMA tools in the admin console, or 'Setup RDMA' in the client."
            add_todo "$RDMA_NOTE"
            log_warning "The RDMA files that DPDK needs are here, but not all of the RDMA tools. Going on with DPDK."
        fi
        return 0
    fi
    fail failed "DPDK needs the RDMA files (libibverbs-dev) for the NVIDIA/Mellanox card of this server, and they could not be installed. ${reason:-The reason is in the log.}"
    return 1
}

# Building takes 10-40 minutes. Without the RDMA files the result can't drive an
# NVIDIA/Mellanox card, and all of it has to be done again after RDMA was set up.
# So do that first, or say it before the build. A person who wants DPDK for other
# cards can go on.
check_rdma_before_build() {
    if [[ -n "$DPDK_PC" || "$SKIP_BUILD" == "1" ]]; then return 0; fi
    if ! mellanox_card_present || mlx5_build_files_present; then return 0; fi
    log_info "This server has an NVIDIA/Mellanox card. DPDK can only use it when it is built after RDMA was set up."
    if [[ "$AUTO_MODE" != "1" && "$WITH_RDMA" != "1" ]] \
            && [[ $(prompt_yes_no "Set up RDMA now?" y) == "y" ]]; then
        WITH_RDMA=1
    fi
    if [[ "$WITH_RDMA" == "1" ]]; then
        set_up_rdma_first
        return
    fi
    if [[ "$AUTO_MODE" != "1" ]] \
            && [[ $(prompt_yes_no "Build DPDK now, only for the other cards of this server?" n) == "y" ]]; then
        return 0
    fi
    fail failed "RDMA has to be set up first, or DPDK can't use the NVIDIA/Mellanox card of this server. $RDMA_FIRST, then install DPDK."
    if vfio_card_present; then
        log_info "To build DPDK only for the other cards, run this without --auto: sudo bash $SCRIPT_DIR/install_dpdk.sh"
    fi
    return 1
}

# Sets DPDK_PC to the DPDK to use, or to nothing when one must be built.
choose_installed_dpdk() {
    local d fallback=""
    DPDK_PC=""
    if [[ "$REBUILD" == "1" ]]; then return 0; fi
    while IFS= read -r d; do
        if mellanox_card_present && ! dpdk_has_mlx5 "$d"; then
            if [[ -z "$fallback" ]]; then fallback="$d"; fi
            continue
        fi
        DPDK_PC="$d"
        return 0
    done < <(dpdk_pc_dirs)
    # None of them can drive the NVIDIA card. A new build only helps when the
    # files for that driver are here by now.
    if [[ -n "$fallback" ]] && ! mlx5_build_files_present; then
        DPDK_PC="$fallback"
    fi
    return 0
}

# Say which DPDK is here, and what a different version means.
check_dpdk_installed() {
    choose_installed_dpdk
    if [[ -z "$DPDK_PC" ]]; then return 1; fi
    local version target_major_minor="23.11"
    version="$(dpdk_version "$DPDK_PC")"
    log_success "DPDK is already installed: version ${version:-unknown} in $(dpdk_libdir "$DPDK_PC")"
    if [[ -n "$version" && "$version" != "$target_major_minor"* ]]; then
        log_info "netgen is tested with DPDK $target_major_minor. This one is used if tx_worker can be built with it and starts (same ABI)."
    fi
    return 0
}

have_source() {
    [[ -f "$DPDK_DIR/meson.build" && -d "$DPDK_DIR/lib" ]] && ! source_does_not_build
}

# 23.11 in our own folder, where only the maintenance version can be compiled:
# left there by an install that failed.
source_does_not_build() {
    [[ "$DPDK_DIR" == "$OWN_DPDK_DIR" && "$DPDK_VERSION" != "23.11" ]] \
        && [[ "$(cat "$DPDK_DIR/VERSION" 2>/dev/null || true)" == "23.11.0" ]]
}

pkg_installed() {
    local state
    state="$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null || true)"
    # "hold ok installed" is a package that the user keeps at its version.
    [[ "$state" == *" ok installed" ]]
}

# True when a build dependency is here, from a package or in another way.
have_dep() {
    case "$1" in
        meson)       if command -v meson >/dev/null 2>&1; then return 0; fi ;;
        ninja-build) if command -v ninja >/dev/null 2>&1; then return 0; fi ;;
        pkg-config)  if command -v pkg-config >/dev/null 2>&1; then return 0; fi ;;
        git)         if command -v git >/dev/null 2>&1; then return 0; fi ;;
        python3-pyelftools)
            if python3 -c "import elftools" 2>/dev/null; then return 0; fi ;;
    esac
    pkg_installed "$1"
}

# The packages without which nothing can be built. With a DPDK that is already
# here, only netgen's own programs are built: that needs less.
missing_essentials() {
    local pkg out=""
    for pkg in build-essential meson ninja-build pkg-config libnuma-dev libelf-dev python3-pyelftools; do
        case "$pkg" in
            libelf-dev|python3-pyelftools)
                if [[ -n "$DPDK_PC" ]]; then continue; fi ;;
        esac
        if ! have_dep "$pkg"; then out="$out $pkg"; fi
    done
    echo "${out# }"
}

# ─── internet ────────────────────────────────────────────────────────────────

# host:port of a web address; "local" for a package source on this server.
uri_site() {
    local uri="$1" rest port=80
    case "$uri" in
        # Also a list of mirrors in a file: only apt can tell what is in it.
        file:*|copy:*|cdrom:*|*:/[!/]*) echo local; return ;;
        *https*://*) port=443 ;;
    esac
    rest="${uri#*://}"
    rest="${rest%%/*}"
    rest="${rest##*@}"
    case "$rest" in
        \[*\]:*) port="${rest##*:}"; rest="${rest%:*}" ;;
        \[*\])   ;;
        *:*)     port="${rest##*:}"; rest="${rest%:*}" ;;
    esac
    rest="${rest#[}"
    rest="${rest%]}"
    if [[ -n "$rest" ]]; then echo "$rest:$port"; fi
}

# Where apt gets its packages. Behind a proxy only the proxy has to answer.
apt_sites() {
    local proxy uri
    proxy="$(apt-config dump 2>/dev/null \
        | sed -n 's/^Acquire::http[s]*::Proxy "\(..*\)";$/\1/p' | tail -1 || true)"
    [[ -n "$proxy" ]] || proxy="${http_proxy:-${https_proxy:-}}"
    if [[ -n "$proxy" && "$proxy" != "DIRECT" ]]; then
        uri_site "$proxy"
        return 0
    fi
    uri="$(apt-get indextargets --format '$(URI)' 2>/dev/null || true)"
    if [[ -z "$uri" ]]; then
        # A new server has no package lists yet, and indextargets then prints
        # nothing. This only prints what an update would get.
        uri="$(apt-get update -o APT::Sandbox::User=root --print-uris 2>/dev/null \
            | sed -n "s/^'\([^']*\)'.*/\1/p" || true)"
    fi
    sort -u <<<"$uri" | while IFS= read -r uri; do uri_site "$uri"; done | sort -u
}

source_sites() {
    local proxy="${https_proxy:-${HTTPS_PROXY:-}}"
    [[ -n "$proxy" ]] || proxy="$(git config --get http.proxy 2>/dev/null || true)"
    if [[ -n "$proxy" ]]; then
        uri_site "$proxy"
    else
        echo dpdk.org:443
        echo github.com:443
    fi
}

# True when one of the host:port pairs answers. All are tried at once, so a
# server without internet is known in seconds and not after minutes of apt.
any_site_answers() {
    local site dir answered=1 probe
    dir="$(mktemp -d)"
    # The second one is for a server whose IPv6 leads nowhere: the first would
    # wait for the IPv6 address until its time is up.
    local probes=(
        'exec 3<>"/dev/tcp/$0/$1"'
        'read -r ip _ < <(getent ahostsv4 "$0") && exec 3<>"/dev/tcp/$ip/$1"'
    )
    for site in "$@"; do
        if [[ "$site" == "local" ]]; then
            : > "$dir/ok"
            continue
        fi
        for probe in "${probes[@]}"; do
            (
                if timeout 6 bash -c "$probe" "${site%:*}" "${site##*:}" >/dev/null 2>&1; then
                    : > "$dir/ok"
                fi
            ) &
        done
    done
    wait
    if [[ -e "$dir/ok" ]]; then answered=0; fi
    rm -rf "$dir"
    return $answered
}

PACKAGES_REACHABLE=""
packages_reachable() {
    local sites
    if [[ -z "$PACKAGES_REACHABLE" ]]; then
        sites="$(apt_sites)"
        PACKAGES_REACHABLE=no
        # shellcheck disable=SC2086
        if any_site_answers $sites; then PACKAGES_REACHABLE=yes; fi
    fi
    [[ "$PACKAGES_REACHABLE" == "yes" ]]
}

SOURCE_REACHABLE=""
source_reachable() {
    local sites
    if [[ -z "$SOURCE_REACHABLE" ]]; then
        sites="$(source_sites)"
        SOURCE_REACHABLE=no
        # shellcheck disable=SC2086
        if any_site_answers $sites; then SOURCE_REACHABLE=yes; fi
    fi
    [[ "$SOURCE_REACHABLE" == "yes" ]]
}

# Is there anything to download, and can it be downloaded?
check_internet() {
    local missing
    if [[ $TX_WORKER_DONE -eq 1 ]]; then
        log_success "DPDK and netgen's sender are already here: no download needed"
        return 0
    fi
    missing="$(missing_essentials)"
    if [[ -n "$missing" ]]; then
        log_info "Packages to download: $missing"
        if ! packages_reachable; then
            fail no-internet "This server has no internet access, and DPDK needs packages that are not here: $missing."
            return 1
        fi
        log_success "The package servers can be reached"
    fi
    if [[ -z "$DPDK_PC" && "$SKIP_BUILD" != "1" ]] && ! have_source; then
        log_info "DPDK itself has to be downloaded"
        if ! source_reachable; then
            fail no-internet "This server can't reach dpdk.org or github.com, and DPDK is not here."
            return 1
        fi
        log_success "The DPDK download site can be reached"
    fi
    if [[ -z "$missing" ]] && { [[ -n "$DPDK_PC" ]] || have_source; }; then
        log_success "Everything needed is already here: no download"
    fi
    return 0
}

# ─── packages ────────────────────────────────────────────────────────────────

# apt_run: an apt command that waits when another program installs packages.
APT_LOCK_WAIT=600
source "$SCRIPT_DIR/apt_wait.sh"

APT_UPDATED=0
apt_refresh() {
    if [[ $APT_UPDATED -eq 1 ]]; then return 0; fi
    APT_UPDATED=1
    find_package_sources
    log_info "Updating package lists..."
    local MAX_RETRIES=2 RETRY_COUNT=0 APT_UPDATE_SUCCESS=0
    # The exit code of apt decides, not its text: that changes between versions.
    while [[ $RETRY_COUNT -lt $MAX_RETRIES ]]; do
        if apt_run "apt-get update -o APT::Sandbox::User=root --option Acquire::http::Timeout=30 --option Acquire::ftp::Timeout=30 $APT_SOURCES"; then
            APT_UPDATE_SUCCESS=1
            break
        fi
        if [[ $APT_LOCKED -eq 1 ]]; then break; fi
        RETRY_COUNT=$((RETRY_COUNT + 1))
        if [[ $RETRY_COUNT -lt $MAX_RETRIES ]]; then
            log_info "Updating the package lists failed. Trying again in 5 seconds..."
            sleep 5
        fi
    done
    if [[ $APT_UPDATE_SUCCESS -eq 1 ]]; then return 0; fi
    if [[ $APT_LOCKED -eq 1 ]]; then
        log_info "Another program still holds the package lists. Going on with the lists that are here."
        return 0
    fi
    # Often one unrelated package source is broken. The others still work.
    log_info "Not every package source of this server answered. Going on with the lists that are here."
    if grep -c -E 'NO_PUBKEY|no longer signed|404 +Not Found' "$APT_LOG" >/dev/null 2>&1; then
        log_info "These sources don't work (not needed for DPDK):"
        { grep -E 'NO_PUBKEY|no longer signed|404 +Not Found' "$APT_LOG" || true; } | sort -u | tail -5
    fi
    return 0
}

# Looks at an install before it is done. Returns 0 when it only adds packages
# (or updates a library they need). Else APT_HARM says what it would do to
# this server; it is empty when apt can't do the install at all.
#
# NVIDIA's network software (DOCA/OFED) brings its own rdma-core and libibverbs.
# Ubuntu's packages would push them out and take the cards down with them.
APT_HARM=""
apt_install_is_safe() {
    local out rc=0
    APT_HARM=""
    out="$(LC_ALL=C; export LC_ALL; eval "$deps_install_cmd -s $1" </dev/null 2>&1)" || rc=$?
    APT_HARM="$(printf '%s\n' "$out" | awk '
        function add(what, name) { if (!seen[what name]++) list = list (list ? ", " : "") what " " name }
        /^Remv /                                          { add("remove", $2); next }
        /^The following packages will be REMOVED:/        { mode = "remove"; next }
        /^The following packages will be DOWNGRADED:/     { mode = "downgrade"; next }
        mode != "" && /^  /  { for (i = 1; i <= NF; i++) { sub(/\*$/, "", $i); add(mode, $i) } next }
                             { mode = "" }
        /^Inst / && $3 ~ /^\[/ {
            if ($2 ~ /mlnx|mlx|mellanox|mofed|ofed|doca|nvidia|cuda|rdma|ibverbs|ibumad|ibnetdisc|infiniband|^ucx|dpdk|^librte/ ||
                $3 ~ /mlnx|mofed|doca/) add("replace", $2)
        }
        END { print list }')"
    [[ $rc -eq 0 && -z "$APT_HARM" ]]
}

# Installs what can be installed without harm: all at once, else one by one, so
# that a single bad package can't stop the others. REFUSED lists what was left
# out to protect the server.
REFUSED=""
install_packages() {
    local pkgs="$1" pkg
    REFUSED=""
    if apt_install_is_safe "$pkgs"; then
        if apt_run "$deps_install_cmd $pkgs"; then return 0; fi
        if [[ $APT_LOCKED -eq 1 ]]; then return 1; fi
        log_info "Not everything could be installed at once. Trying the packages one by one..."
    elif [[ -n "$APT_HARM" ]]; then
        log_info "Installing everything at once would change other software on this server ($APT_HARM). Trying the packages one by one, without the ones that do this..."
    else
        log_info "Not every package is available here. Trying them one by one..."
    fi
    for pkg in $pkgs; do
        if have_dep "$pkg"; then continue; fi
        if apt_install_is_safe "$pkg"; then
            apt_run "$deps_install_cmd $pkg" || log_info "$pkg could not be installed (see $APT_LOG)"
            if [[ $APT_LOCKED -eq 1 ]]; then return 1; fi
        elif [[ -n "$APT_HARM" ]]; then
            log_info "$pkg is left out: installing it would $APT_HARM."
            REFUSED="$REFUSED$pkg (would $APT_HARM) "
        else
            log_info "$pkg is not available from the package sources of this server"
        fi
    done
    return 0
}

# Why the packages in $1 are still missing, as one sentence for the user.
why_missing() {
    if [[ $APT_LOCKED -eq 1 ]]; then
        echo "Another program kept the package system of this server busy for $((APT_LOCK_WAIT / 60)) minutes (often the automatic updates). Try again later."
    elif grep -c 'dpkg was interrupted' "$APT_LOG" >/dev/null 2>&1; then
        echo "An earlier package install on this server was cut off. Run 'dpkg --configure -a' on it, then try again."
    elif [[ -n "$REFUSED" ]]; then
        echo "DPDK needs packages that would change other software on this server, so nothing was replaced: ${REFUSED% }."
    else
        echo "These packages could not be installed: $1. To try it by hand: apt-get install $1"
    fi
}

# ─── the steps ───────────────────────────────────────────────────────────────

# Free space in MB at a path, or at the nearest folder that exists.
free_mb() {
    local path="$1"
    while [[ ! -d "$path" && "$path" != "/" ]]; do path="$(dirname "$path")"; done
    df -Pk "$path" 2>/dev/null | awk 'NR == 2 { print int($4 / 1024) }' || true
}

# Two installs at once would fight over apt and over the build folders.
only_one_at_a_time() {
    if command -v flock >/dev/null 2>&1 && [[ -d /run && -w /run ]]; then
        exec 9>/run/netgen-install-dpdk.lock
        if ! flock -n 9; then
            fail failed "Another DPDK installation is already running on this server. Wait until it has finished."
            exit 1
        fi
    fi
}

# Step 1: Pre-flight checks
step_preflight() {
    log_step "Step 1: Pre-flight Checks"

    check_root
    # A distribution without apt fails here with a clear message, not later.
    check_supported_distro

    only_one_at_a_time

    log_info "Checking what is already here..."
    if check_dpdk_installed; then
        if [[ "$AUTO_MODE" != "1" ]] \
                && [[ $(prompt_yes_no "Build and install DPDK again?" n) == "y" ]]; then
            REBUILD=1
            DPDK_PC=""
        fi
    elif [[ "$REBUILD" == "1" ]]; then
        log_info "DPDK will be built again, as asked"
    elif [[ -n "$(dpdk_pc_dirs)" ]]; then
        log_info "The DPDK on this server can't drive its NVIDIA/Mellanox card. One that can has to be built."
    else
        log_info "DPDK is not installed yet"
    fi

    # Programs that fit are used as they are: on a server without build tools or
    # internet nothing is missing then. pkg-config is how the server finds DPDK.
    if [[ -n "$DPDK_PC" ]] && command -v pkg-config >/dev/null 2>&1; then
        if worker_is_current tx_worker; then
            log_success "netgen's DPDK sender is up to date and starts"
            TX_WORKER_DONE=1
        fi
        if worker_is_current rx_worker; then RX_WORKER_DONE=1; fi
    fi
    check_rdma_before_build

    # The build needs about 2 GB. /opt and /usr/local can be separate disks.
    local path avail low_space=0
    for path in / "/usr/local" "$DPDK_DIR"; do
        avail="$(free_mb "$path")"
        if [[ "$avail" =~ ^[0-9]+$ ]] && [[ $avail -lt 2048 ]]; then
            log_info "Only $avail MB free for $path (2048 MB are needed to build DPDK)"
            low_space=1
        fi
    done
    if [[ $low_space -eq 1 && -z "$DPDK_PC" && "$SKIP_BUILD" != "1" ]]; then
        if [[ "$AUTO_MODE" == "1" ]] || [[ $(prompt_yes_no "Continue anyway?" n) != "y" ]]; then
            fail failed "There is not enough free disk space to build DPDK: 2 GB are needed."
            exit 1
        fi
    elif [[ $low_space -eq 0 ]]; then
        log_success "Enough free disk space"
    fi

    check_internet
}

# Detect DPDK source location. Without anybody to ask, only our own folder
# counts: another DPDK tree on the server belongs to somebody else.
detect_dpdk_source() {
    local loc
    for loc in "$DPDK_DIR" "/opt/dpdk-build" "/opt/dpdk" "/usr/src/dpdk" "${HOME}/dpdk"; do
        if [[ -d "$loc" && -f "$loc/meson.build" ]]; then
            echo "$loc"
            return 0
        fi
        if [[ "$AUTO_MODE" == "1" ]]; then break; fi
    done
    return 0
}

# Step 2: Detect DPDK source
step_detect_dpdk_source() {
    log_step "Step 2: DPDK Source Detection"

    if [[ -n "$DPDK_PC" ]]; then
        log_info "Not needed: the DPDK that is already installed is used"
        _netgen_dpdk_set source_ready not_needed
        return 0
    fi
    if [[ "$SKIP_BUILD" == "1" ]]; then
        log_info "Not needed: DPDK is not built this time (--skip-build)"
        _netgen_dpdk_set source_ready not_needed
        return 0
    fi
    if have_source; then
        log_success "DPDK source found: $DPDK_DIR"
        _netgen_dpdk_set source_ready ok
        return 0
    fi

    log_info "Searching for DPDK source..."
    local detected
    detected="$(detect_dpdk_source)"
    if [[ -n "$detected" && "$detected" != "$DPDK_DIR" ]]; then
        log_success "DPDK source detected: $detected"
        DPDK_DIR="$detected"
        _netgen_dpdk_set source_ready ok
        return 0
    fi

    log_info "DPDK source not found: it has to be downloaded"
    DPDK_DIR="$(prompt_input "Folder for the DPDK source" "$DPDK_DIR")"
    if have_source; then
        _netgen_dpdk_set source_ready ok
        return 0
    fi
    if [[ $(prompt_yes_no "Clone DPDK from git?") != "y" ]]; then
        fail failed "There is no DPDK source to build from."
        exit 1
    fi
    step_clone_dpdk
}

# Step 3: Clone DPDK if needed
step_clone_dpdk() {
    log_step "Step 3: Cloning DPDK"

    local target_dir dpdk_name
    target_dir="$(dirname "$DPDK_DIR")"
    dpdk_name="$(basename "$DPDK_DIR")"

    log_info "Cloning DPDK to: $DPDK_DIR"
    _netgen_dpdk_set source_ready blocked

    # v0.5.371 (audit install-dpdk-must-not-fail): a minimal server has no
    # git. Install it instead of stopping here.
    if ! command -v git >/dev/null 2>&1; then
        log_info "git is missing: installing it"
        apt_refresh
        install_packages "git ca-certificates" || true
        if ! command -v git >/dev/null 2>&1; then
            fail failed "$(why_missing git)"
            return 1
        fi
    fi

    if ! mkdir -p "$target_dir" || ! cd "$target_dir"; then
        fail failed "The folder $target_dir can't be used for the DPDK source."
        return 1
    fi

    if [[ -e "$dpdk_name" ]]; then
        # A clone that was cut off can still hold everything.
        if [[ -d "$dpdk_name/.git" ]]; then
            (cd "$dpdk_name" && git checkout -f "v$DPDK_VERSION") >/dev/null 2>&1 || true
        fi
        if [[ -f "$dpdk_name/meson.build" && -d "$dpdk_name/lib" ]] && ! source_does_not_build; then
            cd "$SCRIPT_DIR"
            log_success "DPDK source ready (reused existing clone)"
            _netgen_dpdk_set source_ready ok
            return 0
        fi
        # Only our own folder is removed: --dpdk-dir can name anything.
        if [[ "$DPDK_DIR" == "$OWN_DPDK_DIR" ]]; then
            log_info "$DPDK_DIR holds no DPDK source that can be built here: removing it for a fresh download"
            rm -rf "$dpdk_name"
        elif [[ -n "$(ls -A "$dpdk_name" 2>/dev/null)" ]]; then
            fail failed "$DPDK_DIR is not empty and holds no DPDK source. Empty it or name another folder with --dpdk-dir."
            return 1
        fi
    fi

    if ! source_reachable; then
        fail no-internet "This server can't reach dpdk.org or github.com to download DPDK."
        return 1
    fi

    # v0.5.371 (audit install-dpdk-must-not-fail): several places and ways, as
    # a site can be blocked or slow. Small downloads first; the last one works
    # with web servers that only offer the whole history.
    # git must not ask for a password. The first tries also give up on a
    # download that crawls (under 200 kB/s for 30 s): dpdk.org needed ten
    # minutes where github.com needed seconds. If both are slow, it is the
    # network: then only a dead connection ends a try.
    export GIT_TERMINAL_PROMPT=0
    local _clone_ok=0 _clone_rc _try _limit
    local _shallow="git clone --depth 1 --branch v$DPDK_VERSION"
    local _clone_attempts=(
        "200000:30 $_shallow https://dpdk.org/git/$DPDK_REPO $dpdk_name"
        "200000:30 $_shallow https://github.com/DPDK/$DPDK_REPO.git $dpdk_name"
        "1000:60 $_shallow https://dpdk.org/git/$DPDK_REPO $dpdk_name"
        "1000:60 $_shallow https://github.com/DPDK/$DPDK_REPO.git $dpdk_name"
        "1000:60 git clone https://dpdk.org/git/$DPDK_REPO $dpdk_name"
    )
    for _try in "${_clone_attempts[@]}"; do
        _limit="${_try%% *}"
        _try="${_try#* }"
        log_info "clone: $_try"
        _clone_rc=0
        GIT_HTTP_LOW_SPEED_LIMIT="${_limit%:*}" GIT_HTTP_LOW_SPEED_TIME="${_limit#*:}" \
            $_try </dev/null || _clone_rc=$?
        if [[ $_clone_rc -eq 0 && -d "$dpdk_name/.git" ]]; then
            _clone_ok=1
            break
        fi
        log_info "This download failed or was too slow (code $_clone_rc). Trying another way..."
        rm -rf "$dpdk_name" 2>/dev/null || true
        sleep 5
    done

    if [[ $_clone_ok -ne 1 ]]; then
        fail failed "DPDK could not be downloaded from dpdk.org or github.com."
        log_info "Without access to them, put the source on this server yourself:"
        log_info "  1) Download https://fast.dpdk.org/rel/dpdk-$DPDK_VERSION.tar.xz on another computer"
        log_info "  2) Copy it here and unpack it into $DPDK_DIR"
        log_info "  3) Run this script again"
        return 1
    fi

    cd "$dpdk_name"
    git checkout "v$DPDK_VERSION" 2>/dev/null || true
    # Find a cut-off download now, not in the middle of the build.
    if [[ ! -f meson.build ]] || [[ ! -d lib ]]; then
        fail failed "The DPDK download in $DPDK_DIR is not complete. Run the installation again."
        return 1
    fi
    cd "$SCRIPT_DIR"
    log_success "DPDK cloned successfully"
    _netgen_dpdk_set source_ready ok
}

# Check if DPDK dependencies are installed (only says what it finds)
check_dpdk_dependencies() {
    local missing=0 dep

    log_info "Checking DPDK build dependencies..."
    for dep in meson ninja pkg-config gcc; do
        if command -v "$dep" >/dev/null 2>&1; then
            log_success "$dep found"
        else
            log_info "$dep not found"
            missing=1
        fi
    done
    for dep in libnuma-dev libelf-dev libpcap-dev; do
        if pkg_installed "$dep"; then
            log_success "$dep found"
        else
            log_info "$dep not found"
            missing=1
        fi
    done
    # The module and not the package: it can also come from pip.
    if python3 -c "import elftools" 2>/dev/null; then
        log_success "python3-pyelftools found (elftools module importable)"
    else
        log_info "python3-pyelftools not found (elftools module missing)"
        missing=1
    fi
    return $missing
}

# How packages are installed:
#  * --force-confdef / --force-confold: DEBIAN_FRONTEND alone doesn't stop
#    dpkg's own question about a changed configuration file.
#  * APT::Sandbox::User=root: started from the netgen-server service, apt may
#    not switch to its _apt user (systemd blocks setgroups) and every download
#    fails.
#  * --fix-missing: one file that a broken package source can't deliver must
#    not stop the rest.
#  * --no-remove: apt stops rather than take a package away.
apt_common="DEBIAN_FRONTEND=noninteractive apt-get install -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -o APT::Sandbox::User=root --option Acquire::http::Timeout=30 --option Acquire::ftp::Timeout=30"
deps_install_cmd="$apt_common --fix-missing --no-remove"

# NVIDIA's package source also has meson and ninja-build. It can point to another
# version than the one that is installed here, and then all its files give 404.
# install_checks.py knows where NVIDIA keeps the version that fits.
APT_SOURCES=""
SOURCES_DIR=""
find_package_sources() {
    local line
    if [[ -n "$SOURCES_DIR" ]]; then return 0; fi
    SOURCES_DIR="$(mktemp -d)"
    while IFS= read -r line; do
        case "$line" in
            "SAY "*)     log_info "${line#SAY }" ;;
            "OPTIONS "*) APT_SOURCES="${line#OPTIONS }" ;;
        esac
    done < <(python3 "$SCRIPT_DIR/install_checks.py" sources "$SOURCES_DIR" 2>/dev/null || true)
    if [[ -n "$APT_SOURCES" ]]; then
        apt_common="$apt_common $APT_SOURCES"
        deps_install_cmd="$deps_install_cmd $APT_SOURCES"
    fi
    return 0
}

# DPDK 23.11 apt dependency catalog (what each package is for), for
# deps_required and deps_optional below:
#
#   needed for every build:
#     build-essential, meson, ninja-build, pkg-config
#     libnuma-dev           — memory and CPU layout, needed by DPDK's core
#   needed to build DPDK itself:
#     libelf-dev, python3-pyelftools (DPDK's meson setup stops without it)
#   DPDK leaves out a part when its library is missing:
#     libpcap-dev           — capture files
#     libssl-dev            — crypto drivers and crypto examples
#     libjansson-dev        — telemetry output
#     libbsd-dev, zlib1g-dev, libfdt-dev, libarchive-dev — examples (built
#                             because of -Dexamples=all), compression
#     libbpf-dev, libxdp-dev — AF_XDP; in Ubuntu's 'universe' repository, which
#                             some lab servers don't have
#   lldpd                   — neighbours in the admin console
#
# RDMA packages (for NVIDIA/Mellanox cards) are NOT here: install_rdma.sh
# installs them. Run it first when DPDK shall drive such a card.
deps_required="build-essential meson ninja-build pkg-config libnuma-dev libelf-dev libpcap-dev python3-pyelftools libssl-dev libjansson-dev libbsd-dev zlib1g-dev libfdt-dev libarchive-dev lldpd"
deps_optional="libbpf-dev libxdp-dev"

# Step 4: Install dependencies
step_install_dependencies() {
    log_step "Step 4: Installing Build Dependencies"

    if [[ $TX_WORKER_DONE -eq 1 && $RX_WORKER_DONE -eq 1 ]]; then
        log_info "Not needed: nothing has to be built"
        _netgen_dpdk_set deps_ready not_needed
        return 0
    fi
    # Only a report. What is missing is worked out package by package below:
    # the few names it checks are not everything the build needs.
    check_dpdk_dependencies || true

    if [[ "$AUTO_MODE" != "1" ]]; then
        if [[ $(prompt_yes_no "Run apt install for DPDK build dependencies?") != "y" ]]; then
            log_warning "Skipping dependency installation"
            if [[ $TX_WORKER_DONE -eq 0 && -n "$(missing_essentials)" ]] \
                    && [[ $(prompt_yes_no "Packages are missing: $(missing_essentials). Continue anyway? (may fail later)" n) != "y" ]]; then
                fail failed "The build packages were not installed, as you asked."
                exit 1
            fi
            return 0
        fi
    fi

    local wanted="$deps_required $deps_optional" pkg missing=""
    if [[ -n "$DPDK_PC" ]]; then
        # Only netgen's own programs are built: change as little as possible.
        wanted="$(missing_essentials)"
    elif [[ "$AUTO_MODE" == "1" ]]; then
        # Unattended, only what the build needs. lldpd is a service of its own
        # (netgen-install sets it up). Kernel headers would make DKMS rebuild
        # the graphics and network drivers of this server; DPDK 23.11 builds no
        # kernel module and doesn't need them.
        wanted="${wanted/ lldpd/}"
    else
        # On cloud images vfio-pci can be missing and has to be built.
        local kernel_headers
        kernel_headers="linux-headers-$(uname -r 2>/dev/null || echo generic)"
        if ! apt-cache show "$kernel_headers" >/dev/null 2>&1; then
            log_info "$kernel_headers not in apt repos; falling back to linux-headers-generic"
            kernel_headers="linux-headers-generic"
        fi
        wanted="$wanted $kernel_headers"
    fi
    for pkg in $wanted; do
        if ! have_dep "$pkg"; then missing="$missing $pkg"; fi
    done
    missing="${missing# }"

    if [[ -z "$missing" ]]; then
        log_success "All packages for the build are already here"
    elif ! packages_reachable; then
        log_info "No internet access: going on without $missing"
    else
        apt_refresh
        log_info "Installing build dependencies: $missing"
        install_packages "$missing" || true
    fi

    # What counts is what is here now, not what apt said.
    missing="$(missing_essentials)"
    if [[ -n "$missing" ]]; then
        _netgen_dpdk_set deps_ready degraded
        if [[ $TX_WORKER_DONE -eq 1 ]]; then
            log_info "Still missing: $missing. Only netgen's DPDK receiver would need them."
            return 0
        fi
        fail failed "$(why_missing "$missing")"
        return 1
    fi
    _netgen_dpdk_set deps_ready ok
    log_success "All essential DPDK build deps installed."
}

# Compiler jobs that fit into the memory: each can need about 1 GB.
build_jobs() {
    local cpus mem
    cpus="$(nproc 2>/dev/null || echo 2)"
    mem="$(awk '/^MemAvailable:/ { print int($2 / 1048576) }' /proc/meminfo 2>/dev/null || true)"
    if [[ "$mem" =~ ^[0-9]+$ ]] && [[ $mem -lt $cpus ]]; then cpus=$mem; fi
    if [[ $cpus -lt 1 ]]; then cpus=1; fi
    echo "$cpus"
}

# From the output of the build: thousands of lines, and the reason is somewhere
# in the middle.
why_not_built() {
    local line
    if grep -c -E 'Killed|[Oo]ut of memory|Cannot allocate memory|memory exhausted' "$1" >/dev/null; then
        echo "Building DPDK failed: this server ran out of memory. The build needs about 4 GB."
    elif grep -c 'No space left on device' "$1" >/dev/null; then
        echo "Building DPDK failed: the disk of this server is full. The build needs about 2 GB."
    else
        line="$({ grep -E '(^|[ :])(fatal )?error: |cannot find -l|undefined reference to ' "$1" || true; } | sed -n 1p | cut -c1-200)"
        echo "Building DPDK failed${line:+: $line}. The output of the build shows more."
    fi
}

# DPDK's driver for NVIDIA cards links the library of mstflint when it is there,
# and "Install RDMA" puts it there. Ubuntu 26.04 has it only as an archive of C++
# parts, which can't be linked into DPDK: the build stopped at 95 %. It is left
# out then. It serves only DPDK's "host shaper", which netgen doesn't use.
leave_out_mtcr() {
    local file="$DPDK_DIR/drivers/common/mlx5/linux/meson.build" out
    # Somebody else's source is not changed.
    [[ "$DPDK_DIR" == "$OWN_DPDK_DIR" ]] || return 0
    grep -c "find_library('mtcr_ul', required:false)" "$file" >/dev/null 2>&1 || return 0
    out="$(mktemp)" || return 0
    if ! echo 'int mopen(const char *); int main(void) { return !mopen(""); }' \
            | cc -x c - -o "$out" -lmtcr_ul >/dev/null 2>&1; then
        sed -i.netgen "s/cc\.find_library('mtcr_ul', required:false)/dependency('', required: false)/" "$file"
        log_info "DPDK is built without mstflint's libmtcr_ul: it is not installed or can't be linked here"
    fi
    rm -f "$out"
}

# Step 5: Build DPDK
step_build_dpdk() {
    log_step "Step 5: Building DPDK"

    if [[ -n "$DPDK_PC" ]]; then
        log_info "Not needed: DPDK $(dpdk_version "$DPDK_PC") is already installed"
        _netgen_dpdk_set dpdk_built ok
        return 0
    fi
    if [[ "$SKIP_BUILD" == "1" ]]; then
        log_info "Skipping DPDK build (--skip-build flag)"
        _netgen_dpdk_set dpdk_built skipped
        return 0
    fi

    log_info "Building DPDK from: $DPDK_DIR"
    log_info "This may take 10-30 minutes depending on your CPU..."
    if [[ $(prompt_yes_no "Continue with build?") != "y" ]]; then
        log_warning "Skipping DPDK build"
        SKIP_BUILD=1
        _netgen_dpdk_set dpdk_built skipped
        return 0
    fi

    # Beside somebody else's DPDK, ours gets a folder of its own. In /usr/local
    # it would replace one that is there, and one in /usr/lib or NVIDIA's DOCA
    # would no longer be the one that other programs find.
    local prefix="/usr/local"
    if [[ -d "$OWN_DPDK_PREFIX" || -d /opt/mellanox/dpdk ]] || other_dpdk_here; then
        prefix="$OWN_DPDK_PREFIX"
        log_info "netgen's DPDK goes into a folder of its own: $prefix. Another DPDK on this server is not changed."
    fi

    # Drivers we always disable on x86_64:
    #   net/mana         — Microsoft Azure card; needs libibverbs symbols that
    #                      Ubuntu 22.04 doesn't have, so linking fails.
    #   NXP fslmc / DPAA — ARM boards. On Ubuntu 22.04 DPDK's own build tool
    #                      crashes on them (step 720 of 3719).
    local meson_disable="net/mana"
    meson_disable+=",bus/fslmc,bus/dpaa"
    meson_disable+=",net/dpaa2,net/dpaa"
    meson_disable+=",mempool/dpaa2,mempool/dpaa"
    meson_disable+=",event/dpaa2,event/dpaa"
    meson_disable+=",crypto/dpaa2_sec,crypto/dpaa_sec"
    meson_disable+=",raw/dpaa2_qdma,raw/dpaa2_cmdif"
    local meson_opts=("--prefix=$prefix" "-Dexamples=all" "-Ddisable_drivers=${meson_disable}")
    # The settings of an earlier, failed build must not be used again.
    if [[ -d "$DPDK_DIR/build" ]]; then
        if [[ "$DPDK_DIR" == "$OWN_DPDK_DIR" ]]; then
            rm -rf "$DPDK_DIR/build"
        else
            meson_opts+=("--wipe")
        fi
    fi

    # v0.5.371 (audit install-dpdk-must-not-fail): say which part of the build
    # failed instead of just ending. Nothing is installed before all is built,
    # so a DPDK that works today stays as it is.
    _netgen_dpdk_set dpdk_built failed
    leave_out_mtcr
    cd "$DPDK_DIR"
    log_info "Configuring DPDK build (disabling: ${meson_disable})..."
    if ! meson setup build "${meson_opts[@]}"; then
        fail failed "DPDK could not be prepared for building (meson setup failed). The output of the build shows why."
        return 1
    fi

    log_info "Compiling DPDK (this may take 10-30 minutes)..."
    if ! ninja -C build -j "$(build_jobs)" 2>&1 | tee build/netgen-build.log; then
        fail failed "$(why_not_built build/netgen-build.log)"
        return 1
    fi

    log_info "Installing DPDK to $prefix..."
    # A link of ours whose DPDK is gone must not be written through.
    local f
    for f in libdpdk.pc libdpdk-libs.pc; do
        if [[ "$prefix" == "/usr/local" && -L "/usr/local/lib/$MULTIARCH/pkgconfig/$f" ]]; then
            rm -f "/usr/local/lib/$MULTIARCH/pkgconfig/$f"
        fi
    done
    # To the end of this script: its files, and then the programs for them,
    # take the place of older ones. That takes about a minute.
    hold_cancel
    if ! ninja -C build install; then
        _netgen_dpdk_set dpdk_built built_not_installed
        fail failed "DPDK was built but could not be installed to $prefix."
        return 1
    fi
    cd "$SCRIPT_DIR"

    local d
    while IFS= read -r d; do
        case "$d" in "$prefix"/*) DPDK_PC="$d"; break ;; esac
    done < <(dpdk_pc_dirs)
    if [[ -z "$DPDK_PC" ]]; then
        fail failed "DPDK was built, but its files were not found in $prefix afterwards."
        return 1
    fi
    if [[ "$prefix" == "/usr/local" ]]; then
        # So that a later run knows it as ours and may replace it.
        { mkdir -p "$STAMP_DIR" && cksum < "$DPDK_PC/libdpdk.pc" > "$STAMP_DIR/dpdk.installed"; } \
            || log_info "Could not store in $STAMP_DIR that this DPDK is netgen's"
    fi
    ldconfig || true
    log_success "DPDK built and installed successfully"
    _netgen_dpdk_set dpdk_built ok
}

# Starts a worker without network card, hugepages or shared files, so that a
# running DPDK program is not disturbed. It prints its usage once DPDK is up:
# proof that the libraries fit and that this CPU can run them.
WORKER_OUTPUT=""
worker_starts() {
    local bin="$1" cpu
    cpu="$(awk '/^Cpus_allowed_list:/ { split($2, part, /[,-]/); print part[1] }' /proc/self/status 2>/dev/null || true)"
    WORKER_OUTPUT="$(timeout -k 5 60 "$bin" -l "${cpu:-0}" --no-pci --no-huge --no-shconf \
        --no-telemetry -m 64 -- --help </dev/null 2>&1 || true)"
    [[ "$WORKER_OUTPUT" == *"Usage:"* ]]
}

# build_worker NAME: builds netgen's NAME (tx_worker or rx_worker) with the DPDK
# in DPDK_PC and puts it into /usr/local/bin. The old program stays until the new
# one has been built and has started.
build_worker() {
    local name="$1" src="$SCRIPT_DIR/$1" libdir
    libdir="$(dpdk_libdir "$DPDK_PC")"
    log_info "Building $name with DPDK $(dpdk_version "$DPDK_PC") from $libdir"

    if [[ ! -f "$src/$name.c" ]]; then
        WORKER_PROBLEM="its source is not in $src"
        return 1
    fi
    # A build folder from another DPDK version would be used again as it is.
    # The program in it may be the one that runs until now.
    hold_cancel
    rm -rf "$src/build"
    # The library folder is written into the program (as DT_RPATH, which goes
    # before LD_LIBRARY_PATH), so that it finds this DPDK and no other one.
    if ! PKG_CONFIG_PATH="$DPDK_PC" LDFLAGS="-Wl,--disable-new-dtags,-rpath,$libdir" \
            meson setup "$src/build" "$src"; then
        WORKER_PROBLEM="its build could not be prepared (meson setup failed)"
        return 1
    fi
    # Not 'meson compile': the meson of Ubuntu 20.04 doesn't have it.
    if ! ninja -C "$src/build"; then
        WORKER_PROBLEM="it could not be compiled"
        return 1
    fi
    if [[ ! -x "$src/build/$name" ]]; then
        WORKER_PROBLEM="the build gave no program"
        return 1
    fi
    if ! worker_starts "$src/build/$name"; then
        WORKER_PROBLEM="it was built but does not start"
        printf '%s\n' "$WORKER_OUTPUT" | tail -15
        return 1
    fi
    if ! { mkdir -p /usr/local/bin && install -m755 "$src/build/$name" "/usr/local/bin/$name"; }; then
        WORKER_PROBLEM="it could not be copied to /usr/local/bin"
        return 1
    fi
    log_success "Installed $name to /usr/local/bin/$name"
    return 0
}
WORKER_PROBLEM=""

# From which source and with which DPDK a worker was built, to see later
# whether it is up to date.
worker_source_id() {
    echo "$(cksum < "$SCRIPT_DIR/$1/$1.c" 2>/dev/null || true) with DPDK $(dpdk_version "$DPDK_PC") in $(dpdk_libdir "$DPDK_PC")"
}
worker_is_current() {
    [[ -x "/usr/local/bin/$1" && -f "$STAMP_DIR/$1.source" ]] \
        && [[ "$(cat "$STAMP_DIR/$1.source")" == "$(worker_source_id "$1")" ]] \
        && worker_starts "/usr/local/bin/$1"
}
remember_worker_source() {
    { mkdir -p "$STAMP_DIR" && worker_source_id "$1" > "$STAMP_DIR/$1.source"; } 2>/dev/null || true
}

# pkg-config only looks into the usual places. A DPDK in /opt gets a link there,
# unless somebody else's DPDK is there: other programs must go on finding that
# one, and the server also looks into $OWN_DPDK_PREFIX.
make_dpdk_visible() {
    local dir="/usr/local/lib/$MULTIARCH/pkgconfig" f
    case "$DPDK_PC" in /usr/local/*|/usr/lib*) return 0 ;; esac
    if other_dpdk_here; then return 0; fi
    mkdir -p "$dir" || return 0
    for f in libdpdk.pc libdpdk-libs.pc; do
        [[ -f "$DPDK_PC/$f" ]] || continue
        ln -sfn "$DPDK_PC/$f" "$dir/$f" || true
    done
    log_info "The DPDK in $(dpdk_libdir "$DPDK_PC") is now also found by the netgen server"
}

# Step 6: Build tx_worker
step_build_tx_worker() {
    log_step "Step 6: Building tx_worker Application"

    if [[ -z "$DPDK_PC" ]]; then
        _netgen_dpdk_set tx_worker_built blocked
        fail failed "There is no DPDK on this server to build netgen's DPDK sender with."
        return 1
    fi
    if [[ $TX_WORKER_DONE -eq 1 ]]; then
        log_info "Already built"
    elif ! build_worker tx_worker; then
        _netgen_dpdk_set tx_worker_built failed
        fail failed "netgen's DPDK sender (tx_worker) can't be used: $WORKER_PROBLEM."
        return 1
    fi
    remember_worker_source tx_worker
    make_dpdk_visible
    _netgen_dpdk_set tx_worker_built ok

    # The admin console also looks into these folders. The script can run from
    # a git checkout, so link the program there. -ef: the same file already.
    local _txw="$SCRIPT_DIR/tx_worker/build/tx_worker" canon
    if [[ ! -x "$_txw" ]]; then return 0; fi     # not built this time
    for canon in /opt/netgen/resources/dpdk/tx_worker/build \
                 /opt/OSTG/resources/dpdk/tx_worker/build; do
        if [[ -d "$(dirname "$canon")" && ! "$_txw" -ef "$canon/tx_worker" ]]; then
            { mkdir -p "$canon" && ln -sfn "$_txw" "$canon/tx_worker"; } 2>/dev/null \
                || log_info "Could not link $canon/tx_worker (not needed: /usr/local/bin is used first)"
        fi
    done
}

# Step 6.5: Build rx_worker, the receiving side. Without it netgen still
# receives with its normal engine, so a failure doesn't stop the installation.
step_build_rx_worker() {
    log_step "Step 6.5: Building rx_worker Application"

    if [[ $RX_WORKER_DONE -eq 1 ]]; then
        log_info "Already built"
        _netgen_dpdk_set rx_worker_built ok
        return 0
    fi
    if build_worker rx_worker; then
        remember_worker_source rx_worker
        _netgen_dpdk_set rx_worker_built ok
        return 0
    fi
    log_warning "netgen's DPDK receiver (rx_worker) can't be used: $WORKER_PROBLEM."
    add_todo "Receiving with DPDK doesn't work on this server. Sending with DPDK and normal receiving do."
    _netgen_dpdk_set rx_worker_built failed
}

# The number of hugepages that a settings file asks for, 0 for none.
hugepages_in_file() {
    local n=""
    if [[ -r "$1" ]]; then
        n="$(sed -n -e 's/^[[:space:]]*vm[./]nr_hugepages[[:space:]]*=[[:space:]]*\([0-9][0-9]*\).*/\1/p' \
                    -e 's/^w .*hugepages-2048kB.nr_hugepages .* \([0-9][0-9]*\)$/\1/p' "$1" | tail -1)"
    fi
    echo "${n:-0}"
}

# The highest number that another file of this server asks for.
hugepages_set_elsewhere() {
    local f n max=0
    for f in /etc/sysctl.conf /etc/sysctl.d/*.conf /run/sysctl.d/*.conf /usr/lib/sysctl.d/*.conf; do
        [[ "$f" != "$1" ]] || continue
        n="$(hugepages_in_file "$f")"
        if [[ $n -gt $max ]]; then max=$n; fi
    done
    echo "$max"
}

# The number of 2 MB pages in the boot settings: "hugepages=N", which counts
# pages of the size named before it, else of the usual size ($1, in KB). N can
# also be one number per memory node: "0:512,1:512".
hugepages_at_boot() {
    local size="$1" word n=0
    local words=()
    { read -r -a words < /proc/cmdline; } 2>/dev/null || true
    for word in ${words[@]+"${words[@]}"}; do
        case "$word" in
            hugepagesz=2[Mm]|hugepagesz=2048[Kk]) size=2048 ;;
            hugepagesz=*) size=other ;;
            hugepages=*)
                if [[ "$size" == "2048" ]]; then
                    n="$(echo "${word#hugepages=}" | tr ',' '\n' | awk -F: '{ sum += $NF } END { print sum + 0 }')"
                fi ;;
        esac
    done
    echo "$n"
}

read_number() {
    local n
    n="$(cat "$1" 2>/dev/null || true)"
    if [[ "$n" =~ ^[0-9]+$ ]]; then echo "$n"; else echo 0; fi
}

# Why DPDK can't send for want of hugepages; empty when it can.
HUGEPAGES_PROBLEM=""
no_hugepages() {
    log_warning "$1"
    HUGEPAGES_PROBLEM="$1"
    _netgen_dpdk_set hugepages_configured failed
}

# Step 7: Configure hugepages
step_configure_hugepages() {
    log_step "Step 7: Configuring Hugepages"

    local sysctl_conf="/etc/sysctl.d/99-netgen-hugepages.conf"
    local tmpfiles_conf="/etc/tmpfiles.d/netgen-hugepages.conf"
    if [[ ! -e /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages ]]; then
        no_hugepages "DPDK needs hugepages, and the kernel of this server offers no 2 MB ones."
        return 0
    fi

    # netgen's sender needs 64 of them (128 MB) at least.
    local minimum=64
    local current giant default_kb available_mb
    current="$(read_number /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages)"
    giant="$(read_number /sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages)"
    default_kb="$(awk '/^Hugepagesize:/ { print $2 }' /proc/meminfo 2>/dev/null || true)"
    available_mb="$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo 2>/dev/null || true)"
    [[ "$available_mb" =~ ^[0-9]+$ ]] || available_mb=0

    if [[ $giant -ge 2 && $current -eq 0 ]]; then
        log_success "This server already has $giant hugepages of 1 GB. They are used as they are."
        _netgen_dpdk_set hugepages_configured ok
        return 0
    fi

    # 2 GB is enough for normal use. Reserved memory is lost for everything else
    # on the server, so take at most a quarter of what is free now.
    local pages=1024 limit=$(((available_mb + current * 2) / 8)) keep
    if [[ $pages -gt $limit ]]; then pages=$limit; fi
    # What is asked for at every start of the server.
    keep=$pages

    if [[ "$AUTO_MODE" != "1" ]]; then
        log_info "This server has $current hugepages of 2 MB"
        log_info "Recommended: 1024 pages (2GB) for normal use, 2048+ (4GB+) for high speed"
        local input=""
        if [[ $current -gt $pages ]]; then pages=$current; fi
        while ! [[ "$input" =~ ^[0-9]+$ ]]; do
            input="$(prompt_input "Enter number of 2MB hugepages" "$pages")"
        done
        pages="$input"
        keep="$input"
    elif [[ $pages -lt $minimum && $current -lt $minimum ]]; then
        no_hugepages "DPDK needs hugepages, but only $available_mb MB of memory are free. Free some memory, then set them in the admin console (Hugepages)."
        return 0
    elif [[ $current -ge $pages ]]; then
        # Somebody set up more, for something else: never make it less now. But
        # don't take that memory at every start: it can be for one test only.
        log_success "Enough hugepages are already set up: $current of 2 MB"
        pages=$current
        if [[ $keep -lt $minimum ]]; then keep=$minimum; fi
    fi

    if [[ $current -ne $pages ]]; then
        log_info "Setting $pages hugepages..."
        # v0.5.371 (audit install-dpdk-must-not-fail): the kernel can refuse
        # this. What counts is what it gave, read back below.
        set +e
        echo "$pages" > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages
        set -e
        current="$(read_number /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages)"
    fi
    if [[ $current -ge $minimum && $current -ge $pages ]]; then
        log_success "Hugepages configured: $current pages of 2 MB"
        _netgen_dpdk_set hugepages_configured ok
    elif [[ $current -ge $minimum ]]; then
        log_warning "Only $current of $pages hugepages could be set up: the free memory is in too small pieces"
        add_todo "Only $current of $pages hugepages could be set up. After the next restart of the server all of them are there."
        _netgen_dpdk_set hugepages_configured partial
    elif [[ $pages -lt $minimum ]]; then     # typed in by hand
        no_hugepages "DPDK can't send with $pages hugepages of 2 MB: it needs $minimum at least."
    else
        no_hugepages "Only $current of $pages hugepages could be set up, because the free memory is in too small pieces, so DPDK can't send yet. Restart the server: at its next start they are set up."
    fi

    # Keep them after a restart. Another place can ask for more: files are read
    # after the boot settings and in the order of their names, and the last one
    # wins, so ours must not lower that. Neither a number that somebody set in
    # the admin console: it is in our file.
    if [[ -n "$default_kb" && "$default_kb" != "2048" ]]; then
        # vm.nr_hugepages counts pages of the default size. Where that is 1 GB,
        # 1024 of them would take all the memory. The admin console writes for
        # which size its number is; that one stays, and so do its other sizes.
        if ! grep -qsx "# Page size: $default_kb kB" "$sysctl_conf"; then rm -f "$sysctl_conf"; fi
        local n others
        others="$(sed -n -e '/hugepages-2048kB/d' -e '/^w .*nr_hugepages /p' "$tmpfiles_conf" 2>/dev/null || true)"
        n="$(hugepages_at_boot "$default_kb")"
        if [[ $n -gt $keep ]]; then keep=$n; fi
        n="$(hugepages_in_file "$tmpfiles_conf")"
        if [[ "$AUTO_MODE" == "1" && $n -gt $keep ]]; then keep=$n; fi
        # Both files look the same as from the admin console (utils/hugepages.py).
        if mkdir -p /etc/tmpfiles.d && printf '%s\n' \
                "# Written by netgen: hugepages that are not of this server's standard size." \
                "w /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages - - - - $keep" \
                ${others:+"$others"} > "$tmpfiles_conf"; then
            log_success "Hugepages persisted: $tmpfiles_conf"
        fi
        return 0
    fi
    local elsewhere at_boot own
    elsewhere="$(hugepages_set_elsewhere "$sysctl_conf")"
    at_boot="$(hugepages_at_boot 2048)"
    if [[ $at_boot -gt $elsewhere ]]; then elsewhere=$at_boot; fi
    if [[ $elsewhere -ge $keep && ! -e "$sysctl_conf" ]]; then
        log_info "The settings of this server already ask for $elsewhere hugepages at every start"
        return 0
    fi
    own="$(hugepages_in_file "$sysctl_conf")"
    if [[ "$AUTO_MODE" == "1" && $own -gt $keep ]]; then keep=$own; fi
    if [[ $elsewhere -gt $keep ]]; then keep=$elsewhere; fi
    if mkdir -p /etc/sysctl.d && cat > "$sysctl_conf" <<EOT
# Written by netgen: hugepages for DPDK, set aside at every start.
# Page size: 2048 kB
vm.nr_hugepages = $keep
EOT
    then
        log_success "Hugepages persisted: $sysctl_conf ($keep at every start)"
    else
        log_warning "Could not write $sysctl_conf: the hugepages are gone after a restart"
    fi
}

# v0.5.51: what only works after a reboot. Only a run by hand changes such
# things. /api/dpdk/status reads the marker file.
REBOOT_REQUIRED=0
REBOOT_REASONS=()

netgen_mark_reboot_required() {
    local reason="$1"
    REBOOT_REQUIRED=1
    REBOOT_REASONS+=("$reason")
    local marker=""
    if [[ -d /run && -w /run ]]; then
        marker="/run/netgen-reboot-required"
    elif [[ -d /var/run && -w /var/run ]]; then
        marker="/var/run/netgen-reboot-required"
    fi
    if [[ -n "$marker" ]]; then
        {
            echo "# Marker written by netgen install_dpdk.sh"
            echo "# Reboot is required for these changes to take effect:"
            for r in "${REBOOT_REASONS[@]}"; do
                echo "#   - $r"
            done
        } > "$marker" 2>/dev/null || true
    fi
}

# Is the IOMMU on in the running kernel? AMD servers switch it on by themselves,
# so the kernel's own list counts and not only the boot settings.
iommu_active() {
    local group
    for group in /sys/kernel/iommu_groups/*; do
        if [[ -e "$group" ]]; then return 0; fi
    done
    return 1
}

iommu_left_off() {
    log_info "IOMMU is off. The boot settings of this server are not changed."
    _netgen_dpdk_set iommu_configured off
    add_todo "IOMMU is off. Only Intel and Broadcom cards need it for DPDK; NVIDIA/Mellanox cards work without it. Switch it on in the admin console (card DPDK, button Turn on IOMMU). It needs a reboot."
}

# Will the server start with this option ("intel_iommu=on")? Reads the boot
# settings as update-grub does. The last word of a kind counts.
grub_asks_for() {
    local file last
    last=$(
        set +eu; set -f
        for file in "$1" $(set +f; ls "$1.d"/*.cfg 2>/dev/null); do
            . "$file" >/dev/null 2>&1
        done
        printf '%s\n' $GRUB_CMDLINE_LINUX $GRUB_CMDLINE_LINUX_DEFAULT \
            | sed -n "s/^${2%%=*}=//p" | tail -n 1
    )
    [[ ",$last," == *",${2#*=},"* ]]
}

# v0.5.51: Intel and Broadcom cards are handed to DPDK through vfio-pci, and
# that needs the IOMMU. A person can have it switched on in the boot settings.
step_configure_iommu() {
    log_step "Step 7b: Configuring IOMMU (kernel cmdline)"

    if iommu_active; then
        log_success "IOMMU already active in running kernel"
        _netgen_dpdk_set iommu_configured ok
        return 0
    fi
    if [[ "$AUTO_MODE" == "1" ]]; then
        # The boot settings are not changed without a person who agrees: a
        # mistake there keeps the server from starting, and it needs a reboot.
        iommu_left_off
        return 0
    fi

    local vendor=""
    if [[ -r /proc/cpuinfo ]]; then
        if grep -qi "GenuineIntel" /proc/cpuinfo; then
            vendor="intel"
        elif grep -qi "AuthenticAMD" /proc/cpuinfo; then
            vendor="amd"
        fi
    fi
    if [[ -z "$vendor" ]]; then
        log_warning "Could not detect CPU vendor; skipping IOMMU config"
        return 0
    fi
    log_info "CPU vendor: $vendor"

    local needed_param=""
    case "$vendor" in
        intel) needed_param="intel_iommu=on" ;;
        amd)   needed_param="amd_iommu=on"   ;;
    esac

    # Already-on check via /proc/cmdline (live kernel).
    local live_cmdline=""
    [[ -r /proc/cmdline ]] && live_cmdline=$(cat /proc/cmdline 2>/dev/null)
    if [[ " $live_cmdline " == *" $needed_param "* && " $live_cmdline " == *" iommu=pt "* ]]; then
        log_success "IOMMU already active in running kernel"
        _netgen_dpdk_set iommu_configured ok
        return 0
    fi

    local grub_file="/etc/default/grub"
    if [[ ! -w "$grub_file" ]]; then
        log_warning "$grub_file not writable; skipping IOMMU config"
        log_warning "Add manually: GRUB_CMDLINE_LINUX_DEFAULT=\"... $needed_param iommu=pt\""
        return 0
    fi

    # The options can be there while the server was not started again yet.
    local missing="" option
    for option in "$needed_param" iommu=pt; do
        grub_asks_for "$grub_file" "$option" || missing+=" $option"
    done
    if [[ -z "$missing" ]]; then
        log_warning "GRUB already has IOMMU params; reboot required to activate"
        netgen_mark_reboot_required "IOMMU enabled in GRUB but not yet active"
        _netgen_dpdk_set iommu_configured pending_reboot
        return 0
    fi

    log_info "The IOMMU is off. Intel and Broadcom cards need it for DPDK; NVIDIA/Mellanox cards don't."
    if [[ $(prompt_yes_no "Change the boot settings of this server to switch it on ($grub_file)? It needs a reboot." n) != "y" ]]; then
        iommu_left_off
        return 0
    fi

    # Timestamped backup before edit. Damage to /etc/default/grub
    # would leave the box unbootable; the backup gives the
    # operator a known-good version to restore.
    local backup="${grub_file}.netgen-bak.$(date +%s)"
    if cp "$grub_file" "$backup" 2>/dev/null; then
        log_info "Backed up $grub_file → $backup"
    else
        log_warning "Could not back up $grub_file; aborting GRUB edit"
        return 0
    fi

    # The same line as the admin console. The _DEFAULT line is often replaced
    # by a file in /etc/default/grub.d.
    local line=GRUB_CMDLINE_LINUX
    grep -qE "^${line}=" "$grub_file" || line=GRUB_CMDLINE_LINUX_DEFAULT
    sed -i.netgen-sed -E \
        -e "s|^(${line}=\")([^\"\\\\]*)\"|\1\2${missing}\"|" \
        -e "s|^(${line}=')([^']*)'|\1\2${missing}'|" \
        -e "s|^(${line}=)([A-Za-z0-9_.,:=/-]*)[[:space:]]*\$|\1\"\2${missing}\"|" \
        -e "s|^(${line}=[\"'])[[:space:]]+|\1|" "$grub_file"
    rm -f "${grub_file}.netgen-sed"

    if grub_asks_for "$grub_file" "$needed_param" && grub_asks_for "$grub_file" iommu=pt; then
        log_success "Added '${missing# }' to $line in $grub_file"
    else
        cp "$backup" "$grub_file"
        log_warning "Could not add the IOMMU options to $grub_file. It is as before."
        _netgen_dpdk_set iommu_configured off
        add_todo "IOMMU is off, and its options could not be added to $grub_file. Intel and Broadcom cards need it for DPDK. Write $needed_param iommu=pt into GRUB_CMDLINE_LINUX there by hand, run update-grub and reboot."
        return 0
    fi

    # update-grub on Debian/Ubuntu; grub2-mkconfig on RHEL.
    local rebuilt=0
    if command -v update-grub >/dev/null 2>&1; then
        if update-grub 2>&1 | tail -5 | sed 's/^/[grub] /'; then
            rebuilt=1
        fi
    elif command -v grub2-mkconfig >/dev/null 2>&1; then
        local cfg="/boot/grub2/grub.cfg"
        if [[ -d /boot/efi/EFI ]]; then
            local efi_dir
            efi_dir=$(ls /boot/efi/EFI 2>/dev/null | head -1 || true)
            [[ -n "$efi_dir" ]] && cfg="/boot/efi/EFI/${efi_dir}/grub.cfg"
        fi
        if grub2-mkconfig -o "$cfg" 2>&1 | tail -5 | sed 's/^/[grub] /'; then
            rebuilt=1
        fi
    else
        log_warning "No update-grub / grub2-mkconfig found; manual rebuild required"
    fi

    if [[ $rebuilt -eq 1 ]]; then
        log_success "GRUB config rebuilt"
        netgen_mark_reboot_required "IOMMU $needed_param + iommu=pt added to GRUB"
        _netgen_dpdk_set iommu_configured pending_reboot
    else
        log_warning "GRUB config NOT rebuilt; restoring backup"
        cp "$backup" "$grub_file"
    fi
}

# Load the drivers through which Intel and Broadcom cards are handed to DPDK,
# now and at every start. Loading them changes no card.
step_load_vfio() {
    log_info "Loading the VFIO drivers..."
    if modprobe vfio-pci 2>&1; then
        log_success "vfio-pci is loaded"
        _netgen_dpdk_set vfio_ready ok
        { mkdir -p /etc/modules-load.d && printf '%s\n%s\n' \
            "# Written by Netgen install_dpdk.sh: driver for DPDK network cards." \
            "vfio-pci" > /etc/modules-load.d/netgen-vfio.conf; } 2>/dev/null \
            || log_info "Could not store this for the next start of the server"
        return 0
    fi
    log_info "The kernel of this server has no vfio-pci driver"
    _netgen_dpdk_set vfio_ready missing
    add_todo "The vfio-pci driver could not be loaded. Only Intel and Broadcom cards need it for DPDK. On a cloud server, the package linux-modules-extra-$(uname -r) can hold it."
}

# Detect NIC type from PCI address
detect_nic_type() {
    local pci="$1"
    local vendor=$(lspci -n -s "$pci" 2>/dev/null | awk '{print $3}' | cut -d: -f1)

    case "$vendor" in
        15b3) echo "mellanox" ;;      # NVIDIA/Mellanox
        14e4) echo "broadcom" ;;     # Broadcom NetXtreme-E
        8086) echo "intel" ;;        # Intel
        1022|1023|1002) echo "amd" ;; # AMD (various vendor IDs)
        *) echo "unknown" ;;
    esac
}

# Get NIC vendor name
get_nic_vendor_name() {
    local vendor_id="$1"
    case "$vendor_id" in
        15b3) echo "NVIDIA/Mellanox" ;;
        14e4) echo "Broadcom" ;;
        8086) echo "Intel" ;;
        1022|1023|1002) echo "AMD" ;;
        *) echo "Unknown" ;;
    esac
}

# Get DPDK binding recommendation
get_binding_recommendation() {
    local nic_type="$1"
    case "$nic_type" in
        mellanox)
            echo "KEEP kernel driver (mlx5_core) - DPDK mlx5 PMD works with kernel driver"
            ;;
        broadcom)
            echo "Bind to vfio-pci for DPDK"
            ;;
        intel)
            echo "Bind to vfio-pci for DPDK (typical)"
            ;;
        amd)
            echo "Bind to vfio-pci for DPDK (typical)"
            ;;
        *)
            echo "Check DPDK documentation for this vendor"
            ;;
    esac
}

# Step 8: NIC binding (optional)
step_nic_binding() {
    log_step "Step 8: NIC Binding (Optional)"

    if [[ "$AUTO_MODE" == "1" ]]; then
        # Linux loses a card that is handed to DPDK. If it is the one that
        # connects this server, nobody can reach the server any more.
        log_info "No network card is changed"
        if vfio_card_present; then
            add_todo "To use an Intel or Broadcom card with DPDK, choose the test port in the admin console (card Network cards, button Bind to DPDK) or in the client (Tools → DPDK → Advanced → Bind Interface). Never choose the port that connects this server to your network."
        fi
        return 0
    fi

    log_info "Checking available network interfaces..."

    if ! command -v dpdk-devbind.py >/dev/null 2>&1; then
        log_warning "dpdk-devbind.py not found, skipping NIC binding"
        return 0
    fi

    # Parse and display NIC information in a user-friendly format
    echo ""
    log_info "Available Network Interfaces:"
    echo ""
    printf "%-15s %-20s %-15s %-12s %-10s %s\n" "PCI Address" "Interface" "Driver" "NUMA" "Type" "Status"
    echo "────────────────────────────────────────────────────────────────────────────────────────────"

    local nic_list=()
    while IFS= read -r line; do
        if [[ "$line" =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f] ]]; then
            local pci=$(echo "$line" | awk '{print $1}')
            local desc=$(echo "$line" | sed "s/^$pci //" | sed "s/ numa_node=.*//")
            local numa=$(echo "$line" | grep -o "numa_node=[0-9-]*" | cut -d= -f2 || true)
            local iface=$(echo "$line" | grep -o "if=[^ ]*" | cut -d= -f2 || true)
            local driver=$(echo "$line" | grep -o "drv=[^ ]*" | cut -d= -f2 || true)
            local active=$([[ "$line" == *"*Active*"* ]] && echo "Active" || echo "")

            # Detect NIC type
            local nic_type=$(detect_nic_type "$pci")
            local vendor_id=$(lspci -n -s "$pci" 2>/dev/null | awk '{print $3}' | cut -d: -f1)
            local type_label=$(get_nic_vendor_name "$vendor_id")

            # Shorten description if too long
            if [[ ${#desc} -gt 50 ]]; then
                desc="${desc:0:47}..."
            fi

            printf "%-15s %-20s %-15s %-12s %-10s %s\n" "$pci" "${iface:-N/A}" "${driver:-N/A}" "Node $numa" "$type_label" "$active"

            # Store for later use
            nic_list+=("$pci|$iface|$driver|$nic_type|$desc")
        fi
    done < <(dpdk-devbind.py --status 2>/dev/null | grep -A 100 "Network devices" | grep -E "^[0-9a-f]{4}:" || true)

    echo ""

    if [[ ${#nic_list[@]} -eq 0 ]]; then
        log_warning "No network interfaces found"
        return 0
    fi

    log_info "NIC to Interface Mapping Summary:"
    echo ""
    for nic_info in "${nic_list[@]}"; do
        IFS='|' read -r pci iface driver nic_type desc <<< "$nic_info"
        local vendor_id=$(lspci -n -s "$pci" 2>/dev/null | awk '{print $3}' | cut -d: -f1)
        local vendor_name=$(get_nic_vendor_name "$vendor_id")
        local recommendation=$(get_binding_recommendation "$nic_type")

        echo "  • $pci → $iface ($driver) - $desc"
        echo "    Vendor: $vendor_name (ID: $vendor_id)"
        case "$nic_type" in
            mellanox)
                echo "    ⚠️  $recommendation"
                ;;
            broadcom|intel|amd)
                echo "    ✅ $recommendation"
                ;;
            *)
                echo "    ⚠️  $recommendation"
                ;;
        esac
    done
    echo ""

    if [[ $(prompt_yes_no "Bind a NIC to DPDK?" n) != "y" ]]; then
        log_info "Skipping NIC binding"
        return 0
    fi

    echo ""
    log_info "Available NICs for binding:"
    local index=1
    local pci_choices=()
    for nic_info in "${nic_list[@]}"; do
        IFS='|' read -r pci iface driver nic_type desc <<< "$nic_info"
        local vendor_id=$(lspci -n -s "$pci" 2>/dev/null | awk '{print $3}' | cut -d: -f1)
        local vendor_name=$(get_nic_vendor_name "$vendor_id")

        if [[ "$nic_type" == "mellanox" ]]; then
            echo "  [$index] $pci → $iface ($driver) [$vendor_name - Skip binding]"
        else
            echo "  [$index] $pci → $iface ($driver) [$vendor_name]"
            pci_choices+=("$pci")
        fi
        index=$((index + 1))
    done
    echo "  [0] Enter PCI address manually"
    echo ""

    local choice=$(prompt_input "Select NIC number or enter PCI address" "")

    local pci=""
    if [[ "$choice" =~ ^[0-9]+$ ]] && [[ $choice -gt 0 ]] && [[ $choice -le ${#nic_list[@]} ]]; then
        local selected_info="${nic_list[$((choice-1))]}"
        IFS='|' read -r pci iface driver nic_type desc <<< "$selected_info"

        if [[ "$nic_type" == "mellanox" ]]; then
            log_warning "Mellanox NIC selected - DO NOT bind to vfio-pci"
            log_info "Mellanox mlx5 PMD works with kernel driver (mlx5_core)"
            log_info "No binding needed for Mellanox NICs"
            return 0
        fi
    elif [[ "$choice" == "0" ]] || [[ -z "$choice" ]]; then
        pci=$(prompt_input "Enter PCI address (e.g., 0000:8a:00.0)" "")
    else
        # Assume it's a PCI address
        pci="$choice"
    fi

    if [[ -z "$pci" ]]; then
        log_warning "No PCI address provided, skipping"
        return 0
    fi
    if [[ "$(cat "/sys/bus/pci/devices/$pci/class" 2>/dev/null)" != 0x02* ]]; then
        log_warning "$pci is not a network card, or nobody can say, skipping"
        return 0
    fi

    # Detect NIC type
    local nic_type=$(detect_nic_type "$pci")

    # Get vendor info
    local vendor_id=$(lspci -n -s "$pci" 2>/dev/null | awk '{print $3}' | cut -d: -f1)
    local vendor_name=$(get_nic_vendor_name "$vendor_id")
    local recommendation=$(get_binding_recommendation "$nic_type")

    if [[ "$nic_type" == "mellanox" ]]; then
        log_warning "$vendor_name NIC detected - DO NOT bind to vfio-pci"
        log_info "$recommendation"
        log_info "No binding needed for Mellanox/NVIDIA NICs"
        return 0
    fi

    log_info "Binding $pci ($vendor_name) to DPDK..."
    log_info "Recommendation: $recommendation"

    # Use dpdk_bind.sh for binding (if available)
    if [[ -f "$SCRIPT_DIR/dpdk_bind.sh" ]]; then
        if ./dpdk_bind.sh bind "$pci"; then
            log_success "NIC bound successfully"
        else
            log_warning "Binding failed or device already bound"
            if [[ $(prompt_yes_no "Try with --force?" n) == "y" ]]; then
                ./dpdk_bind.sh bind "$pci" --force || true
            fi
        fi
    else
        log_warning "dpdk_bind.sh not found, using fallback method"
        # Fallback: use dpdk-devbind.py directly
        if command -v dpdk-devbind.py >/dev/null 2>&1; then
            dpdk-devbind.py --bind=vfio-pci "$pci" || {
                log_error "Binding failed"
                return 1
            }
            log_success "NIC bound successfully"
        else
            log_error "dpdk-devbind.py not found"
            return 1
        fi
    fi
}

# Step 9: Configure library paths
step_configure_library_paths() {
    log_step "Step 9: Configuring Library Paths"

    local libdir ldconf_file="/etc/ld.so.conf.d/dpdk.conf"
    libdir="$(dpdk_libdir "$DPDK_PC")"
    case "$libdir" in
        /usr/local/*) ;;
        *)
            # Not for the whole system: other programs would load these
            # libraries too. netgen's programs know their folder.
            log_success "netgen's programs use the libraries in $libdir"
            return 0
            ;;
    esac
    if [[ -f "$ldconf_file" ]] && grep -qxF "$libdir" "$ldconf_file" 2>/dev/null; then
        log_success "Library path already configured in $ldconf_file"
    elif { mkdir -p /etc/ld.so.conf.d && echo "$libdir" > "$ldconf_file"; } 2>/dev/null; then
        log_success "DPDK libraries are now available system-wide ($libdir)"
    else
        log_info "Could not write $ldconf_file (not needed: netgen's programs know the folder)"
    fi
    ldconfig || log_info "ldconfig failed. Run it again as root if another program can't find DPDK."
}

# Can netgen send with DPDK now? This is what the server looks at, plus a real
# start of the program. USABLE_PROBLEM says what is wrong.
USABLE_PROBLEM=""
check_dpdk_usable() {
    local bin=/usr/local/bin/tx_worker lost
    USABLE_PROBLEM=""
    if [[ ! -x "$bin" ]]; then
        USABLE_PROBLEM="netgen's DPDK sender ($bin) is missing."
        return 1
    fi
    lost="$(ldd "$bin" 2>&1 | grep "not found" || true)"
    if [[ -n "$lost" ]]; then
        printf '%s\n' "$lost"
        USABLE_PROBLEM="netgen's DPDK sender doesn't find its DPDK libraries."
        return 1
    fi
    # Only with netgen's own folder: that is how the server asks.
    if ! PKG_CONFIG_PATH="$OWN_DPDK_PREFIX/lib/$MULTIARCH/pkgconfig" pkg-config --exists libdpdk; then
        USABLE_PROBLEM="pkg-config doesn't find the DPDK that netgen's sender was built with, so the netgen server wouldn't either."
        return 1
    fi
    if ! worker_starts "$bin"; then
        printf '%s\n' "$WORKER_OUTPUT" | tail -15
        USABLE_PROBLEM="netgen's DPDK sender does not start."
        return 1
    fi
    return 0
}

# Step 10: Verification
step_verification() {
    log_step "Step 10: Verification"

    if ! check_dpdk_usable; then
        fail failed "$USABLE_PROBLEM"
        return 1
    fi
    log_success "DPDK $(dpdk_version "$DPDK_PC") is installed and netgen's sender starts"
    # Starting is not sending: that needs hugepages and a card with a driver.
    if [[ -n "$HUGEPAGES_PROBLEM" ]]; then
        fail failed "$HUGEPAGES_PROBLEM"
        return 1
    fi
    if mellanox_card_present && ! dpdk_has_mlx5 "$DPDK_PC"; then
        OK_NOTE="DPDK can't use the NVIDIA/Mellanox card of this server yet. $RDMA_FIRST, then install DPDK again."
        if mlx5_build_files_present; then
            OK_NOTE="DPDK can't use the NVIDIA/Mellanox card of this server: it was built without the driver for it. The output of the build shows why."
        fi
        if ! vfio_card_present; then
            fail failed "$OK_NOTE"
            return 1
        fi
        add_todo "$OK_NOTE"
    fi
    # The long report is for a person who set things up by hand.
    if [[ "$AUTO_MODE" != "1" ]]; then
        bash verify_dpdk.sh || true
    fi
}

# Step 11: Summary and next steps
step_summary() {
    # v0.5.371 (audit install-dpdk-must-not-fail): the real state of every
    # part, never a fixed "success".
    if [[ "$RESULT_STATE" == "ok" ]]; then
        log_step "DPDK Is Ready"
    elif [[ "$RESULT_STATE" == "skipped" ]]; then
        log_step "DPDK Was Not Built"
    else
        log_step "DPDK Is Not Ready"
    fi
    local _overall_ok=1 kv key val line
    for kv in "${NETGEN_DPDK_STATUS[@]}"; do
        key="${kv%%=*}"
        val="${kv#*=}"
        case "$val" in
            ok)                          log_success "  $key: ok" ;;
            unknown|skipped|not_needed|off|missing) log_info "  $key: ${val/unknown/not done}" ;;
            *)                           log_warning "  $key: $val"; _overall_ok=0 ;;
        esac
    done
    echo ""
    if [[ "$RESULT_STATE" == "skipped" ]]; then
        log_info "$FAIL_REASON"
    elif [[ "$RESULT_STATE" != "ok" ]]; then
        log_error "DPDK is not ready: $FAIL_REASON"
        log_info "netgen itself is not affected: it goes on sending without DPDK."
    elif [[ -n "$OK_NOTE" ]]; then
        log_success "DPDK is installed, but not for every card of this server (see below)"
    elif [[ $_overall_ok -eq 1 ]]; then
        log_success "DPDK installation completed successfully"
    else
        log_success "DPDK is installed, but not every part of it (see above)"
    fi
    if [[ ${#TODO[@]} -gt 0 ]]; then
        echo ""
        echo "Still to do, if you need it:"
        for line in "${TODO[@]}"; do
            echo "  - $line"
        done
    fi

    # v0.5.51: only a run by hand changes something that needs a reboot.
    # 75 (EX_TEMPFAIL) tells the admin console "done, but reboot".
    if [[ ${REBOOT_REQUIRED:-0} -eq 1 ]]; then
        echo ""
        echo -e "${YELLOW}REBOOT REQUIRED${NC}. These changes only take effect after a reboot:"
        for line in "${REBOOT_REASONS[@]}"; do
            echo "  - $line"
        done
        echo "Reboot with: sudo systemctl reboot"
        if [[ "$RESULT_STATE" == "ok" ]]; then
            SUMMARY_DONE=1
            exit 75
        fi
    fi
}

# netgen brought a newer tx_worker / rx_worker source (an update or a new
# install): build only these with the DPDK that is here. Nothing else changes.
update_workers() {
    log_step "Updating netgen's DPDK programs"
    only_one_at_a_time
    choose_installed_dpdk
    if [[ -z "$DPDK_PC" ]]; then
        # Not a failed update: there is nothing to update for.
        fail skipped "netgen's DPDK sender is on this server, but the DPDK libraries that it needs are not."
        return 1
    fi
    if worker_is_current tx_worker && worker_is_current rx_worker; then
        log_success "They are up to date"
    elif [[ -n "$(missing_essentials)" ]]; then
        fail failed "netgen's DPDK sender could not be updated, because these packages are missing: $(missing_essentials). The old one was kept."
        return 1
    else
        if ! build_worker tx_worker; then
            fail failed "netgen's DPDK sender could not be updated: $WORKER_PROBLEM. The old one was kept."
            return 1
        fi
        remember_worker_source tx_worker
        if build_worker rx_worker; then
            remember_worker_source rx_worker
        else
            log_warning "netgen's DPDK receiver could not be updated: $WORKER_PROBLEM"
        fi
        make_dpdk_visible
    fi
    if ! check_dpdk_usable; then
        fail failed "$USABLE_PROBLEM"
        return 1
    fi
    RESULT_STATE="ok"
}

usage() {
    echo "Usage: $0 [options]"
    echo ""
    echo "Options:"
    echo "  --auto              Ask nothing. Network cards, boot settings and other"
    echo "                      software of the server are left alone"
    echo "  --rebuild           Build DPDK again even if one is already installed"
    echo "  --with-rdma         Set up RDMA first when an NVIDIA/Mellanox card needs it"
    echo "  --workers-only      Only build netgen's tx_worker and rx_worker again"
    echo "  --skip-build        Only install the packages that DPDK needs (exit code 4)"
    echo "  --dpdk-dir DIR      Specify DPDK source directory"
    echo "  --help, -h          Show this help"
}

# Main installation flow
main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --auto)         AUTO_MODE=1 ;;
            --rebuild)      REBUILD=1 ;;
            --with-rdma)    WITH_RDMA=1 ;;
            --workers-only) WORKERS_ONLY=1; AUTO_MODE=1 ;;
            --skip-build)   SKIP_BUILD=1 ;;
            --dpdk-dir)
                if [[ $# -lt 2 ]]; then
                    log_error "--dpdk-dir needs a folder"
                    exit 2
                fi
                DPDK_DIR="$2"
                shift
                ;;
            --help|-h)
                usage
                exit 0
                ;;
            *)
                log_error "Unknown option: $1"
                echo "Use --help for usage information"
                exit 2
                ;;
        esac
        shift
    done

    # Nobody can answer without a terminal: never wait for an answer there.
    if [[ ! -t 0 ]]; then AUTO_MODE=1; fi
    if [[ "$AUTO_MODE" == "1" ]]; then
        exec </dev/null
        # Packages must not open a dialog (debconf, changed files, "which
        # services should be restarted?"), and must not restart services of
        # other software on this server.
        export DEBIAN_FRONTEND=noninteractive DEBIAN_PRIORITY=critical
        export APT_LISTCHANGES_FRONTEND=none NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
    fi
    INSTALLING=1

    # 'clear' fails without a real terminal, and with 'set -e' that ended the
    # script here before it had done anything.
    if [[ -t 1 ]]; then clear || true; fi
    echo -e "${BLUE}"
    echo "╔═══════════════════════════════════════════════════════════╗"
    echo "║                  DPDK Installation                        ║"
    echo "╚═══════════════════════════════════════════════════════════╝"
    echo -e "${NC}"
    rm -f "$APT_LOG"

    if [[ $WORKERS_ONLY -eq 1 ]]; then
        check_root
        update_workers
        return 0
    fi

    # Run installation steps. A step that DPDK can't do without ends the script
    # when it fails; the EXIT trap then says why. The IOMMU step comes before
    # the NIC binding, which needs it.
    step_preflight
    step_detect_dpdk_source
    step_install_dependencies
    # A DPDK that was here before must prove that netgen can use it.
    if [[ -n "$DPDK_PC" && $TX_WORKER_DONE -eq 0 ]]; then
        if build_worker tx_worker; then
            TX_WORKER_DONE=1
        else
            log_info "netgen can't use the DPDK that is already here: $WORKER_PROBLEM."
            log_info "It is left as it is, and netgen gets a DPDK of its own."
            DPDK_PC=""
            RX_WORKER_DONE=0
            allow_cancel        # the long part comes now
            check_rdma_before_build
            step_detect_dpdk_source
            step_install_dependencies
        fi
    fi
    step_build_dpdk
    if [[ -z "$DPDK_PC" ]]; then
        # Only when it was asked for, so it is no failure.
        RESULT_STATE="skipped"
        FAIL_REASON="DPDK itself was not built, as asked."
        if [[ -z "$(missing_essentials)" ]]; then
            FAIL_REASON="The packages that DPDK needs are installed. $FAIL_REASON"
        fi
        exit 4
    fi
    step_build_tx_worker
    # rx_worker is optional: a failure there doesn't stop the rest.
    step_build_rx_worker
    step_configure_hugepages
    step_configure_iommu
    step_load_vfio
    step_nic_binding
    step_configure_library_paths
    step_verification
    RESULT_STATE="ok"
    step_summary
}

# Run main function
main "$@"
