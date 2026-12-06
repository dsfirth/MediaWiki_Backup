import fcntl
import shutil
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
                        EXPECTED_NAS_PASSWORD="nas-test-only")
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
    if arg.startswith("--password-file="):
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

    def run_nas(self, *args, count="2", **env):
        return self.run_script(
            "backup-and-sync.sh", "-w", self.wiki, "-d", self.backups,
            "-n", count, "-r", "backup@nas.test:/mediawiki-backups",
            "-P", self.password_file, "-p", "test.prefix", *args, **env,
        )

    def completed_sets(self):
        return sorted(path for path in (self.backups / "completed").iterdir()
                      if path.is_dir() and not path.is_symlink())

    def seed_set(self, name):
        directory = self.backups / "completed" / name
        directory.mkdir(parents=True)
        (directory / ".mediawiki-backup-set").touch()
        (directory / "previous.tar.gz").write_bytes(b"previous")
        return directory

    def test_retains_backup_sets_and_uses_secure_password_transport(self):
        created = []
        for _ in range(3):
            result = self.run_nas()
            self.assertEqual(result.returncode, 0, result.stderr)
            created.append(self.completed_sets()[-1])
        sets = self.completed_sets()
        self.assertEqual(len(sets), 2)
        self.assertFalse(created[0].exists())
        self.assertEqual(sets, created[1:])
        for directory in sets:
            self.assertEqual(sorted(p.name for p in directory.iterdir()), [
                ".mediawiki-backup-set",
                "test.prefix-database_binary.sql.gz",
                "test.prefix-images.tar.gz",
                "test.prefix-pages.xml.gz",
            ])
        args = self.rsync_log.read_bytes().split(b"\0")
        self.assertIn(b"--delete-delay", args)
        self.assertIn(b"--protect-args", args)
        self.assertIn(str(self.backups / "completed").encode() + b"/", args)
        self.assertIn(b"backup@nas.test:/mediawiki-backups/", args)
        self.assertNotIn(b"nas-test-only", self.rsync_log.read_bytes())
        ssh_args = self.ssh_log.read_bytes().split(b"\0")
        self.assertIn(b"StrictHostKeyChecking=yes", ssh_args)
        self.assertIn(b"PreferredAuthentications=password", ssh_args)
        self.assertFalse(list(self.backups.glob(".incomplete.*")))
        self.assertNotIn("nas-test-only", result.stdout + result.stderr)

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
        config.write_text(
            f"use chroot = no\nlog file = {self.root / 'rsync-daemon.log'}\n"
            f"[home]\npath = {daemon_root}\nread only = no\n"
            f"auth users = backup\nsecrets file = {secrets}\n")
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
        for _ in range(2):
            result = self.run_nas(
                "-r", "backup@nas.test::home/backup/", count="1",
                REAL_RSYNC=real_rsync, RSYNC_DAEMON_CONFIG=str(config),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            local = self.completed_sets()
            self.assertEqual(len(local), 1)
            self.assertEqual(sorted(p.name for p in destination.iterdir()),
                             [local[0].name])
            for file in local[0].iterdir():
                self.assertEqual(file.read_bytes(),
                                 (destination / local[0].name / file.name).read_bytes())
        self.assertFalse(self.sshpass_log.exists())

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
        unmanaged = self.backups / "completed" / "20200101T000000000000001Z-abcdefgh"
        unmanaged.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / ".mediawiki-backup-set").touch()
        link = self.backups / "completed" / "20200101T000000000000002Z-abcdefgh"
        link.symlink_to(outside, target_is_directory=True)
        legacy = self.backups / "legacy-backup.tar.gz"
        legacy.write_bytes(b"legacy")
        result = self.run_nas(count="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(expired.exists())
        self.assertTrue(unmanaged.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())
        self.assertEqual(legacy.read_bytes(), b"legacy")

    def test_overlapping_runs_do_not_backup_prune_or_sync(self):
        self.backups.mkdir()
        lock = self.backups / ".mediawiki-nas.lock"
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
        self.assertEqual(sorted(p.name for p in self.completed_sets()[0].iterdir()), [
            ".mediawiki-backup-set", "test.prefix-mediawiki_backup.tar.gz",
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
