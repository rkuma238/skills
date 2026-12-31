# sar explorer

Collects `sar` history from your hosts over HTTP and shows what ran out, on which host,
and when. Pick a parameter, then drill into hosts, items and time.

![Disk I/O, simulated data](docs/sar-top.png)

| File | Runs on | Purpose |
|---|---|---|
| `sar_agent.py` | each host | Serves sar history as JSON over HTTP |
| `sar_top.py` | your machine | btop-style terminal view with vi keys |
| `sar_saturation.py` | your machine | Writes an HTML report, optionally CSV |

Python 3.8+ and sysstat 12+; no Python packages to install.

## Try it

    ./sar_top.py --demo                          # simulated data
    ./sar_saturation.py --demo --metric disk     # writes saturation.html

## Parameters

| `--metric` | Headline value | Default limit |
|---|---|---|
| `cpu` | busy %, all CPUs and each core | 80% |
| `load` | 1-minute load / number of CPUs | 100% |
| `memory` | RAM not available to programs; swap in use | 90% |
| `disk` | % of time the disk was busy, plus latency, throughput, queue | 80% |
| `filesystem` | space used per mount, plus inodes | 90% |
| `network` | busier direction / link speed, plus rates and drops | 80% |
| `pressure` | % of time some task waited for CPU, I/O or memory | 20% |
| `paging` `tcp` `sockets` `tasks` | rates and counts | none; set `--threshold` |

## Set up a host

1. Install and enable sysstat. By default it leaves out filesystem, TCP, socket and
   possibly pressure data. To record everything, set `SADC_OPTIONS="-S XALL"` in
   `/etc/sysstat/sysstat` (Debian, Ubuntu) or `/etc/sysconfig/sysstat` (RHEL, SUSE).
2. The default interval is 10 minutes, which averages short bursts away. For 1 minute,
   run `systemctl edit sysstat-collect.timer` and enter

       [Timer]
       OnCalendar=
       OnCalendar=*:00/1

3. Copy `sar_agent.py` to `/opt/sar-agent/` and `sar-agent.service` to
   `/etc/systemd/system/`.
4. Write `SAR_TOKEN=<long random string>` to `/etc/sar-agent.env`, mode 0600.
5. `systemctl enable --now sar-agent`

Without `--cert`/`--key` the token and data travel unencrypted. Add them, or keep the
port (8099) on a private network.

## Use

Copy `hosts.example.json` to `hosts.json`, then:

    export SAR_TOKEN=...
    ./sar_top.py --config hosts.json             # start menu
    ./sar_top.py --config hosts.json --metric disk --host db01 --item sda \
        --date 2026-12-28..2026-12-30 --slot 09:00-18:00 --threshold 70 --over
    ./sar_saturation.py --config hosts.json --metric cpu --since 7d --csv events.csv

All data comes over the API; the tool never logs in to a host or reads local sar files.
If you already have a URL that returns `sadf -j FILE -- -A` output, put it in
`hosts.json` with `"raw_url": true` and skip the agent for that host.

To run it inside Vim: `:terminal ++curwin ./sar_top.py --config hosts.json`

### Footprint

- On a host: one Python process that sleeps until asked, then runs one `sadf` at a time
  at the lowest priority. It stores nothing.
- On your machine: nothing is written to disk by `sar_top.py`. It asks each host for the
  full range once, then only for new samples, and only when one is due. It keeps the
  data of the open parameter only.

`sar_saturation.py` exits 1 if any host could not be collected.

## Filters

Everything given on the command line is applied at launch. In `sar_top.py`, `f` shows
the same filters filled in, ready to change or clear.

| Command line | Key | Meaning |
|---|---|---|
| `--metric` | `m` | parameter; giving it skips the start menu |
| `--host` (repeatable) | `/` | host; in the view, part of a name or a list: `db,web01` |
| `--item` (repeatable) | `i` | interface, disk, core, mount... |
| `--date` | `d` | `2026-12-30`, `today`, `yesterday`, `2026-12-28..2026-12-30`, `2026-12-28..`; ends may have a time: `"2026-12-30 09:15..2026-12-30 10:45"` |
| `--slot` | `t` | time of day on every day shown; `22:00-06:00` runs past midnight |
| `--threshold` | `f` | the limit |
| `--over` | `o` | only items that went over the limit |

`--since 24h` (the default) and `--from`/`--to` set the range too. Times are local to
the machine running the tool. The HTML report has date, slot, host and item controls,
within the range it was built for. How far back you can go depends on how long each host
keeps its sar files.

## Other keys

| Key | Action |
|---|---|
| `Tab` | next pane: Hosts, Items, Top |
| `j` `k` `gg` `G` | select |
| `v` `V` | next / previous pair of graphs |
| `h` `l` `H` `L` `0` `$` | move along the timeline |
| `n` `N` | next / previous time this item was over the limit |
| `]` `[` | the same on any host |
| `+` `-` | zoom |
| `s` | sort Top |
| `!` | hosts or items that could not be measured |
| `?` `q` | help, quit |

Counts work: `5j`, `20l`. Host, cursor and zoom stay when you change parameter, so you
can compare one moment across parameters.

## Reading the numbers

- Each graph column shows the peak sample in its time slot. A sample is itself an
  average over the sar interval.
- Disk busy % means "at least one request in flight". SSD, NVMe and RAID can be 100% busy
  and still have room; check whether `AWAIT` and `QUEUE` rise too.
- Many VMs report no link speed, and sar then prints 0%. Those interfaces are listed as
  problems rather than shown as idle. Set `speed_mbps` for them in `hosts.json`.
- "Top" ranks items. sar data here is per host, not per process.
- Loopback, container and loop devices are skipped by default; see `--exclude`.
- Compressed sar files (`.xz`, `.gz`) are reported but not read.

Tests: `python3 -m unittest`
