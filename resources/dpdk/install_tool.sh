#!/bin/bash
# =============================================================================
# install_tool.sh — Docker, Ollama with its language model, telemetry, or one
# package
# =============================================================================
#   sudo install_tool.sh docker|ollama|model|telemetry [--auto]
#   sudo install_tool.sh package NAME
#
# docker: the package docker.io of Ubuntu and Debian. netgen runs every device
#   that uses BGP, OSPF, IS-IS or DHCP in a container. Nothing is replaced or
#   removed: a server that has containerd.io of Docker's own package source gets
#   docker-ce from there, and that containerd stays in its version.
#
# ollama: answers in Netgen AI without a cloud service. Its own install
#   script also installs NVIDIA drivers, this one leaves the drivers alone. The
#   program goes to /usr/local, runs as the user "ollama" and answers only on
#   this server (127.0.0.1:11434).
#
# model: the language model for it, 2 GB. An install of its own: it takes long on
#   a slow line, and nothing else has to wait for it. With NETGEN_OLLAMA_FILE it is
#   one's own, a GGUF file on this server, which gets the name NETGEN_OLLAMA_MODEL.
#   A folder in the format of Hugging Face is converted first. The converter of
#   llama.cpp comes from github.com, pypi.org and download.pytorch.org, and stays in
#   /opt/netgen-convert. The new file is in NETGEN_OLLAMA_ROOM until Ollama has it.
#   Of an adapter (LoRA) NETGEN_OLLAMA_BASE is the folder of its model: both become one.
#
# telemetry: Telegraf, which reads the switches, and Prometheus, which stores
#   what comes and answers queries. The versions that netgen is tested with, from
#   their makers, or from the folder where the client puts them when this server
#   has no internet. Both run as the user "netgen-telemetry" out of
#   /opt/netgen-telemetry. Asking the database needs a password from the start.
#
# package: one small package of the system, such as ethtool.
#
# The last line of the output always says how it ended:
#   DOCKER-RESULT ok|failed reason=<one sentence>
#   (or OLLAMA-, MODEL-, TELEMETRY-, PACKAGE-)
# "ok" can have a reason too: something that is still missing. Exit code 0: ok.
#
# Invoked by the admin console (POST /api/admin/install_tool/docker|ollama|
# model|telemetry, and /api/admin/deps/install for a package).
# install_checks.py says before if it can work.
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${HOME:=/root}"
export HOME

MODEL="${NETGEN_OLLAMA_MODEL:-llama3.2}"
MODEL_FILE="${NETGEN_OLLAMA_FILE:-}"    # one's own model on this server, a GGUF file or a folder
MODEL_BASE="${NETGEN_OLLAMA_BASE:-}"    # when it is an adapter: the folder of its model
MODEL_ROOM="${NETGEN_OLLAMA_ROOM:-/var/tmp}"
OLLAMA_RELEASES="https://github.com/ollama/ollama/releases"
OLLAMA_ADDRESS="http://127.0.0.1:11434"
MODEL_STORE="https://registry.ollama.ai/"

log_info()    { echo "[INFO] $1"; }
log_success() { echo "[✓] $1"; }
log_warning() { echo "[!] $1"; }
log_error()   { echo "[✗] $1"; }
log_step() {
    echo ""
    echo "═══ $1 ═══"
}

TOOL=""
PACKAGE=""
if [[ "${1:-}" == "package" && $# -eq 2 && "$2" =~ ^[a-z0-9][a-z0-9.+-]+$ ]]; then
    TOOL="package"
    PACKAGE="$2"
    shift 2
fi
for arg in "$@"; do
    case "$arg" in
        docker|ollama|model|telemetry) TOOL="$arg" ;;
        --auto) ;;
        *) TOOL=""; break ;;
    esac
done
if [[ -z "$TOOL" ]]; then
    echo "Usage: $0 docker|ollama|model|telemetry [--auto], or $0 package NAME"
    exit 2
fi

# Whatever happens, the last line says how it ended.
RESULT_STATE="failed"
RESULT_REASON="The install was stopped before its end."
WORK=""
# What the server console sent is only needed until Ollama has its own copy.
drop_sent_file() {
    if [[ "$MODEL_FILE" == */netgen-uploads/*.gguf && "$MODEL_FILE" != *..* ]]; then
        rm -f "${MODEL_FILE:?}"
    fi
}
# What this conversion of a folder made, and its converter when that is not complete.
CONVERTER=/opt/netgen-convert
CONVERTER_VERSION=f1abd29bce8675f9c57a8d970e8a520b37f87b2a      # v1.3.0 of llama.cpp
CONVERTER_HERE="$CONVERTER/${CONVERTER_VERSION:0:12}"
CONVERTER_SOURCE="https://github.com/ggml-org/llama.cpp/archive"
ROOM=""
CONVERTER_BEGUN=""      # by this one: other installs can run at the same time
drop_converted() {
    if [[ "$ROOM" == /*/netgen-convert.?????? && "$ROOM" != *..* ]]; then
        rm -rf "${ROOM:?}"
        rm -f "$CONVERTER/room"
    fi
    ROOM=""
    if [[ -n "$CONVERTER_BEGUN" && ! -f "$CONVERTER_HERE/ready" ]]; then rm -rf "${CONVERTER_HERE:?}"; fi
}
# The model that had this name before one's own took it. It comes back when the
# new one can't run.
OLD_MODEL=""
settle_old_model() {
    if [[ -z "$OLD_MODEL" ]]; then return 0; fi
    if [[ "$(have_model)" == yes ]] || at_ollama copy "$OLD_MODEL" "$MODEL"; then
        at_ollama delete "$OLD_MODEL" || true
    fi
    OLD_MODEL=""
}
on_exit() {
    local rc="${1:-$?}"
    trap '' TERM INT        # this is to be finished, also when a part of it fails
    trap - EXIT
    set +e
    if [[ -n "${APT_PART:-}" ]]; then rm -f "$APT_PART"; fi
    if [[ "$WORK" == /var/tmp/netgen-ollama.* || "$WORK" == /var/tmp/netgen-telemetry.* ]]; then
        rm -rf "${WORK:?}"
    fi
    drop_sent_file
    drop_converted
    settle_old_model
    echo "$(printf '%s' "$TOOL" | tr '[:lower:]' '[:upper:]')-RESULT $RESULT_STATE reason=$(printf '%s' "$RESULT_REASON" | tr '\r\n\t' '   ')"
    exit "$rc"
}
trap on_exit EXIT
# The code of the last command can be 0. Not "exit 143": when the script was
# ending by itself in that moment, that would leave out the rest of on_exit.
trap 'on_exit 143' TERM
trap 'on_exit 130' INT

fail() {
    RESULT_REASON="$1"
    log_error "$1"
    exit 1
}
done_with() {
    RESULT_STATE="ok"
    RESULT_REASON="${1:-}"
    if [[ -n "$RESULT_REASON" ]]; then log_warning "$RESULT_REASON"; fi
    exit 0
}

if [[ "$(id -u)" -ne 0 ]]; then
    fail "This script must be run as root (use sudo)."
fi

# Packages must not open a dialog, and must not restart services of other
# software on this server.
export DEBIAN_FRONTEND=noninteractive DEBIAN_PRIORITY=critical
export APT_LISTCHANGES_FRONTEND=none NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1

# apt_run: an apt command that waits when another program installs packages.
source "$SCRIPT_DIR/apt_wait.sh"

# get_packages NAME...: --no-remove: apt stops rather than take one away.
APT_LOG=/tmp/netgen_tool_apt.log
get_packages() {
    if ! command -v apt-get >/dev/null 2>&1; then
        fail "netgen can install this only on Ubuntu and Debian (apt-get is missing here)."
    fi
    log_info "Updating the package lists..."
    (umask 077 && : > "$APT_LOG")
    if ! APT_QUIET=1 apt_run "apt-get update -o APT::Sandbox::User=root -o Acquire::http::Timeout=30"; then
        log_warning "Not every package source of this server works. Going on with the others."
        { grep -E 'NO_PUBKEY|no longer signed|404 +Not Found|^E: ' "$APT_LOG" || true; } | sort -u | head -5
    fi
    log_info "Installing: $*"
    (umask 077 && : > "$APT_LOG")
    if apt_run "apt-get install -y --no-remove --no-install-recommends \
            -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
            -o APT::Sandbox::User=root -o Acquire::http::Timeout=30 \
            -o DPkg::Lock::Timeout=600 $*"; then
        return 0
    fi
    if [[ $APT_LOCKED -eq 1 ]]; then
        fail "Another program kept the package system of this server busy for $((APT_LOCK_WAIT / 60)) minutes. Try again when it has finished."
    fi
    # What a package said before it gave up. apt only says then that dpkg
    # "returned an error code".
    local why
    why="$(awk '/^dpkg: error processing (package|archive) / {
                    print $5 " could not be set up" (last == "" ? "" : ": " last); exit }
                { last = /^(Setting up|Unpacking|Preparing to unpack) / ? "" : $0 }' \
           "$APT_LOG" | cut -c1-300)"
    # apt's own words: what it could not find, or would have to remove.
    if [[ -z "$why" ]]; then
        why="$({ grep -E '^E: ' "$APT_LOG" || true; } | head -1 | cut -c4-200)"
    fi
    fail "The package system could not install $*: ${why:-see the lines above}"
}

# ---- Docker -----------------------------------------------------------------

docker_version() {
    timeout 20 docker version --format '{{.Server.Version}}' 2>/dev/null
}

DOCKER=""           # its version, when it answers
docker_answers() {
    local _
    for _ in $(seq 1 30); do
        DOCKER="$(docker_version || true)"
        if [[ -n "$DOCKER" ]]; then return 0; fi
        if systemctl is-failed --quiet docker.service 2>/dev/null; then return 1; fi
        sleep 1
    done
    return 1
}

install_docker() {
    log_step "Part 1 of 2: Package"
    if command -v docker >/dev/null 2>&1; then
        log_info "Docker is on this server already."
    else
        local packages certificates=""
        packages="$(python3 "$SCRIPT_DIR/install_checks.py" docker-packages 2>/dev/null || true)"
        if [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then certificates="ca-certificates"; fi
        # shellcheck disable=SC2086  # several names
        get_packages ${packages:-docker.io} $certificates
    fi
    log_step "Part 2 of 2: Start"
    systemctl enable --now docker.service 2>&1 | tail -3 || \
        log_warning "The service of Docker did not start at once."
    local why=""
    if ! docker_answers && ! systemctl is-active --quiet docker.service 2>/dev/null; then
        # When Docker was removed from this server before, its old socket can
        # still be open, and then the new Docker does not start (Ubuntu 24.04).
        log_info "Docker did not start. It is tried once more with a new socket..."
        systemctl stop docker.service docker.socket 2>/dev/null || true
        systemctl reset-failed docker.service docker.socket 2>/dev/null || true
        systemctl start docker.socket 2>/dev/null || true
        systemctl enable --now docker.service 2>&1 | tail -3 || true
        docker_answers || true
    fi
    if [[ -z "$DOCKER" ]]; then
        { journalctl -u docker.service -n 15 --no-pager 2>/dev/null || true; } | cut -c1-300
        why="$({ journalctl -u docker.service -t dockerd -n 30 -o cat --no-pager 2>/dev/null || true; } | \
            { grep -iE 'fail|error' || true; } | tail -1 | sed -E 's/^time=.* msg=//; s/"//g; s/\.$//' | cut -c1-250)"
        fail "Docker is installed, but it does not answer${why:+: $why}. More is in its log: journalctl -u docker.service"
    fi
    log_success "Docker $DOCKER answers."
    done_with
}

# ---- Ollama -----------------------------------------------------------------

ollama_version() {
    { curl -fsS --noproxy '*' -m 5 "$OLLAMA_ADDRESS/api/version" 2>/dev/null || true; } | \
        sed -n 's/.*"version":"\([^"]*\)".*/\1/p'
}

# Follows a download, so that the log does not stand still.
WHY=""      # why the last download did not work, for the message at the end
download() {
    local url="$1" file="$2" total size last=-1 pid tenth rc=0
    total="$({ curl -fsSIL -m 60 "$url" || true; } | tr -d '\r' | \
        awk 'tolower($1) == "content-length:" {n = $2} END {print n + 0}')"
    curl -fsSL --retry 5 --retry-delay 5 --connect-timeout 30 \
        --speed-limit 1000 --speed-time 120 -C - -o "$file" "$url" 2>"$file.why" &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        sleep 2
        size="$(stat -c %s "$file" 2>/dev/null || echo 0)"
        if [[ "$total" -gt 0 ]]; then
            tenth=$((size * 10 / total))
            if [[ $tenth -ne $last ]]; then
                log_info "  $((tenth * 10))% of $((total / 1000000)) MB"
                last=$tenth
            fi
        fi
    done
    wait "$pid" || rc=$?
    if [[ $rc != 0 ]]; then
        cat "$file.why"
        WHY="$(sed -n '$s/^curl: ([0-9]*) //p' "$file.why")"
        WHY="${WHY:-curl ended with code $rc}"
        WHY="${WHY%.}"
    fi
    rm -f "$file.why"
    return $rc
}

get_ollama() {
    local arch tag name sum missing=() leave_out=()
    case "$(uname -m)" in
        x86_64) arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) fail "There is no Ollama for this processor ($(uname -m))." ;;
    esac
    for name in curl zstd; do
        command -v "$name" >/dev/null 2>&1 || missing+=("$name")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then get_packages "${missing[@]}"; fi

    # One release for the program and for its checksum, also when a new one
    # comes out right now.
    tag="$({ curl -fsSI -m 60 "$OLLAMA_RELEASES/latest" || true; } | tr -d '\r' | \
        sed -n 's|^[Ll]ocation: .*/releases/tag/\([^/ ]*\)$|\1|p')"
    if [[ -z "$tag" ]]; then
        fail "GitHub does not say which version of Ollama is the newest. Is github.com reachable from this server?"
    fi
    name="ollama-linux-$arch.tar.zst"
    # Not /tmp: that can be memory.
    WORK="$(mktemp -d /var/tmp/netgen-ollama.XXXXXX)"
    log_info "Downloading Ollama $tag ($name)..."
    if ! download "$OLLAMA_RELEASES/download/$tag/$name" "$WORK/$name"; then
        fail "Ollama could not be downloaded from github.com: $WHY."
    fi
    sum="$({ curl -fsSL -m 60 "$OLLAMA_RELEASES/download/$tag/sha256sum.txt" || true; } | \
        awk -v f="./$name" '$2 == f {print $1}')"
    if [[ -z "$sum" ]]; then
        fail "The checksum of Ollama could not be downloaded from github.com."
    fi
    if [[ "$(sha256sum "$WORK/$name" | cut -d' ' -f1)" != "$sum" ]]; then
        fail "The download of Ollama is damaged: its checksum is wrong. Try again."
    fi
    log_success "Downloaded, the checksum is right."

    if ! grep -qs '^0x10de' /sys/bus/pci/devices/*/vendor; then
        log_info "No NVIDIA GPU here: the 2.5 GB of files for one are left out."
        leave_out=(--exclude='lib/ollama/cuda*' --exclude='lib/ollama/mlx_cuda*')
    fi
    log_info "Unpacking to /usr/local..."
    mkdir "$WORK/new"
    if ! zstd -dc "$WORK/$name" | tar -x --no-same-owner \
            ${leave_out[@]+"${leave_out[@]}"} -C "$WORK/new"; then
        fail "The download of Ollama could not be unpacked. Is there enough disk space?"
    fi
    if [[ ! -x "$WORK/new/bin/ollama" || ! -d "$WORK/new/lib/ollama" ]]; then
        fail "The download of Ollama has other files than this script expects."
    fi
    hold_cancel
    # Files of an earlier Ollama without its program: a new one brings its own.
    mkdir -p /usr/local/bin /usr/local/lib
    rm -rf /usr/local/lib/ollama
    # The program last: without it the next try starts from the beginning.
    if ! mv "$WORK/new/lib/ollama" /usr/local/lib/ollama || \
            ! install -m 755 "$WORK/new/bin/ollama" /usr/local/bin/ollama; then
        rm -f /usr/local/bin/ollama
        fail "Ollama could not be copied to /usr/local. Is there enough disk space?"
    fi
    allow_cancel
    log_success "Ollama $tag is in /usr/local."
}

start_ollama() {
    local unit=/etc/systemd/system/ollama.service group _
    if ! systemctl cat ollama.service >/dev/null 2>&1; then
        hold_cancel
        if ! id ollama >/dev/null 2>&1; then
            useradd -r -s /bin/false -U -m -d /usr/share/ollama ollama
        fi
        for group in render video; do
            if getent group "$group" >/dev/null 2>&1; then
                usermod -a -G "$group" ollama
            fi
        done
        {
            echo "[Unit]"
            echo "Description=Ollama Service"
            echo "After=network-online.target"
            echo ""
            echo "[Service]"
            echo "ExecStart=$(command -v ollama) serve"
            echo "User=ollama"
            echo "Group=ollama"
            echo "Restart=always"
            echo "RestartSec=3"
            echo "Environment=\"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\""
            if [[ -n "$PROXY" ]]; then
                echo "Environment=\"HTTPS_PROXY=$PROXY\" \"NO_PROXY=localhost,127.0.0.1\""
            fi
            echo ""
            echo "[Install]"
            echo "WantedBy=multi-user.target"
        } > "$unit"
        systemctl daemon-reload
        allow_cancel
        log_success "Wrote $unit. Ollama starts with the server."
    fi
    systemctl enable --now ollama.service 2>&1 | tail -3 || true
    for _ in $(seq 1 60); do
        if [[ -n "$(ollama_version)" ]]; then return 0; fi
        sleep 1
    done
    { journalctl -u ollama.service -n 15 --no-pager 2>/dev/null || true; } | cut -c1-300
    fail "Ollama is installed, but it does not answer. The lines above say why."
}

# A server can have an IPv6 address and still no way out over IPv6. Ollama then
# waits for the IPv6 address of its model store for ever and never tries the
# IPv4 one. So: IPv4 only, where IPv6 leads nowhere and IPv4 works. An Ollama
# that was told where to listen may be used over IPv6, it stays as it is.
ipv6_leads_nowhere() {
    local rc=0
    curl -6 -sS -o /dev/null -m 6 "$MODEL_STORE" 2>/dev/null || rc=$?
    # 7: no connection, 28: no answer in time. 6 is a name without IPv6.
    [[ $rc == 7 || $rc == 28 ]] || return 1
    curl -4 -sS -o /dev/null -m 10 "$MODEL_STORE" 2>/dev/null
}

keep_ollama_on_ipv4() {
    local extra=/etc/systemd/system/ollama.service.d/netgen-ipv4.conf _
    if [[ -n "$PROXY" || -e "$extra" ]] || ! ipv6_leads_nowhere; then return 0; fi
    if systemctl show ollama.service -p Environment 2>/dev/null | grep -q OLLAMA_HOST; then
        log_warning "This server has no way out over IPv6. If the download stands still, that is why."
        return 0
    fi
    log_info "This server has no way out over IPv6. Ollama will use IPv4 only."
    hold_cancel         # Ollama starts again with it, or it is taken away
    mkdir -p "${extra%/*}"
    {
        echo "# From netgen: IPv6 leads nowhere on this server, downloads would hang."
        echo "[Service]"
        echo "RestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK"
    } > "$extra"
    systemctl daemon-reload
    systemctl restart ollama.service 2>&1 | tail -3 || true
    for _ in $(seq 1 60); do
        if [[ -n "$(ollama_version)" ]]; then allow_cancel; return 0; fi
        sleep 1
    done
    # It must not be worse than before.
    rm -f "$extra"
    systemctl daemon-reload
    systemctl restart ollama.service 2>&1 | tail -3 || true
    allow_cancel
    log_warning "Ollama did not start with IPv4 only, it runs as before."
}

# Prints how far it is, and at the end why it did not work. Ollama itself needs
# 20 minutes to give up when no data comes, so this ends it: exit code 2. 3 is
# another trouble of the network, its words are in $WORK/why. Both are worth another try.
get_model() {
    python3 - "$OLLAMA_ADDRESS" "$MODEL" "$STANDS_STILL" "$WORK/why" <<'PY'
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request

address, model, still = sys.argv[1], sys.argv[2], float(sys.argv[3])
ask = urllib.request.Request(
    address + "/api/pull", json.dumps({"model": model}).encode(),
    {"Content-Type": "application/json"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
answers = queue.Queue()


def read():
    try:
        with opener.open(ask, timeout=600) as lines:
            for line in lines:
                answers.put(json.loads(line))
        answers.put(None)
    except urllib.error.HTTPError as exc:
        answers.put({"error": exc.read().decode("utf-8", "replace")[:300]})
    except (OSError, ValueError) as exc:
        answers.put({"error": str(exc)})


def stands_still():
    print(f"[!] No data for {limit:.0f} seconds, at "
          f"{done // 1000000} of {total // 1000000} MB.")
    sys.exit(2)


def hold_cancel():
    """As in apt_wait.sh. When Ollama has it all, it checks it and keeps it,
    also when nobody waits for that. Ended now, nobody knew what is there."""
    try:
        with open(os.environ.get("NETGEN_INSTALL_TURN") or "", "x") as file:
            file.write("held")
    except OSError:
        pass


# Beside it, because Ollama can say nothing for a long time.
threading.Thread(target=read, daemon=True).start()
said, printed, last, moved, answer = -5, 0.0, (0, 0), time.monotonic(), {}
total = done = 0
limit = still
while True:
    try:
        new = answers.get(timeout=max(.01, moved + limit - time.monotonic()))
    except queue.Empty:
        stands_still()
    if new is None:
        break
    answer, now = new, time.monotonic()
    if answer.get("error") or answer.get("status") == "success":
        break
    if "total" in answer:
        total, done = answer["total"] or 0, answer.get("completed") or 0
    # Only data counts, not the name of the next file. When all is here, Ollama
    # checks it, which takes minutes on a slow disk.
    pulls = str(answer.get("status")).startswith("pulling")
    limit = still if pulls else 600
    if total and not pulls:
        hold_cancel()
    if done and (total, done) != last:
        last, moved = (total, done), now
    elif now - moved >= limit:
        stands_still()
    if total > 50e6:
        percent = int(done * 100 / total + .001)
        # On a slow line a sign of life every 15 seconds.
        if percent // 5 != said // 5 or percent != said and now - printed > 15:
            said, printed = percent, now
            print(f"[INFO]   {percent}% of {total // 1000000} MB",
                  flush=True)
if answer.get("status") != "success":
    why = " ".join(str(answer.get("error") or "The download stopped early.").split())
    # Without the long signed addresses.
    why = re.sub(r'"?https?://([^/"\s]+)[^"\s]*"?', r"\1", why).rstrip(".")
    print(f"[✗] {why}.")
    with open(sys.argv[4], "w", encoding="utf-8") as file:
        file.write(why[:250])
    sys.exit(3 if re.search(r"time.?out|deadline|no such host|lookup|refused|unreachable|reset by|EOF|max retries",
                            why, re.I) else 1)
PY
}

# Where Ollama has its models: as its service says, or in the home of its user.
ollama_folder() {
    local own
    own="$(systemctl show ollama.service -p Environment 2>/dev/null | grep -oE 'OLLAMA_MODELS=[^" ]+' | cut -d= -f2- || true)"
    echo "${own:-/usr/share/ollama/.ollama/models}"
}
# give_model: Ollama gets $MODEL_FILE as $MODEL. Exit code 1: the reason is in
# $WORK/why; 2: also that, and Ollama has the file, but can't use it.
give_model() {
    python3 - "$OLLAMA_ADDRESS" "$MODEL" "$MODEL_FILE" "$WORK/why" "$(ollama_folder)" <<'PY'
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

address, model, path, reason, folder = sys.argv[1:]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
size = os.path.getsize(path)
said, printed, done, copy = -5, 0.0, 0, ""


def fail(why, code):
    # Ollama keeps a file that no model uses for an hour, and then until it starts again.
    if code == 2 and copy:
        try:
            os.remove(copy)
        except OSError as exc:
            print(f"[!] The copy that Ollama has of it is not deleted: {exc}")
    why = " ".join(str(why).split()).rstrip(".")
    print(f"[✗] {why}.")
    with open(reason, "w", encoding="utf-8") as file:
        file.write(why[:250])
    sys.exit(code)


def ask(what, data=None, method=None, **headers):
    return opener.open(urllib.request.Request(
        f"{address}/api/{what}", data, headers, method=method), timeout=3600)


def words(exc):
    if not isinstance(exc, urllib.error.HTTPError):
        return exc
    text = exc.read().decode("utf-8", "replace")
    try:
        return json.loads(text)["error"]
    except (ValueError, KeyError, TypeError):
        return text or exc


class Told:
    """The file, which says how far it is. It is read twice: once to know its
    sum, and once for Ollama."""
    def __init__(self):
        self.file = open(path, "rb")

    def read(self, count=-1):
        global said, printed, done
        part = self.file.read(min(count, 1 << 20) if count > 0 else 1 << 20)
        done += len(part)
        percent, now = min(100, int(done * 50 / size + .001)), time.monotonic()
        if size > 50e6 and part and (percent // 5 != said // 5 or percent != said and now - printed > 15):
            said, printed = percent, now
            print(f"[INFO]   {percent}% of {size // 1000000} MB", flush=True)
        return part


try:
    file, total = Told(), hashlib.sha256()
    while True:
        part = file.read()
        if not part:
            break
        total.update(part)
    digest = "sha256:" + total.hexdigest()
    try:
        ask(f"blobs/{digest}", method="HEAD").close()
        print("[INFO] Ollama has this file already.", flush=True)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        ask(f"blobs/{digest}", Told(), "POST", **{"Content-Length": str(size)}).close()
        copy = os.path.join(folder, "blobs", digest.replace(":", "-"))
except (OSError, ValueError) as exc:
    fail(words(exc), 1)
print("[INFO] Ollama reads it...", flush=True)
try:
    answer = {}
    with ask("create", json.dumps({"model": model, "files": {"model.gguf": digest}}).encode(),
             **{"Content-Type": "application/json"}) as lines:
        for line in lines:
            answer = json.loads(line)
            if answer.get("error") or answer.get("status") == "success":
                break
    if answer.get("status") != "success":
        fail(re.sub(r"\S*/blobs/\S+", "the file", str(answer.get("error") or "It ended without a reason")), 2)
except (OSError, ValueError) as exc:
    fail(words(exc), 2)
PY
}
# at_ollama copy FROM TO, or at_ollama delete NAME: with the models that it has.
at_ollama() {
    python3 - "$OLLAMA_ADDRESS" "$@" <<'PY'
import json
import sys
import urllib.request

address, what, *names = sys.argv[1:]
said = dict(zip(("source", "destination") if what == "copy" else ("model",), names))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    opener.open(urllib.request.Request(
        f"{address}/api/{what}", json.dumps(said).encode(), {"Content-Type": "application/json"},
        method="POST" if what == "copy" else "DELETE"), timeout=60).close()
except (OSError, ValueError) as exc:
    sys.exit(f"[!] Ollama did not {what} the model {names[0]}: {exc}")
PY
}
# "yes" when the model is on this server. Ollama names only those that are complete.
have_model() {
    python3 - "$OLLAMA_ADDRESS" "$MODEL" <<'PY'
import json
import sys
import urllib.request

address, model = sys.argv[1:]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(address + "/api/tags", timeout=10) as said:
        have = [one.get("name") for one in json.load(said)["models"]]
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    have = []
print("yes" if model in have or model + ":latest" in have else "")
PY
}

# "ok" when the model answers a question, else why it does not: a server
# without enough memory can download a model and never load it.
ask_model() {
    python3 - "$OLLAMA_ADDRESS" "$MODEL" <<'PY'
import json
import sys
import urllib.error
import urllib.request

address, model = sys.argv[1:]
ask = urllib.request.Request(
    address + "/api/generate",
    json.dumps({"model": model, "prompt": "Answer with one word: ready?",
                "stream": False, "options": {"num_predict": 8}}).encode(),
    {"Content-Type": "application/json"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(ask, timeout=300) as said:
        answer = json.load(said)
    why = "" if answer.get("response") else answer.get("error") or "the answer was empty"
except urllib.error.HTTPError as exc:
    why = exc.read().decode("utf-8", "replace")
    try:
        why = json.loads(why)["error"]
    except (ValueError, KeyError, TypeError):
        pass
except (OSError, ValueError) as exc:
    why = str(exc)
print("ok" if not why else " ".join(str(why).split())[:300].rstrip(".") + ".")
PY
}

# never_runs ANSWER: why this Ollama can't load the model at all. "" when it may
# answer the next time, for example when there is no memory for it right now.
never_runs() {
    local why="${1##*rror loading model: }"
    if [[ "$1" != *"rror loading model"* && "$1" != *"nknown model architecture"* ]]; then return 0; fi
    if printf '%s' "$1" | grep -qiE 'alloc|memory|cuda|killed'; then return 0; fi
    printf '%s' "${why%.}"
}

# "It runs on the CPU.", or on the GPU with its name, "" when it is not known.
# The part of netgen that shows it everywhere else says it. Right after a
# question the model is loaded.
where_it_runs() {
    local python="${NETGEN_PYTHON:-/opt/netgen-server/netgen-venv/bin/python}"
    if [[ ! -x "$python" ]]; then return 0; fi
    (cd "${NETGEN_HOME:-/}" && "$python" -m utils.ai.model "$OLLAMA_ADDRESS" 2>/dev/null) || true
}

PROXY=""
use_proxy() {
    # The one that the package system uses, when the server has one.
    PROXY="${https_proxy:-${HTTPS_PROXY:-}}"
    if [[ -z "$PROXY" ]]; then
        PROXY="$(python3 "$SCRIPT_DIR/install_checks.py" proxy 2>/dev/null || true)"
    fi
    if [[ -n "$PROXY" ]]; then
        log_info "Using the proxy of this server."
        export https_proxy="$PROXY"
    fi
}

install_ollama() {
    local _
    use_proxy
    log_step "Part 1 of 2: Program"
    if [[ "${NETGEN_OLLAMA_AGAIN:-}" == 1 ]] && command -v ollama >/dev/null 2>&1; then
        # A newer one, or one that has its files for the GPU of this server.
        if [[ "$(command -v ollama)" != /usr/local/bin/ollama ]]; then
            fail "Ollama is in $(command -v ollama) here. Neither netgen nor the installer of Ollama puts it there, so it is left as it is. Update it in the way it was installed."
        fi
        log_info "Ollama $(ollama_version) is here. The newest one takes its place, the language models stay."
        get_ollama
        hold_cancel         # the old one runs without its files until then
        log_info "Ollama starts again..."
        systemctl restart ollama.service 2>&1 | tail -3 || true
        for _ in $(seq 1 60); do
            if [[ -n "$(ollama_version)" ]]; then break; fi
            sleep 1
        done
        allow_cancel
    elif command -v ollama >/dev/null 2>&1; then
        log_info "Ollama is on this server already."
    else
        get_ollama
    fi
    log_step "Part 2 of 2: Service"
    if ! command -v curl >/dev/null 2>&1; then get_packages curl; fi
    if [[ -n "$(ollama_version)" ]]; then
        log_info "It runs already."
    else
        start_ollama
    fi
    log_success "Ollama $(ollama_version) answers on this server."
    done_with
}

STANDS_STILL=90         # seconds without data
install_model() {
    local said why
    if [[ -z "$MODEL_FILE" || -d "$MODEL_FILE" ]]; then use_proxy; fi
    if [[ -z "$(ollama_version)" ]]; then
        fail "Ollama does not run on this server, so it can't get a language model. Install Ollama first."
    fi
    if [[ -n "$MODEL_FILE" ]]; then
        own_model
        log_success "$MODEL is here."
    elif [[ "$(have_model)" == yes ]]; then
        log_success "$MODEL is on this server already. Nothing has to be downloaded."
    else
        download_model
        log_success "$MODEL is here."
    fi
    log_info "Asking it a question. The first answer can take a minute..."
    said="$(ask_model)"
    why="$(never_runs "$said")"
    if [[ -n "$why" && -z "$MODEL_FILE" ]]; then
        fail "Ollama $(ollama_version) can't run $MODEL: $why. A newer version of Ollama may be able to. It stays on the disk until you remove it."
    elif [[ -n "$why" ]]; then
        at_ollama delete "$MODEL" || true
        fail "Ollama $(ollama_version) can't run this model: $why. A newer version of Ollama may be able to. Its copy is deleted${OLD_MODEL:+, and the $MODEL that was here before is back}."
    elif [[ "$said" != "ok" ]]; then
        done_with "Ollama and $MODEL are installed, but it did not answer a question: $said Try it in the window of Netgen AI, which goes on with another model if there is one. If it doesn't answer there either, look on the server: journalctl -u ollama"
    fi
    log_success "It answers. Netgen AI can use it."
    said="$(where_it_runs)"
    if [[ -n "$said" ]]; then log_info "$said"; fi
    done_with
}

# The converter of llama.cpp with what it needs, in a folder of its own: 300 MB to
# download, 1.2 GB on the disk.
get_converter() {
    local missing=() why="" folder top="llama.cpp-$CONVERTER_VERSION"
    log_step "Part 1 of 3: Converter"
    if [[ -f "$CONVERTER_HERE/ready" ]] && \
            "$CONVERTER_HERE/venv/bin/python" -I -c 'import torch, transformers, sentencepiece' 2>/dev/null; then
        log_info "The converter is on this server already."
        return 0
    fi
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
        fail "The converter needs Python 3.10 or newer, which this server does not have."
    fi
    command -v curl >/dev/null 2>&1 || missing+=(curl)
    python3 -c 'import venv, ensurepip' 2>/dev/null || missing+=(python3-venv)
    if [[ ${#missing[@]} -gt 0 ]]; then get_packages "${missing[@]}"; fi

    log_info "Downloading the converter of llama.cpp (44 MB)..."
    if ! download "$CONVERTER_SOURCE/$CONVERTER_VERSION.tar.gz" "$WORK/converter.tar.gz"; then
        fail "The converter could not be downloaded from github.com: $WHY. $NO_CONVERTER"
    fi
    CONVERTER_BEGUN=1
    rm -rf "${CONVERTER_HERE:?}"
    mkdir -p "$CONVERTER_HERE"
    if ! tar -xzf "$WORK/converter.tar.gz" -C "$CONVERTER_HERE" --strip-components=1 --no-same-owner \
            "$top/convert_hf_to_gguf.py" "$top/conversion" "$top/gguf-py" "$top/requirements" "$top/LICENSE"; then
        fail "The converter could not be unpacked to $CONVERTER. Is there enough disk space?"
    fi
    log_info "Installing what it needs (250 MB to download)..."
    if ! python3 -m venv "$CONVERTER_HERE/venv" || \
            ! TMPDIR="$WORK" "$CONVERTER_HERE/venv/bin/python" -I -m pip install --no-cache-dir \
                --disable-pip-version-check --progress-bar off --timeout 30 \
                -r "$CONVERTER_HERE/requirements/requirements-convert_hf_to_gguf.txt" 2>&1 | \
                tee "$WORK/pip.log" | { grep --line-buffered -E '^ *Downloading|ERROR|rror:' || true; }; then
        if grep -qsE 'ConnectionError|NewConnection|ConnectTimeout|ReadTimeout|name resolution|ProxyError|SSLError' "$WORK/pip.log"; then
            why="pypi.org or download.pytorch.org can't be reached from this server"
        elif grep -qs 'No space left' "$WORK/pip.log"; then
            why="the disk is full"
        else
            why="$({ grep -hE '^ERROR: ' "$WORK/pip.log" 2>/dev/null || true; } | tail -1 | cut -c8-250)"
        fi
        fail "The converter could not be installed: ${why:-see the lines above}. $NO_CONVERTER"
    fi
    echo "$CONVERTER_VERSION" > "$CONVERTER_HERE/ready"
    for folder in "$CONVERTER"/????????????; do     # those of an older netgen
        if [[ -d "$folder" && "$folder" != "$CONVERTER_HERE" ]]; then rm -rf "${folder:?}"; fi
    done
    log_success "The converter is in $CONVERTER. It stays there for the next model."
}
NO_CONVERTER="On a server without internet, use a GGUF file that was made on another computer."

convert_folder() {
    local pid rc=0 percent last=-1 total="" log="$WORK/converter.log"
    log_step "Part 2 of 3: Conversion"
    if ! ROOM="$(mktemp -d "$MODEL_ROOM/netgen-convert.XXXXXX")"; then
        fail "The converted file can't be stored in $MODEL_ROOM."
    fi
    printf '%s' "$ROOM" > "$CONVERTER/room"
    if [[ -n "$MODEL_BASE" ]]; then
        log_info "Adding the adapter $MODEL_FILE to its model $MODEL_BASE, and converting both to a GGUF file with 8 bits for each number. The folders stay as they are..."
    else
        log_info "Converting $MODEL_FILE to a GGUF file with 8 bits for each number. The folder stays as it is..."
    fi
    # Few processors, and those last: the rest is for the traffic.
    HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=4 PYTHONDONTWRITEBYTECODE=1 \
        nice -n 10 "$CONVERTER_HERE/venv/bin/python" -I - "$CONVERTER_HERE" "$MODEL_FILE" "$ROOM/model.gguf" "$MODEL_BASE" \
        > "$log" 2>&1 <<'PY' &
import json
import math
import os
import runpy
import sys

import transformers.dynamic_module_utils as own_code

# The converter would run the program code that a model can bring, as root.
allowed = own_code.resolve_trust_remote_code


def never(trust_remote_code=None, *rest, **more):
    return allowed(False, *rest, **more)


def refuse(*_, **__):
    raise ValueError("It contains custom code which must be executed")


own_code.resolve_trust_remote_code, own_code.get_class_from_dynamic_module = never, refuse
source, folder, file, base = sys.argv[1:]
sys.path[:0] = [source, f"{source}/gguf-py"]

# The converter gets a folder of links, so that nothing in the model is changed.
# With an adapter these are the files of its model, and the words of the adapter:
# a training can bring its own tokenizer or chat template.
TOKENIZER = {"tokenizer.json", "tokenizer.model", "vocab.json", "tekken.json", "spiece.model", "vocab.txt"}
WORDS = TOKENIZER | {"tokenizer_config.json", "special_tokens_map.json", "added_tokens.json", "merges.txt"}
CHAT = {"chat_template.jinja", "chat_template.json", "additional_chat_templates"}


def read(path):
    try:
        with open(path, encoding="utf-8") as said:
            return json.load(said)
    except FileNotFoundError:
        return {}


own, chat = set(os.listdir(folder)), None
files = {name: f"{folder}/{name}" for name in own}
if base:
    chat = read(f"{folder}/tokenizer_config.json").get("chat_template")
    of_adapter = (WORDS if TOKENIZER & own else set()) | (CHAT if CHAT & own or chat else set())
    files = {name: f"{base}/{name}" for name in os.listdir(base) if name not in of_adapter}
    files.update({name: f"{folder}/{name}" for name in own & of_adapter})
    if CHAT & own:
        chat = None
    elif not chat:
        chat = read(f"{base}/tokenizer_config.json").get("chat_template")
room = os.path.join(os.path.dirname(file), "model", os.path.basename(folder.rstrip("/")) or "model")
os.makedirs(room)
for name, path in files.items():
    os.symlink(path, f"{room}/{name}")

# transformers 5 writes two things in a way that the one of the converter can't read.
words = read(f"{room}/tokenizer_config.json")
special = words.get("extra_special_tokens")
if isinstance(special, list):
    del words["extra_special_tokens"]
    words["additional_special_tokens"] = words.get("additional_special_tokens") or special
if str(words.get("tokenizer_class")).startswith("TokenizersBackend"):
    words["tokenizer_class"] = "PreTrainedTokenizerFast"
if chat:
    words["chat_template"] = chat
if words:
    if "tokenizer_config.json" in files:
        os.remove(f"{room}/tokenizer_config.json")
    with open(f"{room}/tokenizer_config.json", "w", encoding="utf-8") as said:
        json.dump(words, said)


def add_adapter():
    """Each part of the model that the adapter changes comes with its change:
    W + B x A x alpha / rank. In 32 bits, one part at a time."""
    import torch
    from conversion import base as converter
    from safetensors.torch import load_file
    about, halves = read(f"{folder}/adapter_config.json"), {}
    for key, numbers in load_file(f"{folder}/adapter_model.safetensors").items():
        part, _, half = key.removeprefix("base_model.model.").rpartition(".lora_")
        halves.setdefault(f"{part}.weight", {})[half[0]] = numbers.to(torch.float32)
    lazy, index = converter.LazyTorchTensor, converter.ModelBase.index_local_tensors

    def changed(get, both):
        rank = both["A"].shape[0]
        by = about.get("lora_alpha", 8) / (math.sqrt(rank) if about.get("use_rslora") else rank)

        def part():
            its = get()
            return lazy(meta=lazy.meta_with_dtype_and_shape(torch.float32, tuple(its.shape)), args=(its,),
                        func=lambda numbers: numbers.to(torch.float32) + (both["B"] @ both["A"]) * by)
        return part

    def with_adapter(self, prefix):
        found = index(self, prefix)
        for name, both in halves.items():
            its = self._source_tensor_names.get(name)
            if its not in found:
                raise ValueError(f"The adapter changes {name}, which the converter leaves out")
            found[its] = changed(found[its], both)
        print(f"{len(halves)} parts of the model are changed by the adapter", file=sys.stderr)
        return found
    converter.ModelBase.index_local_tensors = with_adapter


if base:
    add_adapter()
sys.argv = ["convert_hf_to_gguf.py", room, "--outtype", "q8_0", "--outfile", file]
runpy.run_path(f"{source}/convert_hf_to_gguf.py", run_name="__main__")
PY
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        sleep 1
        percent="$(tail -c 500 "$log" | tr '\r' '\n' | sed -n 's/^Writing: *\([0-9]*\)%.*/\1/p' | tail -1)"
        if [[ -z "$total" ]]; then
            total="$(sed -nE 's/.*total_size = ([0-9.]+)([KMGT]?).*/\1 \2/p' "$log" | tail -1 | \
                awk '{print int($1 * ($2 == "T" ? 1e6 : $2 == "G" ? 1e3 : $2 == "M" ? 1 : 0))}')"
        fi
        if [[ -n "$percent" && "${total:-0}" -gt 0 && $((percent / 5)) -ne $last ]]; then
            last=$((percent / 5))
            log_info "  $percent% of $total MB"
        fi
    done
    wait "$pid" || rc=$?
    if [[ $rc != 0 || ! -s "$ROOM/model.gguf" ]]; then
        tail -c 3000 "$log" | tr '\r' '\n' | tail -15
        fail "This model could not be converted: $(why_not_converted "$log" "$rc")."
    fi
    MODEL_FILE="$ROOM/model.gguf"
    log_success "Converted."
}
why_not_converted() {
    local kind
    kind="$(sed -nE 's/.*Model ([A-Za-z0-9_]+) is not supported.*/\1/p' "$1" | tail -1)"
    if [[ -n "$kind" ]]; then
        echo "the converter does not know its kind ($kind)"
    elif grep -q 'custom code which must be executed' "$1"; then
        echo "it needs program code that comes with it, and netgen does not run code of a model"
    elif grep -q 'No space left' "$1"; then
        echo "the disk with $MODEL_ROOM is full"
    elif grep -q 'pre-tokenizer was not recognized' "$1"; then
        echo "the converter does not know its tokenizer"
    elif [[ "$2" == 137 || "$2" == 9 ]] || grep -q 'MemoryError' "$1"; then
        echo "the memory of this server is not enough"
    else
        { grep -E '^[A-Za-z_.]*(Error|Exception|Exit)\b' "$1" || tail -1 "$1"; } | tail -1 | tr '\r' ' ' | cut -c1-250 | sed 's/[. ]*$//'
    fi
}
own_model() {
    local rc=0 from="$MODEL_FILE"
    if [[ ! -e "$MODEL_FILE" ]]; then
        fail "$MODEL_FILE is not on this server any more."
    fi
    if [[ -n "$MODEL_BASE" && ! -d "$MODEL_BASE" ]]; then
        fail "$MODEL_BASE, the model of this adapter, is not on this server any more."
    fi
    WORK="$(mktemp -d /var/tmp/netgen-ollama.XXXXXX)"
    if [[ -d "$MODEL_FILE" ]]; then
        # Of a conversion that ended together with the server.
        ROOM="$(cat "$CONVERTER/room" 2>/dev/null || true)"
        drop_converted
        get_converter
        convert_folder
        from="the converted file"
        log_step "Part 3 of 3: Ollama"
    fi
    if [[ "$from" == */netgen-uploads/* ]]; then from="the file that was sent"; fi
    if [[ "$(have_model)" == yes ]] && at_ollama copy "$MODEL" "$MODEL-before"; then OLD_MODEL="$MODEL-before"; fi
    log_info "Giving $from to Ollama, as $MODEL. It makes its own copy..."
    give_model || rc=$?
    if [[ $rc == 2 ]]; then
        fail "Ollama does not take this file as a language model: $(cat "$WORK/why" 2>/dev/null)."
    elif [[ $rc != 0 ]]; then
        fail "$MODEL could not be given to Ollama: $(cat "$WORK/why" 2>/dev/null || echo "it ended without a reason")."
    fi
    drop_sent_file
    drop_converted
}
download_model() {
    local try rc size="" from="registry.ollama.ai" files="r2.cloudflarestorage.com"
    if [[ "$MODEL" == hf.co/* ]]; then from="huggingface.co"; files="the addresses that end in hf.co"; fi
    keep_ollama_on_ipv4
    WORK="$(mktemp -d /var/tmp/netgen-ollama.XXXXXX)"
    if [[ "$MODEL" == llama3.2 ]]; then size=" (2 GB)"; fi
    log_info "Downloading $MODEL$size..."
    for try in 1 2 3; do
        rc=0
        get_model || rc=$?
        if [[ "$(cat "${NETGEN_INSTALL_TURN:-}" 2>/dev/null)" == held ]]; then
            CANCEL_HELD=1
            allow_cancel
        fi
        if [[ $rc != [23] || $try == 3 ]]; then break; fi
        if [[ $rc == 3 ]]; then sleep 10; fi
        log_info "Tries again, with what is here already..."
    done
    if [[ $rc == 2 ]]; then
        fail "The download of the language model $MODEL stands still: no data comes from $from, or from $files, where its files are. Look whether the firewall of your network lets this server reach both, then try again. What is here already is kept."
    elif [[ $rc == 3 ]]; then
        fail "The language model $MODEL could not be downloaded: $(cat "$WORK/why"). Look whether the firewall of your network lets this server reach $from and $files, then try again. What is here already is kept."
    elif [[ $rc != 0 ]]; then
        fail "The language model $MODEL could not be downloaded: $(cat "$WORK/why"). What is here already is kept."
    fi
}

# ---- Telemetry --------------------------------------------------------------

TELEMETRY=/opt/netgen-telemetry
BROUGHT=/var/tmp/netgen-telemetry-files

# telemetry ARGS: the part of netgen that knows the versions, writes the
# settings and starts both programs again.
telemetry() {
    local python="${NETGEN_PYTHON:-/opt/netgen-server/netgen-venv/bin/python}"
    if [[ ! -x "$python" ]]; then
        fail "netgen itself was not found on this server ($python)."
    fi
    (cd "${NETGEN_HOME:-/}" && "$python" -m utils.telemetry "$@")
}

# get_program PROGRAM FILE URL SHA256: into $WORK/bin
get_program() {
    local program="$1" file="$2" url="$3" sum="$4" from="$WORK/$2" inside
    if [[ -f "$BROUGHT/$file" ]]; then
        log_info "$file was brought by the client."
        from="$BROUGHT/$file"
    else
        log_info "Downloading $file from ${url#https://}..."
        if ! download "$url" "$from"; then
            fail "$file could not be downloaded: $WHY. Without internet on this server, install telemetry from the client: it copies the files over."
        fi
    fi
    if [[ "$(sha256sum "$from" | cut -d' ' -f1)" != "$sum" ]]; then
        rm -f "$from"
        fail "$file is not what it should be: its checksum is wrong. Try again."
    fi
    log_success "$file is complete, the checksum is right."
    # Only the program itself out of the archive.
    inside="$(tar -tzf "$from" | grep -E "^[^/]+/(usr/bin/)?$program\$" | head -1 || true)"
    if [[ -z "$inside" ]] || ! tar -xzf "$from" --no-same-owner -O "$inside" > "$WORK/bin/$program"; then
        fail "$program could not be unpacked. Is there enough disk space?"
    fi
    chmod 755 "$WORK/bin/$program"
    if [[ "$from" == "$WORK/"* ]]; then rm -f "$from"; fi
}

install_telemetry() {
    local list program file url sum port said version versions=""
    log_step "Part 1 of 3: Programs"
    if ! list="$(telemetry files)" || [[ -z "$list" ]]; then
        fail "There is no telemetry for this processor ($(uname -m))."
    fi
    if ! command -v curl >/dev/null 2>&1 && ! ls "$BROUGHT"/telegraf* >/dev/null 2>&1; then
        get_packages curl
    fi
    PROXY="${https_proxy:-${HTTPS_PROXY:-}}"
    if [[ -z "$PROXY" ]]; then
        PROXY="$(python3 "$SCRIPT_DIR/install_checks.py" proxy 2>/dev/null || true)"
    fi
    if [[ -n "$PROXY" ]]; then
        log_info "Using the proxy of this server."
        export https_proxy="$PROXY"
    fi
    # Not /tmp: that can be memory.
    WORK="$(mktemp -d /var/tmp/netgen-telemetry.XXXXXX)"
    mkdir "$WORK/bin"
    while read -r program file url sum; do
        get_program "$program" "$file" "$url" "$sum"
        # It has to run here before it takes the place of an older one.
        if ! said="$("$WORK/bin/$program" --version 2>&1)"; then
            fail "$program does not run on this server: $(printf '%s' "$said" | head -1 | cut -c1-200)"
        fi
        version="$(printf '%s' "$said" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)"
        versions="$versions${versions:+, }\"$program\": \"$version\""
        log_success "$program $version runs here."
    done <<< "$list"
    hold_cancel         # to the end, that takes some seconds
    mkdir -p "$TELEMETRY/bin"
    for program in "$WORK/bin/"*; do
        # A running program can't be written over, but its name can be given
        # to a new file.
        if ! install -m 755 "$program" "$TELEMETRY/bin/.${program##*/}.new" || \
                ! mv -f "$TELEMETRY/bin/.${program##*/}.new" "$TELEMETRY/bin/${program##*/}"; then
            fail "${program##*/} could not be copied to $TELEMETRY. Is there enough disk space?"
        fi
    done
    echo "{$versions}" > "$TELEMETRY/versions.json"

    log_step "Part 2 of 3: Settings"
    if ! port="$(telemetry prepare)"; then
        fail "The settings of telemetry could not be written. The lines above say why."
    fi
    port="$(printf '%s' "$port" | tail -1)"
    log_success "Queries are answered on port $port, with a user and a password."

    log_step "Part 3 of 3: Services"
    # Nothing starts by itself. Where telemetry ran before, it goes on.
    if ! said="$(telemetry restart 2>&1)"; then
        printf '%s\n' "$said"
        fail "Telemetry is installed, but it does not run: $(printf '%s' "$said" | tail -1 | cut -c1-300)"
    fi
    if [[ "$(printf '%s' "$said" | tail -1)" == running ]]; then
        log_success "Telegraf and Prometheus run again."
    else
        log_success "Both are ready. Nothing runs until you start it: in the client in the Telemetry tab, or in the server console."
    fi
    if [[ -d "$BROUGHT" ]]; then rm -rf "${BROUGHT:?}"; fi
    said=""
    if [[ "$port" != 9090 ]]; then
        said="Port 9090 is used by another program here, so queries go to port $port."
    fi
    if { ufw status 2>/dev/null || true; } | grep -q '^Status: active' && \
            ! { ufw status || true; } | grep -qE "^$port(/tcp)? "; then
        said="$said${said:+ }The firewall of this server lets nobody ask the database. To allow it, run on the server: sudo ufw allow $port/tcp"
    fi
    done_with "$said"
}

# ---- One package ------------------------------------------------------------

install_package() {
    get_packages "$PACKAGE"
    log_success "$PACKAGE is installed."
    done_with
}

"install_$TOOL"
