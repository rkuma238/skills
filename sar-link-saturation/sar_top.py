#!/usr/bin/env python3
"""btop-style terminal view of link utilisation across hosts, with vi keys.

  sar_top.py --config hosts.json --since 24h
  sar_top.py --demo
"""
import argparse
import curses
import locale
import os
import sys
import threading
import time
from bisect import bisect_right

from sar_saturation import add_source_args, collect, parse_dates, parse_slot

HELP = """\
 PANES      Tab / Shift-Tab   next / previous pane (Hosts, Interfaces, Top)
            j k               move down / up          gg G   first / last
            /text Enter       filter hosts            Esc    clear filter

 TIMELINE   h l               move the time cursor    H L    ten columns
            0 $               start / end of range
            n N               next / previous saturation on this interface
            ] [               next / previous saturation on any host
            + -               zoom in / out around the cursor

 FILTER     d                 date: 2026-12-30, today, yesterday, or FROM..TO
            t                 time of day: 09:00-18:00, on every day shown
                              (Enter on an empty prompt clears it)

 OTHER      s                 sort Top by: at cursor, peak, time saturated
            !                 collection problems     r      refresh now
            ?                 this help               q :q   quit

 A number before a movement repeats it: 5j, 20l."""
PANES = ("hosts", "ifaces", "top")
SORTS = ("use at cursor", "peak", "time saturated")
# Braille dots, bottom to top, for the left and right half of a cell.
DOTS = ((0x40, 0x04, 0x02, 0x01), (0x80, 0x20, 0x10, 0x08))
GOOD, WARN, CRIT, DIM, HEAD = 1, 2, 3, 4, 5


def peak_in(link, start, end):
    """Highest (util, rx, tx, drops) over samples overlapping [start, end), or None."""
    points, best = link["points"], None
    for i in range(bisect_right(link["times"], start), len(points)):
        ts, interval, rx, tx, util, drops = points[i]
        if ts - interval >= end:
            break
        best = (util, rx, tx, drops) if best is None else tuple(
            map(max, best, (util, rx, tx, drops)))
    return best


def braille(left, right, row, rows):
    """One graph cell. left/right are percentages or None; row 0 is the bottom."""
    code = 0
    for dots, value in zip(DOTS, (left, right)):
        if value is None:
            continue
        height = max(1, round(min(value, 100) / 100 * rows * 4))  # 0% still shows as data
        for k in range(4):
            if height > row * 4 + k:
                code |= dots[k]
    return chr(0x2800 + code)


class Model:
    """Everything the screen shows, without any curses in it."""

    def __init__(self, threshold):
        self.threshold = threshold
        self.report = None
        self.links, self.hosts, self.problems = {}, [], []
        self.host = self.iface = None
        self.pane, self.sort, self.filter = 0, 0, ""
        self.cursor = self.view_start = self.span = 0.0
        self.columns = 60

    def load(self, report, reset=False):
        """Show a report. reset forgets the old view, for a new time filter."""
        old = None if reset else self.report
        at_end = old is None or self.cursor >= old["end"] - 1.5 * self.slot
        full = old is None or self.span >= (old["end"] - old["start"]) * 0.999
        self.report = report
        self.links = {}
        for link in report["links"]:
            mine = [e for e in report["events"]
                    if (e["host"], e["iface"]) == (link["host"], link["iface"])]
            self.links[link["host"], link["iface"]] = {
                **link, "times": [p[0] for p in link["points"]], "events": mine,
                "peak": max(p[4] for p in link["points"]),
                "saturated": sum(e["seconds"] for e in mine)}
        self.problems = [f"{f['host']}: not collected. {f['error']}" for f in report["failed"]]
        self.problems += [f"{w['host']}: {w['error']}" for w in report["warnings"]]
        self.hosts = sorted({h for h, _ in self.links}
                            | {p["host"] for p in report["failed"] + report["warnings"]})
        total = report["end"] - report["start"]
        self.span = total if full else min(self.span, total)
        if at_end:
            self.cursor = report["end"]
        if self.link is None and (self.host is None or reset) and self.links:  # open on the worst link
            self.host, self.iface = max(self.links, key=lambda k: (
                self.links[k]["saturated"], self.links[k]["peak"]))
        self.fix_selection()
        self.move_time(0)

    @property
    def slot(self):
        return self.span / self.columns

    @property
    def column(self):
        return min(self.columns - 1, max(0, int((self.cursor - self.view_start) / self.slot)))

    @property
    def link(self):
        return self.links.get((self.host, self.iface))

    def slot_at(self, column):
        start = self.view_start + column * self.slot
        return start, start + self.slot

    def at_cursor(self, link):
        return peak_in(link, *self.slot_at(self.column))

    def visible_hosts(self):
        return [h for h in self.hosts if self.filter.lower() in h.lower()]

    def ifaces(self, host=None):
        return sorted(i for h, i in self.links if h == (host or self.host))

    def top(self):
        shown = set(self.visible_hosts())

        def rank(link):
            now = self.at_cursor(link)
            key = (now[0] if now else -1, link["peak"], link["saturated"])[self.sort]
            return -key, link["host"], link["iface"]
        return sorted((v for (h, _), v in self.links.items() if h in shown), key=rank)

    def set_columns(self, columns):
        self.columns = max(1, columns)
        self.move_time(0)

    def fix_selection(self):
        hosts = self.visible_hosts()
        if self.host not in hosts:
            self.host = hosts[0] if hosts else None
        ifaces = self.ifaces() if self.host else []
        if self.iface not in ifaces:
            # Land on the busiest interface of a newly selected host.
            self.iface = max(ifaces, key=lambda i: self.links[self.host, i]["peak"], default=None)

    def items(self):
        """(rows, selected index) of the focused pane."""
        if PANES[self.pane] == "hosts":
            rows, current = self.visible_hosts(), self.host
        elif PANES[self.pane] == "ifaces":
            rows, current = self.ifaces() if self.host else [], self.iface
        else:
            rows, current = [(v["host"], v["iface"]) for v in self.top()], (self.host, self.iface)
        return rows, rows.index(current) if current in rows else 0

    def select(self, index):
        rows, _ = self.items()
        if not rows:
            return
        row = rows[max(0, min(len(rows) - 1, index))]
        if PANES[self.pane] == "hosts":
            self.host = row
        elif PANES[self.pane] == "ifaces":
            self.iface = row
        else:
            self.host, self.iface = row
        self.fix_selection()

    def move_time(self, columns):
        self.go(self.cursor + columns * self.slot)

    def go(self, when):
        """Put the cursor at a time and scroll the view just enough to show it."""
        if not self.report:
            return
        start, end = self.report["start"], self.report["end"]
        half = self.slot / 2
        self.cursor = min(end - half, max(start + half, when))
        self.view_start = min(self.cursor - half, max(self.cursor + half - self.span, self.view_start))
        self.view_start = min(end - self.span, max(start, self.view_start))

    def zoom(self, factor):
        if not self.report:
            return
        total = self.report["end"] - self.report["start"]
        share = (self.cursor - self.view_start) / self.span
        self.span = min(total, max(min(60.0, total), self.span * factor))
        self.view_start = self.cursor - share * self.span
        self.go(self.cursor)

    def jump_event(self, direction, any_host):
        if not self.report:
            return False
        shown = set(self.visible_hosts())
        events = [e for e in self.report["events"] if (
            e["host"] in shown if any_host else (e["host"], e["iface"]) == (self.host, self.iface))]
        # Compare whole slots, so repeating the key always leaves the current event.
        lo, hi = self.slot_at(self.column)
        if any_host:
            # Several hosts can saturate in one slot: step through them in order.
            order = [(e["start"], e["host"], e["iface"]) for e in events]
            here = [i for i, e in enumerate(events) if lo <= e["start"] < hi
                    and (e["host"], e["iface"]) == (self.host, self.iface)]
            ranked = sorted(range(len(events)), key=order.__getitem__)
            if here:
                spots = [ranked.index(i) for i in here]
                spot = max(spots) + 1 if direction > 0 else min(spots) - 1
                found = events[ranked[spot]] if 0 <= spot < len(ranked) else None
            else:
                pool = [i for i in ranked if (events[i]["start"] >= lo if direction > 0
                                              else events[i]["start"] < hi)]
                found = events[pool[0 if direction > 0 else -1]] if pool else None
        else:
            pool = [e for e in events if (e["start"] >= hi if direction > 0 else e["start"] < lo)]
            found = pool[0 if direction > 0 else -1] if pool else None
        if not found:
            return False
        self.host, self.iface = found["host"], found["iface"]
        self.go(found["start"] + min(self.slot, found["seconds"]) / 2)
        return True


class Collector(threading.Thread):
    """Collects in the background so the keys never wait for the network."""

    def __init__(self, args, refresh):
        super().__init__(daemon=True)
        self.args, self.refresh = args, refresh
        self.wake, self.lock = threading.Event(), threading.Lock()
        self.result, self.error, self.busy = None, None, True
        self.changed = False  # the time filter changed since the last report shown

    def run(self):
        while True:
            with self.lock:
                args, self.busy = self.args, True
            try:
                report, error = collect(args), None
            except Exception as exc:  # shown in the footer; the UI must survive
                report, error = None, str(exc) or repr(exc)
            with self.lock:
                if args is not self.args:  # the filter changed meanwhile
                    self.wake.clear()
                    continue
                self.result, self.error, self.busy = report, error, False
            self.wake.wait(self.refresh or None)
            self.wake.clear()

    def filter(self, **changes):
        """Collect again with different time options."""
        with self.lock:
            self.args = argparse.Namespace(**{**vars(self.args), **changes})
            self.result, self.error, self.busy, self.changed = None, None, True, True
        self.wake.set()

    def take(self):
        """(new report or None, whether it answers a changed filter)"""
        with self.lock:
            report, self.result = self.result, None
            changed = self.changed
            if report:
                self.changed = False
        return report, changed


def clock(ts, seconds=False):
    return time.strftime("%b %d %H:%M:%S" if seconds else "%b %d %H:%M", time.localtime(ts))


def duration(seconds):
    if seconds < 60:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f}m" if seconds < 3600 else f"{seconds / 3600:.1f}h"


class Screen:
    def __init__(self, win, model, collector):
        self.win, self.m, self.collector = win, model, collector
        self.count = self.pending = ""
        self.prompt = None  # (kind, text) while typing / or :
        self.overlay = None
        self.message = ""
        curses.curs_set(0)
        curses.use_default_colors()
        for pair, color in ((GOOD, curses.COLOR_GREEN), (WARN, curses.COLOR_YELLOW),
                            (CRIT, curses.COLOR_RED), (DIM, curses.COLOR_BLUE),
                            (HEAD, curses.COLOR_CYAN)):
            curses.init_pair(pair, color, -1)
        win.timeout(250)

    def put(self, y, x, text, attr=0, width=None):
        """Write clipped, printable text. Names come from remote hosts."""
        height, cols = self.win.getmaxyx()
        room = cols - x if width is None else min(width, cols - x)
        if not 0 <= y < height or room <= 0:
            return
        text = "".join(c if c.isprintable() else "?" for c in text)[:room]
        try:
            self.win.addstr(y, x, text, attr)
        except curses.error:
            pass  # curses always objects to the bottom-right cell

    def color(self, util):
        t = self.m.threshold
        return curses.color_pair(CRIT) | curses.A_BOLD if util >= t else curses.color_pair(
            WARN if util >= t * 0.75 else GOOD)

    def box(self, y, x, h, w, title, focused=False):
        attr = curses.color_pair(HEAD) | curses.A_BOLD if focused else curses.color_pair(DIM)
        self.put(y, x, "╭" + "─" * (w - 2) + "╮", attr)
        for i in range(1, h - 1):
            self.put(y + i, x, "│", attr)
            self.put(y + i, x + w - 1, "│", attr)
        self.put(y + h - 1, x, "╰" + "─" * (w - 2) + "╯", attr)
        self.put(y, x + 2, f" {title} ", attr | curses.A_BOLD, w - 4)

    def rows(self, y, x, h, w, rows, selected, focused, draw):
        """Scrolling list; draw(row, y, attr) paints one line."""
        first = max(0, min(selected - h // 2, len(rows) - h))
        for i, row in enumerate(rows[first:first + h]):
            attr = 0
            if first + i == selected:
                attr = curses.A_REVERSE if focused else curses.A_BOLD | curses.A_UNDERLINE
                self.put(y + i, x, " " * w, attr)
            draw(row, y + i, attr)

    def percent(self, y, x, value, attr):
        """Seven-column utilisation, e.g. ' 97.0%'."""
        if value is None:
            self.put(y, x, f"{'--':>7}", attr)
        else:
            self.put(y, x, f"{value:6.1f}%", attr | self.color(value))

    def draw(self):
        self.win.erase()
        height, cols = self.win.getmaxyx()
        if height < 20 or cols < 76:
            self.put(0, 0, f"Need at least 76x20, have {cols}x{height}. q quits.")
            self.win.refresh()
            return
        m, left = self.m, 28
        m.set_columns(cols - left - 7)
        top_h = max(6, height // 3)
        body = height - 2 - top_h
        self.header(cols)
        if m.report:
            iface_h = max(4, min(body // 2, len(m.ifaces()) + 2))
            self.host_pane(1, 0, body - iface_h, left)
            self.iface_pane(1 + body - iface_h, 0, iface_h, left)
            self.graph(1, left, body, cols - left)
            self.top_pane(1 + body, 0, top_h, cols)
        elif self.collector.busy:
            self.put(height // 2, 4, "Collecting sar data…")
        self.footer(height - 1, cols)
        if self.overlay:
            self.draw_overlay(height, cols)
        self.win.refresh()

    def header(self, cols):
        m = self.m
        self.put(0, 1, "sar-top", curses.color_pair(HEAD) | curses.A_BOLD)
        if m.report:
            r = m.report
            slot = f"  daily {r['slot']}" if r["slot"] else ""
            self.put(0, 10, f"{clock(r['start'])} to {clock(r['end'])}{slot}   saturated at "
                            f"{m.threshold:g}%   {len(r['events'])} events")
            if r["simulated"]:
                self.put(0, cols - 17, " SIMULATED DATA ", curses.color_pair(WARN) | curses.A_REVERSE)

    def footer(self, y, cols):
        c = self.collector
        if self.prompt:
            kind, typed = self.prompt
            hint = {"date ": "2026-12-30 | today | yesterday | 2026-12-28..2026-12-30",
                    "time ": "09:00-18:00"}.get(kind, "") if not typed else ""
            self.put(y, 0, f"{kind}{typed}▏", curses.A_BOLD)
            return self.put(y, len(kind) + 2, hint, curses.color_pair(DIM))
        if c.error:
            return self.put(y, 1, "Collection failed: " + c.error, curses.color_pair(CRIT))
        text = self.message or ("Tab pane  j/k select  h/l time  n/N saturation  +/- zoom  "
                                "d date  t time  / host  ? help  q quit")
        self.put(y, 1, text, curses.color_pair(DIM) if not self.message else curses.A_BOLD)
        notes = (["collecting…"] if c.busy else []) + (
            [f"! {len(self.m.problems)} problem(s)"] if self.m.problems else [])
        note = " " + "  ".join(notes) + " "
        if notes:
            self.put(y, cols - len(note) - 1, note, curses.color_pair(WARN) | curses.A_BOLD)

    def host_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "hosts"
        self.box(y, x, h, w, "Hosts" + (f" /{m.filter}" if m.filter else ""), focused)
        hosts = m.visible_hosts()

        def draw(host, row, attr):
            self.put(row, x + 2, host, attr, w - 12)
            values = [v[0] for v in (m.at_cursor(m.links[host, i]) for i in m.ifaces(host)) if v]
            self.percent(row, x + w - 9, max(values, default=None), attr)
        self.rows(y + 1, x + 1, h - 2, w - 2, hosts,
                  hosts.index(m.host) if m.host in hosts else 0, focused, draw)

    def iface_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "ifaces"
        self.box(y, x, h, w, "Interfaces", focused)
        ifaces = m.ifaces() if m.host else []
        if not ifaces:
            return self.put(y + 1, x + 2, "none measured, press !", 0, w - 4)

        def draw(iface, row, attr):
            self.put(row, x + 2, iface, attr, w - 12)
            now = m.at_cursor(m.links[m.host, iface])
            self.percent(row, x + w - 9, now[0] if now else None, attr)
        self.rows(y + 1, x + 1, h - 2, w - 2, ifaces, ifaces.index(m.iface), focused, draw)

    def graph(self, y, x, h, w):
        m, link = self.m, self.m.link
        self.box(y, x, h, w, f"{m.host} · {m.iface}" if link else "No link selected")
        if not link:
            return
        lo, hi = m.slot_at(m.column)
        now = m.at_cursor(link)
        speed = link["speed"]
        label = "" if not speed else f"  of {speed / 1000:g} Gbit/s" if speed >= 1000 else f"  of {speed} Mbit/s"
        if now:
            self.put(y + 1, x + 2, f"{now[0]:.1f}%", self.color(now[0]) | curses.A_BOLD)
            state = "SATURATED" if now[0] >= m.threshold else "utilisation"
            self.put(y + 1, x + 9, f"{state}  RX {now[1]:.1f}%  TX {now[2]:.1f}%{label}"
                                   f"  drops {now[3]:g}/s", 0, w - 11)
        else:
            self.put(y + 1, x + 2, "no data at the cursor")
        # Two halves per column, each showing the peak of its half slot.
        halves = [peak_in(link, m.view_start + i * m.slot / 2, m.view_start + (i + 1) * m.slot / 2)
                  for i in range(m.columns * 2)]
        rows = (h - 5) // 2
        gx = x + 6
        for part, (name, field) in enumerate((("RX", 1), ("TX", 2))):
            gy = y + 2 + part * rows
            self.put(gy, x + 1, "100%", curses.color_pair(DIM))
            if rows > 2:
                self.put(gy + 1, x + 1, name, curses.A_BOLD)
            self.put(gy + rows - 1, x + 1, "  0%", curses.color_pair(DIM))
            for col in range(m.columns):
                pair = [v[field] if v else None for v in halves[col * 2:col * 2 + 2]]
                have = [v for v in pair if v is not None]
                attr = self.color(max(have)) if have else curses.color_pair(DIM)
                if col == m.column:
                    attr |= curses.A_REVERSE
                for row in range(rows):
                    self.put(gy + rows - 1 - row, gx + col, braille(*pair, row, rows), attr)
        self.axis(y + 2 + rows * 2, gx)
        span = f" {clock(lo, True)} to {clock(hi, True)[7:]} "
        self.put(y + h - 1, x + w - len(span) - 2, span, curses.A_BOLD)
        self.put(y + h - 1, x + 2, f" view {duration(m.span)} ", curses.color_pair(DIM))

    def axis(self, y, x):
        m = self.m
        for col in range(0, m.columns - 11, 18):
            self.put(y, x + col, "╵" + clock(m.slot_at(col)[0]), curses.color_pair(DIM))

    def top_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "top"
        self.box(y, x, h, w, f"Top links by {SORTS[m.sort]}", focused)
        name_w = max(12, min(24, w - 76))
        bar_x = name_w + 14
        bar_w = max(4, w - bar_x - 46)
        self.put(y + 1, 2, "HOST", curses.A_BOLD)
        self.put(y + 1, name_w + 3, "IFACE", curses.A_BOLD)
        self.put(y + 1, bar_x + bar_w,
                 f"{'UTIL':>8}{'RX':>8}{'TX':>8}{'PEAK':>8}{'SATURATED':>11}", curses.A_BOLD)
        top = m.top()
        selected = next((i for i, v in enumerate(top) if v is m.link), 0)

        def draw(link, row, attr):
            now = m.at_cursor(link)
            self.put(row, 2, link["host"], attr, name_w)
            self.put(row, name_w + 3, link["iface"], attr, 10)
            if now:
                filled = round(min(100, now[0]) / 100 * bar_w)
                self.put(row, bar_x, "■" * filled, attr | self.color(now[0]))
            for i, value in enumerate((now or (None,) * 4)[:3] + (link["peak"],)):
                self.percent(row, bar_x + bar_w + 1 + i * 8, value, attr)
            self.put(row, bar_x + bar_w + 32, f"{duration(link['saturated']):>11}", attr)
        self.rows(y + 2, 1, h - 3, w - 2, top, selected, focused, draw)

    def draw_overlay(self, height, cols):
        title, lines = self.overlay
        lines = lines[:height - 4]
        w = min(cols - 4, max(len(s) for s in lines + [title]) + 6)
        h = len(lines) + 2
        y, x = (height - h) // 2, (cols - w) // 2
        for i in range(h):
            self.put(y + i, x, " " * w)
        self.box(y, x, h, w, title, True)
        for i, line in enumerate(lines):
            self.put(y + 1 + i, x + 2, line, 0, w - 4)

    def typed(self, key):
        """Handle a key while the / or : prompt is open. Returns False to quit."""
        kind, text = self.prompt
        if key == "\x1b":
            self.prompt = None
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.prompt = None
            if kind == "/":
                self.m.filter = text
                if not self.m.visible_hosts():
                    self.m.filter, self.message = "", f"No host matches {text!r}"
                self.m.fix_selection()
            elif kind in ("date ", "time "):
                self.set_time(kind, text.strip())
            elif text in ("q", "q!", "qa"):
                return False
            elif text:
                self.message = f"Unknown command: {text}"
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.prompt = (kind, text[:-1]) if text else None
        elif isinstance(key, str) and key.isprintable():
            self.prompt = (kind, text + key)
        return True

    def set_time(self, kind, text):
        """Apply the d or t prompt; empty text clears that filter."""
        try:
            if kind == "date ":
                self.collector.filter(date=parse_dates(text) if text else None,
                                      start=None, end=None)
            else:
                self.collector.filter(slot=parse_slot(text) if text else None)
        except argparse.ArgumentTypeError as exc:
            self.message = f"Not changed: {exc}"

    def key(self, key):
        """Apply one key press. Returns False to quit."""
        m = self.m
        if key == curses.KEY_RESIZE:
            return True
        if self.prompt:
            return self.typed(key)
        if self.overlay:
            self.overlay = None
            return True
        self.message = ""
        if isinstance(key, str) and key.isdecimal() and key.isascii() and (key != "0" or self.count):
            self.count = (self.count + key)[:5]
            return True
        n, self.count = int(self.count or 1), ""
        first, self.pending = self.pending, ""
        if key == "q":
            return False
        if key in ("j", curses.KEY_DOWN):
            m.select(m.items()[1] + n)
        elif key in ("k", curses.KEY_UP):
            m.select(m.items()[1] - n)
        elif key == "g":
            if first == "g":
                m.select(0)
            else:
                self.pending = "g"
        elif key == "G":
            m.select(len(m.items()[0]) - 1)
        elif key == "\t":
            m.pane = (m.pane + 1) % len(PANES)
        elif key == curses.KEY_BTAB:
            m.pane = (m.pane - 1) % len(PANES)
        elif not m.report and key in ("h", "l", "H", "L", "0", "$", curses.KEY_LEFT, curses.KEY_RIGHT):
            pass
        elif key in ("h", curses.KEY_LEFT):
            m.move_time(-n)
        elif key in ("l", curses.KEY_RIGHT):
            m.move_time(n)
        elif key in ("H", "L"):
            m.move_time(10 * n * (1 if key == "L" else -1))
        elif key == "0":
            m.go(m.report["start"])
        elif key == "$":
            m.go(m.report["end"])
        elif key in ("n", "N", "]", "["):
            for _ in range(n):
                if not m.jump_event(1 if key in "n]" else -1, key in "[]"):
                    where = "on any shown host" if key in "[]" else "on this interface"
                    self.message = f"No {'later' if key in 'n]' else 'earlier'} saturation {where}"
                    break
        elif key in ("+", "="):
            m.zoom(0.5 ** min(n, 30))
        elif key == "-":
            m.zoom(2.0 ** min(n, 30))
        elif key == "s":
            m.sort = (m.sort + 1) % len(SORTS)
        elif key == "r":
            self.collector.wake.set()
        elif key in ("d", "t"):
            self.prompt = ("date " if key == "d" else "time ", "")
        elif key in ("/", ":"):
            self.prompt = (key, "")
        elif key == "\x1b":
            m.filter = ""
            m.fix_selection()
        elif key == "!":
            self.overlay = ("Collection problems", m.problems or ["None. Every host answered."])
        elif key == "?":
            self.overlay = ("Help, any key closes", HELP.split("\n"))
        return True

    def run(self):
        while True:
            report, changed = self.collector.take()
            if report:
                self.m.load(report, changed)
            self.draw()
            try:
                key = self.win.get_wch()
            except curses.error:  # no key within the timeout
                continue
            if not self.key(key):
                return


def main():
    ap = argparse.ArgumentParser(
        description=__doc__ + "\nKeys:\n" + HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    add_source_args(ap)
    ap.add_argument("--refresh", type=float, default=60,
                    help="seconds between collections, 0 for never (default 60)")
    args = ap.parse_args()
    if not (args.config or args.sadf or args.demo):
        ap.error("give --config, --sadf or --demo")
    if args.refresh < 0:
        ap.error("--refresh cannot be negative")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        ap.error("needs an interactive terminal; use sar_saturation.py for a report file")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    collector = Collector(args, args.refresh)
    collector.start()
    try:
        curses.wrapper(lambda win: Screen(win, Model(args.threshold), collector).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
