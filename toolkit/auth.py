#!/usr/bin/env python3
"""Keep the App Store Connect API key in the macOS Keychain.

    auth.py --check                       # which key is in use, and does Apple accept it
    auth.py --store AuthKey_XXXX.p8       # once per machine; asks for the Issuer ID
    auth.py --migrate                     # move a key from an old .env file
    auth.py --migrate --from path/.env    # when more than one old file has a key

Earlier versions read `.env` files: `~/.config/asc/.env`, and `.env` or
`Scripts/asc/.env` in a project. They are no longer loaded. `--migrate` reads one,
checks the key with Apple, stores it, and lists what can then be deleted. It never
deletes or edits a file, and nothing here prints a key.

On anything but a Mac, set ASC_ISSUER_ID, ASC_KEY_ID and ASC_KEY_PATH instead. Those
variables also win over the Keychain on a Mac.

The Keychain keeps the key encrypted and out of files. It does not hide it from
programs you run: anything running as you can ask `security` for it.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from asc_client import (ASC, KEYCHAIN_SERVICE, OLD_ENV_FILES, REPO, SECURITY,  # noqa: E402
                        add_config_argument, find_credentials, has_credentials,
                        keychain_args, keychain_credentials, read_env_file, read_key)
import jwt  # noqa: E402  (after asc_client, which explains a missing package)

CREDENTIAL_NAMES = ("ASC_ISSUER_ID", "ISSUER_ID", "ASC_KEY_ID", "KEY_ID",
                    "ASC_KEY_PATH", "ASC_KEY", "KEY_PATH", "KEY")


def first(settings: dict, *names: str) -> str:
    return next((settings[n] for n in names if settings.get(n)), "")


def old_credentials(path: Path) -> dict | None:
    """The key in an old `.env`, with every spelling that used to work."""
    settings = read_env_file(path)
    issuer = first(settings, "ASC_ISSUER_ID", "ISSUER_ID")
    key_id = first(settings, "ASC_KEY_ID", "KEY_ID")
    key = first(settings, "ASC_KEY_PATH", "ASC_KEY", "KEY_PATH", "KEY")
    if not (issuer and key_id and key):
        return None
    # A relative path used to mean the project root, whichever file it was in.
    return {"issuerId": issuer, "keyId": key_id, "privateKey": read_key(key, REPO, path.parent)}


def same(a: dict | None, b: dict | None) -> bool:
    return bool(a and b) and all(a[k].strip() == b[k].strip() for k in a)


def verify(credentials: dict) -> None:
    """Exit unless Apple accepts the key. Read-only."""
    try:
        api = ASC(credentials)
    except (ValueError, TypeError, jwt.PyJWTError):  # don't repeat what it was given
        sys.exit("that is not a valid App Store Connect private key (.p8)")
    api.get("/v1/apps", limit=1)


def store(credentials: dict, replace: bool) -> None:
    """Check the key with Apple, then put it in the Keychain and read it back."""
    for name in ("issuerId", "keyId"):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", credentials[name]):
            sys.exit(f"that {'Issuer' if name == 'issuerId' else 'Key'} ID has unexpected characters")
    current = keychain_credentials()
    if current and not same(current, credentials) and not replace:
        sys.exit("the Keychain already holds a different key. Nothing was changed.\n"
                 "  It holds one key for all your apps. If this one should take its place, add\n"
                 "  --replace. If only one project needs it, set ASC_ISSUER_ID, ASC_KEY_ID and\n"
                 "  ASC_KEY_PATH in that project's environment instead.")
    verify(credentials)
    if same(current, credentials):
        print("the Keychain already holds this key, and Apple accepts it")
        return
    item = json.dumps({"issuerId": credentials["issuerId"], "keyId": credentials["keyId"],
                       "privateKeyB64": base64.b64encode(
                           credentials["privateKey"].encode()).decode()})
    target = "".join(f" '{path}'" for path in keychain_args())
    # Through stdin, because arguments are visible to every process in `ps`.
    subprocess.run([SECURITY, "-i"], text=True, capture_output=True,
                   input=f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_SERVICE} "
                         f"-w '{item}'{target}\n")
    # `security -i` exits 0 even when the command in it failed.
    if not same(keychain_credentials(), credentials):
        sys.exit("the Keychain did not store the key. Is it unlocked?")
    print("stored in the macOS Keychain; Apple accepts the key")


def was_committed(path: Path) -> bool:
    try:
        log = subprocess.run(["git", "-C", str(path.parent), "log", "--all", "--oneline", "-1",
                              "--", path.name], text=True, capture_output=True)
    except OSError:
        return False
    return log.returncode == 0 and bool(log.stdout.strip())


def key_file(path: Path) -> Path | None:
    """The `.p8` an old `.env` points to, if it points to one."""
    value = first(read_env_file(path), "ASC_KEY_PATH", "ASC_KEY", "KEY_PATH", "KEY")
    if not value or "BEGIN" in value:
        return None
    return next((p for folder in (REPO, path.parent)
                 if (p := folder / Path(value).expanduser()).is_file()), None)


def migrate(source: Path | None, replace: bool) -> None:
    files = [f for f in dict.fromkeys(OLD_ENV_FILES) if has_credentials(read_env_file(f))]
    if source and source not in files:
        files.append(source)
    found = {f: c for f in files if (source in (None, f)) and (c := old_credentials(f))}
    if not found:
        if source or files:
            sys.exit("no complete key (Issuer ID, Key ID and private key) in "
                     + ", ".join(map(str, [source] if source else files)))
        if keychain_credentials():
            print("nothing to migrate: no old .env file has a key, and the Keychain has one")
            return
        sys.exit("nothing to migrate: no old .env file has a key. Use --store <AuthKey.p8>")
    chosen = next(iter(found.values()))
    if not all(same(c, chosen) for c in found.values()):
        sys.exit("these files hold different keys; choose one with --from:\n  "
                 + "\n  ".join(map(str, found)))
    store(chosen, replace)

    remove, committed = [], []
    for path in files:
        settings = read_env_file(path)
        pem = key_file(path)
        # Another old file may name a key that no longer exists; that is not this key.
        readable = pem or "BEGIN" in first(settings, "ASC_KEY_PATH", "ASC_KEY", "KEY_PATH", "KEY")
        if not same(old_credentials(path) if readable else None, chosen):
            print(f"left alone, it has an incomplete or different key: {path}")
            continue
        others = [n for n in settings if n not in CREDENTIAL_NAMES]
        remove.append(f"{path}" + (f"  (only the key's lines: it also sets {', '.join(others)})"
                                   if others else ""))
        if "ASC_BUNDLE_ID" in others:
            print(f"ASC_BUNDLE_ID in {path} is not used any more: set \"bundleId\" in asc.json")
        if pem and str(pem) not in remove:
            remove.append(str(pem))
        committed += [p for p in (path, pem) if p and p not in committed and was_committed(p)]
    print("\nSafe to delete now. Nothing has been deleted:\n  " + "\n  ".join(remove)
          + "\nApple offers a .p8 only once, so keep a copy in a password manager if you want one.")
    if committed:
        print("\n!! In git history: " + ", ".join(map(str, committed))
              + "\n   Anyone with the repo has this key. Revoke it in App Store Connect (Users and"
                "\n   Access -> Integrations), make a new one, and store that with --store --replace.")


def check() -> None:
    credentials, source = find_credentials()
    print(f"key from {source}")
    verify(credentials)
    print("Apple accepts it")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_config_argument(parser)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true",
                        help="say where the key comes from and try it (read-only)")
    action.add_argument("--store", type=Path, metavar="P8", help="store a downloaded key")
    action.add_argument("--migrate", action="store_true", help="store the key from an old .env")
    parser.add_argument("--from", dest="source", type=Path, metavar="ENV",
                        help="with --migrate, the old file to use")
    parser.add_argument("--issuer-id", help="with --store (default: ask)")
    parser.add_argument("--key-id", help="with --store (default: from AuthKey_<id>.p8, else ask)")
    parser.add_argument("--replace", action="store_true",
                        help="replace a different key already in the Keychain")
    args = parser.parse_args()

    if args.check:
        from asc_client import warn_old_env
        warn_old_env()
        check()
        return
    if sys.platform != "darwin":
        sys.exit("the Keychain is macOS only; set ASC_ISSUER_ID, ASC_KEY_ID and ASC_KEY_PATH "
                 "in the environment instead")
    if args.migrate:
        migrate(args.source and args.source.expanduser().resolve(), args.replace)
    else:
        path = args.store.expanduser().resolve()
        if not path.is_file():
            sys.exit(f"no such file: {path}")
        named = re.fullmatch(r"AuthKey_(\w+)", path.stem)
        try:
            key_id = args.key_id or (named[1] if named else input("Key ID: ").strip())
            issuer = args.issuer_id or input("Issuer ID (top of the API keys page): ").strip()
        except EOFError:
            sys.exit("pass --issuer-id and --key-id")
        store({"issuerId": issuer, "keyId": key_id, "privateKey": path.read_text()}, args.replace)
        print(f"The Keychain has its own copy now, so {path} can be moved somewhere safe or deleted.")
    if any(os.environ.get(n) for n in ("ASC_ISSUER_ID", "ASC_KEY_ID", "ASC_KEY_PATH", "ASC_KEY")):
        print("\nnote: ASC_ variables are set in this shell, and they win over the Keychain.")


if __name__ == "__main__":
    main()
