# WE Tracker

A self-hosted real-time quota tracking dashboard and Prometheus metrics exporter for Telecom Egypt (WE) fixed broadband lines. It polls account balances on a jittered schedule, caches live sessions to minimize authentication requests, calculates start-of-day intraday pacing, and exposes structured metrics for Grafana.

<img width="1622" height="929" alt="image" src="https://github.com/user-attachments/assets/f7ca06c9-bbff-4fc7-9119-cc58997634bc" />


## Features

### Quota Tracking and Pacing

* **Multi-Line Support:** Manage multiple Telecom Egypt accounts through the web UI with persistent configuration stored in `data/config.json`.
* **Session Caching and Anti-Lockout:** Reuses authenticated tokens across polling cycles, injects random polling jitter (9 to 11 minutes), supports optional FlareSolverr cookie harvesting, and enforces a 62-minute cooldown if an upstream lockout occurs.
* **Inclusive Day Counting (1-30 Days):** Converts Telecom Egypt's zero-indexed `remainingDaysForRenewal` (0-29) into inclusive remaining days (`days_left = raw_days + 1`) so day 0 is counted as 1 full remaining day.
* **Streaming Quota X 2 Normalization:** Doubles both the total allocation and consumption for `Streaming quota X 2` plans (for example, 150 GB raw becomes 300 GB effective) across plan cards, line totals, historical charts, and Prometheus metrics. Includes a toggle in UI Settings to switch between 2x effective and 1x raw ISP values.
* **Start-of-Day (00:00) Pacing Lock:** Locks each plan's ideal daily burn rate (`start_of_day_gb / days_left`) to the earliest 00:00 balance snapshot of the current day.
* **Dual Progress Bar Markers:**
  * **White Tick Mark:** Marks the 00:00 start-of-day quota balance.
  * **Amber Tick Mark:** Marks today's target floor (`start_of_day_gb - ideal_daily_burn`).
  * **Intraday Burn Indicator:** Displays `Today: -X.XX GB` in green while within today's daily allowance and switches to red if consumption exceeds the ideal daily target.
* **Depletion Forecasting:** Calculates days remaining at the current 24-hour burn rate alongside configurable short-term usage deltas (10M to 24H) and automatically hides depleted plans under 0.5 GB with a reveal toggle.

<img width="1567" height="936" alt="image" src="https://github.com/user-attachments/assets/04f92dd5-e04b-45d2-bb67-c2f8535d4924" />


### Dashboard and Visualization

* **Interactive History Modal:** Click any line or sub-plan card to inspect historical usage over `12H`, `24H`, `3D`, `7D`, `30D`, `ALL`, or a specific date with 12-hour AM/PM labels.
* **Stacked Quota Line and Aggregated Burn Bars:** Toggle between stacked remaining quota area charts and aggregated consumption bar charts (hourly buckets for ranges up to 3 days; daily buckets for 7 days and longer).
* **Point-to-Point Measurement and CSV Export:** Click any two points on the line chart to calculate the exact GB delta between them, or export the visible chart range to CSV.
* **Hover Sparklines:** Hovering over a plan card overlays a frosted right-side 24-hour trend line.
* **Themes and Display Modes:** Includes Slate (Dark), Clean (Light), Ocean, Forest, Cyberpunk, and Homarr themes, plus TV/Kiosk fullscreen mode and single-line `?iframe=<line_id>` embedding for dashboards like Homarr.
* **One-Click Summary Copy:** Click a line title to copy a formatted quota and burn-rate summary to the clipboard.

### Monitoring and Integrations

* **Native Prometheus Exporter:** Exposes line-level and per-plan quota, pacing, and intraday burn gauges at `/metrics`.
* **Optional Local Network Leaderboard:** Automatically displays a 24-hour top consumer grid if `data/netflow.json` is populated externally.

## Project Structure

```text
we-tracker/
├── docker-compose.yml
├── Dockerfile
├── tracker.py            # Flask server, background poller, and /metrics exporter
├── html/
│   └── index.html        # Single-file web dashboard
└── data/                 # Persistent volume (config, line history, session caches)
    ├── config.json
    ├── line_<number>.json
    ├── session_line_<number>.json
    └── netflow.json      # Optional
```

## Deployment

### Docker Compose

Deploy `we-tracker` alongside `flaresolverr` so both services communicate directly over the internal Docker network. Mount both `./data` and `./html` as volumes so configuration, history, and frontend edits persist without rebuilding the container:

```yaml
services:
  flaresolverr:
    image: ghcr.io/flaresolverr/flaresolverr:latest
    container_name: flaresolverr
    restart: unless-stopped
    environment:
      - LOG_LEVEL=info
      - TZ=Africa/Cairo
    ports:
      - "8191:8191"

  we-tracker:
    image: ghcr.io/mahmoudstellar/we-tracker:latest
    container_name: we-tracker
    restart: unless-stopped
    depends_on:
      - flaresolverr
    ports:
      - "9080:80"
    volumes:
      - ./data:/app/data
    environment:
      - TZ=Africa/Cairo
      - USE_FLARESOLVERR=true
      - FLARESOLVERR_URL=http://flaresolverr:8191/v1
      - REFRESH_INTERVAL=600
      - LOCKOUT_COOLDOWN=3720
```

Build and start the stack:

```bash
cd ~/we-tracker
docker compose up -d --build
```

If you already run an external FlareSolverr instance, remove the `flaresolverr` service and `depends_on` block and point `FLARESOLVERR_URL` to your existing endpoint (or set `USE_FLARESOLVERR=false` to disable cookie harvesting).

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `USE_FLARESOLVERR` | `true` | Enable FlareSolverr cookie harvesting prior to authentication. |
| `FLARESOLVERR_URL` | `http://flaresolverr:8191/v1` | Endpoint URL for the FlareSolverr instance. |
| `REFRESH_INTERVAL` | `600` | Base polling interval in seconds (actual sleep uses +/- 60s random jitter). |
| `LOCKOUT_COOLDOWN` | `3720` | Per-account pause in seconds after a Telecom Egypt lockout response. |

## Usage

1. Open the dashboard in a browser (`http://<host-ip>:9080`).
2. Click **Settings & DB** in the floating bottom bar to add your Telecom Egypt landline number, password, and display alias.
3. Configure alert thresholds, sparkline ranges, short-term delta windows, theme, and the 2x Streaming multiplier in the **UI & Themes** tab.

### iFrame Embedding

To embed a single line card without headers or floating controls (for Homarr or similar dashboards), pass the line ID via the `iframe` query parameter:

```text
http://<host-ip>:9080/?iframe=line_<number>
```

### Keyboard Shortcuts

| Key | Action |
| --- | --- |
| `T` | Cycle through available UI themes |
| `R` | Trigger an immediate sync for all configured accounts |
| `Esc` | Close active settings or chart modals |

## API Endpoints

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/` | Serves the web dashboard (`html/index.html`). |
| `GET` | `/api/accounts` | Returns configured accounts (ID, number, alias). |
| `POST` | `/api/accounts` | Adds or updates an account and starts an immediate background sync. |
| `DELETE` | `/api/accounts/<line_id>` | Removes an account along with its cached session and history JSON. |
| `POST` | `/api/sync/<line_id>` | Forces an immediate quota fetch for the specified line. |
| `GET` | `/data/<filename>` | Serves raw JSON history or `netflow.json`. |
| `GET` | `/metrics` | Exports Prometheus metrics (`text/plain; version=0.0.4`). |

## Prometheus and Grafana Integration

### Scrape Configuration

Add `we-tracker` to your `prometheus.yml`:

```yaml
scrape_configs:
  - job_name: 'we-tracker'
    scrape_interval: 1m
    static_configs:
      - targets: ['<host-ip>:9080']
```

### Exported Metrics

All metrics reflect the 2x effective multiplier for `Streaming quota X 2`, inclusive day counting (`days_left = raw_days + 1`), and 00:00 start-of-day locking.

#### Line-Level Metrics (Labels: `line_id`, `line_name`)

| Metric | Description |
| --- | --- |
| `we_quota_total_gb` | Effective total line quota in GB. |
| `we_quota_used_gb` | Effective used line quota in GB. |
| `we_quota_remain_gb` | Effective remaining line quota in GB. |
| `we_quota_days_left` | Inclusive remaining days until renewal (1-30). |
| `we_quota_ideal_burn_gb` | Combined locked daily ideal burn allowance in GB/day. |
| `we_quota_burned_today_gb` | Total GB consumed since 00:00 today across active plans. |
| `we_quota_status` | Line sync status (`1` = healthy, `0` = blocked/error). |

#### Plan-Level Metrics (Labels: `line_id`, `line_name`, `plan_name`)

| Metric | Description |
| --- | --- |
| `we_quota_plan_current_gb` | Current remaining balance for the sub-plan in GB. |
| `we_quota_plan_initial_gb` | Initial allocation for the sub-plan in GB. |
| `we_quota_plan_days_left` | Inclusive remaining renewal days for the sub-plan. |
| `we_quota_plan_start_of_day_gb` | Balance snapshot at 00:00 for the current day. |
| `we_quota_plan_ideal_burn_gb` | Locked daily ideal burn rate (`start_of_day_gb / days_left`). |
| `we_quota_plan_target_floor_gb` | Target end-of-day remaining balance (`start_of_day_gb - ideal_burn`). |
| `we_quota_plan_burned_today_gb` | GB consumed on the sub-plan since 00:00 today. |
| `we_quota_plan_burn_24h_gb` | Rolling 24-hour GB consumption for the sub-plan. |

## Troubleshooting

* **Timeouts or `retCode=9999` (`QuerySubscribers exceeds the maximum`):** Telecom Egypt occasionally performs nightly maintenance (typically between 04:00 and 06:00 EET). Cached quota data and `/metrics` remain available during upstream outages, and the background poller recovers automatically on the next cycle.
* **Lockout Cooldown (`60301025072100001` / `60301025072100002`):** Avoid repeated manual force-syncs if authentication fails. The poller automatically pauses polling for the affected line for `LOCKOUT_COOLDOWN` seconds (default 62 minutes) to allow the upstream lock to clear.
* **Frontend Changes Not Appearing:** Confirm `./html:/app/html` is mounted in `docker-compose.yml` and perform a hard refresh (`Ctrl + F5`) in your browser.
