# SPDX-License-Identifier: GPL-2.0-only
"""scripts/hat-bench-setup.sh, run with stubs for sudo, apt, raspi-config and pip."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "hat-bench-setup.sh"
STUBS = {
    "id": '[ "$1" = -u ] && echo "${FAKE_UID:-1000}" || echo tester',
    "systemctl": 'exit "${FAKE_NO_STATION:-1}"',
    "sudo": 'echo "sudo $*" >> "$LOG"',
    "raspi-config": "exit 0",
    # clone: copy the working tree, so the test needs no network
    "git": 'echo "git $*" >> "$LOG"; [ "$1" != clone ] || cp -r "$FAKE_TREE" "$3"',
    # -m venv DIR: a python that is the real one, and a pip that installs nothing
    "python3": 'if [ "$1 $2" = "-m venv" ]; then mkdir -p "$3/bin";\n'
               'printf \'#!/bin/sh\\nexec "%s" "$@"\\n\' "$REAL_PY" > "$3/bin/python";\n'
               'printf \'#!/bin/sh\\n\' > "$3/bin/pip"; chmod +x "$3/bin/python" "$3/bin/pip";\n'
               'else exec "$REAL_PY" "$@"; fi',
}


class HatBenchSetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        stubs = self.tmp / "bin"
        stubs.mkdir()
        for name, body in STUBS.items():
            (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
            (stubs / name).chmod(0o755)
        tree = self.tmp / "tree"
        for d in ("station", "config"):
            shutil.copytree(ROOT / d, tree / d,
                            ignore=shutil.ignore_patterns("__pycache__", "config.yaml"))
        shutil.copy(ROOT / "requirements.txt", tree)
        self.log = self.tmp / "log"
        self.log.touch()
        self.env = {"PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(self.home),
                    "LOG": str(self.log), "FAKE_TREE": str(tree), "REAL_PY": sys.executable}
        self.repo = self.home / "polykybd-ctnd"
        self.cfg = self.repo / "config" / "config.yaml"

    def run_piped(self, **env):
        """As `curl ... | bash` runs it: the script on stdin."""
        with open(SCRIPT) as f:
            return subprocess.run(["bash"], stdin=f, env={**self.env, **env}, cwd=self.home,
                                  capture_output=True, text=True, timeout=60)

    def hat(self):
        import yaml
        return yaml.safe_load(self.cfg.read_text())["hat"]

    def test_fresh_install(self):
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Installed in", r.stdout)
        self.assertEqual(self.hat(), {"enabled": True, "max_keys": 10})
        self.assertEqual(self.cfg.stat().st_mode & 0o077, 0)
        self.assertEqual((self.repo / "venv" / "hat-requirements.txt").read_text().split(),
                         ["RPi.GPIO>=0.7", "pyyaml>=6.0"])
        self.assertIn("sudo raspi-config nonint do_i2c 0", self.log.read_text())
        # only the hat block changed
        example = (ROOT / "config" / "config.yaml.example").read_text()
        self.assertEqual(self.cfg.read_text(), example.replace("  enabled: false\n", "  enabled: true\n", 1))

    def test_second_run_keeps_config(self):
        self.assertEqual(self.run_piped().returncode, 0)
        text = self.cfg.read_text().replace("max_keys: 10", "max_keys: 4").replace("5000", "5050")
        self.cfg.write_text(text)
        (self.repo / ".git").mkdir()
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cfg.read_text(), text)
        self.assertIn("pull --ff-only", self.log.read_text())

    def test_config_without_hat_block(self):
        self.assertEqual(self.run_piped().returncode, 0)
        text = self.cfg.read_text()
        start, end = text.index("hat:\n"), text.index("# uhubctl")
        self.cfg.write_text(text[:start] + text[end:])
        (self.repo / ".git").mkdir()
        r = self.run_piped()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.hat(), {"enabled": True})

    def test_refuses_root(self):
        r = self.run_piped(FAKE_UID="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("without sudo", r.stderr)
        self.assertEqual(self.log.read_text(), "")

    def test_refuses_the_rig(self):
        r = self.run_piped(FAKE_NO_STATION="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("runs the station", r.stderr)
        self.assertEqual(self.log.read_text(), "")

    def test_partial_download_runs_nothing(self):
        text = SCRIPT.read_text()
        r = subprocess.run(["bash"], input=text[:text.rindex("main ")], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((r.stdout, self.log.read_text()), ("", ""))
        self.assertFalse(self.repo.exists())


if __name__ == "__main__":
    unittest.main()
