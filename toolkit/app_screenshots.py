#!/usr/bin/env python3
"""Upload App Store listing screenshots via the App Store Connect API.

    app_screenshots.py                          # dry run: every family found, every locale
    app_screenshots.py --apply                  # upload into empty sets
    app_screenshots.py --apply --replace        # clear the chosen sets and re-upload
    app_screenshots.py --only ipad13            # one family (repeatable)
    app_screenshots.py --locale en-US           # one locale (repeatable)
    app_screenshots.py --platform MAC_OS        # the Mac version's screenshots
    app_screenshots.py --families               # print the family table and exit

Listing screenshots hang off an **appScreenshotSet**, which hangs off a version's
*localization*, one set per display type. The set must exist before anything can
be reserved into it; then each file goes through the three-step asset flow:
reserve, upload (pre-signed, no auth header), commit with an MD5.

Folder layout, under asc.json `paths.screenshots` (default
`marketing/screenshots/upload`):

    <family>/01-hero.png               shared: used for every locale without its own
    <locale>/<family>/01-hero.png      localized: wins for that locale

Files upload in natural filename order, which is the order on the product page,
so the number prefix is the running order — and the first frame is the only one
most people see. PNG or JPEG, **no alpha channel** (checked locally, fatal).

Sizes are *reported*, never enforced: Apple has changed accepted sizes before and
the API is the authority, so a guess here would reject valid files. A size that
matches none of the family's known canvases is flagged in the dry run.

Projects with legacy flat file names can map them instead of moving files:

    "screenshots": {"patterns": {"iphone65": "^AppStore\\\\d+\\\\.png$"}}

in asc.json; patterns are matched against file names directly in
`paths.screenshots`.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asset_library  # noqa: E402
from asc_client import (ASC, APP_PLATFORMS, CONFIG, LOCALES, PLATFORMS,  # noqa: E402
                        add_config_argument, alpha_problem, delivery_failed, delivery_state,
                        dimensions, ensure_config, file_name, md5, project_path, upload)

# family -> (screenshotDisplayType, platform, known canvases (portrait w x h), note)
FAMILIES = {
    "iphone69": ("APP_IPHONE_67", "IOS", [(1320, 2868), (1290, 2796), (1260, 2736)],
                 '6.9"/6.7" — the primary iPhone slot; Apple scales it down for smaller iPhones'),
    "iphone65": ("APP_IPHONE_65", "IOS", [(1284, 2778), (1242, 2688)],
                 '6.5" — accepted in place of 6.9" when 6.9" is not provided'),
    "iphone61": ("APP_IPHONE_61", "IOS", [(1206, 2622), (1179, 2556)], 
                 '6.3"/6.1" — listed as required on Apple\'s specifications page; upload it as well as 6.9"'),
    "iphone55": ("APP_IPHONE_55", "IOS", [(1242, 2208)], '5.5" — only for apps supporting old devices'),
    "iphoneduo": ("IPHONE_DUO_PROFILE", "IOS", [(1398, 2034), (2007, 2853)],
                 "iPhone Duo, outer or inner display — required from April 2027 for apps on the iOS 27.1 SDK"),
    "ipad13":   ("APP_IPAD_PRO_3GEN_129", "IOS", [(2064, 2752), (2048, 2732)],
                 '13" — REQUIRED if the app runs on iPad; 12.9" (2048x2732) alone does not satisfy it'),
    "ipad11":   ("APP_IPAD_PRO_3GEN_11", "IOS", [(1668, 2420), (1668, 2388), (1640, 2360), (1488, 2266)],
                 '11" — optional'),
    "watch":    ("APP_WATCH_ULTRA", "IOS", [(422, 514), (410, 502)], "Apple Watch Ultra — the primary watch slot"),
    "watch10":  ("APP_WATCH_SERIES_10", "IOS", [(416, 496), (374, 446)], "Apple Watch Series 10"),
    "mac":      ("APP_DESKTOP", "MAC_OS", [(2880, 1800), (2560, 1600), (1440, 900), (1280, 800)],
                 "Mac — 16:10, landscape"),
    "tv":       ("APP_APPLE_TV", "TV_OS", [(3840, 2160), (1920, 1080)], "Apple TV — landscape"),
    "vision":   ("APP_APPLE_VISION_PRO", "VISION_OS", [(3840, 2160)], "Apple Vision Pro"),
}
# No screenshot set exists for these: they are placed from the Asset Library, in this group.
LIBRARY_FAMILIES = {"iphoneduo"}
PLATFORM_FAMILIES = {p: tuple(n for n, f in FAMILIES.items() if f[1] == p) for p in PLATFORMS}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


def natural(path: Path):
    """02 before 10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", path.name)]


SET_LIMIT = 10  # screenshots per set


def images_in(folder: Path) -> list:
    if not folder.is_dir():
        return []
    return sorted((f for f in folder.iterdir() if f.suffix.lower() in IMAGE_SUFFIXES),
                  key=natural)


def files_for(root: Path, family: str, locale: str) -> tuple:
    """(files, source label) for one family in one locale."""
    ensure_config()
    patterns = ((CONFIG.get("screenshots") or {}).get("patterns") or {})
    if family in patterns:
        rx = re.compile(patterns[family])
        return sorted((f for f in images_in(root) if rx.match(f.name)), key=natural), "pattern"
    localized = images_in(root / file_name(locale, "locale") / family)
    if localized:
        return localized, f"{locale}/{family}"
    return images_in(root / family), f"{family} (shared)"


def size_flag(path: Path, family: str) -> str:
    size = dimensions(path)
    if size is None:
        return "?"
    known = FAMILIES[family][2]
    ok = size in known or (size[1], size[0]) in known
    label = f"{size[0]}x{size[1]}"
    return label if ok else f"{label}   <- not a known {family} canvas " \
                            f"({', '.join(f'{w}x{h}' for w, h in known)})"


def screenshot_set(api: ASC, loc_id: str, display_type: str, create: bool):
    """(set id, existing screenshots), creating the set if asked."""
    for s in api.paged(f"/v1/appStoreVersionLocalizations/{loc_id}/appScreenshotSets"):
        if s["attributes"].get("screenshotDisplayType") == display_type:
            return s["id"], api.paged(f"/v1/appScreenshotSets/{s['id']}/appScreenshots")
    if not create:
        return None, []
    created = api.post("/v1/appScreenshotSets", {"data": {
        "type": "appScreenshotSets",
        "attributes": {"screenshotDisplayType": display_type},
        "relationships": {"appStoreVersionLocalization": {
            "data": {"type": "appStoreVersionLocalizations", "id": loc_id}}},
    }})
    return created["data"]["id"], []


def put(api: ASC, set_id: str, path: Path) -> tuple[str, str]:
    """(screenshot id, delivery state)"""
    asset = api.post("/v1/appScreenshots", {"data": {
        "type": "appScreenshots",
        "attributes": {"fileName": path.name, "fileSize": path.stat().st_size},
        "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": set_id}}},
    }})["data"]
    upload(asset["attributes"].get("uploadOperations") or [], path)
    api.patch(f"/v1/appScreenshots/{asset['id']}", {"data": {
        "type": "appScreenshots", "id": asset["id"],
        "attributes": {"uploaded": True, "sourceFileChecksum": md5(path)}}})
    return asset["id"], delivery_state(api, f"/v1/appScreenshots/{asset['id']}")


def replace_set(api: ASC, set_id: str, existing: list, files: list) -> str | None:
    """Swap the set's screenshots for `files`. Returns why it stopped, or None.

    The current ones go only once the new ones are accepted, so a failure never
    leaves the set empty. A set holds 10, so a full one has to give up one of its
    own for each new one that doesn't fit: the last, one at a time.
    """
    if len(files) > SET_LIMIT:
        sys.exit(f"{len(files)} files, but a set holds {SET_LIMIT}; nothing was changed")

    def delete(shot_id: str) -> None:
        api.delete(f"/v1/appScreenshots/{shot_id}")

    old = []
    for shot in existing:  # a failed upload shows nothing but still takes up a place
        state = (shot["attributes"].get("assetDeliveryState") or {}).get("state")
        if state in ("FAILED", "AWAITING_UPLOAD"):
            delete(shot["id"])
        else:
            old.append(shot["id"])

    new = []  # (id, path, state)
    for path in files:
        if old and len(old) + len(new) >= SET_LIMIT:
            delete(old.pop())
        shot_id, state = put(api, set_id, path)
        new.append((shot_id, path, state))
        if delivery_failed(state):
            break
        print(f"  uploaded {path.name}  {state}")

    for shot_id, path, state in new:
        if state.startswith("still processing"):  # it could yet be refused
            state = delivery_state(api, f"/v1/appScreenshots/{shot_id}", tries=60)
        if delivery_failed(state):
            delete(shot_id)
        elif not state.startswith("still processing"):
            continue
        return (f"{path.name}  {state}\n           kept {len(old)} of the previous "
                "screenshots beside the new ones; run --replace again to finish")
    for shot_id in old:
        delete(shot_id)
    return None


def print_families() -> None:
    for name, (display, platform, sizes, note) in FAMILIES.items():
        print(f"  {name:<9} {display:<24} {platform:<9} "
              f"{', '.join(f'{w}x{h}' for w, h in sizes)}\n            {note}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_config_argument(parser)
    parser.add_argument("--apply", action="store_true", help="actually upload")
    parser.add_argument("--replace", action="store_true",
                        help="swap the existing screenshots in the chosen sets for these; "
                             "they are deleted once the new ones are accepted")
    parser.add_argument("--only", choices=sorted(FAMILIES), action="append",
                        help="limit to a device family (repeatable)")
    parser.add_argument("--locale", action="append",
                        help=f"limit to a locale (repeatable; default: {', '.join(LOCALES)})")
    parser.add_argument("--platform", choices=PLATFORMS, default=APP_PLATFORMS[0])
    parser.add_argument("--bundle-id")
    parser.add_argument("--version", help="version string (default: the editable one)")
    parser.add_argument("--dir", type=Path, help="root folder (default: asc.json paths.screenshots)")
    parser.add_argument("--families", action="store_true", help="print the family table and exit")
    args = parser.parse_args()

    if args.families:
        print_families()
        return

    root = args.dir or project_path("screenshots")
    allowed = PLATFORM_FAMILIES[args.platform]
    wrong = [n for n in (args.only or ()) if n not in allowed]
    if wrong:
        sys.exit(f"--only {', '.join(wrong)} is not a {args.platform} family "
                 f"(its families: {', '.join(allowed)})")
    families = args.only or allowed
    locales = args.locale or list(LOCALES)

    plan = {}  # (locale, family) -> files
    for locale in locales:
        for family in families:
            files, source = files_for(root, family, locale)
            if files:
                plan[(locale, family)] = (files, source)
    if not plan:
        sys.exit(f"no screenshots found under {root} for {args.platform} "
                 f"(expected <family>/NN-name.png with family in: {', '.join(families)})")

    problems = [(f, why) for files, _ in plan.values() for f in files if (why := alpha_problem(f))]
    for path, why in problems:
        print(f"  INVALID {path.relative_to(root)}  {why}")
    if problems:
        sys.exit(f"\n{len(problems)} file(s) would be rejected — fix before uploading")

    api = ASC()
    app = api.app_id(args.bundle_id)
    version = api.store_version(app, args.version, args.platform)
    print(f"{args.platform} version {version['attributes'].get('versionString')} "
          f"[{version['attributes'].get('appStoreState')}]\n")

    total, failed = 0, []
    for (locale, family), (files, source) in plan.items():
        display_type = FAMILIES[family][0]
        loc = api.version_localization(version["id"], locale)
        if loc is None:
            print(f"[{locale} {family}] no {locale} localization on this version — "
                  "add the locale in App Store Connect (or push its listing) first\n")
            continue
        in_library = family in LIBRARY_FAMILIES
        if in_library:
            existing = asset_library.placements(api, loc["id"], "APP_SCREENSHOT", display_type)
        else:
            _, existing = screenshot_set(api, loc["id"], display_type, create=False)
        print(f"[{locale} {family}] {display_type} from {source}: "
              f"{len(existing)} already uploaded")
        if existing and not args.replace:
            print("  nothing to do — pass --replace to clear and re-upload\n")
            continue
        for path in files:
            print(f"  UPLOAD  {path.name}  ({size_flag(path, family)}, "
                  f"{path.stat().st_size / 1e6:.2f} MB)")
        if existing:
            print(f"  DELETE  {len(existing)} existing, once the new ones are accepted")
        if len(files) > SET_LIMIT:
            print(f"  !! more than {SET_LIMIT} files; App Store Connect keeps at most "
                  f"{SET_LIMIT} per set")
        print()
        if not args.apply:
            total += len(files)
            continue
        if in_library:
            # Upload everything first, so a refused image leaves the current ones in place.
            library = asset_library.library_id(api, app)
            images = [asset_library.put(api, library, path, family, "APP_SCREENSHOTS_AND_PREVIEWS")
                      for path in files]
            asset_library.unplace(api, existing)
            for image in images:
                asset_library.place(api, loc["id"], image, "APP_SCREENSHOT", display_type)
                total += 1
            print(f"  placed   {len(images)}\n")
            continue
        set_id, _ = screenshot_set(api, loc["id"], display_type, create=True)
        if existing:
            problem = replace_set(api, set_id, existing, files)
            if problem:
                print(f"  !!       {problem}")
                failed.append(f"{locale}/{family}/{problem.split("  ")[0]}")
            else:
                print(f"  removed  {len(existing)} previous")
                total += len(files)
            print()
            continue
        for path in files:
            _, state = put(api, set_id, path)
            if delivery_failed(state):
                print(f"  !!       {path.name}  {state}")
                failed.append(f"{locale}/{family}/{path.name}")
            else:
                print(f"  uploaded {path.name}  {state}")
                total += 1
        print()

    print(f"done: {total} uploaded" if args.apply
          else f"dry run: {total} to upload. Re-run with --apply to write.")
    if failed:
        sys.exit(f"{len(failed)} rejected by App Store Connect (fix, then --replace): "
                 + ", ".join(failed))


if __name__ == "__main__":
    main()
