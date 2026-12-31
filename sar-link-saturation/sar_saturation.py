#!/usr/bin/env python3
"""Collect sar network data from many hosts and graph when each link saturated.

  sar_saturation.py --config hosts.json --since 24h
  sar_saturation.py --sadf web01=web01.json --since 7d     (no agent needed)
  sar_saturation.py --demo
"""
import argparse
import csv
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from datetime import time as daytime

from sar_agent import parse_sadf

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EXCLUDE = r"^(lo|ifb\d+|veth.*|docker\d+|br-.*|virbr.*|cni.*|cali.*|flannel.*)$"
UNITS = {"m": 60, "h": 3600, "d": 86400}


def fetch(host, start, end, timeout):
    """GET one host's samples. Also accepts any URL that returns `sadf -j` output."""
    url = host["url"].rstrip("/")
    if not host.get("raw_url"):
        url += f"/v1/network?from={int(start)}&to={int(end)}"
    req = urllib.request.Request(url)
    if host.get("token_env"):
        token = os.environ.get(host["token_env"])
        if not token:
            raise ValueError(f"environment variable {host['token_env']} is not set")
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc)["error"]
        except (ValueError, KeyError, TypeError):
            detail = exc.reason
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc


def build_links(host, payload, start, end, exclude):
    """Turn one host's payload into (links, warnings), with utilisation in percent."""
    if "sysstat" in payload:
        payload = {"samples": parse_sadf(payload)}
    speeds, by_iface = payload.get("links", {}), {}
    for s in payload["samples"]:
        if not exclude.search(s["iface"]) and start < s["ts"] and s["ts"] - s["interval"] < end:
            by_iface.setdefault(s["iface"], []).append(s)

    links, warnings = [], list(payload.get("warnings", []))
    if not by_iface:
        warnings.append("no samples in this time range")
    for iface, rows in sorted(by_iface.items()):
        rows.sort(key=lambda s: s["ts"])
        override = host.get("speed_mbps", {}).get(iface)
        info = speeds.get(iface, {})
        speed = override or info.get("speed_mbps")
        # sar reports %ifutil as 0, not "unknown", when the driver has no speed.
        if not speed and not any(s["ifutil"] for s in rows):
            if any(s["rx_kb"] or s["tx_kb"] for s in rows):
                warnings.append(f"{iface}: link speed unknown, utilisation not judged; "
                                "set speed_mbps in the config")
            continue
        points = []
        for s in rows:
            rx, tx = s["rx_kb"], s["tx_kb"]
            busiest = rx + tx if info.get("duplex") == "half" else max(rx, tx)
            if s["ifutil"] and not override:
                util = s["ifutil"]  # uses the speed at the time of the sample
            else:
                util = busiest * 0.8192 / speed if speed else 0.0  # sar kB = 1024 bytes
            scale = util / busiest if busiest else 0
            points.append([s["ts"], s["interval"], round(rx * scale, 2),
                           round(tx * scale, 2), round(util, 2), s["drops"]])
        links.append({"host": host["name"], "iface": iface, "speed": speed, "points": points})
    return links, warnings


def find_events(link, threshold):
    """Merge consecutive samples at or above the threshold into saturation events."""
    events, current, last_ts = [], None, None
    for ts, interval, rx, tx, util, drops in link["points"]:
        contiguous = last_ts is not None and ts - interval - last_ts <= interval * 0.5
        last_ts = ts
        if util < threshold:
            current = None
            continue
        if current is None or not contiguous:
            current = {"host": link["host"], "iface": link["iface"], "start": ts - interval,
                       "seconds": 0, "peak": -1.0, "area": 0.0, "drops": 0.0}
            events.append(current)
        current["end"] = ts
        current["seconds"] += interval
        current["area"] += util * interval
        current["drops"] = max(current["drops"], drops)
        if util > current["peak"]:
            current.update(peak=util, direction="receive" if rx >= tx else "transmit")
    for e in events:
        e["mean"] = round(e.pop("area") / e["seconds"], 2) if e["seconds"] else e["peak"]
    return events


def demo_links(start, end):
    """Simulated fleet. Values depend only on the time, so date filters behave."""
    # Bursts: (from, to) as a fraction of the local day, level, whether transmitting.
    bursts = {("db01", "eth0"): [(.30, .37, 97, 1), (.80, .82, 88, 1)],
              ("web02", "eth0"): [(.55, .60, 93, 1)],
              ("backup01", "bond0"): [(.08, .22, 99, 0)]}
    links = []
    for host, iface, speed in (("backup01", "bond0", 20000), ("db01", "eth0", 10000),
                               ("db01", "eth1", 1000), ("db02", "eth0", 10000),
                               ("web01", "eth0", 1000), ("web02", "eth0", 1000)):
        base, points = random.Random(host + iface).uniform(8, 30), []
        for ts in range((int(start) // 300 + 1) * 300, int(end) + 1, 300):
            rng, local = random.Random(f"{host}{iface}{ts}"), time.localtime(ts)
            x = (local.tm_hour * 60 + local.tm_min) / 1440
            rx, tx = (max(0, base * k * (1 + .5 * math.sin(x * 6.3 - 2)) + rng.gauss(0, 3))
                      for k in (1, .6))
            drops = 0
            for lo, hi, level, is_tx in bursts.get((host, iface), []):
                if lo <= x <= hi:
                    peak = min(100, level + rng.gauss(0, 2))
                    rx, tx = (rx, peak) if is_tx else (peak, tx)
                    drops = max(0, (peak - 92) * 6)
            points.append([ts, 300, round(rx, 2), round(tx, 2), round(max(rx, tx), 2),
                           round(drops, 2)])
        links.append({"host": host, "iface": iface, "speed": speed, "points": points})
    return links


def write_html(path, report):
    with open(os.path.join(HERE, "report.html"), encoding="utf-8") as fh:
        page = fh.read()
    data = json.dumps(report, separators=(",", ":")).replace("<", "\\u003c")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page.replace("__REPORT_DATA__", data))


def write_csv(path, events):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        out.writerow(["host", "iface", "start", "end", "seconds", "direction",
                      "peak_pct", "mean_pct", "peak_drops_per_s"])
        for e in events:
            out.writerow([e["host"], e["iface"], iso(e["start"]), iso(e["end"]), e["seconds"],
                          e["direction"], e["peak"], e["mean"], e["drops"]])


def iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def when(text):
    try:
        return datetime.fromisoformat(text).timestamp()  # naive means local time
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date/time: {text}")


def parse_dates(text):
    """'2026-12-30', 'today', 'yesterday' or 'A..B' -> (start, end) epoch seconds.

    A and B may carry a time ('2026-12-30 09:00'). An end date without one is inclusive.
    """
    named = {"today": date.today(), "yesterday": date.today() - timedelta(days=1)}

    def bound(part, is_end):
        part = part.strip()
        try:
            day = named.get(part) or date.fromisoformat(part)
        except ValueError:
            return datetime.fromisoformat(part).timestamp()
        return datetime.combine(day + timedelta(days=is_end), daytime()).timestamp()

    first, sep, last = text.partition("..")
    try:
        start, end = bound(first, False), bound(last if sep else first, True)
    except (ValueError, OverflowError, OSError):
        raise argparse.ArgumentTypeError(
            "use YYYY-MM-DD, today, yesterday, or FROM..TO") from None
    if start >= end:
        raise argparse.ArgumentTypeError("the first date must be before the last")
    return start, end


def parse_slot(text):
    """'09:00-18:00' -> (time, time). '22:00-06:00' runs past midnight."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", text.strip())
    try:
        h1, m1, h2, m2 = map(int, match.groups())
        slot = daytime(h1, m1), daytime(0 if h2 == 24 and m2 == 0 else h2, m2)
    except (AttributeError, ValueError):
        raise argparse.ArgumentTypeError("use HH:MM-HH:MM, e.g. 09:00-18:00") from None
    if slot[0] == slot[1]:
        raise argparse.ArgumentTypeError("the slot must start and end at different times")
    return slot


def slot_windows(slot, start, end):
    """Every daily occurrence of a slot, in local time, clipped to [start, end]."""
    windows = []
    day, last = date.fromtimestamp(start) - timedelta(days=1), date.fromtimestamp(end)
    while day <= last:
        closes = day + timedelta(days=slot[1] <= slot[0])
        a = max(start, datetime.combine(day, slot[0]).timestamp())
        b = min(end, datetime.combine(closes, slot[1]).timestamp())
        if a < b:
            windows.append((a, b))
        day += timedelta(days=1)
    return windows


def in_windows(points, windows):
    """Keep samples whose midpoint falls in a window. Both lists are in time order."""
    kept, i = [], 0
    for p in points:
        middle = p[0] - p[1] / 2
        while i < len(windows) and windows[i][1] <= middle:
            i += 1
        if i == len(windows):
            break
        if windows[i][0] <= middle:
            kept.append(p)
    return kept


def duration(text):
    match = re.fullmatch(r"(\d+)([mhd])", text)
    if not match or not int(match[1]):
        raise argparse.ArgumentTypeError("use a duration like 90m, 24h or 7d")
    return int(match[1]) * UNITS[match[2]]


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        hosts = json.load(fh)["hosts"]
    names = [h["name"] for h in hosts]
    if len(set(names)) != len(names):
        raise ValueError("host names must be unique")
    for h in hosts:
        if not h["url"].startswith(("http://", "https://")):
            raise ValueError(f"{h['name']}: url must be http:// or https://")
    return hosts


def add_source_args(ap):
    """Options that say where samples come from; shared with sar_top.py."""
    ap.add_argument("--config", help="JSON file listing hosts (see hosts.example.json)")
    ap.add_argument("--sadf", action="append", default=[], metavar="HOST=FILE",
                    help="read saved `sadf -j FILE -- -n DEV,EDEV` output; repeatable")
    ap.add_argument("--demo", action="store_true", help="use simulated data")
    ap.add_argument("--host", action="append", help="only this host; repeatable")
    ap.add_argument("--iface", action="append", help="only this interface; repeatable")
    ap.add_argument("--since", type=duration, default=86400, help="e.g. 90m, 24h, 7d (default 24h)")
    ap.add_argument("--from", dest="start", type=when, help="ISO start time; overrides --since")
    ap.add_argument("--to", dest="end", type=when, help="ISO end time (default now)")
    ap.add_argument("--date", type=parse_dates, metavar="DATES",
                    help="2026-12-30, today, yesterday, or 2026-12-28..2026-12-30")
    ap.add_argument("--slot", type=parse_slot, metavar="HH:MM-HH:MM",
                    help="only this local time of day, on every day in the range")
    ap.add_argument("--threshold", type=float, default=80, help="saturated at/above this %% (default 80)")
    ap.add_argument("--exclude", type=re.compile, default=re.compile(DEFAULT_EXCLUDE),
                    help="regex of interfaces to skip")
    ap.add_argument("--timeout", type=float, default=90, help="seconds per host")


def collect(args):
    """Gather every source and return the report. Raises ValueError on bad options."""
    now = time.time()
    if args.date:
        if args.start is not None or args.end is not None:
            raise ValueError("use either --date or --from/--to")
        start, end = args.date
    else:
        end = args.end if args.end is not None else now
        start = args.start if args.start is not None else end - args.since
    if start >= now:
        raise ValueError("the time range is in the future")
    end = min(end, now)
    if start >= end:
        raise ValueError("the start time must be before the end time")
    if args.threshold <= 0:
        raise ValueError("--threshold must be above 0")
    windows = None
    if args.slot:
        windows = slot_windows(args.slot, start, end)
        if not windows:
            raise ValueError("the time slot does not occur in this range")
        start, end = windows[0][0], windows[-1][1]

    jobs = []  # (host, function returning its payload)
    if args.config:
        try:
            for h in load_config(args.config):
                jobs.append((h, lambda h=h: fetch(h, start, end, args.timeout)))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"bad config {args.config}: {exc!r}") from exc
    for item in args.sadf:
        name, sep, path = item.partition("=")
        if not sep:
            raise ValueError("--sadf takes HOST=FILE")

        def load(path=path):
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        jobs.append(({"name": name}, load))
    if not jobs and not args.demo:
        raise ValueError("give --config, --sadf or --demo")

    links = demo_links(start, end) if args.demo else []
    known = {link["host"] for link in links} | {h["name"] for h, _ in jobs}
    if args.host:
        missing = set(args.host) - known
        if missing:
            raise ValueError(f"unknown --host: {', '.join(sorted(missing))}")
        jobs = [j for j in jobs if j[0]["name"] in args.host]
        links = [link for link in links if link["host"] in args.host]

    def run(job):
        host, get = job
        try:
            return host["name"], build_links(host, get(), start, end, args.exclude), None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return host["name"], None, str(exc) or repr(exc)

    warnings, failed = [], []
    with ThreadPoolExecutor(max_workers=16) as pool:
        for name, result, error in pool.map(run, jobs):
            if error:
                failed.append({"host": name, "error": error})
            else:
                links += result[0]
                warnings += [{"host": name, "error": w} for w in result[1]]
    if args.iface:
        links = [link for link in links if link["iface"] in args.iface]
    if windows:
        for link in links:
            link["points"] = in_windows(link["points"], windows)
            if not link["points"]:
                warnings.append({"host": link["host"],
                                 "error": f"{link['iface']}: no samples in this time slot"})
    links = [link for link in links if link["points"]]

    events = sorted((e for link in links for e in find_events(link, args.threshold)),
                    key=lambda e: e["start"])
    return {"start": start, "end": end, "threshold": args.threshold, "simulated": args.demo,
            "slot": "-".join(f"{t:%H:%M}" for t in args.slot) if args.slot else None,
            "links": links, "events": events, "failed": failed, "warnings": warnings}


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_source_args(ap)
    ap.add_argument("-o", "--output", default="saturation.html")
    ap.add_argument("--csv", help="also write the events to this CSV file")
    args = ap.parse_args()
    try:
        report = collect(args)
    except ValueError as exc:
        ap.error(str(exc))
    write_html(args.output, report)
    if args.csv:
        write_csv(args.csv, report["events"])

    for e in report["events"]:
        print(f"{e['host']:<16} {e['iface']:<10} {iso(e['start'])} -> {iso(e['end'])}  "
              f"peak {e['peak']:.1f}% {e['direction']}")
    print(f"{len(report['events'])} saturation event(s) on {len(report['links'])} link(s); "
          f"wrote {args.output}")
    for w in report["warnings"]:
        print(f"warning: {w['host']}: {w['error']}", file=sys.stderr)
    for f in report["failed"]:
        print(f"FAILED: {f['host']}: {f['error']}", file=sys.stderr)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
