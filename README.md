<p align="center">
  <img src="docs/assets/logo.svg" width="104" alt="">
</p>

<h1 align="center">Uroboros 2</h1>

<p align="center">
  <strong>Local automation for Telegram</strong><br>
  Build rules in your browser, preview what they will do, and see what actually ran.
</p>

<p align="center">
  <a href="https://github.com/asykixd/uroboros/actions/workflows/v2.yml"><img src="https://github.com/asykixd/uroboros/actions/workflows/v2.yml/badge.svg?branch=dev" alt="Uroboros 2 CI"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/Telegram-Telethon_1.x-229ED9?style=flat-square&logo=telegram&logoColor=white" alt="Telegram via Telethon 1.x">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-0f766e?style=flat-square" alt="AGPL-3.0"></a>
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#connect-telegram"><strong>Connect Telegram</strong></a> ·
  <a href="#development"><strong>Development</strong></a> ·
  <a href="README.ru.md"><strong>Русский</strong></a>
</p>

<p align="center">
  <a href="docs/assets/workflow.png"><img src="docs/assets/workflow.png" width="880" alt="Uroboros workflow editor previewing an automatic reply to a test message"></a><br>
  <sub>The workflow editor and a dry run with sample data.</sub>
</p>

## What you can do

| | |
|---|---|
| **React to messages** — filter by chat, sender, text, or attachment; then reply, forward, or send text. | **Run on your schedule** — send messages daily in a chosen time zone or start a rule from the panel. |
| **Try before you publish** — preview actions against a test event or a real incoming message without sending anything. | **Edit a draft independently** — the active rule keeps running on its published version until you publish the changes. |
| **See what happened** — the journal records the step, attempts, and reason a run was skipped or failed. | **Keep your data local** — the Telegram session, rules, queue, and journal stay in your installation. |

## Quick start

You need **Python 3.12+** and **Node.js 22.12+**. Node.js builds the panel; it is not needed to run an installed wheel.

```shell
git clone --branch dev https://github.com/asykixd/uroboros.git
cd uroboros
python -m venv .venv-v2
```

Activate the environment with `source .venv-v2/bin/activate` on Linux/macOS or `.\.venv-v2\Scripts\Activate.ps1` in PowerShell. Then run:

```shell
npm --prefix web ci
npm --prefix web run build
python -m pip install .
uroboros-v2 serve
```

Open [127.0.0.1:8765](http://127.0.0.1:8765) and paste the token from `panel-token.txt`. The terminal prints the path to the file. The panel can save and preview rules before you connect Telegram. Its current interface is in Russian.

## Connect Telegram

Stop the panel and set `UROBOROS_API_ID` and `UROBOROS_API_HASH` from [my.telegram.org/apps](https://my.telegram.org/apps). Sign in and start the panel with automation enabled:

```shell
uroboros-v2 login
uroboros-v2 serve --telegram
```

Use `uroboros-v2 login --qr` to sign in by QR code.

1. Select **Новый сценарий** (New workflow) and set the trigger, conditions, and actions.
2. Open **Пробный запуск** (Preview) to see the actions the rule would take.
3. Publish the rule and check the run journal. For a manual or daily rule, **Запустить сейчас** (Run now) queues the published version immediately.

## How runs work

The SQLite queue survives a restart and delays sending when Telegram returns `FloodWait`. Pausing a rule cancels queued steps and prevents new runs; an action already sent to Telegram cannot be recalled. The journal flags uncertain deliveries for review rather than retrying them automatically.

For daily rules, the panel shows the next run. After downtime, the scheduler considers only the most recent due run and skips it if it is more than an hour late. Work already in the queue is preserved. When the clock changes, a nonexistent local time is skipped and a repeated time runs once.

<details>
<summary>Data directory and upgrades</summary>

Uroboros 2 uses one Telegram account per data directory. Pass `--data-dir PATH` before `login` or `serve` to choose another installation. The v2 session and database are separate from Uroboros 1.

The current version is `2.0.0b2`. To upgrade from `2.0.0b1`, stop it and start the new version with the same v2 data directory. The migration preserves rules, queued runs, and journal entries, and saves the previous database as `uroboros.sqlite3.v1.bak`.

</details>

## Development

```shell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

Run `python -m build` after building the web panel to package a wheel with the bundled UI.

[Report a bug or suggest a feature](https://github.com/asykixd/uroboros/issues/new/choose) · [Security](SECURITY.md) · [License](LICENSE)
