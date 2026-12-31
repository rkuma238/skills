# sar link saturation

Shows which host's network link saturated, and when, from `sar` history.

![sar_top with simulated data](docs/sar-top.png)

| File | Runs on | Purpose |
|---|---|---|
| `sar_agent.py` | each host | Serves sar history as JSON over HTTP |
| `sar_top.py` | your machine | btop-style terminal view with vi keys |
| `sar_saturation.py` | your machine | Writes an HTML report, optionally CSV |

Python 3.8+ and sysstat 12+; no Python packages to install.

## Try it

    ./sar_top.py --demo          # simulated data
    ./sar_saturation.py --demo   # writes saturation.html

## Set up a host

1. Install and enable sysstat. The default interval is 10 minutes, which averages
   short bursts away. For saturation work use 1 minute: run
   `systemctl edit sysstat-collect.timer` and enter

       [Timer]
       OnCalendar=
       OnCalendar=*:00/1

2. Copy `sar_agent.py` to `/opt/sar-agent/` and `sar-agent.service` to
   `/etc/systemd/system/`.
3. Write `SAR_TOKEN=<long random string>` to `/etc/sar-agent.env`, mode 0600.
4. `systemctl enable --now sar-agent`

Without `--cert`/`--key` the token and data travel unencrypted. Add them, or keep the
port (8099) on a private network.

## Collect

Copy `hosts.example.json` to `hosts.json`, then:

    export SAR_TOKEN=...
    ./sar_top.py --config hosts.json --since 24h
    ./sar_top.py --config hosts.json --host db01 --iface eth0
    ./sar_saturation.py --config hosts.json --since 7d --csv events.csv

### Pick a date and time slot

    ./sar_top.py --config hosts.json --date yesterday
    ./sar_top.py --config hosts.json --date 2026-12-28..2026-12-30 --slot 09:00-18:00
    ./sar_top.py --config hosts.json --date "2026-12-30 09:15..2026-12-30 10:45"

`--slot` applies on every day in the range and may run past midnight (`22:00-06:00`).
Times are local to the machine running the tool. In `sar_top.py` press `d` or `t` to
change them; the HTML report has the same controls, within the range it was built for.
How far back you can go depends on how long each host keeps its sar files.

No agent? Save `sadf -j /var/log/sysstat/sa31 -- -n DEV,EDEV` to a file and pass
`--sadf db01=file.json`, or set `"raw_url": true` for a URL that returns that output.

`sar_saturation.py` exits 1 if any host could not be collected.

## Keys in sar_top

| Key | Action |
|---|---|
| `Tab` | next pane: Hosts, Interfaces, Top |
| `j` `k` `gg` `G` | select |
| `h` `l` `H` `L` `0` `$` | move along the timeline |
| `n` `N` | next / previous saturation on this interface |
| `]` `[` | next / previous saturation on any host |
| `+` `-` | zoom |
| `d` | filter by date or date range, empty clears |
| `t` | filter by daily time slot, empty clears |
| `/` | filter hosts, `Esc` clears |
| `s` | sort Top |
| `!` | hosts or interfaces that could not be measured |
| `?` `q` | help, quit |

Counts work: `5j`, `20l`.

## Reading the numbers

- Utilisation is the busier direction as a share of link speed (both directions added
  on half duplex). Saturated means 80% or more; change it with `--threshold`.
- Each graph column shows the peak sample in its time slot. A sample is itself an
  average over the sar interval.
- Many VMs report no link speed, and sar then prints 0%. Those interfaces are listed as
  problems rather than shown as idle. Set `speed_mbps` for them in `hosts.json`.
- "Top" ranks links. sar does not record network traffic per process.
- Loopback, bridge and container interfaces are skipped; see `--exclude`.
- Compressed sar files (`.xz`, `.gz`) are reported but not read.

Tests: `python3 -m unittest`
