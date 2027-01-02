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
    import compose_captions
    import creative_assets
    import game_center_achievements
    import iap_review_screenshots
    import iap_setup
    import listing
    import status
    import subscription_review_screenshots
    import subscription_setup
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

    def answer(self, status: int = 200, body: bytes = b"{}", sent: list | None = None):
        """Make every request return this, recording what was asked for."""
        def request(session, method, url, **kwargs):
            if sent is not None:
                sent.append((url, kwargs))
                assert len(sent) < 5, "endless requests"
            response = requests.Response()
            response.status_code, response._content = status, body
            return response
        return mock.patch.object(requests.Session, "request", request)

    def test_the_token_only_goes_to_apple(self) -> None:
        api = asc_client.ASC()
        for url in ("https://evil.test/v1/apps", "http://api.appstoreconnect.apple.com/v1/apps",
                    "https://api.appstoreconnect.apple.com.evil.test/v1/apps",
                    "https://api.appstoreconnect.apple.com@evil.test/v1/apps"):
            sent: list = []
            with self.subTest(url), self.answer(sent=sent):
                with self.assertRaises(SystemExit) as stop:
                    api.request("GET", url)
                self.assertIn("refusing", str(stop.exception))
                self.assertEqual(sent, [])

    def test_a_next_page_elsewhere_is_refused(self) -> None:
        api, sent = asc_client.ASC(), []
        body = b'{"data": [], "links": {"next": "https://evil.test/v1/apps?cursor=2"}}'
        with self.answer(body=body, sent=sent), self.assertRaises(SystemExit):
            api.paged("/v1/apps")
        self.assertEqual([url for url, _ in sent], ["https://api.appstoreconnect.apple.com/v1/apps"])

    def test_a_redirect_is_an_error_and_not_followed(self) -> None:
        api, sent = asc_client.ASC(), []
        image = PROJECT / "blob.png"
        image.write_bytes(b"x")
        with self.answer(status=302, sent=sent):
            for call in (lambda: api.get("/v1/apps"), lambda: api.get_soft("/v1/apps"),
                         lambda: asc_client.upload([{"url": "https://upload.invalid/p"}], image)):
                with self.assertRaises(SystemExit) as stop:
                    call()
                self.assertIn("302", str(stop.exception))
        self.assertEqual([k.get("allow_redirects") for _, k in sent], [False] * 3)

    def test_unsafe_upload_operations_send_nothing(self) -> None:
        image = PROJECT / "blob.png"
        image.write_bytes(b"x")
        good = {"url": "https://upload.invalid/1"}
        for bad in ({"url": "http://upload.invalid/2"}, {"url": "file:///etc/hosts"},
                    {"url": "https://upload.invalid/2", "method": "DELETE"}):
            sent: list = []
            with self.subTest(bad), self.answer(sent=sent), self.assertRaises(SystemExit):
                asc_client.upload([good, bad], image)
            self.assertEqual(sent, [])

    def test_upload_errors_hide_the_signature(self) -> None:
        image = PROJECT / "blob.png"
        image.write_bytes(b"x")
        error = requests.ConnectionError("Max retries exceeded with url: /p?sig=SECRET&x=1 (refused)")
        with mock.patch.object(requests.Session, "request", side_effect=error):
            with self.assertRaises(SystemExit) as stop:
                asc_client.upload([{"url": "https://upload.invalid/p?sig=SECRET"}], image)
        self.assertNotIn("SECRET", str(stop.exception))
        self.assertIn("refused", str(stop.exception))


class GameCenterTests(ApiTestCase):
    LOCALIZATIONS = "/v1/gameCenterAchievements/{}/localizations"
    IMAGE = "/v2/gameCenterAchievementLocalizations/{}/image"

    def setUp(self) -> None:
        super().setUp()
        from PIL import Image
        gc = game_center_achievements
        gc.DEFAULT_ICONS_DIR.mkdir(parents=True, exist_ok=True)
        entries = []
        for name in ("one", "two"):
            entries.append({"id": name, "referenceName": name, "title": name,
                            "description": "d", "points": 5, "hidden": False})
            Image.new("RGB", (512, 512)).save(gc.DEFAULT_ICONS_DIR / f"{name}.png")
            self.store.routes[self.LOCALIZATIONS.format(name)] = [
                row("gameCenterAchievementLocalizations", f"{name}-en", locale="en-US", name=name,
                    beforeEarnedDescription="d", afterEarnedDescription="d")]
        gc.ACHIEVEMENTS_JSON.write_text(json.dumps(entries))
        self.log = gc.DEFAULT_FAILURE_LOG
        self.log.unlink(missing_ok=True)
        self.store.routes["/v1/apps/app/gameCenterDetail"] = row("gameCenterDetails", "gcd")
        self.store.routes["/v1/gameCenterDetails/gcd/gameCenterAchievements"] = [
            row("gameCenterAchievements", name, vendorIdentifier=name, referenceName=name,
                points=5, showBeforeEarned=True, repeatable=False) for name in ("one", "two")]

    def sync(self, *argv: str) -> tuple:
        err = io.StringIO()
        env = {"ASC_KEY_ID": "k", "ASC_ISSUER_ID": "i", "ASC_KEY_PATH": "-----BEGIN inline-----"}
        with contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env):
            code, out = self.run_main(game_center_achievements, *argv)
        return code, out + err.getvalue()

    def uploads(self) -> int:
        return sum(path == "/part" for _, path in self.store.writes())

    def test_only_the_exact_bundle_id_is_changed(self) -> None:
        self.store.routes["/v1/apps"].insert(0, row("apps", "wrong", bundleId="app.test.pro"))
        code, out = self.sync("--skip-images")
        self.assertEqual(code, 0, out)
        self.assertIn("App ID: app\n", out)

    def test_dry_run_writes_nothing(self) -> None:
        self.store.routes["/v1/gameCenterDetails/gcd/gameCenterAchievements"].pop()
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertIn("created=1 updated=0 unchanged=1", out)
        self.assertEqual(self.store.writes(), [])
        self.assertFalse(self.log.exists())

    def test_icons_are_uploaded(self) -> None:
        code, out = self.sync("--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.uploads(), 2)
        self.assertFalse(self.log.exists())

    def test_one_failed_icon_is_logged_and_the_rest_continue(self) -> None:
        fake, failing = self.store.request, [True]

        def request(session, method, url, **kwargs):
            if "upload.invalid" in url and failing and failing.pop():
                response = requests.Response()
                response.status_code = 403
                response._content = b"denied for /part?sig=SECRET"
                response.request = requests.Request(method, url + "?sig=SECRET").prepare()
                return response
            return fake(session, method, url, **kwargs)
        self.store.request = request

        code, out = self.sync("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("errors=1", out)
        self.assertEqual(self.uploads(), 1)
        failures = json.loads(self.log.read_text())["failures"]
        self.assertEqual(list(failures), ["one"])
        self.assertIn("403", failures["one"]["lastError"])
        self.assertNotIn("SECRET", self.log.read_text() + out)

        code, out = self.sync("--apply", "--only-failed-images")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.uploads(), 2)
        self.assertFalse(self.log.exists())

    def test_an_icon_with_alpha_leaves_the_current_one(self) -> None:
        from PIL import Image
        Image.new("RGBA", (512, 512)).save(game_center_achievements.DEFAULT_ICONS_DIR / "one.png")
        self.store.routes[self.IMAGE.format("one-en")] = row(
            "gameCenterAchievementImages", "old", fileName="one.png", fileSize=1)
        code, out = self.sync("--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("alpha channel", out)
        self.assertNotIn(("DELETE", "/v2/gameCenterAchievementImages/old"), self.store.writes())

    def test_an_unreadable_current_icon_is_not_taken_as_missing(self) -> None:
        fake = self.store.request

        def request(session, method, url, **kwargs):
            response = fake(session, method, url, **kwargs)
            if url.endswith("/image"):
                response.status_code = 403
            return response
        self.store.request = request
        code, out = self.sync("--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.uploads(), 0)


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

    def test_flattened_copy_is_removed(self) -> None:
        from PIL import Image
        Image.new("RGBA", (1284, 2778)).save(self.shots / "gold.png")
        self.addCleanup((self.shots / "gold.png").unlink)
        self.deliver("subscriptionAppStoreReviewScreenshots", self.REJECTED)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        sub = row("subscriptions", "sub", productId="app.test.gold")
        args = mock.Mock(replace=False, apply=True)
        with mock.patch.object(tempfile, "tempdir", temp.name), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            subscription_review_screenshots.push(
                asc_client.ASC(), sub, self.shots / "gold.png", args)
        self.assertIn("/part", [path for _, path in self.store.writes()])
        self.assertEqual(os.listdir(temp.name), [])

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

    def test_missing_medium_iphone_set_is_noted_without_blocking(self) -> None:
        code, out = self.run_main(status)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"note +iphone medium screenshots")
        self.store.routes["/v1/appStoreVersionLocalizations/en/appScreenshotSets"].append(
            row("appScreenshotSets", "medium", screenshotDisplayType="APP_IPHONE_61"))
        self.store.routes["/v1/appScreenshotSets/medium/appScreenshots"] = [
            row("appScreenshots", "m1", assetDeliveryState={"state": "COMPLETE"})]
        code, out = self.run_main(status)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"ok +iphone medium screenshots")

    def test_failed_screenshot_blocks(self) -> None:
        self.store.routes["/v1/appScreenshotSets/set/appScreenshots"].append(
            row("appScreenshots", "s2", assetDeliveryState={"state": "FAILED"}))
        self.assertBlocked("screenshots")

    def test_unanswered_export_compliance_blocks(self) -> None:
        self.store.routes["/v1/appStoreVersions/ver/build"]["attributes"][
            "usesNonExemptEncryption"] = None
        self.assertBlocked("export compliance")


    def test_expired_build_blocks(self) -> None:
        self.store.routes["/v1/appStoreVersions/ver/build"]["attributes"]["expired"] = True
        self.assertBlocked("expired")


class ListingTests(ApiTestCase):
    LONG = "First paragraph. " * 20

    def push(self, *argv: str, live: dict | None = None, **fields) -> tuple:
        if live:
            self.store.routes["/v1/appStoreVersions/ver/appStoreVersionLocalizations"][0][
                "attributes"].update(live)
        listing.LISTING_DIR.mkdir(parents=True, exist_ok=True)
        path = listing.LISTING_DIR / "en-US.txt"
        path.write_text(listing.render(fields))
        self.addCleanup(path.unlink, missing_ok=True)
        return self.run_main(listing, *argv)

    def test_dry_run_shows_what_changes_in_a_long_field(self) -> None:
        code, out = self.push(live={"description": f"{self.LONG}\nOld ending.\nSame."},
                              description=f"{self.LONG}\nNew ending.\nSame.")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"(?m)^ +-Old ending\.$")
        self.assertRegex(out, r"(?m)^ +\+New ending\.$")
        self.assertEqual(self.store.writes(), [])

    def test_hidden_characters_are_visible(self) -> None:
        _, out = self.push(live={"description": "Same."}, description="Sa\u200bme.\x1b[8m")
        self.assertIn("+Sa\\u200bme.\\x1b[8m", out)

    def test_changed_url_must_be_https(self) -> None:
        for url in ("http://app.test/help", "javascript:alert(1)", "https:///help",
                    # Browsers and urlsplit disagree on the host, or it is disguised.
                    "https://evil.test\\@app.test/", "https://app.test@evil.test/",
                    "https://evil.test\x1b[8m/", "https://app.test/a b",
                    "https://\u0430pp.test/", "https://app.test/\u200bhelp"):
            with self.subTest(url):
                code, out = self.push("--apply", live={"supportUrl": "https://app.test"},
                                      supportUrl=url)
                self.assertEqual(code, 1, out)
                self.assertIn("supportUrl must be a plain https:// address", out)
                self.assertNotIn("\x1b", out)
                self.assertEqual(self.store.writes(), [])

    def test_changed_host_is_called_out(self) -> None:
        code, out = self.push(live={"supportUrl": "https://app.test/help"},
                              supportUrl="https://other.test/help")
        self.assertEqual(code, 0, out)
        self.assertIn("!! host changes: app.test -> other.test", out)

    def test_same_host_is_not_called_out(self) -> None:
        _, out = self.push(live={"supportUrl": "https://app.test/help"},
                           supportUrl="https://app.test/support")
        self.assertIn("+https://app.test/support", out)
        self.assertNotIn("host changes", out)


class FamilySharingTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        path = PROJECT / "App.storekit"
        path.write_text(json.dumps({"products": [{
            "productID": "app.test.pro", "type": "NonConsumable", "referenceName": "Pro",
            "familyShareable": True, "displayPrice": "1.99",
            "localizations": [{"locale": "en_US", "displayName": "Pro", "description": "All"}]}]}))
        self.addCleanup(path.unlink)
        self.store.routes["/v1/apps/app/inAppPurchasesV2"] = [
            row("inAppPurchases", "iap", productId="app.test.pro", name="Pro",
                familySharable=False)]
        self.store.routes["/v2/inAppPurchases/iap/inAppPurchaseLocalizations"] = [
            row("inAppPurchaseLocalizations", "loc", locale="en-US", name="Pro",
                description="All")]

    def test_turning_it_on_needs_the_flag(self) -> None:
        code, out = self.run_main(iap_setup, "--skip-price", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("--enable-family-sharing", out)
        self.assertEqual(self.store.writes(), [])

    def test_the_flag_turns_it_on(self) -> None:
        code, out = self.run_main(iap_setup, "--skip-price", "--apply", "--enable-family-sharing")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.store.writes(), [("PATCH", "/v2/inAppPurchases/iap")])
        self.assertEqual(self.store.calls[-1][3]["data"]["attributes"], {"familySharable": True})


class ReviewContactTests(ApiTestCase):
    def test_contact_file_in_use_is_named(self) -> None:
        path = asc_client.project_path("review") / "review_contact.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("email: a@app.test\n")
        self.addCleanup(path.unlink)
        code, out = self.run_main(version, "--review")
        self.assertEqual(code, 0, out)
        self.assertIn(f"contact from {path}", out)


class FileNameTests(ApiTestCase):
    """Names from files, flags or the API must not lead out of their folder."""
    OUTSIDE = ("../outside", "/tmp/outside", "a/b", "..", "")

    def refuses(self, call, *args) -> None:
        with self.assertRaises(SystemExit) as stop:
            call(*args)
        self.assertIn("can't be used as a file name", str(stop.exception))

    def test_locales(self) -> None:
        for locale in self.OUTSIDE:
            with self.subTest(locale):
                self.refuses(app_screenshots.files_for, PROJECT, "iphone69", locale)
                self.refuses(creative_assets.file_for, PROJECT, "header", locale)

    def test_pull_does_not_write_outside_the_listing_folder(self) -> None:
        target = listing.LISTING_DIR.parent / "outside.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("mine")
        self.addCleanup(target.unlink)
        code, out = self.run_main(listing, "--pull", "--force", "--locale", "../outside")
        self.assertEqual(code, 1, out)
        self.assertIn("can't be used as a file name", out)
        self.assertEqual(target.read_text(), "mine")

    def test_product_ids(self) -> None:
        notes = asc_client.project_path("iapReview")
        notes.mkdir(parents=True, exist_ok=True)
        (notes.parent / "private.txt").write_text("not a review note")
        self.addCleanup((notes.parent / "private.txt").unlink)
        self.refuses(subscription_setup.review_note, "app.test.../private")
        with mock.patch.object(iap_setup, "storekit", return_value={"products": [{
                "productID": "app.test.../private", "type": "NonConsumable",
                "localizations": [{"locale": "en_US", "displayName": "n", "description": "d"}]}]}):
            self.refuses(iap_setup.wanted_products, "en-US")

    def test_subscription_ids_from_the_store(self) -> None:
        self.store.routes["/v1/apps/app/subscriptionGroups"] = [row("subscriptionGroups", "g")]
        self.store.routes["/v1/subscriptionGroups/g/subscriptions"] = [
            row("subscriptions", "s", productId="app.test.../private")]
        code, out = self.run_main(subscription_review_screenshots)
        self.assertEqual(code, 1, out)
        self.assertIn("can't be used as a file name", out)

    def test_achievement_ids(self) -> None:
        self.refuses(game_center_achievements.resolve_image_path, {"id": "../x"}, PROJECT)
        self.assertEqual(
            game_center_achievements.resolve_image_path({"id": "app.first.win"}, PROJECT),
            PROJECT / "app.first.win.png")

    def test_caption_names(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "raw").mkdir()
        captions = root / "captions.json"
        argv = (str(root / "raw"), str(root / "out"), "--captions", str(captions))
        captions.write_text(json.dumps({"../outside": "x"}))
        code, out = self.run_main(compose_captions, *argv)
        self.assertEqual(code, 1, out)
        self.assertIn("can't be used as a file name", out)
        captions.write_text(json.dumps({"01 héro": "x"}))  # an ordinary name still works
        code, out = self.run_main(compose_captions, *argv)
        self.assertEqual(code, 0, out)


class DemoAccountTests(ApiTestCase):
    def review(self, text: str) -> tuple:
        path = asc_client.project_path("review") / "demo_account.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.addCleanup(path.unlink, missing_ok=True)
        return self.run_main(version, "--review", "--apply")

    def test_an_incomplete_account_is_refused(self) -> None:
        for text, missing in (("user: a\npassword: hunter2\n", "username"),
                              ("username: a\npassword:\n", "password")):
            with self.subTest(missing):
                code, out = self.review(text)
                self.assertEqual(code, 1, out)
                self.assertIn(f"demo_account.txt has no {missing}", out)
                self.assertNotIn("hunter2", out)
                self.assertEqual(self.store.writes(), [])

    def test_a_complete_account_is_sent(self) -> None:
        code, out = self.review("username: a\npassword: hunter2\n")
        self.assertEqual(code, 0, out)
        sent = self.store.calls[-1][3]["data"]["attributes"]
        self.assertEqual((sent["demoAccountName"], sent["demoAccountPassword"]), ("a", "hunter2"))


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


class DuoScreenshotTests(ApiTestCase):
    PLACED = "/v1/appStoreVersionLocalizations/en/placements"

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "iphoneduo").mkdir()
        from PIL import Image
        for number in (1, 2):
            Image.new("RGB", (1398, 2034), (number, 0, 0)).save(self.root / f"iphoneduo/0{number}.png")
        self.store.routes |= {
            self.PLACED: [row("appAssetLibraryPlacements", "phone", placementType="APP_SCREENSHOT",
                              placementGroup="IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE")],
            "/v1/apps/app/assetLibrary": row("appAssetLibraries", "lib"),
            "/v1/appAssetLibraries/lib/images": [],
            "/v1/appAssetLibraryImages/new": row("appAssetLibraryImages", "new", state="COMPLETE"),
        }

    def run_duo(self, *argv: str) -> tuple:
        return self.run_main(app_screenshots, "--dir", str(self.root), "--locale", "en-US",
                             "--only", "iphoneduo", *argv)

    def test_dry_run_writes_nothing(self) -> None:
        code, out = self.run_duo()
        self.assertEqual((code, self.store.writes()), (0, []))
        self.assertIn("2 to upload", out)

    def test_places_in_the_duo_group_and_leaves_other_devices(self) -> None:
        code, out = self.run_duo("--apply", "--replace")
        self.assertEqual(code, 0, out)
        placed = [body["data"]["attributes"] for method, path, _, body, _ in self.store.calls
                  if (method, path) == ("POST", "/v1/appAssetLibraryPlacements")]
        self.assertEqual(placed, [{"placementType": "APP_SCREENSHOT",
                                   "placementGroup": "IPHONE_DUO_PROFILE"}] * 2)
        self.assertFalse([w for w in self.store.writes() if w[0] == "DELETE"])

    def test_refused_image_leaves_the_current_ones(self) -> None:
        self.store.routes[self.PLACED] = [
            row("appAssetLibraryPlacements", "old", placementType="APP_SCREENSHOT",
                placementGroup="IPHONE_DUO_PROFILE")]
        self.store.routes["/v1/appAssetLibraryImages/new"] = row(
            "appAssetLibraryImages", "new", state="FAILED")
        self.assertEqual(self.run_duo("--apply", "--replace")[0], 1)
        self.assertNotIn(("DELETE", "/v1/appAssetLibraryPlacements/old"), self.store.writes())


class ReplaceScreenshotTests(ApiTestCase):
    """--replace against a set that behaves like Apple's: ordered, and full at 10."""
    LIST = "/v1/appScreenshotSets/set/appScreenshots"

    def setUp(self) -> None:
        super().setUp()
        from PIL import Image
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "iphone69").mkdir()
        for number in (1, 2, 3):
            Image.new("RGB", (1320, 2868)).save(self.root / f"iphone69/0{number}.png")
        self.answers = {}  # file name -> delivery states in turn, the last one repeating
        self.fewest = 99   # usable screenshots at the worst moment
        fake = self.store.request

        def request(session, method, url, **kwargs):
            path = urlsplit(url).path
            shots = self.store.routes[self.LIST]
            response = fake(session, method, url, **kwargs)
            ident = path.rsplit("/", 1)[-1]
            if method == "POST" and path == "/v1/appScreenshots":
                if len(shots) >= 10:
                    response.status_code = 409
                    return response
                name = kwargs["json"]["data"]["attributes"]["fileName"]
                shots.append(row("appScreenshots", f"new-{name}", fileName=name,
                                 assetDeliveryState={"state": "AWAITING_UPLOAD"}))
                response._content = _dumps({"data": {**shots[-1], "attributes": {
                    "uploadOperations": [{"url": "https://upload.invalid/part"}]}}})
            elif method == "GET" and path.startswith("/v1/appScreenshots/"):
                shot = next(s for s in shots if s["id"] == ident)
                states = self.answers.setdefault(shot["attributes"]["fileName"], ["COMPLETE"])
                state = states.pop(0) if len(states) > 1 else states[0]
                shot["attributes"]["assetDeliveryState"] = {
                    "state": state, "errors": [{"code": "BAD"}] if state == "FAILED" else []}
                response._content = _dumps({"data": shot})
                response.status_code = 200
            elif method == "DELETE" and path.startswith("/v1/appScreenshots/"):
                shots[:] = [s for s in shots if s["id"] != ident]
            self.fewest = min(self.fewest, sum(
                s["attributes"]["assetDeliveryState"]["state"] == "COMPLETE" for s in shots))
            return response
        self.store.request = request

    def existing(self, count: int, state: str = "COMPLETE") -> None:
        self.store.routes[self.LIST] = [
            row("appScreenshots", f"old{n}", fileName=f"old{n}.png",
                assetDeliveryState={"state": state}) for n in range(count)]

    def replace(self, *argv: str) -> tuple:
        code, out = self.run_main(app_screenshots, "--dir", str(self.root), "--locale", "en-US",
                                  "--only", "iphone69", "--replace", *argv)
        return code, out, [s["id"] for s in self.store.routes[self.LIST]]

    NEW = ["new-01.png", "new-02.png", "new-03.png"]

    def test_replaces_in_order_and_never_empties_the_set(self) -> None:
        for count in (1, 3, 8, 10):
            with self.subTest(count):
                self.existing(count)
                self.fewest = 99
                code, out, left = self.replace("--apply")
                self.assertEqual((code, left), (0, self.NEW), out)
                self.assertGreaterEqual(self.fewest, 1)

    def test_a_rejected_image_keeps_the_current_ones(self) -> None:
        self.existing(3)
        self.answers["02.png"] = ["FAILED"]
        code, out, left = self.replace("--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(left, ["old0", "old1", "old2", "new-01.png"])
        self.assertIn("3 of the previous", out)

    def test_a_rejected_name_with_a_space_is_reported_whole(self) -> None:
        self.existing(1)
        (self.root / "iphone69/01.png").rename(self.root / "iphone69/01 hero.png")
        self.answers["01 hero.png"] = ["FAILED"]
        _, out, _ = self.replace("--apply")
        self.assertIn("en-US/iphone69/01 hero.png", out)

    def test_a_full_set_gives_up_only_what_it_must(self) -> None:
        self.existing(10)
        self.answers["02.png"] = ["FAILED"]
        code, _, left = self.replace("--apply")
        self.assertEqual(code, 1)
        self.assertEqual(left, [f"old{n}" for n in range(8)] + ["new-01.png"])

    def test_a_failed_upload_keeps_the_current_ones(self) -> None:
        self.existing(3)
        with mock.patch.object(app_screenshots, "upload", side_effect=SystemExit("offline")):
            code, out, left = self.replace("--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(left[:3], ["old0", "old1", "old2"])

    def test_a_late_rejection_keeps_the_current_ones(self) -> None:
        self.existing(3)
        self.answers["03.png"] = ["PROCESSING"] * 20 + ["FAILED"]
        code, out, left = self.replace("--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(left[:3], ["old0", "old1", "old2"])

    def test_too_many_files_change_nothing(self) -> None:
        self.existing(3)
        for number in range(4, 12):
            (self.root / f"iphone69/{number:02}.png").write_bytes(
                (self.root / "iphone69/01.png").read_bytes())
        code, out, left = self.replace("--apply")
        self.assertEqual((code, left), (1, ["old0", "old1", "old2"]), out)
        self.assertEqual(self.store.writes(), [])

    def test_broken_ones_are_cleared_first(self) -> None:
        self.existing(10, "AWAITING_UPLOAD")
        code, out, left = self.replace("--apply")
        self.assertEqual((code, left), (0, self.NEW), out)

    def test_dry_run_writes_nothing(self) -> None:
        self.existing(3)
        code, _, left = self.replace()
        self.assertEqual((code, left), (0, ["old0", "old1", "old2"]))


class CreativeAssetTests(ApiTestCase):
    PLACED = "/v1/appStoreVersionLocalizations/en/placements"

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.store.routes |= {
            self.PLACED: [],
            "/v1/apps/app/assetLibrary": row("appAssetLibraries", "lib"),
            "/v1/appAssetLibraries/lib/images": [],
            "/v1/appAssetLibraryImages/new": row("appAssetLibraryImages", "new", state="COMPLETE"),
        }

    def image(self, name: str, size=(5244, 2950), mode="RGB") -> None:
        from PIL import Image
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new(mode, size).save(path)

    def run_assets(self, *argv: str) -> tuple:
        return self.run_main(creative_assets, "--dir", str(self.root), "--locale", "en-US", *argv)

    def placed_types(self) -> list:
        return [body["data"]["attributes"]["placementType"] for method, path, _, body, _
                in self.store.calls if (method, path) == ("POST", "/v1/appAssetLibraryPlacements")]

    def test_dry_run_writes_nothing(self) -> None:
        self.image("universal.png")
        code, out = self.run_assets()
        self.assertEqual((code, self.store.writes()), (0, []))
        self.assertIn("2 to place", out)

    def test_universal_uploads_once_and_fills_both_places(self) -> None:
        self.image("universal.png")
        code, out = self.run_assets("--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.placed_types(), [creative_assets.HEADER, creative_assets.SEARCH])
        self.assertEqual(self.store.writes().count(("POST", "/v1/appAssetLibraryImages")), 1)

    def test_specific_and_localized_files_win(self) -> None:
        self.image("universal.png")
        self.image("search.jpg", (1920, 1280))
        self.image("de-DE/universal.png")
        found = creative_assets.file_for
        self.assertEqual(found(self.root, creative_assets.SEARCH, "en-US")[1], "search")
        self.assertEqual(found(self.root, creative_assets.HEADER, "en-US")[1], "universal")
        self.assertEqual(found(self.root, creative_assets.SEARCH, "de-DE")[0].parent.name, "de-DE")

    def test_wrong_size_and_alpha_stop_before_any_request(self) -> None:
        for name, size, mode in (("universal.png", (5244, 2949), "RGB"),
                                 ("search.png", (1920, 1920), "RGB"),
                                 ("header.png", (3840, 1646), "RGBA")):
            with self.subTest(name):
                self.image(name, size, mode)
                self.assertEqual(self.run_assets("--apply")[0], 1)
                (self.root / name).unlink()
        self.assertEqual(self.store.calls, [])

    def test_existing_placement_needs_replace(self) -> None:
        self.image("header.png", (3840, 1646))
        self.store.routes[self.PLACED] = [
            row("appAssetLibraryPlacements", "old", placementType=creative_assets.HEADER)]
        self.run_assets("--apply")
        self.assertEqual(self.store.writes(), [])
        code, out = self.run_assets("--apply", "--replace")
        self.assertEqual(code, 0, out)
        self.assertIn(("DELETE", "/v1/appAssetLibraryPlacements/old"), self.store.writes())
        self.assertEqual(self.placed_types(), [creative_assets.HEADER])

    def test_refused_image_leaves_the_current_one(self) -> None:
        self.image("header.png", (3840, 1646))
        self.store.routes[self.PLACED] = [
            row("appAssetLibraryPlacements", "old", placementType=creative_assets.HEADER)]
        self.store.routes["/v1/appAssetLibraryImages/new"] = row(
            "appAssetLibraryImages", "new", state="FAILED", stateDetails=[{"description": "bad art"}])
        code, out = self.run_assets("--apply", "--replace")
        self.assertEqual(code, 1)
        self.assertIn("bad art", out)
        self.assertNotIn("DELETE", [method for method, _ in self.store.writes()])

    def test_same_file_is_not_uploaded_twice(self) -> None:
        self.image("header.png", (3840, 1646))
        reference = f"header {asc_client.md5(self.root / 'header.png')[:12]}"
        self.store.routes["/v1/appAssetLibraries/lib/images"] = [
            row("appAssetLibraryImages", "have", referenceName=reference, state="COMPLETE")]
        self.run_assets("--apply")
        self.assertEqual(self.store.writes(), [("POST", "/v1/appAssetLibraryPlacements")])


if __name__ == "__main__":
    unittest.main()
