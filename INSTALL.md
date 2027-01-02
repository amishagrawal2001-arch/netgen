# Netgen Install Guide

## Quickstart — pick one

### Path A — Install from the client (easiest, no SSH typing)

If you have a Linux box you can SSH into + your operator laptop, the client can drive the whole install for you:

1. **Install the client** on your laptop — download from the latest GH release:
   - macOS — `Netgen-TrafficGenerator-<v>.dmg` (drag to Applications)
   - Windows — `Netgen-Client-<v>-windows.exe` (double-click)
   - Linux — `Netgen-Client-<v>-linux-x86_64.AppImage` (`chmod +x` + run)
2. **Launch the client** and (if prompted) activate the license — see [License activation](#license-activation)
3. Open **Install → Install / Upgrade Server…**
4. Switch to the **Fresh install via SSH** tab
5. Enter the server's address and the SSH user + password (or key). The user must be `root` or have sudo without a password
6. Under **Server package**, keep **Automatic (recommended): newest version from GitHub**: the client checks whether the server can reach GitHub, and if it can't, your computer downloads the full package and copies it over. **Copy from this computer** always does the latter. If neither can reach GitHub, pick **File on this computer** and choose a `netgen-server-*.tar.gz` you got some other way. **Install DPDK** is on by default; it takes 10 to 30 minutes and needs internet on the server, so untick it if you don't need line-rate traffic
7. Optional: click **Test Connection** to see what is already on the server and what is missing. Nothing is changed
8. Click **Install**. The client looks at the server first and shows what is there, what is missing and what it will do (fresh install, upgrade, same version again), then waits for your OK. The package is checked against its published checksum, installed, and the log streams in the window. You can close the window meanwhile: the install carries on, and opening it again shows the same log
9. When done, **Server → Add TGEN Chassis** → enter the server's address (port 5050) → green LED = ready

Nothing else needs downloading by hand. **Docker must be installed on the server for BGP, OSPF, IS-IS and DHCP**; without it the rest still works. The package includes the Docker image they run in, so they need no internet access, and you can install Docker later without running the install again: in the admin console (`http://<server>:5050/admin`), under **Basic tools**. Ollama for Netgen AI, DPDK and the RDMA tools are there too; Netgen AI and telemetry also have their own windows in the **Install** menu of the client. They also need the kernel's VRF module, which some Ubuntu cloud images leave out (`sudo apt install linux-modules-extra-$(uname -r)`). On a server without internet access the install warns that lldpd and iputils-arping could not be installed and goes on, which can take up to 4 minutes; LLDP neighbours stay empty until you install lldpd, and DPDK and the RDMA tools need a separate install.

If the dialog says the newest release has no server package yet, use **File on this computer** with a package from an earlier release.

### Path B — Direct on the Linux server (no laptop needed)

```bash
VER=$(curl -s https://api.github.com/repos/amishagrawal2001-arch/netgen/releases/latest \
       | grep -oP '"tag_name": "v\K[^"]+')
wget https://github.com/amishagrawal2001-arch/netgen/releases/download/v${VER}/netgen-server-${VER}-linux-x86_64.tar.gz
sudo mkdir -p /opt/netgen-server && \
  sudo tar -xzf netgen-server-*-linux-x86_64.tar.gz -C /opt/netgen-server --strip-components=1 && \
  sudo /opt/netgen-server/bin/netgen-install
```

Verify:

```bash
systemctl status netgen-server
curl -s http://localhost:5050/api/admin/health | jq .health   # "healthy"
```

### Then — DPDK (both paths)

The install from the client does it, if **Install DPDK** was ticked. Else see [Step 2](#step-2-dpdk-readiness-one-click).

---

## License activation

<a id="license-activation"></a>

On first launch the client shows a blocking activation dialog:

- **Sign in** with your Tyllink account, OR
- **Paste a license key** you received from your license issuer (for a computer without internet), OR
- Click **Start 60-day free trial** to unlock every feature (single-use per device), OR
- Click **Buy a license** to open the purchase portal

A trial can be upgraded to a paid license at any time: **Help → License Status… → Activate License…**

The bottom-of-window pill shows the current state (✓ Licensed / ⏱ Trial · N days left / ⛔ Grace period / ⛔ Unlicensed). A top-of-window banner appears when you're ≤7 days from expiry.

Scapy streams, the server console and RDMA setup work with any license state. **DPDK, Netgen AI, RDMA Blast, RDMA Topology and RFC 2544** need a valid license. DPDK and Netgen AI can be sold separately: **Help → License Status…** says what yours includes.

For headless/CI use, activate from the shell with `netgen-cli license activate --token <JWT>`.

---

## Prerequisites

| Component | Minimum |
|---|---|
| Server OS | Ubuntu 22.04 / 24.04 / 26.04 |
| Server disk | 4 GB |
| Server RAM | 4 GB (8 GB recommended) |
| Server NIC | Anything with a DPDK PMD. NVIDIA/Mellanox: no bind, no IOMMU. Intel / Broadcom / AMD: vfio bind and IOMMU |
| Client OS | macOS 12+ / Windows 10+ / any modern Linux |
| Network | Outbound HTTPS for apt + DPDK source download (only during DPDK install) |

The tarball ships a bundled Python 3.10 venv with the wheel pre-installed. **No system pip, no PEP 668, no apt deps for Python.** The only system tools needed at install time are `bash`, `tar`, and (optionally) `docker` for the FRR / DHCP features.

---

<a id="step-2-dpdk-readiness-one-click"></a>

## Step 2: DPDK readiness (one click)

Two places do the same: in the client **Tools → DPDK → ★ Setup DPDK…**, in the admin console (`http://<server>:5050/admin`) the card **DPDK (fast traffic)** with its button **Install DPDK**. What it needs is checked first. It

1. installs the build tools and libraries (`meson`, `ninja`, `pyelftools`, `libnuma-dev`, …)
2. builds DPDK 23.11 from source, unless a DPDK that works is there
3. loads `vfio` + `vfio_pci` and sets memory aside (2 MB hugepages), also after a restart
4. builds `tx_worker` and `rx_worker`, netgen's own programs, into `/usr/local/bin`
5. says when a change of the boot settings (IOMMU) and a reboot are needed; not for NVIDIA/Mellanox cards

It takes 10 to 30 minutes, most of it the build, and the log can be followed in both places.

For RDMA streams there are **Tools → RDMA → Setup RDMA…** and the console's card **RDMA**. They install `rdma-core`, `perftest` and `infiniband-diags`.

---

## Step 3: Client (operator laptop)

Download the matching client artifact from the same GH release:

| OS | File |
|---|---|
| macOS | `Netgen-TrafficGenerator-<v>.dmg` — drag to Applications |
| Windows | `Netgen-Client-<v>-windows.exe` — double-click |
| Linux | `Netgen-Client-<v>-linux-x86_64.AppImage` — `chmod +x` and run. "AppImages require FUSE to run": `sudo apt install libfuse2`, on Ubuntu 24.04 and later `libfuse2t64` |

First launch → activate the license (see [above](#license-activation)) → **Server → Add TGEN Chassis** → enter `http://<server>:5050` → Save. Green LED next to the server name means healthy. Add stream → Apply → Start.

---

## Upgrades

**The client:** **Install → About Netgen Client…** shows its version and what GitHub has. **Update and Restart** gets the newest one, checks it, closes the client (it asks about unsaved work) and starts the new one. If that fails, the version you had starts again. A git folder goes to the commit of the newest release; the Mac app, the Windows program, the AppImage and the Python package take the newest release.

**The servers** are upgraded separately, and should have the same version as the client:

Before you upgrade, look at the login settings: `systemctl cat netgen-server` and the files it names. An empty `NETGEN_AUTH_TOKEN=` used to mean "no login", and `$(openssl ...)` in the systemd file was never a secret token. The server now refuses every call until the line has a real token (see [Auth](#auth-optional)) or is removed.

Once netgen is installed, the wheel of the new version (`ostg_trafficgen-<new-version>-py3-none-any.whl` from the release) is all a server needs. There are three ways, and all do the same:

- in the client: **Install → Install / Upgrade Server…**, tab **Upgrade running server**. It gets the wheel of the newest release from GitHub by itself; the server needs no way there. **File on this computer** takes one that you have
- in the admin console: **Upgrade netgen**
- in a shell on the server:

```bash
sudo /opt/netgen-server/bin/netgen-upgrade /path/to/ostg_trafficgen-<new-version>-py3-none-any.whl
```

It takes about a minute. Devices, streams and settings stay; running traffic stops. DPDK's programs are built again when the new version has other sources for them. The server needs internet only when the new version needs other Python packages. If the new version can't be installed or doesn't start, the version before comes back, and the last lines say why. The whole log is `/var/log/netgen-upgrade.log`.

---

## Uninstall

```bash
# Linux server. Without --purge the programs, devices and settings stay in /opt/netgen-server
sudo /opt/netgen-server/bin/netgen-uninstall --purge
```

The client is one file or app: delete it. Its settings are in `~/.netgen`, on Linux also in `~/.config/Netgen`.

---

## Auth (optional)

By default the server is open. To require a token, run this on the server:

```bash
DROPIN=/etc/systemd/system/netgen-server.service.d
sudo mkdir -p /etc/netgen $DROPIN
sudo install -m 600 /dev/null /etc/netgen/auth.env          # only root can read it
echo "NETGEN_AUTH_TOKEN=$(openssl rand -hex 32)" | sudo tee /etc/netgen/auth.env
printf '[Service]\nEnvironmentFile=/etc/netgen/auth.env\n' | sudo tee $DROPIN/auth.conf
sudo systemctl daemon-reload && sudo systemctl restart netgen-server
```

The fourth line prints the token. Set the same `NETGEN_AUTH_TOKEN` on the computer where you start the client; other callers send the header `Authorization: Bearer <token>`. For several people with different rights (viewer / operator / admin), see "Per-role tokens" in `API_GUIDE.md`. If the setting has a mistake, the server refuses all calls and `sudo journalctl -u netgen-server` says what is wrong.

Without a login or https, browsers may open the server only by its address, its own name or a name inside your network. To allow another one:

```bash
sudo mkdir -p /etc/systemd/system/netgen-server.service.d
printf '[Service]\nEnvironment="NETGEN_ALLOWED_HOSTS=netgen.example.com"\n' | sudo tee /etc/systemd/system/netgen-server.service.d/names.conf
sudo systemctl daemon-reload && sudo systemctl restart netgen-server
```

---

## Troubleshooting

The admin console exposes everything needed to diagnose without SSH:

- **Server health** — `http://<server>:5050/admin` → top-of-page banner shows degraded state with concrete issues
- **Logs** — `GET /api/admin/journal?lines=300` or in the console under **Details → Server log**
- **Install logs** — in the console under **Install log**: DPDK, RDMA, Docker, Ollama, telemetry, upgrade
- **Network cards** — in the console, **Details** of a card shows all that `ethtool` says
- **Cache inspection** — `GET /api/admin/caches` (debugging stale-data bugs)
- **Tool presence** — `GET /api/admin/health.tools_present` confirms `ip` / `ethtool` / `lldpcli` / `lspci` / `dpdk-devbind.py` are reachable

Common failure modes:

| Symptom | Likely cause | Fix |
|---|---|---|
| BGP, OSPF, IS-IS and DHCP do not start | Docker is not installed on the server | In the admin console, **Basic tools**: install Docker. Everything else works without it |
| The DPDK install stays at "Building DPDK" | A slow download; only the first time | Wait: the log goes on |
| Health = **degraded**, `tx_worker binary missing` | DPDK userspace installed but the `tx_worker` build step didn't run | In the admin console, card **DPDK (fast traffic)**: **Repair DPDK**. It builds only what is missing (about a minute). `$TX_WORKER_BIN` env is the escape hatch if it's built at a non-standard path. |
| `/api/interfaces` returns NICs with all attributes `null` (mac, driver, operstate all missing) | Server-side iface probe exceptioned silently; `psutil` or `/sys/class/net` read failed | First: `sudo systemctl restart netgen-server` and refresh the admin page. If it persists: `journalctl -u netgen-server -n 200 | grep -iE "traceback\|interface\|psutil"` — that traceback is the real bug |
| Stream starts, dies in <1s, `tx_count=0` | DPDK init failed for this stream | Journal contains the error (`[dpdk]` lines); usually iface state or PMD |
| Wrong port physically | Operator forgot which cable is which | In the console, **More → Blink its light** of the card: 5 seconds |
| Concurrent operators interfere | Same card, two browser tabs | The second one gets `409 IFACE_BUSY`: wait and try again |
| Gated menu items (DPDK Blast / RDMA / RFC 2544) greyed out | License invalid, expired, or in grace period | **Help → License Status…** — the dialog surfaces the exact reason and gives Activate / Renew buttons |

---

## Variations (less common)

**Same-host Linux turnkey** — server + client on the same Linux box:

```bash
# After server install above, also install the AppImage client
chmod +x Netgen-Client-*-linux-x86_64.AppImage
./Netgen-Client-*-linux-x86_64.AppImage -s http://localhost:5050
```

**macOS dev box** — server in Docker Desktop, client native:

Server side runs but DPDK / VRF / kernel features are unavailable. Use this for protocol development against Scapy only. `pip install ostg_trafficgen-*.whl` into a venv and run `ostg-server`.

**WSL2 on Windows** — server inside WSL2, client native Windows:

WSL2 sees host network adapters via virtio bridge — DPDK works but performance is bridge-bound. Same install commands as Linux server, executed inside the WSL2 distro.

**Building from source** — for developers patching netgen itself:

```bash
git clone https://github.com/amishagrawal2001-arch/netgen.git && cd netgen
./rebuild_quick.sh                   # builds the wheel
sudo ./install_turnkey.sh            # full local install
```

---

## Advanced

### Headless license activation

```bash
netgen-cli license fingerprint                           # send this to your license issuer
netgen-cli license activate --token '<JWT>'              # or --file <path>
netgen-cli license status                                # confirm
netgen-cli license trial                                 # start the 60-day trial instead
netgen-cli license deactivate                            # remove
```

Alternate: set `NETGEN_LICENSE_TOKEN=<JWT>` in the environment (kiosk / CI use) — it overrides `~/.netgen/license.jwt`. `NETGEN_LICENSE_FILE=<path>` also works.

---

## See also

- **In-app help** — Help → Install Guide… (the same in short)
- **CHANGELOG** — `CHANGELOG.md` in the repo
- **API reference** — `http://<server>:5050/admin/api-guide`
