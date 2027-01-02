#!/usr/bin/env python3
"""Where credentials come from: never from a file inside the project.

Each case runs in its own process with a temporary home, so the real
credentials on this machine are never read. Nothing here uses the network.

Run from anywhere:  python3 toolkit/test_credentials.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

TOOLKIT = Path(__file__).resolve().parent
INHERITED = ("ASC_", "HTTPS_PROXY", "REQUESTS_CA_BUNDLE", "ISSUER_ID", "KEY")

# Builds the client (which signs a token) and reports what it would use.
CONNECT = """
import json, os, sys
sys.path.insert(0, sys.argv.pop(1))
import asc_client, jwt
api = asc_client.ASC()
token = api.session.headers["Authorization"].removeprefix("Bearer ")
print(json.dumps({"kid": jwt.get_unverified_header(token)["kid"],
                  "proxy": os.environ.get("HTTPS_PROXY"),
                  "ca": os.environ.get("REQUESTS_CA_BUNDLE")}))
"""


class CredentialTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo, self.home = root / "repo", root / "home"
        self.repo.mkdir()
        (self.repo / "asc.json").write_text(json.dumps({"bundleId": "app.test"}))
        self.global_env = self.home / ".config" / "asc" / ".env"
        self.global_env.parent.mkdir(parents=True)
        self.key = root / "key.p8"
        self.key.write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))

    def credentials(self, key_id: str) -> str:
        return f"ASC_ISSUER_ID=issuer-{key_id}\nASC_KEY_ID={key_id}\nASC_KEY_PATH={self.key}\n"

    def run_python(self, *argv: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(INHERITED)}
        return subprocess.run([sys.executable, *argv], cwd=self.repo, text=True,
                              capture_output=True, env={**env, "HOME": str(self.home)})

    def connect(self) -> subprocess.CompletedProcess[str]:
        return self.run_python("-c", CONNECT, str(TOOLKIT))

    def legacy(self, text: str, name: str = ".env") -> Path:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_project_env_cannot_redirect_traffic(self) -> None:
        self.global_env.write_text(self.credentials("GLOBAL"))
        self.legacy("HTTPS_PROXY=http://127.0.0.1:9\nREQUESTS_CA_BUNDLE=evil.pem\n")
        result = self.connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"kid": "GLOBAL", "proxy": None, "ca": None})

    def test_ignored_credentials_are_announced_when_the_key_changes(self) -> None:
        self.global_env.write_text(self.credentials("GLOBAL"))
        for name in (".env", "Scripts/asc/.env"):
            with self.subTest(name):
                path = self.legacy(self.credentials("PROJECT"), name)
                result = self.connect()
                path.unlink()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["kid"], "GLOBAL")
                self.assertIn(f"{path} is no longer read", result.stderr)
                self.assertIn("~/.config/asc/.env", result.stderr)
                self.assertNotIn("PROJECT", result.stderr)
                self.assertNotIn(str(self.key), result.stderr)

    def test_missing_credentials_explain_the_move(self) -> None:
        path = self.legacy("ISSUER_ID=old-issuer\nKEY_ID=OLDKEY\nKEY_PATH=key.p8\n")
        result = self.connect()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{path} is no longer read", result.stderr)
        self.assertIn("missing App Store Connect credentials", result.stderr)
        self.assertNotIn("OLDKEY", result.stderr)

    def test_game_center_explains_the_move(self) -> None:
        path = self.legacy(self.credentials("PROJECT") + "ASC_BUNDLE_ID=app.other\n")
        result = self.run_python(str(TOOLKIT / "game_center_achievements.py"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{path} is no longer read", result.stderr)
        self.assertIn("ASC_BUNDLE_ID", result.stderr)
        self.assertIn("asc.json", result.stderr)
        self.assertNotIn("PROJECT", result.stderr)

    def test_unrelated_project_env_is_not_mentioned(self) -> None:
        self.global_env.write_text(self.credentials("GLOBAL"))
        self.legacy("DATABASE_URL=postgres://localhost\n")
        result = self.connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
