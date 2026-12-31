import argparse
import re
import unittest
from unittest import mock
from datetime import datetime

from sar_agent import METRICS, parse_sadf
from sar_saturation import (
    build_links, collect_all, demo_links, describe_dates, fetch_new, find_events, fmt, in_windows,
    parse_dates, parse_slot, slot_windows)
from sar_top import Model, Overview, braille, matches, peak_in

NONE = re.compile("^$")


def sample(ts, rx=0, tx=0, ifutil=0, interval=60):
    return ["eth0", ts, interval, ifutil, rx, tx, 0]


def build(samples, host=None, links=None):
    return build_links({"name": "h", **(host or {})}, {"samples": samples, "links": links or {}},
                       "network", 0, 10**10, NONE)


class Tests(unittest.TestCase):
    def events(self, utils, threshold=80):
        points = [[ts, 60, u, u, 0, 0, 0, 0] for ts, u in utils]
        return find_events({"host": "h", "item": "e", "points": points}, "network", threshold)

    def test_events_merge_and_cover_the_interval(self):
        (e,) = self.events([(60, 10), (120, 80), (180, 95), (240, 20)])
        self.assertEqual((e["start"], e["end"], e["seconds"], e["peak"]), (60, 180, 120, 95))

    def test_data_gap_splits_an_event(self):
        self.assertEqual(len(self.events([(60, 90), (120, 90), (600, 90)])), 2)

    def test_dip_splits_an_event(self):
        self.assertEqual(len(self.events([(60, 90), (120, 70), (180, 90)])), 2)

    def test_unknown_speed_is_reported_not_zero(self):
        links, warnings = build([sample(60, rx=5000)])
        self.assertEqual(links, [])
        self.assertIn("speed unknown", warnings[0])

    def test_override_speed(self):
        # 1 Gbit/s = 122070.3125 KiB/s
        links, _ = build([sample(60, rx=122070.3125, ifutil=10)], {"speed_mbps": {"eth0": 1000}})
        self.assertAlmostEqual(links[0]["points"][0][2], 100)

    def test_half_duplex_adds_directions(self):
        links, _ = build([sample(60, rx=6103.515625, tx=6103.515625)],
                         links={"eth0": {"speed_mbps": 100, "duplex": "half"}})
        self.assertEqual(links[0]["points"][0][2:5], [100, 50, 50])

    def test_recorded_ifutil_beats_current_speed(self):
        links, _ = build([sample(60, tx=1000, ifutil=90)], links={"eth0": {"speed_mbps": 10000}})
        self.assertEqual(links[0]["points"][0][2:5], [90, 0, 90])

    def test_parse_rejects_local_time(self):
        doc = {"sysstat": {"hosts": [{"statistics": [{
            "timestamp": {"date": "2026-01-01", "time": "00:00:00", "utc": 0, "interval": 60},
            "queue": {"ldavg-1": 1, "ldavg-5": 1, "ldavg-15": 1, "runq-sz": 0}}]}]}}
        with self.assertRaises(ValueError):
            parse_sadf(doc, "load")

    def test_memory_does_not_count_cache_as_used(self):
        (name, values), = METRICS["memory"]["parse"]({"memory": {
            "memused": 900, "memused-percent": 90.0, "avail": 600}}, 1)
        self.assertEqual((name, values[0]), ("RAM", 40.0))

    def test_load_is_relative_to_cpus(self):
        (_, values), = METRICS["load"]["parse"]({"queue": {
            "ldavg-1": 6, "ldavg-5": 1, "ldavg-15": 1, "runq-sz": 0}}, 4)
        self.assertEqual(values[0], 150)

    def test_every_metric_matches_its_fields(self):
        for name, spec in METRICS.items():
            for link in demo_links(name, 0, 3600):
                self.assertEqual(len(link["points"][0]), 2 + len(spec["fields"]), name)

    def test_event_names_the_main_part(self):
        link = {"host": "h", "item": "all", "points": [[60, 60, 95, 20, 70, 3, 5]]}
        (e,) = find_events(link, "cpu", 80)
        self.assertEqual((e["mainly"], e["extra"]), ("SYSTEM", 3))
        self.assertEqual(find_events(link, "cpu", None), [])

    def test_refresh_fetches_only_new_samples(self):
        have = {"samples": [["all", t, 60, t] for t in range(60, 601, 60)]}
        calls, cache, host = [], {}, {"name": "h"}

        def fake(host, metric, start, end, timeout):
            calls.append((start, end))
            return {"samples": [s for s in have["samples"] if start < s[1] <= end]}

        with mock.patch("sar_saturation.fetch", fake):
            fetch_new(host, "tasks", 0, 610, 1, cache)
            fetch_new(host, "tasks", 5, 650, 1, cache)  # nothing due before 660
            have["samples"].append(["all", 660, 60, 660])
            got = fetch_new(host, "tasks", 60, 670, 1, cache)
            self.assertEqual(calls, [(0, 610), (600, 670)])
            self.assertEqual([s[1] for s in got["samples"]], list(range(120, 661, 60)))
            fetch_new(host, "tasks", 30, 670, 1, cache)  # reaches further back
            fetch_new(host, "cpu", 60, 670, 1, cache)
        self.assertEqual(calls[2:], [(30, 670), (60, 670)])

    def test_fmt(self):
        self.assertEqual([fmt(None, "%"), fmt(97.04, "%"), fmt(1536, "kB/s"), fmt(9400, "Mbit/s"),
                          fmt(1200, "/s"), fmt(3, "")],
                         ["--", "97.0%", "1.5M/s", "9.4Gb/s", "1.2k/s", "3"])


def local(text):
    return datetime.fromisoformat(text).timestamp()


class TimeFilterTests(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(parse_dates("2026-03-01"), (local("2026-03-01"), local("2026-03-02")))
        self.assertEqual(parse_dates("2026-03-01..2026-03-03"),
                         (local("2026-03-01"), local("2026-03-04")))
        self.assertEqual(parse_dates("2026-03-01 09:30..2026-03-01 11:00"),
                         (local("2026-03-01 09:30"), local("2026-03-01 11:00")))

    def test_dates_round_trip_through_text(self):
        for text in ("2026-03-01", "2026-03-01..2026-03-03", "2026-03-01..", "all",
                     "2026-03-01 09:30..2026-03-01 11:00"):
            args = argparse.Namespace(date=parse_dates(text), start=None, end=None, since=60)
            self.assertEqual(describe_dates(args), text)

    def test_bad_input_is_rejected(self):
        for parse, text in ((parse_dates, "30/12/2026"), (parse_dates, ""),
                            (parse_dates, "2026-03-02..2026-03-01"), (parse_slot, "9-5"),
                            (parse_slot, "25:00-26:00"), (parse_slot, "09:00-09:00")):
            with self.assertRaises(argparse.ArgumentTypeError, msg=text):
                parse(text)

    def test_slot_repeats_daily(self):
        got = slot_windows(parse_slot("09:00-18:00"), local("2026-03-01 12:00"), local("2026-03-03"))
        self.assertEqual(got, [(local("2026-03-01 12:00"), local("2026-03-01 18:00")),
                               (local("2026-03-02 09:00"), local("2026-03-02 18:00"))])

    def test_slot_past_midnight(self):
        got = slot_windows(parse_slot("22:00-06:00"), local("2026-03-01"), local("2026-03-02"))
        self.assertEqual(got, [(local("2026-03-01"), local("2026-03-01 06:00")),
                               (local("2026-03-01 22:00"), local("2026-03-02"))])

    def test_samples_are_kept_by_midpoint(self):
        points = [[t, 60] for t in range(60, 601, 60)]
        self.assertEqual([p[0] for p in in_windows(points, [(120, 240), (480, 540)])],
                         [180, 240, 540])


class AllSaturationsTests(unittest.TestCase):
    def collect(self, find, args=None, **more):
        """collect_all() with find(metric, hosts) in place of collect()."""
        asked = []

        def fake(args, cache):
            asked.append((args.metric, list(args.host)))
            return {"links": [1], "start": 0, "end": 100, "events": [], "failed": [],
                    "warnings": [], **find(args.metric)}
        with mock.patch("sar_saturation.collect", fake):
            args = argparse.Namespace(host=["a", "b"], threshold=5)
            return collect_all(args, {}, **more), asked

    @staticmethod
    def event(host, item, start, end, peak=95, **more):
        return {"host": host, "item": item, "start": start, "end": end, "peak": peak,
                "seconds": end - start, **more}

    def test_checks_every_parameter_with_a_limit(self):
        report, asked = self.collect(lambda m: {"links": []} if m == "pressure" else {})
        self.assertEqual([m for m, _ in asked], [m for m in METRICS if METRICS[m]["limit"]])
        self.assertEqual((report["counts"]["pressure"], report["counts"]["disk"]), (0, 1))

    def test_unreachable_host_is_asked_once(self):
        def find(metric):
            return {"failed": [{"host": "a", "error": "refused", "down": True}]} if metric == "cpu" else {}
        report, asked = self.collect(find)
        self.assertEqual([h for _, h in asked], [["a", "b"]] + [["b"]] * (len(asked) - 1))
        self.assertEqual(len(report["problems"]), 1)

    def test_cores_are_left_out_only_while_all_cpus_are_over(self):
        events = [self.event("a", "all", 10, 50), self.event("a", "1", 20, 50),
                  self.event("a", "2", 5, 50), self.event("b", "1", 20, 50)]
        report, _ = self.collect(lambda m: {"events": events} if m == "cpu" else {})
        self.assertEqual([(e["host"], e["item"]) for e in report["events"]],
                         [("a", "all"), ("a", "2"), ("b", "1")])

    def test_stops_when_told(self):
        self.assertEqual(self.collect(lambda m: {}, stopped=lambda: True), (None, []))

    def test_list_sorts_filters_and_keeps_its_place(self):
        events = [self.event("a", "sda", 10, 90, metric="disk"),
                  self.event("a", "eth0", 50, 60, metric="network"),
                  self.event("a", "1", 30, 60, metric="cpu")]
        o, report = Overview(), {"events": events, "counts": {"cpu": 3, "disk": 1, "network": 1,
                                                                "memory": 0}}
        o.load(report)
        self.assertEqual([e["start"] for e in o.events()], [50, 30, 10])
        o.selected = 2
        o.load({**report, "events": events + [self.event("b", "sdb", 95, 99, metric="disk")]})
        self.assertEqual(o.current["item"], "sda")
        o.sort = 1
        self.assertEqual(o.events()[0]["item"], "sda")
        o.item_filter = "sda"
        self.assertEqual([(m, None if e is None else len(e)) for m, e in o.summary()],
                         [("cpu", 0), ("disk", 1), ("network", 0), ("memory", None)])


class ModelTests(unittest.TestCase):
    def setUp(self):
        def link(host, iface, busy):
            points = [[t, 60, 95 if t in busy else 10, 95 if t in busy else 10, 5, 0, 0, 0]
                      for t in range(60, 6001, 60)]
            return {"host": host, "item": iface, "speed": 1000, "points": points}
        links = [link("a", "eth0", {600, 3000}), link("a", "eth1", set()), link("b", "eth0", {600})]
        self.report = {"start": 0, "end": 6000, "links": links, "failed": [], "warnings": [],
                       "slot": None, "metric": "network", "threshold": 80,
                       "spec": METRICS["network"],
                       "events": sorted((e for x in links for e in find_events(x, "network", 80)),
                                        key=lambda e: e["start"])}
        self.m = Model()
        self.m.columns = 100
        self.m.load(self.report)

    def test_opens_on_worst_link_at_the_end(self):
        self.assertEqual((self.m.key, self.m.column), (("a", "eth0"), 99))

    def test_opens_on_the_newest_sample(self):
        self.m.load({**self.report, "end": 7000}, reset=True)
        self.assertEqual(self.m.at_cursor(self.m.link)[0], 10)
        self.m.load({**self.report, "end": 8000})
        self.assertIsNotNone(self.m.at_cursor(self.m.link))

    def test_event_jumps_show_the_saturated_value(self):
        for expected in (2940, 540):
            self.assertTrue(self.m.jump_event(-1, False))
            self.assertEqual(self.m.slot_at(self.m.column)[0], expected)
            self.assertEqual(self.m.at_cursor(self.m.link)[0], 95)
        self.assertFalse(self.m.jump_event(-1, False))

    def test_any_host_jumps_visit_every_event_once(self):
        self.m.go(0)
        seen = []
        while self.m.jump_event(1, True):
            seen.append((self.m.key[0], self.m.column))
        self.assertEqual(seen, [("a", 9), ("b", 9), ("a", 49)])

    def test_zoom_and_move_keep_cursor_visible(self):
        self.m.go(3000)
        self.m.zoom(0.25)
        for step in (-7, 40, 500, -900):
            self.m.move_time(step)
            self.assertGreaterEqual(self.m.cursor, self.m.view_start)
            self.assertLessEqual(self.m.cursor, self.m.view_start + self.m.span)
        self.m.zoom(100)
        self.assertEqual((self.m.view_start, self.m.span), (0, 6000))

    def test_top_ranks_by_utilisation_at_cursor(self):
        self.m.go(2970)
        self.assertEqual(self.m.items()[0]["host"], "a")
        self.assertEqual(self.m.at_cursor(self.m.items()[0])[0], 95)

    def test_same_item_is_kept_on_another_host(self):
        self.m.load({**self.report, "links": [v for v in self.report["links"] if v["host"] == "b"],
                     "events": []})
        self.assertEqual(self.m.key, ("b", "eth0"))

    def test_choosing_an_event_moves_the_cursor(self):
        self.m.select_event(2)
        self.assertEqual((self.m.key, self.m.column), (("a", "eth0"), 49))

    def test_shows_an_event_of_another_report(self):
        self.m.show({"host": "a", "item": "eth0", "start": 2950})
        self.assertEqual((self.m.key, self.m.column), (("a", "eth0"), 49))

    def test_matches(self):
        names = {"eth1", "eth10", "lo"}
        self.assertTrue(matches("eth", "eth10", names))
        self.assertFalse(matches("eth1", "eth10", names))
        self.assertTrue(matches("lo, eth1", "eth1", names))

    def test_filters(self):
        self.m.item_filter = "eth1"
        self.m.fix_selection()
        self.assertEqual(self.m.key, ("a", "eth1"))
        self.m.item_filter, self.m.over_only = "", True
        self.assertEqual([(v["host"], v["item"]) for v in self.m.items()],
                         [("a", "eth0"), ("b", "eth0")])

    def test_peak_in_boundaries_and_gaps(self):
        link = self.m.links["a", "eth0"]
        self.assertEqual(peak_in(link, 600, 660)[0], 10)
        self.assertIsNone(peak_in(link, 7000, 7100))

    def test_braille_heights(self):
        self.assertEqual(braille(100, 100, 0, 1), "⣿")
        self.assertEqual(braille(0, None, 0, 1), "⡀")
        self.assertEqual(braille(None, None, 0, 1), "\u2800")


if __name__ == "__main__":
    unittest.main()
