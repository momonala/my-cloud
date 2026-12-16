# my-cloud

[![CI](https://github.com/momonala/my-cloud/actions/workflows/ci.yml/badge.svg)](https://github.com/momonala/my-cloud/actions/workflows/ci.yml)

Personal iCloud tools behind one Apple session and one web app: **Find My** locates devices and AirTags
and alerts on Telegram when something moves; **Photos** backs the iCloud library up to an external drive,
so originals can be freed from iCloud, and browses the backup at `/photos`.

## Quick start

Needs Python 3.13, [uv](https://github.com/astral-sh/uv), and macOS for AirTags (their keys come from this
Mac's Find My data).

```bash
uv sync
cp .env.example .env           # then put your Apple ID in it
uv run mycloud devices         # sign in once at a terminal; caches 2FA in .icloud_session/
uv run mycloud serve           # web UI on http://127.0.0.1:5016
```

`serve` cannot prompt for 2FA, so sign in at a console first or it comes up empty. If the session expires,
the poller logs a warning each cycle and backs off; re-run `mycloud devices`.

## Find My

```bash
uv run mycloud devices | airtags | all     # --sort {name,distance,age}, --json
uv run mycloud airtags --refresh-keys      # re-read tracker keys from the Keychain after pairing
uv run mycloud serve [--no-poll]           # web UI; --no-poll when `mycloud poll` runs separately
uv run mycloud poll                        # the poller alone
```

Movement, enter and exit alerts are evaluated in the poller and sent to Telegram.

## Photos

```bash
uv run mycloud photos download    # pull iCloud's metadata, then download what the drive is missing
uv run mycloud photos verify      # hash every file against the library; writes library.db.dump when clean
```

Mark assets in the gallery at `/photos` (**iCloud** frees iCloud and keeps the drive's copy, **Everywhere**
deletes both) and press **Delete** there to carry the marks out.

- Nothing deletes except a prune, and only what you marked.
- An **iCloud** mark deletes only if the drive holds an intact copy. An iCloud delete sits in Recently
  Deleted for 30 days; a drive delete is permanent.
- Run `verify` before freeing iCloud. Restore a lost library with `sqlite3 library.db < library.db.dump`.
- Edits and Hidden are not backed up: the drive holds the camera original, and Hidden assets cannot be
  freed from iCloud alone.
- Photos never prompts for 2FA. If Apple wants a code, it says to run `mycloud devices`.
- Movie tiles need `ffmpeg` on PATH.

## How it works

A background poller writes Find My state to `data/findmy.db` once a minute; every read route queries that
file and never calls Apple. The Flask app is a shell (nav, banners, tokens) plus one blueprint per feature
under `src/web/<feature>/`. The photos blueprints and the `mycloud photos` stack exist only when
`PHOTOS_DIR` is set. Both tools share `.icloud_session/`, and `src/core/icloud_session.py` locks it because
pyicloud rewrites those files on every request.

## Configuration

- `pyproject.toml` `[tool.config]`: port, Spyglass host. Read back with `uv run config --all`.
- `.env` (git-ignored, see `.env.example`): `HOME_LATITUDE`/`HOME_LONGITUDE` (required: the point
  every distance is measured from), Apple credentials, optional map and Telegram keys,
  `API_WRITE_TOKEN`, and `PHOTOS_DIR` on the machine the drive plugs into. Quote the password:
  `python-dotenv` reads an unquoted `#` as a comment.
- Find My write routes are open by default, fine on the localhost address `serve` binds to. Set
  `API_WRITE_TOKEN` before exposing the app; writes then need a matching `X-Api-Token` header.
- `MAPTILER_API_KEY` goes to the browser. `GOOGLE_MAPS_API_KEY` stays server-side: `/api/tiles/google/...`
  proxies tiles and caches them in `data/google_tiles/`.

| Path | Holds |
|------|-------|
| `data/findmy.db` | Device history, alerts, tracker key alignment (Alembic) |
| `data/google_tiles/`, `data/photo-thumbs/` | Caches, safe to delete |
| `.icloud_session/` | Apple cookies, Find My account, anisette identity, tracker keys |
| `<PHOTOS_DIR>/library.db` | The photo library: what iCloud reported and which files the drive holds |

## Operations

- **Tracker keys.** `.icloud_session/trackers.json` holds tracker master keys in plaintext at mode 400 (owner read-only).
  Delete it to fall back to the Keychain.
- **Moving to another Mac.** Copy the whole `.icloud_session/` (`trackers.json`, `findmy_account.json`,
  `anisette_state.json`, `ani_libs.bin`, the cookie jar), then `chmod 400 .icloud_session/trackers.json`.
  A Mac that never paired the trackers cannot regenerate their keys. If the account asks for 2FA again,
  delete only `findmy_account.json` and `ani_libs.bin`.
- **Memory.** The service saw-tooths by design: the anisette VM is rebuilt every few hundred headers. The
  systemd `MemoryMax` is a backstop; hitting it means that recycling broke.
- **Migrations.** `data/findmy.db` migrates with Alembic on every boot. Add one with
  `uv run alembic revision -m "..."`, hand-write `upgrade()` with `op.execute`, then
  `uv run alembic upgrade head`. There are no SQLAlchemy models, so `--autogenerate` produces nothing.
  The photo library has no migrations: a schema change ships with a one-off script run against the drive.
- **Telemetry.** `src/core/telemetry.py` calls `spyglass.initialize()` once. Never call it again in the
  same process, or every log line ships twice.

## Project structure

`web/` may import `findmy/`, `photos/` and `core/`; `findmy/` and `photos/` import only `core/`.

```
src/
├── cli.py        the `mycloud` command
├── core/         paths, config, .env, findmy.db, errors, telemetry, the session lock
├── findmy/       devices, trackers, poller, alerts
├── photos/       iCloud source, metadata pull, backup, library on the drive, prune
├── maps/         Google basemap tiles
└── web/          app factory, shell, and one folder per feature
migrations/       Alembic migrations for data/findmy.db
install/          systemd unit
```

To add a page: make `src/web/<feature>/` with a `pages.py` blueprint (own `url_prefix`, templates and
static folder), extend `base.html`, add it to `src/web/nav.py` and an icon to `_icons.html`, and register
it in `src/web/app.py`.

## Development

```bash
./test-and-lint.sh    # pytest, ruff format --check, ruff check
```
