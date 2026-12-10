# Security

A userbot acts as your account, so Uroboros guards it on three fronts: who can run commands, what code can be
installed, and what that code can do at runtime.

This is not a sandbox. Third-party modules run in the bot's process, and a determined author can get around the
checks. They stop typical malicious code and accidents, not arbitrary Python. Install modules you trust.

## Who can run commands

Your own (outgoing) messages always. Commands in other people's messages run only if the sender has enough access:

| Level | Who | Default commands |
|---|---|---|
| `owner` | this account and users added with `.owner add` | administrative commands such as `.dlm`, `.ulm`, `.restore`, and `.update` |
| `sudo` | added with `.sudo add` | most commands |
| `support` | added with `.support add` | help, `.ping`, `.info` |
| `everyone` | anyone | only commands explicitly set to this level |

Each level includes the ones below it. Change a command's level with `.security <command> <level>`; reset with
`.security <command> default`. `.security` alone shows groups, overridden permissions, frozen and trusted modules.
Installation, restore, and update commands require the owner level. `.e` and `.t` require `UROBOROS_ENABLE_EVAL=1`
on the host and run from the account's Saved Messages.
In this mode, `.e` and `.t` run in separate processes with bounded time and output. Set `UROBOROS_ENABLE_EVAL=live`
only if `.e` needs live bot objects such as `client`, `db` or `message`. Live mode runs trusted Python in the bot
process, where blocking code can stop the bot from responding. Both modes execute with the host user's permissions.
Text confirmations for installation and updates expire after five minutes and apply the reviewed source or release once.
With the inline bot running, it opens a menu: flood limits, module protection (removing it asks for confirmation),
command permissions and unfreezing. The text subcommands keep working.

## Code scanning on install

Before `.dlm`, `.lm`, `.uplm` and `.restore`, Uroboros reads the module source and looks for:

- session access: `client.session.save()`, `StringSession.save`, `auth_key`, `api_hash`, `.session` files,
  `uroboros.db`;
- account takeover requests: terminating sessions, deleting the account, changing 2FA or phone, QR login, logout,
  spending stars, transferring gifts;
- hidden code: `exec`/`eval` of `base64`, `zlib`, `marshal`;
- Uroboros system settings and protection: access rights, trusted modules, flood protection, inline bot token.

A module with dangerous code isn't installed until you confirm explicitly: the "Install anyway" button or `-f`
(`.dlm -f`, `.uplm -f`, `.restore -f <code>`). This applies to modules from connected repos too.

Suspicious things (environment variables, shell commands, file deletion, `config.json`, `exec` of a string, channel
joins) are listed separately in the reply but don't block install.

A module can declare what it needs: `# meta permissions: network, files`. Permissions are shown before install, and
undeclared usage triggers a warning. See [Writing modules](modules.md#file-header).

## Module source and version

- Module downloads and redirects use public HTTPS hosts on port 443. Downloads have a time limit and a size limit.
- A module from an unconnected source needs confirmation showing its origin and line count.
- Each new source or version requires approval even in a connected repo. Reinstalling an already installed artifact
  can proceed automatically only when its source, commit pin and approved SHA-256 match and the scan finds no dangerous code.
- GitHub modules and libraries are pinned to a commit: the file is fetched by SHA, and the confirmation shows
  which commit.
- `.uplm` shows each module's and library's diff and updates after confirmation.
- A repo can publish `manifest.json` with the sha256 of each module. A downloaded file that doesn't match is
  refused; verified modules are marked 🔏. See [Writing modules](modules.md#install-time-scan).
- Startup checks each module against its approved SHA-256. Reinstall to approve a missing hash or any change.
  A matching manifest confirms file integrity against that repository's manifest. Publisher identity is tracked
  separately from a manifest or a commit pin.
- `# requires:` accepts package names and version constraints. Uroboros checks the installed versions before executing the module and reports any unmet requirements.

## Runtime protection

By default, supported third-party modules run in a separate Docker container. Uroboros sends only the command
text and message flags to the worker. A module can persist its own settings and request one plain-text reply
per command if it declares `# meta broker: reply`. See [Isolated extensions](install.md#isolated-extensions).

In compatibility mode, Guard blocks attempts by a third-party module to:

- read `self.client.session`;
- open, delete or rename the session, `config.json` or `uroboros.db`, or pass them to shell commands;
- send requests that hijack the account or spend money (the same ones the install scan looks for);
- change Uroboros system settings in the database (`uroboros.*`: access levels, trusted modules, the bot token),
  read the inline bot token or dump the whole database.

This covers the module's top-level code and `__init__` too, and libraries it loads with `self.import_lib`.
The attempt raises `PermissionError`, nothing happens, and Saved Messages gets a notice naming the module and
the action. The last 100 blocks are also kept in the database: `.security log` shows them, newest first,
`.security log clear` empties the log.

Confirmation at install leaves the runtime restrictions active. In compatibility mode, use
`.security trust <module>` to lift Guard restrictions for the exact installed source and
`.security untrust <module>` to restore them.

### Declared permissions

A module with a `# meta permissions:` header (or the short `# permissions:`) is held to it at runtime:

| Permission | Blocked when not declared |
| --- | --- |
| `network` | opening sockets: `socket.connect`, `sendto`, `bind` (so `aiohttp`, `requests`, `urllib` too) |
| `files` | opening, creating, deleting, renaming and listing files. Reading Python's own files (stdlib, site-packages, time zones) and imports are allowed |
| `processes` | starting processes: `subprocess`, `os.system`, `os.exec*`, `os.fork` |

`env` and `exec` are only checked by the install scan: Python has no reliable runtime hook for them.

What the core does for the module doesn't count: Telegram traffic through `self.client`, the inline bot,
and downloading libraries. Files a module sends through Telethon (`send_file` with a path) do
count. Modules without the header behave as before, and trusted modules aren't limited. It's a heuristic like the
rest of the runtime protection: code run in threads or in tasks spawned by libraries may be attributed to nobody, in
which case network access is allowed and file and process access is blocked.

## Flood protection

Telegram requests from third-party modules are counted. A module that sends too many (default: more than 60 in
30 seconds) is frozen for 5 minutes and you get notified. Configure with
`.security flood <requests> <seconds> <freeze>`, disable with `.security flood off`, unfreeze with
`.security unfreeze <module>`.

## Data

The `data/` directory contains the session, `config.json`, and the database. Keep this directory private.
`.backup` archives module settings and sources. Module settings may contain private data, so store these archives privately.
The portable ZIP excludes local access and service settings, redacts recognized secrets from settings, and refuses to
export a source file containing a recognized secret. Use the encrypted local export for such a file.
Private worker storage is included only in full backups.

`.backup auto <hours> [keep]` sends a backup on a schedule (off by default) to Saved Messages, or to the chat set
in `.cfg backup chat`: pick only a chat nobody else can read. The bot deletes its own autobackups beyond the last
`keep` (5 by default, 0 keeps all); backups sent by hand are never deleted.

`.restore` previews the import of module settings and sources. `.restore -f <code>` applies that preview using local
access levels, bot credentials and source approvals. Each code works once for the same requester, chat and archive
within five minutes. A module keeps its local trust when its source hash matches the approved hash.

Stop Uroboros and run `uroboros --export-full-backup backup.urb` from the local console to create an encrypted full
archive. Keep the archive and `data/.service/state.key` in separate private locations. Run
`uroboros --restore-full-backup backup.urb` with that key in the data directory, then start Uroboros.
