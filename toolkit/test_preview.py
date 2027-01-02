#!/usr/bin/env python3
"""make_preview.sh: input checks and its exit status, with stand-ins for ffmpeg.

Skipped where zsh is missing (the Linux CI jobs); the macOS job runs it.

Run from anywhere:  python3 toolkit/test_preview.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "make_preview.sh"


@unittest.skipUnless(shutil.which("zsh"), "needs zsh")
class PreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        (self.dir / "take.mov").write_bytes(b"x")
        self.log = self.dir / "ffmpeg.log"
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.tool("ffmpeg", f"import sys; open({str(self.log)!r}, 'a').write(' '.join(sys.argv) + '\\n')")
        self.probe(duration=20)

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)

    def probe(self, duration: float) -> None:
        info = {"format": {"duration": str(duration), "size": "1000"}, "streams": [
            {"codec_type": "video", "codec_name": "h264", "profile": "High", "level": 40,
             "width": 886, "height": 1920, "r_frame_rate": "30/1"},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2}]}
        self.tool("ffprobe", f"print({json.dumps(info)!r})")

    def encode(self, *argv: str, **env: str) -> subprocess.CompletedProcess[str]:
        clean = {k: v for k, v in os.environ.items() if k not in ("CANVAS", "PAD_COLOR")}
        return subprocess.run(
            ["zsh", str(SCRIPT), *argv], cwd=self.dir, text=True, capture_output=True,
            env={**clean, "PATH": f"{self.bin}:{os.environ['PATH']}", **env})

    def test_conforming_video_succeeds(self) -> None:
        result = self.encode("take.mov", "out.mp4", "1.5", "20")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("FAIL", result.stdout)

    def test_failed_check_fails_the_command(self) -> None:
        self.probe(duration=5)
        result = self.encode("take.mov", "out.mp4")
        self.assertIn("FAIL  15-30s", result.stdout)
        self.assertEqual(result.returncode, 1)

    def test_bad_values_stop_before_ffmpeg(self) -> None:
        for argv, env, name in (
            ((), {"CANVAS": "886x1920,drawtext=textfile=x"}, "CANVAS"),
            ((), {"PAD_COLOR": "0xFFFFFF,movie=x"}, "PAD_COLOR"),
            (("out.mp4", "-f"), {}, "start-seconds"),
            (("out.mp4", "0", "20;x"), {}, "duration-seconds"),
        ):
            with self.subTest(name):
                result = self.encode("take.mov", *argv, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                self.assertFalse(self.log.exists())

    def test_output_starting_with_a_dash_is_a_file(self) -> None:
        result = self.encode("take.mov", "-out.mp4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.log.read_text().splitlines()[0].endswith(" ./-out.mp4"))


if __name__ == "__main__":
    unittest.main()
