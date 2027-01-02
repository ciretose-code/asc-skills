#!/usr/bin/env python3
"""Where credentials come from, and moving old ones into the macOS Keychain.

Each case runs in its own process with a temporary home and its own keychain
file, so the real credentials on this machine are never read or changed, and
App Store Connect is replaced by a canned answer.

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

# Runs auth.py with Apple's answer, and optionally the platform, replaced.
AUTH = """
import sys
sys.path.insert(0, sys.argv.pop(1))
status, sys.platform = int(sys.argv.pop(1)), sys.argv.pop(1)
import requests
def answer(session, method, url, **kwargs):
    assert url.startswith("https://api.appstoreconnect.apple.com/") and method == "GET", url
    response = requests.Response()
    response.status_code, response._content = status, b'{"data": []}'
    return response
requests.Session.request = answer
import auth
auth.main()
"""


class CredentialCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.home = self.root / "repo", self.root / "home"
        self.repo.mkdir()
        (self.repo / "asc.json").write_text(json.dumps({"bundleId": "app.test"}))
        self.global_env = self.home / ".config" / "asc" / ".env"
        self.global_env.parent.mkdir(parents=True)
        self.old_files = (self.global_env, self.repo / ".env",
                          self.repo / "Scripts" / "asc" / ".env")
        self.keychain = self.root / "test.keychain-db"
        self.key = self.new_key("key.p8")

    def new_key(self, name: str) -> Path:
        path = self.root / name
        path.write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        return path

    def variables(self, key_id: str) -> dict:
        return {"ASC_ISSUER_ID": f"issuer-{key_id}", "ASC_KEY_ID": key_id,
                "ASC_KEY_PATH": str(self.key)}

    def old(self, path: Path, key_id: str, extra: str = "") -> Path:
        return self.write(path, "".join(f"{k}={v}\n" for k, v in self.variables(key_id).items())
                          + extra)

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_python(self, *argv: str, **variables: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(INHERITED)}
        result = subprocess.run(
            [sys.executable, *argv], cwd=self.repo, text=True, capture_output=True,
            stdin=subprocess.DEVNULL, timeout=30,
            env={**env, "HOME": str(self.home), "ASC_KEYCHAIN": str(self.keychain), **variables})
        for secret in self.root.glob("*.p8"):
            body = secret.read_text().splitlines()[1]
            self.assertNotIn(body, result.stdout + result.stderr)
        return result

    def connect(self, **variables: str) -> subprocess.CompletedProcess[str]:
        return self.run_python("-c", CONNECT, str(TOOLKIT), **variables)

    def auth(self, *argv: str, status: int = 200, platform: str = sys.platform,
             **variables: str) -> subprocess.CompletedProcess[str]:
        return self.run_python("-c", AUTH, str(TOOLKIT), str(status), platform, *argv, **variables)

    def assertUses(self, key_id: str, **variables: str) -> None:
        result = self.connect(**variables)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["kid"], key_id)


class SourceTests(CredentialCase):
    def test_env_files_cannot_redirect_traffic(self) -> None:
        for path in self.old_files:
            self.write(path, "HTTPS_PROXY=http://127.0.0.1:9\nREQUESTS_CA_BUNDLE=evil.pem\n")
        result = self.connect(**self.variables("SHELL"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"kid": "SHELL", "proxy": None, "ca": None})
        self.assertEqual(result.stderr, "")  # nothing to say about unrelated files

    def test_old_files_are_not_used_and_the_move_is_explained(self) -> None:
        for path in self.old_files:
            with self.subTest(path.relative_to(self.root)):
                self.old(path, "OLDKEY")
                missing, found = self.connect(), self.connect(**self.variables("SHELL"))
                path.unlink()
                self.assertNotEqual(missing.returncode, 0)
                self.assertIn("missing App Store Connect credentials", missing.stderr)
                self.assertEqual(json.loads(found.stdout)["kid"], "SHELL")
                for result in (missing, found):
                    self.assertIn(f"{path} is no longer read", result.stderr)
                    self.assertIn("--migrate", result.stderr)
                    self.assertNotIn("OLDKEY", result.stderr)

    def test_game_center_explains_the_move(self) -> None:
        path = self.old(self.repo / ".env", "OLDKEY", "ASC_BUNDLE_ID=app.other\n")
        result = self.run_python(str(TOOLKIT / "game_center_achievements.py"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{path} is no longer read", result.stderr)
        self.assertIn('set "bundleId" in asc.json', result.stderr)

    def test_unprefixed_variables_are_ignored(self) -> None:
        bare = {k.removeprefix("ASC_"): v for k, v in self.variables("BARE").items()}
        result = self.connect(**bare)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing App Store Connect credentials", result.stderr)

    def test_incomplete_environment_names_what_is_missing(self) -> None:
        result = self.connect(ASC_KEY_ID="SHELL")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ASC_ISSUER_ID, ASC_KEY_PATH", result.stderr)

    def test_check(self) -> None:
        good = self.auth("--check", **self.variables("SHELL"))
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("environment", good.stdout)
        self.assertNotIn("SHELL", good.stdout)
        bad = self.auth("--check", status=401, **self.variables("SHELL"))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("401", bad.stderr)
        none = self.auth("--check")
        self.assertNotEqual(none.returncode, 0)
        self.assertIn("missing App Store Connect credentials", none.stderr)

    def test_storing_needs_a_mac(self) -> None:
        self.old(self.global_env, "OLDKEY")
        result = self.auth("--migrate", platform="linux")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ASC_ISSUER_ID", result.stderr)


@unittest.skipUnless(sys.platform == "darwin", "the Keychain is macOS only")
class KeychainTests(CredentialCase):
    def setUp(self) -> None:
        super().setUp()
        self.security("create-keychain", "-p", "x", str(self.keychain))
        self.addCleanup(self.security, "delete-keychain", str(self.keychain))
        self.security("unlock-keychain", "-p", "x", str(self.keychain))

    def security(self, *argv: str) -> None:
        subprocess.run(["/usr/bin/security", *argv], check=True, capture_output=True, timeout=20)

    def ok(self, result: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def refused(self, result: subprocess.CompletedProcess[str]) -> str:
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stderr

    def test_a_stored_key_works_without_its_file(self) -> None:
        downloaded = self.key.rename(self.root / "AuthKey_NEWKEY.p8")
        self.ok(self.auth("--store", str(downloaded), "--issuer-id", "issuer"))
        downloaded.rename(self.root / "moved.p8")
        self.assertUses("NEWKEY")
        self.assertIn("Keychain", self.ok(self.auth("--check")))
        self.key = self.root / "moved.p8"
        self.assertUses("SHELL", **self.variables("SHELL"))  # the environment wins

    def test_a_file_that_is_not_a_key_is_refused(self) -> None:
        for name, text in (("junk", "not a key"),
                           ("cut", "-----BEGIN PRIVATE KEY-----\nMIGH\n-----END PRIVATE KEY-----\n")):
            with self.subTest(name):
                path = self.write(self.root / f"{name}.txt", text)
                err = self.refused(self.auth("--store", str(path), "--issuer-id", "i", "--key-id", "k"))
                self.assertIn("not a valid App Store Connect private key", err)
                self.assertNotIn("Traceback", err)

    def test_migrates_every_old_location(self) -> None:
        for path in self.old_files:
            with self.subTest(path.relative_to(self.root)):
                before = self.old(path, "OLDKEY").read_text()
                out = self.ok(self.auth("--migrate"))
                self.assertIn(str(path), out)
                self.assertIn(str(self.key), out)
                self.assertEqual(path.read_text(), before)  # never deletes or edits
                self.assertTrue(self.key.exists())
                path.unlink()
                self.assertUses("OLDKEY")

    def test_migrates_every_old_format(self) -> None:
        pem = self.key.read_text()
        (self.repo / "keys").mkdir()
        (self.repo / "keys" / "k.p8").write_text(pem)
        escaped = pem.replace("\n", "\\n")
        for index, text in enumerate((
            "ISSUER_ID=i\nKEY_ID={id}\nKEY_PATH=keys/k.p8\n",
            "ISSUER_ID=i\nKEY_ID={id}\nKEY=" + f'"{pem}"\n',
            "ASC_ISSUER_ID='i' \nexport ASC_KEY_ID=\"{id}\"  # note\nASC_KEY=" + f'"{escaped}"\n',
            "ASC_ISSUER_ID = i # note\nASC_KEY_ID={id}\nASC_KEY_PATH=" + f"{escaped}\n",
            "ASC_ISSUER_ID=i\r\nASC_KEY_ID={id}\r\nASC_KEY_PATH=${HOME}/../key.p8\r\n",
        )):
            with self.subTest(text.splitlines()[-1][:40], index=index):
                self.write(self.repo / ".env", text.replace("{id}", f"FORMAT{index}"))
                self.ok(self.auth("--migrate", "--replace"))
                self.assertUses(f"FORMAT{index}")

    def test_a_rejected_key_is_not_stored(self) -> None:
        self.old(self.global_env, "OLDKEY")
        self.assertIn("401", self.refused(self.auth("--migrate", status=401)))
        self.assertIn("missing", self.refused(self.connect()))

    def test_a_different_stored_key_is_not_overwritten(self) -> None:
        self.old(self.global_env, "FIRST")
        self.ok(self.auth("--migrate"))
        self.old(self.global_env, "SECOND")
        self.assertIn("--replace", self.refused(self.auth("--migrate")))
        self.assertUses("FIRST")
        self.ok(self.auth("--migrate", "--replace"))
        self.assertUses("SECOND")

    def test_different_old_keys_need_a_choice(self) -> None:
        self.old(self.global_env, "TEAM")
        project = self.old(self.repo / ".env", "PROJECT")
        err = self.refused(self.auth("--migrate"))
        self.assertIn("--from", err)
        self.assertIn(str(project), err)
        out = self.ok(self.auth("--migrate", "--from", str(self.global_env)))
        self.assertIn(f"key: {project}", out)
        self.assertUses("TEAM")

    def test_running_again_is_safe(self) -> None:
        self.old(self.global_env, "OLDKEY")
        self.ok(self.auth("--migrate"))
        self.assertIn("already", self.ok(self.auth("--migrate")))
        self.global_env.unlink()
        self.assertIn("nothing to migrate", self.ok(self.auth("--migrate")))
        self.assertUses("OLDKEY")

    def test_other_settings_are_pointed_out(self) -> None:
        self.old(self.repo / ".env", "OLDKEY", "ASC_BUNDLE_ID=app.other\nDATABASE_URL=hidden\n")
        out = self.ok(self.auth("--migrate"))
        self.assertIn("DATABASE_URL", out)
        self.assertNotIn("hidden", out)
        self.assertIn('set "bundleId" in asc.json', out)

    def test_a_committed_key_has_to_be_revoked(self) -> None:
        self.old(self.repo / ".env", "OLDKEY")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "commit.gpgsign=false"]
        for command in (["init", "-q"], ["add", ".env"], ["commit", "-qm", "x"],
                        ["rm", "-q", "--cached", ".env"], ["commit", "-qm", "y"]):
            subprocess.run([*git, *command], cwd=self.repo, check=True, capture_output=True)
        self.assertIn("Revoke", self.ok(self.auth("--migrate")))

    def test_an_uncommitted_key_does_not(self) -> None:
        self.old(self.global_env, "OLDKEY")
        self.assertNotIn("Revoke", self.ok(self.auth("--migrate")))


if __name__ == "__main__":
    unittest.main()
