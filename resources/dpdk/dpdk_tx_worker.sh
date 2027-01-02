#!/usr/bin/env bash
# =============================================================================
# build_tx_worker.sh — DPDK UDP TX worker builder (fast path, mlx5/bnxt-safe)
#
#  • Builds tx_worker/tx_worker.c, which lies beside this script
#  • Meson+ninja build (and optional install)
#  • Optional BNXT-only PMD pack (to avoid mlx5 plugin tangles on mixed hosts)
#
#  TX worker highlights:
#    - Bulk mbuf alloc + header template memcpy
#    - Optional HW checksum offloads (IPv4 + UDP), or SW fallback
#    - Optional --no-udp-csum (legal for IPv4; sets UDP csum=0)
#    - Pacing by burst using TSC (target PPS) with partial-burst safety
#    - Signature in payload: "[<stream-id>#<seq>]" for your RX tracker
#
#  Quick build:
#    ./build_tx_worker.sh --install-deps
#
#  Quick run example (mlx5, ConnectX):
#    sudo ./tx_worker/build/tx_worker -l 1-2 -n 4 -a 0000:b5:00.0 -- \
#      --src-mac 5C:25:73:3F:36:2E --dst-mac 02:00:00:00:00:00 \
#      --src-ip 192.168.100.10 --dst-ip 192.168.100.11 \
#      --src-port 1234 --dst-port 4791 --size 64 \
#      --pps 1000 --duration 30 --stream-id demo
# =============================================================================

set -euo pipefail

show_help() {
  cat <<'EOF'
Usage:
  build_tx_worker.sh [options]

Options:
  --out-dir <dir>         Folder with tx_worker.c (default: tx_worker beside this script)
  --install-deps          Install build deps (meson, ninja, pkg-config, etc.)
  --dpdk-tree <path>      Path to a local DPDK build tree (find libdpdk.pc)
  --dpdk-pc-dir <dir>     Explicit directory containing libdpdk.pc
  --install               Run "ninja install" into --prefix (default /usr/local)
  --prefix <dir>          Install prefix (default /usr/local)
  --prepare-bnxt          Copy only BNXT PMD (librte_net_bnxt.so*) to a folder
  --bnxt-pmds-dir <dir>   BNXT PMD output dir (default: ~/dpdk_pmds_bnxt)
  --env-file <path>       Write env exports (TX_WORKER_BIN, RTE_EAL_PMD_PATH)
  -h, --help              Show this help

Typical:
  ./build_tx_worker.sh --install-deps
  ./build_tx_worker.sh --dpdk-tree /opt/dpdk-build
EOF
}

# ---------- defaults ----------
OUT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tx_worker"
PREFIX="/usr/local"
DPDK_TREE=""
DPDK_PC_DIR=""
DO_INSTALL_DEPS="0"
DO_INSTALL="0"
PREPARE_BNXT="0"
BNXT_PMDS_DIR="$HOME/dpdk_pmds_bnxt"
ENV_FILE=""

# ---------- args ----------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out-dir)        OUT_DIR="${2:?}"; shift 2 ;;
    --prefix)         PREFIX="${2:?}"; shift 2 ;;
    --dpdk-tree)      DPDK_TREE="${2:?}"; shift 2 ;;
    --dpdk-pc-dir)    DPDK_PC_DIR="${2:?}"; shift 2 ;;
    --install-deps)   DO_INSTALL_DEPS="1"; shift ;;
    --install)        DO_INSTALL="1"; shift ;;
    --prepare-bnxt|--isolate-bnxt) PREPARE_BNXT="1"; shift ;;
    --bnxt-pmds-dir)  BNXT_PMDS_DIR="${2:?}"; shift 2 ;;
    --env-file)       ENV_FILE="${2:?}"; shift 2 ;;
    -h|--help)        show_help; exit 0 ;;
    *) echo "Unknown arg: $1"; echo; show_help; exit 1 ;;
  esac
done

log() { echo -e "\033[1;34m[build]\033[0m $*"; }
warn(){ echo -e "\033[1;33m[warn]\033[0m  $*"; }
err() { echo -e "\033[1;31m[err]\033[0m   $*" >&2; }

if [[ ! -f "$OUT_DIR/tx_worker.c" ]]; then
  err "There is no tx_worker.c in $OUT_DIR. It comes with netgen: install netgen again, or name its folder with --out-dir."
  exit 1
fi

# ---------- deps ----------
if [[ "$DO_INSTALL_DEPS" == "1" ]]; then
  if command -v apt-get >/dev/null 2>&1; then
    log "Installing build deps (apt)…"
    
    # Retry logic for apt-get update (network issues)
    MAX_RETRIES=3
    RETRY_COUNT=0
    APT_UPDATE_SUCCESS=0
    
    while [[ $RETRY_COUNT -lt $MAX_RETRIES ]]; do
      log "Attempting apt-get update (attempt $((RETRY_COUNT + 1))/$MAX_RETRIES)..."
      
      # Try with timeout - Contents file errors are OK (they're optional metadata)
      UPDATE_OUTPUT=$(sudo apt-get update -y --option Acquire::http::Timeout=30 --option Acquire::ftp::Timeout=30 2>&1)
      UPDATE_EXIT=$?
      
      # Check if update succeeded (even with Contents errors)
      if echo "$UPDATE_OUTPUT" | grep -q "Reading package lists"; then
        log "Package lists updated successfully"
        # Filter out Contents errors from output (they're harmless)
        echo "$UPDATE_OUTPUT" | grep -v "Contents.*Connection timed out" || true
        APT_UPDATE_SUCCESS=1
        break
      fi
      
      # If exit code is 0 but no "Reading package lists", might still be OK
      if [[ $UPDATE_EXIT -eq 0 ]]; then
        log "apt-get update completed (some errors may be present, but continuing)"
        APT_UPDATE_SUCCESS=1
        break
      fi
      
      RETRY_COUNT=$((RETRY_COUNT + 1))
      if [[ $RETRY_COUNT -lt $MAX_RETRIES ]]; then
        warn "Update failed, retrying in 5 seconds..."
        sleep 5
      fi
    done
    
    if [[ $APT_UPDATE_SUCCESS -eq 0 ]]; then
      warn "apt-get update failed after $MAX_RETRIES attempts"
      warn "Trying to continue anyway (package lists may be stale)..."
    fi
    
    # Install packages (ignore update errors if packages are available)
    log "Installing build dependencies..."
    sudo apt-get install -y --option Acquire::http::Timeout=30 --option Acquire::ftp::Timeout=30 \
                            build-essential meson ninja-build pkg-config \
                            libnuma-dev libelf-dev libpcap-dev || {
      err "Package installation failed. You may need to:"
      err "  1. Check network connectivity"
      err "  2. Try a different Ubuntu mirror"
      err "  3. Manually install: build-essential meson ninja-build pkg-config libnuma-dev libelf-dev libpcap-dev"
      exit 1
    }
  elif command -v dnf >/dev/null 2>&1; then
    log "Installing build deps (dnf)…"
    sudo dnf install -y @development-tools meson ninja-build pkgconf-pkg-config \
                         numactl numactl-libs elfutils-libelf-devel libpcap-devel
  elif command -v yum >/dev/null 2>&1; then
    log "Installing build deps (yum)…"
    sudo yum groupinstall -y "Development Tools"
    sudo yum install -y meson ninja-build pkgconfig numactl numactl-libs \
                        elfutils-libelf-devel libpcap-devel
  else
    warn "Unknown package manager; install meson, ninja, pkg-config, libnuma-dev, libelf-dev, libpcap-dev"
  fi
fi
command -v meson >/dev/null || { err "meson not found. Use --install-deps."; exit 1; }
command -v ninja >/dev/null || { err "ninja not found. Use --install-deps."; exit 1; }
command -v pkg-config >/dev/null || { err "pkg-config not found. Use --install-deps."; exit 1; }

# ---------- workspace ----------
cd "$OUT_DIR"

# ---------- meson.build ----------
if [[ ! -f meson.build ]]; then
  log "Creating meson.build…"
  cat > meson.build <<'EOF_M'
project('tx_worker', 'c', version: '0.2', default_options: ['c_std=c11'])
dpdk = dependency('libdpdk', required: false)
if not dpdk.found()
  dpdk = dependency('dpdk')
endif
executable('tx_worker', 'tx_worker.c', dependencies: dpdk, install: true)
EOF_M
fi

# ---------- locate libdpdk.pc ----------
# Prioritize /usr/local installation (newly built DPDK) over system packages
if [[ -z "${PKG_CONFIG_PATH:-}" ]]; then
  export PKG_CONFIG_PATH="/usr/local/lib/x86_64-linux-gnu/pkgconfig:/usr/local/lib/pkgconfig"
else
  export PKG_CONFIG_PATH="/usr/local/lib/x86_64-linux-gnu/pkgconfig:/usr/local/lib/pkgconfig:${PKG_CONFIG_PATH}"
fi

FOUND_PC="0"
if pkg-config --exists libdpdk || pkg-config --exists dpdk; then
  FOUND_PC="1"
  # Verify we're using the correct DPDK installation
  DPDK_LIBDIR=$(pkg-config --variable=libdir libdpdk 2>/dev/null || echo "")
  if [[ "$DPDK_LIBDIR" == "/usr/lib/x86_64-linux-gnu" ]]; then
    # System DPDK found, but we want /usr/local - try to override
    if [[ -f "/usr/local/lib/x86_64-linux-gnu/pkgconfig/libdpdk.pc" ]]; then
      log "Found system DPDK, but prioritizing /usr/local installation"
      export PKG_CONFIG_PATH="/usr/local/lib/x86_64-linux-gnu/pkgconfig:/usr/local/lib/pkgconfig"
      if pkg-config --exists libdpdk; then
        FOUND_PC="1"
      fi
    fi
  fi
else
  if [[ -n "$DPDK_PC_DIR" ]]; then
    export PKG_CONFIG_PATH="$DPDK_PC_DIR:${PKG_CONFIG_PATH}"
  elif [[ -n "$DPDK_TREE" ]]; then
    PC=$(find "$DPDK_TREE"/build -name 'libdpdk.pc' -print -quit || true)
    if [[ -n "$PC" ]]; then
      export PKG_CONFIG_PATH="$(dirname "$PC"):${PKG_CONFIG_PATH}"
    fi
  fi
  if pkg-config --exists libdpdk || pkg-config --exists dpdk; then
    FOUND_PC="1"
  fi
fi
[[ "$FOUND_PC" == "1" ]] || { err "Could not locate libdpdk via pkg-config. Use --dpdk-tree or --dpdk-pc-dir."; exit 1; }

# ---------- build ----------
# Always use --wipe for reconfigure to ensure clean state when PKG_CONFIG_PATH changes
if [[ ! -d build ]]; then
  log "Meson setup (prefix=$PREFIX)…"
  meson setup build --prefix "$PREFIX"
else
  log "Meson reconfigure (with --wipe to clear cache)…"
  meson setup build --prefix "$PREFIX" --wipe
fi

log "Building…"
ninja -C build

if [[ "$DO_INSTALL" == "1" ]]; then
  log "Installing to $PREFIX…"
  sudo ninja -C build install
  sudo ldconfig || true
fi

# ---------- BNXT-only PMD pack (optional) ----------
if [[ "$PREPARE_BNXT" == "1" ]]; then
  log "Preparing BNXT-only PMD directory at: $BNXT_PMDS_DIR"
  mkdir -p "$BNXT_PMDS_DIR"
  FOUND="0"
  PMD_DIRS=$(ls -d /usr/local/lib*/x86_64-linux-gnu/dpdk/pmds-* /usr/local/lib*/dpdk/pmds-* 2>/dev/null | sort -V || true)
  for d in $PMD_DIRS; do
    if ls "$d"/librte_net_bnxt.so* >/dev/null 2>&1; then
      cp -v "$d"/librte_net_bnxt.so* "$BNXT_PMDS_DIR"/
      FOUND="1"; break
    fi
  done
  if [[ "$FOUND" != "1" ]]; then
    libdir="$(pkg-config --variable=libdir libdpdk 2>/dev/null || pkg-config --variable=libdir dpdk 2>/dev/null || true)"
    if [[ -n "${libdir:-}" ]]; then
      PC_DIRS=$(ls -d "$libdir"/dpdk/pmds-* 2>/dev/null | sort -V || true)
      for d in $PC_DIRS; do
        if ls "$d"/librte_net_bnxt.so* >/dev/null 2>&1; then
          cp -v "$d"/librte_net_bnxt.so* "$BNXT_PMDS_DIR"/
          FOUND="1"; break
        fi
      done
    fi
  fi
  if [[ "$FOUND" != "1" ]]; then
    BNXT=$(find /usr/local /usr -name 'librte_net_bnxt.so*' 2>/dev/null | head -n1 || true)
    if [[ -n "${BNXT:-}" ]]; then
      cp -v "$(dirname "$BNXT")"/librte_net_bnxt.so* "$BNXT_PMDS_DIR"/
      FOUND="1"
    fi
  fi
  if [[ "$FOUND" == "1" ]]; then
    log "BNXT PMD ready in $BNXT_PMDS_DIR"
  else
    warn "BNXT PMD not found on this host."
  fi
fi

# ---------- env file ----------
BIN="$(readlink -f build/tx_worker)"
if [[ -n "$ENV_FILE" ]]; then
  log "Writing env file: $ENV_FILE"
  {
    echo "export TX_WORKER_BIN=\"$BIN\""
    if [[ "$PREPARE_BNXT" == "1" ]]; then
      echo "export RTE_EAL_PMD_PATH=\"$BNXT_PMDS_DIR\""
    fi
  } > "$ENV_FILE"
  echo "source \"$ENV_FILE\"   # exports TX_WORKER_BIN${PREPARE_BNXT:+ and RTE_EAL_PMD_PATH}"
fi

log "Done. Binary: $BIN"
echo "Run examples:"
echo "  sudo $BIN -l 1-2 -n 4 -a 0000:b5:00.0 -- \\"
echo "    --src-mac 5C:25:73:3F:36:2E --dst-mac 02:00:00:00:00:00 --src-ip 192.168.100.10 --dst-ip 192.168.100.11 \\"
echo "    --src-port 1234 --dst-port 4791 --size 64 --pps 1000 --duration 30 --stream-id demo"
echo "  # Line-ish rate small frames:"
echo "  sudo $BIN -l 1-2 -n 4 -a 0000:b5:00.0 -- --src-mac 5C:25:73:3F:36:2E --dst-mac 02:00:00:00:00:00 \\"
echo "    --src-ip 192.168.100.10 --dst-ip 192.168.100.11 --src-port 1234 --dst-port 4791 --size 64 --pps 0 --stream-id flood"
