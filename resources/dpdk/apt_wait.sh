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

apt_show() {
    if [[ "${APT_QUIET:-0}" == "1" ]]; then cat >/dev/null; else cat; fi
}

# apt_run COMMAND: runs an apt command, shows its output and adds it to
# $APT_LOG. APT_QUIET=1: only adds it. Waits for the locks, but not forever.
apt_run() {
    local cmd="$1" part rc start=$SECONDS before=$APT_WAITED
    APT_LOCKED=0
    part="$(mktemp)"
    while :; do
        rc=0
        # The log is for root only. fd 9 is the lock of install_dpdk.sh: a
        # service that a package starts must not keep it. The messages are read
        # below, in English.
        (umask 077 && export LC_ALL=C && \
            eval "$cmd" </dev/null 2>&1 9>&- | tee -a "$APT_LOG" "$part" | apt_show) || rc=$?
        if [[ $rc -eq 0 ]]; then break; fi
        if ! grep -c -e 'Could not get lock' -e 'Unable to acquire the dpkg frontend lock' \
                -e 'Unable to lock' -e 'is locked by another process' "$part" >/dev/null; then
            break
        fi
        APT_WAITED=$((before + SECONDS - start))
        if [[ $APT_WAITED -ge $APT_LOCK_WAIT ]]; then
            APT_LOCKED=1
            break
        fi
        log_info "Another program is installing packages on this server. Waiting for it to finish ($APT_WAITED of at most $APT_LOCK_WAIT seconds)..."
        sleep 10
        : > "$part"
    done
    rm -f "$part"
    return "$rc"
}
