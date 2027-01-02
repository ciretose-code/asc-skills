#!/usr/bin/env python3
"""Read-only readiness report: what is still missing before this version can be submitted.

    status.py                       # the editable version on the app's first platform
    status.py --platform MAC_OS     # the editable Mac version
    status.py --version 1.8

Makes GET requests only, so it is safe to run at any time and never needs
`--apply`. Prints one line per requirement and exits non-zero if any blocker
remains, so it can gate a release script.

It reports what App Store Connect will insist on at submission, in the order
they tend to be forgotten: a processed build attached to the version, the store
copy and URLs, screenshots for every device family the app ships on, the
category and age rating, and reviewer contact details.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from asc_client import (ASC, APP_PLATFORMS, CONFIG, LOCALES, PLATFORMS,  # noqa: E402
                        add_config_argument, ensure_config, project_version)
from app_screenshots import FAMILIES  # noqa: E402  (display types)

ensure_config()
LOCALE = LOCALES[0]
DEVICES = set(CONFIG.get("devices") or ("iphone",))

# What App Store Connect insists on, per platform: each entry is satisfied by
# any one of its families. iPhone 6.5" substitutes for 6.9"; iPad 12.9" does
# NOT substitute for 13" (both upload into the same 13" display type, though).
REQUIRED_SETS = {
    "IOS": [("iphone", ("iphone69", "iphone65"))]
           + ([("ipad", ("ipad13",))] if "ipad" in DEVICES else [])
           + ([("watch", ("watch", "watch10"))] if "watch" in DEVICES else []),
    "MAC_OS": [("mac", ("mac",))],
    "TV_OS": [("tv", ("tv",))],
    "VISION_OS": [("vision", ("vision",))],
}
RELEASED = ("READY_FOR_SALE", "REPLACED_WITH_NEW_VERSION", "REMOVED_FROM_SALE",
            "DEVELOPER_REMOVED_FROM_SALE")
# Rejected by Apple, or reserved and never uploaded. Neither is a usable screenshot.
BROKEN_ASSET = ("FAILED", "AWAITING_UPLOAD")
blockers: list[str] = []


def check(ok: bool, label: str, detail: str = "", *, blocker: bool = True) -> None:
    """Print one requirement. Failing ones count as blockers unless marked advisory."""
    if ok:
        print(f"  ok       {label}" + (f"  {detail}" if detail else ""))
        return
    print(f"  {'MISSING ' if blocker else 'note    '} {label}" + (f"  {detail}" if detail else ""))
    if blocker:
        blockers.append(label)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_config_argument(parser)
    parser.add_argument("--bundle-id")
    parser.add_argument("--platform", choices=PLATFORMS, default=APP_PLATFORMS[0])
    parser.add_argument("--version", help="version string (default: the editable version "
                        "on --platform)")
    args = parser.parse_args()

    api = ASC()
    app = api.app_id(args.bundle_id)
    version = api.store_version(app, args.version, args.platform)
    vstr = version["attributes"].get("versionString")
    print(f"{args.bundle_id or app}  {args.platform} version {vstr}  "
          f"[{version['attributes'].get('appStoreState')}]\n")

    found = readiness(api, app, version, args.platform)
    print()
    if found:
        print(f"{len(found)} blocker(s): " + ", ".join(found))
        sys.exit(1)
    print("zero blockers")


def localizations(api: ASC, path: str) -> dict:
    return {l["attributes"].get("locale"): l for l in api.paged(path)}


def check_locale(api: ASC, locale: str, info_loc: dict | None, ver_loc: dict | None,
                 platform: str, released: bool) -> None:
    """Copy and screenshots for one locale. App Store Connect falls back to the
    primary locale for app-level copy and for a missing screenshot set, so those
    block only there."""
    primary = locale == LOCALE
    tag = "" if primary else f"{locale} "
    ia = (info_loc or {}).get("attributes", {})
    va = (ver_loc or {}).get("attributes", {})

    print(f"\nstore copy ({locale}):")
    check(bool(ia.get("name")), f"{tag}name", blocker=primary)
    check(bool(ia.get("privacyPolicyUrl")), f"{tag}privacy policy URL", blocker=primary)
    check(bool(va.get("description")), f"{tag}description")
    check(bool(va.get("keywords")), f"{tag}keywords")
    check(bool(va.get("supportUrl")), f"{tag}support URL")
    if released:
        check(bool(va.get("whatsNew")), f"{tag}what's new", "(required for an update)")
    else:
        print("  n/a      what's new  (first release: App Store Connect does not take it)")
    check(bool(ia.get("subtitle")), f"{tag}subtitle", blocker=False)
    check(bool(va.get("promotionalText")), f"{tag}promotional text", blocker=False)

    print(f"\nscreenshots ({locale}):")
    usable, broken = {}, {}
    if ver_loc:
        for s in api.paged(f"/v1/appStoreVersionLocalizations/{ver_loc['id']}/appScreenshotSets"):
            display = s["attributes"].get("screenshotDisplayType")
            states = [(shot["attributes"].get("assetDeliveryState") or {}).get("state")
                      for shot in api.paged(f"/v1/appScreenshotSets/{s['id']}/appScreenshots")]
            bad = sum(state in BROKEN_ASSET for state in states)
            usable[display] = len(states) - bad
            if bad:
                broken[display] = bad
    for label, families in REQUIRED_SETS[platform]:
        counts = {f: usable.get(FAMILIES[f][0], 0) for f in families}
        check(max(counts.values()) > 0, f"{tag}{label} screenshots",
              "  ".join(f"{f}={n}" for f, n in counts.items()), blocker=primary)
    if platform == "IOS" and "iphone" in DEVICES and primary:
        # Apple's specifications page lists this size as required. Whether App Store Connect
        # refuses a submission without it is unconfirmed, so it doesn't block.
        medium = usable.get(FAMILIES["iphone61"][0], 0)
        check(medium > 0, "iphone medium screenshots",
              f"iphone61={medium}" + ("" if medium else "  (Apple lists 1206x2622 or 1179x2556 as required)"),
              blocker=False)
    for display, count in broken.items():
        check(False, f"{tag}{display} screenshots failed processing",
              f"({count}; re-upload with app_screenshots.py --replace)")


def readiness(api: ASC, app: str, version: dict, platform: str) -> list[str]:
    """Print the checklist for `version` and return what blocks submission."""
    blockers.clear()
    vid = version["id"]
    vstr = version["attributes"].get("versionString")

    print("version:")
    local = project_version()
    check(local == vstr, "project version matches App Store Connect",
          f"(project {local}, App Store Connect {vstr})")

    print("\nbuild:")
    builds = api.get("/v1/builds", **{"filter[app]": app, "sort": "-uploadedDate",
                                      "limit": 5}).get("data", [])
    for b in builds[:3]:
        a = b["attributes"]
        print(f"  build    {a.get('version')}  {a.get('processingState')}  "
              f"uploaded {a.get('uploadedDate', '?')[:10]}"
              + ("  EXPIRED" if a.get("expired") else ""))
    attached = api.get_soft(f"/v1/appStoreVersions/{vid}/build")
    attached_data = (attached or {}).get("data")
    if attached_data:
        a = attached_data["attributes"]
        check(a.get("processingState") == "VALID", "a processed build is attached",
              f"(build {a.get('version')}, {a.get('processingState')})")
        check(not a.get("expired"), "the attached build has not expired")
    else:
        check(False, "a processed build is attached",
              "— none attached; pick one under the version's Build section")
    if attached_data:
        exempt = attached_data["attributes"].get("usesNonExemptEncryption")
        check(exempt is not None, "export compliance",
              f"(usesNonExemptEncryption={exempt})" if exempt is not None
              else "— unanswered on the attached build")

    info = api.editable_app_info(app)
    info_locs = localizations(api, f"/v1/appInfos/{info['id']}/appInfoLocalizations")
    ver_locs = localizations(api, f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")
    released = any(v["id"] != vid and v["attributes"].get("appStoreState") in RELEASED
                   for v in api.versions(app, platform))
    # Every locale on the version is reviewed, whether or not asc.json lists it.
    for locale in [LOCALE, *sorted(set(ver_locs) - {LOCALE})]:
        check_locale(api, locale, info_locs.get(locale), ver_locs.get(locale),
                     platform, released)
    for locale in LOCALES[1:]:
        if locale not in ver_locs:
            print()
            check(False, f"{locale} localization",
                  "— in asc.json but not on this version", blocker=False)

    print("\napp information:")
    category = api.get_soft(f"/v1/appInfos/{info['id']}/relationships/primaryCategory")
    check(bool((category or {}).get("data")), "primary category")
    age = api.get_soft(f"/v1/appInfos/{info['id']}/ageRatingDeclaration")
    check(bool((age or {}).get("data")), "age rating declaration")

    app_attrs = api.get(f"/v1/apps/{app}")["data"]["attributes"]
    check(bool(app_attrs.get("contentRightsDeclaration")), "content rights declaration",
          f"({app_attrs.get('contentRightsDeclaration') or 'unset'})")

    print("\nreview:")
    review = (api.get_soft(f"/v1/appStoreVersions/{vid}/appStoreReviewDetail") or {}).get("data")
    ra = (review or {}).get("attributes", {})
    check(bool(ra.get("contactEmail") and ra.get("contactPhone")),
          "reviewer contact details", "(email and phone)")
    check(bool(ra.get("notes")), "review notes", blocker=False)
    return list(blockers)


if __name__ == "__main__":
    main()
