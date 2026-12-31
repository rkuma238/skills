#!/usr/bin/env python3
"""Serve this host's sar history as JSON over HTTP.

Runs on every monitored host. Needs only Python 3.8+ and sysstat (`sadf`).

  GET /healthz                                          -> {"ok": true}
  GET /v1/samples?metric=<name>&from=<epoch>&to=<epoch> -> samples and warnings

Metric names are the keys of METRICS below.
"""
import argparse
import gzip
import hmac
import json
import math
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ONE_AT_A_TIME = threading.Lock()  # never more than one sadf, however many ask
SA_DIRS = ("/var/log/sysstat", "/var/log/sa")  # Debian/Ubuntu, RHEL/SUSE
SA_FILE = re.compile(r"^sa(\d{2}|\d{8})$")
SA_COMPRESSED = re.compile(r"^sa(\d{2}|\d{8})\.(xz|gz|bz2|zst)$")


def _num(row, *keys):
    """First of the keys that sadf reported, or None (names vary by version)."""
    return next((row[k] for k in keys if row.get(k) is not None), None)


def _sum(row, *keys):
    return round(sum(row.get(k) or 0 for k in keys), 2)


def _cpu(stat, ncpu):
    for c in stat.get("cpu-load", []):
        busy = max(0, round(100 - c["idle"] - c["iowait"], 2))
        yield c["cpu"], [busy, _sum(c, "usr", "user", "nice", "guest", "gnice"),
                         _sum(c, "sys", "system", "irq", "soft"), c["iowait"], c["steal"]]


def _load(stat, ncpu):
    q = stat.get("queue")
    if q:
        yield "all CPUs", [round(100 * q["ldavg-1"] / ncpu, 2), q["ldavg-1"], q["ldavg-5"],
                           q["ldavg-15"], q["runq-sz"], q.get("blocked")]


def _memory(stat, ncpu):
    m = stat.get("memory")
    if not m:
        return
    used = _num(m, "memused-percent")
    if used is not None:
        if used and m.get("avail") is not None:
            # Older sar counts page cache as used; "available" does not.
            total = m["memused"] * 100 / used
            used = round(min(100, max(0, 100 - 100 * m["avail"] / total)), 2)
        yield "RAM", [used, _num(m, "commit-percent"), m.get("cached"), m.get("dirty")]
    if m.get("swpused", 0) + m.get("swpfree", 0):
        yield "swap", [m["swpused-percent"], None, m.get("swpcad"), None]


def _disk(stat, ncpu):
    for d in stat.get("disk", []):
        yield d["disk-device"], [d["util-percent"], d["await"], _num(d, "rkB"), _num(d, "wkB"),
                                 _num(d, "aqu-sz", "avgqu-sz"), d["tps"]]


def _filesystem(stat, ncpu):
    for f in stat.get("filesystems", []):
        # %ufsused is what df shows: space that ordinary users cannot write to.
        yield _num(f, "mountpoint", "filesystem"), [_num(f, "%ufsused", "%fsused"), f["%Iused"]]


def _network(stat, ncpu):
    """Raw rates; the collector turns them into percentages once it knows the speed."""
    net = stat.get("network") or {}
    drops = {e["iface"]: _sum(e, "rxdrop", "txdrop", "rxfifo", "txfifo")
             for e in net.get("net-edev", [])}
    for d in net.get("net-dev", []):
        yield d["iface"], [d.get("ifutil-percent"), d["rxkB"], d["txkB"], drops.get(d["iface"], 0)]


def _pressure(stat, ncpu):
    psi = stat.get("psi") or {}
    for key, name in (("psi-cpu", "CPU"), ("psi-io", "I/O"), ("psi-mem", "memory")):
        if key in psi:
            yield name, [psi[key]["some_avg"], psi[key].get("full_avg"), psi[key]["some_avg10"]]


def _paging(stat, ncpu):
    p, s = stat.get("paging"), stat.get("swap-pages") or {}
    if p:
        yield "all", [p["majflt"], _sum(p, "pgscank", "pgscand"), s.get("pswpin"),
                      s.get("pswpout"), p["pgpgin"], p["pgpgout"]]


def _tasks(stat, ncpu):
    t = stat.get("process-and-context-switch")
    if t:
        yield "all", [t["cswch"], t["proc"]]


def _tcp(stat, ncpu):
    net = stat.get("network") or {}
    t, e = net.get("net-tcp"), net.get("net-etcp") or {}
    if t:
        yield "all", [e.get("retrans"), e.get("estres"), t["iseg"], t["oseg"],
                      t["active"], t["passive"]]


def _sockets(stat, ncpu):
    s = (stat.get("network") or {}).get("net-sock")
    if s:
        yield "all", [s["totsck"], s["tcpsck"], s["tcp-tw"], s["udpsck"]]


def _metric(title, about, flags, parse, items, fields, limit=None, parts=(), extra=None,
            start=0, exclude="^$"):
    """fields[0] is the headline value, compared with limit (None: nothing to exceed).

    parts are the fields that make up the headline, extra is a field worth showing next
    to an event, start is the first field worth graphing.
    """
    return {"title": title, "about": about, "flags": flags.split(), "parse": parse,
            "item": items[0], "items": items[1], "fields": fields, "limit": limit,
            "parts": list(parts), "extra": extra, "start": start, "exclude": exclude}


METRICS = {
    "cpu": _metric(
        "CPU", "busy time, all CPUs and each core", "-u ALL -P ALL", _cpu, ("CPU", "CPUs"),
        [("BUSY", "%"), ("USER", "%"), ("SYSTEM", "%"), ("IOWAIT", "%"), ("STEAL", "%")],
        limit=80, parts=(1, 2, 4), extra=3),
    "load": _metric(
        "Load average", "1-minute load as a share of the CPU count", "-q", _load,
        ("system", "systems"),
        [("LOAD", "%"), ("LOAD 1M", ""), ("LOAD 5M", ""), ("LOAD 15M", ""),
         ("RUNQ", ""), ("BLOCKED", "")], limit=100, extra=5),
    "memory": _metric(
        "Memory and swap", "RAM not available to programs, and swap in use", "-r ALL -S",
        _memory, ("memory", "memory areas"),
        [("USED", "%"), ("COMMIT", "%"), ("CACHED", "kB"), ("DIRTY", "kB")],
        limit=90, extra=1),
    "disk": _metric(
        "Disk I/O", "time each disk was busy, latency, throughput", "-d -p", _disk,
        ("disk", "disks"),
        [("BUSY", "%"), ("AWAIT", "ms"), ("READ", "kB/s"), ("WRITE", "kB/s"),
         ("QUEUE", ""), ("IOPS", "/s")],
        limit=80, parts=(2, 3), extra=1, exclude=r"^(loop|ram|zram|sr|fd)\d+$"),
    "filesystem": _metric(
        "Filesystem space", "space and inodes used on each mount", "-F MOUNT", _filesystem,
        ("mount", "mounts"), [("USED", "%"), ("INODES", "%")], limit=90, extra=1,
        exclude=r"^/(snap|run|var/lib/(docker|containers|kubelet))/"),
    "network": _metric(
        "Network", "use of each link's speed, throughput, drops", "-n DEV,EDEV", _network,
        ("interface", "interfaces"),
        [("USED", "%"), ("RX", "%"), ("TX", "%"), ("RX RATE", "Mbit/s"),
         ("TX RATE", "Mbit/s"), ("DROPS", "/s")],
        limit=80, parts=(1, 2), extra=5, start=1,
        exclude=r"^(lo|ifb\d+|veth.*|docker\d+|br-.*|virbr.*|cni.*|cali.*|flannel.*)$"),
    "pressure": _metric(
        "Pressure stalls", "time tasks waited for CPU, I/O or memory", "-q PSI", _pressure,
        ("resource", "resources"),
        [("SOME WAIT", "%"), ("ALL WAIT", "%"), ("SOME 10S", "%")], limit=20, extra=1),
    "paging": _metric(
        "Paging and swapping", "major faults, page scans, swap traffic", "-B -W", _paging,
        ("system", "systems"),
        [("MAJFLT", "/s"), ("SCANNED", "/s"), ("SWAP IN", "/s"), ("SWAP OUT", "/s"),
         ("PAGE IN", "kB/s"), ("PAGE OUT", "kB/s")]),
    "tcp": _metric(
        "TCP", "retransmits, resets, segments, new connections", "-n TCP,ETCP", _tcp,
        ("system", "systems"),
        [("RETRANS", "/s"), ("RESETS", "/s"), ("SEG IN", "/s"), ("SEG OUT", "/s"),
         ("CONN OUT", "/s"), ("CONN IN", "/s")]),
    "sockets": _metric(
        "Sockets", "sockets in use by type", "-n SOCK", _sockets, ("system", "systems"),
        [("TOTAL", ""), ("TCP", ""), ("TIME WAIT", ""), ("UDP", "")]),
    "tasks": _metric(
        "Tasks", "context switches and new processes", "-w", _tasks, ("system", "systems"),
        [("SWITCHES", "/s"), ("NEW PROCS", "/s")]),
}


def parse_sadf(doc, metric):
    """Flatten a `sadf -j` document into [item, ts, interval, value...] rows."""
    out, parse = [], METRICS[metric]["parse"]
    for host in doc["sysstat"]["hosts"]:
        for stat in host.get("statistics", []):
            stamp = stat.get("timestamp")
            if not stamp:
                continue
            rows = list(parse(stat, host.get("number-of-cpus") or 1))
            if not rows:
                continue
            if not stamp.get("utc"):
                raise ValueError("timestamps are not UTC; run sadf without -t/-T")
            when = datetime.strptime(
                stamp["date"] + " " + stamp["time"], "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone.utc)
            out += [[item, int(when.timestamp()), stamp["interval"], *values]
                    for item, values in rows if values[0] is not None or metric == "network"]
    return out


def read_history(sa_dir, metric, start, end):
    """Return (samples, warnings) from every sa file that can overlap the range."""
    samples, warnings, seen = {}, [], set()
    for name in sorted(os.listdir(sa_dir)):
        path = os.path.realpath(os.path.join(sa_dir, name))
        try:
            if path in seen or os.path.getmtime(path) < start:
                continue
        except OSError:  # rotated away while we were listing
            continue
        if SA_COMPRESSED.match(name):
            warnings.append(f"{name}: compressed, not read")
        if not SA_FILE.match(name):
            continue
        seen.add(path)
        try:
            run = subprocess.run(
                ["sadf", "-j", path, "--", *METRICS[metric]["flags"]],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                env={**os.environ, "LC_ALL": "C"},
            )
            if run.returncode:
                message = run.stderr.decode(errors="replace").strip()
                if "not available" in message:
                    message = f"{metric} data not recorded; see SADC_OPTIONS in the README"
                raise ValueError(message or f"sadf exited {run.returncode}")
            for s in parse_sadf(json.loads(run.stdout), metric):
                # The timestamp marks the end of the interval the sample covers.
                if start < s[1] and s[1] - s[2] < end:
                    samples[s[0], s[1]] = s
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            warnings.append(f"{name}: {exc}")
    return [samples[k] for k in sorted(samples)], warnings


def read_links(root="/sys/class/net"):
    """Current speed (Mbit/s, None if the driver does not know) and duplex."""
    def read(iface, attr):
        try:
            with open(os.path.join(root, iface, attr)) as fh:
                return fh.read().strip()
        except OSError:  # virtual or down interfaces answer EINVAL
            return ""

    links = {}
    for iface in os.listdir(root) if os.path.isdir(root) else []:
        speed = read(iface, "speed")
        links[iface] = {
            "speed_mbps": int(speed) if speed.isdigit() and int(speed) else None,
            "duplex": read(iface, "duplex") or None,
        }
    return links


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    token = None
    sa_dir = None

    def reply(self, code, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data, 5)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/healthz":
            return self.reply(200, {"ok": True})
        given = self.headers.get("Authorization", "").encode()
        if self.token and not hmac.compare_digest(given, b"Bearer " + self.token.encode()):
            return self.reply(401, {"error": "missing or wrong bearer token"})
        if url.path != "/v1/samples":
            return self.reply(404, {"error": "not found"})
        query = parse_qs(url.query)
        metric = query.get("metric", [""])[0]
        if metric not in METRICS:
            return self.reply(400, {"error": "metric must be one of " + ", ".join(METRICS)})
        try:
            end = float(query.get("to", [time.time()])[0])
            start = float(query.get("from", [end - 86400])[0])
            if not (math.isfinite(start) and math.isfinite(end) and start < end):
                raise ValueError
        except ValueError:
            return self.reply(400, {"error": "from/to must be epoch seconds, from < to"})
        try:
            with ONE_AT_A_TIME:
                samples, warnings = read_history(self.sa_dir, metric, start, end)
        except OSError as exc:
            return self.reply(500, {"error": f"cannot read sar data: {exc}"})
        self.reply(200, {
            "hostname": socket.gethostname(), "metric": metric,
            "links": read_links() if metric == "network" else {},
            "samples": samples, "warnings": warnings,
        })


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bind", default="127.0.0.1", help="address (default: %(default)s)")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--sa-dir", help="directory with saDD files (default: auto-detect)")
    ap.add_argument("--cert", help="TLS certificate (PEM); enables HTTPS")
    ap.add_argument("--key", help="TLS private key (PEM)")
    args = ap.parse_args()

    Handler.token = os.environ.get("SAR_TOKEN")
    if not Handler.token and args.bind not in ("127.0.0.1", "localhost"):
        ap.error("set SAR_TOKEN before listening on a non-loopback address")
    Handler.sa_dir = args.sa_dir or next((d for d in SA_DIRS if os.path.isdir(d)), None)
    if not Handler.sa_dir:
        ap.error("no sar data directory found; is sysstat installed? (see --sa-dir)")

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    if args.cert:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(args.cert, args.key)
        # Handshake in the worker thread, so one stalled client can't block accept().
        server.socket = ctx.wrap_socket(
            server.socket, server_side=True, do_handshake_on_connect=False)
    print(f"serving {Handler.sa_dir} on {args.bind}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
