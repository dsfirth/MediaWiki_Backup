#!/bin/bash

function usage_nas {
    cat <<'EOF'
Usage: bash backup-and-sync.sh -w wiki-dir -d backup-dir -n count
                          -r destination [-P password-file]
                          [-s] [-c] [-f] [-p prefix]

Create a backup with backup.sh, retain N completed backup sets locally,
and mirror those sets to a dedicated NAS directory.

  -w  Wiki installation directory.
  -d  Local backup directory; managed sets live in its completed/ subdirectory.
  -n  Number of completed backup sets to retain (at least 1).
  -r  user@host:/absolute/dedicated/path, or user@host::module/subdirectory.
  -P  Owner-only password file for cron; otherwise prompt on a terminal.
      Single colon: SSH login password. Double colon: rsync module password,
      with SSH authentication handled separately (typically an SSH key).
  -s, -c, -f, -p  Forward these options to backup.sh unchanged.
  -h  Show this help.

The NAS destination is a mirror: expired backups and unrelated files there
are deleted. Use a dedicated directory, never a shared folder.
EOF
}

function check_password_file {
    local -a LINES=()
    if [ ! -f "$PASSWORD_FILE" ] || [ -L "$PASSWORD_FILE" ] ||
        [ ! -r "$PASSWORD_FILE" ] ||
        [ "$(stat -c %u -- "$PASSWORD_FILE")" != "$EUID" ] ||
        [[ ! "$(stat -c %a -- "$PASSWORD_FILE")" =~ ^[46]00$ ]]; then
        echo "Password file must be owned by you, regular, and mode 400 or 600" >&2
        return 1
    fi
    if ! mapfile -t -n 2 LINES < "$PASSWORD_FILE"; then
        echo "Unable to read the password file" >&2
        return 1
    fi
    if [ "${#LINES[@]}" -ne 1 ] || [ -z "${LINES[0]}" ]; then
        echo "Password file must contain exactly one nonempty line" >&2
        return 1
    fi
}

function get_nas_options {
    local OPT TOOL DEST_PATH
    while getopts 'hw:d:n:r:P:scfp:' OPT; do
        case "$OPT" in
            h) usage_nas; exit 0;;
            w) WIKI_DIR=$OPTARG;;
            d) BACKUP_DIR=$OPTARG;;
            n) KEEP_BACKUPS=$OPTARG;;
            r) NAS_DEST=$OPTARG;;
            P) PASSWORD_FILE=$OPTARG; PASSWORD_FILE_SET=true;;
            s|c|f) BACKUP_OPTIONS+=("-$OPT");;
            p) BACKUP_OPTIONS+=("-p" "$OPTARG");;
            *) usage_nas >&2; exit 1;;
        esac
    done
    if [ "$OPTIND" -le "$#" ] || [ -z "$WIKI_DIR" ] || [ -z "$BACKUP_DIR" ] ||
        [ -z "$NAS_DEST" ] || [[ ! "$KEEP_BACKUPS" =~ ^[1-9][0-9]{0,8}$ ]]; then
        echo "Provide -w, -d, -r, and -n (an integer from 1 to 999999999)" >&2
        usage_nas >&2
        exit 1
    fi
    if [[ "$NAS_DEST" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*::[a-zA-Z0-9_][a-zA-Z0-9_.-]*/[a-zA-Z0-9_./-]+$ ]]; then
        MODULE_MODE=true
        DEST_PATH=${NAS_DEST#*::}
        if [[ "${DEST_PATH#*/}" =~ ^/+$ ]]; then
            echo "Use a dedicated subdirectory within the rsync module" >&2
            exit 1
        fi
    elif [[ "$NAS_DEST" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*:/[a-zA-Z0-9_./-]+$ ]]; then
        DEST_PATH=${NAS_DEST#*:}
        if [[ "$DEST_PATH" =~ ^/+$ ]]; then
            echo "Use a dedicated NAS directory, not the filesystem root" >&2
            exit 1
        fi
    else
        echo "NAS destination must be user@host:/dedicated/path or user@host::module/subdirectory" >&2
        exit 1
    fi
    if [[ "$DEST_PATH" =~ (^|/)\.\.?(/|$) ]]; then
        echo "NAS destination must not contain . or .. components" >&2
        exit 1
    fi
    NAS_DEST=${NAS_DEST%/}
    for TOOL in rsync ssh flock; do
        if ! command -v "$TOOL" >/dev/null; then
            echo "Required command not found: $TOOL" >&2
            exit 1
        fi
    done
    if [ "$MODULE_MODE" != true ] && ! command -v sshpass >/dev/null; then
        echo "Required command not found: sshpass" >&2
        exit 1
    fi
    if [ "$PASSWORD_FILE_SET" = true ]; then
        check_password_file || exit $?
        PASSWORD_FILE=$(realpath -- "$PASSWORD_FILE") || exit 1
    elif [ ! -t 0 ]; then
        echo "Use -P with a protected password file for unattended runs" >&2
        exit 1
    fi
    if [ ! -f "$WIKI_DIR/LocalSettings.php" ]; then
        echo "LocalSettings.php not found in $WIKI_DIR" >&2
        exit 1
    fi
    WIKI_DIR=$(cd "$WIKI_DIR" && pwd -P) || exit 1
    mkdir -p -- "$BACKUP_DIR" || exit 1
    BACKUP_DIR=$(cd "$BACKUP_DIR" && pwd -P) || exit 1
    if [[ "$BACKUP_DIR" == "$WIKI_DIR" || "$BACKUP_DIR" == "$WIKI_DIR/"* ]]; then
        echo "Store managed backups outside the wiki installation" >&2
        exit 1
    fi
    COMPLETED_DIR="$BACKUP_DIR/completed"
    if [ -L "$COMPLETED_DIR" ] || [ -L "$BACKUP_DIR/.mediawiki-nas.lock" ]; then
        echo "The managed directory and lock file must not be symlinks" >&2
        exit 1
    fi
    mkdir -p -- "$COMPLETED_DIR" || exit 1
}

function cleanup_nas_backup {
    local STATUS=$?
    trap - EXIT
    if [ -n "$INCOMPLETE_DIR" ]; then
        if ! rm -r -- "$INCOMPLETE_DIR"; then
            echo "Unable to remove the incomplete backup directory" >&2
            STATUS=1
        fi
    fi
    exit "$STATUS"
}

function retain_backups {
    local DIR INDEX
    local -a SETS=()
    for DIR in "$COMPLETED_DIR"/*; do
        if [ -d "$DIR" ] && [ ! -L "$DIR" ] &&
            [[ "${DIR##*/}" =~ ^[0-9]{8}T[0-9]{15}Z-[a-zA-Z0-9]{8}$ ]] &&
            [ -f "$DIR/.mediawiki-backup-set" ] &&
            [ ! -L "$DIR/.mediawiki-backup-set" ]; then
            SETS+=("$DIR")
        fi
    done
    for ((INDEX=0; INDEX<${#SETS[@]}-KEEP_BACKUPS; INDEX++)); do
        echo "Removing expired backup ${SETS[INDEX]}"
        rm -r -- "${SETS[INDEX]}" || return $?
    done
}

function mirror_nas {
    local PASSWORD PASSWORD_FD STATUS
    local -a PASSWORD_OPTIONS=()
    { set +x; } 2>/dev/null
    if [ "$MODULE_MODE" = true ]; then
        if [ "$PASSWORD_FILE_SET" = true ]; then
            check_password_file || return $?
            PASSWORD_OPTIONS+=("--password-file=$PASSWORD_FILE")
        fi
        echo "Mirroring completed backups to $NAS_DEST (rsync module over SSH)"
        rsync -a --no-owner --no-group --delete-delay "${PASSWORD_OPTIONS[@]}" \
            -e "ssh -o StrictHostKeyChecking=yes -o ConnectTimeout=30" \
            -- "$COMPLETED_DIR/" "$NAS_DEST/"
        STATUS=$?
    else
        if [ "$PASSWORD_FILE_SET" = true ]; then
            check_password_file || return $?
            exec {PASSWORD_FD}<"$PASSWORD_FILE" || return $?
        else
            if ! IFS= read -r -s -p 'NAS SSH password: ' PASSWORD </dev/tty; then
                echo "Unable to read the NAS SSH password" >&2
                return 1
            fi
            printf '\n' >/dev/tty
            if [ -z "$PASSWORD" ]; then
                echo "The NAS SSH password cannot be empty" >&2
                return 1
            fi
            exec {PASSWORD_FD}<<<"$PASSWORD"
            unset PASSWORD
        fi
        echo "Mirroring completed backups to $NAS_DEST"
        sshpass -d "$PASSWORD_FD" rsync -a --no-owner --no-group --protect-args --delete-delay \
            -e "ssh -o StrictHostKeyChecking=yes -o BatchMode=no -o PasswordAuthentication=yes -o PreferredAuthentications=password -o PubkeyAuthentication=no -o NumberOfPasswordPrompts=1 -o ConnectTimeout=30" \
            -- "$COMPLETED_DIR/" "$NAS_DEST/"
        STATUS=$?
        exec {PASSWORD_FD}<&-
    fi
    if [ "$STATUS" -ne 0 ]; then
        echo "NAS sync failed (exit code $STATUS); completed local backups are retained" >&2
    fi
    return "$STATUS"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    { set +x; } 2>/dev/null
    set -o pipefail
    umask 077
    export LC_ALL=C
    WIKI_DIR=
    BACKUP_DIR=
    KEEP_BACKUPS=
    NAS_DEST=
    PASSWORD_FILE=
    MODULE_MODE=false
    PASSWORD_FILE_SET=false
    INCOMPLETE_DIR=
    BACKUP_OPTIONS=()
    get_nas_options "$@"
    SCRIPT_DIR=$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || exit 1
    exec {LOCK_FD}>"$BACKUP_DIR/.mediawiki-nas.lock" || exit 1
    if ! flock -n "$LOCK_FD"; then
        echo "Another backup/NAS sync is already running" >&2
        exit 1
    fi
    trap cleanup_nas_backup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    INCOMPLETE_DIR=$(mktemp -d "$BACKUP_DIR/.incomplete.XXXXXXXX") || exit 1
    bash "$SCRIPT_DIR/backup.sh" -w "$WIKI_DIR" -d "$INCOMPLETE_DIR" \
        "${BACKUP_OPTIONS[@]}"
    STATUS=$?
    if [ "$STATUS" -ne 0 ]; then
        echo "Backup failed (exit code $STATUS); retention and NAS sync were skipped" >&2
        exit "$STATUS"
    fi
    : > "$INCOMPLETE_DIR/.mediawiki-backup-set" || exit 1
    GENERATION=$(date -u +%Y%m%dT%H%M%S%NZ)-${INCOMPLETE_DIR##*.} || exit 1
    if [[ ! "$GENERATION" =~ ^[0-9]{8}T[0-9]{15}Z-[a-zA-Z0-9]{8}$ ]]; then
        echo "Unable to generate a backup timestamp; GNU date with nanoseconds is required" >&2
        exit 1
    fi
    mv -T -- "$INCOMPLETE_DIR" "$COMPLETED_DIR/$GENERATION" || exit 1
    INCOMPLETE_DIR=
    retain_backups || {
        echo "Retention failed; NAS sync was skipped" >&2
        exit 1
    }
    mirror_nas || exit $?
fi
