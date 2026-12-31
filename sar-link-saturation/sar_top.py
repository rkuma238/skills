#!/usr/bin/env python3
"""btop-style terminal view of sar data across hosts, with vi keys.

  sar_top.py --config hosts.json --since 24h
  sar_top.py --config hosts.json --metric disk     (skip the start menu)
  sar_top.py --config hosts.json --metric disk --host db01 --item sda \\
             --date 2026-12-28..2026-12-30 --slot 09:00-18:00 --threshold 70 --over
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

from sar_agent import METRICS
from sar_saturation import add_source_args, collect, describe_dates, fmt, parse_dates, parse_slot

HELP = """\
 START      j k Enter         pick what to look at   m Backspace   back to it

 PANES      Tab / Shift-Tab   next / previous pane (Hosts, Items, Top)
            j k               move down / up         gg G          first / last
            v V               next / previous pair of graphs

 TIMELINE   h l H L           move the time cursor by 1 or 10 columns
            0 $               start / end of range
            n N               next / previous time this item was over the limit
            ] [               the same, on any host
            + -               zoom in / out around the cursor

 FILTERS    f                 all filters in one panel
            /text  i          filter by host name / item name
            d t               date / daily time slot
            o                 only show what went over the limit
            Esc               clear host, item and "only over" filters

 OTHER      s                 sort Top by: at cursor, peak, time over
            !                 collection problems    r   refresh now
            ?                 this help              q   quit  (also :q)

 A number before a movement repeats it: 5j, 20l."""
PANES = ("hosts", "items", "top")
SORTS = ("value at cursor", "peak", "time over limit")
# Filter panel rows: (key in Screen.filter_text, label, example)
FILTERS = (("host", "Host", "db   or   web01,web02"),
           ("item", "Item", "eth0   or   sda,sdb   or   /var"),
           ("date", "Date", "2026-12-30, yesterday, 2026-12-28..2026-12-30"),
           ("slot", "Daily time slot", "09:00-18:00"),
           ("limit", "Limit", "90   (empty: the default for this parameter)"),
           ("over", "Only over limit", "Enter switches it"))
# Braille dots, bottom to top, for the left and right half of a cell.
DOTS = ((0x40, 0x04, 0x02, 0x01), (0x80, 0x20, 0x10, 0x08))
GOOD, WARN, CRIT, DIM, HEAD = 1, 2, 3, 4, 5


def matches(text, name, names):
    """Whether a name passes a filter: comma-separated parts of names, any may match.

    A part that is somebody's full name means just that one, so "eth1" skips "eth10".
    """
    terms = [t.strip().lower() for t in text.split(",") if t.strip()]
    name = name.lower()
    return not terms or any(t == name or (t in name and t not in names) for t in terms)


def higher(a, b):
    return b if a is None else a if b is None else max(a, b)


def peak_in(link, start, end):
    """Highest value of each field over samples overlapping [start, end), or None."""
    points, best = link["points"], None
    for i in range(bisect_right(link["times"], start), len(points)):
        ts, interval, *values = points[i]
        if ts - interval >= end:
            break
        best = values if best is None else list(map(higher, best, values))
    return best


def braille(left, right, row, rows, top=100):
    """One graph cell. left/right are values or None, top is full height; row 0 is the bottom."""
    code = 0
    for dots, value in zip(DOTS, (left, right)):
        if value is None:
            continue
        height = max(1, round(min(value, top) / top * rows * 4))  # 0% still shows as data
        for k in range(4):
            if height > row * 4 + k:
                code |= dots[k]
    return chr(0x2800 + code)


class Model:
    """Everything the screen shows, without any curses in it."""

    def __init__(self):
        self.report = None
        self.threshold, self.spec = None, None
        self.links, self.hosts, self.problems = {}, [], []
        self.names = set(), set()  # every item and host name, lower case
        self.host = self.item = None
        self.pane, self.sort, self.page = 0, 0, 0
        self.host_filter, self.item_filter, self.over_only = "", "", False
        self.cursor = self.view_start = self.span = self.newest = 0.0
        self.columns = 60

    def load(self, report, reset=False):
        """Show a report. reset forgets the old view, for a new time filter."""
        old = None if reset else self.report
        at_end = old is None or self.cursor >= self.newest - 1.5 * self.slot
        full = old is None or self.span >= (old["end"] - old["start"]) * 0.999
        if self.report is None or self.report["metric"] != report["metric"]:
            self.page = 0
        self.report = report
        self.threshold, self.spec = report["threshold"], report["spec"]
        self.links, events = {}, {}
        for e in report["events"]:
            events.setdefault((e["host"], e["item"]), []).append(e)
        for link in report["links"]:
            mine = events.get((link["host"], link["item"]), [])
            self.links[link["host"], link["item"]] = {
                **link, "times": [p[0] for p in link["points"]],
                "peak": max(p[2] for p in link["points"]),
                "over": sum(e["seconds"] for e in mine)}
        self.problems = [f"{f['host']}: not collected. {f['error']}" for f in report["failed"]]
        self.problems += [f"{w['host']}: {w['error']}" for w in report["warnings"]]
        self.hosts = sorted({h for h, _ in self.links}
                            | {p["host"] for p in report["failed"] + report["warnings"]})
        self.names = {i.lower() for _, i in self.links}, {h.lower() for h in self.hosts}
        # Just inside the newest sample: the range usually ends a little after it.
        self.newest = max((v["times"][-1] for v in self.links.values()), default=report["end"]) - 0.01
        total = report["end"] - report["start"]
        self.span = total if full else min(self.span, total)
        if at_end:
            self.cursor = self.newest
        shown = [k for k in self.links if self.shown(k)]
        if self.link is None and (self.host is None or reset) and shown:  # open on the worst one
            self.host, self.item = max(shown, key=lambda k: (
                self.links[k]["over"], self.links[k]["peak"]))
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
        return self.links.get((self.host, self.item))

    def slot_at(self, column):
        start = self.view_start + column * self.slot
        return start, start + self.slot

    def at_cursor(self, link):
        return peak_in(link, *self.slot_at(self.column))

    @property
    def pages(self):
        """Pairs of field numbers to graph together."""
        fields = list(range(self.spec["start"], len(self.spec["fields"])))
        return [fields[i:i + 2] for i in range(0, len(fields), 2)]

    def shown(self, key):
        """Whether an item passes the name and over-limit filters."""
        host, item = key
        return (self.host_shown(host)
                and matches(self.item_filter, item, self.names[0])
                and (not self.over_only or self.links[key]["over"] > 0))

    def host_shown(self, host):
        return matches(self.host_filter, host, self.names[1])

    def visible_hosts(self):
        # Hosts without data stay listed, unless a filter asks about their items.
        busy = {h for h, i in self.links if self.shown((h, i))}
        if self.item_filter or self.over_only:
            return sorted(busy)
        return [h for h in self.hosts if self.host_shown(h)]

    def item_names(self, host=None):
        return sorted((i for h, i in self.links if h == (host or self.host) and self.shown((h, i))),
                      key=lambda i: (len(i), i) if i.isdecimal() else (0, i))

    def top(self):
        def rank(link):
            now = self.at_cursor(link)
            key = (now[0] if now else -1, link["peak"], link["over"])[self.sort]
            return -key, link["host"], link["item"]
        return sorted((v for k, v in self.links.items() if self.shown(k)), key=rank)

    def set_columns(self, columns):
        self.columns = max(1, columns)
        self.move_time(0)

    def fix_selection(self):
        hosts = self.visible_hosts()
        if self.host not in hosts:
            self.host = hosts[0] if hosts else None
        names = self.item_names() if self.host else []
        if self.item not in names:
            # Land on the busiest item of a newly selected host.
            self.item = max(names, key=lambda i: self.links[self.host, i]["peak"], default=None)

    def items(self):
        """(rows, selected index) of the focused pane."""
        if PANES[self.pane] == "hosts":
            rows, current = self.visible_hosts(), self.host
        elif PANES[self.pane] == "items":
            rows, current = self.item_names() if self.host else [], self.item
        else:
            rows, current = [(v["host"], v["item"]) for v in self.top()], (self.host, self.item)
        return rows, rows.index(current) if current in rows else 0

    def select(self, index):
        rows, _ = self.items()
        if not rows:
            return
        row = rows[max(0, min(len(rows) - 1, index))]
        if PANES[self.pane] == "hosts":
            self.host = row
        elif PANES[self.pane] == "items":
            self.item = row
        else:
            self.host, self.item = row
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
        events = [e for e in self.report["events"] if (
            self.shown((e["host"], e["item"])) if any_host else (e["host"], e["item"]) == (self.host, self.item))]
        # Compare whole slots, so repeating the key always leaves the current event.
        lo, hi = self.slot_at(self.column)
        if any_host:
            # Several hosts can saturate in one slot: step through them in order.
            order = [(e["start"], e["host"], e["item"]) for e in events]
            here = [i for i, e in enumerate(events) if lo <= e["start"] < hi
                    and (e["host"], e["item"]) == (self.host, self.item)]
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
        self.host, self.item = found["host"], found["item"]
        self.go(found["start"] + min(self.slot, found["seconds"]) / 2)
        return True


class Collector(threading.Thread):
    """Collects in the background so the keys never wait for the network."""

    def __init__(self, args, refresh):
        super().__init__(daemon=True)
        self.args, self.refresh, self.cache = args, refresh, {}
        self.wake, self.lock = threading.Event(), threading.Lock()
        self.result, self.error, self.busy = None, None, args.metric is not None
        self.changed = False  # the time filter changed since the last report shown

    def run(self):
        while True:
            with self.lock:
                args = self.args
                self.busy = args.metric is not None
            if args.metric is None:  # still in the start menu
                self.wake.wait()
                self.wake.clear()
                continue
            try:
                report, error = collect(args, self.cache), None
            except Exception as exc:  # shown in the footer; the UI must survive
                report, error = None, str(exc) or repr(exc)
            with self.lock:
                if args is not self.args:  # the filter changed meanwhile
                    self.wake.clear()
                    continue
                self.result, self.error, self.busy = report, error, False
            self.wake.wait(self.refresh or None)
            self.wake.clear()

    def change(self, reset=True, **options):
        """Collect again with different options. reset: the old view no longer applies."""
        with self.lock:
            self.args = argparse.Namespace(**{**vars(self.args), **options})
            self.result, self.error = None, None
            self.busy = self.args.metric is not None
            self.changed = self.changed or reset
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
        self.prompt = None  # (kind, text) while typing
        self.overlay = None
        self.menu = collector.args.metric is None
        self.choice = 0 if self.menu else list(METRICS).index(collector.args.metric)
        self.summaries = {}  # metric -> what was found the last time it was open
        self.panel = None  # selected row while the filter panel is open
        self.date_text = describe_dates(collector.args)
        # A limit in other units makes no sense, so it only follows the user between % metrics.
        self.limit = collector.args.threshold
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

    def color(self, value):
        """Colour of a headline value, against the limit if there is one."""
        t = self.m.threshold
        if t is None:
            return curses.color_pair(HEAD)
        return curses.color_pair(CRIT) | curses.A_BOLD if value >= t else curses.color_pair(
            WARN if value >= t * 0.75 else GOOD)

    def field_color(self, values, field):
        """Parts of the headline are judged by themselves, other fields follow it."""
        own = field in self.m.spec["parts"] and self.m.spec["fields"][field][1] == "%"
        value = values[field] if own else values[0]
        return self.color(value or 0)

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

    def value(self, y, x, values, field, attr, width=9):
        """One right-aligned value of a slot."""
        text = fmt(values[field], self.m.spec["fields"][field][1]) if values else "--"
        color = self.field_color(values, field) if values and values[field] is not None else 0
        self.put(y, x + max(0, width - len(text)), text, attr | color)

    @property
    def ready(self):
        return self.m.report and self.m.report["metric"] == self.collector.args.metric

    def draw(self):
        self.win.erase()
        height, cols = self.win.getmaxyx()
        if height < 20 or cols < 76:
            self.put(0, 0, f"Need at least 76x20, have {cols}x{height}. q quits.")
            self.win.refresh()
            return
        m, left = self.m, 30
        m.set_columns(cols - left - 9)
        self.header(cols)
        if self.menu:
            self.draw_menu(height, cols)
        elif self.ready:
            top_h = max(6, height // 3)
            body = height - 2 - top_h
            item_h = max(4, min(body // 2, len(m.item_names()) + 2))
            self.host_pane(1, 0, body - item_h, left)
            self.item_pane(1 + body - item_h, 0, item_h, left)
            self.graph(1, left, body, cols - left)
            self.top_pane(1 + body, 0, top_h, cols)
        elif self.collector.busy:
            self.put(height // 2, 4, f"Collecting {METRICS[self.collector.args.metric]['title']} data…")
        self.footer(height - 1, cols)
        if self.panel is not None:
            self.draw_panel(height, cols)
        if self.overlay:
            self.draw_overlay(height, cols)
        self.win.refresh()

    def draw_menu(self, height, cols):
        h, w = min(height - 3, len(METRICS) + 4), min(cols - 4, 104)
        y, x = 1 + max(0, (height - 3 - h) // 2), (cols - w) // 2
        self.box(y, x, h, w, "What do you want to look at?", True)

        def draw(name, row, attr):
            spec = METRICS[name]
            self.put(row, x + 3, spec["title"], attr | curses.A_BOLD, 22)
            seen = self.summaries.get(name)
            text, color = seen or (spec["about"], 0)
            self.put(row, x + 26, text, attr | color, w - 28)
        self.rows(y + 2, x + 1, h - 4, w - 2, list(METRICS), self.choice, True, draw)

    def header(self, cols):
        m, args = self.m, self.collector.args
        self.put(0, 1, "sar-top", curses.color_pair(HEAD) | curses.A_BOLD)
        if self.menu:
            days = self.date_text and f"  date {self.date_text}"
            slot = args.slot and f"  daily {args.slot[0]:%H:%M}-{args.slot[1]:%H:%M}"
            self.put(0, 10, f"{len(METRICS)} parameters{days or ''}{slot or ''}")
        elif self.ready:
            r = m.report
            slot = f"  daily {r['slot']}" if r["slot"] else ""
            limit = "no limit" if m.threshold is None else (
                f"limit {fmt(m.threshold, m.spec['fields'][0][1])}   {len(r['events'])} events")
            title = m.spec["title"]
            self.put(0, 10, title, curses.A_BOLD)
            self.put(0, 12 + len(title), f"{clock(r['start'])} to {clock(r['end'])}{slot}   {limit}")
        if args.demo:
            self.put(0, cols - 17, " SIMULATED DATA ", curses.color_pair(WARN) | curses.A_REVERSE)

    def footer(self, y, cols):
        c = self.collector
        if self.prompt:
            kind, typed = self.prompt
            hint = ""
            if not typed and kind != ":":
                hint = next(example for key, _, example in FILTERS if key == kind)
            label = kind if kind == ":" else f"{kind}: "
            self.put(y, 0, f"{label}{typed}▏", curses.A_BOLD)
            return self.put(y, len(label) + 2, hint, curses.color_pair(DIM))
        if c.error:
            return self.put(y, 1, "Collection failed: " + c.error, curses.color_pair(CRIT))
        keys = ("j/k select  Enter open  d date  t time  ? help  q quit" if self.menu else
                "m menu  Tab pane  j/k select  h/l time  n/N over limit  v graphs  f filter  ? help")
        self.put(y, 1, self.message or keys, curses.A_BOLD if self.message else curses.color_pair(DIM))
        if self.menu:
            return
        notes = (["collecting…"] if c.busy else []) + (
            [f"! {len(self.m.problems)} problem(s)"] if self.m.problems else [])
        note = " " + "  ".join(notes) + " "
        if notes:
            self.put(y, cols - len(note) - 1, note, curses.color_pair(WARN) | curses.A_BOLD)

    def host_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "hosts"
        self.box(y, x, h, w, "Hosts" + (f" /{m.host_filter}" if m.host_filter else "")
                 + (" over limit" if m.over_only else ""), focused)
        hosts = m.visible_hosts()
        if not hosts:
            return self.put(y + 1, x + 2, "none match the filters", 0, w - 4)

        def draw(host, row, attr):
            self.put(row, x + 2, host, attr, w - 14)
            worst = max((v for v in (m.at_cursor(m.links[host, i]) for i in m.item_names(host)) if v),
                        key=lambda v: v[0], default=None)
            self.value(row, x + w - 11, worst, 0, attr)
        self.rows(y + 1, x + 1, h - 2, w - 2, hosts,
                  hosts.index(m.host) if m.host in hosts else 0, focused, draw)

    def item_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "items"
        self.box(y, x, h, w, m.spec["items"][0].upper() + m.spec["items"][1:]
                 + (f" /{m.item_filter}" if m.item_filter else ""), focused)
        names = m.item_names() if m.host else []
        if not names:
            text = "no data, press !" if m.host else ""
            return self.put(y + 1, x + 2, text, 0, w - 4)

        def draw(item, row, attr):
            self.put(row, x + 2, item, attr, w - 14)
            self.value(row, x + w - 11, m.at_cursor(m.links[m.host, item]), 0, attr)
        self.rows(y + 1, x + 1, h - 2, w - 2, names, names.index(m.item), focused, draw)

    def graph(self, y, x, h, w):
        m, link = self.m, self.m.link
        self.box(y, x, h, w, f"{m.host} · {m.item}" if link else "Nothing selected")
        if not link:
            return
        fields, page = m.spec["fields"], m.pages[m.page % len(m.pages)]
        lo, hi = m.slot_at(m.column)
        now = m.at_cursor(link)
        if now:
            text = fmt(now[0], fields[0][1])
            self.put(y + 1, x + 2, text, self.color(now[0]) | curses.A_BOLD)
            state = fields[0][0].lower()
            if m.threshold is not None and now[0] >= m.threshold:
                state = "OVER LIMIT"
            extra = m.spec["extra"]  # first, because narrow terminals cut the end off
            order = sorted(range(1, len(fields)), key=lambda f: (f != extra, f))
            rest = "  ".join(f"{fields[f][0]} {fmt(now[f], fields[f][1])}"
                             for f in order if now[f] is not None)
            speed = f"  of {fmt(link['speed'], 'Mbit/s')}" if link["speed"] else ""
            self.put(y + 1, x + 3 + len(text), f"{state}{speed}  {rest}", 0, w - 5 - len(text))
        else:
            self.put(y + 1, x + 2, "no data at the cursor")
        # Two halves per column, each showing the peak of its half slot.
        halves = [peak_in(link, m.view_start + i * m.slot / 2, m.view_start + (i + 1) * m.slot / 2)
                  for i in range(m.columns * 2)]
        rows = (h - 5) // len(page)
        gx = x + 8
        for part, field in enumerate(page):
            name, unit = fields[field]
            # Graphs in the same unit share a scale, so their heights compare.
            top = max((v[f] for v in halves if v for f in page
                       if fields[f][1] == unit and v[f] is not None), default=0)
            top = max(100, top) if unit == "%" else top or 1
            gy = y + 2 + part * rows
            self.put(gy, x + 1, f"{fmt(top, unit.split('/')[0]).replace('.0%', '%'):>6}",
                     curses.color_pair(DIM), 7)
            for i, word in enumerate(name.split()[:max(0, rows - 2)]):
                self.put(gy + 1 + i, x + 1, word, curses.A_BOLD, 7)
            self.put(gy + rows - 1, x + 1, f"{'0':>6}", curses.color_pair(DIM))
            for col in range(m.columns):
                cell = halves[col * 2:col * 2 + 2]
                pair = [v[field] if v else None for v in cell]
                have = [v for v in cell if v]
                worst = list(map(higher, *have)) if len(have) == 2 else have[0] if have else None
                attr = self.field_color(worst, field) if worst else curses.color_pair(DIM)
                if col == m.column:
                    attr |= curses.A_REVERSE
                for row in range(rows):
                    self.put(gy + rows - 1 - row, gx + col, braille(*pair, row, rows, top), attr)
        self.axis(y + 2 + rows * len(page), gx)
        span = f" {clock(lo, True)} to {clock(hi, True)[7:]} "
        self.put(y + h - 1, x + w - len(span) - 2, span, curses.A_BOLD)
        more = f"  graphs {m.page % len(m.pages) + 1}/{len(m.pages)}" if len(m.pages) > 1 else ""
        self.put(y + h - 1, x + 2, f" view {duration(m.span)}{more} ", curses.color_pair(DIM))

    def axis(self, y, x):
        m = self.m
        for col in range(0, m.columns - 11, 18):
            self.put(y, x + col, "╵" + clock(m.slot_at(col)[0]), curses.color_pair(DIM))

    def top_pane(self, y, x, h, w):
        m, focused = self.m, PANES[self.m.pane] == "top"
        spec = m.spec
        self.box(y, x, h, w, f"Top {spec['items']} by {SORTS[m.sort]}", focused)
        wide = w >= 110
        name_w, item_w = (24, 20) if wide else (12, 10)
        shown = [0] + [f for f in range(1, len(spec["fields"]))][:4 if wide else 2]
        bar_x = name_w + item_w + 5
        num_x = w - 3 - 10 * (len(shown) + 2)
        bar_w = max(0, num_x - bar_x - 1)
        self.put(y + 1, 2, "HOST", curses.A_BOLD)
        self.put(y + 1, name_w + 3, spec["item"].upper(), curses.A_BOLD, item_w)
        heads = [spec["fields"][f][0] for f in shown] + ["PEAK", "TIME OVER"]
        self.put(y + 1, num_x, "".join(f"{name:>10}" for name in heads), curses.A_BOLD)
        top = m.top()
        selected = next((i for i, v in enumerate(top) if v is m.link), 0)
        full = 100 if spec["fields"][0][1] == "%" else max((v["peak"] for v in top), default=0) or 1

        def draw(link, row, attr):
            now = m.at_cursor(link)
            self.put(row, 2, link["host"], attr, name_w)
            self.put(row, name_w + 3, link["item"], attr, item_w)
            if now:
                filled = round(min(full, now[0]) / full * bar_w)
                self.put(row, bar_x, "■" * filled, attr | self.color(now[0]))
            for i, field in enumerate(shown):
                self.value(row, num_x + i * 10, now, field, attr, 10)
            self.value(row, num_x + len(shown) * 10, [link["peak"]] * len(spec["fields"]), 0, attr, 10)
            over = "--" if m.threshold is None else duration(link["over"])
            self.put(row, num_x + len(shown) * 10 + 10, f"{over:>10}", attr)
        self.rows(y + 2, 1, h - 3, w - 2, top, selected, focused, draw)

    def filter_values(self):
        """What the filter panel shows for each row."""
        m, args = self.m, self.collector.args
        slot = f"{args.slot[0]:%H:%M}-{args.slot[1]:%H:%M}" if args.slot else ""
        limit = f"{args.threshold:g}" if args.threshold is not None else ""
        return {"host": m.host_filter or ",".join(args.host or ()), "item": m.item_filter, "date": self.date_text,
                "slot": slot, "limit": limit, "over": "yes" if m.over_only else ""}

    def draw_panel(self, height, cols):
        values = self.filter_values()
        w, h = min(cols - 4, 84), len(FILTERS) + 4
        y, x = (height - h) // 2, (cols - w) // 2
        for i in range(h):
            self.put(y + i, x, " " * w)
        self.box(y, x, h, w, "Filters", True)

        def draw(row, line, attr):
            key, label, example = row
            self.put(line, x + 3, label, attr)
            if values[key]:
                self.put(line, x + 21, values[key], attr | curses.A_BOLD, w - 23)
            else:
                self.put(line, x + 21, "e.g. " + example if key != "over" else "no", attr, w - 23)
        self.rows(y + 1, x + 1, len(FILTERS), w - 2, FILTERS, self.panel, True, draw)
        self.put(y + h - 2, x + 3, "j/k move   Enter edit   x clear   X clear all   Esc close",
                 curses.color_pair(DIM))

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
        """Handle a key while a prompt is open. Returns False to quit."""
        kind, text = self.prompt
        if key == "\x1b":
            self.prompt = None
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.prompt = None
            if kind != ":":
                self.set_filter(kind, text.strip())
            elif text in ("q", "q!", "qa"):
                return False
            elif text:
                self.message = f"Unknown command: {text}"
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.prompt = (kind, text[:-1]) if text else None
        elif isinstance(key, str) and key.isprintable():
            self.prompt = (kind, text + key)
        return True

    def set_filter(self, kind, text):
        """Apply one filter; empty text clears it."""
        m, change = self.m, self.collector.change
        try:
            if kind in ("host", "item"):
                name = kind + "_filter"
                before = getattr(m, name)
                if kind == "host" and self.collector.args.host:
                    # Started with --host: fetch the other hosts too, now they may be wanted.
                    m.host_filter = text
                    return change(reset=False, host=None)
                setattr(m, name, text)
                if self.ready and text and not m.top() and not (kind == "host" and m.visible_hosts()):
                    setattr(m, name, before)
                    self.message = f"Not changed: nothing matches {kind} {text!r}"
                m.fix_selection()
            elif kind == "date":
                change(date=parse_dates(text) if text else None, start=None, end=None)
                self.date_text = text
                self.summaries.clear()
            elif kind == "slot":
                change(slot=parse_slot(text) if text else None)
                self.summaries.clear()
            elif kind == "limit":
                value = float(text.rstrip("%")) if text else None
                if value is not None and not 0 < value < float("inf"):
                    raise ValueError
                self.limit = value
                change(reset=False, threshold=value)
        except argparse.ArgumentTypeError as exc:
            self.message = f"Not changed: {exc}"
        except ValueError:
            self.message = "Not changed: the limit must be a number above 0"

    def toggle_over(self):
        m = self.m
        if not m.over_only and m.threshold is None:
            self.message = "This parameter has no limit; set one with f"
            return
        m.over_only = not m.over_only
        if self.ready and m.over_only and not m.top():
            m.over_only = False
            self.message = "Nothing shown here went over the limit"
        m.fix_selection()

    def clear_view_filters(self):
        self.m.host_filter = self.m.item_filter = ""
        self.m.over_only = False
        if self.collector.args.host:
            self.collector.change(reset=False, host=None)
        self.m.fix_selection()

    def panel_key(self, key):
        """Keys while the filter panel is open."""
        kind = FILTERS[self.panel][0]
        self.message = ""
        if key in ("j", "\t", curses.KEY_DOWN):
            self.panel = min(len(FILTERS) - 1, self.panel + 1)
        elif key in ("k", curses.KEY_BTAB, curses.KEY_UP):
            self.panel = max(0, self.panel - 1)
        elif key in ("\n", "\r", " ", "l", curses.KEY_ENTER):
            if kind == "over":
                self.toggle_over()
            else:
                self.prompt = (kind, self.filter_values()[kind])
        elif key == "x":
            if kind != "over":
                self.set_filter(kind, "")
            elif self.m.over_only:
                self.toggle_over()
        elif key == "X":
            self.m.host_filter = self.m.item_filter = ""
            self.m.over_only = False
            self.limit, self.date_text = None, ""
            self.summaries.clear()
            self.collector.change(host=None, date=None, start=None, end=None, slot=None, threshold=None)
        elif key in ("\x1b", "f", "q"):
            self.panel = None

    def open_metric(self):
        name, args = list(METRICS)[self.choice], self.collector.args
        self.menu = False
        if name == args.metric:
            return
        first = args.metric is None
        percent = METRICS[name]["fields"][0][1] == "%"
        if not first:  # filters given at launch apply to the first one opened
            self.m.item_filter, self.m.over_only = "", False
        # Host, cursor and zoom stay, so one moment can be compared across parameters.
        self.collector.change(
            reset=False, metric=name,
            exclude=args.exclude if first else None,
            threshold=self.limit if percent or first else None)

    def menu_key(self, key, n, first):
        """Keys in the start menu."""
        last = len(METRICS) - 1
        if key in ("j", curses.KEY_DOWN):
            self.choice = min(last, self.choice + n)
        elif key in ("k", curses.KEY_UP):
            self.choice = max(0, self.choice - n)
        elif key == "g" and first == "g":
            self.choice = 0
        elif key == "g":
            self.pending = "g"
        elif key == "G":
            self.choice = last
        elif key in ("\n", "\r", "l", curses.KEY_ENTER, curses.KEY_RIGHT):
            self.open_metric()
        elif key in ("d", "t"):
            self.prompt = ("date" if key == "d" else "slot", "")
        elif key == ":":
            self.prompt = (":", "")
        elif key == "?":
            self.overlay = ("Help, any key closes", HELP.split("\n"))

    def summarise(self):
        """Remember what this metric looked like, for the start menu."""
        m, unit = self.m, self.m.spec["fields"][0][1]
        worst = max(m.links.values(), key=lambda v: (v["over"], v["peak"]), default=None)
        if not worst:
            text, color = "no data", curses.color_pair(WARN)
        else:
            where = f"{worst['host']} {worst['item']} {fmt(worst['peak'], unit)}"
            count = len(m.report["events"])
            text = f"{count} time(s) over the limit, worst {where}" if count else f"highest {where}"
            color = self.color(worst["peak"])
        self.summaries[m.report["metric"]] = (text, color)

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
        if self.panel is not None:
            self.panel_key(key)
            return True
        self.message = ""
        if isinstance(key, str) and key.isdecimal() and key.isascii() and (key != "0" or self.count):
            self.count = (self.count + key)[:5]
            return True
        n, self.count = int(self.count or 1), ""
        first, self.pending = self.pending, ""
        if key == "q":
            return False
        if self.menu:
            self.menu_key(key, n, first)
            return True
        if key in ("m", "\x7f", "\b", curses.KEY_BACKSPACE):
            self.menu = True
            return True
        if not self.ready and key not in ("r", ":", "?", "f", "d", "t"):
            return True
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
        elif key in ("h", curses.KEY_LEFT):
            m.move_time(-n)
        elif key in ("l", curses.KEY_RIGHT):
            m.move_time(n)
        elif key in ("H", "L"):
            m.move_time(10 * n * (1 if key == "L" else -1))
        elif key == "0":
            m.go(m.report["start"])
        elif key == "$":
            m.go(m.newest)
        elif key in ("n", "N", "]", "["):
            for _ in range(n):
                if not m.jump_event(1 if key in "n]" else -1, key in "[]"):
                    where = "on any shown host" if key in "[]" else "on this item"
                    self.message = f"No {'later' if key in 'n]' else 'earlier'} time over the limit {where}"
                    if m.threshold is None:
                        self.message = "This parameter has no limit; set one with f"
                    break
        elif key in ("+", "="):
            m.zoom(0.5 ** min(n, 30))
        elif key == "-":
            m.zoom(2.0 ** min(n, 30))
        elif key in ("v", "V"):
            m.page = (m.page + (1 if key == "v" else -1)) % len(m.pages)
        elif key == "o":
            self.toggle_over()
        elif key == "f":
            self.panel = 0
        elif key == "s":
            m.sort = (m.sort + 1) % len(SORTS)
        elif key == "r":
            self.collector.wake.set()
        elif key in ("d", "t"):
            self.prompt = ("date" if key == "d" else "slot", "")
        elif key in ("/", "i"):
            self.prompt = ("host" if key == "/" else "item", "")
        elif key == ":":
            self.prompt = (":", "")
        elif key == "\x1b":
            self.clear_view_filters()
        elif key == "!":
            self.overlay = ("Collection problems", m.problems or ["None. Every host answered."])
        elif key == "?":
            self.overlay = ("Help, any key closes", HELP.split("\n"))
        return True

    def run(self):
        drawn = None
        while True:
            report, changed = self.collector.take()
            if report:
                self.m.load(report, changed)
                if self.m.over_only and not self.m.top():
                    self.m.over_only = False
                    self.m.fix_selection()
                    self.message = "Nothing went over the limit here; showing everything"
                self.summarise()
            state = self.collector.busy, self.collector.error
            if report or state != drawn:
                self.draw()
                drawn = state
            try:
                key = self.win.get_wch()
            except curses.error:  # no key within the timeout
                continue
            drawn = None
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
    if not (args.config or args.demo):
        ap.error("give --config or --demo")
    if args.iface and not args.metric:
        args.metric = "network"
    # Items and "only over" are filters of the view here, so they can be changed in it.
    model = Model()
    model.item_filter = ",".join((args.item or []) + (args.iface or []))
    model.over_only = args.over
    args.item, args.iface, args.over = None, None, False
    if args.refresh < 0:
        ap.error("--refresh cannot be negative")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        ap.error("needs an interactive terminal; use sar_saturation.py for a report file")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    collector = Collector(args, args.refresh)
    collector.start()
    try:
        curses.wrapper(lambda win: Screen(win, model, collector).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
