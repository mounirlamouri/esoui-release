#!/usr/bin/env python3
"""Send an addon's GitHub release to ESOUI.

Two steps, run as separate jobs so that only the second one can see the token:

    release.py prepare   collect and check everything from the addon's repo
    release.py publish   send it to ESOUI (needs ESOUI_API_TOKEN)

Everything about an addon (its ESOUI ID, page text, change log and zip) comes
from the addon's own repo, at the released tag. Standard library only, and no
code from the addon's repo is ever run.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import io
import json
import os
import re
import sys
import tarfile
import urllib.error
import urllib.request
import uuid
import zipfile
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

GITHUB_API = "https://api.github.com"
ESOUI_HOST = "api.esoui.com"
USER_AGENT = "esoui-release"

TAG_PATTERN = re.compile(r"v?(\d[A-Za-z0-9._-]*)")
REPO_PATTERN = re.compile(r"[A-Za-z0-9._-]+")

# Things that show up in a zip by accident, or that ESOUI has extra rules for.
JUNK_PARTS = {".git", ".github", ".idea", ".vscode", ".claude", "__MACOSX", "__pycache__"}
JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini", "claude.md", "claude.local.md"}
JUNK_SUFFIXES = {".zip", ".rar", ".7z", ".exe", ".dll", ".bat", ".cmd", ".ps1", ".sh", ".py", ".env"}


class ReleaseError(Exception):
    """A problem that must stop the release."""


# --- HTTP -------------------------------------------------------------------


class DropCredentials(urllib.request.HTTPRedirectHandler):
    """Follow redirects without the GitHub token, which file storage has no need for."""

    def redirect_request(self, *args, **kwargs):
        request = super().redirect_request(*args, **kwargs)
        if request is not None:
            request.remove_header("Authorization")
        return request


def fetch(url: str, headers: dict) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    opener = urllib.request.build_opener(DropCredentials)
    try:
        with opener.open(request, timeout=120) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except urllib.error.URLError as error:
        raise ReleaseError(f"could not reach {url}: {error.reason}") from error


def github(path: str, accept: str = "application/vnd.github+json") -> bytes | None:
    """GET from GitHub's API. None when it doesn't exist."""
    headers = {"Accept": accept}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    status, body = fetch(f"{GITHUB_API}{path}", headers)
    if status == 404:
        return None
    if status != 200:
        raise ReleaseError(f"GitHub answered {status} for {path}")
    return body


# --- Reading the addon's repo -------------------------------------------------


def read_source(repo: str, ref: str) -> dict[str, bytes]:
    """Every file of the repo at a ref, as path -> bytes. Nothing is extracted."""
    archive = github(f"/repos/{repo}/tarball/{ref}")
    if archive is None:
        raise ReleaseError(f"{repo} has no {ref}")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if member.isfile():
                # GitHub wraps everything in one <owner>-<repo>-<sha>/ folder.
                files[member.name.split("/", 1)[1]] = tar.extractfile(member).read()
    return files


def text(files: dict[str, bytes], path: str) -> str:
    if path not in files:
        raise ReleaseError(f"{path} is not in the repo at this tag")
    try:
        content = files[path].decode("utf-8-sig").replace("\r\n", "\n").strip()
    except UnicodeDecodeError as error:
        raise ReleaseError(f"{path} is not UTF-8") from error
    if not content:
        raise ReleaseError(f"{path} is empty")
    return content


def read_config(files: dict[str, bytes]) -> dict:
    try:
        config = json.loads(text(files, "esoui.json"))
    except json.JSONDecodeError as error:
        raise ReleaseError(f"esoui.json is not valid JSON: {error}") from error
    if not isinstance(config, dict):
        raise ReleaseError("esoui.json must hold one object")
    if type(config.get("id")) is not int or config["id"] <= 0:
        raise ReleaseError("esoui.json: id must be the number in the addon's ESOUI address")
    for key in ("title", "zip", "description", "changelog"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ReleaseError(f"esoui.json: {key} is missing")
    return config


def version_key(path: str) -> list[tuple[int, int, str]]:
    """Sort key that puts 1.10.0 after 1.9.0."""
    return [(1, int(part), "") if part.isdigit() else (0, 0, part) for part in re.findall(r"\d+|[A-Za-z]+", path)]


def full_changelog(files: dict[str, bytes], pattern: str, version: str) -> str:
    """ESOUI keeps one log per addon, so join the per-version files, newest first.

    The pattern holds {version}, as in docs/esoui-changelog-{version}.txt.
    Without it, the file is taken to be the full log already.
    """
    if "{version}" not in pattern:
        return text(files, pattern)
    current = pattern.replace("{version}", version)
    text(files, current)  # The version being released must have its own entry.
    entries = [path for path in files if fnmatch(path, pattern.replace("{version}", "[0-9]*"))]
    newer = [path for path in entries if version_key(path) > version_key(current)]
    entries = [path for path in entries if path not in newer]
    return "\n\n".join(text(files, path) for path in sorted(entries, key=version_key, reverse=True))


# --- Checking the zip ---------------------------------------------------------


def directives(manifest: str) -> dict[str, str]:
    found = {}
    for line in manifest.splitlines():
        match = re.match(r"^##\s*([A-Za-z]+)\s*:\s*(.*?)\s*$", line.strip())
        if match:
            found.setdefault(match.group(1), match.group(2))
    return found


def check_zip(data: bytes, version: str) -> dict:
    """What the zip holds. Raises when it would install broken or isn't this version."""
    try:
        bundle = zipfile.ZipFile(io.BytesIO(data))
        damaged = bundle.testzip()
    except zipfile.BadZipFile as error:
        raise ReleaseError("the release asset is not a zip") from error
    if damaged:
        raise ReleaseError(f"the zip is damaged at {damaged}")

    names = [name for name in bundle.namelist() if not name.endswith("/")]
    problems = []
    for name in names:
        path = PurePosixPath(name)
        if "\\" in name or path.is_absolute() or ".." in path.parts:
            problems.append(f"unsafe path: {name}")
        elif set(path.parts) & JUNK_PARTS or path.name.lower() in JUNK_NAMES or path.suffix.lower() in JUNK_SUFFIXES:
            problems.append(f"should not be in a release: {name}")

    folders = {PurePosixPath(name).parts[0] for name in names}
    if len(folders) != 1 or any("/" not in name for name in names):
        raise ReleaseError(f"the zip needs exactly one top-level folder, found: {', '.join(sorted(folders)) or 'nothing'}")
    folder = folders.pop()

    manifests = [f"{folder}/{folder}{suffix}" for suffix in (".txt", ".addon")]
    manifest_name = next((name for name in manifests if name in names), None)
    if manifest_name is None:
        raise ReleaseError(f"the zip has no {' or '.join(manifests)}")
    manifest = bundle.read(manifest_name).decode("utf-8-sig")
    info = directives(manifest)
    if info.get("Version") != version:
        problems.append(f"the tag says {version} but the zip's manifest says {info.get('Version', 'nothing')}")
    api_versions = re.findall(r"\d{6}", info.get("APIVersion", ""))
    if not api_versions:
        problems.append("the manifest has no APIVersion")

    for line in manifest.splitlines():
        entry = line.strip().replace("\\", "/")
        if not entry or entry.startswith(("#", ";")):
            continue
        # $(language) and $(APIVersion) are filled in by the game; any match will do.
        pattern = f"{folder}/" + re.sub(r"\$\(\w+\)", "*", entry)
        if not any(fnmatch(name.lower(), pattern.lower()) for name in names):
            problems.append(f"the manifest loads a missing file: {entry}")

    if problems:
        raise ReleaseError("the zip has problems:\n" + "\n".join(f"  - {problem}" for problem in problems))

    warnings = []
    if not any(PurePosixPath(name).name.upper().startswith("LICENSE") for name in names):
        warnings.append("The zip has no LICENSE file.")
    if ">=" in info.get("OptionalDependsOn", ""):
        warnings.append("OptionalDependsOn uses `>=`, which ESOUI's automated check reports as unsupported.")
    return {"folder": folder, "files": sorted(names), "api_versions": api_versions, "warnings": warnings}


# --- prepare ------------------------------------------------------------------


def prepare(repo: str, tag: str, mode: str, out: Path) -> str:
    """Write the bundle and return a summary for the person approving it."""
    owner, _, name = repo.partition("/")
    if not REPO_PATTERN.fullmatch(owner) or not REPO_PATTERN.fullmatch(name):
        raise ReleaseError(f"not a repo: {repo}")
    tag_match = TAG_PATTERN.fullmatch(tag)
    if not tag_match:
        raise ReleaseError(f"not a version tag: {tag}")
    version = tag_match.group(1)
    warnings = []

    files = read_source(repo, f"refs/tags/{tag}")
    if "esoui.json" not in files and mode == "test":
        # Lets an addon be tried out with a release made before it had the file.
        files = read_source(repo, "HEAD")
        warnings.append(f"{tag} has no esoui.json, so the ID and texts come from the default branch. Only allowed in test mode.")
    config = read_config(files)
    description = text(files, config["description"])
    changelog = full_changelog(files, config["changelog"], version)

    release = github(f"/repos/{repo}/releases/tags/{tag}")
    if release is None:
        raise ReleaseError(f"{repo} has no published GitHub release for {tag}")
    asset_name = config["zip"].replace("{version}", version)
    asset = next((item for item in json.loads(release)["assets"] if item["name"] == asset_name), None)
    if asset is None:
        raise ReleaseError(f"the {tag} release has no file named {asset_name}")
    archive = github(f"/repos/{repo}/releases/assets/{int(asset['id'])}", "application/octet-stream")
    if archive is None:
        raise ReleaseError(f"could not download {asset_name}")
    digest = hashlib.sha256(archive).hexdigest()
    if asset.get("digest") and asset["digest"] != f"sha256:{digest}":
        raise ReleaseError(f"{asset_name} does not match the checksum GitHub has for it")
    contents = check_zip(archive, version)
    warnings += contents["warnings"]
    if not (description + changelog).isascii():
        warnings.append("The texts hold non-English characters. Check how they look on the ESOUI page afterwards.")

    out.mkdir(parents=True, exist_ok=True)
    (out / "addon.zip").write_bytes(archive)
    (out / "description.txt").write_text(description, encoding="utf-8", newline="\n")
    (out / "changelog.txt").write_text(changelog, encoding="utf-8", newline="\n")
    request = {
        "repo": repo, "tag": tag, "version": version, "id": config["id"], "title": config["title"],
        "zip": asset_name, "sha256": digest, "api_versions": contents["api_versions"],
    }
    (out / "request.json").write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8", newline="\n")

    heading = "Publish on ESOUI" if mode == "publish" else "Test only, nothing will be published"
    lines = [
        f"## {heading}: {config['title']} {version}", "",
        "| | |", "|---|---|",
        f"| ESOUI page | [{config['id']}](https://www.esoui.com/downloads/info{config['id']}) |",
        f"| Source | [{repo} at {tag}](https://github.com/{repo}/tree/{tag}) |",
        f"| File | `{asset_name}`, {len(archive):,} bytes |",
        f"| SHA-256 | `{digest}` |",
        f"| APIVersion | {' '.join(contents['api_versions'])} |", "",
    ]
    lines += [f"> **Check:** {warning}\n" for warning in warnings]
    for label, body in (
        (f"Zip contents ({len(contents['files'])} files)", "\n".join(contents["files"])),
        ("Change log", changelog),
        ("Description", description),
    ):
        lines += [f"<details><summary>{label}</summary>", "", f"<pre>{html.escape(body)}</pre>", "", "</details>", ""]
    return "\n".join(lines)


# --- publish ------------------------------------------------------------------


def page_text(value: str) -> bytes:
    """Encode text the way a browser does when it submits ESOUI's own form.

    ESOUI reads the bytes as windows-1252, so UTF-8 would show up garbled.
    Characters outside windows-1252 are stored as HTML codes, such as &#8594;.
    """
    return value.encode("cp1252", "xmlcharrefreplace")


def multipart(fields: dict[str, str], filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8") + page_text(value) + b"\r\n"
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="updatefile"; filename="{filename}"\r\n'
        "Content-Type: application/zip\r\n\r\n".encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def esoui(path: str, token: str, body: bytes | None = None, content_type: str = "") -> tuple[int, bytes]:
    """GET, or POST when there is a body.

    Uses http.client because urllib rewrites the header's name to X-Api-Token,
    and ESOUI documents it in lower case. It also never follows redirects,
    which would carry the token to wherever they point.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "x-api-token": token}
    if body is not None:
        headers["Content-Type"] = content_type
    connection = http.client.HTTPSConnection(ESOUI_HOST, timeout=120)
    try:
        connection.request("GET" if body is None else "POST", f"/addons/{path}", body, headers)
        response = connection.getresponse()
        return response.status, response.read()
    except (OSError, http.client.HTTPException) as error:
        raise ReleaseError(f"could not reach {ESOUI_HOST}: {error}") from error
    finally:
        connection.close()


def esoui_get(path: str, token: str):
    status, body = esoui(path, token)
    reasons = {
        401: "the token's account is not an author of this addon",
        403: "the token is wrong or was deleted, or ESOUI has disabled the addon",
    }
    if status != 200:
        reply = body[:300].decode("utf-8", "replace")
        raise ReleaseError(f"ESOUI answered {status} for {path}: {reasons.get(status, 'unexpected answer')} ({reply})")
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        raise ReleaseError(f"ESOUI's answer for {path} is not JSON") from error


def game_versions(api_versions: list[str], compatible: list[dict]) -> list[str]:
    """ESOUI's names (12.1.0) for the manifest's API versions (101051)."""
    known = {str(item["interface"]): str(item["id"]) for item in compatible}
    found = [known[version] for version in api_versions if version in known]
    if not found:
        raise ReleaseError(f"ESOUI lists no game version for APIVersion {' '.join(api_versions)}")
    return found


def publish(bundle: Path, mode: str, token: str) -> str:
    request = json.loads((bundle / "request.json").read_text(encoding="utf-8"))
    archive = (bundle / "addon.zip").read_bytes()
    if hashlib.sha256(archive).hexdigest() != request["sha256"]:
        raise ReleaseError("the zip changed after it was checked")

    details = esoui_get(f"details/{request['id']}.json", token)
    details = details[0] if isinstance(details, list) and details else details
    if not isinstance(details, dict) or "title" not in details:
        raise ReleaseError("ESOUI's addon details have an unexpected shape")
    title = html.unescape(str(details["title"])).strip()
    if title.casefold() != request["title"].strip().casefold():
        raise ReleaseError(f"addon {request['id']} is \"{title}\" on ESOUI, but esoui.json says \"{request['title']}\"")
    if mode == "publish" and str(details.get("version", "")).strip() == request["version"]:
        raise ReleaseError(f"{request['version']} is already on ESOUI")

    fields = {
        "id": str(request["id"]),
        "version": request["version"],
        "compatible": ",".join(game_versions(request["api_versions"], esoui_get("compatible.json", token))),
        "description": (bundle / "description.txt").read_text(encoding="utf-8"),
        "changelog": (bundle / "changelog.txt").read_text(encoding="utf-8"),
    }
    body, content_type = multipart(fields, request["zip"], archive)
    for endpoint in ("updatetest", "update") if mode == "publish" else ("updatetest",):
        status, reply = esoui(endpoint, token, body, content_type)
        print(f"{endpoint}: {status} {reply[:1000].decode('utf-8', 'replace')}")
        if status != 202:
            raise ReleaseError(f"ESOUI refused the {endpoint} request with {status}")

    page = f"https://www.esoui.com/downloads/info{request['id']}"
    if mode == "publish":
        return f"## Sent to ESOUI: {title} {request['version']}\n\nGame version {fields['compatible']}. Check it on [its page]({page}).\n"
    return (
        f"## Test passed: {title} {request['version']}\n\nESOUI accepted the request and saved nothing. "
        f"Its page shows version {details.get('version', 'unknown')}; game version sent: {fields['compatible']}.\n"
    )


# --- Command line ---------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "publish"):
        command = commands.add_parser(name)
        command.add_argument("--mode", choices=("test", "publish"), default="test")
        command.add_argument("--bundle", type=Path, default=Path("bundle"))
        if name == "prepare":
            command.add_argument("--repo", required=True, help="owner/name")
            command.add_argument("--tag", required=True)
    args = parser.parse_args()

    try:
        if args.command == "prepare":
            summary = prepare(args.repo, args.tag, args.mode, args.bundle)
        else:
            token = os.environ.get("ESOUI_API_TOKEN", "").strip()
            if not token:
                raise ReleaseError("ESOUI_API_TOKEN is not set in the `esoui` environment")
            if not re.fullmatch(r"[!#-&(-~]+", token):
                raise ReleaseError("ESOUI_API_TOKEN holds spaces, quotes or line breaks; save only the token itself")
            summary = publish(args.bundle, args.mode, token)
    except ReleaseError as error:
        print(f"error: {error}", file=sys.stderr)
        summary, code = f"## Stopped\n\n<pre>{html.escape(str(error))}</pre>\n", 1
    else:
        print(summary)
        code = 0
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(summary + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
