# OpenFlight Cloud (self-hosted)

A self-hosted, FlightWeb-compatible cloud for [OpenFlight](https://github.com/open-flight/openflight)
launch monitors. Run it on any machine — a LAN box, a NAS, a $5 VPS — and point
your Pis' `openflight-cloud` uploader at it. Written in Python (Flask + SQLite),
no other services required.

Session blobs are stored **verbatim** on your own disk. This is your FlightWeb;
the same wire contract, your disks.

```
Pi: openflight-cloud link  ──▶  GET /v1/health
                               POST /v1/device-link/start     ← link code prints on the Pi
web admin: /link           ──▶  approve the code (one click / enter code)
Pi polls                   ──▶  POST /v1/device-link/poll      ← receives of_device_… token once
systemd timer (10 min)     ──▶  PUT /v1/sessions/{uuid}        ← gzipped filtered NDJSON, idempotent
raw opt-in (§4b)           ──▶  PUT /v1/sessions/{uuid}/captures/iwr6843/{shot}
Web console                ◀──  browse shots, download blobs + captures
```

## Quick start (Docker)

```sh
echo "FLIGHTWEB_PASSWORD='your-password'" > .env
docker compose up -d
# open http://<host>:8000  → sign in → Devices & Pairing
```

### Prebuilt image (GitHub publishes it for you)

When this repo is hosted on GitHub, the `Publish image` workflow pushes a
built image to GHCR on every push to `main` (tagged `latest`, plus the git
SHA and any `v*` tags) — after the pytest suite passes. Deploy without
building locally:

```yaml
# docker-compose.yml (override)
services:
  openflight-cloud:
    image: ghcr.io/<owner>/openflight-cloud:latest
```

```sh
echo "FLIGHTWEB_PASSWORD='your-password'" > .env
docker compose pull && docker compose up -d
```

Pin a version with the SHA tag (`ghcr.io/<owner>/openflight-cloud:sha-<7 chars>`)
or a release tag once you push `v1.0.0`-style tags. The image is public
alongside the repo; your data stays local in the `./data` volume.

### CI

Two GitHub Actions workflows:

- **CI** — on every push/PR: pytest suite + the wire-contract e2e script
  (boots the real server, runs the full uploader flow) + a Docker build
- **Publish image** — on pushes to `main` and `v*` tags: re-runs the tests,
  then builds and pushes the image to GHCR

## Quick start (plain Python)

Python 3.10+ (developed on 3.13):

```sh
pip install -r requirements.txt
python -m flightweb --host 0.0.0.0 --port 8000
# first boot prints the generated web-console password (saved to data/web_password.txt)
```

For a long-running service, `waitress-serve --host 0.0.0.0 --port 8000 flightweb.app:create_app`,
or run the container above. Put it behind a reverse proxy with TLS (Caddy/nginx)
if it's reachable beyond your LAN — device tokens are bearer credentials and
the contract assumes TLS only for anything untrusted in transit.

## Connect a Pi

The endpoint lives in the Pi's cloud config, then the normal pairing flow:

```sh
# on the Pi — point the uploader at your server
python - <<'EOF'
import json, pathlib
p = pathlib.Path.home() / ".config/openflight/cloud.json"
cfg = json.loads(p.read_text()) if p.exists() else {"endpoint": "", "device_token": "", "device_id": "", "enabled": True}
cfg["endpoint"] = "http://your-server:8000"
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(cfg, indent=2))
EOF

openflight-cloud link     # prints a code like ABCD-2345
# → approve it at http://your-server:8000/link
openflight-cloud push     # uploads unpushed sessions (the OpenFlight systemd timer does this every ~10 min)
```

Everything else — the spool-and-retry sidecars, filtering, the `raw on` opt-in,
simulator connectors — is exactly stock OpenFlight. The server implements the
published uploader wire contract (`docs/reference/cloud-uploader-spec.md` in
the OpenFlight repo); see [`wire.py`](flightweb/wire.py) for the section-by-section mapping.

## What the server does

| Spec rule (§) | Implemented as |
|---|---|
| §0 store blobs verbatim | device bytes written as-received to `data/sessions/…` |
| §2 link codes `ABCD-2345`, 15 min TTL, exactly-once token | `api.py`, codes excluded I/O/0/1, token SHA-256 hashed at rest |
| §2 rate limits | 10 start/15 min per IP, 30 poll/60 s per token |
| §3 upload 120/h per device, caps | 20 MB gz, 64 MB inflated (streamed cap), 32 KB/line filtered, 1 MB/line raw |
| §3 idempotent PUT | 201 stored · 200 duplicate; a raw re-push never replaces a stored filtered blob |
| §3 `session_uuid_mismatch` | body's `session_start.session_uuid` must equal URL id |
| §4b captures | ≤ 8 MB, `ILD1` magic, 1200/h, 404 when session not yet stored, `shot_matched` |
| §7 evolution rules | unknown entry types/fields accepted and stored verbatim, never rejected |
| §2b pairing page | `/link` lists *pending codes from your own Pis* — approval is one click |

Web console: dashboard (devices, sessions, clubs), shot map, trend charts, and
the raw shot table. Trackman-style views, rendered from your own data:

- **Shot map** per session — dispersion against the target line (lateral =
  carry × tan(azimuth)), 50-yd rings, average crosshair, per-shot hover
- **KPI row** — average carry / ball speed / smash / launch / spin with σ and
  min–max
- **Trend charts** — carry, ball speed, club speed, smash, launch, spin per
  shot (single-axis line charts with hover crosshair)
- **Club distances** on the dashboard — average carry per club with spread
  bars (gapping view), aggregated across all devices
- Raw session-blob download, IWR6843 capture download. One password
  (`FLIGHTWEB_PASSWORD`) protects all admin pages; device API access uses
  per-device bearer tokens. Light/dark follows the OS theme.

## Layout

```
flightweb/
  api.py        /v1 wire contract (device-link, sessions, captures)
  wire.py       caps, formats, NDJSON parsing — the spec, in one module
  ratelimit.py  sliding-window limits (§2/§3/§4b)
  db.py         SQLite: devices, link requests, sessions, shots, captures
  store.py      filesystem blob store (verbatim)
  webui.py      login, /link pairing, dashboard, session viewer, downloads
  templates/    minimal server-rendered UI
tests/          wire-contract suite (link dance, uploads, caps, deletes)
scripts/e2e_upstream_check.py  boots the server and runs the full uploader flow over real HTTP
scripts/import_sessions.py     bulk-import a directory of session_*.jsonl (+ IWR6843 captures)
scripts/demo_seed.py           seed a fresh deployment with plausible demo data
```

## Tests

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q
python -I scripts/e2e_upstream_check.py
```

## Notes on privacy & data

- The **device is still the privacy boundary**: the Pi filters raw radar data
  out client-side (§4) before upload. This server stores what arrives verbatim;
  turn on `openflight-cloud raw on` only when you want raw radar research data
  here.
- Blobs live under `data/sessions/`, captures under `data/captures/`; metadata
  in `data/flightweb.sqlite3`. Back up the directory and you've backed up everything.
- No quotas (402 never returned): it's your server.

## Status

Contract-complete against the uploader spec of open-flight/openflight
(FlightWeb, `/v1`): device linking, filtered/raw session upload, IWR6843
capture upload, health — verified by unit + end-to-end tests. Not covered yet:
multi-user accounts, TLS termination (use a reverse proxy), metrics.

License: AGPL-3.0-or-later (matches upstream).
