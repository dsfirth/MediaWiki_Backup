import gzip
import io
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
READ_ONLY = "$wgReadOnly = 'Backup in progress.';"
SETTINGS = """<?php
$wgDBserver = "localhost";
$wgDBname = "wiki";
$wgDBuser = "wiki";
$wgDBpassword = "test-only";
"""


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mediawiki-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.wiki = self.root / "wiki with spaces"
        self.wiki.mkdir()
        (self.wiki / "maintenance").mkdir()
        (self.wiki / "images").mkdir()
        (self.wiki / "images" / "example.txt").write_text("image")
        self.settings = self.wiki / "LocalSettings.php"
        self.settings.write_text(SETTINGS + "?>\n")
        self.backups = self.root / "backups with spaces"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands.log"
        self.client_args = self.root / "client-args.log"
        self.options_paths = self.root / "options-paths.log"
        self.options_contents = self.root / "synthetic-options.log"
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        CALL_LOG=str(self.log), TMPDIR=str(self.root),
                        CLIENT_ARGS_LOG=str(self.client_args),
                        OPTIONS_PATH_LOG=str(self.options_paths),
                        OPTIONS_CONTENT_LOG=str(self.options_contents))
        real_tar = subprocess.check_output(
            ["sh", "-c", "command -v tar"], text=True).strip()
        real_rm = subprocess.check_output(
            ["sh", "-c", "command -v rm"], text=True).strip()
        stub = """#!/bin/bash
name=${0##*/}
printf '%s %s\\n' "$name" "$*" >> "$CALL_LOG"
if [ "$name" = mysql ] || [ "$name" = mysqldump ]; then
    if [[ "$1" != --defaults-extra-file=* ]]; then
        echo 'Client options file must be the first argument' >&2
        exit 40
    fi
    for argument in "$@"; do
        if [[ "$argument" == --password* || "$argument" == -p* ]]; then
            echo 'Password argument passed to a MySQL client' >&2
            exit 40
        fi
    done
    options=${1#*=}
    if [ ! -f "$options" ] || [ -L "$options" ] ||
        [ "$(stat -c %a -- "$options")" != 600 ]; then
        echo 'Client options file must exist with mode 600' >&2
        exit 40
    fi
    printf '%s\\0' "$name" "$@" '' >> "$CLIENT_ARGS_LOG"
    printf '%s\\n' "$options" >> "$OPTIONS_PATH_LOG"
    cat "$options" >> "$OPTIONS_CONTENT_LOG"
fi
if [ "$name" = mysql ]; then
    if [ -n "$SQL_LOG" ]; then
        cat >> "$SQL_LOG"
    else
        cat >/dev/null
    fi
fi
if [ "$FAIL_COMMAND" = "$name" ]; then
    exit 17
fi
if [ "$SIGNAL_PARENT" = "$name" ]; then
    kill -TERM "$PPID"
    exit 17
fi
case "$name" in
    mysqldump) printf '%s\\n' '-- Dump completed on test';;
    php) printf '%s\\n' '<mediawiki></mediawiki>';;
    tar)
        if [ "$FAIL_TAR_MODE" = "$1" ] &&
            { [ -z "$FAIL_TAR_PATH" ] || [[ "$*" == *"$FAIL_TAR_PATH"* ]]; }; then
            exit 18
        fi
        exec REAL_TAR "$@";;
    gunzip) exec gzip -dc "$@";;
    rm) exec REAL_RM "$@";;
    mktemp) exec REAL_MKTEMP "$@";;
esac
""".replace("REAL_TAR", real_tar).replace("REAL_RM", real_rm)
        real_mktemp = subprocess.check_output(
            ["sh", "-c", "command -v mktemp"], text=True).strip()
        stub = stub.replace("REAL_MKTEMP", real_mktemp)
        for command in ("mysqldump", "php", "mysql", "tar", "gunzip", "rm", "mktemp"):
            script = self.bin / command
            script.write_text(stub)
            script.chmod(0o700)

    def run_script(self, name, *args, **env):
        return subprocess.run(
            ["bash", str(ROOT / name), *map(str, args)],
            env=dict(self.env, **env), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def backup(self, *args, **env):
        return self.run_script("backup.sh", "-w", self.wiki,
                               "-d", self.backups, "-p", "test.prefix",
                               *args, **env)

    def restore(self, archive, destination, *args, **env):
        return self.run_script("restore.sh", "-a", archive,
                               "-w", destination, *args, **env)

    def assert_no_partial_backup(self):
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertNotIn(READ_ONLY, self.settings.read_text())
        self.assertTrue(self.settings.read_text().endswith("?>\n"))
        self.assert_options_removed()

    def assert_options_removed(self):
        if self.options_paths.exists():
            for path in self.options_paths.read_text().splitlines():
                self.assertFalse(Path(path).exists(), path)

    def make_archive(self, *, corrupt_sql=False, images_only=False,
                     missing_settings=False, missing_sql=False):
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as archive:
            content = (b"image" if images_only else
                       (SETTINGS + READ_ONLY + "\n").encode())
            member = tarfile.TarInfo(
                "images/example.txt" if images_only or missing_settings
                else "./LocalSettings.php")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        path = self.root / "test.prefix-mediawiki_backup.tar.gz"
        files = {
            "test.prefix-database_binary.sql.gz":
                b"not gzip" if corrupt_sql else gzip.compress(b"SELECT 1;\n"),
            "test.prefix-images.tar.gz" if images_only else
                "test.prefix-filesystem.tar.gz": inner.getvalue(),
        }
        if missing_sql:
            del files["test.prefix-database_binary.sql.gz"]
        with tarfile.open(path, "w:gz") as archive:
            for name, content in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        return path

    def assert_restore_failed(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(list(self.root.glob("mediawiki-restore.*")))
        self.assert_options_removed()

    def test_database_and_xml_pipeline_failures(self):
        for command in ("mysqldump", "php"):
            with self.subTest(command=command):
                result = self.backup(FAIL_COMMAND=command)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_partial_backup()

    def test_tar_export_and_combination_failures(self):
        for mode, args in (("--create", ()), ("--exclude-vcs", ("-c",)),
                           ("-zcf", ("-s",))):
            with self.subTest(mode=mode):
                result = self.backup(*args, FAIL_TAR_MODE=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_partial_backup()

    def test_interrupted_backup_restores_write_mode_and_cleans_up(self):
        result = self.backup(SIGNAL_PARENT="mysqldump")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assert_no_partial_backup()

    def test_cleanup_failure_is_reported_for_backup_and_restore(self):
        result = self.backup(FAIL_COMMAND="rm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Removing temporary backup files failed", result.stderr)
        archive = self.make_archive()
        result = self.restore(archive, self.root / "restored", FAIL_COMMAND="rm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Removing temporary restore files failed", result.stderr)

    def test_existing_backup_is_not_overwritten_on_export_failure(self):
        self.backups.mkdir()
        existing = self.backups / "test.prefix-database_binary.sql.gz"
        existing.write_bytes(b"previous backup")
        result = self.backup(FAIL_COMMAND="php")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.read_bytes(), b"previous backup")
        self.assertEqual(list(self.backups.iterdir()), [existing])

    def test_existing_read_only_mode_is_preserved(self):
        for failure in ("", "mysqldump"):
            with self.subTest(failure=failure):
                self.settings.write_text(SETTINGS + READ_ONLY + "\n?>\n")
                result = self.backup(FAIL_COMMAND=failure)
                self.assertEqual(result.returncode == 0, not failure)
                self.assertIn(READ_ONLY, self.settings.read_text())

    def test_separate_archives_are_published_only_on_success(self):
        result = self.backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), [
            "test.prefix-database_binary.sql.gz",
            "test.prefix-images.tar.gz",
            "test.prefix-pages.xml.gz",
        ])
        self.assertNotIn(READ_ONLY, self.settings.read_text())

    def test_complete_combined_backup_restores_successfully(self):
        result = self.backup("-s", "-c")
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.backups / "test.prefix-mediawiki_backup.tar.gz"
        self.assertEqual(list(self.backups.iterdir()), [archive])
        destination = self.root / "restored wiki"
        result = self.restore(archive, destination, "-d", "-u")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(READ_ONLY, (destination / "LocalSettings.php").read_text())
        self.assertEqual((destination / "images" / "example.txt").read_text(), "image")
        self.assertFalse(list(self.root.glob("mediawiki-restore.*")))
        self.assert_options_removed()
        arguments = self.client_args.read_bytes()
        self.assertNotIn(b"test-only", arguments)
        self.assertNotIn(b"--password", arguments)
        self.assertIn('password="test-only"\n', self.options_contents.read_text())
        self.assertIn('user="root"\n', self.options_contents.read_text())
        with tarfile.open(archive, "r:gz") as combined:
            self.assertEqual(sorted(combined.getnames()), [
                "test.prefix-database_binary.sql.gz",
                "test.prefix-filesystem.tar.gz",
                "test.prefix-pages.xml.gz",
            ])
            with tarfile.open(fileobj=combined.extractfile(
                    "test.prefix-filesystem.tar.gz"), mode="r:gz") as filesystem:
                self.assertFalse(any(".mysql-client." in name
                                     for name in filesystem.getnames()))

    def test_option_file_escapes_values_without_injecting_options(self):
        values = [
            "",
            " plain password ",
            "quotes\"' #;=[]$`",
            "back\\slash\\n\\s\\b",
            "line\nbreak\rwith\ttab\bbackspace",
            "x\"\n[client]\npassword=injected",
        ]
        escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b",
                   "\\": "\\", '"': '"'}
        for value in values:
            with self.subTest(value=value):
                result = subprocess.run(
                    ["bash", "-c",
                     'source "$1"; create_mysql_options "$2" "$3" "$4" "$5" '
                     '|| exit $?; printf "%s\\n" "$MYSQL_OPTIONS_FILE"',
                     "test", str(ROOT / "backup.sh"), str(self.root),
                     value, value, value],
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                options = Path(result.stdout.strip())
                self.assertEqual(options.stat().st_mode & 0o777, 0o600)
                lines = options.read_text().splitlines()
                self.assertEqual(len(lines), 4)
                self.assertEqual(lines[0], "[client]")
                for key, line in zip(("user", "password", "host"), lines[1:]):
                    self.assertTrue(line.startswith(f'{key}="'))
                    self.assertTrue(line.endswith('"'))
                    encoded = line[len(key) + 2:-1]
                    decoded = re.sub(r'\\(.)', lambda match: escapes[match[1]],
                                     encoded)
                    self.assertEqual(decoded, value)
                options.unlink()

    def test_root_password_file_keeps_password_out_of_arguments(self):
        archive = self.make_archive()
        password_file = self.root / "root password"
        password_file.write_text(" root\\test-only #;\t \n")
        password_file.chmod(0o600)
        result = self.restore(archive, self.root / "restored",
                              "-P", password_file, "-d", "-u")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"root\\test-only", self.client_args.read_bytes())
        self.assertNotIn("root\\test-only", result.stdout + result.stderr)
        self.assertEqual(self.options_contents.read_text().count(
            'password=" root\\\\test-only #;\\t "\n'), 5)
        self.assertEqual(password_file.read_text(), " root\\test-only #;\t \n")
        self.assert_options_removed()

    def test_invalid_root_password_files_stop_before_restore(self):
        archive = self.make_archive()
        password_file = self.root / "root-password"
        for mode, contents, extra in (
                (0o644, "test-root-only\n", ()),
                (0o600, "two\nlines\n", ()),
                (0o600, "test-root-only\n", ("-p", "test-root-only"))):
            with self.subTest(mode=mode, contents=contents, extra=extra):
                password_file.write_text(contents)
                password_file.chmod(mode)
                destination = self.root / "restored"
                result = self.restore(archive, destination,
                                      "-P", password_file, *extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(destination.exists())
                self.assertFalse(self.client_args.exists())
        password_link = self.root / "root-password-link"
        password_link.symlink_to(password_file)
        for path in (password_link, self.root / "missing-password", ""):
            with self.subTest(path=path):
                result = self.restore(archive, self.root / "restored", "-P", path)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.client_args.exists())

    def test_read_only_root_password_file_accepts_empty_and_unterminated_values(self):
        archive = self.make_archive()
        password_file = self.root / "root-password"
        for contents in ("", "test-root-only"):
            with self.subTest(contents=contents):
                if password_file.exists():
                    password_file.chmod(0o600)
                password_file.write_text(contents)
                password_file.chmod(0o400)
                self.options_contents.write_text("")
                result = self.restore(archive, self.root / "restored",
                                      "-P", password_file)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'password="{contents}"\n',
                              self.options_contents.read_text())
                self.assert_options_removed()

    def test_option_file_creation_failure_stops_before_client_calls(self):
        for script in ("backup", "restore"):
            with self.subTest(script=script):
                # Override only the credential-file allocation, not staging.
                command = self.bin / "mktemp"
                original = command.read_text()
                command.write_text(original.replace(
                    'name=${0##*/}',
                    'name=${0##*/}\n'
                    'if [[ "$*" == *".mysql-client."* ]]; then exit 19; fi'))
                try:
                    if script == "backup":
                        result = self.backup()
                        self.assert_no_partial_backup()
                    else:
                        result = self.restore(self.make_archive(),
                                              self.root / "restored")
                        self.assert_restore_failed(result)
                    self.assertEqual(result.returncode, 19)
                    self.assertFalse(self.client_args.exists())
                finally:
                    command.write_text(original)

    def test_corrupt_sql_is_rejected_before_filesystem_changes(self):
        archive = self.make_archive(corrupt_sql=True)
        destination = self.root / "restored"
        result = self.restore(archive, destination)
        self.assert_restore_failed(result)
        self.assertFalse((destination / "LocalSettings.php").exists())
        self.assertNotIn("mysql ", self.log.read_text())

    def test_missing_required_contents_are_rejected_before_restore(self):
        for missing in ("missing_settings", "missing_sql"):
            with self.subTest(missing=missing):
                archive = self.make_archive(**{missing: True})
                destination = self.root / "restored"
                result = self.restore(archive, destination)
                self.assert_restore_failed(result)
                self.assertFalse((destination / "LocalSettings.php").exists())
                self.assertNotIn("mysql ", self.log.read_text())

    def test_failed_import_does_not_enable_write_mode(self):
        for command in ("mysql", "gunzip"):
            with self.subTest(command=command):
                archive = self.make_archive()
                destination = self.root / f"restored-{command}"
                result = self.restore(archive, destination, FAIL_COMMAND=command)
                self.assert_restore_failed(result)
                self.assertIn(READ_ONLY, (destination / "LocalSettings.php").read_text())

    def test_interrupted_restore_keeps_read_only_mode_and_cleans_up(self):
        archive = self.make_archive()
        destination = self.root / "restored"
        result = self.restore(archive, destination, SIGNAL_PARENT="mysql")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assert_restore_failed(result)
        self.assertIn(READ_ONLY, (destination / "LocalSettings.php").read_text())

    def test_failed_database_creation_and_first_grant_stop_restore(self):
        for option in ("-d", "-u"):
            with self.subTest(option=option):
                self.log.write_text("")
                archive = self.make_archive()
                result = self.restore(archive, self.root / "restored",
                                      option, FAIL_COMMAND="mysql")
                self.assert_restore_failed(result)
                calls = [line for line in self.log.read_text().splitlines()
                         if line.startswith("mysql ")]
                self.assertEqual(len(calls), 1)

    def test_user_restoration_does_not_log_passwords(self):
        for failure in ("", "mysql"):
            with self.subTest(failure=failure):
                archive = self.make_archive()
                sql_log = self.root / "synthetic-sql.log"
                sql_log.write_text("")
                result = self.restore(
                    archive, self.root / "restored", "-u", "-p", "test-root-only",
                    FAIL_COMMAND=failure, SQL_LOG=str(sql_log),
                )
                self.assertEqual(result.returncode, 17 if failure else 0)
                output = result.stdout + result.stderr
                self.assertNotIn("test-only", output)
                self.assertNotIn("test-root-only", output)
                grants = [line for line in sql_log.read_text().splitlines()
                          if line.startswith("grant ")]
                self.assertEqual(len(grants), 1 if failure else 3)
                for grant in grants:
                    self.assertIn("identified by 'test-only';", grant)

    def test_archive_expansion_failure_stops_and_cleans_up(self):
        archive = self.make_archive()
        destination = self.root / "restored"
        result = self.restore(archive, destination, FAIL_TAR_MODE="-xzf")
        self.assert_restore_failed(result)
        self.assertFalse((destination / "LocalSettings.php").exists())
        self.assertNotIn("mysql ", self.log.read_text())

    def test_filesystem_extraction_failure_stops_before_import(self):
        archive = self.make_archive()
        result = self.restore(archive, self.root / "restored",
                              FAIL_TAR_MODE="-xzf",
                              FAIL_TAR_PATH="-filesystem.tar.gz")
        self.assert_restore_failed(result)
        self.assertNotIn("mysql ", self.log.read_text())

    def test_images_only_restore_requires_settings(self):
        archive = self.make_archive(images_only=True)
        destination = self.root / "restored"
        result = self.restore(archive, destination)
        self.assert_restore_failed(result)
        self.assertFalse((destination / "images").exists())
        (destination / "LocalSettings.php").write_text(SETTINGS)
        result = self.restore(archive, destination)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((destination / "images" / "example.txt").read_text(), "image")


if __name__ == "__main__":
    unittest.main()
