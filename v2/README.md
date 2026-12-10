# Uroboros 2

[Русский](README.ru.md)

Uroboros 2 runs local automation for one Telegram account. Build a rule for incoming messages, a daily schedule, or a manual launch. Preview the actions before publishing. You can edit the draft while the published version runs.

## Upgrade from beta 1

Stop beta 1, install beta 2, and start it with the same v2 data directory. Before upgrading the database, beta 2 saves a snapshot next to it (`uroboros.sqlite3.v1.bak`). The upgrade preserves drafts, published versions, queued work, and run and step history. Beta 1 cannot open a database upgraded by beta 2.

## Run from source

Use Python 3.12+ and Node.js 22.12+ (Node.js is only needed to build the panel).

```shell
cd v2
npm --prefix web ci
npm --prefix web run build
python -m pip install -e ".[dev]"
uroboros-v2 serve
```

Open the address printed by the CLI and paste the token from `panel-token.txt`, whose path is printed alongside it. The panel binds to `127.0.0.1`. The token is rotated on every start. Panel-only mode works without Telegram: it can save rules and preview them without sending anything.

## Connect Telegram

Use a private data directory dedicated to v2. Set `UROBOROS_API_ID` and `UROBOROS_API_HASH` using the app credentials from [my.telegram.org](https://my.telegram.org/). Stop the panel, then run:

```shell
uroboros-v2 login
uroboros-v2 serve --telegram
```

Use `uroboros-v2 login --qr` to sign in by QR code. `--data-dir PATH` before the subcommand selects another installation. One process at a time can open a data directory, and its database is bound to the first authorized Telegram account.

Choose a chat from the connected account or enter its Telethon numeric ID. An empty trigger chat matches all incoming chats. To preview a real incoming message, enter its chat and message IDs; the panel reads it from Telegram without running any actions. Replies use the message that triggered the rule; forwards are native Telegram forwards.

## Execution and verification

Publishing creates a new immutable version; queued runs keep the version that created them. Pausing cancels queued steps and prevents new ones from being queued. An action already sent to Telegram cannot be recalled by pausing. The queue survives a restart and backs off on `FloodWait`. If delivery cannot be determined, the journal shows the run and step as uncertain and the engine does not resend it automatically. Telegram catch-up is best effort; the local queue is durable after an event commits to SQLite.

For a daily rule, choose a local time and an IANA time zone, such as `Europe/Berlin`. The panel shows the next published occurrence. The scheduler runs with `serve --telegram`: after a downtime it considers only the most recent due occurrence. If it is more than one hour late, it records a skip in the journal. Already queued work is preserved. During daylight-saving changes, nonexistent local times are skipped and a repeated time runs once, at its first occurrence.

Manual and daily rules support sending text to a selected chat. Both can also be queued from the panel using **Run now** after publication and Telegram account setup. In panel-only mode the manual run waits in the queue until automation is started with `serve --telegram`.

```shell
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m build
```

Build the panel before building the wheel so that it includes the static files. An installation from that wheel does not need Node.js. Telegram command triggers, Mini App, the Uroboros 1 adapter, and the extension SDK are future increments. Live Telegram and full platform coverage require separate verification.
