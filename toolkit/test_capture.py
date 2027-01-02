#!/usr/bin/env python3
"""capture_simctl.sh: what it accepts from a shots file, with stand-ins for simctl.

Skipped where zsh is missing (the Linux CI jobs); the macOS job runs it.

Run from anywhere:  python3 toolkit/test_capture.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "capture_simctl.sh"
UDID = "00000000-0000-0000-0000-000000000000"


@unittest.skipUnless(shutil.which("zsh"), "needs zsh")
class CaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.shots = self.root / "shots"
        for folder in ("shots/hooks", "bin", "My.app"):
            (self.root / folder).mkdir(parents=True)
        self.log, self.ran = self.root / "xcrun.log", self.root / "hook.ran"
        self.tool("xcrun", f'echo "$@" >> "{self.log}"')
        self.tool("sleep", ":")
        self.tool("sips", ":")
        for hook in ("shots/swap.sh", "shots/hooks/deep.sh", "outside.sh"):
            (self.root / hook).write_text(f'echo {hook} "$UDID" >> "{self.ran}"\n')

    def tool(self, name: str, body: str) -> None:
        path = self.root / "bin" / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def capture(self, text: str) -> subprocess.CompletedProcess[str]:
        (self.shots / "shots.txt").write_text(text)
        return subprocess.run(
            ["zsh", str(SCRIPT), UDID, "out", "shots/shots.txt", "My.app"],
            cwd=self.root, text=True, capture_output=True, timeout=30,
            env={**os.environ, "BUNDLE_ID": "app.test",
                 "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"})

    def test_captures_shots_and_runs_hooks(self) -> None:
        result = self.capture("# list\n01-hero 6 -screen home\n\n@hook swap.sh  # between\n"
                              "@hook hooks/deep.sh\n02_b.c 0.5\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log.read_text()
        self.assertIn(f"launch {UDID} app.test -screen home", log)
        self.assertIn("out/01-hero.png", log)
        self.assertIn("out/02_b.c.png", log)
        self.assertEqual(self.ran.read_text(),
                         f"shots/swap.sh {UDID}\nshots/hooks/deep.sh {UDID}\n")
        self.assertIn(f"hook: {self.shots / 'swap.sh'}", result.stdout)

    def test_a_linked_shots_file_uses_the_folder_it_is_in(self) -> None:
        (self.shots / "shots.txt").symlink_to(self.root / "shared.txt")
        result = self.capture("@hook swap.sh\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bad_lines_stop_before_anything_runs(self) -> None:
        (self.shots / "link.sh").symlink_to(self.root / "outside.sh")
        for line, why in (
            ("../../evil 6", "shot name"), ("/tmp/evil 6", "shot name"),
            ("02-b", "settle"), ("02-b -screen home", "settle"), ("02-b 6x", "settle"),
            ("@hook ../outside.sh", "outside"), (f"@hook {self.root}/outside.sh", "outside"),
            ("@hook link.sh", "outside"), ("@hook missing.sh", "no such hook"),
            ("@hook", "no such hook"),
        ):
            with self.subTest(line):
                result = self.capture(f"01-ok 1\n@hook swap.sh\n{line}\n")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(why, result.stderr)
                self.assertFalse(self.log.exists())
                self.assertFalse(self.ran.exists())


if __name__ == "__main__":
    unittest.main()
