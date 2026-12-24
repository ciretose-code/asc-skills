"""Upload images to an app's Asset Library and place them on a version localization.

Shared by creative_assets.py and app_screenshots.py. An image is reserved, uploaded and
committed in the library, then *placed*; deleting a placement leaves the image there.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from asc_client import ASC, md5, upload

UNSETTLED = ("AWAITING_UPLOAD", "UPLOAD_COMPLETE")
UNUSABLE = (*UNSETTLED, "FAILED", "REJECTED", "ARCHIVED")


def library_id(api: ASC, app: str) -> str:
    return api.get(f"/v1/apps/{app}/assetLibrary")["data"]["id"]


def put(api: ASC, library: str, path: Path, label: str, category: str) -> str:
    """The library image for this exact file, uploading it if it is not there yet."""
    reference = f"{label} {md5(path)[:12]}"
    for image in api.paged(f"/v1/appAssetLibraries/{library}/images",
                           **{"filter[referenceName]": reference}):
        attributes = image["attributes"]
        if attributes.get("referenceName") == reference and attributes.get("state") not in UNUSABLE:
            print(f"  library  {path.name}  already uploaded")
            return image["id"]
    image = api.post("/v1/appAssetLibraryImages", {"data": {
        "type": "appAssetLibraryImages",
        "attributes": {"fileName": path.name, "fileSize": path.stat().st_size,
                       "category": category, "referenceName": reference},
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


def placements(api: ASC, loc_id: str, placement: str, group: str | None = None) -> list:
    """What is placed now, optionally in one display group."""
    return [p for p in api.paged(f"/v1/appStoreVersionLocalizations/{loc_id}/placements",
                                 **{"filter[placementType]": placement})
            if p["attributes"].get("placementType") == placement
            and group in (None, p["attributes"].get("placementGroup"))]


def place(api: ASC, loc_id: str, image: str, placement: str, group: str | None = None) -> None:
    attributes = {"placementType": placement} | ({"placementGroup": group} if group else {})
    api.post("/v1/appAssetLibraryPlacements", {"data": {
        "type": "appAssetLibraryPlacements",
        "attributes": attributes,
        "relationships": {
            "image": {"data": {"type": "appAssetLibraryImages", "id": image}},
            "appStoreVersionLocalization": {
                "data": {"type": "appStoreVersionLocalizations", "id": loc_id}}},
    }})


def unplace(api: ASC, placed: list) -> None:
    for old in placed:
        api.delete(f"/v1/appAssetLibraryPlacements/{old['id']}")
