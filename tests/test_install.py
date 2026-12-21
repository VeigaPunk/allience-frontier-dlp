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
        self.package = self.prefix / "lib" / "afd" / "afd"
        self.launcher = self.prefix / "bin" / "afd"

    def install(self, *arguments, path=""):
        environment = dict(os.environ, PREFIX=str(self.prefix), HOME=str(self.root))
        environment.pop("BINDIR", None)
        environment["PATH"] = path + environment["PATH"]
        return subprocess.run([str(REPO / "install.sh"), *arguments], env=environment,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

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


if __name__ == "__main__":
    unittest.main()
