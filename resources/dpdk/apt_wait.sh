# For the install scripts here, which read it with "source". Not a program.
#
# apt has a lock for its package lists, one for the folder with the downloads
# and two for the installed packages. Its option DPkg::Lock::Timeout only waits
# for the last ones. On a new server the automatic updates, or netgen itself
# right after its first start, often hold one of the others for a moment. An
# install that does not wait loses the packages it asked for just then.

# Seconds to wait for another program that is installing packages, for the whole
# run and not for every command again.
: "${APT_LOCK_WAIT:=600}"
APT_WAITED=0
APT_LOCKED=0          # 1 when the last apt command gave up waiting

# A running install can be cancelled in the client. The server ends it at any
# moment, but not while packages are set up, which it sees by itself, and not
# after hold_cancel: from there on new files take the place of old ones. Whoever
# makes the file $NETGEN_INSTALL_TURN first goes on (utils/install_cancel.py).
CANCEL_HELD=0
hold_cancel() {
    local turn="${NETGEN_INSTALL_TURN:-}" _
    if [[ -z "$turn" ]]; then return 0; fi
    if (set -o noclobber; printf held > "$turn") 2>/dev/null; then
        CANCEL_HELD=1
        return 0
    fi
    # held: by the script that started this one. No file: it can't be written.
    for _ in $(seq 1 120); do
        if [[ ! -e "$turn" || "$(cat "$turn" 2>/dev/null)" == held ]]; then return 0; fi
        sleep 1         # the server ends this install right now
    done
    exit 1
}
allow_cancel() {
    if [[ $CANCEL_HELD -eq 1 ]]; then rm -f "${NETGEN_INSTALL_TURN:?}"; fi
    CANCEL_HELD=0
}

apt_show() {
    if [[ "${APT_QUIET:-0}" == "1" ]]; then cat >/dev/null; else cat; fi
}

# apt_run COMMAND: runs an apt command, shows its output and adds it to
# $APT_LOG. APT_QUIET=1: only adds it. Waits for the locks, but not forever.
apt_run() {
    local cmd="$1" rc start=$SECONDS before=$APT_WAITED
    APT_LOCKED=0
    APT_PART="$(mktemp)"        # on_exit removes it when the script is stopped
    while :; do
        rc=0
        # The log is for root only. fd 9 is the lock of install_dpdk.sh: a
        # service that a package starts must not keep it. The messages are read
        # below, in English.
        (umask 077 && export LC_ALL=C && \
            eval "$cmd" </dev/null 2>&1 9>&- | tee -a "$APT_LOG" "$APT_PART" | apt_show) || rc=$?
        if [[ $rc -eq 0 ]]; then break; fi
        if ! grep -c -e 'Could not get lock' -e 'Unable to acquire the dpkg frontend lock' \
                -e 'Unable to lock' -e 'is locked by another process' "$APT_PART" >/dev/null; then
            break
        fi
        APT_WAITED=$((before + SECONDS - start))
        if [[ $APT_WAITED -ge $APT_LOCK_WAIT ]]; then
            APT_LOCKED=1
            break
        fi
        log_info "Another program is installing packages on this server. Waiting for it to finish ($APT_WAITED of at most $APT_LOCK_WAIT seconds)..."
        sleep 10
        : > "$APT_PART"
    done
    rm -f "$APT_PART"
    return "$rc"
}
