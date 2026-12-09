#!/usr/bin/env python3
"""Config resolution: explicit paths, a blank $ASC_CONFIG, and --config prefixes.

Run from anywhere:  python3 toolkit/test_config.py
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parent
ONE_PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged.pop("ASC_CONFIG", None)
    merged.update(env)
    return subprocess.run(
        [sys.executable, *argv], cwd=cwd, env=merged,
        text=True, capture_output=True,
    )


def _write(dirpath: Path, name: str, bundle: str) -> Path:
    path = dirpath / name
    path.write_text(json.dumps({"bundleId": bundle}))
    return path


class ConfigResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.nearest = _write(self.dir, "asc.json", "app.nearest")
        self.other = _write(self.dir, "other.json", "app.other")
        self.image = self.dir / "pixel.png"
        self.image.write_bytes(ONE_PIXEL)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _bundle(self, argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        script = textwrap.dedent("""\
            import sys
            sys.path.insert(0, sys.argv[1])
            # argv[0] is the program name. config_from_argv reads the rest.
            sys.argv = ["prog", *sys.argv[2:]]
            import asc_client
            print(asc_client.BUNDLE_ID or "")
            print(asc_client._CONFIG_ERROR or "")
        """)
        return _run(["-c", script, str(TOOLKIT), *argv], cwd=self.dir, env=env or {})

    def test_blank_asc_config_uses_nearest_asc_json(self) -> None:
        result = self._bundle(["status.py"], {"ASC_CONFIG": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "app.nearest")

    def test_whitespace_asc_config_is_unset(self) -> None:
        result = self._bundle(["status.py"], {"ASC_CONFIG": "   "})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "app.nearest")

    def test_empty_config_flag_does_not_fall_through(self) -> None:
        result = self._bundle(
            ["status.py", "--config="],
            {"ASC_CONFIG": str(self.other)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        bundle, error = result.stdout.splitlines()
        self.assertEqual(bundle, "")
        self.assertEqual(error, "project config not found: (empty path)")

    def test_missing_explicit_file_does_not_select_nearest(self) -> None:
        missing = self.dir / "missing.json"
        result = self._bundle(["status.py"], {"ASC_CONFIG": str(missing)})
        self.assertEqual(result.returncode, 0, result.stderr)
        bundle, error = result.stdout.splitlines()
        self.assertEqual(bundle, "")
        self.assertIn("project config not found:", error)
        self.assertIn(str(missing), error)

    def test_short_config_prefix_loads_named_file(self) -> None:
        for flag in ("--conf", "--c", "--config"):
            with self.subTest(flag=flag):
                result = self._bundle([flag, "other.json"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[0], "app.other")

    def test_create_is_not_a_config_prefix(self) -> None:
        result = self._bundle(["--create", "1.2"], {"ASC_CONFIG": str(self.other)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "app.other")

    def test_status_rejects_unknown_file_for_short_flag(self) -> None:
        missing = self.dir / "missing.json"
        result = _run(
            [str(TOOLKIT / "status.py"), "--conf", str(missing), "--help"],
            cwd=self.dir, env={},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("project config not found:", result.stderr)
        self.assertNotIn("usage:", result.stdout)

    def test_version_ambiguous_short_flag_stays_an_argparse_error(self) -> None:
        result = _run(
            [str(TOOLKIT / "version.py"), "--c", "1.2"],
            cwd=self.dir, env={},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ambiguous option", result.stderr)
        self.assertNotIn("project config not found", result.stderr)

    def test_version_unique_prefix_loads_named_file(self) -> None:
        missing = self.dir / "missing.json"
        result = _run(
            [str(TOOLKIT / "version.py"), "--conf", str(missing)],
            cwd=self.dir, env={},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("project config not found:", result.stderr)
        self.assertIn(str(missing), result.stderr)

    def test_images_commands_ignore_stale_asc_config(self) -> None:
        env = {"ASC_CONFIG": str(self.dir / "missing.json")}
        check = _run(
            [str(TOOLKIT / "images.py"), "check", str(self.image)],
            cwd=self.dir, env=env,
        )
        self.assertEqual(check.returncode, 1, check.stderr + check.stdout)
        self.assertIn("pixel.png", check.stdout)
        self.assertIn("no known canvas", check.stdout)
        self.assertNotIn("project config not found", check.stderr + check.stdout)

        flatten = _run(
            [str(TOOLKIT / "images.py"), "flatten", str(self.image)],
            cwd=self.dir, env=env,
        )
        self.assertEqual(flatten.returncode, 0, flatten.stderr)
        self.assertIn("pixel.png", flatten.stdout)
        self.assertNotIn("project config not found", flatten.stderr)

        fitted = self.dir / "fitted"
        fit = _run(
            [str(TOOLKIT / "images.py"), "fit", "--size", "10x10",
             str(self.image), str(fitted)],
            cwd=self.dir, env=env,
        )
        self.assertEqual(fit.returncode, 0, fit.stderr)
        self.assertIn("pixel.png", fit.stdout)
        self.assertTrue((fitted / "pixel.png").is_file())
        self.assertNotIn("project config not found", fit.stderr)

    def test_listing_still_stops_when_explicit_config_is_missing(self) -> None:
        missing = self.dir / "missing.json"
        result = _run(
            [str(TOOLKIT / "listing.py"), "--help"],
            cwd=self.dir, env={"ASC_CONFIG": str(missing)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("project config not found:", result.stderr)
        self.assertNotIn("usage:", result.stdout)


if __name__ == "__main__":
    unittest.main()
