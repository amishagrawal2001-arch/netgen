#!/bin/bash
# What the automatic updates do on a new server: keep the package lock.
sudo -b python3 -c "
import fcntl, time
f = open('/var/lib/dpkg/lock-frontend', 'w'); fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB); print('lock held', flush=True); time.sleep($1)"
sleep 1
