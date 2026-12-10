# Uroboros 2

[Русский](README.ru.md)

**Uroboros 2** is local automation for your Telegram account. Define when a rule runs, preview what it would do, and publish it from your browser. The run log explains skips, failures, and uncertain deliveries.

**Current beta:** `2.0.0b2` on `dev`. It runs alongside Uroboros 1 with its own data directory and requires a separate Telegram sign-in.

| Run a rule | Actions |
|---|---|
| On an incoming message, with optional chat, sender, text, or attachment filters | Reply, forward, or send text to a selected chat |
| Daily, at a local time in an IANA time zone | Send text to a selected chat |
| Manually, from the panel | Send text to a selected chat |

## Quick start

With **Python 3.12+** and **Node.js 22.12+**, clone the `dev` branch and create a virtual environment:

```shell
git clone --branch dev https://github.com/asykixd/uroboros.git
cd uroboros
python -m venv .venv-v2
```

Activate it (`source .venv-v2/bin/activate` on Linux/macOS, `.\.venv-v2\Scripts\Activate.ps1` in PowerShell), then build and start the panel:

```shell
npm --prefix web ci
npm --prefix web run build
python -m pip install .
python -m uroboros_v2 serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765) and paste the token from the `panel-token.txt` path printed in the terminal. In this mode you can save and preview rules without signing in to Telegram.

## Connect Telegram

Stop the panel. Set `UROBOROS_API_ID` and `UROBOROS_API_HASH` using your app credentials from [my.telegram.org/apps](https://my.telegram.org/apps), then run:

```shell
uroboros-v2 login
uroboros-v2 serve --telegram
```

Use `uroboros-v2 login --qr` to sign in by QR code. Pass `--data-dir PATH` before the subcommand if you want to choose where v2 keeps its session and database. One process can open that directory at a time, and the database is bound to the first account used.

The beta panel is in Russian.

1. Select **Новый сценарий** (New workflow) and choose a trigger.
2. Add actions with chat destinations from the connected account. An empty chat filter matches all incoming chats.
3. Use **Пробный запуск** (Preview) to check the draft without sending anything. For an incoming-message rule, supply test data or choose a real message by its chat and message IDs.
4. Publish the draft and use the run log to check the result. For active manual and daily rules, **Запустить сейчас** (Run now) queues the published version.

## Queue and schedules

Publishing creates a new immutable version; queued runs keep the version that created them. Pausing cancels queued steps and prevents new ones from being queued. An action already sent to Telegram cannot be recalled by pausing. The queue survives a restart and backs off on `FloodWait`. If delivery cannot be determined, the journal shows the run and step as uncertain and the engine does not resend it automatically. Telegram catch-up is best effort; the local queue is durable after an event commits to SQLite.

For a daily rule, choose a local time and an IANA time zone, such as `Europe/Berlin`. The panel shows the next published occurrence. The scheduler runs with `serve --telegram`: after a downtime it considers only the most recent due occurrence. If it is more than one hour late, it records a skip in the journal. Already queued work is preserved. During daylight-saving changes, nonexistent local times are skipped and a repeated time runs once, at its first occurrence.

If the Telegram account is already set up, **Run now** can queue a run from panel-only mode. The queued work waits until you start `serve --telegram`.

## Upgrade from beta 1

Stop beta 1, install beta 2, and start it with the same v2 data directory. Before upgrading the database, beta 2 saves a snapshot next to it (`uroboros.sqlite3.v1.bak`). Drafts, published versions, queued jobs, and run and step history are migrated. Beta 1 cannot open the upgraded database.

## Development

```shell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m build
```

Build the panel before running `python -m build` so the wheel includes the static files. Running from the wheel does not require Node.js.

Telegram command triggers, Mini App, Uroboros 1 module compatibility, and the Python SDK are out of scope for this beta. The offline suite and installed wheel have been tested on Windows; live Telegram and the broader platform matrix have not been verified.
