# TokenPulse

A wall-mounted answer to one question: **what is my AI actually costing me right
now?**

TokenPulse is a self-hosted usage and cost panel for AI providers. A pure-stdlib
Python daemon polls every provider you give it a key for, a kiosk browser turns
a Raspberry Pi touchscreen into an appliance, and the same daemon feeds Home
Assistant and any browser on your network. No cloud, no accounts, no third-party
services, zero Python dependencies.

Inspired by [vibepulse](https://github.com/Mfrostbutter/vibepulse), which does
the same job on an ESP32 panel. TokenPulse takes its honest-data contract and
rebuilds the rest around a plugin system, a real database, and a touchscreen.

![Pulse page](docs/panel-pulse.png)

The gauge is whichever limit will hurt first. Here that is a Claude weekly model
cap at 95% with the reset time under it, next to today's spend, month to date,
and tokens per hour across every source.

## Screens

Five pages, swipe or tap to move, auto-rotating by default.

| | |
|---|---|
| ![Quota](docs/panel-quota.png) | **QUOTA.** Every limit from every provider, loudest first. Money-denominated quotas show dollars left, plan limits show percent and reset time. Stale data is flagged, never dressed up as fresh. |
| ![Spend](docs/panel-spend.png) | **SPEND.** Per-provider today and month to date, with a 30-day trend. |
| ![Heat](docs/panel-heat.png) | **HEAT.** Daily peak utilization per quota, GitHub-graph style. Builds as the daemon runs. |
| ![System](docs/panel-sys.png) | **SYS.** Source health with data age, host vitals, brightness, manual refresh. |

There is also a desktop **management console** at `/admin.html` for everything
the touchscreen is wrong for:

![Console](docs/console.png)

## What it tracks

| Source | What you get | Credential required |
|---|---|---|
| **Anthropic** | Org-wide API spend + token volume, today and MTD | Admin API key (`sk-ant-admin...`) |
| **OpenAI** | Org-wide API spend + token volume, today and MTD | Admin API key (`sk-admin-...`) |
| **OpenRouter** | Per-key spend, credit balance, and with a management key account-wide 30-day spend by model | Inference key; management key optional |
| **Claude Code / plan limits** | Live 5-hour session, weekly, and per-model plan quotas, plus token counts and estimated cost from local session logs | None. Uses your existing Claude Code login, read locally |
| **Anything else** | Any HTTP endpoint that returns usage as JSON | Whatever that API takes |

Providers are plugins. Drop a `.py` into the plugin directory or install one via
entry points; the panel, console, MQTT sensors, and Home Assistant entities all
pick it up with no other changes.

## Hardware

Built for a Raspberry Pi 5 with the official 7" touch display (800x480, DSI),
and the UI is sized to exactly that panel. Nothing requires the screen: the
daemon runs headless on any Linux box and every surface is reachable over HTTP.
Python 3.11+ and nothing else.

## Install

On the Pi (or any Debian-ish host):

```bash
git clone https://github.com/Mfrostbutter/tokenpulse
cd tokenpulse
sudo ./deploy/install.sh
```

The installer is idempotent. It creates a `tokenpulse` system user, installs the
daemon to `/opt/tokenpulse`, config to `/etc/tokenpulse/`, systemd units for the
daemon and (if a DSI display is present) the kiosk, and a transparent cursor
theme. It verifies its own package installs instead of trusting apt's exit code.

Then put keys in `/etc/tokenpulse/secrets.env` (next section), and:

```bash
sudo systemctl restart tokenpulse
tokenpulse check        # polls every provider once and prints what happened
```

The panel is at `http://<host>:8770/`, the console at
`http://<host>:8770/admin.html`.

## Provider setup

This is the part people get wrong, because **three of the four providers need a
different kind of key than the one you already have.** Normal inference keys
cannot read billing.

### Anthropic

Spend lives on the organization Admin API, which a regular `sk-ant-api...` key
cannot touch.

1. Go to [console.anthropic.com](https://console.anthropic.com) → Settings →
   **Admin keys**. Only an **organization owner** sees this page.
2. Create a key. It looks like `sk-ant-admin...`. Copy it once; it is not shown
   again.
3. `ANTHROPIC_ADMIN_KEY=sk-ant-admin...` in `secrets.env`.

What it sees: organization API spend and token volume. What it cannot see:
Claude Pro/Max **plan** limits. Those come from the forwarder below.

Gotcha handled internally so you never meet it: the cost endpoint reports
decimal strings **in cents** where OpenAI reports dollars. Mixing those up is a
100x error.

### OpenAI

Same story: costs live on organization endpoints.

1. [platform.openai.com/settings/organization/admin-keys](https://platform.openai.com/settings/organization/admin-keys),
   again **organization owner** only.
2. Create a key (`sk-admin-...`).
3. `OPENAI_ADMIN_KEY=sk-admin-...` in `secrets.env`.

**Be aware what this key is.** OpenAI admin keys have no scope selector; the
key that reads your costs can also manage users, projects, and API keys for the
whole org. Treat the secrets file accordingly (it installs mode 0640, root
owned), and keep the host off untrusted networks.

### OpenRouter

Two keys, two scopes, and the difference matters:

- **Inference key** (`sk-or-v1-...`, the normal one from
  [openrouter.ai/keys](https://openrouter.ai/settings/keys)): reports usage
  **for that key only**, plus its spend limit if you set one.
  `OPENROUTER_API_KEY=...`
- **Management key** (from
  [openrouter.ai/settings/management-keys](https://openrouter.ai/settings/management-keys),
  a separate page): unlocks the **whole account**: credit balance, and 30 days
  of daily spend, requests, and tokens across every key, broken out by model.
  `OPEN_ROUTER_MGMT_KEY=...` (or `OPENROUTER_MANAGEMENT_KEY=...`)

Management keys cannot make inference calls, and inference keys cannot read
account analytics; they are genuinely different credentials. With the
management key present, the panel shows dollars remaining on your credit
balance, not just a percent. Note the account activity endpoint covers the last
30 *completed* UTC days, so those figures never include today; TokenPulse keeps
them in separate `account_` counters rather than blending them into today's
numbers.

### Claude Code plan limits (session / weekly / per-model)

There is no API key for these. Plan limits are only visible to the Claude Code
OAuth session on the machine where you run it. The **workstation forwarder**
reads the OAuth token from your local `~/.claude/.credentials.json`, asks
Anthropic's usage endpoint for the normalized limits, and pushes the
percentages and reset times to the daemon, together with token counts and
estimated cost parsed from the local session logs.

Privacy stance, explicitly: the OAuth token never leaves the workstation and is
never logged. What crosses the network is aggregate numbers only: percentages,
reset times, token counts, cost estimates. Prompts, responses, file contents,
and project paths never do.

On the daemon side, configure a push provider (the example config ships one as
`claude-code`) and set a shared `INGEST_TOKEN` in `secrets.env`. Then on the
workstation:

```bash
# any OS with Python 3.11+
export TOKENPULSE_INGEST_TOKEN=...     # same value as the daemon's INGEST_TOKEN
python3 forwarder/tokenpulse-forward.py --url http://<host>:8770
```

On Windows there is a wrapper and a scheduled-task installer that survives
reboots and enforces a single running instance:

```powershell
.\forwarder\run-forwarder.ps1 -SaveToken   # caches the token, DPAPI-encrypted
.\forwarder\install-task.ps1
```

Plan quotas are fetched every 5 minutes (the endpoint rate-limits faster
polling) and cached for at most 30; past that the forwarder reports nothing
rather than something old.

### Any other provider

Two escape hatches:

**`http_json`**, config only. Point it at any endpoint that returns usage as
JSON and tell it where the numbers live:

```toml
[[providers]]
id = "elevenlabs"
type = "http_json"
display_name = "ElevenLabs"
[providers.options]
url = "https://api.elevenlabs.io/v1/user/subscription"
auth = "header"                 # bearer | header | query | basic | none
auth_header = "xi-api-key"
secret_name = "ELEVENLABS_API_KEY"
quota_used_path = "character_count"
quota_limit_path = "character_limit"
quota_label = "CHARACTERS"
```

**A plugin**: subclass `Provider`, implement `fetch()`, drop the file in
`/etc/tokenpulse/plugins/`. `tokenpulse list-providers` confirms it loaded.

## Secrets

Never in config, never in logs, never served over HTTP. Resolution order per
name:

1. environment (`TOKENPULSE_<NAME>` or `<NAME>`)
2. `/etc/tokenpulse/secrets.env` (mode 0640)
3. Infisical, if configured: the daemon authenticates as a universal-auth
   machine identity over the HTTP API, so a systemd service needs no ambient
   CLI login. The identity credentials themselves resolve only from env or the
   file; the bootstrap cannot come from the thing it unlocks.

## Management console

`/admin.html` from any browser: panel timing, alert thresholds (including a
daily spend warning), a nightly screen-off window, brightness, and
per-provider enable/disable and poll intervals. Changes persist to an
`overrides.json` next to the history database and survive restarts;
`config.toml` stays the hand-edited source for everything else. Settings that
need a restart say so, and the console has the restart button.

## Security model

- **Reads** (panel data) are open on the LAN by default. They expose your spend
  figures, so keep the daemon on a network you trust.
- **Writes** (refresh, backlight, console) require a bearer token from any
  non-loopback client once `API_TOKEN` is set in `secrets.env`. The panel
  itself talks over loopback and is exempt. No token set = open, for
  single-user LANs.
- **Ingest** (forwarder pushes) always requires its own `INGEST_TOKEN`, and
  every pushed payload is re-validated and bounded server-side; a forwarder is
  trusted to authenticate, never to be well-behaved.
- Admin keys are powerful (see the OpenAI note above). They live in one
  root-owned file on one host, are read per request so rotation needs no
  restart, and never appear in logs, API responses, or error messages.

## The honesty contract

Borrowed from vibepulse and enforced in the data model, not the UI:

- A value the daemon could not read is `null` and renders `--`. Never `0`.
  Zero is a claim.
- A provider that stops answering has its last good data re-served **flagged
  stale**, dimmed, and labeled, until its own reset time or a configured
  ceiling; then it degrades to an error. Stale data never enters history.
- A push source that goes quiet reads as stale after a bound, not as
  fresh-forever.
- Unknown models cost nothing in estimates rather than something invented, and
  estimated costs are labeled `EST`.

## Home Assistant

Two independent paths:

**MQTT discovery** (built in): set `[mqtt] enabled = true` with your broker and
every metric appears as HA sensors under one device per provider, availability
tied to provider health. Retained discovery configs are cleaned up when a
metric disappears.

**Custom integration** (`homeassistant/custom_components/tokenpulse/`): copy it
into your HA `custom_components`, restart, add the TokenPulse integration with
the daemon's host and port. Entities are built dynamically from whatever the
daemon reports, so new providers appear without integration updates. Includes
`binary_sensor`s for alert and quota-critical states and a
`tokenpulse.refresh` service.

## API

All JSON under `/api/v1`:

| Endpoint | Method | What |
|---|---|---|
| `/healthz` | GET | liveness + uptime |
| `/api/v1/state` | GET | everything the panel renders, one call |
| `/api/v1/providers` | GET | all provider snapshots |
| `/api/v1/providers/{id}` | GET | one provider |
| `/api/v1/history?provider=&scope=&window=&days=` | GET | quota / spend series |
| `/api/v1/heatmap?provider=&scope=` | GET | daily peak percent |
| `/api/v1/spend-trend?window=&days=` | GET | summed daily spend |
| `/api/v1/system` | GET | provider internals, store stats, host vitals |
| `/api/v1/ingest` | POST | forwarder push (ingest token) |
| `/api/v1/refresh?provider=` | POST | poll now (api token) |
| `/api/v1/backlight` | GET/POST | panel brightness (api token on POST) |
| `/api/v1/admin/settings` | GET/POST | console settings (api token) |
| `/api/v1/admin/restart` | POST | daemon restart via systemd (api token) |

## Configuration

Everything lives in `/etc/tokenpulse/config.toml`; `config.example.toml`
documents every key with its default. Console-managed settings overlay it from
`overrides.json`. History is SQLite with 15-minute buckets and 400-day
retention, sized for years on an SD card.

## Development

```bash
python3 -m pytest tests/          # 177 tests, nothing to install beyond pytest
python3 -m tokenpulse --config config.example.toml serve
```

The daemon is deliberately dependency-free stdlib Python: TOML config, SQLite
history, hand-rolled MQTT 3.1.1 publisher, `http.server` for the API. It runs
on a stock Raspberry Pi OS / Debian Python with nothing to pip-install, which
is also what keeps the install one script.

## Layout

```
tokenpulse/
  core/        models, config, secrets, hub, scheduling, storage, MQTT, screen
  providers/   the plugins
  server/      HTTP API + the touch UI and console (web/)
deploy/        systemd units, kiosk launcher, installer
forwarder/     workstation push client (spend + plan quotas)
homeassistant/ custom integration
tools/         API shape probes
tests/
```

## Known issues

- **A pointer arrow is drawn on the panel** until first touch. `cage` renders
  its built-in cursor until a client sets one, and a transparent Xcursor theme
  plus `XCURSOR_THEME` does not suppress it on this wlroots stack. Cosmetic;
  does not affect touch.
- OpenRouter account-wide figures exclude today by API design (last 30
  completed UTC days); the per-key figures are live.
- The heatmap and trend build from the day you install; history is not
  backfilled.

## License

MIT.
