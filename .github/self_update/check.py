"""check.py OLD NEW RESULTS: the older package updates itself to the new one."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

old, new, results = (Path(p).resolve() for p in sys.argv[1:4])
results.mkdir(parents=True, exist_ok=True)
place = results.parent / "My Programs \u00e9"          # as a user's folder can be called
shutil.rmtree(place, ignore_errors=True)
place.mkdir()
mine = place / old.name
bad = []


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def beside():
    return sorted(p.name + "/" + q.name for p in place.glob(".netgen-update-*") for q in [p, *p.iterdir()])


def run(name, program, mode, new=""):
    note = results / f"{name}.json"
    env = dict(os.environ, TRIAL_RUN=mode, TRIAL_OUT=str(note), TRIAL_NEW=str(new))
    t = time.monotonic()
    code = subprocess.run([str(program), "--version"], env=env, cwd=place, timeout=600).returncode
    said = json.loads(note.read_text("utf-8")) if note.exists() else {"error": "it wrote nothing"}
    print(f"\n== {name}: exit {code}, {time.monotonic() - t:.0f} s\n{json.dumps(said, indent=1, ensure_ascii=True)}", flush=True)
    expect(f"{name}: no error", not said.get("error"))
    return said


def expect(what, ok):
    print(("ok      " if ok else "FAILED  ") + what, flush=True)
    if not ok:
        bad.append(what)


shutil.copy2(old, mine)
former = sha(mine)
junk = results.parent / "junk"
junk.write_bytes(b"this is no program " * 1000)
said = run("broken", mine, "update", junk)
expect("a file that is no program is refused", not said.get("wanted") and "Not updated" in said.get("said", ""))
expect("the client is as before", sha(mine) == former and not beside())

said = run("update", mine, "update", new)
expect("it is offered", said.get("offered"))
expect("the program has been replaced", sha(mine) == sha(new) != former)
expect("the new one was started and ended well", said.get("new_exit") == 0 and "box" not in said)
expect("in the same place, with the same arguments", said.get("new_args") == [str(mine), "--version"])
print("beside:", [name.encode("ascii", "replace") for name in beside()])

other = place / ("other" + old.suffix)
shutil.copy2(old, other)
run("tidy", other, "tidy")
expect("the next start removes the former one", not beside())

# The new client as a user starts it. Without a license it shows that window.
client = subprocess.Popen([str(mine)], cwd=place)
time.sleep(40)
expect("the new client runs", client.poll() is None)
try:
    from PIL import ImageGrab
    ImageGrab.grab().save(results / "new_client.png")
except Exception as e:  # noqa: BLE001
    print("no picture:", e)
if os.name == "nt":
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(client.pid)])
else:
    client.terminate()
print("\nFAILED: " + "; ".join(bad) if bad else "\nall fine")
sys.exit(bool(bad))
