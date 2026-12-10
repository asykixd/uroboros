# Install

Uroboros requires Python 3.10+. On first run, open the one-time link from `data/.service/login-url.txt` in your
browser. Enter `api_id` and `api_hash` from https://my.telegram.org/apps, then sign in with your phone or a QR code.
Use `--cli` for console login.

Data lives in `data/` next to the program (override with `UROBOROS_DATA`). It contains the Telegram session, which
is full access to your account: never share it.

## Options

| Option | Description |
|---|---|
| `--cli` | log in from the console instead of the web panel |
| `--extensions`, `UROBOROS_EXTENSIONS` | `isolated` (default) runs supported third-party modules in local Docker workers. `compatibility` runs legacy modules in the userbot process |
| `--worker-image` | locally built image used by isolated extensions (default `uroboros-worker:local`) |
| `--host`, `--port` | web panel address (default `127.0.0.1:8080`), or `UROBOROS_WEB_HOST`, `UROBOROS_WEB_PORT` |
| `--dashboard` | read-only status page after login with modules, load problems, inline bot, and recent logs. Off by default. `UROBOROS_DASHBOARD=1` enables it. Open the link from `data/.service/dashboard-url.txt` |
| `--dashboard-host`, `--dashboard-port` | status page address (default `127.0.0.1:8081`), or `UROBOROS_DASHBOARD_HOST`, `UROBOROS_DASHBOARD_PORT`. The page shows logs: keep it on localhost and use an SSH tunnel |
| `UROBOROS_DATA` | data directory (default `./data`) |
| `UROBOROS_API_ID`, `UROBOROS_API_HASH` | Telegram app credentials instead of `config.json` |
| `UROBOROS_BOT_TOKEN` | your own inline bot instead of an auto-created one |
| `UROBOROS_WEB_ORIGIN`, `UROBOROS_DASHBOARD_ORIGIN` | HTTPS origin for the respective panel when served through a TLS proxy, for example `https://bot.example.org` |

Keep the backend on loopback. For a TLS proxy, configure a distinct HTTPS origin per panel and forward requests at `/`
to the corresponding local port. Forward the browser's `Origin` header unchanged, and keep request bodies and cookies
out of proxy logs. Open the private link in a browser within ten minutes; the key is removed from the URL before
exchange and can only be used once.

## Isolated extensions

On a host with Docker configured for Linux containers, build the worker from the same Uroboros release that you run.

```bash
docker build --target worker --tag uroboros-worker:local .
```

The worker supports native commands, their filters, lifecycle methods, and private JSON settings. Use
`# meta broker: reply` to let a command send one plain-text reply. The working container has no network,
application volume, or Telegram credentials. Its resource limits apply even when the install scan has been
overridden. See [runtime protection](security.md#runtime-protection).

For native modules with additional Python packages, prepare an image from a local lock file. List each direct
and transitive package as `name==version --hash=sha256:<wheel digest>`. Check the selected wheel hashes before
building. The prepare command prints the resulting image name for use with `--worker-image`.

```bash
uroboros --plan-worker-deps requirements.lock
uroboros --prepare-worker-deps requirements.lock
```

Hikka, watchers, inline handlers, background loops, and modules that use the full Telegram client require
`--extensions compatibility`. For the shipped Compose deployment, set `UROBOROS_EXTENSIONS=compatibility`
to use trusted third-party modules inside the application container. The shipped configuration leaves the
Docker socket outside that container.

## Updating

`.update` fetches the channel, shows the changelog and asks to confirm (`.update -f` skips confirmation). The new
version is installed with its dependencies; if they fail or the new version doesn't start, git rolls back and the
bot keeps running.

After the restart the new version is on trial until it is ready (modules loaded, commands accepted). If startup
fails, or the bot doesn't get there in 2 starts (e.g. killed and restarted by systemd), the previous version is
reinstalled and the bot restarts into it; a notice with the reason arrives in Saved Messages. The same applies to
`.dev on` / `.dev off`. The authenticated trial marker and the encrypted pre-migration snapshot live under
`data/.service/`. A transient Telegram connection failure pauses the trial. On rollback Uroboros restores
the pre-migration database with the previous release and its saved dependency wheels. Before updating,
Uroboros builds those wheels from the installed package files. The rollback uses the local copies offline.
Git updates record the trial before changing the checked-out revision. If an interrupted pip installation prevents
Uroboros from importing, reinstall the previous version in a fresh environment before pointing it at the data directory.

- `.update channel beta`: every commit on the bot's branch (default); `master` is stable, `dev` is development;
- `.update channel stable`: releases (tags) only;
- `.update notify off`: no daily new-version notice.

pip installs update from PyPI: `stable` gets releases, `beta` also gets `.devN` builds. Rollback works the same way.

Branches:

- `.dev`: current branch and version;
- `.dev on`: switch to `dev` builds (new features before testing, `-dev` versions);
- `.dev off`: back to stable `master`.

The bot shows the target version and asks to confirm (`-f` skips). If the new branch's dependencies fail or it
doesn't start, the bot returns to the previous branch. In Docker the branch is chosen at image build time.

## pip

No git or install scripts, any OS with Python 3.10+:

```bash
python3 -m venv uroboros
uroboros/bin/pip install uroboros-userbot
cd uroboros && bin/uroboros
```

Data goes to `uroboros/data`. Update with `.update` (from PyPI). `.dev on` works without git too: the bot installs
the latest `dev` commit as a GitHub archive, and `.update` then follows `dev` commits; `.dev off` returns to the
latest PyPI release.

## Local maintenance

Run these commands from the same installation with the same `UROBOROS_DATA`.

```bash
uroboros doctor --json
uroboros modules verify
uroboros modules plan ./weather.py --against weather
uroboros backup verify ./backup.zip
uroboros backup restore ./backup.zip
```

`doctor` checks SQLite integrity and schema and shows the last recorded successful backups.
`modules verify` compares local sources with their approved hashes. `modules plan` reads a proposed source
and compares permissions with the named installed module. Both commands leave extension code unexecuted.

The restore preview lists affected settings and files and prints the archive SHA-256. With Uroboros stopped,
add `--apply --sha256 <reviewed hash>` to apply that archive. The previous state is saved as an encrypted
backup at `data/.service/restore-previous.urb`. Keep `data/.service/state.key` private and retain it for
local backups. In Telegram, reply to the archive with `.restore` to preview, then use the displayed
`.restore -f <code>` in the same chat as a reply to the same archive. The code expires after five minutes.

## Linux and VPS

```bash
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

### Verified releases

For releases that include `install.sh` and `release.json`, use an authenticated GitHub CLI session. Set `tag` to
that release's tag and run these commands from a directory for the downloaded files.

```bash
tag=vX.Y.Z
gh release download "$tag" --repo asykixd/uroboros --pattern install.sh --pattern release.json
gh attestation verify install.sh --repo asykixd/uroboros \
  --signer-workflow asykixd/uroboros/.github/workflows/publish.yml \
  --source-ref "refs/tags/$tag" --deny-self-hosted-runners
sh install.sh --release-manifest release.json
```

The installer verifies the manifest's attestation, checks its script hash and checks out the recorded commit.

The script checks Python and git, clones the repo to `~/uroboros` (override with `UROBOROS_DIR`), creates a
virtualenv and starts the bot. Debian/Ubuntu may need `sudo apt install git python3 python3-venv`.

On a headless VPS, open the login panel through an SSH tunnel from your computer:

```bash
ssh -L 8080:127.0.0.1:8080 user@server
```

then open the one-time link from the server's `data/.service/login-url.txt` in your local browser.

### systemd service

```bash
sh ~/uroboros/install.sh --service
```

Installs the `uroboros` user service. Log in manually first (`cd ~/uroboros && .venv/bin/python -m uroboros`), then:

```bash
systemctl --user enable --now uroboros
journalctl --user -u uroboros -f
sudo loginctl enable-linger $USER
```

The last command keeps the service running when you're logged out. The unit disables privilege escalation and uses a
private `0077` umask. `.restart` and `.update` restart the process in place. For `.update`, the service account needs
write access to the checkout, virtualenv and data directory.

## Termux (Android)

```bash
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

In Termux the script installs `python`, `git` and `rust`: Rust builds `pydantic-core` for the inline bot, which
takes a few minutes. Open the login panel in a browser on the same phone.

Autostart on boot via [Termux:Boot](https://f-droid.org/packages/com.termux.boot/):

```bash
sh ~/uroboros/install.sh --boot
```

Termux:Boot starts the bot without a terminal, so log in manually first.

## Docker

```bash
git clone https://github.com/asykixd/uroboros && cd uroboros
```

On Linux, create a private data directory before starting Compose, for example with
`sudo install -d -m 700 -o 10001 -g 10001 ./data` in the checkout.

```bash
docker compose up -d
docker compose logs -f
```

The application runs as UID/GID 10001 by default. On a Linux host, give the service account ownership of the
dedicated data directory. For a bind mount owned by the intended host account, set `UROBOROS_UID` and
`UROBOROS_GID` to that account's numeric IDs. Before rebuilding an existing root-owned deployment, stop it
and transfer ownership of its data directory to the configured UID/GID. For the default `./data` directory,
run `sudo chown -R 10001:10001 ./data` and `sudo chmod 700 ./data` from the Compose directory.

Read the link in a private terminal with `docker compose exec -T uroboros cat /data/.service/login-url.txt`,
or open `./data/.service/login-url.txt` directly if your host account owns the directory. Compose exposes the login
panel on `127.0.0.1:8080`. Update with `git pull && docker compose up -d --build`.

**Prebuilt image.** Every release is published to GHCR for amd64 and arm64 as `ghcr.io/asykixd/uroboros:X.Y.Z`
and `:latest`. Prepare the bind-mounted `data` directory as above before starting the container:

```bash
docker run -d --name uroboros --restart unless-stopped --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD/data:/data" -p 127.0.0.1:8080:8080 ghcr.io/asykixd/uroboros:latest
docker exec uroboros cat /data/.service/login-url.txt
```

Update: `docker pull ghcr.io/asykixd/uroboros:latest`, then `docker rm -f uroboros` and the same `docker run`. Pass
`-e UROBOROS_API_ID=... -e UROBOROS_API_HASH=...` to skip entering them in the panel.

## Windows

Use a private `UROBOROS_DATA` directory on NTFS. Before first launch, open **Properties → Security → Advanced**
and remove inherited entries that grant unrelated accounts access. Keep the runtime account, `SYSTEM`, and any
required administrative recovery entries. Grant the runtime account Modify access for this folder, subfolders and
files: atomic replacement of `config.json` and one-time links uses newly created files that inherit the directory's
ACL. On an existing installation, also check the ACLs of the existing files.

1. Install [Python 3.10+](https://www.python.org/downloads/) (check "Add python.exe to PATH") and
   [Git](https://git-scm.com/download/win).
2. In PowerShell:

```powershell
git clone https://github.com/asykixd/uroboros
cd uroboros
python -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python -m uroboros
```

Open the link from `data\.service\login-url.txt` in a browser. Keep the console window open for `.restart` and `.update`.

## macOS

```bash
brew install python git
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

Or manually, as on Linux: `git clone`, `python3 -m venv .venv`, `.venv/bin/pip install -e .`,
`.venv/bin/python -m uroboros`.
