"""LapSeer's page: find a release, check it, install it, say where it is.

The page is built and released from its own repository as
``lapseer-web@X.Y.Z``, with two assets: ``lapseer-web-X.Y.Z.zip`` (the
page, with a ``manifest.json`` at its root) and a copy of that manifest
beside it, so compatibility is known before the zip is fetched::

    {"app": "lapseer-web", "version": "0.1.1",
     "api": {"version": 1, "minor": 0},
     "files": [{"path": "index.html", "size": 1086, "sha256": "..."}, ...]}

A build speaks ``/lapseer/v1/`` when ``api.version`` is this server's
major and needs at least minor ``api.minor`` of it. The page runs in the
driver's browser next to this server's setup writer, so nothing is
installed that the manifest does not list exactly: every file present
with its size and sha256, nothing more, every path relative and plain.
The new copy is unpacked beside the installed one and swapped in by
renaming, and the copy it replaces is kept as ``previous``.

    telemetrist-lapseer [--car C] [--track T] [--layout L]
    telemetrist-lapseer --update        install the newest compatible page
    telemetrist-lapseer --check         say what is installed and available
"""

import argparse
import hashlib
import io
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlencode

from . import config

APP = "lapseer-web"
TAG_PREFIX = APP + "@"
DEFAULT_REPO = "mishan/lapseer"
DEFAULT_API = "https://api.github.com"
DEFAULT_PORT = 9668
FOLDER = "lapseer-web"
HTTP_TIMEOUT = 30.0
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ZIP_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_FILES = 512
# GitHub's largest page; past this many pages the repository holds more
# than LapSeer's releases.
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 10

_SEMVER = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# One path segment of a built page: hashed asset names, no separators,
# no leading dot (so no "." or ".."), nothing a drive letter could hide in.
_SEGMENT = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_\-.]{0,127}$")


class ReleaseError(Exception):
    """A release that cannot be installed, and why, in the driver's words."""


def _api() -> str:
    return (config.env("LAPSEER_API") or DEFAULT_API).rstrip("/")


def _repo() -> str:
    return config.env("LAPSEER_REPO") or DEFAULT_REPO


def parse_version(text) -> tuple[int, int, int] | None:
    m = _SEMVER.match(text) if isinstance(text, str) else None
    return tuple(int(g) for g in m.groups()) if m else None


def safe_path(path) -> bool:
    """A manifest or zip path that can only name a file inside the folder."""
    if not isinstance(path, str) or path == "manifest.json":
        return False
    parts = path.split("/")
    return all(_SEGMENT.match(p) for p in parts) and len(parts) <= 8


def parse_manifest(raw: bytes) -> dict:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ReleaseError("The release's manifest is too large.")
    try:
        m = json.loads(raw)
    except ValueError:
        raise ReleaseError("The release's manifest is not JSON.") from None
    if not isinstance(m, dict) or m.get("app") != APP:
        raise ReleaseError("The release's manifest is not for LapSeer's "
                           "page.")
    if parse_version(m.get("version")) is None:
        raise ReleaseError("The release's manifest has no version.")
    api = m.get("api")
    if not (isinstance(api, dict)
            and all(type(api.get(k)) is int and api[k] >= 0
                    for k in ("version", "minor"))):
        raise ReleaseError("The release's manifest does not say which "
                           "interface it needs.")
    files = m.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise ReleaseError("The release's manifest lists no files.")
    seen = set()
    for f in files:
        if not (isinstance(f, dict) and safe_path(f.get("path"))
                and type(f.get("size")) is int and f["size"] >= 0
                and isinstance(f.get("sha256"), str)
                and _SHA256.match(f["sha256"])):
            raise ReleaseError("The release's manifest lists a file it "
                               "cannot install.")
        # Case-folded: on Windows two spellings are one file.
        key = f["path"].lower()
        if key in seen:
            raise ReleaseError("The release's manifest lists a file twice.")
        seen.add(key)
    # Exact: the port looks it up by that name.
    if not any(f["path"] == "index.html" for f in files):
        raise ReleaseError("The release has no index.html.")
    return m


def compatible(manifest: dict, major: int | None = None,
               minor: int | None = None) -> bool:
    if major is None or minor is None:
        from .lapseer import API_MINOR, API_VERSION
        major = API_VERSION if major is None else major
        minor = API_MINOR if minor is None else minor
    api = manifest["api"]
    return api["version"] == major and api["minor"] <= minor


def verify_zip(zip_bytes: bytes, manifest_raw: bytes) -> dict[str, bytes]:
    """The zip's files by path, if and only if they are exactly what the
    manifest lists and the zip's own manifest is the one given."""
    manifest = parse_manifest(manifest_raw)
    want = {f["path"]: f for f in manifest["files"]}
    try:
        z = zipfile.ZipFile(io.BytesIO(zip_bytes))
        infos = z.infolist()
    except (zipfile.BadZipFile, ValueError, OSError):
        raise ReleaseError("The release's zip cannot be read.") from None
    files, inner, total = {}, None, 0
    with z:
        for info in infos:
            name = info.filename
            if name.endswith("/"):
                continue        # a directory entry; its files are checked
            if name != "manifest.json" and name not in want:
                raise ReleaseError("The release's zip holds a file its "
                                   "manifest does not list.")
            if name in files or (name == "manifest.json"
                                 and inner is not None):
                raise ReleaseError("The release's zip holds a file twice.")
            total += info.file_size
            if total > MAX_UNPACKED_BYTES:
                raise ReleaseError("The release's zip is too large.")
            try:
                data = z.read(info)
            except (zipfile.BadZipFile, ValueError, OSError,
                    NotImplementedError):
                raise ReleaseError("The release's zip cannot be read.") \
                    from None
            if name == "manifest.json":
                inner = data
            else:
                files[name] = data
    if inner is None or inner != manifest_raw:
        raise ReleaseError("The manifest inside the release's zip is not "
                           "the one published beside it.")
    for path, f in want.items():
        data = files.get(path)
        if (data is None or len(data) != f["size"]
                or hashlib.sha256(data).hexdigest() != f["sha256"]):
            raise ReleaseError("A file in the release's zip does not match "
                               "its manifest.")
    return files


# --- releases ---------------------------------------------------------------

def _fetch(url: str, limit: int | None = None) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "telemetrist-updater",
        "Accept": ("application/vnd.github+json" if url.startswith(_api())
                   else "application/octet-stream")})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = resp.read(limit + 1 if limit else -1)
    if limit and len(data) > limit:
        raise ReleaseError("A release file is larger than any page should "
                           "be.")
    return data


def _assets(rel: dict, version: str) -> tuple[str, str] | None:
    by = {a.get("name"): a.get("browser_download_url")
          for a in rel.get("assets") or () if isinstance(a, dict)}
    z = by.get(f"{APP}-{version}.zip")
    m = by.get(f"{APP}-{version}.manifest.json")
    return (z, m) if isinstance(z, str) and isinstance(m, str) else None


def latest(fetch=None) -> dict:
    """The newest release this server can serve, and the newer ones it
    passed over. Only the small manifests are fetched here."""
    fetch = fetch or _fetch
    rels = []
    for n in range(1, MAX_RELEASE_PAGES + 1):
        page = json.loads(fetch(
            f"{_api()}/repos/{_repo()}/releases"
            f"?per_page={RELEASES_PER_PAGE}&page={n}", MAX_MANIFEST_BYTES * 4))
        if not isinstance(page, list):
            break
        rels += page
        if len(page) < RELEASES_PER_PAGE:
            break
    found = []
    for rel in rels:
        if not isinstance(rel, dict) or rel.get("draft") \
                or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith(TAG_PREFIX):
            continue
        v = parse_version(tag[len(TAG_PREFIX):])
        if v is not None:
            found.append((v, tag[len(TAG_PREFIX):], rel))
    skipped = []
    for _, version, rel in sorted(found, key=lambda t: t[0], reverse=True):
        urls = _assets(rel, version)
        if urls is None:
            skipped.append({"version": version,
                            "reason": "no page attached to the release"})
            continue
        try:
            raw = fetch(urls[1], MAX_MANIFEST_BYTES)
            m = parse_manifest(raw)
        except (ReleaseError, OSError, urllib.error.URLError) as e:
            skipped.append({"version": version, "reason": str(e)})
            continue
        if m["version"] != version:
            skipped.append({"version": version, "reason": "its manifest "
                            "names a different version"})
            continue
        if not compatible(m):
            api = m["api"]
            skipped.append({"version": version, "reason": (
                f"needs interface {api['version']}.{api['minor']}, newer "
                "than this telemetrist serves; update telemetrist")})
            continue
        return {"version": version, "zip_url": urls[0], "manifest": raw,
                "url": rel.get("html_url"), "skipped": skipped}
    return {"version": None, "skipped": skipped}


# --- the installed copy -----------------------------------------------------

def _home(data_dir: Path) -> Path:
    return Path(data_dir) / FOLDER


def read_install(web_dir: Path, verify: bool = True) -> dict | None:
    """The manifest of the page in web_dir, or None when there is none or
    its listed files are not what it says (verify=False skips hashing)."""
    try:
        m = parse_manifest((Path(web_dir) / "manifest.json").read_bytes())
    except (OSError, ReleaseError):
        return None
    if verify:
        for f in m["files"]:
            p = Path(web_dir).joinpath(*f["path"].split("/"))
            try:
                data = p.read_bytes()
            except OSError:
                return None
            if len(data) != f["size"] or \
                    hashlib.sha256(data).hexdigest() != f["sha256"]:
                return None
    return m


def installed(data_dir: Path) -> dict | None:
    return read_install(_home(data_dir) / "current")


def _install(data_dir: Path, files: dict[str, bytes],
             manifest_raw: bytes) -> None:
    home = _home(data_dir)
    home.mkdir(parents=True, exist_ok=True)
    staging = home / f".staging-{uuid.uuid4().hex}"
    cur, prev = home / "current", home / "previous"
    try:
        for path, data in files.items():
            p = staging.joinpath(*path.split("/"))
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        (staging / "manifest.json").write_bytes(manifest_raw)
        if read_install(staging) is None:   # what landed on disk
            raise ReleaseError("The page did not write out intact.")
        if cur.exists():
            if prev.exists():
                shutil.rmtree(prev)
            cur.rename(prev)
        try:
            staging.rename(cur)
        except OSError:
            if prev.exists() and not cur.exists():
                prev.rename(cur)
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def update(data_dir: Path, fetch=None) -> dict:
    """Install the newest compatible page when it is newer than the one
    installed. Never downgrades; a failure leaves the installed page as
    it was."""
    fetch = fetch or _fetch
    # The version even when its files no longer match: a damaged install
    # may be repaired by the same release, never replaced by an older one.
    have = read_install(_home(data_dir) / "current", verify=False)
    have_v = have["version"] if have else None
    intact = installed(data_dir) is not None
    out = {"installed": have_v, "updated": False}
    try:
        best = latest(fetch)
    except (OSError, urllib.error.URLError, ValueError, ReleaseError) as e:
        out["error"] = f"Could not reach LapSeer's releases: {e}"
        return out
    out["latest"] = best["version"]
    if best["skipped"]:
        out["skipped"] = best["skipped"]
    if best["version"] is None or (have_v and (
            parse_version(have_v) > parse_version(best["version"])
            or (have_v == best["version"] and intact))):
        return out
    try:
        z = fetch(best["zip_url"], MAX_ZIP_BYTES)
        files = verify_zip(z, best["manifest"])
        _install(data_dir, files, best["manifest"])
    except (ReleaseError, OSError, urllib.error.URLError) as e:
        out["error"] = (f"LapSeer {best['version']} was not installed: {e} "
                        "The installed page is unchanged.")
        return out
    out.update(installed=best["version"], updated=True, previous=have_v)
    return out


# --- opening it -------------------------------------------------------------

def port() -> int:
    try:
        return int(config.env("LAPSEER_PORT") or DEFAULT_PORT) \
            or DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT


def page_url(port: int, car: str | None = None, track: str | None = None,
             layout: str | None = None) -> str:
    q = {k: v for k, v in (("car", car), ("track", track),
                           ("layout", layout)) if v}
    return f"http://127.0.0.1:{port}/lapseer/" + (
        "?" + urlencode(q) if q else "")


def _server_answers(p: int) -> bool:
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{p}/lapseer/v1/hello", timeout=1) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError, ValueError):
        return False


def main(argv: list[str] | None = None, data_dir: Path | None = None,
         fetch=None, open_url=None, port=None) -> int:
    ap = argparse.ArgumentParser(
        prog="telemetrist-lapseer",
        description="Open LapSeer, the lap simulator, or install its page.")
    ap.add_argument("--car", help="car folder to open with")
    ap.add_argument("--track", help="track folder to open with")
    ap.add_argument("--layout", help="track layout to open with")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--update", action="store_true",
                   help="install the newest page this telemetrist can serve")
    g.add_argument("--check", action="store_true",
                   help="say what is installed and what is available")
    ap.add_argument("--no-browser", action="store_true",
                    help="print the link instead of opening it")
    args = ap.parse_args(argv)
    data_dir = Path(data_dir) if data_dir else config.data_dir()
    p = port if port is not None else globals()["port"]()

    if args.check:
        have = installed(data_dir)
        try:
            best = latest(fetch)
        except (OSError, urllib.error.URLError, ValueError,
                ReleaseError) as e:
            best = {"error": str(e)}
        best.pop("manifest", None)
        best.pop("zip_url", None)
        print(json.dumps({"installed": have["version"] if have else None,
                          "available": best}, indent=2))
        return 0
    if args.update:
        out = update(data_dir, fetch)
        print(json.dumps(out, indent=2))
        if out.get("error"):
            return 1
    url = page_url(p, args.car, args.track, args.layout)
    if installed(data_dir) is None:
        print("LapSeer's page is not installed: run "
              "telemetrist-lapseer --update")
    if open_url is None and not _server_answers(p):
        print("Nothing answers on the LapSeer port. It is served while a "
              "chat with telemetrist is open, or while telemetrist-pit-wall "
              "runs.")
    if args.no_browser:
        print(url)
    else:
        if open_url is None:
            import webbrowser
            open_url = webbrowser.open
        open_url(url)
        print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
