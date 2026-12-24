#!/usr/bin/env python3
"""Uploads, build selection, readiness and submission against a fake App Store Connect.

Every HTTP call is intercepted, so nothing here needs credentials or a network.

Run from anywhere:  python3 toolkit/test_api.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import requests

TOOLKIT = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLKIT))

# asc_client reads its config on import, so the project has to exist first.
_TMP = tempfile.TemporaryDirectory()
PROJECT = Path(_TMP.name).resolve()
(PROJECT / "asc.json").write_text(json.dumps({
    "bundleId": "app.test", "platforms": ["IOS", "MAC_OS"], "devices": ["iphone"],
    "locales": ["en-US", "de-DE"], "xcodeproj": "App.xcodeproj"}))
(PROJECT / "App.xcodeproj").mkdir()
(PROJECT / "App.xcodeproj" / "project.pbxproj").write_text("MARKETING_VERSION = 2.0;\n")
with mock.patch.dict(os.environ, {"ASC_CONFIG": str(PROJECT / "asc.json")}), \
        mock.patch.object(sys, "argv", ["test"]):
    import asc_client
    import app_screenshots
    import iap_review_screenshots
    import status
    import subscription_review_screenshots
    import version

ENGLISH = {"locale": "en-US", "description": "d", "keywords": "k", "supportUrl": "u",
           "whatsNew": "w", "promotionalText": "p"}


def row(kind: str, ident: str, **attributes) -> dict:
    return {"type": kind, "id": ident, "attributes": attributes}


class FakeStore:
    """Answers requests from `self.routes`; a value may be a function of the params."""

    def __init__(self) -> None:
        self.calls: list = []
        self.routes = {
            "/v1/apps": [row("apps", "app", bundleId="app.test")],
            "/v1/apps/app": row("apps", "app", contentRightsDeclaration="NONE"),
            "/v1/apps/app/appStoreVersions": [
                row("appStoreVersions", "ver", versionString="2.0",
                    appStoreState="PREPARE_FOR_SUBMISSION"),
                row("appStoreVersions", "old", versionString="1.0",
                    appStoreState="READY_FOR_SALE")],
            "/v1/builds": [],
            "/v1/appStoreVersions/ver/build": row(
                "builds", "b1", version="7", processingState="VALID",
                usesNonExemptEncryption=False),
            "/v1/apps/app/appInfos": [
                row("appInfos", "info", appStoreState="PREPARE_FOR_SUBMISSION")],
            "/v1/appInfos/info/appInfoLocalizations": [
                row("appInfoLocalizations", "il", locale="en-US", name="n", subtitle="s",
                    privacyPolicyUrl="u")],
            "/v1/appStoreVersions/ver/appStoreVersionLocalizations": [
                row("appStoreVersionLocalizations", "en", **ENGLISH)],
            "/v1/appStoreVersionLocalizations/en/appScreenshotSets": [
                row("appScreenshotSets", "set", screenshotDisplayType="APP_IPHONE_67")],
            "/v1/appScreenshotSets/set/appScreenshots": [
                row("appScreenshots", "s1", assetDeliveryState={"state": "COMPLETE"})],
            "/v1/appInfos/info/relationships/primaryCategory": row("appCategories", "GAMES"),
            "/v1/appInfos/info/ageRatingDeclaration": row("ageRatingDeclarations", "age"),
            "/v1/appStoreVersions/ver/appStoreReviewDetail": row(
                "appStoreReviewDetails", "rd", contactEmail="e", contactPhone="p", notes="n"),
        }

    def request(self, session, method, url, params=None, json=None, timeout=None, **_):
        path = urlsplit(url).path
        self.calls.append((method.upper(), path, params or {}, json, timeout))
        response = requests.Response()
        response.status_code = 200
        if method.upper() == "POST":
            payload = row(json["data"]["type"], "new", uploadOperations=[
                {"method": "PUT", "url": "https://upload.invalid/part"}])
        elif method.upper() == "GET":
            payload = self.routes.get(path)
            if callable(payload):
                payload = payload(params or {})
            if payload is None:
                response.status_code = 404
        else:
            payload = {}
        response._content = _dumps({"data": payload})
        return response

    def writes(self) -> list:
        return [(method, path) for method, path, *_ in self.calls if method != "GET"]


def _dumps(value) -> bytes:
    return json.dumps(value).encode()


class ApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        store = self.store
        for patcher in (
            mock.patch.object(requests.Session, "request",
                              lambda session, *a, **k: store.request(session, *a, **k)),
            mock.patch.object(asc_client, "token", return_value="t"),
            mock.patch("time.sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, module, *argv: str) -> tuple:
        """(exit code, everything printed)"""
        out, code = io.StringIO(), 0
        with mock.patch.object(sys, "argv", ["prog", *argv]), contextlib.redirect_stdout(out):
            try:
                module.main()
            except SystemExit as stop:
                code = stop.code
        if isinstance(code, str):
            out.write(code)
            code = 1
        return code or 0, out.getvalue()


class ClientTests(ApiTestCase):
    def test_every_request_has_a_timeout(self) -> None:
        api = asc_client.ASC()
        api.get("/v1/apps")
        api.get_soft("/v1/apps")
        api.paged("/v1/apps")
        api.post("/v1/x", {"data": {"type": "x"}})
        api.patch("/v1/x", {})
        api.delete("/v1/x")
        image = PROJECT / "blob.png"
        image.write_bytes(b"x")
        asc_client.upload([{"url": "https://upload.invalid/part"}], image)
        self.assertEqual(len(self.store.calls), 7)
        for method, path, _, _, timeout in self.store.calls:
            self.assertIsNotNone(timeout, f"{method} {path}")

    def test_token_is_renewed_before_it_expires(self) -> None:
        with mock.patch("time.time", return_value=1000.0) as now:
            api = asc_client.ASC()
            api.get("/v1/apps")
            self.assertEqual(asc_client.token.call_count, 1)
            now.return_value += 19 * 60
            asc_client.token.return_value = "fresh"
            api.get("/v1/apps")
        self.assertEqual(asc_client.token.call_count, 2)
        self.assertEqual(api.session.headers["Authorization"], "Bearer fresh")

    def test_a_network_failure_names_the_request(self) -> None:
        api = asc_client.ASC()
        with mock.patch.object(requests.Session, "request", side_effect=requests.Timeout("slow")):
            with self.assertRaises(SystemExit) as stop:
                api.get("/v1/apps")
        self.assertIn("GET /v1/apps", str(stop.exception))


class UploadTests(ApiTestCase):
    REJECTED = {"state": "FAILED", "errors": [{"code": "IMAGE_BAD_ASPECT_RATIO"}]}

    def setUp(self) -> None:
        super().setUp()
        from PIL import Image
        self.shots = PROJECT / "shots"
        (self.shots / "iphone69").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1320, 2868)).save(self.shots / "iphone69" / "01.png")
        Image.new("RGB", (1320, 2868)).save(self.shots / "pro.png")
        self.store.routes["/v1/appScreenshotSets/set/appScreenshots"] = []

    def deliver(self, resource: str, *states: dict) -> None:
        """The asset reports `states` in turn, then keeps repeating the last."""
        queue = list(states)
        self.store.routes[f"/v1/{resource}/new"] = lambda _: row(
            resource, "new", assetDeliveryState=queue.pop(0) if len(queue) > 1 else queue[0])

    def upload_screenshots(self) -> tuple:
        return self.run_main(app_screenshots, "--apply", "--locale", "en-US",
                             "--dir", str(self.shots))

    def upload_iap(self) -> tuple:
        self.store.routes["/v1/apps/app/inAppPurchasesV2"] = [
            row("inAppPurchases", "iap", productId="app.test.pro")]
        self.store.routes["/v1/apps/app/subscriptionGroups"] = []
        with mock.patch.object(iap_review_screenshots, "SHOTS_DIR", self.shots):
            return self.run_main(iap_review_screenshots, "--apply")

    def test_screenshot_success(self) -> None:
        self.deliver("appScreenshots", {"state": "COMPLETE"})
        code, out = self.upload_screenshots()
        self.assertEqual(code, 0, out)
        self.assertIn("done: 1 uploaded", out)

    def test_rejected_screenshot_is_a_failure(self) -> None:
        self.deliver("appScreenshots", self.REJECTED)
        code, out = self.upload_screenshots()
        self.assertEqual(code, 1, out)
        self.assertNotIn("1 uploaded", out)
        self.assertIn("01.png", out.splitlines()[-1])

    def test_a_late_rejection_is_seen(self) -> None:
        self.deliver("appScreenshots", *[{"state": "UPLOAD_COMPLETE"}] * 5, self.REJECTED)
        code, out = self.upload_screenshots()
        self.assertEqual(code, 1, out)

    def test_iap_success(self) -> None:
        self.deliver("inAppPurchaseAppStoreReviewScreenshots", {"state": "COMPLETE"})
        code, out = self.upload_iap()
        self.assertEqual(code, 0, out)
        self.assertIn("done: 1 uploaded", out)

    def test_rejected_iap_screenshot_is_a_failure(self) -> None:
        self.deliver("inAppPurchaseAppStoreReviewScreenshots", self.REJECTED)
        code, out = self.upload_iap()
        self.assertEqual(code, 1, out)
        self.assertNotIn("1 uploaded", out)

    def test_subscription_screenshot(self) -> None:
        self.store.routes["/v1/apps/app/subscriptionGroups"] = [row("subscriptionGroups", "g")]
        self.store.routes["/v1/subscriptionGroups/g/subscriptions"] = [
            row("subscriptions", "sub", productId="app.test.pro")]
        for state, expected in (({"state": "COMPLETE"}, 0), (self.REJECTED, 1)):
            with self.subTest(state=state["state"]):
                self.deliver("subscriptionAppStoreReviewScreenshots", state)
                with mock.patch.object(subscription_review_screenshots, "SHOTS_DIR", self.shots):
                    code, out = self.run_main(subscription_review_screenshots, "--apply")
                self.assertEqual(code, expected, out)


class BuildTests(ApiTestCase):
    def test_build_number_respects_platform_and_state(self) -> None:
        def builds(params):
            if params.get("filter[preReleaseVersion.platform]") != "IOS":
                return [row("builds", "mac", version="9", processingState="VALID")]
            if params.get("filter[processingState]") != "VALID" \
                    or params.get("filter[expired]") != "false":
                return [row("builds", "broken", version="9", processingState="INVALID")]
            return [row("builds", "ios", version="9", processingState="VALID")]

        self.store.routes["/v1/builds"] = builds
        code, out = self.run_main(version, "--attach-build", "--build", "9", "--apply")
        self.assertEqual(code, 0, out)
        patch = next(c for c in self.store.calls if c[0] == "PATCH")
        self.assertEqual(patch[3]["data"]["id"], "ios")


class ReadinessTests(ApiTestCase):
    VERSION_LOCALES = "/v1/appStoreVersions/ver/appStoreVersionLocalizations"

    def assertBlocked(self, needle: str) -> None:
        code, out = self.run_main(status)
        self.assertEqual(code, 1, out)
        self.assertIn(needle, out.splitlines()[-1])

    def test_ready(self) -> None:
        code, out = self.run_main(status)
        self.assertEqual(code, 0, out)
        self.assertIn("zero blockers", out)

    def test_incomplete_second_locale_blocks(self) -> None:
        self.store.routes[self.VERSION_LOCALES].append(
            row("appStoreVersionLocalizations", "de", **{**ENGLISH, "locale": "de-DE",
                                                       "whatsNew": None}))
        self.store.routes["/v1/appStoreVersionLocalizations/de/appScreenshotSets"] = []
        self.assertBlocked("de-DE what's new")

    def test_second_locale_may_inherit_screenshots(self) -> None:
        self.store.routes[self.VERSION_LOCALES].append(
            row("appStoreVersionLocalizations", "de", **{**ENGLISH, "locale": "de-DE"}))
        self.store.routes["/v1/appStoreVersionLocalizations/de/appScreenshotSets"] = []
        code, out = self.run_main(status)
        self.assertEqual(code, 0, out)

    def test_failed_screenshot_blocks(self) -> None:
        self.store.routes["/v1/appScreenshotSets/set/appScreenshots"].append(
            row("appScreenshots", "s2", assetDeliveryState={"state": "FAILED"}))
        self.assertBlocked("screenshots")

    def test_unanswered_export_compliance_blocks(self) -> None:
        self.store.routes["/v1/appStoreVersions/ver/build"]["attributes"][
            "usesNonExemptEncryption"] = None
        self.assertBlocked("export compliance")


class SubmitTests(ApiTestCase):
    def block(self) -> None:
        self.store.routes["/v1/apps/app"]["attributes"]["contentRightsDeclaration"] = None

    def test_ready_version_is_submitted(self) -> None:
        code, out = self.run_main(version, "--submit", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn(("PATCH", "/v1/reviewSubmissions/new"), self.store.writes())

    def test_blockers_stop_submission(self) -> None:
        self.block()
        code, out = self.run_main(version, "--submit", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("content rights", out)
        self.assertEqual(self.store.writes(), [])

    def test_blockers_can_be_overridden(self) -> None:
        self.block()
        code, out = self.run_main(version, "--submit", "--ignore-blockers", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn(("PATCH", "/v1/reviewSubmissions/new"), self.store.writes())

    def test_dry_run_writes_nothing(self) -> None:
        self.block()
        code, out = self.run_main(version, "--submit")
        self.assertEqual(code, 0, out)
        self.assertIn("content rights", out)
        self.assertEqual(self.store.writes(), [])


if __name__ == "__main__":
    unittest.main()
