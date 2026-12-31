import argparse
import re
import unittest
from datetime import datetime

from sar_agent import parse_sadf
from sar_saturation import (
    build_links, find_events, in_windows, parse_dates, parse_slot, slot_windows)
from sar_top import Model, braille, peak_in

NONE = re.compile("^$")


def sample(ts, rx=0, tx=0, ifutil=0, interval=60):
    return {"iface": "eth0", "ts": ts, "interval": interval, "rx_kb": rx, "tx_kb": tx,
            "ifutil": ifutil, "drops": 0}


def build(samples, host=None, links=None):
    return build_links({"name": "h", **(host or {})}, {"samples": samples, "links": links or {}},
                       0, 10**10, NONE)


class Tests(unittest.TestCase):
    def events(self, utils, threshold=80):
        points = [[ts, 60, u, 0, u, 0] for ts, u in utils]
        return find_events({"host": "h", "iface": "e", "points": points}, threshold)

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
        self.assertAlmostEqual(links[0]["points"][0][4], 100)

    def test_half_duplex_adds_directions(self):
        links, _ = build([sample(60, rx=6103.515625, tx=6103.515625)],
                         links={"eth0": {"speed_mbps": 100, "duplex": "half"}})
        self.assertEqual(links[0]["points"][0][2:5], [50, 50, 100])

    def test_recorded_ifutil_beats_current_speed(self):
        links, _ = build([sample(60, tx=1000, ifutil=90)], links={"eth0": {"speed_mbps": 10000}})
        self.assertEqual(links[0]["points"][0][3:5], [90, 90])

    def test_parse_rejects_local_time(self):
        doc = {"sysstat": {"hosts": [{"statistics": [{
            "timestamp": {"date": "2026-01-01", "time": "00:00:00", "utc": 0, "interval": 60},
            "network": {"net-dev": []}}]}]}}
        with self.assertRaises(ValueError):
            parse_sadf(doc)


def local(text):
    return datetime.fromisoformat(text).timestamp()


class TimeFilterTests(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(parse_dates("2026-03-01"), (local("2026-03-01"), local("2026-03-02")))
        self.assertEqual(parse_dates("2026-03-01..2026-03-03"),
                         (local("2026-03-01"), local("2026-03-04")))
        self.assertEqual(parse_dates("2026-03-01 09:30..2026-03-01 11:00"),
                         (local("2026-03-01 09:30"), local("2026-03-01 11:00")))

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


class ModelTests(unittest.TestCase):
    def setUp(self):
        def link(host, iface, busy):
            points = [[t, 60, 95 if t in busy else 10, 5, 95 if t in busy else 10, 0]
                      for t in range(60, 6001, 60)]
            return {"host": host, "iface": iface, "speed": 1000, "points": points}
        links = [link("a", "eth0", {600, 3000}), link("a", "eth1", set()), link("b", "eth0", {600})]
        self.report = {"start": 0, "end": 6000, "links": links, "failed": [], "warnings": [],
                       "slot": None,
                       "events": sorted((e for x in links for e in find_events(x, 80)),
                                        key=lambda e: e["start"])}
        self.m = Model(80)
        self.m.columns = 100
        self.m.load(self.report)

    def test_opens_on_worst_link_at_the_end(self):
        self.assertEqual((self.m.host, self.m.iface, self.m.column), ("a", "eth0", 99))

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
            seen.append((self.m.host, self.m.column))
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
        self.assertEqual(self.m.top()[0]["host"], "a")
        self.assertEqual(self.m.at_cursor(self.m.top()[0])[0], 95)

    def test_host_change_moves_to_an_existing_interface(self):
        self.m.iface = "eth1"
        self.m.select(1)
        self.assertEqual((self.m.host, self.m.iface), ("b", "eth0"))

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
