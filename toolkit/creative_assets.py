#!/usr/bin/env python3
"""Upload the product page header and search results images (iOS 27 and later).

    creative_assets.py                      # dry run: every locale, both placements
    creative_assets.py --check              # check the files only; no credentials needed
    creative_assets.py --guides <dir>       # copies with the safe area outlined
    creative_assets.py --apply              # upload and place where nothing is placed yet
    creative_assets.py --apply --replace    # put the new image in place of the current one
    creative_assets.py --specs              # print sizes and safe areas

One universal image can fill both placements, or each can have its own. Files go
under asc.json `paths.creative` (default `marketing/creative`):

    universal.png            both placements
    header.png               product page header; wins over universal there
    search.png (or .jpg)     search results; wins over universal there
    <locale>/universal.png   localized: that locale uses its own folder's files first

These live in the app's **Asset Library**, not in a screenshot set: the image is
reserved, uploaded and committed there, then *placed* on a version localization.
Replacing swaps the placement and leaves the old image in the library.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from asc_client import (ASC, APP_PLATFORMS, LOCALES, PLATFORMS,  # noqa: E402
                        add_config_argument, alpha_problem, dimensions, md5, project_path,
                        upload)

HEADER, SEARCH = "PRODUCT_PAGE_HEADER_ASSET", "APP_STORE_SEARCH_RESULTS_ASSET"
PLACEMENTS = {HEADER: "header", SEARCH: "search"}

# kind -> (min size, max size, extensions, safe area x/y/w/h on the max size). From
# /v1/appAssetLibraryRefData and Apple's "Creative assets specifications".
SPECS = {
    "universal": ((5244, 2950), (5244, 2950), (".png",), (1921, 660, 1402, 962)),
    "header": ((3840, 1646), (3840, 1646), (".png",), (1097, 493, 1646, 661)),
    "search": ((1920, 1280), (3840, 2560), (".png", ".jpg", ".jpeg"), (836, 765, 2168, 1030)),
}
UNSETTLED = ("AWAITING_UPLOAD", "UPLOAD_COMPLETE")
UNUSABLE = (*UNSETTLED, "FAILED", "REJECTED", "ARCHIVED")


def find(folder: Path, kind: str) -> Path | None:
    return next((p for ext in SPECS[kind][2] if (p := folder / f"{kind}{ext}").is_file()), None)


def file_for(root: Path, placement: str, locale: str) -> tuple | None:
    """(file, kind): the locale's own files first, a specific image before universal."""
    for folder in (root / locale, root):
        for kind in (PLACEMENTS[placement], "universal"):
            if path := find(folder, kind):
                return path, kind
    return None


def problem(path: Path, kind: str) -> str | None:
    """Unlike screenshots, the accepted sizes come from the API itself, so enforce them."""
    size = dimensions(path)
    if size is None:
        return "could not read the image size"
    (min_w, min_h), (max_w, max_h), _, _ = SPECS[kind]
    w, h = size
    if not (min_w <= w <= max_w and min_h <= h <= max_h and abs(w * max_h - h * max_w) <= max_w):
        wanted = f"{max_w}x{max_h}" if (min_w, min_h) == (max_w, max_h) else \
            f"{min_w}x{min_h} to {max_w}x{max_h} at the same shape"
        return f"{w}x{h}; {kind} must be {wanted}"
    return alpha_problem(path)


def safe_area(kind: str, size: tuple) -> tuple:
    """x, y, w, h of the safe area at `size`."""
    scale = size[0] / SPECS[kind][1][0]
    return tuple(round(v * scale) for v in SPECS[kind][3])


def draw_guides(files: dict, root: Path, out: Path) -> None:
    from PIL import Image, ImageDraw
    for path, kind in files.items():
        with Image.open(path) as im:
            guide = im.convert("RGB")
        x, y, w, h = safe_area(kind, guide.size)
        ImageDraw.Draw(guide).rectangle((x, y, x + w, y + h), outline=(255, 43, 214),
                                        width=max(4, guide.width // 400))
        target = out / path.relative_to(root).with_suffix(".png")
        target.parent.mkdir(parents=True, exist_ok=True)
        guide.save(target)
        print(f"  guide    {target}")


def put(api: ASC, library: str, path: Path, kind: str) -> str:
    """The library image for this exact file, uploading it if it is not there yet."""
    reference = f"{kind} {md5(path)[:12]}"
    for image in api.paged(f"/v1/appAssetLibraries/{library}/images",
                           **{"filter[referenceName]": reference}):
        attributes = image["attributes"]
        if attributes.get("referenceName") == reference and attributes.get("state") not in UNUSABLE:
            print(f"  library  {path.name}  already uploaded")
            return image["id"]
    image = api.post("/v1/appAssetLibraryImages", {"data": {
        "type": "appAssetLibraryImages",
        "attributes": {"fileName": path.name, "fileSize": path.stat().st_size,
                       "category": "CREATIVE_ASSETS", "referenceName": reference},
        "relationships": {"assetLibrary": {"data": {"type": "appAssetLibraries", "id": library}}},
    }})["data"]
    upload(image["attributes"].get("uploadOperations") or [], path)
    api.patch(f"/v1/appAssetLibraryImages/{image['id']}", {"data": {
        "type": "appAssetLibraryImages", "id": image["id"], "attributes": {"uploaded": True}}})
    state = None
    for _ in range(30):
        attributes = api.get(f"/v1/appAssetLibraryImages/{image['id']}")["data"]["attributes"]
        state = attributes.get("state")
        if state in ("FAILED", "REJECTED"):
            why = "; ".join(d.get("description") or d.get("code") or "?"
                            for d in attributes.get("stateDetails") or [])
            sys.exit(f"{path.name} was refused: {why or state}")
        if state and state not in UNSETTLED:
            print(f"  uploaded {path.name}  {state}")
            return image["id"]
        time.sleep(2)
    sys.exit(f"{path.name} is still processing ({state}); run this again in a few minutes")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_config_argument(parser)
    parser.add_argument("--apply", action="store_true", help="actually upload and place")
    parser.add_argument("--replace", action="store_true",
                        help="replace what is already placed")
    parser.add_argument("--check", action="store_true", help="check the files and stop")
    parser.add_argument("--guides", type=Path, metavar="DIR",
                        help="write copies with the safe area outlined, and stop")
    parser.add_argument("--specs", action="store_true", help="print sizes and safe areas")
    parser.add_argument("--only", choices=sorted(PLACEMENTS.values()), help="one placement")
    parser.add_argument("--locale", action="append",
                        help=f"limit to a locale (repeatable; default: {', '.join(LOCALES)})")
    parser.add_argument("--platform", choices=PLATFORMS, default=APP_PLATFORMS[0])
    parser.add_argument("--bundle-id")
    parser.add_argument("--version", help="version string (default: the editable one)")
    parser.add_argument("--dir", type=Path, help="root folder (default: asc.json paths.creative)")
    args = parser.parse_args()

    if args.specs:
        for kind, (low, high, extensions, (x, y, w, h)) in SPECS.items():
            sizes = f"{high[0]}x{high[1]}" if low == high else \
                f"{low[0]}x{low[1]} to {high[0]}x{high[1]}"
            print(f"  {kind:<10} {sizes}  {' '.join(extensions)}\n"
                  f"             safe area {w}x{h} at x {x}, y {y}"
                  + ("" if low == high else " (on the largest size)"))
        return

    root = (args.dir or project_path("creative")).resolve()
    placements = [p for p, name in PLACEMENTS.items() if args.only in (None, name)]
    plan = {(locale, placement): found for locale in args.locale or LOCALES
            for placement in placements if (found := file_for(root, placement, locale))}
    if not plan:
        sys.exit(f"nothing found under {root} (expected universal.png, or header.png / search.png)")
    files = dict(plan.values())
    bad = 0
    for path, kind in files.items():
        why = problem(path, kind)
        bad += bool(why)
        print(f"  {'INVALID' if why else 'ok     '}  {path.relative_to(root)}  {why or ''}".rstrip())
    if bad:
        sys.exit(f"\n{bad} file(s) would be rejected — fix before uploading")
    if args.guides:
        draw_guides(files, root, args.guides)
    if args.guides or args.check:
        return

    api = ASC()
    app = api.app_id(args.bundle_id)
    version = api.store_version(app, args.version, args.platform)
    print(f"\n{args.platform} version {version['attributes'].get('versionString')} "
          f"[{version['attributes'].get('appStoreState')}]\n")

    library, images, total = None, {}, 0
    for (locale, placement), (path, kind) in plan.items():
        loc = api.version_localization(version["id"], locale)
        if loc is None:
            print(f"[{locale} {PLACEMENTS[placement]}] no {locale} localization on this version — "
                  "add the locale first\n")
            continue
        placed = [p for p in api.paged(f"/v1/appStoreVersionLocalizations/{loc['id']}/placements",
                                       **{"filter[placementType]": placement})
                  if p["attributes"].get("placementType") == placement]
        print(f"[{locale} {PLACEMENTS[placement]}] {len(placed)} placed")
        if placed and not args.replace:
            print("  nothing to do — pass --replace to swap it\n")
            continue
        total += 1
        if not args.apply:
            print(f"  {'REPLACE' if placed else 'PLACE  '}  {path.relative_to(root)}\n")
            continue
        library = library or api.get(f"/v1/apps/{app}/assetLibrary")["data"]["id"]
        # Upload first, so a refused image leaves the current one in place.
        if path not in images:
            images[path] = put(api, library, path, kind)
        for old in placed:
            api.delete(f"/v1/appAssetLibraryPlacements/{old['id']}")
        api.post("/v1/appAssetLibraryPlacements", {"data": {
            "type": "appAssetLibraryPlacements",
            "attributes": {"placementType": placement},
            "relationships": {
                "image": {"data": {"type": "appAssetLibraryImages", "id": images[path]}},
                "appStoreVersionLocalization": {
                    "data": {"type": "appStoreVersionLocalizations", "id": loc["id"]}}},
        }})
        print("  placed\n")

    print(f"done: {total} placed" if args.apply
          else f"dry run: {total} to place. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
