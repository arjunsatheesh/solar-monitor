# Solar Monitor for an Enphase System

A self-hosted dashboard and alert service for a home Enphase solar system. It reads the Envoy gateway on your local network, so it works without the Enphase app and keeps running through internet outages.

The setup described here is a 6 kW array with 10 **Enphase IQ8P** microinverters. Each IQ8P has a 480 W AC rating, so the array's AC ceiling is 4.8 kW.

## What it shows

- **Right now:** live output from the production CT meter.
- **Today, last 7 days, lifetime:** energy totals from the Envoy.
- **Energy flow:** solar, house load, grid import and export, and self-consumption, from the production and net-consumption CT meters. A check confirms that solar + grid equals house load.
- **Arrays:** output per phase (Red, Blue, Yellow), with a total.
- **Panels:** one tile per IQ8P, showing its output, peak, time at the rated limit, and last report. Tap a tile on a phone for details.
- **History:** Production, and Grid Net Use (import, export, net, house use and self-consumption). Each has Day, Week, Month and Year views. Day views show hourly bars.

## What it alerts on (via ntfy)

- A panel stops reporting, or comes back.
- A panel's output stays well below the others during the day.
- Zero output during daylight hours, and recovery.
- The Envoy is unreachable, and when it returns.
- Production starts and ends each day.
- A daily summary, sent at 18:30 IST by default.

[ntfy](https://ntfy.sh) is a free push-notification service. Install its app on your phone and subscribe to a topic name. Anyone who knows the topic name can read it, so choose a long random name.

## Requirements

- An Enphase Envoy on your local network, with a local access token. Owner tokens last about one year.
- Production and net-consumption CT clamps, if you want the energy flow and grid figures.
- Docker and Docker Compose on a machine that stays on, such as a home server.
- Optional: an ntfy topic for alerts.

## Setup

1. Copy the `exporter/` and `dashboard/` folders to your server.
2. In `exporter/`, create a `.env` file. Replace the placeholder values:

   ```
   ENVOY_URL=https://YOUR_ENVOY_IP
   ENVOY_TOKEN=your-envoy-token
   POLL_INTERVAL=60
   NTFY_TOPIC=your-ntfy-topic
   ```

3. Start the exporter:

   ```
   cd exporter
   docker compose up -d
   ```

   It serves JSON on port 9877.

4. Start the dashboard:

   ```
   cd ../dashboard
   docker compose up -d
   ```

   Open `http://YOUR_SERVER_IP:8002/` in a browser. The page reads the exporter from the same address, so it works on the LAN or over Tailscale without changes.

   The dashboard shows panels in one row until you add your roof layout to `dashboard/html/index.html`, in the `LAYOUT` constant. Each row lists the panel serials from west to east.

5. Copy `exporter/arrays.example.json` to `exporter/arrays.json`, and replace the placeholder serials with your inverter serial numbers, grouped by phase. Keep `arrays.json` out of Git; it's listed in `.gitignore`.

## Configuration

These settings can go in `.env`. The defaults are in brackets.

| Setting | Purpose |
|---|---|
| `ENVOY_URL` | Envoy address, for example `https://YOUR_ENVOY_IP` (required) |
| `ENVOY_TOKEN` | Envoy local access token (required) |
| `POLL_INTERVAL` | Seconds between polls [30] |
| `PORT` | Exporter port [9877] |
| `CAP_W` | Inverter AC limit in watts [480] |
| `NEAR_CAP_W` | Output counted as "at limit" [479] |
| `NTFY_SERVER` | ntfy server [https://ntfy.sh] |
| `NTFY_TOPIC` | ntfy topic; empty turns alerts off [empty] |
| `DAY_START`, `DAY_END` | IST hours when daylight checks run [9, 15] |
| `ZERO_W`, `ZERO_MINUTES` | Zero-output alert threshold and duration [50, 15] |
| `FAIL_POLLS` | Failed polls in a row before the Envoy alert [5] |
| `STALE_MIN` | Minutes without a report before a panel counts as offline [30] |
| `LOW_PCT`, `LOW_POLLS`, `LOW_MIN_SYSTEM_W` | Low-panel alert settings [0.85, 3, 2000] |
| `START_W` | Output that counts as production starting [50] |
| `SUMMARY_HOUR`, `SUMMARY_MIN` | Daily summary time, IST [18, 30] |

## Exporter endpoints

- `/json`: current state, panels, arrays and energy
- `/history`: daily totals and 5-minute power curves
- `/energyday`: daily grid, house and solar totals, with hourly curves
- `/metrics`: Prometheus-style metrics

## Data files

The exporter writes its state to JSON files in its folder: history, peaks, capacity stats, daily and daily-log totals, energy log, events and the daily summary. They're not in this repo, because they contain your data.

## Checking the setup

`exporter/validate_solar_dashboard.py` runs checks against a running exporter and dashboard:

```
python3 validate_solar_dashboard.py --exporter http://YOUR_SERVER_IP:9877 --dashboard http://YOUR_SERVER_IP:8002/
```

## Notes

- Totals from the Envoy can read 0 or be wrong after a power cut or Envoy restart. The meter figures keep working in that case.
- The inverters can run slightly above their rating (for example 484–487 W on an IQ8P), so peaks above 480 W are normal.
- Server logs and times are in UTC. The dashboard shows local (IST) times.
