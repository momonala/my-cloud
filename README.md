# my-cloud

[![CI](https://github.com/momonala/my-cloud/actions/workflows/ci.yml/badge.svg)](https://github.com/momonala/my-cloud/actions/workflows/ci.yml)

Tracks iCloud devices and AirTags from Apple's Find My data: locations, history and movement alerts, with distance from
a configured home point. It has a command line, a small web app, and an API that the Find My mini app in Hub (the
iPhone app) reads.

Apple splits this across two unrelated systems, so this project has two backends behind one shared data model:

| Source | Covers | Mechanism |
|--------|--------|-----------|
| `src/findmy/devices.py` | iPhones, iPads, Macs, AirPods | Classic Find My iPhone API: the device reports its own location |
| `src/findmy/airtags.py` | AirTags, Sualio/ACCUTag/Smart Card trackers | Crowdsourced Find My network: nearby Apple devices relay encrypted BLE beacons |

## Quick start

Needs [uv](https://github.com/astral-sh/uv) and Python 3.13 (`cryptography` has no 3.14 wheel, so `pyproject.toml` caps
it). Reading tracker keys and the first login for trackers need macOS 14 or later, on a Mac paired with the trackers.

```bash
uv sync
cp .env.example .env            # then fill it in, see Configuration
uv run mycloud all              # first run asks for a 2FA code and Keychain access
uv run mycloud serve            # http://localhost:5016
```

| Command | Does |
|---------|------|
| `mycloud devices` | Locate iCloud devices |
| `mycloud airtags` | Locate AirTags and other trackers |
| `mycloud all` | Both, in one table |
| `mycloud refresh-keys` | Re-read tracker keys from the Keychain, without locating anything |
| `mycloud serve` | Web app and API, with the poller running inside it (`--host`, `--port`, `--no-poll`) |
| `mycloud poll` | Only the poller, for use with `serve --no-poll` |

The lookup commands take `--sort {name,distance,age}` (default `distance`) and `--json`. `airtags` and `all` also take
`--refresh-keys`, needed after pairing a new tracker.

```bash
uv run mycloud airtags --json | jq '.[] | select(.distance_m > 100)'
```

Rows are green when seen within the hour, yellow when older and dim when there is no location.

```
                                                       AirTags
┏━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
┃ Name               ┃ Kind                    ┃ Location             ┃ Distance ┃         Age ┃ Last seen           ┃
┡━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
│ Sunglasses         │ AirTag (2nd generation) │ 52.52000, 13.40500 │      5 m │   8 min ago │ 2026-08-12 11:39:20 │
│ e-bike             │ AirTag (2nd generation) │ 52.52000, 13.40500 │     11 m │ 300 min ago │ 2026-08-12 06:46:50 │
│ Spare keys outside │ Sualio Tag              │ 52.52000, 13.40500 │    103 m │  35 min ago │ 2026-08-12 11:11:50 │
│ Pink Bike          │ ACCUTag                 │ unavailable          │        - │           - │ -                   │
└────────────────────┴─────────────────────────┴──────────────────────┴──────────┴─────────────┴─────────────────────┘
                                                  11 items in 9.1s
```

`./test-and-lint.sh` runs pytest, `ruff format --check` and `ruff check`, as does CI. The tests never call Apple, so the
live fetch code is not covered.

## Configuration

Non-secret settings are under `[tool.config]` in `pyproject.toml`: the port, the Spyglass host, and the service-monitor
URL that alerts go through. `uv run config --all` prints them.

Secrets are in `.env`:

| Variable | Needed for |
|----------|------------|
| `HOME_LATITUDE`, `HOME_LONGITUDE` | Required, the app won't start without them. Every distance is measured from here |
| `ICLOUD_USERNAME`, `ICLOUD_PASSWORD` | Logging in to iCloud. Quote the password: an unquoted `#` starts a comment and cuts the value short |
| `GOOGLE_MAPS_API_KEY` | The dashboard's map. Needs the Map Tiles API enabled. Without it the map is blank |
| `API_WRITE_TOKEN` | Optional. Requires a matching `X-Api-Token` header on every write |

Without `API_WRITE_TOKEN`, anyone who can reach the app can change icons and alerts. Neither the dashboard nor Hub sends
the header, so setting it blocks their edits too. Reads, including locations and the home coordinates, are always open.

`.icloud_session/` (git-ignored) caches the Apple logins and tracker keys, so later runs skip 2FA. See
[Key caching](#key-caching).

## Running on the Pi

It runs as `projects_my-cloud`, at `my-cloud.mnalavadi.org`, with the poller inside the web process. Deploy with
`deploy code pull`, which also applies any new [migration](#schema-migrations) on restart.

The Pi can't create tracker keys or the first tracker login, because both need a Mac. Create them locally, then send
`.env` and `.icloud_session/` over:

```bash
uv run mycloud all
deploy secrets push
deploy restart
```

This replaces the Pi's own copies, which it keeps refreshing, so do it only for setup, a new tracker or an expired
login. `deploy copy push` sends both as well.

**When a login expires**, the dashboard keeps showing the last known data and the log says
`the session may need re-authenticating` after three failed cycles. Retries slow down to every 15 minutes. If Apple asks
for a 2FA code for iCloud devices, the poller stops trying to log in until the session files change, because each
attempt sends a sign-in prompt to all of the account's devices. To fix that, run `uv run mycloud devices` in the
project on the Pi.

The unit sets `RuntimeDirectory=`, which gives the service a RAM copy of the session files that libraries rewrite
constantly, to spare the SD card. Changes are written back hourly and on shutdown (`src/core/ram_files.py`).

## How it works

```mermaid
flowchart LR
    subgraph Apple
        FMIP[Find My iPhone API]
        ACSN[Find My network<br/>encrypted reports]
    end
    subgraph Mac["Mac, first run only"]
        KC[Keychain and<br/>OwnedBeacons]
    end
    subgraph App
        FM["devices.py<br/>fetch_devices()"]
        AT["airtags.py<br/>fetch_airtags()"]
        POLL["poller.py"]
        CLI["cli.py"]
        API["/api/findmy/*"]
    end

    FMIP -->|pyicloud| FM
    ACSN -->|findmy| AT
    KC -->|tracker keys| TJ[(trackers.json)]
    TJ --> AT
    FM & AT --> CLI
    FM & AT -->|every 60s| POLL
    POLL --> DB[(data/findmy.db)]
    DB <--> API
    API <--> UI[Dashboard and Hub]
    POLL -->|alerts| SM[service-monitor] -->|push| UI
```

Both backends return `list[TrackedItem]` (`src/findmy/tracking.py`), so the command line and the poller treat them the
same. An item's `location` is either a full fix (coordinates and time) or `None`.

Requests never wait for Apple. The poller fetches once a minute and writes to SQLite, and the API only reads and writes
that file. Only one process may poll: if you ever run more than one web worker, start them with `--no-poll` and run
`mycloud poll` separately.

Devices are identified by Apple's own id, so an `id` survives a rename in the Find My app. Third-party tags for which
Apple leaves the id empty get a hash of their master key instead.

### Data

`data/findmy.db` has six tables:

| Table | Holds |
|-------|-------|
| `devices` | Latest name, kind and battery level |
| `location_history` | One row per fix, written only when the coordinates change |
| `device_icons` | Marker emoji chosen in the dashboard or Hub. Apple doesn't expose the ones set in Find My |
| `alerts` | Alert settings, and whether the device is inside the radius |
| `alert_events` | One row per alert fired |
| `tracker_alignment` | Where each tracker is in its key rotation, see [Key caching](#key-caching) |

### Alerts

- `movement` fires when two consecutive fixes are more than `threshold_m` apart.
- `enter` and `exit` fire when a device crosses `threshold_m` from its anchor: home, or a saved point.

Each alert waits at least five minutes before firing again. An `enter` or `exit` held back by that wait fires on a later
fix if it still applies.

Alerts reach the phone through service-monitor's `POST /api/alert` on the same machine, which holds the Apple push key.
If it can't be reached, the alert is logged, still shows as triggered on the dashboard, and is not sent again.

### Map tiles

Google's tiles need a session token created by the server and are billed per request, with 100k free a month.
`src/maps/google_tiles.py` gets the token, proxies each tile so the key stays on the server, and caches it in
`data/google_tiles/` for 30 days. Compare the `google_tiles_downloaded` and `google_tiles_served` metrics for the cache
hit rate.

The dashboard loads [Leaflet](https://leafletjs.com/) from a CDN, so it needs internet access.

### Schema migrations

[Alembic](https://alembic.sqlalchemy.org/) owns the schema (`migrations/`). `mycloud serve` and `mycloud poll` run
`alembic upgrade head` on every start, so a deploy needs no migration step.

To change the schema, run `uv run alembic revision -m "add whatever column"` and write `upgrade()` by hand with
`op.execute("...")`. There are no ORM models, so `--autogenerate` has nothing to compare.

## API

| Route | Returns |
|-------|---------|
| `GET /` | Redirects to `/findmy` |
| `GET /findmy` | The dashboard (`GET /dashboard` redirects here) |
| `GET /api/config` | Google map types on offer, empty without a key |
| `GET /api/tiles/google/<map_type>/<z>/<x>/<y>` | One proxied map tile |
| `GET /api/findmy/config` | Home coordinates |
| `GET /api/findmy/status` | When the poller last succeeded |
| `GET /api/findmy/locations` | Every device with its latest fix, battery level and distance from home |
| `GET /api/findmy/locations/<id>` | The same for one device |
| `GET /api/findmy/locations/<id>/history` | Its fixes, newest first. `?since=<ISO8601>` and `?limit=<N>` narrow it |
| `PUT /api/findmy/locations/<id>/icon` | Sets (`{"emoji": "🚲"}`) or clears (`{"emoji": null}`) the marker emoji |
| `GET /api/findmy/alerts` | All alerts |
| `POST /api/findmy/alerts` | Creates an alert |
| `PUT /api/findmy/alerts/<id>` | Changes an alert's type, threshold and anchor. The device is fixed |
| `DELETE /api/findmy/alerts/<id>` | Deletes an alert |

An alert body:

```json
{"device_id": "...", "alert_type": "exit", "threshold_m": 200, "anchor": "current", "anchor_name": "Office"}
```

`anchor` is `home` (default), `current` (the device's location right now, stored as a fixed point) or, on `PUT` only,
`saved` (keep the stored point). `anchor_name` is an optional label for a fixed point. Movement alerts ignore both.

## Tracker internals

### Why two libraries

`pyicloud` can't see AirTags. They have no network connection, so their location exists only as reports from nearby
Apple devices, encrypted to each tracker's public key. Decrypting those needs the tracker's private key, which is in
`~/Library/com.apple.icloud.searchpartyd/OwnedBeacons/` on a Mac paired with it. `findmy` handles that path.

The `pyicloud` package on PyPI is the maintained [timlaing fork](https://github.com/timlaing/pyicloud), not the
original `picklepete/pyicloud`.

### Key caching

A tracker's keys are fixed when it is paired. `src/findmy/airtags.py` caches them in `.icloud_session/trackers.json`
and reads the Keychain only on the first run or when refreshing keys. Nothing else writes that file.

**`trackers.json` holds the master keys in plain text.** Anyone with it can locate those trackers for as long as they
stay paired, and a leaked key can't be rotated. Keep it at mode 400 inside `.icloud_session/`, and never move the keys
into `data/findmy.db`, which the backup jobs copy.

Where each tracker is in its key rotation (its alignment) changes every cycle, so it lives in the `tracker_alignment`
table. It is only a cache. Without it, a lookup scans up to a week of keys.

### Moving to another Mac

The keys aren't tied to a Mac, so copying the whole `.icloud_session/` directory is enough, with no re-pairing:

```bash
scp -pr .icloud_session new-mac:/path/to/my-cloud/
```

If Apple then rejects the session and asks for 2FA, delete only `findmy_account.json` and `ani_libs.bin` and log in
again. Keep `trackers.json`: a Mac that never paired the trackers can't recreate it.

### Batched report fetching

`findmy`'s own `fetch_location()` looks up one tracker at a time, with one request per 290 keys. Apple's endpoint
accepts a list of key groups, and the 290-key cap applies to each group rather than the request.
`src/findmy/batch_reports.py` uses that: one request round for everyone's newest keys, then one sweep of the past week
for the trackers that didn't answer. On 11 trackers this cut about 27 requests to 3, and 14.1 s to 9.1 s.

It relies on `findmy` internals (`fetch_raw_reports`, `LocationReport.decrypt`, `update_alignment`), so `findmy` is
pinned to an exact version.

Don't try to run lookups in parallel. Every request needs fresh Anisette headers (Apple's device authentication) from an
emulated ARM library that slows down badly under concurrent use. Most of the remaining time is key derivation, not
network.

### Why RAM saw-tooths

Memory climbs by a few MB an hour and then drops back, forever. This is expected.

Each Anisette header leaves 40-50 kB in the emulator's code buffer, which is only freed with the emulator itself. Left
alone, the process grows by about 69 MB a day. `_get_anisette_provider` in `src/findmy/airtags.py` therefore rebuilds
the emulator every 200 uses, which caps the buffer at about 10 MB. Both cleanup steps there are needed, the explicit
release and the `gc.collect()`. Without either one, old emulators pile up and memory use is worse than with no
rebuilding.

As a backstop, the systemd unit sets `MemoryMax=512M` and `Restart=always`. Normal use is about 165 MB, so hitting the
limit means the rebuilding has stopped working, not that the limit is too low.

The emulator is also why the service uses about 12% of a core. Raising `POLL_INTERVAL_SECONDS` in
`src/findmy/poller.py` lowers both costs.

## Observability

Logs and metrics go to [Spyglass](https://github.com/momonala/spyglass) through `src/core/telemetry.py`. Import
`metrics` from there to add one. Never call `spyglass.initialize()` a second time in a process: it attaches a duplicate
log handler and every line ships twice.

Metric names are prefixed `my-cloud.{function}.`:

| Metric | Meaning |
|--------|---------|
| `_poll_once.duration` | Time for one poll cycle, both fetches plus the database write |
| `run_forever.failure`, `run_forever.consecutive_failures` | Failed cycles, and the current streak |
| `_check_movement.movement_triggered` | A movement alert fired |
| `_check_radius_crossing.enter_triggered`, `exit_triggered` | An enter or exit alert fired |
| `_notify.push_failed` | An alert fired but the push failed |

## Project structure

`web/` imports `findmy/`, `maps/` and `core/`. `findmy/` imports `core/`. `core/` imports nothing from the project.

```
my-cloud/
├── src/
│   ├── cli.py                # `mycloud` entry point
│   ├── core/                 # Config, secrets, database connection, telemetry, RAM session files
│   ├── findmy/               # Tracking: the two backends, poller, alerts, queries
│   ├── maps/google_tiles.py  # Map tile proxy and cache
│   └── web/
│       ├── app.py            # App factory
│       ├── nav.py            # The pages the nav bar lists
│       ├── auth.py           # Write token check
│       ├── static/, templates/   # Shared by every page
│       └── findmy/           # The Find My page, its API and its assets
├── migrations/               # Alembic migrations
├── tests/
└── install/                  # systemd unit and one-time Pi setup
```

### Adding a page

1. Create `src/web/<feature>/` with a `pages.py` blueprint (its own `url_prefix`, `template_folder` and
   `static_folder`) and, if needed, an `api.py` blueprint under `/api/<feature>`.
2. Add a template that extends `base.html` and fills the `title`, `head`, `content` and `scripts` blocks. The view
   passes `active_page=<slug>` so the nav marks it current.
3. Add an entry to `src/web/nav.py`, and its icon to `src/web/templates/_icons.html`.
4. Register the blueprint in `src/web/app.py`.
