"""What came out of perftest jobs, for the RDMA windows and their report.

Plain functions on the answers of the server: why a job failed, the values of
one worker, the total of a run, the settings that were really used, and the
GIDs of a card. No Qt and no network here.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# Name in a row of the report -> name in the job of the server.
VALUES = {
    "bw_gbps": "final_bw_avg_gbps",
    "msgrate_mpps": "final_msg_rate_mpps",
    "lat_avg_us": "final_lat_avg_us",
    "lat_min_us": "final_lat_min_us",
    "lat_max_us": "final_lat_max_us",
    "lat_p99_us": "final_lat_p99_us",
    "iters": "final_iterations",
}

Row = Dict[str, Any]


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ─────────────────────────────────── one worker

_RC_PREFIX = re.compile(r"^\s*perftest exited rc=-?\d+:?\s*")
_REAL_ERROR = re.compile(
    r"\b(error|fail\w*|couldn't|could not|cannot|can't|unable|refused|denied|"
    r"invalid|no such|not found|timed? ?out|closed|reset|in use|unavailable|"
    r"unsupported|not supported|state is down)\b", re.IGNORECASE)
# What perftest prints in every run: rulers, "* Waiting for client ... *" (the
# server can cut off its start), "Send BW Test", and the table.
_USUAL = re.compile(r"[-*\s]*|.*\*|.*\b(BW|Latency) Test|#bytes\b.*|[\d.\s]+")


def why_failed(job: Dict[str, Any]) -> str:
    """The first real error line of a job that ended badly."""
    if job.get("stopped"):
        return "The test was stopped on the server"
    rc = job.get("returncode")
    text = str(job.get("reason") or job.get("error") or "")
    lines = [line.strip() for line in _RC_PREFIX.sub("", text).splitlines()]
    lines = [line for line in lines if not _USUAL.fullmatch(line)]
    line = next((x for x in lines if _REAL_ERROR.search(x)), "")
    killed = is_number(rc) and rc < 0
    if "with no diagnostic" in text:
        line = ""
    elif not line and lines and not (killed and _RC_PREFIX.match(text)):
        line = lines[0]     # without that start it is netgen's own reason
    if not line:
        if killed:
            return f"perftest was ended on the server (signal {-rc})"
        return "perftest ended without a reason" + (
            f" (rc={rc})" if is_number(rc) else "")
    return line if len(line) <= 300 else line[:299] + "…"


def worker_row(server: Optional[Dict[str, Any]], client: Optional[Dict[str, Any]],
               *, problem: str = "", side: str = "",
               ended_by_us: Iterable[str] = ()) -> Row:
    """The values of one worker, or why it has none. ``problem`` is for a half
    that did not start. A half that the window itself stopped is no reason."""
    row: Row = {"state": "done", **{name: None for name in VALUES}}
    if problem:
        return {**row, "state": "not started", "error": problem, "side": side}
    ended_by_us = set(ended_by_us)
    bad = [(half, job) for half, job in (("server", server), ("client", client))
           if job and half not in ended_by_us and job.get("returncode") not in (0, None)]
    # Both fail when one does. The one that ended first says why.
    bad.sort(key=lambda x: x[1].get("finished_at") or 0)
    if bad:
        half, job = bad[0]
        return {**row, "state": "stopped" if job.get("stopped") else
                f"failed (rc={job.get('returncode')})",
                "error": why_failed(job), "side": half}
    client = client or {}
    values = {name: client.get(field) for name, field in VALUES.items()}
    if not (is_number(values["bw_gbps"]) or is_number(values["lat_avg_us"])):
        lost = next((job for job in (client, server or {})
                     if job.get("error") or job.get("reason")), None)
        return {**row, "state": "no result", "side": "",
                "error": why_failed(lost) if lost else "perftest gave no result"}
    row.update(values)
    if client.get("final_lat_sweep"):
        row["lat_sweep"] = client["final_lat_sweep"]
    return row


def has_value(row: Row) -> bool:
    return is_number(row.get("bw_gbps")) or is_number(row.get("lat_avg_us"))


def _column(rows: Sequence[Row], name: str) -> List[float]:
    return [float(r[name]) for r in rows if is_number(r.get(name))]


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def add_up(rows: Sequence[Row]) -> Row:
    """One row for workers that ran at the same time: bandwidth is added up,
    latency is averaged, and the p99 is the worst one."""
    if len(rows) == 1:
        return dict(rows[0])
    good = [r for r in rows if has_value(r)]
    bad = [r for r in rows if r.get("error")]
    total: Row = {name: None for name in VALUES}
    for name, how in (("bw_gbps", sum), ("msgrate_mpps", sum), ("iters", sum),
                      ("lat_avg_us", _mean), ("lat_min_us", min),
                      ("lat_max_us", max), ("lat_p99_us", max)):
        values = _column(good, name)
        if values:
            total[name] = how(values)
    if total["iters"] is not None:
        total["iters"] = int(total["iters"])
    total["state"] = "done"
    if bad:
        total["state"] = (f"{len(good)} of {len(rows)} workers" if good
                          else bad[0].get("state") or "failed")
        total["error"], total["side"] = bad[0]["error"], bad[0].get("side", "")
    return total


# ─────────────────────────────────── a whole run


def summarize(iterations: Sequence[Sequence[Row]], unit: str) -> Optional[Dict[str, Any]]:
    """The total of a run. Each iteration has one row per part ("workers" or
    "pairs"). The parts ran at the same time, so their bandwidth is added up;
    iterations are averaged. An iteration where a part has no value would pull
    the average down, so only the fullest ones count."""
    parts = max((len(rows) for rows in iterations), default=0)
    good = [[r for r in rows if has_value(r)] for rows in iterations]
    most = max((len(rows) for rows in good), default=0)
    if not most:
        return None
    # A latency is no sum: there every value counts.
    whole = [rows for rows in good
             if len(rows) == most or (rows and _column(rows, "lat_avg_us"))]
    rows = [r for group in whole for r in group]
    several = len(iterations) > 1
    out: Dict[str, Any] = {
        "samples": len(whole) if several and parts == 1 else most,
        f"{unit}_attempted": parts,
        "parts": most,
        "iterations": len(whole),
        "iterations_attempted": len(iterations),
        "aggregation_mode": ("avg_iterations" if several and parts == 1
                             else f"sum_{unit}"),
        "iters_sum": int(sum(_column(rows, "iters"))) or None,
    }
    if _column(rows, "lat_avg_us"):
        out["lat_avg_us"] = _mean(_column(rows, "lat_avg_us"))
        out["lat_min_us"] = min(_column(rows, "lat_min_us") or _column(rows, "lat_avg_us"))
        out["lat_max_us"] = max(_column(rows, "lat_max_us") or _column(rows, "lat_avg_us"))
        out["lat_p99_us"] = max(_column(rows, "lat_p99_us"), default=None)
        return out
    for name, key in (("bw_gbps", "bw_{}_gbps"), ("msgrate_mpps", "msgrate_{}_mpps")):
        totals = [sum(_column(group, name)) for group in whole if _column(group, name)]
        spread = totals if several else _column(rows, name)
        out[key.format("avg")] = _mean(totals)
        out[key.format("min")] = min(spread, default=None)
        out[key.format("max")] = max(spread, default=None)
    return out


def _count(n: int, of: Any, unit: str) -> str:
    if isinstance(of, int) and n < of:
        return f"{n} of {of} {unit}"
    return f"{n} {unit if n != 1 else unit[:-1]}"


def summary_label(summary: Dict[str, Any]) -> str:
    """What the number of a run is, for the bar of the window and the report:
    'total across 2 pairs, average across 3 iterations'."""
    mode = summary.get("aggregation_mode") or "avg_iterations"
    lat = is_number(summary.get("lat_avg_us"))
    unit = "pairs" if mode == "sum_pairs" else "workers"
    of = summary.get(f"{unit}_attempted")
    if "iterations_attempted" not in summary:      # an entry without iterations
        n = int(summary.get("samples") or 0)
        if mode in ("sum_workers", "sum_pairs") and not lat:
            return f"total across {_count(n, of, unit)}"
        if isinstance(of, int) and n < of:
            return (f"average across {_count(n, of, unit)}" if n > 1
                    else f"{_count(n, of, unit)} reported")
        return f"average across {n} samples" if n > 1 else "final"
    said = []
    if mode != "avg_iterations":
        how = "average" if lat else "total"
        said.append(f"{how} across {_count(summary['parts'], of, unit)}")
    if summary["iterations_attempted"] > 1:
        said.append("average across " + _count(
            summary["iterations"], summary["iterations_attempted"], "iterations"))
    return ", ".join(said)


def outcome(iterations: Sequence[Sequence[Row]], unit: str,
            stopped_after: Optional[Tuple[int, int]] = None) -> Dict[str, str]:
    """{"state", "error"} of a run: done, failed, partly failed or stopped.
    ``stopped_after`` is (iterations that ended, iterations asked for)."""
    rows = [r for group in iterations for r in group]
    bad = [r for r in rows if r.get("error")]
    if stopped_after is not None:
        n, of = stopped_after
        return {"state": "stopped", "error":
                f"Stopped after {n} of {of} iterations" if of > 1 and n else
                "Stopped before it was done"}
    if not bad:
        return {"state": "done", "error": ""}
    first = bad[0]
    side = f" ({first['side']} side)" if first.get("side") else ""
    if len(rows) == 1:
        return {"state": "failed", "error": f"Failed{side}: {first['error']}"}
    parts = max(len(group) for group in iterations)
    what = (unit if len(iterations) == 1 else "iterations" if parts == 1
            else f"{unit[:-1]} tests")
    where = (first.get("name") or first.get("label") or "First reason") + side
    return {"state": "partly failed" if any(has_value(r) for r in rows) else "failed",
            "error": f"{len(bad)} of {len(rows)} {what} failed. {where}: {first['error']}"}


# ─────────────────────────────────── settings


def mtu_used(asked: Any, used: Any) -> str:
    """The MTU that perftest ran with, for the bar and the report. It takes a
    smaller one than asked for when the port has a smaller one."""
    wanted = re.match(r"\d+", str(asked or ""))
    if wanted and int(wanted.group()) != used:
        return f"{used} B (asked for {wanted.group()} B, the port has less)"
    return f"{used} B"


def settings_used(params: Dict[str, Any], cmd: Any, mtu: Any = None) -> Dict[str, Any]:
    """The settings of a run as perftest got them. The server leaves some out:
    a latency test has no duration and one QP. ``cmd`` is the command that the
    server says it ran; without one the settings stay as asked. ``mtu`` is the
    MTU in bytes that perftest says it used."""
    params = dict(params)
    if is_number(mtu) and mtu > 0:
        params["mtu"] = mtu_used(params.get("mtu"), int(mtu))
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return params
    cmd = [str(x) for x in cmd]
    # The command can sit behind taskset or numactl, which have options too.
    start = next((i for i, x in enumerate(cmd) if "ib_" in x.rsplit("/", 1)[-1]), None)
    if start is None:
        return params
    cmd = cmd[start:]

    def number(flag: str) -> Optional[int]:
        try:
            return int(cmd[cmd.index(flag) + 1])
        except (ValueError, IndexError):
            return None
    sweep = "-a" in cmd
    if "duration_s" in params:
        params["duration_s"] = number("-D")
        if params["duration_s"] is None:
            del params["duration_s"]
            if not sweep and number("-n"):
                params["ops"] = number("-n")
    elif "ops" in params:
        params["ops"] = number("-n") or params["ops"]
    if "qp_count" in params:
        params["qp_count"] = number("-q") or 1
    if "msg_size" in params and sweep:
        del params["msg_size"]
    for name, flag in (("bidirectional", "-b"), ("cpu_util", "--cpu_util")):
        if name in params:
            params[name] = flag in cmd
    return params


# ─────────────────────────────────── addresses and GIDs


def network(cidr: str) -> str:
    """The IPv4 network of an address, "" for others."""
    try:
        return str(ipaddress.IPv4Interface(str(cidr)).network)
    except ValueError:
        return ""


def gid_address(gid: str) -> str:
    """The address in a GID: 0000:…:ffff:0a01:0203 is 10.1.2.3."""
    try:
        address = ipaddress.IPv6Address(str(gid).strip())
    except ValueError:
        return str(gid)
    return str(address.ipv4_mapped or address)


def gid_rows(gids: Any) -> List[Tuple[Optional[int], str, str]]:
    """(index, "RoCE v2", address) of each GID in an answer of the server. The
    index is None when the server does not tell it: a list of plain texts
    leaves the empty places out, so the position in it is not the index."""
    rows: List[Tuple[Optional[int], str, str]] = []
    for gid in gids or []:
        if not isinstance(gid, dict):
            rows.append((None, "", gid_address(gid)))
            continue
        try:
            index: Optional[int] = int(gid.get("index"))
        except (TypeError, ValueError):
            index = None
        kind = str(gid.get("type") or "")
        kind = "RoCE v2" if "v2" in kind.lower() else (
            "RoCE v1" if "v1" in kind.lower() else kind)
        rows.append((index, kind, gid_address(gid.get("address") or gid.get("gid") or "")))
    return rows


def gid_text(row: Tuple[Optional[int], str, str]) -> str:
    index, kind, address = row
    return " · ".join(filter(None, ("" if index is None else str(index), kind, address)))


def best_gid(rows: Sequence[Tuple[Optional[int], str, str]],
             addresses: Sequence[str] = (), wanted: str = "") -> Optional[int]:
    """The GID index for a test: the RoCE v2 entry of ``wanted``, else of an
    IPv4 address of the card (``addresses``), else of any IPv4 address, else
    of an IPv6 address. A card without RoCE v2 gets its first entry."""
    own = {str(a).split("/")[0] for a in addresses}

    def rank(row: Tuple[Optional[int], str, str]) -> int:
        address = row[2]
        if address == wanted:
            return 0
        if ":" not in address:
            return 1 if address in own else 2
        return 4 if address.startswith("fe80") else 3
    known = [r for r in rows if r[0] is not None]
    v2 = [r for r in known if r[1] == "RoCE v2"]
    if v2:
        return min(v2, key=lambda r: (rank(r), r[0]))[0]
    return known[0][0] if known else None


def gid_of(rows: Sequence[Tuple[Optional[int], str, str]], address: str) -> Optional[int]:
    """The index of the RoCE v2 entry with just this address."""
    return next((r[0] for r in rows if r[0] is not None and r[1] == "RoCE v2"
                 and r[2] == address), None)
