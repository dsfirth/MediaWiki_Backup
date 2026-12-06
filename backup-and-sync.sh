#!/bin/bash

function usage_nas {
    cat <<'EOF'
Usage: bash backup-and-sync.sh -w wiki-dir -d backup-dir -n count
                          -r destination [-P password-file] [-S ssh-password-file]
                          [-s] [-c] [-f] [-p prefix]

Create a backup with backup.sh, retain N completed backup sets locally,
and mirror those sets to a dedicated NAS directory.

  -w  Wiki installation directory.
  -d  Local backup directory; archives are kept directly here.
  -n  Number of completed backup sets to retain (at least 1).
  -r  user@host:/absolute/dedicated/path, or user@host::module/subdirectory.
  -P  Owner-only password file.
      Single colon: SSH login password. Double colon: rsync module password,
      only if the module requires authentication.
  -S  SSH login password file for double-colon mode. Without -S, SSH uses
      its normal authentication. -P and -S can point to the same file.
  -s, -c, -f, -p  Forward these options to backup.sh unchanged.
  -h  Show this help.

The NAS destination is a mirror: expired backups and unrelated files there
are deleted. Use a dedicated directory, never a shared folder.
EOF
}

function check_password_file {
    local FILE=$1
    local -a LINES=()
    if [ ! -f "$FILE" ] || [ -L "$FILE" ] ||
        [ ! -r "$FILE" ] ||
        [ "$(stat -c %u -- "$FILE")" != "$EUID" ] ||
        [[ ! "$(stat -c %a -- "$FILE")" =~ ^[46]00$ ]]; then
        echo "Password file must be owned by you, regular, and mode 400 or 600" >&2
        return 1
    fi
    if ! mapfile -t -n 2 LINES < "$FILE"; then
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
    while getopts 'hw:d:n:r:P:S:scfp:' OPT; do
        case "$OPT" in
            h) usage_nas; exit 0;;
            w) WIKI_DIR=$OPTARG;;
            d) BACKUP_DIR=$OPTARG;;
            n) KEEP_BACKUPS=$OPTARG;;
            r) NAS_DEST=$OPTARG;;
            P) PASSWORD_FILE=$OPTARG; PASSWORD_FILE_SET=true;;
            S) SSH_PASSWORD_FILE=$OPTARG; SSH_PASSWORD_FILE_SET=true;;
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
    if [ "$SSH_PASSWORD_FILE_SET" = true ]; then
        if [ "$MODULE_MODE" != true ]; then
            echo "Use -P for SSH passwords in single-colon mode; -S is for module mode" >&2
            exit 1
        fi
        check_password_file "$SSH_PASSWORD_FILE" || exit $?
        SSH_PASSWORD_FILE=$(realpath -- "$SSH_PASSWORD_FILE") || exit 1
    fi
    for TOOL in rsync ssh flock sha256sum; do
        if ! command -v "$TOOL" >/dev/null; then
            echo "Required command not found: $TOOL" >&2
            exit 1
        fi
    done
    if { [ "$MODULE_MODE" != true ] || [ "$SSH_PASSWORD_FILE_SET" = true ]; } &&
        ! command -v sshpass >/dev/null; then
        echo "Required command not found: sshpass" >&2
        exit 1
    fi
    if [ "$PASSWORD_FILE_SET" = true ]; then
        check_password_file "$PASSWORD_FILE" || exit $?
        PASSWORD_FILE=$(realpath -- "$PASSWORD_FILE") || exit 1
    elif [ "$MODULE_MODE" != true ] && [ ! -t 0 ]; then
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
}

function archive_set {
    case "$1" in
        *-mediawiki_backup.tar.gz) ARCHIVE_SET=${1%-mediawiki_backup.tar.gz};;
        *-database_*.sql.gz) ARCHIVE_SET=${1%-database_*.sql.gz};;
        *-pages.xml.gz) ARCHIVE_SET=${1%-pages.xml.gz};;
        *-images.tar.gz) ARCHIVE_SET=${1%-images.tar.gz};;
        *-filesystem.tar.gz) ARCHIVE_SET=${1%-filesystem.tar.gz};;
        *) return 1;;
    esac
    [ -n "$ARCHIVE_SET" ]
}

function retain_backups {
    local FILE MTIME INDEX PASS OLDEST PREFIX
    local -a SETS=() MODIFIED=()
    for FILE in "$BACKUP_DIR"/*; do
        [ -f "$FILE" ] && [ ! -L "$FILE" ] || continue
        archive_set "${FILE##*/}" || continue
        MTIME=$(stat -c %Y -- "$FILE") || return $?
        for ((INDEX=0; INDEX<${#SETS[@]}; INDEX++)); do
            [ "${SETS[INDEX]}" = "$ARCHIVE_SET" ] && break
        done
        if [ "$INDEX" -eq "${#SETS[@]}" ]; then
            SETS+=("$ARCHIVE_SET")
            MODIFIED+=("$MTIME")
        elif [ "$MTIME" -gt "${MODIFIED[INDEX]}" ]; then
            MODIFIED[INDEX]=$MTIME
        fi
    done
    for ((PASS=0; PASS<${#SETS[@]}-KEEP_BACKUPS; PASS++)); do
        OLDEST=-1
        for ((INDEX=0; INDEX<${#SETS[@]}; INDEX++)); do
            [ -n "${SETS[INDEX]}" ] || continue
            if [ "$OLDEST" -eq -1 ] ||
                [ "${MODIFIED[INDEX]}" -lt "${MODIFIED[OLDEST]}" ] ||
                { [ "${MODIFIED[INDEX]}" -eq "${MODIFIED[OLDEST]}" ] &&
                    [[ "${SETS[INDEX]}" < "${SETS[OLDEST]}" ]]; }; then
                OLDEST=$INDEX
            fi
        done
        PREFIX=${SETS[OLDEST]}
        echo "Removing expired backup set $PREFIX"
        for FILE in "$BACKUP_DIR"/*; do
            [ -f "$FILE" ] && [ ! -L "$FILE" ] || continue
            archive_set "${FILE##*/}" || continue
            if [ "$ARCHIVE_SET" = "$PREFIX" ]; then
                rm -- "$FILE" || return $?
            fi
        done
        SETS[OLDEST]=
    done
}

function mirror_nas {
    local PASSWORD PASSWORD_FD='' STATUS
    local SSH_TRANSPORT="ssh -o StrictHostKeyChecking=yes -o ConnectTimeout=30"
    local -a PASSWORD_OPTIONS=()
    local -a AUTH_COMMAND=()
    { set +x; } 2>/dev/null
    if [ "$MODULE_MODE" = true ]; then
        if [ "$PASSWORD_FILE_SET" = true ]; then
            check_password_file "$PASSWORD_FILE" || return $?
            PASSWORD_OPTIONS+=("--password-file=$PASSWORD_FILE")
        elif [ ! -t 0 ]; then
            # Fail instead of prompting if an unattended anonymous transfer needs authentication.
            PASSWORD_OPTIONS+=("--password-file=/dev/null")
        fi
        if [ "$SSH_PASSWORD_FILE_SET" = true ]; then
            check_password_file "$SSH_PASSWORD_FILE" || return $?
            exec {PASSWORD_FD}<"$SSH_PASSWORD_FILE" || return $?
        fi
    else
        PASSWORD_OPTIONS+=(--protect-args)
        if [ "$PASSWORD_FILE_SET" = true ]; then
            check_password_file "$PASSWORD_FILE" || return $?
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
    fi
    if [ -n "$PASSWORD_FD" ]; then
        AUTH_COMMAND=(sshpass -d "$PASSWORD_FD")
        SSH_TRANSPORT+=" -o BatchMode=no -o PasswordAuthentication=yes -o PreferredAuthentications=password -o PubkeyAuthentication=no -o NumberOfPasswordPrompts=1"
    fi
    echo "Mirroring completed backups to $NAS_DEST"
    "${AUTH_COMMAND[@]}" rsync -a --omit-dir-times --no-owner --no-group --delete-delay "${PASSWORD_OPTIONS[@]}" \
        --exclude='.mediawiki-backup.*' --exclude='.incomplete.*' \
        --exclude='.mediawiki-nas.lock' --exclude='completed/' \
        -e "$SSH_TRANSPORT" -- "$BACKUP_DIR/" "$NAS_DEST/"
    STATUS=$?
    if [ -n "$PASSWORD_FD" ]; then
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
    SSH_PASSWORD_FILE=
    SSH_PASSWORD_FILE_SET=false
    MODULE_MODE=false
    PASSWORD_FILE_SET=false
    BACKUP_OPTIONS=()
    get_nas_options "$@"
    SCRIPT_DIR=$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || exit 1
    LOCK_DIR="$HOME/.cache/mediawiki-backup"
    mkdir -p -- "$LOCK_DIR" || exit 1
    LOCK_DIR=$(cd "$LOCK_DIR" && pwd -P) || exit 1
    if [[ "$LOCK_DIR" == "$BACKUP_DIR" || "$LOCK_DIR" == "$BACKUP_DIR/"* ]]; then
        echo "The lock directory must be outside the backup directory" >&2
        exit 1
    fi
    LOCK_ID=$(printf '%s' "$BACKUP_DIR" | sha256sum) || exit 1
    LOCK_FILE="$LOCK_DIR/${LOCK_ID%% *}.lock"
    if [ -L "$LOCK_FILE" ]; then
        echo "The lock file must not be a symlink" >&2
        exit 1
    fi
    exec {LOCK_FD}>"$LOCK_FILE" || exit 1
    if ! flock -n "$LOCK_FD"; then
        echo "Another backup/NAS sync is already running" >&2
        exit 1
    fi
    trap 'exit 130' INT
    trap 'exit 143' TERM
    bash "$SCRIPT_DIR/backup.sh" -w "$WIKI_DIR" -d "$BACKUP_DIR" \
        "${BACKUP_OPTIONS[@]}"
    STATUS=$?
    if [ "$STATUS" -ne 0 ]; then
        echo "Backup failed (exit code $STATUS); retention and NAS sync were skipped" >&2
        exit "$STATUS"
    fi
    retain_backups || {
        echo "Retention failed; NAS sync was skipped" >&2
        exit 1
    }
    mirror_nas || exit $?
fi
