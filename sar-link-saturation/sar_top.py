#!/usr/bin/env python3
"""btop-style terminal view of sar data across hosts, with vi keys.

Pick a parameter, then a host, and three windows open: graphs, items, times over the limit.

  sar_top.py --config hosts.json
  sar_top.py --config hosts.json --metric all                  (everything over its limit)
  sar_top.py --config hosts.json --metric disk --host db01     (straight to the windows)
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
from sar_saturation import (
    add_source_args, collect, collect_all, describe_dates, duration as parse_duration, fmt, host_names,
    parse_dates, parse_slot)

HELP = """\
 FILTERS    p  parameter         c  host             w  recent window or all data
            d  dates             t  daily time slot  /  item name
            T  limit             o  only items that went over the limit
            f  walk along the filter bar: h l move, Enter change, x clear, X clear all

 WINDOWS    Tab                  switch between the items and the times over the limit
            j k or arrows, gg G  move; in the times window the graph follows
            v V                  next / previous pair of graphs
            s                    sort items by: value at cursor, peak, time over limit

 TIMELINE   h l  H L             move the time cursor by 1 or 10 columns
            0 $                  first / newest sample
            n N                  next / previous time this item was over the limit
            ] [                  the same for any item shown
            + -                  zoom in / out around the cursor

 OTHER      Backspace  back a step        r  refresh now     !  collection problems
            Esc  clear item filters       ?  this help       q  quit (also :q)

 A number before a movement repeats it: 5j, 20l."""
ALL = "all"  # the parameter choice that lists every saturation
ALL_TITLE = "All saturations"
ALL_HELP = """\
 Every time something went over the limit of its parameter.
 Paging, TCP, sockets and tasks have no usual limit: not in this list.
 A core is left out while all CPUs together were over the limit.

 Enter      open the graphs at that moment, or the chosen parameter
 Backspace  come back here from the graphs
 Tab        switch between the parameters and the list
 j k or arrows, gg G   move
 s          sort the list: newest first, longest first, by parameter
 p c w d t  change parameter, host, range, dates, time slot
 /          item name, Esc clears it
 r  refresh now    !  collection problems    q  quit"""
ALL_SORTS = ("newest first", "longest first", "by parameter")
SORTS = ("value at cursor", "peak", "time over limit")
RANGES = (("1h", "Last hour"), ("6h", "Last 6 hours"), ("24h", "Last 24 hours"),
          ("7d", "Last 7 days"), ("all", "All recorded data"), ("", "Choose dates..."))
# The filter bar: (name, key, label). The key works everywhere, the bar shows the value.
FILTERS = (("metric", "p", "Parameter"), ("host", "c", "Host"), ("range", "w", "Range"),
           ("slot", "t", "Slot"), ("item", "/", "Item"), ("limit", "T", "Limit"),
           ("over", "o", "Over limit only"))
PROMPTS = {"date": "2026-12-30 | yesterday | 2026-12-28..2026-12-30 | 2026-12-30 09:15.. | 6h | all",
           "slot": "09:00-18:00, on every day shown; empty for all day",
           "item": "eth0 | sda,sdb | /var; empty for all",
           "limit": "90; empty for the default", "find": "part of a name", ":": ""}
# Braille dots, bottom to top, for the left and right half of a cell.
DOTS = ((0x40, 0x04, 0x02, 0x01), (0x80, 0x20, 0x10, 0x08))
GOOD, WARN, CRIT, DIM, HEAD = 1, 2, 3, 4, 5
ENTER = ("\n", "\r", curses.KEY_ENTER)
# Last letter of the escape sequences that curses may leave to us.
ARROWS = {"A": curses.KEY_UP, "B": curses.KEY_DOWN, "C": curses.KEY_RIGHT, "D": curses.KEY_LEFT,
          "Z": curses.KEY_BTAB}
BACKSPACE = ("\x7f", "\b", curses.KEY_BACKSPACE)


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
    """Everything the stats windows show, without any curses in it."""

    def __init__(self):
        self.report, self.threshold, self.spec = None, None, None
        self.links, self.problems, self.names = {}, [], set()
        self.key = None  # (host, item) of the selected item
        self.event = -1  # selected row of shown_events()
        self.sort, self.page = 0, 0
        self.item_filter, self.over_only = "", False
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
        over = {}
        for e in report["events"]:
            over[e["host"], e["item"]] = over.get((e["host"], e["item"]), 0) + e["seconds"]
        self.links = {
            (v["host"], v["item"]): {
                **v, "times": [p[0] for p in v["points"]],
                "peak": max(p[2] for p in v["points"]), "over": over.get((v["host"], v["item"]), 0)}
            for v in report["links"]}
        self.names = {i.lower() for _, i in self.links}
        self.problems = [f"{f['host']}: not collected. {f['error']}" for f in report["failed"]]
        self.problems += [f"{w['host']}: {w['error']}" for w in report["warnings"]]
        # Just inside the newest sample: the range usually ends a little after it.
        self.newest = max((v["times"][-1] for v in self.links.values()), default=report["end"]) - 0.01
        total = report["end"] - report["start"]
        self.span = total if full else min(self.span, total)
        if at_end:
            self.cursor = self.newest
        self.event = min(self.event, len(self.shown_events()) - 1)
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
        return self.links.get(self.key)

    @property
    def pages(self):
        """Pairs of field numbers to graph together."""
        fields = list(range(self.spec["start"], len(self.spec["fields"])))
        return [fields[i:i + 2] for i in range(0, len(fields), 2)]

    def slot_at(self, column):
        start = self.view_start + column * self.slot
        return start, start + self.slot

    def at_cursor(self, link):
        return peak_in(link, *self.slot_at(self.column))

    def shown(self, key):
        """Whether an item passes the item and over-limit filters."""
        return (matches(self.item_filter, key[1], self.names)
                and (not self.over_only or self.links[key]["over"] > 0))

    def items(self):
        def rank(link):
            now = self.at_cursor(link)
            key = (now[0] if now else -1, link["peak"], link["over"])[self.sort]
            return -key, link["host"], link["item"]
        return sorted((v for k, v in self.links.items() if self.shown(k)), key=rank)

    def shown_events(self):
        return [e for e in self.report["events"] if self.shown((e["host"], e["item"]))]

    def fix_selection(self):
        if self.key in self.links and self.shown(self.key):
            return
        # Land on the worst item, preferring the same name on another host.
        name = self.key[1] if self.key else None
        self.key = max((k for k in self.links if self.shown(k)), default=None, key=lambda k: (
            k[1] == name, self.links[k]["over"], self.links[k]["peak"]))

    def select_item(self, index):
        items = self.items()
        if items:
            link = items[max(0, min(len(items) - 1, index))]
            self.key = link["host"], link["item"]

    def select_event(self, index):
        """Select a time over the limit and move the cursor to it."""
        events = self.shown_events()
        if events:
            self.event = max(0, min(len(events) - 1, index))
            e = events[self.event]
            self.key = e["host"], e["item"]
            self.go(e["start"] + min(self.slot, e["seconds"]) / 2)

    def show(self, event):
        """Select one time over the limit, as found by another report."""
        mine = [i for i, e in enumerate(self.shown_events())
                if (e["host"], e["item"]) == (event["host"], event["item"])]
        if mine:
            events = self.shown_events()
            self.select_event(min(mine, key=lambda i: abs(events[i]["start"] - event["start"])))

    def set_columns(self, columns):
        self.columns = max(1, columns)
        self.move_time(0)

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
        total = self.report["end"] - self.report["start"]
        share = (self.cursor - self.view_start) / self.span
        self.span = min(total, max(min(60.0, total), self.span * factor))
        self.view_start = self.cursor - share * self.span
        self.go(self.cursor)

    def jump_event(self, direction, any_item):
        """Go to the next (1) or previous (-1) time over the limit. False if there is none."""
        events = self.shown_events()
        mine = [i for i, e in enumerate(events) if any_item or (e["host"], e["item"]) == self.key]
        lo, hi = self.slot_at(self.column)
        # Several items can go over in one slot, so step from the selected event if it is here.
        here = self.event if self.event in mine and lo <= events[self.event]["start"] < hi else None
        if here is not None:
            found = [i for i in mine if (i > here if direction > 0 else i < here)]
        else:
            found = [i for i in mine if (events[i]["start"] >= (lo if any_item else hi)
                                         if direction > 0 else events[i]["start"] < lo)]
        if not found:
            return False
        self.select_event(found[0 if direction > 0 else -1])
        return True


class Overview:
    """The list of every saturation, without any curses in it."""

    def __init__(self):
        self.report, self.selected, self.parameter, self.sort = None, 0, 0, 0
        self.item_filter = ""

    def load(self, report):
        chosen = self.current
        self.report = report
        self.names = {e["item"].lower() for e in report["events"]}
        self.keep(chosen)

    @property
    def current(self):
        events = self.events() if self.report else []
        return events[self.selected] if self.selected < len(events) else None

    def keep(self, event):
        """Stay on an event when the list around it changes."""
        def same(e):
            return all(e[k] == event[k] for k in ("metric", "host", "item", "end"))
        self.selected = next((i for i, e in enumerate(self.events()) if event and same(e)), 0)

    def events(self):
        shown = [e for e in self.report["events"] if matches(self.item_filter, e["item"], self.names)]
        order = list(METRICS)
        return sorted(shown, key=(
            lambda e: -e["start"], lambda e: -e["seconds"],
            lambda e: (order.index(e["metric"]), -e["start"]))[self.sort])

    def summary(self):
        """(parameter, its events or None if there was no data) for each one checked."""
        events = self.events()
        return [(metric, [e for e in events if e["metric"] == metric] if count else None)
                for metric, count in self.report["counts"].items()]


class Collector(threading.Thread):
    """Collects in the background so the keys never wait for the network."""

    def __init__(self, args, refresh):
        super().__init__(daemon=True)
        self.args, self.refresh = args, refresh
        self.caches = {}  # parameter: cache of collect()
        self.wake, self.lock = threading.Event(), threading.Lock()
        self.result, self.error, self.busy = None, None, args.metric is not None
        self.changed = False  # the time filter changed since the last report shown

    def run(self):
        while True:
            with self.lock:
                args, caches = self.args, self.caches
                self.busy = args.metric is not None
            if args.metric is None:  # still in the start menu
                self.wake.wait()
                self.wake.clear()
                continue
            try:
                if args.metric == ALL:
                    report = collect_all(args, caches, lambda args=args: args is not self.args)
                else:
                    report = collect(args, caches.setdefault(args.metric, {}))
                error = None
            except Exception as exc:  # shown in the footer; the UI must survive
                report, error = None, str(exc) or repr(exc)
            with self.lock:
                if args is not self.args:  # the filter changed meanwhile
                    self.wake.clear()
                    continue
                self.result, self.error, self.busy = report, error, False
            self.wake.wait(self.refresh or None)
            self.wake.clear()

    def forget(self):
        """Drop samples of parameters that are no longer shown."""
        with self.lock:
            self.caches = {}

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
    """Draws the current step and turns keys into changes.

    A picker (parameter, host or range) is a window on its own until there are stats to
    show, and a window over the stats afterwards.
    """

    def __init__(self, win, model, collector, hosts, metric):
        self.win, self.m, self.collector, self.hosts = win, model, collector, hosts
        args = collector.args
        self.metric = metric  # may be known before it is collected, while choosing a host
        self.host_known = bool(args.host)
        self.range_text = describe_dates(args)
        self.limit = args.threshold
        self.count = self.pending = self.message = ""
        self.queued = []  # keys read ahead by read_key()
        self.prompt = None  # (kind, text) while typing
        self.overlay = None  # (title, lines)
        self.picker = None  # {"kind", "choice", "find"}
        self.bar = None  # selected filter while walking along the bar
        self.window = 0  # 0: items, 1: times over the limit
        self.all = Overview()
        self.all.item_filter = model.item_filter
        self.all_window = 1  # 0: parameters, 1: the list
        self.origin = None  # (host, item filter) of the list that the graphs were opened from
        self.goto = None  # event to show once its graphs are loaded
        if not self.metric:
            self.pick("metric")
        elif not self.host_known:
            self.pick("host")
        curses.curs_set(0)
        curses.use_default_colors()
        for pair, color in ((GOOD, curses.COLOR_GREEN), (WARN, curses.COLOR_YELLOW),
                            (CRIT, curses.COLOR_RED), (DIM, curses.COLOR_BLUE),
                            (HEAD, curses.COLOR_CYAN)):
            curses.init_pair(pair, color, -1)
        win.timeout(250)

    # ---- drawing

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
        if self.listing:
            return self.all.report is not None
        return bool(self.m.report) and self.m.report["metric"] == self.collector.args.metric

    @property
    def listing(self):
        """Whether the screen shows all saturations instead of one parameter."""
        return self.collector.args.metric == ALL

    @property
    def problems(self):
        return self.all.report["problems"] if self.listing else self.m.problems

    @staticmethod
    def title(metric):
        return ALL_TITLE if metric == ALL else METRICS[metric]["title"]

    def draw(self):
        self.win.erase()
        height, cols = self.win.getmaxyx()
        if height < 24 or cols < 76:
            self.put(0, 0, f"Need at least 76x24, have {cols}x{height}. q quits.")
            self.win.refresh()
            return
        self.header(cols)
        top = 1 + self.draw_bar(1, cols)
        self.m.set_columns(cols - 9)
        if self.ready and self.listing:
            h = len(self.all.report["counts"]) + 3
            self.summary_window(top, 0, h, cols)
            self.list_window(top + h, 0, height - 1 - top - h, cols)
        elif self.ready:
            room = height - 1 - top
            low = min(room - 11, max(7, room * 2 // 5))  # the graphs need 11 lines
            self.graph(top, 0, room - low, cols)
            right = max(36, cols * 36 // 100)
            self.item_window(top + room - low, 0, low, cols - right)
            self.event_window(top + room - low, cols - right, low, right)
        elif self.collector.busy:
            what = ("every parameter that has a limit" if self.listing
                    else METRICS[self.collector.args.metric]["title"] + " data")
            self.put(height // 2, 4, f"Collecting {what}...")
        if self.picker:
            self.draw_picker(top, height, cols)
        if self.overlay:
            self.draw_overlay(height, cols)
        self.footer(height - 1, cols)
        self.win.refresh()

    def header(self, cols):
        m = self.m
        self.put(0, 1, "sar-top", curses.color_pair(HEAD) | curses.A_BOLD)
        if self.ready:
            r = self.all.report if self.listing else m.report
            self.put(0, 10, f"{self.title(r['metric'])}   {clock(r['start'])} to {clock(r['end'])}", curses.A_BOLD)
        if self.collector.args.demo:
            self.put(0, cols - 17, " SIMULATED DATA ", curses.color_pair(WARN) | curses.A_REVERSE)

    def filter_values(self):
        args = self.collector.args
        listing = self.metric == ALL
        limit = self.m.threshold if self.ready and not self.listing else self.limit
        unit = METRICS[self.metric]["fields"][0][1] if self.metric and not listing else ""
        return {
            "metric": self.title(self.metric) if self.metric else "choose",
            "host": ",".join(args.host) if args.host else "all" if self.host_known else "choose",
            "range": self.range_text or "last " + duration(args.since).replace(".0", ""),
            "slot": f"{args.slot[0]:%H:%M}-{args.slot[1]:%H:%M}" if args.slot else "all day",
            "item": (self.all if listing else self.m).item_filter or "all",
            "limit": "per parameter" if listing else fmt(limit, unit).replace(".0", "") if limit is not None else
                     "none" if self.ready else "default",
            "over": "yes" if self.m.over_only or listing else "no"}

    def draw_bar(self, y, cols):
        """The Filters window, always visible. Returns the number of lines used."""
        x, line, values, cells = 2, 1, self.filter_values(), []
        for name, key, label in FILTERS:
            value = values[name][:30]
            width = len(label) + len(value) + 5
            if x + width > cols - 1:
                x, line = 2, line + 1
            cells.append((line, x, key, label, value))
            x += width + 1
        self.box(y, 0, line + 2, cols, "Filters" if self.bar is None else
                 "Filters: Enter change, x clear, Esc done", self.bar is not None)
        for i, (line, x, key, label, value) in enumerate(cells):
            on = curses.A_REVERSE if self.bar == i else 0
            self.put(y + line, x, key, curses.color_pair(WARN) | curses.A_BOLD | on)
            self.put(y + line, x + 1, f" {label} ", curses.color_pair(DIM) | on)
            self.put(y + line, x + 3 + len(label), value, curses.A_BOLD | on)
        return cells[-1][0] + 2

    def footer(self, y, cols):
        c = self.collector
        if self.prompt:
            kind, typed = self.prompt
            label = ":" if kind == ":" else f"{kind}: "
            self.put(y, 0, f"{label}{typed}▏", curses.A_BOLD)
            hint = "" if typed else PROMPTS[kind]
            return self.put(y, len(label) + 2, hint, curses.color_pair(DIM))
        if self.message:
            return self.put(y, 1, self.message, curses.A_BOLD)
        if c.error:
            return self.put(y, 1, "Collection failed: " + c.error, curses.color_pair(CRIT))
        if self.picker:
            keys = "j/k move  Enter choose  / find  Esc back  q quit"
        elif self.bar is not None:
            keys = "h/l move  Enter change  x clear  X clear all  Esc done"
        elif self.listing:
            keys = "Enter open graphs  j/k select  Tab window  s sort  f filters  ? help  q quit"
        else:
            keys = "f filters  Tab window  j/k select  h/l time  n/N over limit  v graphs  +/- zoom  ? help"
        self.put(y, 1, keys, curses.color_pair(DIM))
        notes = (["collecting..."] if c.busy else []) + (
            [f"! {len(self.problems)} problem(s)"] if self.ready and self.problems else [])
        if notes:
            note = " " + "  ".join(notes) + " "
            self.put(y, cols - len(note) - 1, note, curses.color_pair(WARN) | curses.A_BOLD)

    def graph(self, y, x, h, w):
        m, link = self.m, self.m.link
        self.box(y, x, h, w, " · ".join(m.key) if link else m.spec["title"])
        if not link:
            lines = m.problems or [f"No {m.spec['items']} match the filters."]
            for i, line in enumerate(lines[:h - 2]):
                self.put(y + 1 + i, x + 2, line, 0, w - 4)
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

    def item_window(self, y, x, h, w):
        """Window 2: every item with its values at the cursor."""
        m, spec = self.m, self.m.spec
        self.box(y, x, h, w, f"{spec['items'][0].upper()}{spec['items'][1:]} by {SORTS[m.sort]}",
                 self.window == 0)
        items = m.items()
        host_w = min(16, 2 + max(len(v["host"]) for v in items)) if len(
            {v["host"] for v in items}) > 1 else 0
        item_w = min(24, max([len(spec["item"])] + [len(v["item"]) for v in items]) + 1)
        fits = max(2, (w - 4 - host_w - item_w) // 10)
        tail = ["PEAK", "TIME OVER"][:max(1, min(2, fits - 1))]
        fits = max(1, fits - len(tail))
        shown = [f for f in range(len(spec["fields"]))][:fits]
        num_x = x + w - 2 - 10 * (len(shown) + len(tail))
        bar_x = x + 3 + host_w + item_w
        bar_w = num_x - bar_x - 1
        self.put(y + 1, x + 2, "HOST" if host_w else "", curses.A_BOLD)
        self.put(y + 1, x + 2 + host_w, spec["item"].upper(), curses.A_BOLD, item_w)
        heads = [spec["fields"][f][0] for f in shown] + tail
        self.put(y + 1, num_x, "".join(f"{name:>10}" for name in heads), curses.A_BOLD)
        full = 100 if spec["fields"][0][1] == "%" else max((v["peak"] for v in items), default=0) or 1

        def draw(link, row, attr):
            now = m.at_cursor(link)
            self.put(row, x + 2, link["host"], attr, max(0, host_w - 1))
            self.put(row, x + 2 + host_w, link["item"], attr, item_w - 1)
            if now and bar_w >= 6:
                filled = round(min(full, now[0]) / full * bar_w)
                self.put(row, bar_x, "■" * filled, attr | self.color(now[0]))
            for i, field in enumerate(shown):
                self.value(row, num_x + i * 10, now, field, attr, 10)
            end = num_x + len(shown) * 10
            self.value(row, end, [link["peak"]] * len(spec["fields"]), 0, attr, 10)
            over = "--" if m.threshold is None else duration(link["over"])
            if len(tail) > 1:
                self.put(row, end + 10, f"{over:>10}", attr)
        selected = next((i for i, v in enumerate(items) if v is m.link), 0)
        self.rows(y + 2, x + 1, h - 3, w - 2, items, selected, self.window == 0, draw)

    def event_window(self, y, x, h, w):
        """Window 3: every time something went over the limit."""
        m, unit = self.m, self.m.spec["fields"][0][1]
        if m.threshold is None:
            self.box(y, x, h, w, "Times over the limit", self.window == 1)
            return self.put(y + 1, x + 2, "No limit set. T sets one.", 0, w - 4)
        events = m.shown_events()
        limit = fmt(m.threshold, unit).replace(".0", "")
        self.box(y, x, h, w, f"Times over {limit} ({len(events)})", self.window == 1)
        if not events:
            return self.put(y + 1, x + 2, f"Never reached {limit} here.", 0, w - 4)
        many = len({e["host"] for e in events}) > 1

        def draw(e, row, attr):
            text = f"{clock(e['start'])} {duration(e['seconds']):>5} {fmt(e['peak'], unit):>7} "
            self.put(row, x + 2, text, attr | curses.color_pair(CRIT))
            name = f"{e['host']} {e['item']}" if many else e["item"]
            self.put(row, x + 2 + len(text), name, attr, w - 4 - len(text))
        self.rows(y + 1, x + 1, h - 2, w - 2, events, m.event, self.window == 1, draw)

    def summary_window(self, y, x, h, w):
        """Every parameter that was checked, also those that never went over."""
        self.box(y, x, h, w, "Parameters", self.all_window == 0)
        self.put(y + 1, x + 2, f"{'PARAMETER':<22}{'LIMIT':>6}{'TIMES':>7}{'LONGEST':>9}{'PEAK':>8}  WORST ON",
                 curses.A_BOLD, w - 4)

        def draw(entry, row, attr):
            metric, events = entry
            spec = METRICS[metric]
            self.put(row, x + 2, f"{spec['title']:<22}{spec['limit']:>5}%", attr)
            if not events:
                text = ("  no data" if events is None else "  nothing matches the item filter"
                        if self.all.item_filter else "  never over the limit")
                color = DIM if events is None else GOOD
                return self.put(row, x + 30, text, attr | curses.color_pair(color))
            worst = max(events, key=lambda e: (e["peak"], e["seconds"]))
            longest = duration(max(e["seconds"] for e in events))
            peak = fmt(worst["peak"], spec["fields"][0][1])
            self.put(row, x + 30, f"{len(events):>7}{longest:>9}{peak:>8}",
                     attr | curses.color_pair(CRIT))
            self.put(row, x + 56, f"{worst['host']} {worst['item']}", attr, w - 58)
        self.rows(y + 2, x + 1, h - 3, w - 2, self.all.summary(), self.all.parameter,
                  self.all_window == 0, draw)

    def list_window(self, y, x, h, w):
        """Every time something went over its limit."""
        events = self.all.events()
        self.box(y, x, h, w, f"All saturations, {ALL_SORTS[self.all.sort]} ({len(events)})",
                 self.all_window == 1)
        if not events:
            lines = ["Nothing went over its limit in this range."] if any(
                self.all.report["counts"].values()) else self.problems or ["No data."]
            for i, line in enumerate(lines[:h - 2]):
                self.put(y + 1 + i, x + 2, line, 0, w - 4)
            return
        host_w = min(20, max(4, *(len(e["host"]) for e in events)) + 2)
        self.put(y + 1, x + 2, f"{'STARTED':<14}{'LASTED':>6}{'PEAK':>8}  {'PARAMETER':<22}"
                 f"{'HOST':<{host_w}}ITEM", curses.A_BOLD, w - 4)

        def draw(e, row, attr):
            spec = METRICS[e["metric"]]
            self.put(row, x + 2, f"{clock(e['start']):<14}{duration(e['seconds']):>6}", attr)
            self.put(row, x + 22, f"{fmt(e['peak'], spec['fields'][0][1]):>8}",
                     attr | curses.color_pair(CRIT))
            self.put(row, x + 32, spec["title"], attr, 21)
            self.put(row, x + 54, e["host"], attr, host_w - 1)
            self.put(row, x + 54 + host_w, e["item"], attr, w - 56 - host_w)
        self.rows(y + 2, x + 1, h - 3, w - 2, events, self.all.selected, self.all_window == 1, draw)

    def draw_picker(self, top, height, cols):
        kind, options = self.picker["kind"], self.options()
        title = {"metric": "Step 1: choose a parameter", "host": "Step 2: choose a host",
                 "range": "Which data?"}[kind]
        if self.ready:
            title = title.split(": ")[-1].capitalize()
        if self.picker["find"]:
            title += f" /{self.picker['find']}"
        h = min(height - top - 2, max(3, len(options)) + 4)
        w = min(cols - 4, 76 if kind == "metric" else 44)
        y, x = top + (height - 1 - top - h) // 2, (cols - w) // 2
        for i in range(h):
            self.put(y + i, x, " " * w)
        self.box(y, x, h, w, title, True)
        if not options:
            self.put(y + 2, x + 3, "nothing matches")

        def draw(option, row, attr):
            self.put(row, x + 3, option[1], attr | curses.A_BOLD, 22 if option[2] else w - 6)
            self.put(row, x + 25, option[2], attr, w - 27)
        self.rows(y + 2, x + 1, h - 4, w - 2, options, self.picker["choice"], True, draw)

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

    # ---- choosing

    def options(self):
        """(value, text, description) for the open picker."""
        kind, find = self.picker["kind"], self.picker["find"].lower()
        if kind == "metric":
            rows = [(ALL, ALL_TITLE, "everything that went over its limit")]
            rows += [(k, v["title"], v["about"]) for k, v in METRICS.items()]
        elif kind == "host":
            rows = [(None, "All hosts", "compare them")] + [(h, h, "") for h in self.hosts]
        else:
            rows = [(value, text, "") for value, text in RANGES]
        return [r for r in rows if find in r[1].lower()]

    def pick(self, kind):
        """Open a picker on the current value."""
        self.picker, self.bar = {"kind": kind, "choice": 0, "find": ""}, None
        args = self.collector.args
        now = {"metric": self.metric, "host": args.host[0] if args.host else None,
               "range": self.range_text or f"{args.since // 3600}h"}[kind]
        self.picker["choice"] = next((i for i, o in enumerate(self.options()) if o[0] == now), 0)

    def chosen(self):
        """Apply the highlighted option and go to the next step."""
        options, kind = self.options(), self.picker["kind"]
        if not options:
            return
        value = options[self.picker["choice"]][0]
        self.picker = None
        if kind == "range":
            if value:
                self.set_range(value)
            else:
                self.prompt = ("date", "")
            return
        host = self.collector.args.host
        if kind == "metric":
            self.metric = value
            if not self.host_known:
                return self.pick("host")
        else:
            self.host_known, host = True, [value] if value else None
        args = self.collector.args
        if self.metric == args.metric and host == args.host:
            return
        changes = {"host": host}
        if self.listing:
            self.all.report = None  # the list of another host would be misleading
        if self.metric != args.metric:
            self.origin = self.goto = self.all.report = None
            self.collector.forget()
            if self.ready or args.metric == ALL:
                # Filters given at launch still apply to the first one opened.
                self.all.item_filter = ""
                self.m.item_filter, self.m.over_only = "", False
                changes["exclude"] = None
                if self.metric == ALL or METRICS[self.metric]["fields"][0][1] != "%":
                    self.limit = None  # a percentage makes no sense for a rate
            changes.update(metric=self.metric, threshold=self.limit)
        # Cursor and zoom stay, so one moment can be compared across hosts and parameters.
        self.collector.change(reset=False, **changes)

    def set_range(self, text):
        """Dates, a duration back from now, or 'all'. Empty: the last 24 hours."""
        text = text.strip()
        clear = {"date": None, "start": None, "end": None}
        try:
            seconds = parse_duration(text or "24h")
        except argparse.ArgumentTypeError:
            self.collector.change(**{**clear, "date": parse_dates(text)})
            self.range_text = text
        else:
            self.collector.change(**clear, since=seconds)
            self.range_text = ""

    def set_filter(self, kind, text):
        """Apply what was typed at a prompt; empty text clears the filter."""
        if kind == "item" and self.listing:
            before, chosen, self.all.item_filter = self.all.item_filter, self.all.current, text
            if self.ready and text and not self.all.events():
                self.all.item_filter = before
                self.message = f"Not changed: nothing matches {text!r}"
            if self.ready:
                self.all.keep(chosen)
            return
        m, change = self.m, self.collector.change
        try:
            if kind == "date":
                self.set_range(text)
            elif kind == "slot":
                change(slot=parse_slot(text) if text else None)
            elif kind == "limit":
                value = float(text.rstrip("%")) if text else None
                if value is not None and not 0 < value < float("inf"):
                    raise ValueError
                self.limit = value
                change(reset=False, threshold=value)
            elif kind == "item":
                before, m.item_filter = m.item_filter, text
                if self.ready and not m.items():
                    m.item_filter = before
                    self.message = f"Not changed: nothing matches {text!r}"
                m.event = -1
                m.fix_selection()
        except argparse.ArgumentTypeError as exc:
            self.message = f"Not changed: {exc}"
        except ValueError:
            self.message = "Not changed: the limit must be a number above 0"

    def edit(self, name):
        """Open whatever changes one filter."""
        if name in ("metric", "host", "range"):
            self.pick(name)
        elif self.listing and name in ("over", "limit"):
            self.message = ("This list only has items that went over" if name == "over" else
                            "Each parameter has its own limit here. Open one with Enter to change it")
        elif name == "over":
            self.toggle_over()
        else:
            self.prompt = (name, "")

    def clear(self, name):
        if name == "host":
            self.collector.change(reset=False, host=None)
        elif name == "range":
            self.set_range("")
        elif name == "over":
            self.m.over_only = False
        elif name != "metric":
            self.set_filter(name, "")

    def toggle_over(self):
        m = self.m
        if self.ready and not m.over_only and not m.shown_events():
            self.message = ("No limit set. T sets one." if m.threshold is None
                            else "Nothing shown here went over the limit")
            return
        m.over_only = not m.over_only
        m.event = -1
        if self.ready:
            m.fix_selection()

    # ---- keys

    def typed(self, key):
        """Handle a key while a prompt is open. Returns False to quit."""
        kind, text = self.prompt
        if key == "\x1b":
            self.prompt = None
        elif key in ENTER:
            self.prompt = None
            if kind == "find":
                self.picker.update(find=text.strip(), choice=0)
            elif kind != ":":
                self.set_filter(kind, text.strip())
            elif text in ("q", "q!", "qa"):
                return False
            elif text:
                self.message = f"Unknown command: {text}"
        elif key in BACKSPACE:
            self.prompt = (kind, text[:-1]) if text else None
        elif isinstance(key, str) and key.isprintable():
            self.prompt = (kind, text + key)
        return True

    def back(self):
        """One step back: stats, the list they were opened from, host, parameter."""
        if not self.picker and self.origin:
            host, self.m.item_filter = self.origin, ""
            self.origin = self.goto = self.limit = None
            self.metric, self.m.over_only = ALL, False
            self.collector.change(reset=False, metric=ALL, host=host[0], threshold=None)
        elif not self.picker:
            self.pick("host")
        elif self.picker["kind"] == "host":
            self.pick("metric")

    def open(self, metric, event=None):
        """Go from the list to the graphs of one parameter, at one event if given."""
        host = self.collector.args.host
        self.origin, self.goto, self.metric, self.limit = (host,), event, metric, None
        self.m.item_filter, self.m.over_only, self.m.event = "", False, -1
        self.m.report = None  # do not flash an older view of this parameter
        self.window = 1 if event else 0
        self.collector.change(metric=metric, threshold=None, host=[event["host"]] if event else host)

    def list_key(self, key, n, first):
        """Keys of the list of all saturations."""
        a = self.all
        field, count = (("selected", len(a.events())) if self.all_window
                        else ("parameter", len(a.report["counts"])))
        at, last = getattr(a, field), max(0, count - 1)
        if key in ("j", curses.KEY_DOWN):
            setattr(a, field, min(last, at + n))
        elif key in ("k", curses.KEY_UP):
            setattr(a, field, max(0, at - n))
        elif key == "g" and first != "g":
            self.pending = "g"
        elif key in ("g", "G"):
            setattr(a, field, 0 if key == "g" else last)
        elif key in ("\t", curses.KEY_BTAB):
            self.all_window = 1 - self.all_window
        elif key in ENTER and self.all_window == 0:
            self.open(list(a.report["counts"])[a.parameter])
        elif key in ENTER and a.current:
            self.open(a.current["metric"], a.current)
        elif key == "s":
            a.sort, a.selected = (a.sort + 1) % len(ALL_SORTS), 0
        elif key == "!":
            self.overlay = ("Collection problems", self.problems or ["None. Every host answered."])
        elif key == "\x1b":
            self.set_filter("item", "")

    def picker_key(self, key, n, first):
        last = max(0, len(self.options()) - 1)
        p = self.picker
        if key in ("j", curses.KEY_DOWN):
            p["choice"] = min(last, p["choice"] + n)
        elif key in ("k", curses.KEY_UP):
            p["choice"] = max(0, p["choice"] - n)
        elif key == "g" and first == "g":
            p["choice"] = 0
        elif key == "g":
            self.pending = "g"
        elif key == "G":
            p["choice"] = last
        elif key in ENTER or key in ("l", curses.KEY_RIGHT):
            self.chosen()
        elif key == "/":
            self.prompt = ("find", "")
        elif key == "\x1b" and p["find"]:
            p.update(find="", choice=0)
        elif key == "\x1b" and self.ready:
            self.picker = None
            self.metric = self.collector.args.metric
        elif key in BACKSPACE or key in ("\x1b", "h", curses.KEY_LEFT):
            self.back()
        elif key in ("d", "t"):
            self.prompt = ("date" if key == "d" else "slot", "")

    def bar_key(self, key):
        name = FILTERS[self.bar][0]
        if key in ("l", "j", "w", "\t", curses.KEY_RIGHT, curses.KEY_DOWN):
            self.bar = (self.bar + 1) % len(FILTERS)
        elif key in ("h", "k", "b", curses.KEY_BTAB, curses.KEY_LEFT, curses.KEY_UP):
            self.bar = (self.bar - 1) % len(FILTERS)
        elif key in ENTER or key == " ":
            self.edit(name)
        elif key == "x":
            self.clear(name)
        elif key == "X":
            self.m.item_filter, self.m.over_only, self.limit, self.range_text = "", False, None, ""
            self.collector.change(date=None, start=None, end=None, since=86400, slot=None,
                                  threshold=None)
        elif key in ("\x1b", "f", "q"):
            self.bar = None

    def key(self, key):
        """Apply one key press. Returns False to quit."""
        if key == curses.KEY_RESIZE:
            return True
        if self.prompt:
            return self.typed(key)
        if self.overlay:
            self.overlay = None
            return True
        self.message = ""
        if self.bar is not None:
            self.bar_key(key)
            return True
        if isinstance(key, str) and key.isdecimal() and key.isascii() and (key != "0" or self.count):
            self.count = (self.count + key)[:5]
            return True
        n, self.count = int(self.count or 1), ""
        first, self.pending = self.pending, ""
        if key == "q":
            return False
        if key == ":":
            self.prompt = (":", "")
        elif key == "?":
            self.overlay = ("Help, any key closes", (ALL_HELP if self.listing else HELP).split("\n"))
        elif self.picker:
            self.picker_key(key, n, first)
        elif key == "f":
            self.bar = 0
        elif key == "d":
            self.prompt = ("date", "")
        elif key in [k for _, k, _ in FILTERS]:
            self.edit(next(name for name, k, _ in FILTERS if k == key))
        elif key in BACKSPACE:
            self.back()
        elif key == "r":
            self.collector.wake.set()
        elif self.ready and self.listing:
            self.list_key(key, n, first)
        elif self.ready:
            self.stats_key(key, n, first)
        return True

    def stats_key(self, key, n, first):
        """Keys of the three windows."""
        m = self.m
        select = m.select_event if self.window else m.select_item
        rows = m.shown_events() if self.window else m.items()
        at = m.event if self.window else next((i for i, v in enumerate(rows) if v is m.link), 0)
        if key in ("j", curses.KEY_DOWN):
            select(at + n)
        elif key in ("k", curses.KEY_UP):
            select(at - n)
        elif key == "g" and first == "g":
            select(0)
        elif key == "g":
            self.pending = "g"
        elif key == "G":
            select(len(rows) - 1)
        elif key in ("\t", curses.KEY_BTAB):
            self.window = 1 - self.window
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
                    self.message = ("No limit set. T sets one." if m.threshold is None else
                                    f"No {'later' if key in 'n]' else 'earlier'} time over the limit")
                    break
        elif key in ("+", "="):
            m.zoom(0.5 ** min(n, 30))
        elif key == "-":
            m.zoom(2.0 ** min(n, 30))
        elif key in ("v", "V"):
            m.page = (m.page + (1 if key == "v" else -1)) % len(m.pages)
        elif key == "s":
            m.sort = (m.sort + 1) % len(SORTS)
        elif key == "!":
            self.overlay = ("Collection problems", m.problems or ["None. Every host answered."])
        elif key == "\x1b":
            m.item_filter, m.over_only, m.event = "", False, -1
            m.fix_selection()

    def read_key(self):
        """Next key, or None if there was none within the timeout.

        curses only knows the arrow keys in the form that terminfo lists, and only if the
        whole sequence arrives at once. Otherwise it hands us a bare Esc and the rest.
        """
        if self.queued:
            return self.queued.pop(0)
        try:
            key = self.win.get_wch()
        except curses.error:
            return None
        if key != "\x1b":
            return key
        self.win.timeout(150)
        try:
            follow = self.win.get_wch()
            if follow not in ("[", "O"):
                self.queued.append(follow)
                return key
            key = self.win.get_wch()
            while isinstance(key, str) and (key.isdecimal() or key == ";"):  # e.g. Ctrl-arrow
                key = self.win.get_wch()
            return ARROWS.get(key)
        except curses.error:  # nothing followed: a real Esc
            return key
        finally:
            self.win.timeout(250)

    def run(self):
        drawn = None
        while True:
            report, changed = self.collector.take()
            if report and report["metric"] == ALL:
                self.all.load(report)
            elif report:
                self.m.load(report, changed)
                if self.goto:
                    self.m.show(self.goto)
                    self.goto = None
                if self.m.over_only and not self.m.items():
                    self.m.over_only = False
                    self.m.fix_selection()
                    self.message = "Nothing went over the limit here; showing everything"
            state = self.collector.busy, self.collector.error
            if report or state != drawn:
                self.draw()
                drawn = state
            key = self.read_key()
            if key is None:
                continue
            drawn = None
            if not self.key(key):
                return


def main():
    ap = argparse.ArgumentParser(
        description=__doc__ + "\nKeys:\n" + HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    add_source_args(ap, (ALL,))
    ap.add_argument("--refresh", type=float, default=60,
                    help="seconds between collections, 0 for never (default 60)")
    args = ap.parse_args()
    if not (args.config or args.demo):
        ap.error("give --config or --demo")
    if args.metric == ALL and args.threshold is not None:
        ap.error("--metric all uses the limit of each parameter; leave out --threshold")
    if args.refresh < 0:
        ap.error("--refresh cannot be negative")
    try:
        hosts = host_names(args)
    except ValueError as exc:
        ap.error(str(exc))
    unknown = set(args.host or ()) - set(hosts)
    if unknown:
        ap.error(f"unknown --host: {', '.join(sorted(unknown))}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        ap.error("needs an interactive terminal; use sar_saturation.py for a report file")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    if args.iface and not args.metric:
        args.metric = "network"
    # Items and "only over" are filters of the view here, so they can be changed in it.
    model = Model()
    model.item_filter = ",".join((args.item or []) + (args.iface or []))
    model.over_only = args.over
    args.item, args.iface, args.over = None, None, False
    metric = args.metric
    if not args.host:
        args.metric = None  # nothing is fetched until a host is chosen
    collector = Collector(args, args.refresh)
    collector.start()

    try:
        curses.wrapper(lambda win: Screen(win, model, collector, hosts, metric).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
