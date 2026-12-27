"""Holds apt's lock for downloads, as another apt-get does. hold_apt.py PROGRAM SECONDS: from the moment PROGRAM runs."""
import fcntl, subprocess, sys, time
what, seconds = sys.argv[1], float(sys.argv[2])
def runs(): return any(what in l and "hold_apt" not in l for l in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout.splitlines())
while what != "now" and not runs(): time.sleep(.05)
f = open("/var/cache/apt/archives/lock", "w")
while True:
    try: fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB); break
    except OSError: time.sleep(.01)
print(time.strftime("%H:%M:%S"), "held", flush=True); time.sleep(seconds); print(time.strftime("%H:%M:%S"), "free", flush=True)
