"""install.sh against a private prefix: install, upgrade, a failed upgrade, uninstall."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.scratch import scratch_root

REPO = Path(__file__).resolve().parents[1]
SCRATCH = scratch_root("install")


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="install-", dir=str(SCRATCH)))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.prefix = self.root / "prefix"
        self.libdir = self.prefix / "lib" / "afd"
        self.package = self.libdir / "afd"
        self.launcher = self.prefix / "bin" / "afd"

    def environment(self, path=""):
        environment = dict(os.environ, PREFIX=str(self.prefix), HOME=str(self.root))
        environment.pop("BINDIR", None)
        environment["PATH"] = path + environment["PATH"]
        return environment

    def install(self, *arguments, path=""):
        return subprocess.run([str(REPO / "install.sh"), *arguments], env=self.environment(path),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

    def snapshot(self, path):
        if not path.exists():
            return None
        entries = {}
        for item in sorted(path.rglob("*")):
            rel = item.relative_to(path).as_posix()
            if item.is_symlink():
                entries[rel] = ("link", os.readlink(item))
            elif item.is_dir():
                entries[rel] = ("dir",)
            else:
                entries[rel] = ("file", item.read_bytes())
        return entries

    def leftovers(self):
        return sorted(item.name for item in (self.prefix / "lib").iterdir() if item.name != "afd")

    def test_install_upgrade_and_uninstall(self):
        self.assertEqual(self.install().returncode, 0)
        (self.package / "stale.py").write_text("", encoding="utf-8")
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse((self.package / "stale.py").exists())
        self.assertEqual(self.leftovers(), [])
        version = subprocess.run([str(self.launcher), "--version"], stdout=subprocess.PIPE)
        self.assertEqual(version.returncode, 0)
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertFalse(self.launcher.exists() or self.package.exists())

    def test_a_failed_upgrade_keeps_the_installation(self):
        self.assertEqual(self.install().returncode, 0)
        (self.package / "installed-before").write_text("", encoding="utf-8")
        # An mv that refuses the last step, putting the launcher in place.
        tools = self.root / "tools"
        tools.mkdir()
        fake = tools / "mv"
        fake.write_text('#!/bin/sh\n[ "$1" = -f ] && exit 1\nexec %s "$@"\n' % shutil.which("mv"),
                        encoding="utf-8")
        fake.chmod(0o755)
        self.assertNotEqual(self.install(path=str(tools) + os.pathsep).returncode, 0)
        self.assertTrue((self.package / "installed-before").exists())
        self.assertEqual(self.leftovers(), [])

    def test_check_before_install(self):
        before = self.snapshot(self.root)
        result = self.install("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not installed: %s\n" % self.launcher, result.stdout)
        self.assertIn("not installed: %s\n" % self.libdir, result.stdout)
        self.assertNotIn("missing required tools", result.stdout)
        self.assertNotIn("optional tools not installed", result.stdout)
        self.assertEqual(self.snapshot(self.root), before)

    def test_check_after_install(self):
        self.assertEqual(self.install().returncode, 0)
        (self.package / "__pycache__").mkdir()
        (self.package / "__pycache__" / "cli.cpython-314.pyc").write_bytes(b"x")
        (self.package / "ignored.pyo").write_bytes(b"y")
        before = self.snapshot(self.root)
        result = self.install("--check")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "up to date: %s\n" % self.launcher)
        self.assertEqual(self.snapshot(self.root), before)

    def test_check_after_installed_file_is_edited(self):
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.install("--check").returncode, 0)
        edited = self.package / "cli.py"
        edited.write_text(edited.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        result = self.install("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("outdated: %s\n" % self.libdir, result.stdout)

    def test_check_after_extra_stale_file_is_added(self):
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.install("--check").returncode, 0)
        stale = self.package / "stale.py"
        stale.write_text("", encoding="utf-8")
        result = self.install("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("outdated: %s\n" % self.libdir, result.stdout)

    def test_check_after_launcher_is_altered(self):
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.install("--check").returncode, 0)
        text = self.launcher.read_text(encoding="utf-8")
        self.launcher.write_text(text + "# altered\n", encoding="utf-8")
        result = self.install("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("outdated: %s\n" % self.launcher, result.stdout)
        self.launcher.write_text(text, encoding="utf-8")
        self.launcher.chmod(0o644)
        result = self.install("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("outdated: %s\n" % self.launcher, result.stdout)

    def test_dry_run_install_creates_nothing(self):
        before = self.snapshot(self.root)
        result = self.install("--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("would install %s\n" % self.launcher, result.stdout)
        self.assertIn("would install %s\n" % self.libdir, result.stdout)
        self.assertFalse(self.prefix.exists())
        self.assertEqual(self.snapshot(self.root), before)

    def test_dry_run_upgrade_changes_nothing(self):
        self.assertEqual(self.install().returncode, 0)
        (self.package / "stale.py").write_text("stale\n", encoding="utf-8")
        before = self.snapshot(self.prefix)
        result = self.install("--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("would replace %s\n" % self.launcher, result.stdout)
        self.assertIn("would replace %s\n" % self.libdir, result.stdout)
        self.assertEqual(self.snapshot(self.prefix), before)
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse((self.package / "stale.py").exists())

    def test_dry_run_uninstall_changes_nothing(self):
        self.assertEqual(self.install().returncode, 0)
        before = self.snapshot(self.root)
        result = self.install("--uninstall", "--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("would remove %s\n" % self.launcher, result.stdout)
        self.assertIn("would remove %s\n" % self.libdir, result.stdout)
        self.assertEqual(self.snapshot(self.root), before)
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertFalse(self.launcher.exists() or self.libdir.exists())
        result = self.install("--dry-run", "--uninstall")
        self.assertEqual(result.returncode, 0)
        self.assertIn("not installed: %s\n" % self.launcher, result.stdout)
        self.assertIn("not installed: %s\n" % self.libdir, result.stdout)

    def test_dry_run_refuses_foreign_launcher(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
        self.launcher.chmod(0o755)
        before = self.snapshot(self.root)
        result = self.install("--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to overwrite %s" % self.launcher, result.stdout)
        self.assertEqual(self.snapshot(self.root), before)
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "#!/bin/sh\necho foreign\n")

    def test_usage_errors(self):
        cases = (("--check", "--dry-run"), ("--check", "--uninstall"), ("--check", "--check"),
                 ("-u", "--uninstall"), ("--chec",))
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = subprocess.run([str(REPO / "install.sh"), *arguments], env=self.environment(),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        universal_newlines=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertFalse(self.prefix.exists())
        self.assertEqual(self.install("--help").returncode, 0)


if __name__ == "__main__":
    unittest.main()
