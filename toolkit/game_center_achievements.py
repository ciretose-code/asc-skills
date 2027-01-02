#!/usr/bin/env python3
"""
game_center_achievements.py — idempotent sync of achievements.json -> Game Center
achievements in App Store Connect, including localizations and 512x512 icons.

Dry run by default, like the rest of the toolkit; pass --apply to write.

  game_center_achievements.py                       # dry run
  game_center_achievements.py --apply               # write metadata, localizations, icons
  game_center_achievements.py --apply --skip-images
  game_center_achievements.py --apply --only-failed-images

Paths come from asc.json: `paths.achievements` (default
marketing/game-center/achievements.json) and `paths.achievementIcons`
(default marketing/game-center/icons, `<id>.png`). Failed icon uploads are
logged beside achievements.json in image_upload_failures.json (gitignore it).

Each entry: {"id", "referenceName", "title", "description", "points", "hidden",
optional "sortOrder", "icon", "localizations": {"ja": {"title", "description"}}}.
`hidden` maps to showBeforeEarned=false; one description serves both the
before- and after-earned text. Extra locales come from each `localizations` map.
Credentials and bundle id are the toolkit's usual ones (asc_client.py).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asc_client  # noqa: E402  (loads credentials from ~/.config/asc/.env)

DEFAULT_LOCALE = asc_client.PRIMARY_LOCALE
ACHIEVEMENTS_JSON = asc_client.project_path("achievements")
DEFAULT_ICONS_DIR = asc_client.project_path("achievementIcons")
DEFAULT_FAILURE_LOG = ACHIEVEMENTS_JSON.parent / "image_upload_failures.json"
FILE_FIELDS = "referenceName,vendorIdentifier,points,showBeforeEarned,repeatable"


# ── API client ────────────────────────────────────────────────────────────────

class Client(asc_client.ASC):
    """The toolkit's client, except that a dry run prints each write instead."""

    def __init__(self, dry_run: bool) -> None:
        super().__init__()
        self.dry_run = dry_run

    def post(self, path: str, body: dict) -> dict:
        if self.dry_run:
            print(f"    [dry-run] POST {path}")
            return {"data": {"id": "DRY_RUN", "attributes": {}}}
        return super().post(path, body)

    def patch(self, path: str, body: dict) -> dict:
        if self.dry_run:
            print(f"    [dry-run] PATCH {path}")
            return {"data": {"id": path.rsplit("/", 1)[-1], "attributes": {}}}
        return super().patch(path, body)

    def delete(self, path: str) -> dict:
        if self.dry_run:
            print(f"    [dry-run] DELETE {path}")
            return {}
        return super().delete(path)


# ── attribute helpers ─────────────────────────────────────────────────────────

def _ach_attrs(achievement: dict) -> dict:
    return {
        "referenceName": achievement["referenceName"],
        "vendorIdentifier": achievement["id"],
        "points": achievement["points"],
        "showBeforeEarned": not achievement["hidden"],
        "repeatable": False,
    }


def _loc_attrs(achievement: dict, locale: str = DEFAULT_LOCALE) -> dict:
    if locale == DEFAULT_LOCALE:
        title = achievement["title"]
        description = achievement["description"]
    else:
        loc = achievement.get("localizations", {}).get(locale, {})
        title = loc.get("title", achievement["title"])
        description = loc.get("description", achievement["description"])
    return {
        "locale": locale,
        "name": title,
        "beforeEarnedDescription": description,
        "afterEarnedDescription": description,
    }


def _target_locales(achievement: dict) -> list[str]:
    # Extra locales come from each achievement's own `localizations` map.
    extra = list(achievement.get("localizations", {}).keys())
    return [DEFAULT_LOCALE] + extra


def timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_failure_state(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "failures": {}}

    try:
        payload = json.loads(path.read_text())
    except Exception as exc:
        print(
            f"Warning: could not parse {path.name} ({exc}); starting with an empty failure log.",
            file=sys.stderr,
        )
        return {"version": 1, "failures": {}}

    failures = payload.get("failures", {})
    if not isinstance(failures, dict):
        print(
            f"Warning: {path.name} did not contain a valid failures map; starting fresh.",
            file=sys.stderr,
        )
        failures = {}

    return {
        "version": 1,
        "failures": failures,
    }


def save_failure_state(path: Path, state: dict) -> None:
    failures = state.get("failures", {})
    if not failures:
        if path.exists():
            path.unlink()
        return

    payload = {
        "version": 1,
        "updatedAt": timestamp(),
        "failures": failures,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def prune_failure_state(state: dict, valid_ids: set[str]) -> None:
    failures = state.setdefault("failures", {})
    for vendor_id in list(failures.keys()):
        if vendor_id not in valid_ids:
            failures.pop(vendor_id, None)


def record_image_failure(state: dict, achievement: dict, image_path: Path, exc: Exception) -> None:
    failures = state.setdefault("failures", {})
    existing = failures.get(achievement["id"], {})
    failures[achievement["id"]] = {
        "referenceName": achievement["referenceName"],
        "title": achievement["title"],
        "imagePath": display_path(image_path),
        "lastError": str(exc).strip(),
        "failedAt": timestamp(),
        "attempts": int(existing.get("attempts", 0)) + 1,
    }


def clear_image_failure(state: dict, vendor_id: str) -> None:
    state.setdefault("failures", {}).pop(vendor_id, None)


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(asc_client.REPO))
    except ValueError:
        return str(path)


# ── API helpers ───────────────────────────────────────────────────────────────

def find_gcd_id(client: Client, app_id: str) -> str:
    data = client.get(f"/v1/apps/{app_id}/gameCenterDetail")
    game_center_detail = data.get("data")
    if not game_center_detail:
        sys.exit(
            "No Game Center Detail found for this app.\n"
            "Enable Game Center in the app's Features tab in App Store Connect first."
        )
    return game_center_detail["id"]


def list_existing(client: Client, gcd_id: str) -> dict:
    items = client.paged(
        f"/v1/gameCenterDetails/{gcd_id}/gameCenterAchievements",
        **{"fields[gameCenterAchievements]": FILE_FIELDS},
    )
    return {item["attributes"]["vendorIdentifier"]: item for item in items}


def get_localizations_map(client: Client, achievement_id: str) -> dict:
    items = client.paged(f"/v1/gameCenterAchievements/{achievement_id}/localizations")
    return {item["attributes"]["locale"]: item for item in items}


def create_achievement(client: Client, achievement: dict, gcd_id: str) -> str:
    body = {
        "data": {
            "type": "gameCenterAchievements",
            "attributes": _ach_attrs(achievement),
            "relationships": {
                "gameCenterDetail": {
                    "data": {"type": "gameCenterDetails", "id": gcd_id}
                }
            },
        }
    }
    result = client.post("/v1/gameCenterAchievements", body)
    return result["data"]["id"]


def update_achievement(client: Client, achievement_id: str, achievement: dict) -> None:
    attrs = {key: value for key, value in _ach_attrs(achievement).items() if key != "vendorIdentifier"}
    client.patch(
        f"/v1/gameCenterAchievements/{achievement_id}",
        {"data": {"type": "gameCenterAchievements", "id": achievement_id, "attributes": attrs}},
    )


def create_localization(client: Client, achievement_id: str, achievement: dict, locale: str = DEFAULT_LOCALE) -> str:
    result = client.post(
        "/v1/gameCenterAchievementLocalizations",
        {
            "data": {
                "type": "gameCenterAchievementLocalizations",
                "attributes": _loc_attrs(achievement, locale),
                "relationships": {
                    "gameCenterAchievement": {
                        "data": {"type": "gameCenterAchievements", "id": achievement_id}
                    }
                },
            }
        },
    )
    return result["data"]["id"]


def update_localization(client: Client, localization_id: str, achievement: dict, locale: str = DEFAULT_LOCALE) -> None:
    attrs = {key: value for key, value in _loc_attrs(achievement, locale).items() if key != "locale"}
    client.patch(
        f"/v1/gameCenterAchievementLocalizations/{localization_id}",
        {
            "data": {
                "type": "gameCenterAchievementLocalizations",
                "id": localization_id,
                "attributes": attrs,
            }
        },
    )


def get_image_for_localization(client: Client, localization_id: str) -> Optional[dict]:
    # Not `get_soft`: only a 404 means there is no image. Any other error has to
    # stop here, or the current image would be taken as missing.
    path = f"/v2/gameCenterAchievementLocalizations/{localization_id}/image"
    response = client.request("GET", path, params={
        "fields[gameCenterAchievementImages]": "fileName,fileSize,imageAsset,assetDeliveryState"})
    if response.status_code == 404:
        return None
    return client._check(response, f"GET {path}").get("data")


def create_image_reservation(client: Client, localization_id: str, image_path: Path) -> dict:
    body = {
        "data": {
            "type": "gameCenterAchievementImages",
            "attributes": {
                "fileName": image_path.name,
                "fileSize": image_path.stat().st_size,
            },
            "relationships": {
                "localization": {
                    "data": {
                        "type": "gameCenterAchievementLocalizations",
                        "id": localization_id,
                    }
                }
            },
        }
    }
    return client.post("/v2/gameCenterAchievementImages", body)


def delete_image(client: Client, image_id: str) -> None:
    client.delete(f"/v2/gameCenterAchievementImages/{image_id}")


def mark_image_uploaded(client: Client, image_id: str) -> None:
    client.patch(
        f"/v2/gameCenterAchievementImages/{image_id}",
        {
            "data": {
                "type": "gameCenterAchievementImages",
                "id": image_id,
                "attributes": {"uploaded": True},
            }
        },
    )


def resolve_image_path(achievement: dict, icons_dir: Path) -> Path:
    image_asset = achievement.get("imageAsset")
    if image_asset:
        path = Path(image_asset)
        return path if path.is_absolute() else asc_client.REPO / path
    return icons_dir / f"{achievement['id']}.png"


def asset_state(image_record: Optional[dict]) -> str:
    if not image_record:
        return ""
    state = (image_record.get("attributes") or {}).get("assetDeliveryState") or {}
    if isinstance(state, dict):
        value = state.get("state")
        if isinstance(value, str):
            return value.upper()
    return ""


def sync_image(
    client: Client,
    localization_id: str,
    achievement: dict,
    icons_dir: Path,
) -> str:
    image_path = resolve_image_path(achievement, icons_dir)
    if not image_path.exists():
        raise FileNotFoundError(f"Missing icon: {image_path}")

    local_size = image_path.stat().st_size
    remote_image = None if localization_id == "DRY_RUN" else get_image_for_localization(client, localization_id)
    remote_attrs = (remote_image or {}).get("attributes") or {}
    remote_state = asset_state(remote_image)

    same_file = (
        remote_attrs.get("fileName") == image_path.name
        and remote_attrs.get("fileSize") == local_size
        and remote_state not in {"FAILED", "INVALID"}
    )
    if same_file:
        return "unchanged"

    problem = asc_client.alpha_problem(image_path)
    if problem:  # before the current image is deleted
        raise ValueError(f"{image_path.name} {problem}")

    action = "replace" if remote_image else "upload"
    if client.dry_run:
        print(f"    [dry-run] {action.upper()} image {image_path.name}")
        return action

    if remote_image:
        delete_image(client, remote_image["id"])

    reservation = create_image_reservation(client, localization_id, image_path)
    image_id = reservation["data"]["id"]
    asc_client.upload(reservation["data"]["attributes"].get("uploadOperations") or [], image_path)
    mark_image_uploaded(client, image_id)
    return action


# ── sync ──────────────────────────────────────────────────────────────────────

def sync(
    client: Client,
    bundle_id: str,
    sync_images: bool,
    icons_dir: Path,
    failure_log: Path,
    only_failed_images: bool,
) -> int:
    if not ACHIEVEMENTS_JSON.exists():
        sys.exit(f"no achievements file at {ACHIEVEMENTS_JSON} (asc.json paths.achievements)")
    local: list = json.loads(ACHIEVEMENTS_JSON.read_text())
    failure_state = load_failure_state(failure_log)
    prune_failure_state(failure_state, {achievement["id"] for achievement in local})

    if only_failed_images:
        failed_ids = set(failure_state.get("failures", {}).keys())
        local = [achievement for achievement in local if achievement["id"] in failed_ids]
        if not local:
            print(f"No tracked failed image uploads in {failure_log.name}.")
            return 0
        print(f"Retrying {len(local)} tracked failed image uploads from {failure_log.name}")

    print(f"Loaded {len(local)} achievements from {ACHIEVEMENTS_JSON.name}")

    print(f"\nFetching app '{bundle_id}'...")
    app_id = client.app_id(bundle_id)
    print(f"  App ID: {app_id}")

    print("Fetching Game Center detail...")
    gcd_id = find_gcd_id(client, app_id)
    print(f"  GCD ID: {gcd_id}")

    print("Fetching existing achievements...")
    existing = list_existing(client, gcd_id)
    print(f"  Found {len(existing)} existing in ASC\n")

    created = updated = unchanged = errors = 0

    # asc_client reports errors with sys.exit. One bad achievement must not end the
    # run or skip the failure log, so SystemExit is caught here too.
    for achievement in local:
        vendor_id = achievement["id"]
        reference_name = achievement["referenceName"]

        try:
            metadata_status, all_loc_ids = sync_metadata(client, achievement, gcd_id, existing)
            image_status = "skipped"
            if sync_images:
                try:
                    statuses = [sync_image(client, loc_id, achievement, icons_dir) for loc_id in all_loc_ids]
                    image_status = statuses[0] if len(set(statuses)) == 1 else f"{statuses.count('upload')}up/{statuses.count('unchanged')}ok"
                except (Exception, SystemExit) as exc:
                    if not client.dry_run:
                        image_path = resolve_image_path(achievement, icons_dir)
                        record_image_failure(failure_state, achievement, image_path, exc)
                    raise
                if not client.dry_run:
                    clear_image_failure(failure_state, vendor_id)

            if metadata_status == "created":
                created += 1
            elif metadata_status == "updated":
                updated += 1
            else:
                unchanged += 1

            print(f"{metadata_status:9} image={image_status:9} {reference_name}")
        except (Exception, SystemExit) as exc:
            errors += 1
            print(f"error     image=error     {reference_name} — {str(exc).strip()}", file=sys.stderr)

    if sync_images and not client.dry_run:
        save_failure_state(failure_log, failure_state)

    tracked_failures = len(failure_state.get("failures", {}))
    print(
        f"\nDone. created={created} updated={updated} unchanged={unchanged} errors={errors}"
    )
    if sync_images and not client.dry_run:
        if tracked_failures:
            print(
                f"Tracked failed image uploads: {tracked_failures} "
                f"({failure_log.name}; retry with --only-failed-images)"
            )
        else:
            print("Tracked failed image uploads: 0")
    if client.dry_run:
        print("(dry-run — no changes were written to ASC)")
    return 1 if errors else 0


def sync_metadata(client: Client, achievement: dict, gcd_id: str, existing: dict) -> tuple[str, list[str]]:
    vendor_id = achievement["id"]
    target_locales = _target_locales(achievement)

    if vendor_id not in existing:
        achievement_id = create_achievement(client, achievement, gcd_id)
        all_loc_ids = [create_localization(client, achievement_id, achievement, DEFAULT_LOCALE)]
        for locale in target_locales[1:]:
            all_loc_ids.append(create_localization(client, achievement_id, achievement, locale))
        return "created", all_loc_ids

    record = existing[vendor_id]
    achievement_id = record["id"]
    remote_attrs = record["attributes"]

    desired = _ach_attrs(achievement)
    achievement_changed = any(
        remote_attrs.get(key) != value
        for key, value in desired.items()
        if key != "vendorIdentifier"
    )
    if achievement_changed:
        update_achievement(client, achievement_id, achievement)

    loc_map = get_localizations_map(client, achievement_id)
    any_loc_changed = False
    all_loc_ids = []

    for locale in target_locales:
        desired_loc = _loc_attrs(achievement, locale)
        remote_rec = loc_map.get(locale)
        if remote_rec is None:
            loc_id = create_localization(client, achievement_id, achievement, locale)
            any_loc_changed = True
        else:
            loc_id = remote_rec["id"]
            remote_loc = remote_rec["attributes"]
            loc_changed = any(
                remote_loc.get(key) != value
                for key, value in desired_loc.items()
                if key != "locale"
            )
            if loc_changed:
                update_localization(client, loc_id, achievement, locale)
                any_loc_changed = True
        all_loc_ids.append(loc_id)

    if achievement_changed or any_loc_changed:
        return "updated", all_loc_ids
    return "unchanged", all_loc_ids


# ── entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    asc_client.add_config_argument(parser)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write to App Store Connect (default: dry run)",
    )
    parser.add_argument(
        "--skip-images",
        action="store_true",
        help="Only sync metadata/localizations; skip icon upload work",
    )
    parser.add_argument(
        "--only-failed-images",
        action="store_true",
        help="Retry only the image uploads recorded in the failure log",
    )
    parser.add_argument(
        "--bundle-id",
        default=None,
        metavar="ID",
        help="Override bundle ID",
    )
    parser.add_argument(
        "--icons-dir",
        default=str(DEFAULT_ICONS_DIR),
        metavar="PATH",
        help="Directory containing 512x512 achievement PNGs",
    )
    parser.add_argument(
        "--failure-log",
        default=str(DEFAULT_FAILURE_LOG),
        metavar="PATH",
        help="JSON file used to track failed image uploads",
    )
    args = parser.parse_args()

    if args.skip_images and args.only_failed_images:
        parser.error("--only-failed-images cannot be combined with --skip-images")

    bundle_id = args.bundle_id or os.environ.get("ASC_BUNDLE_ID", "").strip() or asc_client.require_bundle_id(None)
    icons_dir = Path(args.icons_dir).expanduser().resolve()
    failure_log = Path(args.failure_log).expanduser().resolve()

    dry_run = not args.apply
    if dry_run:
        print("─── DRY RUN — no changes will be written (pass --apply) ───\n")

    client = Client(dry_run)
    exit_code = sync(
        client,
        bundle_id,
        sync_images=not args.skip_images,
        icons_dir=icons_dir,
        failure_log=failure_log,
        only_failed_images=args.only_failed_images,
    )
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
