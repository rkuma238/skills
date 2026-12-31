#!/usr/bin/env python3
"""Serve this host's sar network history as JSON over HTTP.

Runs on every monitored host. Needs only Python 3.8+ and sysstat (`sadf`).

  GET /healthz                              -> {"ok": true}
  GET /v1/network?from=<epoch>&to=<epoch>   -> samples, link speeds, warnings
"""
import argparse
import hmac
import json
import math
import os
import re
import socket
import ssl
import subprocess
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SA_DIRS = ("/var/log/sysstat", "/var/log/sa")  # Debian/Ubuntu, RHEL/SUSE
SA_FILE = re.compile(r"^sa(\d{2}|\d{8})$")
SA_COMPRESSED = re.compile(r"^sa(\d{2}|\d{8})\.(xz|gz|bz2|zst)$")
DROP_FIELDS = ("rxdrop", "txdrop", "rxfifo", "txfifo")


def parse_sadf(doc):
    """Flatten a `sadf -j -- -n DEV,EDEV` document into a list of samples."""
    out = []
    for host in doc["sysstat"]["hosts"]:
        for stat in host.get("statistics", []):
            stamp, net = stat.get("timestamp"), stat.get("network") or {}
            if not stamp or "net-dev" not in net:
                continue
            if not stamp.get("utc"):
                raise ValueError("timestamps are not UTC; run sadf without -t/-T")
            when = datetime.strptime(
                stamp["date"] + " " + stamp["time"], "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone.utc)
            drops = {
                e["iface"]: sum(e.get(f, 0) for f in DROP_FIELDS)
                for e in net.get("net-edev", [])
            }
            for d in net["net-dev"]:
                out.append({
                    "iface": d["iface"],
                    "ts": int(when.timestamp()),
                    "interval": stamp["interval"],
                    "rx_kb": d["rxkB"],
                    "tx_kb": d["txkB"],
                    "ifutil": d.get("ifutil-percent"),
                    "drops": round(drops.get(d["iface"], 0), 2),
                })
    return out


def read_history(sa_dir, start, end):
    """Return (samples, warnings) for every sa file that can overlap the range."""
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
                ["sadf", "-j", path, "--", "-n", "DEV,EDEV"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                env={**os.environ, "LC_ALL": "C"},
            )
            if run.returncode:
                message = run.stderr.decode(errors="replace").strip()
                raise ValueError(message or f"sadf exited {run.returncode}")
            for s in parse_sadf(json.loads(run.stdout)):
                # ts marks the end of the interval the sample averages over.
                if start < s["ts"] and s["ts"] - s["interval"] < end:
                    samples[s["iface"], s["ts"]] = s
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
        if url.path != "/v1/network":
            return self.reply(404, {"error": "not found"})
        query = parse_qs(url.query)
        try:
            end = float(query.get("to", [time.time()])[0])
            start = float(query.get("from", [end - 86400])[0])
            if not (math.isfinite(start) and math.isfinite(end) and start < end):
                raise ValueError
        except ValueError:
            return self.reply(400, {"error": "from/to must be epoch seconds, from < to"})
        try:
            samples, warnings = read_history(self.sa_dir, start, end)
        except OSError as exc:
            return self.reply(500, {"error": f"cannot read sar data: {exc}"})
        self.reply(200, {
            "hostname": socket.gethostname(), "links": read_links(),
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
