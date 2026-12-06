MediaWiki Backup
----------------

MediaWiki backup and archiving script for installations on Linux using MySQL.

https://github.com/samwilson/MediaWiki_Backup

For usage, run `backup.sh` with no arguments.

Retention and NAS sync
---------------------

`backup-and-sync.sh` is an optional wrapper; the original scripts remain usable on
their own. It runs `backup.sh`, keeps the newest N completed backup sets, and
mirrors those retained sets to a dedicated NAS directory using rsync over SSH.
`-s`, `-c`, `-f`, and `-p` are forwarded to `backup.sh`;
without those flags, backup behavior is unchanged.

Install `rsync`, OpenSSH's `ssh` client, and `flock` on the machine running the
backups. Password-based SSH login (single-colon mode or module mode with `-S`)
also requires `sshpass`. The NAS needs rsync available in either mode.

First, create a **dedicated** destination directory on the NAS, writable by its
backup account. Connect interactively as the same local account that runs cron:

```bash
ssh NAS_USER@NAS_HOST
```

Verify the NAS host-key fingerprint through a trusted source before accepting
it. The wrapper requires an already trusted host key and refuses unknown or
changed keys. Use a host alias in `~/.ssh/config` if you need a custom SSH port.
The `-r` destination accepts a hostname, IPv4 address, or SSH host alias.
Destinations must not contain spaces or `.` / `..` components.

There are two destination formats, with different meanings for `-P`:

- `user@host:/absolute/path`: direct filesystem transfer. `-P` contains the
  **SSH login password**, supplied to `sshpass` through a file descriptor.
- `user@host::module/subdirectory`: rsync module transfer **over SSH**, matching
  `rsync -e ssh --password-file=FILE ... user@host::module/subdirectory`.
  `-S` contains the **SSH login password**, supplied through a file descriptor.
  Without `-S`, SSH uses its normal authentication, such as an SSH key.
  `-P` is optional and supplies a **rsync module password** only if the NAS module
  requires one. Many modules require no separate authentication; omit `-P` for
  those. `module` is a name from the NAS rsync configuration, not an absolute
  filesystem directory.

Create the password file as the cron account using a text editor: put only the
appropriate password on one line, save it outside the wiki and repository, and
set permissions to `600` (owner read/write only). A file such as `~/.nasrc` is
fine. Use `-P "$HOME/.nasrc"` for single-colon SSH login, or
`-S "$HOME/.nasrc"` for module-mode SSH login. Mode `400` is also accepted. The
password must not appear in the command itself. Interactive single-colon runs
without `-P` prompt instead.

For example, keep seven backups:

```bash
bash backup-and-sync.sh -w /var/www/wiki -d "$HOME/backup/MediaWiki" -n 7 \
    -r 'NAS_USER@NAS_HOST:/NAS_BACKUP_DIR' -P /path/to/nas-password
```

A corresponding cron entry, with placeholders replaced, is:

```cron
0 2 * * * /bin/bash "$HOME/GitHub/MediaWiki_Backup/backup-and-sync.sh" -d "$HOME/backup/MediaWiki" -w /var/www/wiki -n 7 -r 'NAS_USER@NAS_HOST:/NAS_BACKUP_DIR' -P /path/to/nas-password
```

For a module that needs no separate rsync login, use double colons and provide
only the SSH password file:

```cron
0 2 * * * /bin/bash "$HOME/GitHub/MediaWiki_Backup/backup-and-sync.sh" -d "$HOME/backup/MediaWiki" -w /var/www/wiki -n 7 -r 'NAS_USER@NAS_HOST::MODULE/backup/' -S "$HOME/.nasrc"
```

For this entry, `.nasrc` contains only the NAS **SSH login password**. A previous
`rsync --password-file` option does not establish that module authentication is
enabled: modules without authentication ignore that file.

If the module also requires its own password, add `-P /path/to/module-password`.
When both passwords happen to be identical, `-S` and `-P` can use the same file.
Without `-S`, existing SSH key/configuration authentication is left unchanged.
Unattended module runs without `-P` fail rather than prompt if the server
unexpectedly requires module authentication.

Archives stay directly in the directory supplied with `-d`, using the original
`backup.sh` filenames. No `completed/` directory is created. A backup is the
three exports sharing a prefix (SQL, XML, and images/filesystem), or one combined
`<prefix>-mediawiki_backup.tar.gz` archive. Both existing flat backups and new
backups count toward N. Retention removes all matching archive files for the
oldest prefixes, ordered by each set's newest file modification time.

The original prefix behavior is unchanged: the default is the date, so another
run on the same day replaces that day's archives rather than creating another
backup. Use a distinct `-p` prefix if you want a separate backup. Keep the backup
directory outside the wiki installation. Unrecognized files and symlinks are
not deleted by local retention.

**The NAS destination is a mirror, not an append-only archive.** Rsync deletes
files there that are absent locally, including unrelated files. Never point
`-r` at the NAS root or a shared directory. Decreasing N expires older sets
after the next successful backup.

Rsync preserves file timestamps but omits directory timestamps (`-O`). This
avoids timestamp-setting failures on writable NAS directories owned by another
account.

Failed backups skip both retention and sync. Retention runs before sync; if NAS
sync fails, the wrapper exits nonzero, keeps the completed local backup, and the
NAS may remain out of date until the next successful run. A lock prevents
overlapping wrapper runs for the same backup directory. It lives under
`~/.cache/mediawiki-backup/`, outside the backup directory; its filename is a
hash of the backup path. Do not simultaneously run independent backup jobs
against the same wiki.

The original script handles temporary export files and cleanup. Temporary
export directories and artifacts from the earlier wrapper layout
(`completed/`, `.incomplete.*`, and `.mediawiki-nas.lock`) are excluded from NAS
sync. The wrapper does not delete existing folders or lock files from that old
layout; it no longer creates them.

MySQL credentials
-----------------

Both scripts give MySQL clients a temporary, owner-only option file instead of
putting passwords in client command-line arguments. Backup removes this file
after the database export; restore reuses it for the root-client operations.
The existing cleanup traps remove temporary files after success, failure, or
handled interruption. Credential files are not published or included in backup
archives. A forced kill or power loss can leave temporary files behind.

For restoration, prefer a password file owned by the account running the script,
with permissions `600` or `400`. Create it in an interactive Bash terminal as
that account:

```bash
(
    set +x
    umask 077
    password_file=$(mktemp "$HOME/mysql-root-password.XXXXXXXX") || exit 1
    if ! IFS= read -r -s -p 'MySQL root password: ' password </dev/tty; then
        rm -- "$password_file"
        exit 1
    fi
    printf '\n'
    if ! printf '%s\n' "$password" > "$password_file"; then
        rm -- "$password_file"
        exit 1
    fi
    unset password
    printf 'Use this path with -P: %s\n' "$password_file"
)
```

The prompt hides your input and keeps the password out of command history and
process arguments. `mktemp` creates a fresh file with mode `600`, without
overwriting an existing file or following a pre-existing symlink. The subshell
keeps these settings and variables out of your calling shell. Keep the file
outside the wiki directory and version control; it persists until you remove it.

Use the printed path in place of `/path/to/mysql-root-password`:

```bash
bash restore.sh -a /path/to/backup-mediawiki_backup.tar.gz \
    -w /path/to/wiki -P /path/to/mysql-root-password -d -u
```

The password file contains one line, optionally terminated by a newline; spaces
and backslashes are preserved. An empty file represents an empty password.
This persistent input file contains only the raw password, not `[client]`
settings; the scripts generate and clean up the temporary MySQL option files
automatically.
The legacy `-p PASSWORD` option remains supported, but exposes the password in
the restore script's own process arguments. Do not combine `-p` and `-P`, and do
not run credential-handling scripts with shell tracing (`bash -x`).

The clients use `--defaults-extra-file`, preserving normal MySQL configuration.
Later user configuration (including `~/.my.cnf` and applicable login-path files)
may override the temporary file's password. Explicit user and host arguments
retain their previous precedence. The temporary file is not a way to disable
other configuration or to protect secrets from the running account or root.

Testing
-------

From the repository root, run the complete suite:

```bash
python3 -B -m unittest discover -s tests -v
```

Tests use Python's standard library; no Python packages are required. Run them
on Linux with Bash, the usual GNU tools (including tar and gzip), and `flock`.
The `-B` flag avoids creating Python bytecode cache files in the repository.

The suite runs the real backup, restore, and wrapper scripts against temporary
test files and fake MySQL, PHP, SSH, and sshpass commands. It covers successful
runs, failed exports/imports, interruptions, credential handling, retention,
and both NAS destination formats. No real wiki, database, or NAS is contacted.

If rsync is installed, an additional protocol test performs an authenticated
module transfer between temporary local directories, without opening a network
listener. That test is skipped when rsync is unavailable; the remaining tests
still run. Test files and directories are cleaned up automatically.

To run only the wrapper tests:

```bash
python3 -B -m unittest discover -s tests -p test_backup_and_sync.py -v
```

Copyright [Sam Wilson](https://meta.wikimedia.org/wiki/User:Samwilson)
2013 [CC-BY-SA](http://creativecommons.org/licenses/by-sa/3.0/au/)
