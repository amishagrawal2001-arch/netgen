# OSTG Server Startup Messages

This document explains common log messages when `ostg-server` starts on a remote (or local) host.

---

## Normal / Informational

| Message | Meaning |
|--------|--------|
| `[STREAM POLL] Stream statistics polling thread started` | Stream stats background thread started. |
| `[AI] Network troubleshooting AI initialized` | AI troubleshooting module loaded. |
| `[AI SETTINGS] No API key for a cloud AI is set.` | Nothing is wrong. The AI of this server answers when it is installed (client: Install → Install Netgen AI…). For a cloud AI see [API_KEY_TROUBLESHOOTING.md](API_KEY_TROUBLESHOOTING.md). |
| `Serving Flask app 'run_tgen_server'` | Flask app is running. |
| `Running on http://127.0.0.1:5050` | Server is listening. Port comes from `PORT` env or `--port` (default **5050**). |
| `Running on http://10.x.x.x:5050` | Server is bound to all interfaces at that IP. |

---

## Warnings (Non-Fatal)

### Development server

```
WARNING: This is a development server. Do not use it in a production deployment.
Use a production WSGI server instead.
```

- **Meaning:** The app is running with Flask’s built-in server.
- **Impact:** Fine for lab/dev. For production, use a WSGI server (e.g. **gunicorn**):
  ```bash
  pip install gunicorn
  gunicorn -w 4 -b 0.0.0.0:5050 "run_tgen_server:app"
  ```

---

## Quick checklist

| Item | Check |
|------|--------|
| Server reachable | `curl http://<server>:5050/api/ping` → `{"status":"ok"}` |
| API key (optional) | Only for a cloud AI: Tools → Netgen AI → Settings in the client. |
| Production | Use gunicorn (or another WSGI server) and reverse proxy if needed. |

---

## Server won't start (systemd)

If `systemctl status ostg-server.service` shows **active (auto-restart)** or **failed**:

1. **See why it exited**
   ```bash
   journalctl -u ostg-server -n 50 --no-pager
   ```
   Look for the last Python traceback (e.g. `ModuleNotFoundError`, `ImportError`, permission errors).

2. **Common causes**
   - **Import / module error** – A dependency is missing on the server. Install with:
     `pip3 install -r /opt/OSTG/requirements.txt` (or re-run the OSTG installer).
   - **Database directory** – Server expects `/opt/OSTG` to exist and be writable:
     `sudo mkdir -p /opt/OSTG && sudo chmod 755 /opt/OSTG`
   - **Wrong ExecStart** – The unit should run the `ostg-server` entry point (or `python3 -m run_tgen_server`). If you edited the unit, restore:
     `ExecStart=/usr/local/bin/ostg-server` (or `ExecStart=/usr/bin/python3 -m run_tgen_server`).

3. **Test run by hand (on the server)**
   ```bash
   cd /opt/OSTG
   /usr/local/bin/ostg-server
   ```
   Any traceback here is the same reason systemd sees; fix that first, then `systemctl start ostg-server`.

---

## Docker FRR image build fails (Alpine CDN unreachable)

If you see **"temporary error (try again later)"** or **"unable to select packages"** when building the FRR image, the server cannot reach the default Alpine CDN (`dl-cdn.alpinelinux.org`).

**Option A – From your Mac (recommended)**  
Copy the updated Dockerfile (with mirror support) to the server and build using an alternate mirror:

```bash
cd /path/to/OSTG
./deploy_frr_dockerfile.sh root@san-ft-ai-srv01
```

**Option B – From your Mac (manual)**  
```bash
scp Dockerfile.frr root@san-ft-ai-srv01:/opt/OSTG/
ssh root@san-ft-ai-srv01 'docker build --build-arg ALPINE_MIRROR=https://ftp.halifax.rwth-aachen.de/alpine -t ostg-frr:latest -f /opt/OSTG/Dockerfile.frr /opt/OSTG'
```

**Option C – Only on the server**  
You must have the **updated** `Dockerfile.frr` on the server (it uses `ARG ALPINE_MIRROR` and retries). After a fresh install from the repo that has the new Dockerfile, run:

```bash
docker build --build-arg ALPINE_MIRROR=https://ftp.halifax.rwth-aachen.de/alpine -t ostg-frr:latest -f /opt/OSTG/Dockerfile.frr /opt/OSTG
```

Other mirrors you can try if one is slow or blocked:  
`https://mirror.accum.se/mirror/alpinelinux.org`, `https://mirrors.aliyun.com/alpine`, `https://mirror.yandex.ru/mirrors/alpine`.
