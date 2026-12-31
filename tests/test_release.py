"""Checks for release.py. GitHub and ESOUI are faked, so nothing goes online."""
import contextlib
import html
import http.client
import http.server
import io
import json
import sys
import tarfile
import tempfile
import threading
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
        self.page = "Page"
        self.tag_has_config = True
        self.update_status = 202
        self.posts = []
        for name in ("fetch", "esoui"):
            patcher = mock.patch.object(release, name, getattr(self, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def esoui(self, path, token, body=None, content_type=""):
        self.assertEqual(token, "secret")
        if body is not None:
            self.posts.append((path, body))
            return self.update_status, b"reply"
        if path == "compatible.json":
            return 200, json.dumps(COMPATIBLE).encode()
        self.assertEqual(path, "details/123.json")
        return 200, json.dumps([{"id": "123", "title": self.title, "version": self.live}]).encode()

    def fetch(self, url, headers):
        if "/tarball/" in url:
            files = {"docs/page.txt": self.page, "docs/changelog-1.0.0.txt": "one", "docs/changelog-1.1.0.txt": "two"}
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

    def test_special_characters_are_sent_as_esoui_reads_them(self):
        # Dash, accents and euro are in windows-1252; the arrow, Russian, Japanese and emoji are not.
        self.page = "a \u2014 \xe9\xf1\xdf \u20ac, \u2192 \u0416 \u5b9d \U0001f389 & <b>"
        self.assertIn("non-English", self.prepare())
        self.publish()
        sent = b"a \x97 \xe9\xf1\xdf \x80, &#8594; &#1046; &#23453; &#127881; & <b>"
        for _, body in self.posts:
            self.assertIn(b'name="description"\r\n\r\n' + sent + b"\r\n", body)
        self.assertEqual(html.unescape(sent.decode("cp1252")), self.page)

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


class HttpTest(unittest.TestCase):
    def test_github_token_does_not_follow_redirects(self):
        request = urllib.request.Request("https://api.github.com/a", headers={"Authorization": "Bearer x"})
        followed = release.DropCredentials().redirect_request(request, None, 302, "Found", {}, "https://storage.example/b")
        self.assertFalse(followed.has_header("Authorization"))

    def test_esoui_request_on_the_wire(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.items(), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        with mock.patch.object(release, "ESOUI_HOST", f"127.0.0.1:{server.server_port}"), \
                mock.patch.object(http.client, "HTTPSConnection", http.client.HTTPConnection):
            status, _ = release.esoui("updatetest", "secret", b"data", "text/plain")
        self.assertEqual(status, 302)
        self.assertEqual(len(seen), 1)
        path, headers, body = seen[0]
        self.assertEqual((path, body), ("/addons/updatetest", b"data"))
        self.assertIn(("x-api-token", "secret"), headers)  # As ESOUI documents it, case included.


if __name__ == "__main__":
    unittest.main()
