import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import unittest

import test_backup_restore as fixtures


class BackupAndSyncTests(unittest.TestCase):
    run_script = fixtures.BackupRestoreTests.run_script

    def setUp(self):
        fixtures.BackupRestoreTests.setUp(self)
        self.password_file = self.root / "nas-password"
        self.password_file.write_text("nas-test-only\n")
        self.password_file.chmod(0o600)
        self.rsync_log = self.root / "rsync-args.log"
        self.ssh_log = self.root / "ssh-args.log"
        self.sshpass_log = self.root / "sshpass.log"
        self.env.update(RSYNC_LOG=str(self.rsync_log), SSH_LOG=str(self.ssh_log),
                        SSHPASS_LOG=str(self.sshpass_log),
                        EXPECTED_NAS_PASSWORD="nas-test-only", HOME=str(self.root))
        rsync = self.bin / "rsync"
        rsync.write_text("""#!/usr/bin/env python3
import os
from pathlib import Path
import shlex
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["RSYNC_LOG"], "ab") as log:
    for arg in args:
        log.write(arg.encode() + b"\\0")
if os.environ.get("FAIL_RSYNC"):
    sys.exit(23)
for arg in args:
    if arg.startswith("--password-file=") and not os.environ.get("MODULE_ANONYMOUS"):
        password = Path(arg.split("=", 1)[1]).read_text().rstrip("\\n")
        if password != os.environ["EXPECTED_NAS_PASSWORD"]:
            sys.exit(41)
transport = shlex.split(args[args.index("-e") + 1])
sys.exit(subprocess.run(transport + ["nas.test"]).returncode)
""")
        rsync.chmod(0o700)
        sshpass = self.bin / "sshpass"
        sshpass.write_text("""#!/bin/bash
printf 'used\\n' >> "$SSHPASS_LOG"
if [ "$1" != -d ]; then
    echo 'SSH password must use a file descriptor' >&2
    exit 41
fi
IFS= read -r password <&"$2"
if [ "$password" != "$EXPECTED_NAS_PASSWORD" ]; then
    echo 'Incorrect test password' >&2
    exit 41
fi
shift 2
exec "$@"
""")
        sshpass.chmod(0o700)
        ssh = self.bin / "ssh"
        ssh.write_text("""#!/bin/bash
printf '%s\\0' "$@" >> "$SSH_LOG"
""")
        ssh.chmod(0o700)

    def run_nas(self, *args, count="2", with_password_file=True, **env):
        password_options = ["-P", self.password_file] if with_password_file else []
        return self.run_script(
            "backup-and-sync.sh", "-w", self.wiki, "-d", self.backups,
            "-n", count, "-r", "backup@nas.test:/mediawiki-backups",
            *password_options, "-p", "test.prefix", *args, **env,
        )

    def completed_sets(self):
        sets = set()
        for path in self.backups.iterdir():
            if not path.is_file() or path.is_symlink():
                continue
            match = re.fullmatch(
                r"(.+)-(?:database_.+\.sql\.gz|pages\.xml\.gz|images\.tar\.gz|"
                r"filesystem\.tar\.gz|mediawiki_backup\.tar\.gz)", path.name)
            if match:
                sets.add(match[1])
        return sorted(sets)

    def seed_set(self, name, *, combined=False, modified=1000):
        self.backups.mkdir(exist_ok=True)
        suffixes = (["mediawiki_backup.tar.gz"] if combined else
                    ["database_binary.sql.gz", "pages.xml.gz", "images.tar.gz"])
        for suffix in suffixes:
            file = self.backups / f"{name}-{suffix}"
            file.write_bytes(b"previous")
            os.utime(file, (modified, modified))
        return self.backups / f"{name}-{suffixes[0]}"

    def test_retains_backup_sets_and_uses_secure_password_transport(self):
        for index in range(3):
            result = self.run_nas("-p", f"run-{index}")
            self.assertEqual(result.returncode, 0, result.stderr)
        sets = self.completed_sets()
        self.assertEqual(sets, ["run-1", "run-2"])
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()),
                         sorted(f"{prefix}-{suffix}" for prefix in sets for suffix in
                                ("database_binary.sql.gz", "images.tar.gz", "pages.xml.gz")))
        self.assertFalse((self.backups / "completed").exists())
        self.assertFalse((self.backups / ".mediawiki-nas.lock").exists())
        self.assertTrue(list((self.root / ".cache" / "mediawiki-backup").glob("*.lock")))
        args = self.rsync_log.read_bytes().split(b"\0")
        self.assertIn(b"--delete-delay", args)
        self.assertIn(b"--protect-args", args)
        self.assertIn(str(self.backups).encode() + b"/", args)
        self.assertIn(b"backup@nas.test:/mediawiki-backups/", args)
        self.assertNotIn(b"nas-test-only", self.rsync_log.read_bytes())
        ssh_args = self.ssh_log.read_bytes().split(b"\0")
        self.assertIn(b"StrictHostKeyChecking=yes", ssh_args)
        self.assertIn(b"PreferredAuthentications=password", ssh_args)
        self.assertFalse(list(self.backups.glob(".incomplete.*")))
        self.assertNotIn("nas-test-only", result.stdout + result.stderr)

    def test_keep_seven_includes_existing_flat_exports_and_combined_archives(self):
        for index in range(8):
            self.seed_set(f"2020-01-{index + 1:02d}",
                          combined=bool(index % 2), modified=1000 + index)
        result = self.run_nas(count="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.completed_sets(),
                         [f"2020-01-{index:02d}" for index in range(3, 9)] + ["test.prefix"])
        self.assertFalse(list(self.backups.glob("2020-01-01-*")))
        self.assertFalse(list(self.backups.glob("2020-01-02-*")))

    def test_repeated_prefix_preserves_existing_flat_backup_behavior(self):
        for _ in range(2):
            result = self.run_nas()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.completed_sets(), ["test.prefix"])
        self.assertEqual(len(list(self.backups.iterdir())), 3)

    def test_failed_backup_does_not_prune_or_sync(self):
        previous = self.seed_set("20200101T000000000000000Z-abcdefgh")
        result = self.run_nas(count="1", FAIL_COMMAND="mysqldump")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(previous.exists())
        self.assertFalse(self.rsync_log.exists())
        self.assertFalse(list(self.backups.glob(".incomplete.*")))
        self.assertNotIn(fixtures.READ_ONLY, self.settings.read_text())

    def test_module_destination_uses_rsync_password_file_and_existing_ssh_auth(self):
        (self.bin / "sshpass").unlink()
        result = self.run_nas("-r", "backup@nas.test::home/backup/")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.rsync_log.read_bytes().split(b"\0")
        self.assertIn(b"backup@nas.test::home/backup/", args)
        self.assertIn(f"--password-file={self.password_file}".encode(), args)
        self.assertIn(b"--delete-delay", args)
        self.assertNotIn(b"nas-test-only", self.rsync_log.read_bytes())
        self.assertFalse(self.sshpass_log.exists())
        ssh_args = self.ssh_log.read_bytes().split(b"\0")
        self.assertIn(b"StrictHostKeyChecking=yes", ssh_args)
        self.assertNotIn(b"PubkeyAuthentication=no", ssh_args)
        self.assertNotIn(b"PreferredAuthentications=password", ssh_args)

    def test_module_sync_failure_preserves_local_backup_and_exit_status(self):
        result = self.run_nas("-r", "backup@nas.test::home/backup/", FAIL_RSYNC="1")
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(len(self.completed_sets()), 1)
        self.assertIn("completed local backups are retained", result.stderr)

    def test_anonymous_module_uses_ssh_password_file_without_module_credentials(self):
        result = self.run_nas(
            "-r", "backup@nas.test::home/backup/", "-S", self.password_file,
            with_password_file=False, MODULE_ANONYMOUS="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.rsync_log.read_bytes().split(b"\0")
        self.assertIn(b"backup@nas.test::home/backup/", args)
        self.assertIn(b"--password-file=/dev/null", args)
        self.assertNotIn(f"--password-file={self.password_file}".encode(), args)
        self.assertTrue(self.sshpass_log.exists())
        self.assertNotIn(b"nas-test-only", self.rsync_log.read_bytes())
        ssh_args = self.ssh_log.read_bytes().split(b"\0")
        self.assertIn(b"PreferredAuthentications=password", ssh_args)
        self.assertIn(b"StrictHostKeyChecking=yes", ssh_args)
        self.assertNotIn("nas-test-only", result.stdout + result.stderr)

    def test_module_mode_can_supply_both_passwords_from_the_same_file(self):
        result = self.run_nas("-r", "backup@nas.test::home/backup/",
                              "-S", self.password_file)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.sshpass_log.exists())
        self.assertIn(f"--password-file={self.password_file}".encode(),
                      self.rsync_log.read_bytes().split(b"\0"))

    def test_invalid_ssh_password_options_fail_before_backup(self):
        result = self.run_nas("-S", self.password_file)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("-S is for module mode", result.stderr)
        self.assertFalse(self.client_args.exists())
        self.password_file.chmod(0o644)
        result = self.run_nas(
            "-r", "backup@nas.test::home/backup/", "-S", self.password_file,
            with_password_file=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.client_args.exists())

    @unittest.skipUnless(shutil.which("rsync"), "rsync is needed for the local protocol test")
    def test_real_rsync_module_transfer_and_retention_without_network(self):
        real_rsync = shutil.which("rsync")
        daemon_root = self.root / "module"
        destination = daemon_root / "backup"
        destination.mkdir(parents=True)
        (destination / "expired.txt").write_text("old")
        secrets = self.root / "synthetic-module-secrets"
        secrets.write_text("backup:nas-test-only\n")
        secrets.chmod(0o600)
        config = self.root / "rsyncd.conf"
        rsync = self.bin / "rsync"
        rsync.unlink()
        rsync.symlink_to(real_rsync)
        ssh = self.bin / "ssh"
        ssh.write_text("""#!/usr/bin/env python3
import os
import subprocess
import sys

args = sys.argv[1:]
command = args.index("rsync")
sys.exit(subprocess.run(
    [os.environ["REAL_RSYNC"], "--config=" + os.environ["RSYNC_DAEMON_CONFIG"],
     *args[command + 1:]],
).returncode)
""")
        cases = [
            (True, []),
            (True, ["-S", self.password_file]),
            (False, ["-S", self.password_file]),
            (False, []),
        ]
        for authenticated, ssh_options in cases:
            config.write_text(
                f"use chroot = no\nlog file = {self.root / 'rsync-daemon.log'}\n"
                f"[home]\npath = {daemon_root}\nread only = no\n"
                + (f"auth users = backup\nsecrets file = {secrets}\n"
                   if authenticated else ""))
            result = self.run_nas(
                "-r", "backup@nas.test::home/backup/", *ssh_options, count="1",
                with_password_file=authenticated,
                REAL_RSYNC=real_rsync, RSYNC_DAEMON_CONFIG=str(config),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            local = self.completed_sets()
            self.assertEqual(len(local), 1)
            self.assertEqual(sorted(p.name for p in destination.iterdir()),
                             sorted(p.name for p in self.backups.iterdir()))
            for file in self.backups.iterdir():
                self.assertEqual(file.read_bytes(),
                                 (destination / file.name).read_bytes())
        self.assertTrue(self.sshpass_log.exists())

        os.utime(self.backups, (123456789, 123456789))
        for file in self.backups.iterdir():
            os.utime(file, (234567890, 234567890))
        os.utime(destination, (345678901, 345678901))
        result = subprocess.run(
            ["bash", "-c",
             'source "$1"; BACKUP_DIR=$2; NAS_DEST=backup@nas.test::home/backup; '
             'MODULE_MODE=true; PASSWORD_FILE_SET=false; SSH_PASSWORD_FILE_SET=false; '
             'mirror_nas',
             "test", str(fixtures.ROOT / "backup-and-sync.sh"), str(self.backups)],
            env=dict(self.env, REAL_RSYNC=real_rsync, RSYNC_DAEMON_CONFIG=str(config)),
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(destination.stat().st_mtime_ns,
                            self.backups.stat().st_mtime_ns)
        for file in self.backups.iterdir():
            self.assertEqual((destination / file.name).stat().st_mtime_ns,
                             file.stat().st_mtime_ns)

    def test_failed_sync_keeps_completed_local_backup_and_returns_failure(self):
        result = self.run_nas(FAIL_RSYNC="1")
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(len(self.completed_sets()), 1)
        self.assertIn("completed local backups are retained", result.stderr)
        self.assertFalse(list(self.backups.glob(".incomplete.*")))

    def test_retention_failure_keeps_new_backup_and_skips_sync(self):
        previous = self.seed_set("20200101T000000000000000Z-abcdefgh")
        rm = self.bin / "rm"
        rm.write_text(rm.read_text().replace(
            'name=${0##*/}',
            'name=${0##*/}\n'
            'if [[ "$*" == *"20200101T000000000000000Z-abcdefgh"* ]]; then exit 21; fi'))
        result = self.run_nas(count="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(previous.exists())
        self.assertEqual(len(self.completed_sets()), 2)
        self.assertFalse(self.rsync_log.exists())
        self.assertIn("Retention failed", result.stderr)

    def test_retention_does_not_delete_unmanaged_files_or_symlinks(self):
        expired = self.seed_set("20200101T000000000000000Z-abcdefgh")
        unmanaged = self.backups / "notes"
        unmanaged.mkdir()
        outside = self.root / "outside"
        outside.write_bytes(b"outside")
        link = self.backups / "unmanaged-images.tar.gz"
        link.symlink_to(outside)
        legacy = self.backups / "legacy-backup.tar.gz"
        legacy.write_bytes(b"legacy")
        result = self.run_nas(count="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(expired.exists())
        self.assertTrue(unmanaged.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertEqual(legacy.read_bytes(), b"legacy")

    def test_overlapping_runs_do_not_backup_prune_or_sync(self):
        self.backups.mkdir()
        lock_id = hashlib.sha256(str(self.backups.resolve()).encode()).hexdigest()
        lock = self.root / ".cache" / "mediawiki-backup" / f"{lock_id}.lock"
        lock.parent.mkdir(parents=True)
        with lock.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_nas()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already running", result.stderr)
        self.assertFalse(self.client_args.exists())
        self.assertFalse(self.rsync_log.exists())

    def test_invalid_counts_destinations_and_password_files_fail_before_backup(self):
        cases = [
            ("-n", "0"), ("-n", "-1"), ("-n", "abc"),
            ("-r", "backup@nas.test:/"),
            ("-r", "backup@nas.test:/backups/../"),
            ("-r", "backup@nas.test:/backups;command"),
            ("-r", "backup@nas.test::home/"),
            ("-r", "backup@nas.test::home//"),
            ("-r", "backup@nas.test::home/../backups"),
            ("-r", "backup@nas.test::home/backup;command"),
            ("-P", ""),
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self.run_nas(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.client_args.exists())
        self.password_file.chmod(0o644)
        result = self.run_nas()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.client_args.exists())
        self.password_file.chmod(0o600)
        for contents in ("", "\n", "two\nlines\n"):
            with self.subTest(contents=contents):
                self.password_file.write_text(contents)
                result = self.run_nas()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.client_args.exists())

    def test_backup_flags_are_forwarded(self):
        result = self.run_nas("-s", "-c")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), [
            "test.prefix-mediawiki_backup.tar.gz",
        ])

    def test_interrupted_backup_does_not_prune_or_sync(self):
        previous = self.seed_set("20200101T000000000000000Z-abcdefgh")
        result = self.run_nas(count="1", SIGNAL_PARENT="mysqldump")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertTrue(previous.exists())
        self.assertFalse(self.rsync_log.exists())
        self.assertFalse(list(self.backups.glob(".incomplete.*")))


if __name__ == "__main__":
    unittest.main()
