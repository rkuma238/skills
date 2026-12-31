#!/usr/bin/env python3
"""Collect sar data from many hosts and graph what ran out, where and when.

  sar_saturation.py --config hosts.json --metric disk --since 24h
  sar_saturation.py --demo
"""
import argparse
import csv
import gzip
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

from sar_agent import METRICS, parse_sadf

HERE = os.path.dirname(os.path.abspath(__file__))
UNITS = {"m": 60, "h": 3600, "d": 86400}


def fetch(host, metric, start, end, timeout):
    """GET one host's samples. Also accepts any URL that returns `sadf -j` output."""
    url = host["url"].rstrip("/")
    if not host.get("raw_url"):
        url += f"/v1/samples?metric={metric}&from={int(start)}&to={int(end)}"
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
    if host.get("token_env"):
        token = os.environ.get(host["token_env"])
        if not token:
            raise ValueError(f"environment variable {host['token_env']} is not set")
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return json.loads(data)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
            if exc.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            detail = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            detail = exc.reason
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc


def fetch_new(host, metric, start, end, timeout, cache):
    """fetch(), but only for samples that the cache does not hold yet."""
    old = cache.get(host["name"])
    if not old or old["metric"] != metric or old["start"] > start or not old["samples"]:
        new = fetch(host, metric, start, end, timeout)
        if "sysstat" in new:
            new = {"samples": parse_sadf(new, metric)}
        cache[host["name"]] = {"warnings": [], "links": {}, **new, "metric": metric, "start": start}
        return cache[host["name"]]
    _, last, interval, *_ = max(old["samples"], key=lambda s: s[1])
    if end < last + interval:  # the host cannot have a newer sample in this range
        return old
    new = fetch(host, metric, last, end, timeout)
    if "sysstat" in new:
        new = {"samples": parse_sadf(new, metric)}
    cache[host["name"]] = {
        "metric": metric, "start": start, "links": new.get("links", {}),
        "warnings": list(dict.fromkeys(old["warnings"] + new.get("warnings", []))),
        "samples": [s for s in old["samples"] if s[1] > start]
        + [s for s in new["samples"] if s[1] > last]}
    return cache[host["name"]]


def network_values(rows, override, info):
    """Turn raw network rows into METRICS["network"] fields; None if speed is unknown."""
    speed = override or info.get("speed_mbps")
    # sar reports %ifutil as 0, not "unknown", when the driver has no speed.
    if not speed and not any(ifutil for *_, ifutil, _rx, _tx, _drops in rows):
        return None
    points = []
    for _, ts, interval, ifutil, rx, tx, drops in rows:
        busiest = rx + tx if info.get("duplex") == "half" else max(rx, tx)
        if ifutil and not override:
            util = ifutil  # uses the speed at the time of the sample
        else:
            util = busiest * 0.8192 / speed if speed else 0.0  # sar kB = 1024 bytes
        scale = util / busiest if busiest else 0
        points.append([ts, interval] + [round(v, 2) for v in (
            util, rx * scale, tx * scale, rx * 0.008192, tx * 0.008192, drops)])
    return points


def build_links(host, payload, metric, start, end, exclude):
    """Turn one host's payload into (links, warnings).

    A link is one item of one host (an interface, a disk, a core...) with its points:
    [ts, interval, value of each field in METRICS[metric]["fields"]].
    """
    by_item = {}
    for s in payload["samples"]:
        if not exclude.search(s[0]) and start < s[1] and s[1] - s[2] < end:
            by_item.setdefault(s[0], []).append(s)

    links, warnings = [], list(payload.get("warnings", []))
    if not by_item:
        warnings.append(f"no {metric} samples in this time range")
    for item, rows in sorted(by_item.items()):
        rows.sort(key=lambda s: s[1])
        speed = None
        if metric == "network":
            info = payload.get("links", {}).get(item, {})
            override = host.get("speed_mbps", {}).get(item)
            speed = override or info.get("speed_mbps")
            points = network_values(rows, override, info)
            if points is None:
                if any(s[4] or s[5] for s in rows):
                    warnings.append(f"{item}: link speed unknown, use not judged; "
                                    "set speed_mbps in the config")
                continue
        else:
            points = [s[1:] for s in rows]
        links.append({"host": host["name"], "item": item, "speed": speed, "points": points})
    return links, warnings


def find_events(link, metric, threshold):
    """Merge consecutive samples at or above the threshold into events."""
    if threshold is None:
        return []
    spec = METRICS[metric]
    events, current, last_ts = [], None, None
    for ts, interval, *values in link["points"]:
        contiguous = last_ts is not None and ts - interval - last_ts <= interval * 0.5
        last_ts = ts
        if values[0] < threshold:
            current = None
            continue
        if current is None or not contiguous:
            current = {"host": link["host"], "item": link["item"], "start": ts - interval,
                       "seconds": 0, "peak": -1.0, "area": 0.0, "mainly": None, "extra": None}
            events.append(current)
        current["end"] = ts
        current["seconds"] += interval
        current["area"] += values[0] * interval
        if spec["extra"] is not None and values[spec["extra"]] is not None:
            current["extra"] = max(current["extra"] or 0, values[spec["extra"]])
        if values[0] > current["peak"]:
            current["peak"] = values[0]
            if spec["parts"]:
                biggest = max(spec["parts"], key=lambda i: values[i] or 0)
                current["mainly"] = spec["fields"][biggest][0]
    for e in events:
        e["mean"] = round(e.pop("area") / e["seconds"], 2) if e["seconds"] else e["peak"]
    return events


def fmt(value, unit):
    """Short text for a value, at most 8 characters in practice."""
    if value is None:
        return "--"
    if unit in ("%", "ms"):
        return f"{value:.1f}{unit}"
    if unit == "Mbit/s":
        value, name = (value / 1000, "Gb/s") if value >= 1000 else (value, "Mb/s")
        return f"{value:.1f}".replace(".0", "") + name
    base, names, tail = (1024, "KMGT", unit[2:]) if unit[:2] == "kB" else (1000, " kMGT", unit)
    size = 0
    while value >= base and size < len(names) - 1:
        value, size = value / base, size + 1
    return f"{value:.1f}".replace(".0", "") + names[size].strip() + tail


# Simulated data: items per host, daily bursts as (from, to, level) in fractions of the
# local day, and how the other fields follow from the headline value u.
_ALL = ("backup01", "db01", "db02", "web01", "web02")
DEMO = {
    "cpu": ({h: ("all", "0", "1", "2", "3") for h in _ALL},
            {("web02", "all"): [(.55, .60, 91)], ("web02", "2"): [(.54, .61, 99)],
             ("db01", "1"): [(.30, .37, 88)]},
            lambda u: [u, u * .7, u * .28, max(0, 14 - u * .1), u * .02]),
    "load": ({h: ("all CPUs",) for h in _ALL},
             {("web02", "all CPUs"): [(.55, .61, 180)], ("db01", "all CPUs"): [(.30, .38, 130)]},
             lambda u: [u, u * .08, u * .07, u * .06, u * .05, u // 60]),
    "memory": ({h: ("RAM", "swap") for h in _ALL},
               {("db02", "RAM"): [(.60, .85, 95)], ("db02", "swap"): [(.70, .85, 60)]},
               lambda u: [u, u * 1.3, (100 - u) * 3e5, u * 900]),
    "disk": ({"backup01": ("sda", "sdb"), "db01": ("nvme0n1", "nvme1n1"),
              "db02": ("nvme0n1",), "web01": ("vda",), "web02": ("vda",)},
             {("db01", "nvme0n1"): [(.30, .37, 98), (.80, .82, 86)],
              ("backup01", "sdb"): [(.08, .22, 100)]},
             lambda u: [u, .4 + (u / 22) ** 3 / 3, u * 1500, u * 3400, u / 9, u * 90]),
    "filesystem": ({h: ("/", "/var") for h in _ALL}, {("web01", "/var"): [(.4, .75, 94)]},
                   lambda u: [u, u * .3]),
    "pressure": ({h: ("CPU", "I/O", "memory") for h in _ALL},
                 {("db01", "I/O"): [(.30, .37, 245)], ("db02", "memory"): [(.70, .85, 160)]},
                 lambda u: [u / 5, u / 9, u / 5]),
    "paging": ({h: ("all",) for h in _ALL}, {("db02", "all"): [(.70, .85, 900)]},
               lambda u: [u, u * 40, u * 3, u * 5, u * 90, u * 120]),
    "tcp": ({h: ("all",) for h in _ALL}, {("web02", "all"): [(.55, .60, 400)]},
            lambda u: [u, u / 9, u * 300, u * 340, u, u * 6]),
    "sockets": ({h: ("all",) for h in _ALL}, {("web02", "all"): [(.55, .60, 300)]},
                lambda u: [u * 40, u * 30, u * 18, u]),
    "tasks": ({h: ("all",) for h in _ALL}, {("web02", "all"): [(.55, .60, 200)]},
              lambda u: [u * 400, u * 2]),
}
DEMO_NET = {("backup01", "bond0"): (20000, 1, [(.08, .22, 99)]),
            ("db01", "eth0"): (10000, 2, [(.30, .37, 97), (.80, .82, 88)]),
            ("db01", "eth1"): (1000, 1, []), ("db02", "eth0"): (10000, 1, []),
            ("web01", "eth0"): (1000, 1, []), ("web02", "eth0"): (1000, 2, [(.55, .60, 93)])}


def demo_links(metric, start, end):
    """Simulated fleet. Values depend only on the time, so date filters behave."""
    if metric == "network":
        series = [(key, speed, bursts, busy) for key, (speed, busy, bursts) in DEMO_NET.items()]
    else:
        items, bursts, follow = DEMO[metric]
        series = [((h, i), None, bursts.get((h, i), []), 0) for h in items for i in items[h]]
    links = []
    for (host, item), speed, bursts, busy in series:
        base, points = random.Random(host + item + metric).uniform(8, 30), []
        for ts in range((int(start) // 300 + 1) * 300, int(end) + 1, 300):
            rng, local = random.Random(f"{host}{item}{metric}{ts}"), time.localtime(ts)
            x = (local.tm_hour * 60 + local.tm_min) / 1440
            u = max(0, base * (1 + .5 * math.sin(x * 6.3 - 2)) + rng.gauss(0, 3))
            level = next((v for lo, hi, v in bursts if lo <= x <= hi), None)
            if metric != "network":
                if level:
                    u = level * (1 + rng.gauss(0, .015))
                    u = min(100, u) if level <= 100 else u
                values = follow(u)
            else:
                rates, drops = [u, u * .6], 0
                if level:
                    rates[busy - 1] = min(100, level + rng.gauss(0, 2))
                    drops = max(0, (max(rates) - 92) * 6)
                values = [max(rates), *rates, *(r * speed / 100 for r in rates), drops]
            points.append([ts, 300] + [round(v, 2) for v in values])
        links.append({"host": host, "item": item, "speed": speed, "points": points})
    return links


def write_html(path, report):
    with open(os.path.join(HERE, "report.html"), encoding="utf-8") as fh:
        page = fh.read()
    data = json.dumps(report, separators=(",", ":")).replace("<", "\\u003c")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page.replace("__REPORT_DATA__", data))


def write_csv(path, report):
    spec = METRICS[report["metric"]]
    extra = spec["fields"][spec["extra"]] if spec["extra"] is not None else None
    with open(path, "w", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        out.writerow(["metric", "host", "item", "start", "end", "seconds", "peak", "mean",
                      "mainly", " ".join(("peak", *extra)).strip() if extra else "extra"])
        for e in report["events"]:
            out.writerow([report["metric"], e["host"], e["item"], iso(e["start"]), iso(e["end"]),
                          e["seconds"], e["peak"], e["mean"], e["mainly"], e["extra"]])


def iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def when(text):
    try:
        return datetime.fromisoformat(text).timestamp()  # naive means local time
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date/time: {text}")


def parse_dates(text):
    """'2026-12-30', 'today', 'yesterday', 'A..B' or 'A..' -> (start, end) epoch seconds.

    A and B may carry a time ('2026-12-30 09:00'). An end date without one is inclusive.
    'A..' runs up to now, and its end is None. 'all' is everything on record.
    """
    if text.strip() == "all":
        return 0, None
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
        start = bound(first, False)
        end = None if sep and not last.strip() else bound(last if sep else first, True)
    except (ValueError, OverflowError, OSError):
        raise argparse.ArgumentTypeError(
            "use YYYY-MM-DD, today, yesterday, or FROM..TO") from None
    if end is not None and start >= end:
        raise argparse.ArgumentTypeError("the first date must be before the last")
    return start, end


def describe_dates(args):
    """The --date or --from/--to options as text that parse_dates() accepts, or ''."""
    start, end = args.date or (args.start, args.end)
    if start is None and end is None:
        return ""
    if start == 0:
        return "all"
    if start is None:
        start = end - args.since
    days = [datetime.fromtimestamp(t) for t in (start, end) if t is not None]
    if all(d.time() == daytime() for d in days):
        days = [str((d - timedelta(days=i)).date()) for i, d in enumerate(days)]
        if len(days) == 2 and days[0] == days[1]:
            return days[0]
    else:
        days = [d.isoformat(" ", "seconds" if d.second else "minutes") for d in days]
    return "..".join(days) if len(days) == 2 else days[0] + ".."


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


def add_source_args(ap, more_metrics=()):
    """Options that say where samples come from; shared with sar_top.py."""
    ap.add_argument("--config", help="JSON file listing hosts (see hosts.example.json)")
    ap.add_argument("--metric", choices=[*more_metrics, *METRICS], metavar="NAME",
                    help="what to look at: " + ", ".join([*more_metrics, *METRICS]))
    ap.add_argument("--demo", action="store_true", help="use simulated data")
    ap.add_argument("--host", action="append", help="only this host; repeatable")
    ap.add_argument("--item", action="append", metavar="NAME",
                    help="only this interface, disk, core, mount...; repeatable")
    ap.add_argument("--iface", action="append", metavar="NAME",
                    help="same as --metric network --item NAME")
    ap.add_argument("--over", action="store_true", help="only items that went over the limit")
    ap.add_argument("--since", type=duration, default=86400, help="e.g. 90m, 24h, 7d (default 24h)")
    ap.add_argument("--from", dest="start", type=when, help="ISO start time; overrides --since")
    ap.add_argument("--to", dest="end", type=when, help="ISO end time (default now)")
    ap.add_argument("--date", type=parse_dates, metavar="DATES",
                    help="2026-12-30, today, yesterday, 2026-12-28..2026-12-30, or all")
    ap.add_argument("--slot", type=parse_slot, metavar="HH:MM-HH:MM",
                    help="only this local time of day, on every day in the range")
    ap.add_argument("--threshold", type=float,
                    help="report values at/above this (default depends on the metric)")
    ap.add_argument("--exclude", type=re.compile,
                    help="regex of items to skip (default depends on the metric)")
    ap.add_argument("--timeout", type=float, default=90, help="seconds per host")


def host_names(args):
    """Every host that the options give access to."""
    names = set(_ALL) if args.demo else set()
    if args.config:
        try:
            names |= {h["name"] for h in load_config(args.config)}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"bad config {args.config}: {exc!r}") from exc
    return sorted(names)


def collect(args, cache=None):
    """Gather every source and return the report. Raises ValueError on bad options.

    Pass the same cache dict again to fetch only what is new since the last call.
    """
    cache = {} if cache is None else cache
    metric = args.metric or "network"
    spec = METRICS[metric]
    threshold = spec["limit"] if args.threshold is None else args.threshold
    exclude = args.exclude or re.compile(spec["exclude"])
    now = time.time()
    if args.date:
        if args.start is not None or args.end is not None:
            raise ValueError("use either --date or --from/--to")
        start, end = args.date[0], args.date[1] or now
    else:
        end = args.end if args.end is not None else now
        start = args.start if args.start is not None else end - args.since
    if start >= now:
        raise ValueError("the time range is in the future")
    end = min(end, now)
    if start >= end:
        raise ValueError("the start time must be before the end time")
    if threshold is not None and threshold <= 0:
        raise ValueError("--threshold must be above 0")

    jobs = []  # (host, function returning its payload)
    if args.config:
        try:
            for h in load_config(args.config):
                jobs.append((h, lambda h=h: fetch_new(
                    h, metric, start, end, args.timeout, cache)))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"bad config {args.config}: {exc!r}") from exc
    if not jobs and not args.demo:
        raise ValueError("give --config or --demo")

    links = demo_links(metric, max(start, end - 14 * 86400), end) if args.demo else []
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
            return host["name"], build_links(host, get(), metric, start, end, exclude), None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            down = isinstance(exc, OSError)  # no answer at all, as opposed to an error reply
            return host["name"], None, {"error": str(exc) or repr(exc), "down": down}

    warnings, failed = [], []
    with ThreadPoolExecutor(max_workers=16) as pool:
        for name, result, error in pool.map(run, jobs):
            if error:
                failed.append({"host": name, **error})
            else:
                links += result[0]
                warnings += [{"host": name, "error": w} for w in result[1]]
    wanted = (args.item or []) + (args.iface or [])
    if wanted:
        links = [link for link in links if link["item"] in wanted]
    if start == 0:  # "all": the range is whatever the hosts had
        start = min((p[0] - p[1] for link in links for p in link["points"]), default=end - 86400)
    if args.slot:
        windows = slot_windows(args.slot, start, end)
        if not windows:
            raise ValueError("the time slot does not occur in this range")
        start, end = windows[0][0], windows[-1][1]
        for link in links:
            link["points"] = in_windows(link["points"], windows)
            if not link["points"]:
                warnings.append({"host": link["host"],
                                 "error": f"{link['item']}: no samples in this time slot"})
    links = [link for link in links if link["points"]]

    events = sorted((e for link in links for e in find_events(link, metric, threshold)),
                    key=lambda e: e["start"])
    if args.over:
        over = {(e["host"], e["item"]) for e in events}
        links = [link for link in links if (link["host"], link["item"]) in over]
    return {"start": start, "end": end, "threshold": threshold, "metric": metric,
            "spec": {k: v for k, v in spec.items() if k != "parse"}, "simulated": args.demo,
            "slot": "-".join(f"{t:%H:%M}" for t in args.slot) if args.slot else None,
            "links": links, "events": events, "failed": failed, "warnings": warnings}


def collect_all(args, caches, stopped=lambda: False):
    """Everything that went over its own limit, for every parameter that has one.

    Asks for one parameter at a time, to stay light on the hosts. caches maps a parameter
    to its collect() cache. Returns None if stopped() becomes true on the way.
    """
    hosts = args.host or host_names(args)
    events, counts, problems, starts, ends = [], {}, [], [], []
    for metric, spec in METRICS.items():
        if spec["limit"] is None:
            continue
        counts[metric] = 0
        if stopped():
            return None
        if not hosts:
            continue
        report = collect(argparse.Namespace(**{
            **vars(args), "metric": metric, "threshold": None, "host": hosts}),
            caches.setdefault(metric, {}))
        counts[metric] = len(report["links"])
        if report["links"] or not starts:
            starts.append(report["start"])
        ends.append(report["end"])
        found = report["events"]
        if metric == "cpu":  # a core adds nothing while all CPUs together are over the limit
            whole = [e for e in found if e["item"] == "all"]
            found = [e for e in found if e["item"] == "all" or not any(
                w["host"] == e["host"] and w["start"] <= e["start"] and e["end"] <= w["end"]
                for w in whole)]
        events += [{**e, "metric": metric} for e in found]
        problems += [f"{w['host']}, {spec['title']}: {w['error']}" for w in report["warnings"]]
        for f in report["failed"]:
            if f["down"]:  # do not wait for the timeout again with every parameter
                hosts = [h for h in hosts if h != f["host"]]
            rest = " and the parameters after it" if f["down"] else ""
            problems.append(f"{f['host']}, {spec['title']}{rest}: not collected. {f['error']}")
    return {"metric": "all", "start": min(starts), "end": max(ends), "events": events,
            "counts": counts, "problems": problems}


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
        write_csv(args.csv, report)

    spec = report["spec"]
    unit = spec["fields"][0][1]
    for e in report["events"]:
        mainly = f", mainly {e['mainly']}" if e["mainly"] else ""
        print(f"{e['host']:<16} {e['item']:<10} {iso(e['start'])} -> {iso(e['end'])}  "
              f"peak {fmt(e['peak'], unit)}{mainly}")
    if report["threshold"] is None:
        print(f"{spec['title']} has no natural limit; add --threshold to get events")
    print(f"{spec['title']}: {len(report['events'])} event(s) on {len(report['links'])} "
          f"{spec['items']}; wrote {args.output}")
    for w in report["warnings"]:
        print(f"warning: {w['host']}: {w['error']}", file=sys.stderr)
    for f in report["failed"]:
        print(f"FAILED: {f['host']}: {f['error']}", file=sys.stderr)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
