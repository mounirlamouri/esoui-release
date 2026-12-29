"""Checks for release.py. GitHub and ESOUI are faked, so nothing goes online."""
import contextlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import release  # noqa: E402

MANIFEST = "## Title: My Addon\n## Version: 1.1.0\n## APIVersion: 101050 101051\n# comment\nLang/$(language).lua\nMain.lua\n"
CONFIG = {
    "id": 123, "title": "My Addon", "zip": "MyAddon-{version}.zip",
    "description": "docs/page.txt", "changelog": "docs/changelog-{version}.txt",
}
COMPATIBLE = [
    {"id": "12.0.0", "name": "x", "interface": "101050", "default": False},
    {"id": "12.1.0", "name": "y", "interface": "101051", "default": True},
]


def make_zip(files=None, **changes):
    files = files or {
        "MyAddon/MyAddon.txt": MANIFEST, "MyAddon/Main.lua": "", "MyAddon/Lang/en.lua": "", "MyAddon/LICENSE": "x",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, content in {**files, **changes.get("extra", {})}.items():
            bundle.writestr(name, content)
    return buffer.getvalue()


def make_tarball(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(f"me-repo-abc/{name}")
            info.size = len(content.encode())
            tar.addfile(info, io.BytesIO(content.encode()))
    return buffer.getvalue()


class ZipTest(unittest.TestCase):
    def assertStops(self, message, data, version="1.1.0"):
        with self.assertRaisesRegex(release.ReleaseError, message):
            release.check_zip(data, version)

    def test_good(self):
        self.assertEqual(release.check_zip(make_zip(), "1.1.0")["api_versions"], ["101050", "101051"])

    def test_problems(self):
        self.assertStops("not a zip", b"hello")
        self.assertStops("tag says 1.2.0", make_zip(), "1.2.0")
        self.assertStops("one top-level folder", make_zip(extra={"Other/a.lua": ""}))
        self.assertStops("one top-level folder", make_zip(extra={"loose.lua": ""}))
        self.assertStops("unsafe path", make_zip(extra={"MyAddon/../../evil.lua": ""}))
        self.assertStops("should not be in a release", make_zip(extra={"MyAddon/.git/config": ""}))
        self.assertStops("should not be in a release", make_zip(extra={"MyAddon/CLAUDE.md": ""}))
        self.assertStops("missing file: Main.lua", make_zip({"MyAddon/MyAddon.txt": MANIFEST, "MyAddon/Lang/en.lua": ""}))
        self.assertStops("has no MyAddon/MyAddon.txt", make_zip({"MyAddon/Main.lua": ""}))


class ChangelogTest(unittest.TestCase):
    files = {f"docs/changelog-{v}.txt": v.encode() for v in ("1.0.0", "1.9.0", "1.10.0", "2.0.0")}

    def test_newest_first_and_nothing_later(self):
        self.assertEqual(release.full_changelog(self.files, CONFIG["changelog"], "1.10.0"), "1.10.0\n\n1.9.0\n\n1.0.0")

    def test_needs_an_entry(self):
        with self.assertRaisesRegex(release.ReleaseError, "changelog-1.2.0.txt is not in the repo"):
            release.full_changelog(self.files, CONFIG["changelog"], "1.2.0")


class FlowTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bundle = Path(folder.name) / "bundle"
        self.config = dict(CONFIG)
        self.title = "My Addon"
        self.live = "1.0.0"
        self.tag_has_config = True
        self.update_status = 202
        self.posts = []
        patcher = mock.patch.object(release, "fetch", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, url, headers=None, data=None, redirects=True):
        headers = headers or {}
        if url.startswith(release.ESOUI_API):
            self.assertEqual(headers["x-api-token"], "secret")
            self.assertFalse(redirects)
            if data is not None:
                self.posts.append((url.rsplit("/", 1)[1], data))
                return self.update_status, b"reply"
            if url.endswith("compatible.json"):
                return 200, json.dumps(COMPATIBLE).encode()
            return 200, json.dumps([{"id": "123", "title": self.title, "version": self.live}]).encode()
        self.assertNotIn("x-api-token", headers)
        if "/tarball/" in url:
            files = {"docs/page.txt": "Page", "docs/changelog-1.0.0.txt": "one", "docs/changelog-1.1.0.txt": "two"}
            if self.tag_has_config or url.endswith("HEAD"):
                files["esoui.json"] = json.dumps(self.config)
            return 200, make_tarball(files)
        if url.endswith("/releases/tags/v1.1.0"):
            return 200, json.dumps({"assets": [{"id": 9, "name": "MyAddon-1.1.0.zip"}]}).encode()
        if url.endswith("/releases/assets/9"):
            return 200, make_zip()
        return 404, b""

    def prepare(self, mode="publish", tag="v1.1.0"):
        return release.prepare("me/repo", tag, mode, self.bundle)

    def publish(self, mode="publish"):
        with contextlib.redirect_stdout(io.StringIO()):
            return release.publish(self.bundle, mode, "secret")

    def test_publish(self):
        summary = self.prepare()
        self.assertIn("downloads/info123", summary)
        self.assertIn("Sent to ESOUI: My Addon 1.1.0", self.publish())
        self.assertEqual([endpoint for endpoint, _ in self.posts], ["updatetest", "update"])
        body = self.posts[1][1]
        for field in (b'name="id"\r\n\r\n123\r\n', b'name="compatible"\r\n\r\n12.0.0,12.1.0\r\n',
                      b'name="changelog"\r\n\r\ntwo\n\none\r\n', b'name="description"\r\n\r\nPage\r\n', make_zip()):
            self.assertIn(field, body)

    def test_test_mode_never_publishes(self):
        self.live = "1.1.0"
        self.prepare("test")
        self.assertIn("saved nothing", self.publish("test"))
        self.assertEqual([endpoint for endpoint, _ in self.posts], ["updatetest"])

    def test_refused_dry_run_stops_before_the_update(self):
        self.update_status = 405
        self.prepare()
        with self.assertRaisesRegex(release.ReleaseError, "refused the updatetest"):
            self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_wrong_addon_or_version_sends_nothing(self):
        self.prepare()
        for attribute, value, message in (("title", "Other", 'is "Other" on ESOUI'), ("live", "1.1.0", "already on ESOUI")):
            with self.subTest(attribute), mock.patch.object(self, attribute, value):
                with self.assertRaisesRegex(release.ReleaseError, message):
                    self.publish()
        self.assertEqual(self.posts, [])

    def test_changed_zip_is_refused(self):
        self.prepare()
        (self.bundle / "addon.zip").write_bytes(b"other")
        with self.assertRaisesRegex(release.ReleaseError, "changed after"):
            self.publish()

    def test_config_from_default_branch_only_in_test_mode(self):
        self.tag_has_config = False
        self.assertIn("default branch", self.prepare("test"))
        with self.assertRaisesRegex(release.ReleaseError, "esoui.json is not in the repo"):
            self.prepare("publish")

    def test_bad_input(self):
        for tag in ("main", "v1.0.0/../x", "v1 0", ""):
            with self.subTest(tag), self.assertRaisesRegex(release.ReleaseError, "not a version tag"):
                self.prepare(tag=tag)
        self.config["id"] = "123"
        with self.assertRaisesRegex(release.ReleaseError, "id must be"):
            self.prepare()

    def test_unknown_game_version(self):
        with self.assertRaisesRegex(release.ReleaseError, "no game version"):
            release.game_versions(["999999"], COMPATIBLE)


class RedirectTest(unittest.TestCase):
    def redirect(self, handler):
        request = urllib.request.Request("https://api.github.com/a", headers={"Authorization": "Bearer x"})
        return handler.redirect_request(request, None, 302, "Found", {}, "https://storage.example/b")

    def test_credentials_do_not_follow_redirects(self):
        self.assertFalse(self.redirect(release.DropCredentials()).has_header("Authorization"))
        self.assertIsNone(self.redirect(release.NoRedirect()))


if __name__ == "__main__":
    unittest.main()
