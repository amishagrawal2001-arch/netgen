# OSTG / Netgen Traffic Generator — API Guide

This document describes the REST API of the netgen server. The server listens on **port 5050**. Another one can be set with `PORT=…` or `--port …`.

**Base URL:** `http://<server-host>:5050`

All API responses are JSON unless noted. Use `Content-Type: application/json` for POST/PUT requests.

## Start with Python

[`netgen_example.py`](resources/examples/netgen_example.py) works as it is. It needs Python 3.8 or newer and nothing else. It is also on the page of [the newest release](https://github.com/amishagrawal2001-arch/netgen/releases/latest), and in the client under Help → API Guide… → Save Python Example….

```bash
# What a server has: version, ports, streams. This changes nothing.
python3 netgen_example.py http://tgen-1:5050

# 1000 packets per second for 10 seconds. Tells how many arrived.
python3 netgen_example.py http://tgen-1:5050 --send ens1f0 --receive ens1f1

# The same to a port of another netgen server, with a VLAN, and the result as JSON
python3 netgen_example.py http://tgen-1:5050 --send ens1f0 \
    --receive-on http://tgen-2:5050 --receive ens1f0 --vlan 100 --json
```

The exit code is 0 when all packets arrived, 1 when some were lost, and 2 when the test could not run, so it can be a step of a CI job.

In a program of your own, put the file beside it:

```python
from netgen_example import Netgen, NetgenError

netgen = Netgen("http://tgen-1:5050")           # NETGEN_AUTH_TOKEN is used when it is set
for name, port in netgen.ports().items():
    print(name, port["status"])

stream = netgen.start("ens1f0", "ens1f1", pps=5000, seconds=10, size=1500)
result = netgen.wait(stream)                    # {"sent": 50000, "received": 50000, "lost": 0, ...}

devices = netgen.call("GET", "/api/device/database/devices")    # any other call of this guide

# A router on a port, for as long as the test needs it. The gateway is its BGP neighbor.
router = netgen.add_router("ens1f0", "192.0.2.10/24", "192.0.2.1", vlan=100, bgp=(65001, 65100))
print("BGP is up" if netgen.wait_for(router, "bgp", seconds=60) else "BGP is down")
netgen.remove_router(router)
```

## Live event stream (Server-Sent Events)

Long-lived HTTP stream pushing operator-visible events as they happen — no polling.

```bash
curl -N -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     http://<server>:5050/api/events/stream
```

Wire format (one event per blank-line-terminated block):

```
event: state_transition
data: {"event_type":"state_transition","ts":1747044723.4,
       "device_id":"47dce96a-...","protocol":"bgp","state":"Established",
       "detail":{"ipv4":"Established","ipv6":"Established","neighbors":2}}

event: heartbeat
data: {"event_type":"heartbeat","ts":1747044738.4,"subscriber_count":1}
```

Heartbeats fire every 15 s during idle windows so proxies don't time the connection out. The browser-side `EventSource` API and the GUI's `utils.sse_client.SSEWorker` both reconnect automatically on drop.

### Event types emitted today

| Type | Trigger | Payload keys |
|---|---|---|
| `state_transition` | Any protocol monitor sees a state change | `device_id`, `protocol` (bgp/ospf/isis/arp/dhcp), `state`, `detail` |
| `device_applied`   | `POST /api/device/apply` success | `device_id`, `device_name`, `interface` |
| `device_apply_failed` | `POST /api/device/apply` exception | `device_id`, `device_name`, `error` |
| `device_started`   | `POST /api/device/start` success | `device_id` |
| `device_stopped`   | `POST /api/device/stop` success  | `device_id` |
| `device_removed`   | `POST /api/device/remove` success | `device_id`, `device_name`, `db_removed` |
| `stream_started`   | `POST /api/traffic/start` success | `count`, `streams` |
| `stream_stopped`   | `POST /api/traffic/stop` success  | `count`, `stream_ids` |
| `stream_restarted` | `POST /api/traffic/restart` success | `interface`, `count` |
| `heartbeat`        | Every ~15 s during idle windows  | `subscriber_count` |

All envelopes also carry `event_type` and `ts` (unix-epoch float).

| Method | Path | Description |
|---|---|---|
| GET | `/api/events/stream` | Subscribe to the live event feed. Viewer-only. Stays open until the client disconnects. |
| GET | `/api/events/status` | `{"subscribers": N}` — current connection count. |

### Adding a new event type

Producer code anywhere in the server calls:

```python
from utils.event_bus import publish
publish("my_event_type", {"key": "value"})
```

The envelope automatically gains `event_type` and `ts` keys before delivery. The publish is non-blocking and a no-op when nobody is subscribed, so it's safe to drop into hot paths.

---

## Authentication

Two ways to enable auth, both opt-in via env vars:

### Single token (back-compat)

```bash
NETGEN_AUTH_TOKEN=<secret>
```

Every endpoint except `/api/health` requires `Authorization: Bearer <secret>`. The token resolves to **admin** role — full access everywhere.

### Per-role tokens (0.2.1+)

```bash
NETGEN_AUTH_TOKENS_JSON='{"abc...":"admin","def...":"operator","ghi...":"viewer"}'
```

Multiple tokens, each mapped to a role. Three roles in a hierarchy:

| Role | Can do |
|---|---|
| **viewer**   | Read-only: `/api/devices/export`, `/api/...status`, `/api/...history`, `/api/stateful_tcp/sessions`, `/api/stateful_tcp/stats/<id>` |
| **operator** | Everything `viewer` can, plus: mutating endpoints — `/api/devices/import`, `/api/device/apply`, `/api/stateful_tcp/start|stop`, `/api/*/monitor/force-check` |
| **admin**    | Everything (reserved for destructive / global ops) |

The GUI client and `netgen-cli` auto-inject the bearer header when `NETGEN_AUTH_TOKEN` is set client-side. For ad-hoc `curl` calls, pass `-H "Authorization: Bearer $NETGEN_AUTH_TOKEN"`. Health checks (`/api/health`) are deliberately exempt.

**Insufficient role** returns HTTP 403 (not 401 — distinguishes "wrong identity" from "right identity, wrong permission"):

```json
{"ok": false, "code": "insufficient_role", "error": "Your login may not do this. It needs the role 'operator'."}
```

Every endpoint that changes something has a role. Reading needs any valid token. These need **admin**, because they remove things or act on the whole server: removing or cleaning up devices, resetting an interface, turning a card on or off, binding cards to DPDK, hugepages, installs and upgrades, restart, reboot, and restoring or cleaning the device database.

**A setting with a mistake** (unreadable JSON, an unknown role, an empty token, or `$(...)` that nobody ran) does not open the server. If no usable token is left, every call except `/api/health` returns HTTP 503 with `"code": "LOGIN_SETTINGS"` until the setting is corrected and the server is restarted.

### License

DPDK, RDMA, RFC 2544 and Netgen AI need a license or the free trial. The server can check that for calls that start one of them: streams, `/api/rdma/perftest/start`, `/api/admin/dpdk/rx/start`, `/api/rfc2544/start` and the calls of the AI. To stop, to read and to set up needs none. This version checks it only with `NETGEN_LICENSE_CHECK=on` in the environment of the `netgen-server` service.

What counts is the license that comes with the call in the header `X-Netgen-License: <license key>`. The client sends it by itself. Without one it is that of the server:

- a license key for this server, good for scripts: `netgen-cli license fingerprint` says what the key has to be issued for, `netgen-cli license activate --token <key>` activates it. An installed server has the program at `/opt/netgen-server/netgen-venv/bin/netgen-cli`.
- else a free trial of 60 days, which begins by itself with the first use.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/license` | The license of the server itself: `checked`, `valid`, `trial`, `text`, `until`, `includes`, `fingerprint`. |

A call that is refused returns HTTP 403 with `"code": "LICENSE"` and the reason. Streams are refused one by one, as always: HTTP 409 with `refused_streams`. An RFC 2544 test uses DPDK unless it says `"dpdk_enable": false`.

### Names of the server (`NETGEN_ALLOWED_HOSTS`)

Without a login, a **browser** that opens the server under a full name the server does not know gets HTTP 403 with `"code": "UNKNOWN_NAME"`, because another website could be behind that name. Addresses, short names and the server's own full name always work, and so do `curl`, scripts and the client. For another name, such as a DNS alias, set `NETGEN_ALLOWED_HOSTS=tgen.example.com` (more names with a comma) for the `netgen-server` service and restart it.

---

## Table of Contents

1. [Health & Status](#1-health--status)
2. [Monitor Health](#2-monitor-health)
3. [Traffic & Streams](#3-traffic--streams)
4. [Device Lifecycle](#4-device-lifecycle)
5. [Device Configuration](#5-device-configuration)
6. [Device Export / Import](#6-device-export--import)
7. [State History](#7-state-history)
8. [Stateful TCP](#8-stateful-tcp)
9. [BGP](#9-bgp)
10. [OSPF](#10-ospf)
11. [ISIS](#11-isis)
12. [FRR](#12-frr)
13. [DHCP](#13-dhcp)
14. [ARP & Ping](#14-arp--ping)
15. [Capture & PCAP](#15-capture--pcap)
16. [Interfaces](#16-interfaces)
17. [Device Database](#17-device-database)
18. [Pools (BGP / OSPF / DHCP)](#18-pools-bgp--ospf--dhcp)
19. [DPDK](#19-dpdk)
20. [AI & Assistant](#20-ai--assistant)
21. [L2 frame generators & multicast](#21-l2-frame-generators--multicast)
22. [Debug & Utilities](#22-debug--utilities)
23. [Telemetry](#23-telemetry)
24. [RFC 2544 & latency](#24-rfc-2544--latency)
25. [RDMA](#25-rdma)
26. [EVPN routes in bulk](#26-evpn-routes-in-bulk)
27. [Server administration](#27-server-administration)

---

## 1. Health & Status

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ping` | Simple liveness check. |
| GET | `/health` | Returns `"Online"` (text). |
| GET | `/healthz` | Returns `{"status": "ok"}` (JSON). |
| GET | `/api/health` | **Auth-exempt** structured health probe. Returns server version + uptime; works without a bearer token so k8s/HAProxy probes don't need credentials. |

**Example:**
```bash
curl http://localhost:5050/api/ping
# {"status": "ok"}

curl http://localhost:5050/api/health
# {"status":"ok","version":"0.2.0","uptime_s":143}
```

---

## 2. Monitor Health

Aggregated status of every background monitor (ARP / BGP / OSPF / ISIS / DHCP). Useful for "is anything still reading state?" dashboards.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/monitors/health` | One-shot snapshot of all monitor threads. |

**Response:**
```json
{
  "ok": true,
  "monitors": {
    "arp":  {"running": true, "stale_secs": 12, "stale": false},
    "bgp":  {"running": true, "stale_secs": 3,  "stale": false},
    "ospf": {"running": true, "stale_secs": 8,  "stale": false},
    "isis": {"running": true, "stale_secs": 9,  "stale": false},
    "dhcp": {"running": true}
  },
  "checked_at": "2026-05-11T22:13:04Z"
}
```

`ok=false` when any monitor isn't running or its DB heartbeat is >90 s stale.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/bgp/monitor/force-check` | Force an immediate BGP poll. |
| POST | `/api/ospf/monitor/force-check` | Force an immediate OSPF poll. |
| POST | `/api/isis/monitor/force-check` | Force an immediate IS-IS poll. |
| POST | `/api/dhcp/monitor/force-check` | Force an immediate DHCP poll. |

---

## 3. Traffic & Streams

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/traffic/start` | Start streams. |
| POST | `/api/traffic/stop` | Stop streams. |
| POST | `/api/traffic/restart` | End streams and start them again with changed settings: `port`, and `streams` as a list. Each has to be complete, as in the start call. One that is refused runs on as it was. |
| POST | `/api/traffic/go` | Let streams begin that wait for it: `start` with the same `"hold"` on several servers gets all of them ready first. |
| GET | `/api/streams/stats` | Counts and rates of the streams that run, and of those that ended in the last 5 minutes. Query: `status` (`all` for every stream), `tg_id`. |
| GET | `/api/streams/<stream_id>/rx_debug` | What the receiver of a running stream has seen. |
| GET | `/api/streams/orphans` | Programs that send or receive and belong to no stream. |
| POST | `/api/streams/orphans/reap` | End such programs: `pids`. Needs admin. |
| POST | `/api/streams/save` | Save stream session to file. |
| POST | `/api/streams/load` | Load stream session from file. |
| POST | `/api/streams/register` | Register streams. |
| POST | `/api/streams/update` | Update stream configuration. |
| POST | `/api/receive/ticket` | On the server that receives: a ticket, with which another server can have its stream counted here. See below. |

**Start (POST `/api/traffic/start`).** `streams` has a list of streams for each port that sends:

```json
{"streams": {"ens1f0": [{
  "name": "udp-1", "enabled": true, "stream_id": "7c0e6f0e-8f0c-4a39-9d53-1d4d2f8f7a11",
  "L3": "IPv4", "L4": "UDP", "VLAN": "Tagged",
  "frame_type": "Fixed", "frame_size": 512,
  "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": 1000,
  "stream_duration_mode": "Seconds", "stream_duration_seconds": 10,
  "flow_tracking_enabled": true, "rx_port": "ens1f1",
  "protocol_data": {
    "mac": {"mac_source_address": "02:00:00:00:00:01", "mac_destination_address": "02:00:00:00:00:02"},
    "vlan": {"vlan_id": 100},
    "ipv4": {"ipv4_source": "198.18.0.1", "ipv4_destination": "198.18.0.2"},
    "udp": {"udp_source_port": 5000, "udp_destination_port": 5001}
  }
}]}}
```

| Field | Meaning |
|---|---|
| `enabled` | Has to be `true`, or the stream is left out. |
| `stream_id` | A UUID of your own. Without it the server makes one and names it in the answer. Stop and the statistics need it. |
| `L3`, `L4` | `IPv4`, `IPv6` or `ARP`; `UDP`, `TCP`, `ICMP`, `IGMP`, `RoCEv2` or `UEC`. |
| `VLAN` | `Untagged` or `Tagged`, with `protocol_data.vlan.vlan_id` from 1 to 4094. |
| `frame_size` | Bytes of a packet, 64 when it is left out. |
| `stream_rate_type` | `Packets Per Second (PPS)` with `stream_pps_rate`, `Bit Rate (Mbps)` with `stream_bit_rate`, `Load (%)` with `stream_load_percentage`, or `Line Rate`. A stream without a rate is refused. |
| `stream_duration_mode` | `Continuous` (the default) or `Seconds`, with `stream_duration_seconds`. |
| `max_packets` | Ends the stream after this many packets. |
| `flow_tracking_enabled`, `rx_port` | Count what arrives on this port. It has to be another port than the one that sends. |
| `dpdk_enable` | Send with DPDK (UDP over IPv4 only). `dpdk_tx_cores` is optional. |
| `rx_engine` | `dpdk`: count with DPDK too, for rates at which Linux loses packets. |

The answer names the streams that started. Those that could not start are in `refused_streams` with the reason, and the status is 409:

```json
{"message": "Traffic streams started successfully.",
 "started_streams": [{"stream_id": "7c0e…", "stream_name": "udp-1", "interface": "ens1f0",
                      "status": "started", "actual_engine": "scapy"}]}
```

```json
{"started_streams": [],
 "refused_streams": [{"stream_id": "7c0e…", "stream_name": "udp-1", "interface": "ens1f0",
                      "error": "The stream has no PPS. Enter a number above 0."}],
 "error": "udp-1: The stream has no PPS. Enter a number above 0."}
```

**Stop (POST `/api/traffic/stop`).** Here `streams` is a list, not an object as in the start call:

```json
{"streams": [{"interface": "ens1f0", "stream_id": "7c0e6f0e-8f0c-4a39-9d53-1d4d2f8f7a11"}]}
```

```json
{"stopped": [{"interface": "ens1f0", "stream_id": "7c0e…", "rx_interface": "ens1f1",
              "tx_count": 4200, "rx_count": 4200, "frame_size": 512}],
 "not_found": []}
```

**Statistics (GET `/api/streams/stats`).** One entry for each stream in `active_streams`. Look at `status`: a stream that has ended is there for 5 more minutes, with its last counts.

| Field | Meaning |
|---|---|
| `status` | `Running` or `Stopped`. |
| `tx_count`, `rx_count` | Packets sent and received since the start. They are read at slightly different moments while the stream runs, so take the loss from a stream that has ended, or from `seq_missing`. |
| `tx_rate`, `rx_rate` | Packets per second. |
| `seq_expected`, `seq_missing` | While it runs: the packets are numbered, and this many numbers did not arrive. |
| `rx_too_slow`, `rx_left_out` | The server itself was too slow to count this many. They are not lost on the way. |
| `last_error` | Why the stream can't send or be counted, in plain words. |
| `loss_not_measured`, `loss_not_known` | Why nobody counts what arrives. `rx_count` says nothing then. |

**Receive on another server.** Ask that server for a ticket, and give it to the one that sends:

```bash
curl -s -X POST http://tgen-2:5050/api/receive/ticket
# {"ticket": "…", "at": "192.0.2.12:5050"}
```

Then the stream has, instead of `rx_port`:

```json
"flow_tracking_enabled": true,
"rx_elsewhere": {"url": "http://tgen-2:5050", "interface": "ens1f0", "ticket": "…", "at": "192.0.2.12:5050"}
```

The servers talk to each other with `/api/receive/by-ticket/start`, `/api/receive/by-ticket/counts` and `/api/receive/by-ticket/stop`. A program of yours does not need these.

---

## 4. Device Lifecycle

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/start` | Start a device (create container, apply basic config). |
| POST | `/api/device/stop` | Stop a device. |
| POST | `/api/device/apply` | Apply full device configuration (interfaces, protocols). |
| POST | `/api/device/remove` | Remove a device. |
| POST | `/api/device/cleanup` | Clean up device resources. |
| POST | `/api/device/check` | Check device connectivity/status. |
| POST | `/api/device/add-external` | Add an external device. |
| GET | `/api/device/external/status/<device_id>` | Get external device status. |
| POST | `/api/device/external/execute` | Execute command on external device. |
| GET | `/api/device/external/config/<device_id>` | Get external device config. |
| POST | `/api/devices/clear_all` | Remove every device of this server. Needs admin. |
| GET | `/api/preflight/check` | Check all devices for mistakes: `findings`, `by_device` and a `summary`. |

**Start device (POST `/api/device/start`):**
- **Body:** `device_id`, `device_name`, `interface`, `ipv4`, `ipv6`, `ipv4_mask`, `ipv6_mask`, `vlan`, etc.

**Apply device (POST `/api/device/apply`):**
- **Body:** `device_id`, `device_name`, `interface`, `vlan`, `mtu`, `ipv4`, `ipv6`, `ipv4_mask`, `ipv6_mask`, `ipv4_gateway`, `ipv6_gateway`, `loopback_ipv4`, `loopback_ipv6`, `protocols` (e.g. BGP, OSPF, ISIS, DHCP, VXLAN), `bgp_config`, `dhcp_config`, `vxlan_config`, etc.
- **Optional:** `force: true` (or `force_apply: true`) — v0.5.242. Skips the duplicate-(iface, VLAN) and duplicate-loopback/IP gates by PURGING the conflicting peer row from the DB and continuing. See §5 "Force Apply" for the full recovery-from-stale-peer workflow and the 409 response shape when `force` is absent.

**Start and Apply refuse the management card.** A device without a VLAN takes the whole card, and a device on `vlanN` takes that VLAN. If the server itself is reached over it, both answer HTTP 409 and change nothing:

```json
{"ok": false, "success": false, "code": "MANAGEMENT_CARD", "interface": "eno1",
 "error": "eno1 is the management card: …", "can_force": true, "type_to_confirm": "eno1"}
```

Use another card, or a VLAN on this one. With the **admin** role (`can_force` is true) you can send the request again with `"force": true` and `"confirm": "<type_to_confirm>"`. This can cut you off from the server. The device then gets no routing table of its own on that card, so OSPF and IS-IS do not run there. In an Apply, `force` also has the effect described above.

---

## 5. Device Configuration

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/bgp/configure` | Configure BGP for a device. |
| POST | `/api/device/bgp/start` | Start BGP on device. |
| POST | `/api/device/bgp/stop` | Stop BGP on device. |
| POST | `/api/device/ospf/configure` | Configure OSPF for a device. |
| POST | `/api/device/ospf/start` | Start OSPF on device. |
| POST | `/api/device/ospf/stop` | Stop OSPF on device. |
| POST | `/api/device/isis/configure` | Configure ISIS for a device. |
| POST | `/api/device/isis/start` | Start ISIS on device. |
| POST | `/api/device/isis/stop` | Stop ISIS on device. |
| POST | `/api/device/frr/start` | Start FRR container for device. |
| POST | `/api/device/frr/stop` | Stop FRR container. |
| POST | `/api/device/vxlan/remove` | Remove VXLAN configuration. |
| GET | `/api/device/frr/status/<device_id>` | FRR status for device. |
| GET | `/api/device/frr/neighbors/<device_id>` | FRR neighbors. |
| GET | `/api/device/frr/routes/<device_id>` | FRR routes. |
| GET | `/api/device/dhcp/status` | DHCP status for every device (client + server rows). |
| POST | `/api/device/dhcp/server/pool` | Update the inline DHCP pool on an existing DHCP-server device. |
| POST | `/api/device/dhcp/server/attach_pools` | Attach one or more named DHCP pools (from `/api/dhcp/pools`) to a DHCP-server device. |
| POST | `/api/device/dhcp/restart` | v0.5.231: force-restart dnsmasq (server-mode) or dhclient (client-mode) on a stuck device. |

### DHCP endpoint contracts

All four endpoints return JSON. Errors come back as `{"error": "..."}` with the appropriate HTTP status.

**`GET /api/device/dhcp/status`**

Response shape (per row):
```json
{
  "devices": [{
    "device_id": "...",
    "device_name": "device3",
    "interface": "ens2f0np0",
    "vlan": "10",
    "mode": "server",
    "state": "Server Running",
    "running": true,
    "lease_ip": "",
    "lease_mask": "",
    "lease_gateway": "",
    "lease_server": "",
    "lease_expires": null,
    "last_check": "2026-08-31T...",
    "last_error": "",
    "pool_names": {"primary": "p1", "additional": []},
    "default_pool": {
      "pool_start": "172.16.30.10",
      "pool_end":   "172.16.30.200",
      "pool_range": "172.16.30.10-172.16.30.200",
      "pool6_start": null, "pool6_end": null, "pool6_range": null
    },
    "dhcp_config":         { /* full stored DHCP config */ },
    "server_interface_ip": "172.16.30.1"
  }]
}
```
`dhcp_config` + `server_interface_ip` were added in v0.5.229 so the client can render per-mode columns (server rows show the device's own interface IPv4 in the Lease IP column and the served gateway in the Gateway column). `default_pool.pool6_*` fields were added in v0.5.230 for IPv6-only server rows.

**`POST /api/device/dhcp/server/pool`** — inline pool config
```json
{
  "device_id":      "<uuid>",
  "pool_start":     "172.16.30.10",
  "pool_end":       "172.16.30.200",
  "gateway":        "172.16.30.1",    // optional; must be inside pool subnet
  "gateway_route":  ["172.16.30.0/24"],
  "replace_existing": true
}
```
Validation (v0.5.229 + v0.5.236): rejects with `400` if pool addresses are malformed, `pool_start > pool_end`, gateway is not a legal IPv4, gateway is outside the pool subnet, or any gateway route CIDR is malformed. Returns `404` if `device_id` isn't found. Returns `200` with the freshly-updated device state on success.

**`POST /api/device/dhcp/server/attach_pools`** — named pool attach
```json
{
  "device_id":         "<uuid>",
  "primary_pool":      "p1",
  "additional_pools":  ["p2", "p3"],
  "replace_existing":  true,
  "gateway":           "",             // optional gateway override; blank = clear
  "detach_all":        false
}
```
- `primary_pool` and each `additional_pools` entry must exist in `/api/dhcp/pools`.
- v0.5.236: `primary_pool` is dropped from `additional_pools` if the same name appears in both (no duplicate `dhcp-range` lines).
- v0.5.235: `replace_existing=true` preserves ALL IPv6 config (`ipv6_pool_start/end/prefix/gateway/server_ip/lease_time`) — attaching an IPv4 pool no longer disables IPv6 DHCP on a dual-stack device.
- v0.5.236: named-pool join table is cleared ONLY after `ensure_dhcp_services` succeeds, so a launch failure doesn't leave the device in a half-detached state.
- Set `detach_all: true` (all other fields optional) to remove every named pool from the device.

**`POST /api/device/dhcp/restart`** — rescue path (v0.5.231, refined
in v0.5.244)

```json
{ "device_id": "<uuid>" }
```

Force-restarts the DHCP daemon via
`ensure_dhcp_services(force_client_restart=True)`. Use this instead of
a full `/api/device/apply` when the operator just needs to kick a
stuck daemon.

Three response shapes:

**A. Success (HTTP 200, `status: "restarted"`)** — daemon restarted
and the DB state is fresh:
```json
{
  "status":           "restarted",
  "dhcp_state":       "Server Running",
  "dhcp_running":     true,
  "dhcp_last_error":  ""
}
```

**B. Soft success (HTTP 200, `status: "restarted_pending_lease"`)** —
v0.5.244. Client-mode dhclient DID restart cleanly, but no
DHCPOFFER arrived within the timeout window (usually because the
DHCP server is unreachable or slow). The DHCP monitor will keep
polling; a late lease still lands automatically:
```json
{
  "status":         "restarted_pending_lease",
  "dhcp_state":     "Requesting",
  "dhcp_running":   false,
  "warning":        "dhclient restarted successfully but no lease
                     arrived within the timeout window. The DHCP
                     monitor will keep polling; if the DHCP server
                     is reachable, a lease should appear within 60s.
                     If not, check the server / VLAN reachability.",
  "family_errors":  ["ipv4: Lease timeout"]
}
```
Clients should treat this as "kicked, waiting" — a friendly
information dialog, not an error. The GUI's Restart button uses this
distinction to avoid scaring the operator with an HTTP-500 red pill
every time the upstream DHCP server takes a moment.

**C. Hard failure (HTTP 500)** — daemon failed to launch, container
missing, or a real config error. `error` now contains the ACTUAL
reason (not the pre-v0.5.244 opaque `"Restart failed"` fallback).
`family_errors` is a list of per-address-family strings extracted
from `ensure_dhcp_services`'s nested `ipv4` / `ipv6` sub-results plus
the server-mode `failures[]` aggregator:
```json
{
  "error":         "dnsmasq launch failed: no interface with matching address",
  "family_errors": ["ipv4: dnsmasq launch failed: no interface with matching address"]
}
```

Returns `400` when the device has no DHCP mode configured or no
interface, `404` when the device_id doesn't exist.

### Related concurrency guards

`POST /api/device/apply` acquires a **per-device** lock (module-level
`threading.Lock` in `_APPLY_LOCKS`, keyed by `device_id`, v0.5.231).
Two rapid Apply POSTs for the same device return `HTTP 409` with
`"Another Apply for device '...' is still in flight."` instead of
racing through DHCP config-write + pidfile-kill + dnsmasq-relaunch.

v0.5.243 added a SECOND per-device lock inside
`utils/dhcp.py:ensure_dhcp_services` itself (module-level
`_ENSURE_LOCKS`). This one covers the case where the DHCP monitor's
background tick and an API-driven Restart both invoke
`ensure_dhcp_services` at the same time. Pre-fix, both callers ran
stop → sweep → start independently and ended up with two dhclients
bound to the same interface's raw AF_PACKET socket, neither
transmitting. Second concurrent caller now blocks up to 45s for the
first; on timeout returns `{"success": False, "error": "...still in
flight..."}` instead of piling on a duplicate daemon.

The two locks stack: an `/api/device/apply` for a DHCP device holds
`_APPLY_LOCKS[device_id]` (from the endpoint) AND, when it reaches
its DHCP step, `_ENSURE_LOCKS[device_id]`. Both `finally:` blocks
always release even on 4xx / 5xx failures.

### Force Apply — recover from stale-peer collisions (v0.5.242)

`POST /api/device/apply` accepts an optional `force` (or
`force_apply`) boolean in the payload. When true, both v0.5.224
validation gates behave differently:

1. **Duplicate (interface, VLAN) gate.** Normally rejects with 409
   when another device already claims the same
   `(interface, vlan)` tuple. On `force=true`, the peer row is
   **purged** from the DB via `device_db.remove_device(<peer_id>)`
   before the Apply continues. Loud warning log so the destructive
   step leaves an audit trail.
2. **Duplicate loopback / interface-IP gate.** Normally rejects
   with 409 when another device already claims the same
   loopback_ipv4 / ipv6 / interface IP. On `force=true`, the
   duplicate check is skipped (logged as warning).

The 409 response now includes machine-readable fields so the client
can render a "Force Apply" prompt without string-matching:
```json
{
  "error":                     "Interface 'ens2f1np1' with VLAN '30' is already in use by device 'device4'. …",
  "code":                      "duplicate_iface_vlan",
  "conflicting_device_id":     "<uuid>",
  "conflicting_device_name":   "device4",
  "force_supported":           true
}
```
`code` values: `duplicate_iface_vlan`, `duplicate_loopback_ipv4`,
`duplicate_loopback_ipv6`, `duplicate_ipv4_address`,
`duplicate_ipv6_address`. Client behavior: when `force_supported: true`,
the operator sees a "Force Apply — purge stale peers?" dialog after
the batch results and can retry with `force=true` in one click.
Recommended use is recovering from a botched Remove that left a
stale DB row behind — a common class pre-v0.5.241 when
`/api/device/remove` could hang forever mid-stop.

### `Remove` timeout guidance

`POST /api/device/remove` in v0.5.240 and earlier could hang
indefinitely inside `stop_dhcp_client` when `dhclient -r` waited for
a DHCPRELEASE ack from an unreachable server. v0.5.241 fixed the
root cause: `utils/dhcp.py:_run_command`'s container path now
enforces its `timeout=` parameter via `threading.Thread` +
`join(timeout=...)` around `container.exec_run()`. Pre-v0.5.241, the
timeout parameter was silently only honored on the `subprocess.run`
branch.

Client callers should still use a **60 s HTTP timeout** on
`/api/device/remove` and `/api/device/cleanup` (v0.5.241 client fix)
because even a healthy remove can take 15–20 s (stop_dhcp_services +
FRR container stop + VXLAN cleanup + DB delete).

### Orphan-container reaper (v0.5.247)

On every server startup, `run_tgen_server.py:main()` calls
`utils/dhcp.py:reap_orphan_dhcp_containers(device_db)` which:

1. Enumerates every container whose name starts with
   `dhcp-client-`, `dhcp-server-`, or `dhcp-frr-`.
2. Extracts the `<device_id>` suffix.
3. Force-removes any container whose device_id isn't in the current
   DB snapshot.

This catches leftovers from pre-v0.5.241 failed Removes (Remove
hung → `device_db.remove_device` never ran, but the DB row eventually
got scrubbed by another path). The reap is best-effort with a warning
log; a docker-daemon hiccup won't block server startup. Result shape:
```json
{
  "scanned":         5,
  "orphans_reaped":  1,
  "orphan_names":    ["dhcp-client-7f539da4-..."],
  "errors":          []
}
```
The reap is not exposed as an HTTP endpoint today — it's a startup
hook. If you need to force one mid-flight, restart `netgen-server`.

### Related endpoints — named pool catalog

The named pools that `attach_pools` references live in the shared catalog:

| Method | Path | Description |
|--------|------|-------------|
| GET    | `/api/dhcp/pools` | List every named pool. |
| POST   | `/api/dhcp/pools` | Create a new named pool. |
| GET    | `/api/dhcp/pools/<pool_name>` | Fetch a specific pool. |
| PUT    | `/api/dhcp/pools/<pool_name>` | Update a pool in place. |
| DELETE | `/api/dhcp/pools/<pool_name>` | Delete a pool from the catalog. |

Pool payload (v0.5.231 added IPv6 fields; v0.5.245 added
`relay_return_hop`):
```json
{
  "name":              "p1",
  "pool_start":        "192.168.30.10",
  "pool_end":          "192.168.30.250",
  "gateway":           "192.168.30.1",
  "gateway_routes":    ["192.168.30.0/24"],
  "lease_time":        3600,
  "description":       "Lab pool #1",
  "pool6_start":       "2001:db8:50::100",   // optional; all-or-none with the two below
  "pool6_end":         "2001:db8:50::1ff",
  "prefix6":           "64",
  "relay_return_hop":  "172.16.30.10"        // optional; DHCP relay mode
}
```

**`relay_return_hop`** (optional, v0.5.245) — populate when the pool
is served to clients **behind a DHCP relay** (i.e. the pool subnet
is L3-remote from the DHCP server's interface). The value is the
**relay's IP on the SERVER's segment** — e.g. `172.16.30.10` (the
Juniper switch's irb.10 SVI) when clients live on the switch's
irb.30 (`192.168.30.1`) and the netgen DHCP server sits on
`172.16.30.1`.

When present, `start_dhcp_server`:
1. **Skips** the interface anchor — `_ensure_ipv4_address` does NOT
   assign the pool's `.1` on the server's interface. (Anchoring
   `192.168.30.1` on the server's vlan10 would collide with the
   relay's own irb.30 IP and cause dnsmasq's DHCPOFFER to
   short-circuit locally.)
2. Installs pool subnet routes as
   `<pool> via <relay_return_hop> dev <iface>` (the SERVER's return
   path via the L2-reachable relay) instead of via the pool's
   client-side gateway.
3. dnsmasq's `dhcp-option=3` (client-advertised gateway) still
   comes from the pool's `gateway` field — that's what CLIENTS need
   for their default route.

Additionally, dnsmasq's `dhcp-range` line now always carries an
explicit netmask (v0.5.246) so relay-mode pools whose subnet isn't
on any local interface still get served — dnsmasq requires the
netmask when it can't infer from a local interface.

Leave `relay_return_hop` empty (or omit) for direct-attached pools
where the DHCP server serves clients on its own L2 segment
(historical default). Backward-compatible: existing pools without
the field continue to work unchanged.

**`POST /api/device/dhcp/server/attach_pools`** also accepts a
`relay_return_hop` override in its payload (v0.5.245) — supersedes
the pool's own value for the target device. Useful when the same
named pool needs to serve two devices behind different relays.
Additional pools in the payload can each carry their own
`relay_return_hop` too, for mixed direct/relay setups on one server.

---

## 6. Device Export / Import

Round-trip the entire device topology as JSON. Pairs with `netgen-cli export` and `netgen-cli import` for a quick "snapshot this lab, restore on another box" workflow.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/devices/export` | Export every device's configuration (no runtime state) as JSON. |
| POST | `/api/devices/import` | Apply a previously-exported topology. Body matches the `/export` shape: `{"devices": [...]}`. |

**Export response:**
```json
{
  "count": 3,
  "exported_at": "2026-05-11T22:14:00Z",
  "devices": [ { "device_id": "...", "device_name": "...", ... }, ... ]
}
```

**Import response:**
```json
{ "imported": 3, "failed": 0, "total": 3, "errors": [] }
```

---

## 7. State History

Per-protocol state-transition timeline. Each row is a **state change** — the background monitors de-dup against the previous row so repeated polls in steady-state don't bloat the table. Powers the **Ctrl+H** dialog in the GUI.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/device/database/devices/<device_id>/history` | All-protocol interleaved timeline, newest first. |
| GET | `/api/device/database/devices/<device_id>/history/<protocol>` | Filter by `bgp` / `ospf` / `isis` / `arp` / `dhcp`. Typos return 400. |

Query params: `limit` (default 50).

**Response:**
```json
{
  "device_id": "47dce96a-...",
  "protocol": "bgp",
  "count": 4,
  "history": [
    { "id": 412, "timestamp": "2026-05-11T22:13:04Z",
      "protocol": "bgp", "state": "Established",
      "detail": {"ipv4": "Established", "ipv6": "Established", "neighbors": 2} },
    { "id": 387, "timestamp": "2026-05-11T22:11:48Z",
      "protocol": "bgp", "state": "Active",
      "detail": {"ipv4": "Active", "ipv6": null, "neighbors": 1} },
    ...
  ]
}
```

---

## 8. Stateful TCP

Real-socket TCP traffic generator. Parallel to the scapy-based stateless streams (§3) — sessions here complete an actual 3-way handshake so middleboxes / NAT / proxies see real connections. Workers live in `utils/stateful_tcp.py`.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/stateful_tcp/start` | Start a client OR server session. Returns `session_id`. |
| POST | `/api/stateful_tcp/stop` | Stop one session by ID, or all if no `session_id`. |
| GET | `/api/stateful_tcp/sessions` | List every known session (running + finished). |
| GET | `/api/stateful_tcp/stats/<session_id>` | Live counters for one session. |

**Start body — client:**
```json
{
  "role": "client",
  "dst_ip": "10.0.0.5",
  "dst_port": 5001,
  "src_ip": "10.0.0.10",          // optional bind
  "vrf": "vrf-abc12345",          // Linux SO_BINDTODEVICE; no-op on macOS
  "duration_s": 30,
  "payload_bytes": 1024,
  "concurrency": 4,
  "interval_s": 0,
  "expect_echo": true,
  "protocol": "raw",              // "raw" | "http" | "dns" | "sip"
  "dns_qname": "netgen.test",     // only when protocol="dns"
  "sip_host": null,               // only when protocol="sip"; defaults to dst_ip
  "sip_user": "netgen",           // only when protocol="sip"
  "tls": false,
  "tls_verify": false,
  "tls_server_hostname": null
}
```

**Start body — server:**
```json
{
  "role": "server",
  "listen_ip": "0.0.0.0",
  "listen_port": 5001,
  "vrf": null,
  "mode": "echo",                 // "echo" | "discard"
  "protocol": "raw",              // "raw" | "http" | "dns" | "sip"
  "response_bytes": 1024,
  "dns_response_rcode": 3,         // only when protocol="dns" (3=NXDOMAIN, 0=NOERROR, ...)
  "sip_response_status": 200,      // only when protocol="sip" (200/401/503/...)
  "sip_response_reason": "OK",     // SIP reason-phrase paired with the status above
  "tls": false,
  "tls_cert": "/path/cert.pem",   // required when tls=true
  "tls_key":  "/path/key.pem"
}
```

**Stats response (snapshot):**
```json
{
  "session_id": "9286ba6e-...",
  "role": "client",
  "running": true,
  "config": { ... },
  "counters": {
    "uptime_s": 12.3,
    "conns_attempted": 412, "conns_established": 410, "conns_failed": 2,
    "bytes_tx": 419840, "bytes_rx": 419840,
    "avg_handshake_ms": 0.92, "avg_rtt_ms": 1.43, "rtt_samples": 410,
    "avg_kernel_rtt_us": 920.4, "kernel_rtt_samples": 410,
    "retransmits_total": 0,
    "http_status_2xx": 410, "http_status_other": 0,
    "dns_noerror": 0, "dns_nxdomain": 0, "dns_servfail": 0, "dns_other": 0,
    "sip_2xx": 0, "sip_3xx": 0, "sip_4xx": 0, "sip_5xx": 0, "sip_other": 0,
    "last_error": null
  }
}
```

`avg_kernel_rtt_us` and `retransmits_total` come from `TCP_INFO` (Linux only — both are 0 elsewhere). DNS counters bin per-RCODE for `protocol=dns` sessions: `0=NOERROR`, `3=NXDOMAIN`, `2=SERVFAIL`, everything else lumped as `dns_other` with the raw rcode written to `last_error`. Counters are deltas-since-start.

### VRF binding semantics (`vrf=...`)

`vrf` calls `setsockopt(SOL_SOCKET, SO_BINDTODEVICE, "...")` so connections (and listeners) egress via the named Linux VRF / master interface. Three runtime behaviours; all three are non-fatal — the session is created either way and `last_error` carries the explanation:

| Platform | Result | `last_error` |
|---|---|---|
| Linux as root (or `CAP_NET_RAW`) | Bind applied — packets actually leave via `vrf` | `null` |
| Linux non-root | Bind silently fails; session falls back to default routing table | `vrf=X requires CAP_NET_RAW / root` |
| macOS / Windows | Skipped at the helper level; default routing table used | `vrf=X ignored (SO_BINDTODEVICE only on Linux)` |

The macOS/Windows fall-through is what makes the test/dev loop usable on a laptop — VRF-pinned configs still spin up sessions, you just don't get true VRF isolation. See `_bind_to_vrf()` in `utils/stateful_tcp.py`.

### Loopback testing caveat (`interval_s` and TIME_WAIT)

When `dst_ip=127.0.0.1`, set `interval_s >= 0.02`. The default `interval_s=0` lets a single sender burn through ~5000 `connect()`s/sec; every completed handshake leaves a TIME_WAIT for 30–60 s on macOS / Linux, and the kernel ephemeral-port pool runs dry inside the same session. Symptom: `conns_established` plateaus at 0, every attempt counts as `conns_failed`, and `last_error` reads:

```
OSError: [Errno 49] Can't assign requested address      # macOS
OSError: [Errno 99] Cannot assign requested address     # Linux
```

Real cross-host traffic isn't usually affected — round-trip alone throttles the issue rate.

### CLI coverage gap

`netgen-cli tcp start-client / start-server` (see [netgen-cli](README.md#netgen-cli-headless-cli)) exposes `--protocol raw|http` only. To drive `dns` or `sip`, POST directly to `/api/stateful_tcp/start` with the JSON bodies above.

### DNS-over-TCP (RFC 7766)

The `protocol="dns"` mode builds 2-byte-length-prefixed DNS messages — a standard `A` query for `dns_qname` (default `netgen.test`) over TCP. The server answers with the configured `dns_response_rcode` (default 3 = NXDOMAIN). Useful for testing DNS proxies, recursive resolvers handling TCP fallback (queries >512 B), and DNS-aware load balancers.

```bash
# Server returning NOERROR for every query
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"server","listen_port":5353,"protocol":"dns","dns_response_rcode":0}' \
     http://<server>:5050/api/stateful_tcp/start

# Hammer it from the same box (or wherever)
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"client","dst_ip":"127.0.0.1","dst_port":5353,
          "protocol":"dns","duration_s":10,"concurrency":4}' \
     http://<server>:5050/api/stateful_tcp/start
```

### SIP-over-TCP (RFC 3261)

The `protocol="sip"` mode sends well-formed SIP REGISTER messages over TCP and bins the response status by class. Useful for testing SBCs, SIP registrars, and reverse proxies that gate on SIP transactions. The server-side simulator mirrors Via/From/To/Call-ID/CSeq from each request per RFC 3261 §8.2.6.2 so real SIP clients accept the response.

```bash
# Registrar simulator returning 401 Unauthorized (drives auth-retry tests)
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"server","listen_port":5060,"protocol":"sip",
          "sip_response_status":401,"sip_response_reason":"Unauthorized"}' \
     http://<server>:5050/api/stateful_tcp/start

# Run REGISTER traffic at it
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"client","dst_ip":"127.0.0.1","dst_port":5060,
          "protocol":"sip","sip_host":"registrar.example.com",
          "duration_s":10,"concurrency":2,"interval_s":0.01}' \
     http://<server>:5050/api/stateful_tcp/start
```

`sip_2xx` / `sip_3xx` / `sip_4xx` / `sip_5xx` / `sip_other` counters bin by response-class. `last_error` carries the status code on 4xx/5xx so the operator can spot "every request hit 503" patterns at a glance.

---

## 9. BGP

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/bgp/status` | Overall BGP status. |
| GET | `/api/bgp/status/<device_id>` | BGP status for a device: `bgp_established`, `bgp_state`, `neighbors`. |
| POST | `/api/bgp/status/batch` | BGP status for multiple devices. |
| GET | `/api/bgp/neighbors` | BGP neighbors. |
| GET | `/api/bgp/routes` | BGP routes. |
| POST | `/api/bgp/routes/advertise` | Advertise BGP routes. |
| POST | `/api/bgp/routes/withdraw` | Withdraw BGP routes. |
| POST | `/api/bgp/routes/generate` | Generate BGP routes. |
| GET | `/api/bgp/statistics` | BGP statistics. |
| POST | `/api/bgp/cleanup` | Clean up BGP. |
| POST | `/api/bgp/monitor/start` | Start BGP monitor. |
| POST | `/api/bgp/monitor/stop` | Stop BGP monitor. |
| GET | `/api/bgp/monitor/status` | BGP monitor status. |
| POST | `/api/bgp/monitor/force-check` | Force BGP monitor check. |
| POST | `/api/bgp/monitor/config` | Configure BGP monitor. |
| GET | `/api/bgp/pools` | List BGP route pools. |
| POST | `/api/bgp/pools` | Create BGP pool. |
| GET | `/api/bgp/pools/<pool_name>` | Get BGP pool. |
| PUT | `/api/bgp/pools/<pool_name>` | Update BGP pool. |
| DELETE | `/api/bgp/pools/<pool_name>` | Delete BGP pool. |
| POST | `/api/bgp/pools/batch` | Batch create/update BGP pools. |
| GET | `/api/bgp/pools/<pool_name>/usage` | Pool usage. |
| GET | `/api/device/<device_id>/route-pools` | Route pools for device. |
| POST | `/api/device/<device_id>/route-pools` | Assign route pools to device. |
| DELETE | `/api/device/<device_id>/route-pools` | Remove route pools from device. |

**BGP configure (POST `/api/device/bgp/configure`):**
- **Body:** `device_id`, `device_name`, `interface`, `ipv4`, `ipv6`, `bgp_config` (or `bgp`).  
- `bgp_config` can include: `ipv4_enabled`, `ipv6_enabled`, neighbors, ASN, timers, address families, etc.

---

## 10. OSPF

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ospf/status/<device_id>` | OSPF status for a device: `ospf_status` with `ospf_established`, `ospf_state`, `neighbors`. |
| GET | `/api/ospf/status/database/<device_id>` | OSPF LSDB for device. |
| POST | `/api/ospf/cleanup` | Clean up OSPF. |
| POST | `/api/ospf/monitor/start` | Start OSPF monitor. |
| POST | `/api/ospf/monitor/stop` | Stop OSPF monitor. |
| GET | `/api/ospf/monitor/status` | OSPF monitor status. |
| POST | `/api/ospf/monitor/force-check` | Force OSPF monitor check. |
| POST | `/api/ospf/monitor/config` | Configure OSPF monitor. |
| GET | `/api/ospf/pools` | List OSPF pools. |
| POST | `/api/ospf/pools` | Create OSPF pool. |
| PUT | `/api/ospf/pools/<pool_name>` | Update OSPF pool. |
| DELETE | `/api/ospf/pools/<pool_name>` | Delete OSPF pool. |

---

## 11. ISIS

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/isis/status/<device_id>` | IS-IS status for a device: `isis_status` with `isis_established`, `isis_state`, `neighbors`. |
| GET | `/api/isis/status/database/<device_id>` | ISIS LSDB for device. |
| POST | `/api/isis/cleanup` | Clean up ISIS. |

---

## 12. FRR

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/frr/status` | Global FRR / container status. |

---

## 13. DHCP

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/dhcp/pools` | List DHCP pools. |
| POST | `/api/dhcp/pools` | Create DHCP pool. |
| GET | `/api/dhcp/pools/<pool_name>` | Get DHCP pool. |
| PUT | `/api/dhcp/pools/<pool_name>` | Update DHCP pool. |
| DELETE | `/api/dhcp/pools/<pool_name>` | Delete DHCP pool. |

---

## 14. ARP & Ping

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/ping` | Ping from device. |
| POST | `/api/device/arp/check` | ARP check for device. |
| POST | `/api/device/arp/check/batch` | Batch ARP check. |
| POST | `/api/device/arp/request` | Send ARP request. |
| GET | `/api/device/arp/<device_id>` | Get ARP table for device. |
| POST | `/api/arp/monitor/start` | Start ARP monitor. |
| POST | `/api/arp/monitor/stop` | Stop ARP monitor. |
| GET | `/api/arp/monitor/status` | ARP monitor status. |
| POST | `/api/arp/monitor/force-check` | Force ARP monitor check. |
| POST | `/api/arp/monitor/config` | Configure ARP monitor. |

---

## 15. Capture & PCAP

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/capture/start` | Start packet capture: `interface`, and optionally `filename`, `filter` (tcpdump), `max_packets`, `max_seconds`, `max_bytes_of_each`. |
| POST | `/api/capture/stop` | Stop packet capture. Returns the file, its packets and how many were dropped. |
| GET | `/api/capture/list` | All captures of the server, also those that run, and its free space. |
| POST | `/api/capture/delete` | Delete captures: `filepaths`. |
| GET | `/api/capture/download` | Download capture file. |
| GET | `/api/capture/summary` | Capture summary, of the first 10,000 packets. |
| GET | `/api/pcap/file` | Whether the server has a PCAP file already: `name`, `sha256`, `size`. |
| POST | `/api/pcap/upload` | Upload PCAP file: the file as the body with `?name=`, up to 2 GB, or multipart/form-data. |

---

## 16. Interfaces

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/interfaces` | List server interfaces: `name`, `status`, `speed` (Mbit/s), `mtu`, `mac_address`, addresses and counters. |
| POST | `/api/interface/reset` | Reset interface configuration. |
| GET | `/api/interfaces/<iface_name>/mac` | The MAC address of a port. |
| GET | `/api/interfaces/<iface_name>/rx_engine_advice` | Whether Scapy or DPDK should count on this port, and why. |
| POST | `/api/interfaces/<iface>/admin` | Switch a port on or off: `{"state": "up"}`. Needs admin. |
| POST | `/api/interfaces/<iface>/mtu` | Set the MTU: `{"mtu": 9000}`. Linux keeps it until the server restarts. Needs admin. |

---

## 17. Device Database

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/device/database/info` | Database info and statistics. |
| GET | `/api/device/database/devices` | All devices. Query: `status`. |
| GET | `/api/device/database/devices/<device_id>` | Single device. |
| GET | `/api/device/database/devices/<device_id>/events` | Device events. Query: `limit`. |
| GET | `/api/device/database/devices/<device_id>/statistics` | Device statistics. Query: `hours`. |
| POST | `/api/device/database/backup` | Backup device database. |
| POST | `/api/device/database/restore` | Restore device database. |
| POST | `/api/device/database/cleanup` | Clean up database. |

---

## 18. Pools (BGP / OSPF / DHCP)

- BGP route pools: see [BGP](#9-bgp) section.
- OSPF pools: see [OSPF](#10-ospf) section.
- DHCP pools: see [DHCP](#13-dhcp) section.

---

## 19. DPDK

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/dpdk/status` | DPDK status. |
| GET | `/api/dpdk/interfaces` | DPDK-capable interfaces. |
| POST | `/api/dpdk/bind` | Bind interface to DPDK. |
| POST | `/api/dpdk/unbind` | Unbind interface from DPDK. |
| GET | `/api/dpdk/verify` | Verify DPDK setup. |
| POST | `/api/dpdk/hugepages` | Configure hugepages. |
| GET | `/api/dpdk/cpu-vendor` | CPU vendor info. |
| POST | `/api/dpdk/load_modules` | Load DPDK kernel modules. |
| POST | `/api/dpdk/iommu` | Configure IOMMU. |
| GET | `/api/dpdk/recommend` | How many cores a rate needs. Query: `iface`, `frame_size`, `pps` (line rate without it). |
| GET | `/api/dpdk/accelerators` | Devices for DPDK that are no network cards. |

A stream with `"rx_engine": "dpdk"` starts its receiver by itself. These are for a receiver of your own:

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/admin/dpdk/rx/start` | Start one: `stream_id`, `pci_bdf`, and optionally `src_ip`, `dst_ip`, `dst_port`, `vlan`, `duration_s`, `rx_queues`, `lcores`. |
| POST | `/api/admin/dpdk/rx/stop` | Stop it: `stream_id`. |
| GET | `/api/admin/dpdk/rx/list` | All that run, with their counts. |
| GET | `/api/admin/dpdk/rx/latest/<stream_id>` | The last counts of one. 404 when there is none. |
| POST | `/api/admin/dpdk/rx/probe` | Whether packets arrive at a port: `rx_iface` or `rx_pci_bdf`, `src_ip`, `dst_ip`. |

---

## 20. AI & Assistant

Netgen AI runs on the netgen server. What netgen measures itself (states, loss, what is wrong with a device) needs no language model. For the rest somebody has to answer: Ollama with a language model on this server (in the client: Install → Install Netgen AI…; or `POST /api/admin/install_tool/ollama`), or a cloud AI with the interface of OpenAI, whose key is set with `/api/ai/settings`. Without one, a call that needs it answers 503 with the reason and `"code": "NO_AI"`.

```bash
# Who would answer? {"answers": true, "text": "The AI of this server answers, model llama3.2:latest.", ...}
curl http://<server>:5050/api/ai/status

# A question. It is answered from the devices, streams and ports of this server, and from netgen's guides.
curl -X POST http://<server>:5050/api/ai/chat -H "Content-Type: application/json" \
     -d '{"message": "Why is BGP of leaf-1 down?"}'

# What is wrong with a device, without a language model
curl -X POST http://<server>:5050/api/ai/troubleshoot -H "Content-Type: application/json" \
     -d '{"device_id": "leaf-1", "explain": false}'
```

From requirements to results: a plan, a pytest script, and its run on the server.

```python
from netgen_example import Netgen

netgen = Netgen("http://tgen-1:5050")
plan = netgen.call("POST", "/api/ai/test/plan/generate", {"functional_spec": {
    "title": "After the upgrade",
    "requirements": ["BGP of leaf-1 comes up within 60 seconds",
                     "5000 packets per second with VLAN 20 from ens1f0 to ens1f1 for 10 seconds arrive without loss"]}},
                   timeout=300)
script = netgen.call("POST", "/api/ai/test/plan/generate-pytest", {"test_plan": plan["test_plan"]})["pytest_script"]
result = netgen.call("POST", "/api/ai/pytest/execute-devices", {"pytest_script": script}, timeout=400)
for test in result["tests"]:
    print(test["outcome"], test["name"], test["message"])
```

Fields that every call with a language model takes: `ai_mode_preference` (`local`, `cloud`, or `hybrid`: the cloud AI, and the one of the server when it does not answer), `ollama_model`, `cloud_model`, and `cloud_sees_devices` (only with `true` a cloud AI gets the names, addresses and states of devices and streams). The answer names its `model`, its `source` (`local_llm`, `cloud_api`, or `netgen` when no language model wrote it, then `answered` is `false`) and a `note` when there is something to know. An answer of a language model can be wrong: read it before you use it.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ai/status` | Who would answer: `answers`, `text`, and the models of this server (`local`) and of the cloud AI (`cloud`). `local.runs_on` has what the model runs on: `on` (`gpu`, `cpu`, `both`, or empty when it is not loaded), `gpus`, `text`. |
| GET | `/api/ai/ollama` | Ollama on this server: `state` (`ready`, `no_model`, `stopped`, `starts`, `not_installed`) and `text`, its `models`, which one answers in Netgen AI (`active`), which are `loaded` and for how many seconds (`until`), what the active one works on (`works_on`), and in `hardware` the GPUs with their memory. |
| GET | `/api/ai/ollama/look_up?model=llama3.1:8b` | What a model needs before it is installed, one of ollama.com or, as `hf.co/user/model-GGUF:Q4_K_M`, one of Hugging Face: `size` in bytes, where it `fits` (`gpu`, `both`, `cpu`, `no`), and `problems`. To install it: `POST /api/admin/install_tool/model`. |
| GET | `/api/ai/ollama/look_at?file=/data/x.gguf&model=my-model` | The same for a model of your own, a GGUF file on the server, which gets the name `model`. Also its `architecture`, `parameters` and `quantization`. `file` can be a folder in the format of Hugging Face too (`config.json` and safetensors files), which is converted when it is installed: `whole` is its size, `size` what Ollama will need, `room` where the new file is meanwhile, `converter` whether the converter is on the server. It can be an adapter (LoRA) as well, a folder with `adapter_config.json`: then `base` is the folder of its model on the server, and both are converted together. With `upload=<key>` instead of `file`: one that is being sent; its first piece is enough. |
| GET | `/api/ai/ollama/on_this_server` | The GGUF files and model folders on the disks of the server, for `file` above: `path`, `about`, `whole` and `size`, and the `reason` when one can't be used. `complete` is `false` when there was no time to look everywhere. This can take 15 seconds. |
| POST | `/api/ai/ollama/upload` | Send a GGUF file to the server, in pieces: `{"model": "my-model", "size": <bytes>}`. The answer has its `id` and the size of a `piece` in bytes. |
| POST | `/api/ai/ollama/upload/<key>?at=<byte>` | The next piece, as it is (`application/octet-stream`). The answer says how much is here (`at`): the next piece starts there. `{"cancel": true}` as JSON deletes the file. |
| POST | `/api/ai/ollama/<what>` | With `{"model": "llama3.1:8b"}`. `use`: it answers in Netgen AI from now on. `load`: into the memory, in the background. `unload`: out of it. `delete`: from the disk. |
| POST | `/api/ai/ollama/restart` | Start Ollama, or start it again. |
| GET | `/api/ai/settings` | Whether a key for a cloud AI is set. The key itself is not shown. |
| POST | `/api/ai/settings` | Set the cloud AI: `openai_api_key`, `openai_api_base` (OpenAI, Azure OpenAI, OpenRouter, Groq, or a program on this server). An empty key removes it. |
| POST | `/api/ai/chat` | Ask: `message`, optionally `history`, `devices` (names or ids), `stream`. With `"stream": true` the answer comes in lines of JSON: `{"text": …}` for each piece, then the whole answer with `"done": true`. |
| POST | `/api/ai/troubleshoot` | What is wrong with a device: `device_id` (or its name), `symptoms.description`, `explain` (`false`: no language model). Gives `root_cause`, `solutions`, `confidence`, `more`, `solved_before`. |
| POST | `/api/ai/troubleshoot/unified` | The same for a device, or with `domain` (`code`, `system`, `integration`) and `issue` for another problem. |
| POST | `/api/ai/troubleshoot/code` | The cause of an error in code: `issue`. |
| POST | `/api/ai/troubleshoot/system` | The cause of an error on a Linux server: `issue`. |
| POST | `/api/ai/troubleshoot/integration` | The cause of an error between two programs: `issue`. |
| POST | `/api/ai/train-case` | Keep what solved a problem: `device_id`, `solution`, `root_cause`. It is shown when this device has a problem again. |
| POST | `/api/ai/add-config` | Keep the configuration of a device: `device_id`, `device_name`, `config_text`, `vendor`. |
| POST | `/api/ai/import-ostg-configs` | Keep the configurations of all devices of this server. Says how many. |
| POST | `/api/ai/suggest-config-fix` | What to change in a configuration: `device_id`, `issue`, `current_config`. |
| POST | `/api/ai/device/discover` | The addresses of a network that answer a ping: `subnet`, at most 256 addresses. |
| POST | `/api/ai/device/provision` | Not possible any more: 400, and the text names the calls to use. |
| POST | `/api/ai/device/manage-config` | Not possible: 501, nothing is changed. |
| GET | `/api/ai/device/health/<device_id>` | How a device is: `status`, `healthy`, `state`, `problems`. |
| POST | `/api/ai/device/auto-remediate` | What helps a device: `diagnosis`, `solutions`. It changes nothing (`applied` is `false`). |
| POST | `/api/ai/test/suggest` | The quick checks that make sense for `device_id`. |
| POST | `/api/ai/test/run` | Check a device: `device_id`, `test_ids`. Gives a report. |
| GET | `/api/ai/test/report/<report_id>` | A report, as a page with `?format=html`. |
| GET | `/api/ai/test/reports/<device_id>` | The reports of a device, the newest first. |
| POST | `/api/ai/test/case/create` | A check of your own: `test_id`, `name`, and in `description` a sentence that has to be true, such as "web-upload has no loss". The answer says how it is tested. |
| GET | `/api/ai/test/case/list` | All checks. |
| GET/PUT/DELETE | `/api/ai/test/case/<test_id>` | Read, change or delete one. Those of netgen can only be read. |
| POST | `/api/ai/pytest/generate` | pytest from requirements: `test_requirements`, optionally kept on the server with `save_file`. |
| POST | `/api/ai/pytest/run` | Run a script: `script_content`, or `script_path` of one that is kept. |
| GET | `/api/ai/pytest/scripts` | The scripts that are kept on this server. |
| GET/DELETE | `/api/ai/pytest/script/<script_name>` | Read or delete one. |
| POST | `/api/ai/pytest/generate-device-specific` | Gives the script back as it is: it is the same for all vendors. |
| POST | `/api/ai/pytest/execute-devices` | Run a script on this server: `pytest_script`, `device_ids` (devices of this server, or addresses of switches), and in `test_config` the `timeout` in seconds, `env`, and `device_credentials` for switches. Gives `tests`, `summary`, `output`, and `error` when it could not run. |
| POST | `/api/ai/pytest/execute-device-type` | The same for all devices of a `device_type`. |
| POST | `/api/ai/code/generate` | A script from a description: `prompt`, `language`, `code_type`, `requirements`. netgen checks it: `problems` has what is wrong with it. |
| POST | `/api/ai/code/generate-advanced` | The same. |
| POST | `/api/ai/code/generate-network-script` | A script for the network: `requirements.description`, and `requirements.library`, such as `netmiko`. |
| POST | `/api/ai/code/generate-config` | A configuration for a switch: `vendor`, `requirements`. Check it before you use it. |
| POST | `/api/ai/code/refactor` | Make `code` easier to read. |
| POST | `/api/ai/code/fix` | Correct `code`: with `error_message`. |
| POST | `/api/ai/code/explain` | Explain `code`. |
| POST | `/api/ai/code/optimize` | Make `code` faster. |
| POST | `/api/ai/code/test` | Tests for `code`. |
| POST | `/api/ai/code/documentation` | Documentation for `code`. |
| POST | `/api/ai/code/analyze` | What rules find in Python `code`. No language model. |
| POST | `/api/ai/code/security-scan` | Risky calls in Python `code`. No language model. |
| POST | `/api/ai/code/optimize-suggestions` | Slow parts of Python `code`. No language model. |
| POST | `/api/ai/assistant/suggest` | What is worth doing now, the most urgent first: optionally `context.device_id` or `context.stream_id`. |
| POST | `/api/ai/assistant/contextual-help` | The same in short sentences. |
| POST | `/api/ai/assistant/learn` | Not possible: 501. netgen does not keep what its users do. |
| GET | `/api/ai/assistant/personalize/<user_id>` | Not possible: 501. |
| POST | `/api/ai/analytics/performance` | Loss and rate of the streams of the last 24 hours, optionally of one `device_id`. What nobody measures is `null`. |
| POST | `/api/ai/analytics/traffic` | The streams, the largest first: `filters.device_id`, `filters.protocol`. |
| GET | `/api/ai/analytics/protocol/<protocol>` | On how many devices `bgp`, `ospf`, `isis`, `dhcp` or `vxlan` is up. |
| POST | `/api/ai/analytics/insights` | The problems that netgen sees now. |
| POST | `/api/ai/test/plan/generate` | A test plan: `functional_spec` with `title` and `requirements`, one for each test. Each test case says in `automation` how netgen can test it, or that a person has to look. |
| POST | `/api/ai/test/plan/generate-pytest` | A pytest script for a `test_plan`. `by_hand` counts the tests that need a person. |
| POST | `/api/ai/test/plan/generate-pytest-from-spec` | Straight from a `functional_spec`. No language model. |
| POST | `/api/ai/test/plan/generate-unit` | The same. |
| POST | `/api/ai/test/plan/generate-document` | A plan as Markdown: `test_plan` or `functional_spec`. |
| POST | `/api/ai/test/plan/agent` | A plan from one text: `message`. |
| POST | `/api/ai/test/generate-unit` | Tests for `code`. |
| POST | `/api/ai/test/generate-integration` | Tests for `components` that work together. |
| POST | `/api/ai/test/generate-suite` | Tests for `code`, as one file. |
| POST | `/api/ai/test/coverage` | Which functions of `code` the `tests` name. No test is run. |
| POST | `/api/ai/model/train` | Train a small classifier from the solved cases, at least 10. It has no effect on the answers of Netgen AI. |
| POST | `/api/ai/model/backup` | Keep a copy of the classifier. |
| POST | `/api/ai/model/activate` | Use another version of it. |
| POST | `/api/ai/model/rollback` | The same, for an older version. |
| GET | `/api/ai/model/versions` | Its versions. |

---

## 21. L2 frame generators &amp; multicast

Periodic-frame emitters for the protocols every datacenter / enterprise lab tests. Built on scapy's existing layer definitions so the wire format follows whatever scapy contrib currently ships.

| Method | Path | Description |
|---|---|---|
| POST | `/api/l2/lacp/start` | LACPDU emitter (IEEE 802.1AX) |
| POST | `/api/l2/lldp/start` | LLDP neighbour-discovery advertiser |
| POST | `/api/l2/vrrp/start` | VRRP v2 or v3 master advertisement |
| POST | `/api/l2/igmp/start` | IGMP v2 or v3 membership-report emitter |
| POST | `/api/l2/pim/start`  | PIM Hello (RFC 7761) — adjacency only |
| POST | `/api/l2/bfd/start`  | BFD control packets (RFC 5880) |
| POST | `/api/l2/stop` | Stop one session by ID, or all if no ID given |
| GET  | `/api/l2/sessions` | List all sessions |
| GET  | `/api/l2/peers` | The devices heard on the ports of the server, and which session each belongs to |
| GET  | `/api/l2/stats/<session_id>` | Live counters: frames sent / failed / bytes |

Start bodies (every protocol needs at least `iface`):

```json
// LACP — Slow Protocols multicast at 1s (fast) or 30s (slow) cadence
{ "iface": "eth0", "system_mac": "00:11:22:33:44:01", "key": 1, "fast": true }

// LLDP — Chassis/Port/TTL/SystemName TLVs at 30s default
{ "iface": "eth0", "chassis_id": "netgen-host", "port_id": "eth0",
  "ttl_s": 120, "system_name": "netgen" }

// VRRP v3 IPv4 — sends to 224.0.0.18 at 1s default
{ "iface": "eth0", "version": 3, "vrid": 42, "priority": 200,
  "virtual_ips": ["192.168.1.254"], "src_ip": "10.0.0.1" }

// VRRP v3 IPv6 — sends to ff02::12
{ "iface": "eth0", "version": 3, "family": "ipv6", "vrid": 1,
  "virtual_ips": ["fe80::1"], "src_ip": "fe80::aabb:ccdd:eeff:1" }

// IGMP v2 Report — TTL=1, IP-dst = group, type 0x16
{ "iface": "eth0", "version": 2, "group": "239.1.1.1",
  "src_ip": "10.0.0.10" }

// IGMP v2 Leave — override type byte
{ "iface": "eth0", "version": 2, "group": "239.1.1.1",
  "type_code": 23, "src_ip": "10.0.0.10" }

// PIM Hello — 224.0.0.13, IP-proto 103
{ "iface": "eth0", "hold_time": 105, "dr_priority": 1,
  "generation_id": 2882400001 }
```

Several ports, or several sessions on a port: `ifaces` instead of `iface`, and `count`. `per_port` says what changes from port to port:

| `per_port` | Meaning |
|---|---|
| `same` (default) | The same values on every port. A blank MAC, port ID or address still becomes that of each port. An LACP `system_mac` and a BFD `my_discriminator` always differ. |
| `count` | The numbers go on from port to port: VRID and virtual IPs, IGMP group, PIM generation ID, BFD addresses. LLDP and LACP: as `same`. |
| `bundle` | LACP only: one system and key on all ports, with a port number of its own each, as the members of one LAG. |

```json
// One LAG on two ports
{ "ifaces": ["eth1", "eth2"], "per_port": "bundle", "fast": true }
```

The answer has one entry per port in `results`: `iface`, `session_ids` and `error`. A port that can not start does not stop the others.

`GET /api/l2/peers` starts listening on the network cards of the server (Linux only) and sends nothing. The first call therefore has little to tell; LLDP devices show up within about 30 seconds. `ports` marks the ones that the server itself is reached through as `management`; when the server can't tell, `management_known` is false.

Stats snapshot:

```json
{
  "session_id": "abc-...",
  "protocol": "lacp",
  "iface": "eth0",
  "config": { ... },
  "running": true,
  "counters": {
    "uptime_s": 14.2,
    "frames_sent": 14, "frames_failed": 0,
    "bytes_sent": 1736,
    "last_send_at": 1747044738.4,
    "last_error": null
  }
}
```

`PermissionError` lands in `last_error` and stops the session — scapy's `sendp()` needs `CAP_NET_RAW` (or root) on Linux, and raw sockets are root-only on macOS BSD. Run the server with the capability or as root if you want L2 frames on the wire.

---

## 22. Debug & Utilities

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/debug/mapping` | Get debug mapping. |
| POST | `/api/debug/populate_mapping` | Populate debug mapping. |

---

## 23. Telemetry

netgen reads the switches under test over gNMI and stores the values on one server. Telegraf and Prometheus have to be installed there first: Install → Install Telemetry… in the client, or `POST /api/admin/install_tool/telemetry`.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/telemetry/status` | What is installed and runs, with the switches, servers and destinations. |
| POST | `/api/telemetry/run` | `{"do": "start"}` or `{"do": "stop"}`. Nothing starts by itself. |
| GET | `/api/telemetry/choices` | Which data a switch can be asked for, and how often. |
| GET | `/api/telemetry/neighbors` | What is beside the ports of this server (LLDP), with the usual gNMI port. |
| POST | `/api/telemetry/switches/test` | Ask a switch, and save nothing. Fields as below. With `"progress": "<name>"` the next call tells how far it is. |
| GET | `/api/telemetry/switches/test/<called>` | How far that test is. |
| POST | `/api/telemetry/switches` | Add a switch: `name`, `address`, `port`, `encryption` (`none` or `tls`), `user`, `password`, `data` (list of keys from `choices`), `every` (seconds), `own_paths`, `started`. |
| PUT | `/api/telemetry/switches/<switch_id>` | Change it. Only what is in the request changes: `{"started": true}` starts it. |
| DELETE | `/api/telemetry/switches/<switch_id>` | Remove it. |
| GET | `/api/telemetry/switches/<switch_id>/values` | All values now. A counter has its `rate` per second, too. |
| GET | `/api/telemetry/switches/<switch_id>/history` | Values over time. Query: `minutes`, `names` (with commas), `where` (JSON, for example `{"port": "et-0/0/1"}`), `points`. |
| PUT | `/api/telemetry/found` | Hide or correct devices that LLDP found: `found`. |
| PUT | `/api/telemetry/servers` | The other netgen servers whose numbers are stored here: `servers`, each with `name`, `address`, `token` and `started`. |
| GET | `/api/telemetry/metrics_token` | On such a server: the token that reads its `/metrics` and nothing else. |
| POST | `/api/telemetry/destinations` | Send everything to a telemetry server of yours too (Prometheus remote write): `name`, `address`, `login` (`none`, `password` or `token`), `user`, `secret`, `started`. |
| POST | `/api/telemetry/destinations/test` | Try one, and save nothing. |
| PUT | `/api/telemetry/destinations/<one_id>` | Change it. |
| DELETE | `/api/telemetry/destinations/<one_id>` | Remove it. |
| GET | `/api/telemetry/tests` | The streams of this server in the last 24 hours, and what is beside its ports. |
| POST | `/api/telemetry/report` | Where packets of a test were lost: `streams`, `from` and `to`. The client makes it from `/api/telemetry/tests` of both servers. |
| POST | `/api/telemetry/switches/<switch_id>/check` | Is what this switch reported of a test right? The body is that of `/api/telemetry/report`, with `title`. Each of the `rows` has what was `expected`, what was `reported`, the `result` and its `level` (`ok`, `bad`, or `warn` when it can't be judged). Kept when the caller is an operator. |
| GET | `/api/telemetry/switches/<switch_id>/check` | The last 20 results with the software of the switch, how fast it was, and the BGP neighbours that it has now. |
| GET | `/api/telemetry/sessions` | The BGP sessions of the running devices of this server: `device`, `device_id`, `own` addresses, `neighbor`, `up`. |
| POST | `/api/telemetry/sessions/break` | Take one of them down for some `seconds` (1 to 60): `device_id`, `neighbor`. It comes back by itself. Answers after that, with the time when it went down. Needs operator. |
| POST | `/api/telemetry/switches/<switch_id>/watches` | Listen for up to 3 minutes to what the switch says of the BGP `neighbor`. Answers at once with the id `watch`. Needs operator. |
| GET | `/api/telemetry/watches/<called>` | What it said, and when: `events`. |
| POST | `/api/telemetry/watches/<called>/result` | How fast it reported that the session went down, and whether within the `limit`: `from`, `to` (between which times it went down), `exact`. It is kept for the next check. Needs operator. |
| DELETE | `/api/telemetry/watches/<called>` | End it. Needs operator. |
| GET | `/api/telemetry/clock` | The time of this server, to compare the clocks of two. |
| GET | `/api/telemetry/login` | User, password and port for Grafana and other clients of the database. Needs operator. |
| POST | `/api/telemetry/login/new` | Make a new password. Needs admin. |
| POST | `/api/telemetry/storage` | How long and how much is kept: `days`, `gb`. Needs admin. |
| POST | `/api/telemetry/delete_data` | Delete all stored values. Needs admin. |
| GET | `/api/telemetry/files` | The programs that the client has brought to a server without internet. |
| PUT | `/api/telemetry/files/<name>` | Bring one, as the body. Needs admin. |
| GET | `/metrics` | netgen's own numbers in the format of Prometheus. |

```python
from netgen_example import Netgen
netgen = Netgen("http://tgen-1:5050")
for switch in netgen.call("GET", "/api/telemetry/status")["switches"]:
    values = netgen.call("GET", "/api/telemetry/switches/%s/values" % switch["id"])["values"]
    for row in values:
        if row["name"] == "switch_port_up":
            print(switch["name"], row["labels"].get("port"), "up" if row["value"] else "down")
```

---

## 24. RFC 2544 & latency

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/rfc2544/start` | Search the highest rate without loss for each packet size. One test at a time. |
| GET | `/api/rfc2544/progress` | How far it is, and the results so far. `/api/rfc2544/status` is the same. |
| POST | `/api/rfc2544/stop` | End it. |
| GET | `/api/latency/stats` | One-way latency on a port: `min_us`, `avg_us`, `p50_us`, `p95_us`, `p99_us`, `max_us`. Query: `iface`, `udp_port`. The stream needs DPDK and `"enable_timestamps": true`. The first call starts the measuring. |
| POST | `/api/latency/stop` | End the measuring: `iface`, or all without it. |

**Start:** `tx_iface`, `rx_iface`, `mac_src`, `mac_dst`, `ip_src` and `ip_dst` are needed. Optional: `frame_sizes` (list), `duration_per_step` (10 seconds), `target_loss_pct` (0), `resolution_pps` (100,000), `dpdk_enable` (true), `dpdk_tx_cores`, `capture_latency`, and `rx_elsewhere` for a port of another server, as with a stream. When nothing answers at `ip_dst`, the answer is 409 with `"warning": "destination_unreachable"`; `"confirm_unreachable": true` starts it anyway.

---

## 25. RDMA

The tests are those of perftest (`ib_write_bw` and others). Start the server side first, then the client side with its address and port.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/rdma/devices` | The RDMA cards with the state of their ports. |
| GET | `/api/rdma/host_info` | Processors, memory and where each card is attached. |
| GET | `/api/rdma/probe` | Whether a card is ready for a test. Query: `device`, `port`. |
| GET | `/api/rdma/perftest/installed` | Which test programs are there. |
| POST | `/api/rdma/perftest/start` | Start one side: `role` (`server` or `client`), `test` (`write_bw`, `read_bw`, `send_bw`, `write_lat`, `read_lat`, `send_lat`, `atomic_bw`, `atomic_lat`), `device`, `ib_port`, `gid_index`; the client side also `peer_addr`, `listen_port` and `handshake_id` from the answer of the server side. |
| POST | `/api/rdma/perftest/stop` | Stop one: `job_id`. |
| GET | `/api/rdma/perftest/jobs` | All tests, also those that ended a short time ago. |
| GET | `/api/rdma/perftest/job/<job_id>` | One test with its result. |
| GET | `/api/rdma/handshakes` | Which two sides belong together. |
| GET, DELETE | `/api/rdma/handshakes/<handshake_id>` | One pair. DELETE forgets it and does not stop the tests. |
| POST | `/api/rdma/test_ifaces/validate` | Check addresses for a test, and change nothing: `ifaces`, a list of `iface` and `cidr`. |
| POST | `/api/rdma/test_ifaces/configure` | Set them until they are cleaned up. The answer has a `state_id`. |
| POST | `/api/rdma/test_ifaces/cleanup` | Take them away: `state_id`, or all without it. |
| GET | `/api/rdma/test_ifaces/orphans` | Test addresses that are still there. |

---

## 26. EVPN routes in bulk

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/evpn/type2/inject` | Many MAC addresses on a VXLAN port, which FRR advertises as Type-2: `iface`, `base_mac`, `count`, and optionally `base_ip`, `remote_vtep_ip`, `l3_iface`. |
| GET | `/api/evpn/type2/list` | What is there now. |
| POST | `/api/evpn/type2/clear` | Take them away: `inject_id`. |
| POST | `/api/evpn/type5/inject` | Many prefixes as routes, which FRR advertises as Type-5: `dev`, `base_prefix`, `prefix_len`, `count`, and optionally `gateway`, `vrf_table`. |
| POST | `/api/evpn/type5/clear` | Take them away: `inject_id`. |

---

## 27. Server administration

This is what the admin console (`/admin`) uses. The calls that change something need the **admin** role.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/admin` | The admin console. |
| GET | `/api/admin/health` | The state of the server and its parts. |
| GET | `/api/admin/actions` | The last changes to this server. Query: `limit`. |
| GET | `/api/admin/journal` | The end of the server's log. Query: `lines`, `level`, `since_hours`. |
| GET | `/api/admin/report.html` | A report of the state as a page. |
| GET | `/api/admin/diag_bundle` | Logs and state as a `.tar.gz`, for support. |
| GET | `/api/admin/disks/largest` | The largest folders and files of the disk that was looked at last: `path`, `running`, `folders` with `path`, `size_mb` and a `note` when it is known what it is. |
| POST | `/api/admin/disks/largest` | `{"path": "/"}`: look for the largest folders of the disk that is mounted there. Answers at once, changes nothing. `{"stop": true}` ends it. All disks are in `disk.mounts` of `/api/admin/health`. Role: operator. |
| GET | `/api/admin/disks/growth` | Whether the main disk can get bigger: `can` and `why` not, `unused_mb` that belongs to it already, and the other `drives`, each with a `why` when it can't be added. Changes nothing. |
| POST | `/api/admin/disks/grow` | Make the main disk bigger, which can't be undone. `{}`: with the unused space, or `size_mb` of it. `{"drive": "<id>", "confirm": "sdb"}`: with this empty drive, `id` from `growth` and `confirm` its name. Answers at once. |
| GET | `/api/admin/disks/grow` | How far that is, and how it ended: `running`, `error`, `before_mb`, and `after_mb`, its size now. It goes on when netgen restarts. |
| GET | `/api/admin/deps` | The programs that netgen needs, and which are there. |
| POST | `/api/admin/deps/install` | Install one: `name`. |
| GET | `/api/admin/install_checks/<kind>` | Whether something can be installed here (`dpdk`, `rdma`, `docker`, `ollama`, `telemetry`). Changes nothing. |
| POST | `/api/admin/install_dpdk` | Install DPDK. Answers at once. |
| GET | `/api/admin/install_dpdk/log` | How far that is. Query: `offset`. |
| POST | `/api/admin/install_rdma` | Install the RDMA tools. Answers at once. |
| GET | `/api/admin/install_rdma/log` | How far that is. |
| POST | `/api/admin/install_tool/<kind>` | Install `docker`, `ollama`, `model` (the language model for Ollama) or `telemetry`. Answers at once. After `ollama` the server gets the model by itself, and other installs do not wait for it. For `model`, `{"model": "llama3.1:8b", "use": true}` gets another one of ollama.com, and with `use` it answers in Netgen AI when it is there. One of your own: `{"model": "my-model", "file": "/data/x.gguf"}` for a GGUF file on the server, or `"upload": "<id>"` for one that was sent. For `ollama`, `{"again": true}` replaces an Ollama that is here by the newest one, with its files for the GPU; the models stay. |
| GET | `/api/admin/install_tool/<kind>/log` | How far that is, and how it ended: `running`, `return_code`, `log`, and in `then` what the server installs next by itself. `cancelled` is true when somebody cancelled it. For `model`, `model` is its name, and after a cancel `model_here` says whether it had come by then (null: Ollama does not answer). |
| POST | `/api/admin/install/<kind>/cancel` | Cancel a running install: `dpdk`, `rdma`, `docker`, `ollama`, `model` or `telemetry`. Answers at once. A download or a build ends right away; packages that are being set up, and files that take the place of others, are finished first (`cancelling` and `cancel_text` in the log answer). What is there by then stays, and the next install goes on with it. 409 with `"code": "NOT_RUNNING"` when none runs. |
| POST | `/api/admin/upgrade_wheel` | Upgrade netgen: the wheel as the form field `wheel`. The server restarts. |
| GET | `/api/admin/upgrade_wheel/log` | How far the upgrade is. |
| POST | `/api/system/restart_service` | Restart netgen. A script is not asked first: running streams end and do not start again. |
| POST | `/api/system/reboot` | Restart the whole server. With `"ask": true` the answer is 409 instead while streams, devices or an install run, and `"force": true` goes on. |
| GET | `/api/admin/containers` | The FRR containers. |
| POST | `/api/admin/containers/remove` | Remove some: `names`. |
| GET | `/api/admin/lldp_raw` | The LLDP neighbors of the server. |
| GET | `/api/admin/interface_ips` | The addresses of every port. |
| POST | `/api/admin/interface_ip` | Add or remove one until the next restart: `action` (`add` or `remove`), `iface`, `address`, `prefix_len`. |
| GET | `/api/admin/iface/<iface>/details` | What `ethtool` says about a port. |
| GET | `/api/admin/iface/<iface>/counters` | Its counters now. |
| GET | `/api/admin/iface/<iface>/sysfs` | What Linux knows about it. |
| POST | `/api/admin/iface/<iface>/up` | Switch a port on. |
| POST | `/api/admin/iface/<iface>/down` | Switch it off. The answer is 409 while streams use it, and for the management card. `"force": true` goes on; the management card also needs its name in `"confirm"`. |
| POST | `/api/admin/iface/<iface>/reset` | Off and on again. |
| POST | `/api/admin/iface/<iface>/flash` | Blink its light: `seconds`. |
| GET, POST | `/api/admin/bind_history` | The names that cards had before DPDK got them. |
| GET | `/api/admin/caches` | What the server keeps in memory about its ports. |
| POST | `/api/admin/caches/flush` | Forget it, and read everything again. |

---

## General Notes

- **Authentication:** When `NETGEN_AUTH_TOKEN` is set in the server's environment, every endpoint except `/api/health` requires `Authorization: Bearer <token>`. The GUI client and `netgen-cli` auto-inject the header when the same env var is set client-side. See the [Authentication](#authentication) section near the top of this doc for details. For deployments behind a reverse proxy or VPN, use that in addition.
- **Errors:** On failure, endpoints typically return JSON like `{"error": "message"}` with HTTP 4xx/5xx.
- **Logs:** Server logs are written by the server process; use `journalctl -u ostg-server` / `journalctl -u netgen-server` (or equivalent) for debugging.

For more examples, see Help → API Guide… in the client.
