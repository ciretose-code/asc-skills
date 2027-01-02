#!/usr/bin/env python3
"""Shared App Store Connect API client for every script in this toolkit.

One copy, used by every app. Nothing here names an app: the project is found
from `--config <file>`, else `$ASC_CONFIG`, else by walking up to the nearest
**`asc.json`**. Everything app-specific — bundle id, platforms, locales, where
the copy and images live — is read from that file. See `asc.example.json`.

Credentials come from one of two places:

  1. the environment (`ASC_ISSUER_ID`, `ASC_KEY_ID`, and `ASC_KEY_PATH` or
     `ASC_KEY`), for CI, Linux, or a project that needs its own key
  2. the macOS Keychain, where `auth.py` puts them. One key with the
     **App Manager** role works for every app on the team

`ASC_KEY_PATH` may be a path to the `.p8` or the PEM itself. No `.env` file is
loaded, wherever it is: one in a project could set a proxy and CA bundle and so
hand the API token to whoever wrote it. `auth.py --migrate` moves an old one.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

try:
    import jwt  # PyJWT
    import requests
except ImportError:  # pragma: no cover - dependency hint
    sys.exit("needs PyJWT, cryptography and requests:\n  "
             "python3 -m pip install -r "
             f"{Path(__file__).resolve().parent / 'requirements.txt'}")

TOOLKIT = Path(__file__).resolve().parent
API = "https://api.appstoreconnect.apple.com"
PLATFORMS = ("IOS", "MAC_OS", "TV_OS", "VISION_OS")

# Seconds, (connect, read). Without these a dropped connection hangs forever.
TIMEOUT = (10, 60)
UPLOAD_TIMEOUT = (10, 300)
# Tokens last 20 minutes and a long upload outlives one, so renew early.
TOKEN_REFRESH_AFTER = 15 * 60

# The states in which a version (or app info) can still be edited. An app with a
# live release has more than one of each — the one on sale and the one being
# prepared — and the API returns them in no guaranteed order, so taking `[0]`
# edits whichever happens to come first.
EDITABLE = ("PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED",
            "METADATA_REJECTED", "INVALID_BINARY")

# Default layout, relative to the project root. Override any of these under
# "paths" in asc.json; existing projects keep their own folders that way.
DEFAULT_PATHS = {
    "listing": "marketing/listing",                 # <locale>.txt [+ <locale>.<PLATFORM>.txt]
    "screenshots": "marketing/screenshots/upload",  # [<locale>/]<family>/NN-name.png
    "creative": "marketing/creative",                # [<locale>/]universal|header|search.png
    "iapReview": "marketing/iap-review",            # <product suffix>.png / .txt
    "review": "marketing/review",                   # contact.txt, notes.txt for App Review
    "achievements": "marketing/game-center/achievements.json",
    "achievementIcons": "marketing/game-center/icons",
}


# -- Project config ------------------------------------------------------------

def config_from_argv(argv: list[str] | None = None) -> str | None:
    """The `--config` value, if this process was given one.

    Read straight from argv because project config is loaded at import, before
    each script builds its ArgumentParser. `add_config_argument` still registers
    the flag so `--help` documents it and argparse accepts it.

    Argparse abbreviates long options by default, so a unique prefix such as
    `--conf` or `--c` is the same flag. This has to accept those prefixes too:
    otherwise argparse runs the command against `$ASC_CONFIG` or the nearest
    `asc.json` while the user named a different file.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if not arg.startswith("--"):
            continue
        name, sep, value = arg[2:].partition("=")
        # A prefix of "config", not a longer option and not `--create`.
        if not name or not "config".startswith(name):
            continue
        if sep:
            return value
        if index + 1 < len(args):
            return args[index + 1]
        return None
    return None


def add_config_argument(parser: argparse.ArgumentParser) -> None:
    """Register `--config`. The file was already loaded by `find_config`."""
    parser.add_argument(
        "--config",
        metavar="FILE",
        help="project config (default: $ASC_CONFIG, else the nearest asc.json)",
    )


# Set when `--config` or a non-blank `$ASC_CONFIG` does not name a file.
# Reported by `ensure_config` on first use, not while this module is imported:
# `images.py check|flatten|fit` only needs canvas sizes from `app_screenshots`.
_CONFIG_ERROR: str | None = None


def ensure_config() -> None:
    """Exit if an explicit project file was missing or empty.

    Import stays quiet so commands that never read the project can still run.
    Anything that would otherwise continue with an empty config calls this first.
    """
    if _CONFIG_ERROR:
        sys.exit(_CONFIG_ERROR)


def find_config() -> Path | None:
    """`--config`, else a non-blank `$ASC_CONFIG`, else the nearest `asc.json`.

    `None` from `config_from_argv` means the option was absent. An empty
    `--config` value is an explicit path and must not fall through to
    `$ASC_CONFIG` or `asc.json`. A blank `$ASC_CONFIG` is unset, matching the
    old `if explicit:` check, so the search still walks up to `asc.json`.
    """
    global _CONFIG_ERROR
    _CONFIG_ERROR = None
    chosen = config_from_argv()
    if chosen is None:
        env = os.environ.get("ASC_CONFIG")
        if env and env.strip():
            chosen = env
    if chosen is not None:
        if not chosen.strip():
            _CONFIG_ERROR = "project config not found: (empty path)"
            return None
        path = Path(chosen).expanduser().resolve()
        if not path.is_file():
            _CONFIG_ERROR = f"project config not found: {path}"
            return None
        return path
    here = Path.cwd().resolve()
    for folder in (here, *here.parents):
        candidate = folder / "asc.json"
        if candidate.exists():
            return candidate
    return None


CONFIG_PATH = find_config()
CONFIG: dict = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH else {}
REPO = CONFIG_PATH.parent if CONFIG_PATH else Path.cwd().resolve()

BUNDLE_ID: str | None = CONFIG.get("bundleId")
APP_PLATFORMS: tuple = tuple(CONFIG.get("platforms") or ("IOS",))
LOCALES: tuple = tuple(CONFIG.get("locales") or ("en-US",))
PRIMARY_LOCALE: str = LOCALES[0]


def project_path(key: str) -> Path:
    """A project folder or file named in asc.json `paths`, or its default."""
    ensure_config()
    value = (CONFIG.get("paths") or {}).get(key) or DEFAULT_PATHS[key]
    return (REPO / value).resolve()


def file_name(name: str, what: str) -> str:
    """`name`, if it is safe as one part of a path. Locales, ids and captions come
    from files, flags and the API, and one like `../x` would lead somewhere else."""
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        sys.exit(f"{what} {name!r} can't be used as a file name")
    return name


def product_prefix() -> str:
    """Product ids are `<prefix><suffix>`; the prefix defaults to `<bundleId>.`."""
    ensure_config()
    return CONFIG.get("productPrefix") or (f"{BUNDLE_ID}." if BUNDLE_ID else "")


def require_bundle_id(given: str | None) -> str:
    ensure_config()
    bundle = given or BUNDLE_ID
    if not bundle:
        where = CONFIG_PATH or "no asc.json found above the current directory"
        sys.exit(f"no bundle id: set \"bundleId\" in asc.json ({where}) or pass --bundle-id")
    return bundle


def storekit_path() -> Path:
    ensure_config()
    name = CONFIG.get("storekit")
    if name:
        return (REPO / name).resolve()
    found = sorted(REPO.glob("*.storekit"))
    if len(found) != 1:
        sys.exit("set \"storekit\" in asc.json to the app's .storekit file "
                 f"(found {len(found)} at the project root)")
    return found[0]


def storekit() -> dict:
    """The app's own StoreKit config — the source of truth for product copy.

    Reading it rather than retyping the values is the point: if it renders in
    the app, it is what reaches the store, and there is nothing to drift.
    """
    path = storekit_path()
    if not path.exists():
        sys.exit(f"not found: {path}")
    return json.loads(path.read_text())


def project_version() -> str | None:
    """The version the project builds: the highest MARKETING_VERSION in the pbxproj.

    Highest, not most common: an app target and a test target each contribute
    two build configurations, so a count is a tie.
    """
    ensure_config()
    proj = CONFIG.get("xcodeproj")
    candidates = [REPO / proj] if proj else sorted(REPO.glob("*.xcodeproj"))
    versions: set = set()
    for c in candidates:
        pbx = c / "project.pbxproj"
        if pbx.exists():
            versions |= set(re.findall(r"MARKETING_VERSION = \"?([0-9.]+)\"?;", pbx.read_text()))
    if not versions:
        return None
    return max(versions, key=lambda v: tuple(int(p) for p in v.split(".")))


# -- Credentials ---------------------------------------------------------------

SECURITY = "/usr/bin/security"
KEYCHAIN_SERVICE = "asc-toolkit"
AUTH = f"python3 {shlex.quote(str(TOOLKIT / 'auth.py'))}"

# Where earlier versions read credentials, in the order they won.
OLD_ENV_FILES = (REPO / ".env", REPO / "Scripts" / "asc" / ".env",
                 Path("~/.config/asc/.env").expanduser())

ENV_LINE = re.compile(
    r"""^[ \t]*(?:export[ \t]+)?([A-Za-z_][\w.]*)[ \t]*=[ \t]*"""
    r"""(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\n]*))""", re.M | re.S)


def read_env_file(path: Path) -> dict[str, str]:
    """The settings in an old `.env`, without putting any into the environment."""
    try:
        text = path.read_text() if path.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return {}
    out = {}
    for name, double, single, bare in ENV_LINE.findall(text):
        value = re.sub(r'\\(["\\])', r"\1", double) or single or re.split(r"\s#", bare)[0].strip()
        out[name] = re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m[1], ""), value)
    return out


def has_credentials(names) -> bool:
    """Whether a `.env` with these names was for this toolkit, not something else."""
    return any(n.startswith("ASC_") or n in ("ISSUER_ID", "KEY_ID", "KEY_PATH") for n in names)


def warn_old_env() -> None:
    """Say so when a `.env` that used to supply credentials is ignored.

    Said even when other credentials are found: the old file may have held a
    different key, and it leaves one in plain text. Names only, never values.
    """
    for path in OLD_ENV_FILES:
        names = read_env_file(path)
        if not has_credentials(names):
            continue
        print(f"note: {path} is no longer read.\n"
              "  To move its key to the macOS Keychain and see what can then be deleted:\n"
              f"    {AUTH} --migrate --from {shlex.quote(str(path))}\n"
              "  If only this project needs that key, or this isn't a Mac, export ASC_ISSUER_ID,\n"
              "  ASC_KEY_ID and ASC_KEY_PATH in the environment instead.", file=sys.stderr)
        if "ASC_BUNDLE_ID" in names:
            print("  ASC_BUNDLE_ID is not a credential: set \"bundleId\" in asc.json.",
                  file=sys.stderr)


def read_key(value: str, *folders: Path) -> str:
    """The PEM in `value`, or in the file it names, looked for in `folders`."""
    if "BEGIN" in value:
        return value.replace("\\n", "\n")
    paths = [folder / Path(value).expanduser() for folder in folders]
    for path in paths:
        if path.is_file():
            return path.read_text()
    sys.exit(f"private key not found: {paths[0]}")


def keychain_args() -> list[str]:
    """`$ASC_KEYCHAIN` names a keychain file other than the login keychain."""
    chosen = os.environ.get("ASC_KEYCHAIN", "").strip()
    if "'" in chosen or not chosen.isprintable():  # auth.py quotes it in a command
        sys.exit("$ASC_KEYCHAIN has a quote or control character in it")
    return [chosen] if chosen else []


def keychain_credentials() -> dict | None:
    if sys.platform != "darwin":
        return None
    found = subprocess.run([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE,
                            "-a", KEYCHAIN_SERVICE, "-w", *keychain_args()],
                           text=True, capture_output=True)
    if found.returncode == 44:  # errSecItemNotFound
        return None
    if found.returncode:
        sys.exit(f"could not read the Keychain [{found.returncode}]: {found.stderr.strip()}")
    try:
        item = json.loads(found.stdout)
        return {"issuerId": item["issuerId"], "keyId": item["keyId"],
                "privateKey": base64.b64decode(item["privateKeyB64"]).decode()}
    except (ValueError, KeyError, TypeError):
        sys.exit(f"the Keychain item \"{KEYCHAIN_SERVICE}\" is damaged; store the key again:\n"
                 f"  {AUTH} --store <AuthKey.p8> --replace")


def find_credentials() -> tuple[dict, str]:
    """(credentials, where they came from). The two sources are never mixed: an ID
    from one and a key from the other would only fail as an unexplained 401."""
    def env(name: str) -> str:
        return os.environ.get(name, "").strip().strip("\"'")
    issuer, key_id = env("ASC_ISSUER_ID"), env("ASC_KEY_ID")
    key = env("ASC_KEY_PATH") or env("ASC_KEY")
    missing = [n for n, v in (("ASC_ISSUER_ID", issuer), ("ASC_KEY_ID", key_id),
                              ("ASC_KEY_PATH", key)) if not v]
    if not missing:
        return ({"issuerId": issuer, "keyId": key_id, "privateKey": read_key(key, REPO)},
                "the environment")
    if len(missing) < 3:
        sys.exit("missing App Store Connect credentials in the environment: "
                 + ", ".join(missing))
    stored = keychain_credentials()
    if stored:
        return stored, "the macOS Keychain"
    sys.exit("missing App Store Connect credentials. Store the key once per machine:\n"
             f"  {AUTH} --store <AuthKey.p8>\n"
             "or set ASC_ISSUER_ID, ASC_KEY_ID and ASC_KEY_PATH in the environment")


def token(credentials: dict | None = None) -> str:
    """A 20-minute ES256 JWT. Apple rejects any lifetime longer than that."""
    found = credentials or find_credentials()[0]
    now = int(time.time())
    return jwt.encode(
        {"iss": found["issuerId"], "iat": now, "exp": now + 20 * 60,
         "aud": "appstoreconnect-v1"},
        found["privateKey"], algorithm="ES256",
        headers={"kid": found["keyId"], "typ": "JWT"},
    )


# -- Client --------------------------------------------------------------------

class ASC:
    def __init__(self, credentials: dict | None = None) -> None:
        """`credentials` is for `auth.py`, to try a key before storing it."""
        ensure_config()
        self._credentials = credentials
        if credentials is None:
            warn_old_env()
        self.session = requests.Session()
        self._authorize()

    def _authorize(self) -> None:
        self._token_time = time.time()
        self.session.headers["Authorization"] = f"Bearer {token(self._credentials)}"

    def request(self, method: str, url: str, **kwargs):
        """The raw response, whatever its status. `url` is a path or a full URL."""
        if time.time() - self._token_time >= TOKEN_REFRESH_AFTER:
            self._authorize()
        full = f"{API}{url}" if url.startswith("/") else url
        # `links.next` is a full URL from a response. Compared as text, not parsed:
        # URL parsers can disagree about which host an odd URL names.
        if not full.startswith(f"{API}/"):
            sys.exit(f"\nrefusing to send the API token to {redact(url)!r}: not {API}")
        try:
            return self.session.request(method, full, timeout=TIMEOUT,
                                        allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            sys.exit(f"\n{method} {url} failed: {exc}")

    def _check(self, response, context: str):
        if response.status_code >= 300:  # redirects are not followed, so they fail too
            # Apple's errors carry the useful detail in the body, not the status.
            try:
                errors = response.json().get("errors", [])
                detail = "\n  ".join(f"{e.get('title')}: {e.get('detail')}" for e in errors)
            except ValueError:
                detail = response.text[:400]
            sys.exit(f"\n{context} failed [{response.status_code}]\n  {detail}")
        return response.json() if response.content else {}

    def get(self, path: str, **params):
        return self._check(self.request("GET", path, params=params), f"GET {path}")

    def get_soft(self, path: str, **params):
        """GET that returns None instead of exiting on a 4xx — for relationships
        that legitimately may not exist yet."""
        response = self.request("GET", path, params=params)
        if 400 <= response.status_code < 500:
            return None
        return self._check(response, f"GET {path}")

    def post(self, path: str, body: dict):
        return self._check(self.request("POST", path, json=body), f"POST {path}")

    def patch(self, path: str, body: dict):
        return self._check(self.request("PATCH", path, json=body), f"PATCH {path}")

    def delete(self, path: str):
        return self._check(self.request("DELETE", path), f"DELETE {path}")

    def paged(self, path: str, **params):
        """Follow `links.next`. Price points in particular run to many pages.
        (A few relationships, e.g. bundleIdCapabilities, 400 on `limit` — use
        `get` for those.)"""
        params.setdefault("limit", 200)
        url, out = f"{API}{path}", []
        while url:
            payload = self._check(self.request("GET", url, params=params), f"GET {url}")
            out.extend(payload.get("data", []))
            url, params = payload.get("links", {}).get("next"), {}
        return out

    def app_id(self, bundle_id: str | None = None) -> str:
        bundle = require_bundle_id(bundle_id)
        apps = self.get("/v1/apps", **{"filter[bundleId]": bundle}).get("data", [])
        exact = [a for a in apps if a["attributes"].get("bundleId") == bundle]
        if not exact:
            sys.exit(f"no app found in App Store Connect for bundle id {bundle}")
        return exact[0]["id"]

    def versions(self, app: str, platform: str = "IOS") -> list:
        return self.paged(f"/v1/apps/{app}/appStoreVersions", **{"filter[platform]": platform})

    def store_version(self, app: str, version: str | None = None,
                      platform: str = "IOS") -> dict:
        """The version to edit on `platform`: `version` if named, else the editable one."""
        if platform not in PLATFORMS:
            sys.exit(f"unknown platform {platform!r} (expected one of {', '.join(PLATFORMS)})")
        versions = self.versions(app, platform)
        listing = ", ".join(
            f"{v['attributes'].get('versionString')} [{v['attributes'].get('appStoreState')}]"
            for v in versions) or "none"
        if version:
            for v in versions:
                if v["attributes"].get("versionString") == version:
                    return v
            sys.exit(f"no {platform} version {version} on this app (found: {listing})")
        editable = [v for v in versions if v["attributes"].get("appStoreState") in EDITABLE]
        if not editable:
            sys.exit(f"no editable {platform} version. Create it first:\n  "
                     f"python3 {TOOLKIT / 'version.py'} --create <x.y> --apply\n"
                     f"Found: {listing}")
        return editable[0]

    def editable_app_info(self, app: str) -> dict:
        """The app info that can be edited: not the one currently on sale."""
        infos = self.paged(f"/v1/apps/{app}/appInfos")
        if not infos:
            sys.exit("no app info on this app")
        for info in infos:
            if info["attributes"].get("appStoreState") in EDITABLE:
                return info
        return infos[0]

    def version_localization(self, version_id: str, locale: str) -> dict | None:
        return next((l for l in self.paged(
            f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations")
            if l["attributes"].get("locale") == locale), None)


# -- Asset uploads (screenshots, review images, icons) -------------------------

def md5(path: Path) -> str:
    import hashlib
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def redact(text: str) -> str:
    """Drop URL query strings: an upload URL's query is its signature."""
    return re.sub(r"\?[^\s'\"<>)]+", "?[redacted]", text)


def upload(operations: list, path: Path) -> None:
    """Perform Apple's `uploadOperations` verbatim.

    Deliberately *not* the authenticated session: these are pre-signed Apple
    object-storage URLs, and sending `Authorization: Bearer <JWT>` alongside the
    signature returns a bare `400 Invalid request` that reads like a bad file.
    """
    blob = path.read_bytes()
    if not operations:
        sys.exit(f"no uploadOperations returned for {path.name}")
    for op in operations:  # all of them, before any byte is sent
        if not op["url"].lower().startswith("https://"):
            sys.exit(f"upload of {path.name} refused: not an https URL: {redact(op['url'])!r}")
        if op.get("method", "PUT").upper() not in ("PUT", "POST"):
            sys.exit(f"upload of {path.name} refused: unexpected method {op['method']!r}")
    for op in operations:
        headers = {h["name"]: h["value"] for h in (op.get("requestHeaders") or [])}
        offset, length = op.get("offset", 0), op.get("length", len(blob))
        try:
            response = requests.request(op.get("method", "PUT"), op["url"], headers=headers,
                                        data=blob[offset:offset + length], timeout=UPLOAD_TIMEOUT,
                                        allow_redirects=False)
        except requests.RequestException as exc:
            sys.exit(f"upload of {path.name} failed: {redact(str(exc))}")
        if response.status_code >= 300:
            sys.exit(f"upload of {path.name} failed [{response.status_code}] "
                     f"{redact(response.text[:200])}")


def delivery_state(api: ASC, resource_path: str, tries: int = 12) -> str:
    """Poll an asset's `assetDeliveryState` until it settles.

    UPLOAD_COMPLETE is not settled: Apple inspects the image after that, and a bad
    aspect ratio only shows up then. Check the result with `delivery_failed`.
    """
    name = None
    for _ in range(tries):
        data = api.get(resource_path)["data"]
        state = data["attributes"].get("assetDeliveryState") or {}
        name, errors = state.get("state"), state.get("errors")
        if errors:
            return f"FAILED: {errors}"
        if name and name not in ("UPLOAD_COMPLETE", "PROCESSING"):
            return name
        time.sleep(2)
    return f"still processing ({name})" if name else "still processing"


def delivery_failed(state: str) -> bool:
    return state.startswith("FAILED")


def alpha_problem(path: Path) -> str | None:
    """The one image fault worth failing on locally: App Store Connect refuses an
    RGBA file while complaining about its *size*, which sends you chasing the wrong
    thing. `simctl io screenshot` writes RGBA. Fix with `images.py flatten`."""
    try:
        from PIL import Image
    except ImportError:
        return None
    with Image.open(path) as im:
        if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
            return f"has an alpha channel ({im.mode}) — run images.py flatten"
    return None


def dimensions(path: Path):
    try:
        from PIL import Image
    except ImportError:
        return None
    with Image.open(path) as im:
        return im.size
