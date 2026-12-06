MediaWiki Backup
----------------

MediaWiki backup and archiving script for installations on Linux using MySQL.

https://github.com/samwilson/MediaWiki_Backup

For usage, run `backup.sh` with no arguments.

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

Copyright [Sam Wilson](https://meta.wikimedia.org/wiki/User:Samwilson)
2013 [CC-BY-SA](http://creativecommons.org/licenses/by-sa/3.0/au/)
