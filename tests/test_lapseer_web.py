"""LapSeer's page: fetched from its releases, checked, installed, served.

The page is code that runs in the driver's browser with this server's
data and its setup writer one request away, so what reaches the folder
it is served from has to be exactly what a release listed: every file
with its size and sha256, nothing more, at paths that cannot leave the
folder. Then only the files the installed manifest names are served.
"""

import hashlib
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import run_module  # noqa: E402

from telemetrist import lapseer, lapseer_web as W  # noqa: E402

INDEX = b"<!doctype html><script type=module src=./assets/index-a1.js>" \
        b"</script>"
JS = b"new Worker(URL.createObjectURL(new Blob(['1'])))"
CSS = b"body{color:#eee}"
FILES = {"index.html": INDEX, "assets/index-a1.js": JS,
         "assets/index-b2.css": CSS}


def _manifest(version="0.1.1", files=None, api=(1, 0), app="lapseer-web"):
    files = FILES if files is None else files
    return json.dumps({
        "app": app, "version": version,
        "api": {"version": api[0], "minor": api[1]},
        "files": [{"path": p, "size": len(b),
                   "sha256": hashlib.sha256(b).hexdigest()}
                  for p, b in sorted(files.items())]}, indent=2).encode()


def _zip(files=None, manifest=None, dirs=True):
    files = FILES if files is None else files
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if dirs:
            z.writestr("assets/", b"")
        for p, b in files.items():
            z.writestr(p, b)
        if manifest is not None:
            z.writestr("manifest.json", manifest)
    return buf.getvalue()


def _release(version="0.1.1", api=(1, 0), assets=True, draft=False,
             prerelease=False, files=None):
    """A GitHub release object and the bytes its asset URLs serve."""
    m = _manifest(version, files, api)
    z = _zip(files, m)
    base = f"https://example.test/{version}"
    rel = {"tag_name": f"lapseer-web@{version}", "draft": draft,
           "prerelease": prerelease, "html_url": base, "assets": []}
    served = {}
    if assets:
        for name, data in ((f"lapseer-web-{version}.zip", z),
                           (f"lapseer-web-{version}.manifest.json", m)):
            url = f"{base}/{name}"
            rel["assets"].append({"name": name, "size": len(data),
                                  "browser_download_url": url})
            served[url] = data
    return rel, served


def _fetcher(*releases, extra=None):
    served, rels = {}, []
    for rel, s in releases:
        rels.append(rel)
        served.update(s)
    served.update(extra or {})
    calls = []

    def fetch(url, limit=None):
        calls.append(url)
        if "/releases" in url and url.startswith(W.DEFAULT_API):
            return json.dumps(rels).encode()
        if url not in served:
            raise OSError(f"404 {url}")
        return served[url]
    fetch.calls = calls
    return fetch


# --- the manifest -----------------------------------------------------------

def test_a_manifest_with_an_unsafe_path_is_refused():
    for bad in ("/etc/passwd", "../x.js", "assets/../../x", "assets\\x.js",
                "C:/x.js", "c:x.js", "", "assets//x.js", "./index.html",
                "manifest.json", "assets/"):
        m = json.loads(_manifest())
        m["files"].append({"path": bad, "size": 1, "sha256": "0" * 64})
        try:
            W.parse_manifest(json.dumps(m).encode())
        except W.ReleaseError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_a_manifest_that_is_not_lapseer_web_or_is_malformed_is_refused():
    cases = [
        _manifest(app="something-else"),
        b"not json",
        json.dumps({"app": "lapseer-web", "version": "0.1.1",
                    "api": {"version": 1, "minor": 0}, "files": []}).encode(),
    ]
    m = json.loads(_manifest())
    m["files"][0]["sha256"] = "xyz"
    cases.append(json.dumps(m).encode())
    m = json.loads(_manifest())
    m["files"].append(dict(m["files"][0]))       # the same path twice
    cases.append(json.dumps(m).encode())
    m = json.loads(_manifest())
    m["api"]["version"] = "1"
    cases.append(json.dumps(m).encode())
    # The port asks for index.html by exactly that name.
    cases.append(_manifest(files={"INDEX.HTML": INDEX}))
    for raw in cases:
        try:
            W.parse_manifest(raw)
        except W.ReleaseError:
            continue
        raise AssertionError(f"accepted {raw[:80]!r}")


def test_a_build_installs_only_for_the_same_major_and_a_minor_we_have():
    def ok(api):
        return W.compatible(W.parse_manifest(_manifest(api=api)),
                            major=1, minor=2)
    assert ok((1, 0)) and ok((1, 2))
    assert not ok((1, 3)) and not ok((2, 0)) and not ok((0, 9))


# --- the zip ----------------------------------------------------------------

def test_a_zip_that_matches_its_manifest_gives_its_files_without_dirs():
    m = _manifest()
    files = W.verify_zip(_zip(manifest=m), m)
    assert files == FILES, sorted(files)


def test_a_zip_that_differs_from_its_manifest_in_any_way_is_refused():
    m = _manifest()
    cases = {
        "an extra file": _zip({**FILES, "assets/extra.js": b"x"}, m),
        "a missing file": _zip({k: v for k, v in FILES.items()
                                if k != "index.html"}, m),
        "a changed file": _zip({**FILES, "assets/index-a1.js": b"evil()"}, m),
        "no manifest inside": _zip(manifest=None),
        "a different manifest inside": _zip(manifest=_manifest("0.1.2")),
        "a backslash path": _zip({**FILES, "assets\\x.js": b""}, m),
        "a parent path": _zip({**FILES, "../x.js": b""}, m),
        "not a zip": b"PK not really",
    }
    for what, z in cases.items():
        try:
            W.verify_zip(z, m)
        except W.ReleaseError:
            continue
        raise AssertionError(f"accepted {what}")


# --- choosing a release -----------------------------------------------------

def test_the_newest_compatible_release_with_assets_is_chosen():
    fetch = _fetcher(_release("0.3.0", api=(2, 0)),     # a newer interface
                     _release("0.2.1", api=(1, 5)),     # needs a newer minor
                     _release("0.2.0", assets=False),   # no build attached
                     _release("0.1.9", draft=True),
                     _release("0.1.8", prerelease=True),
                     _release("0.1.2"),
                     _release("0.1.10"),                # numeric, not text
                     _release("0.1.1"))
    out = W.latest(fetch)
    assert out["version"] == "0.1.10", out
    skipped = {s["version"]: s["reason"] for s in out["skipped"]}
    assert set(skipped) == {"0.3.0", "0.2.1", "0.2.0"}, skipped
    # Compatibility is read from the small manifest before any zip is
    # fetched.
    assert not any(u.endswith(".zip") for u in fetch.calls), fetch.calls


def test_a_compatible_release_past_the_first_page_is_found():
    rel, served = _release("0.1.1")
    # A full page of other releases: 100 is GitHub's largest page.
    others = [{"tag_name": f"other@{i}.0.0", "assets": []}
              for i in range(100)]

    def fetch(url, limit=None):
        if url.startswith(W.DEFAULT_API):
            q = parse_qs(urlsplit(url).query)
            n = int(q.get("page", ["1"])[0])
            size = int(q.get("per_page", ["30"])[0])
            rels = others + [rel]
            return json.dumps(rels[(n - 1) * size:n * size]).encode()
        return served[url]
    assert W.latest(fetch)["version"] == "0.1.1"


def test_no_release_at_all_says_so_rather_than_failing():
    out = W.latest(_fetcher())
    assert out["version"] is None and out["skipped"] == [], out


# --- installing -------------------------------------------------------------

def test_an_update_installs_the_page_and_keeps_the_previous_copy():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        out = W.update(d, _fetcher(_release("0.1.1")))
        assert out["installed"] == "0.1.1" and out["updated"], out
        assert W.installed(d)["version"] == "0.1.1"
        cur = d / "lapseer-web" / "current"
        assert (cur / "assets" / "index-a1.js").read_bytes() == JS
        again = W.update(d, _fetcher(_release("0.1.1")))
        assert again["updated"] is False and again["installed"] == "0.1.1"
        new = {**FILES, "assets/index-c3.js": b"v2"}
        out = W.update(d, _fetcher(_release("0.1.2", files=new)))
        assert out["installed"] == "0.1.2" and out["previous"] == "0.1.1"
        prev = d / "lapseer-web" / "previous"
        assert json.loads((prev / "manifest.json").read_bytes())[
            "version"] == "0.1.1"
        assert (cur / "assets" / "index-c3.js").read_bytes() == b"v2"
        assert not [p for p in (d / "lapseer-web").iterdir()
                    if p.name not in ("current", "previous")]


def test_a_bad_download_leaves_the_installed_page_untouched():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        W.update(d, _fetcher(_release("0.1.1")))
        rel, served = _release("0.1.2")
        zurl = next(u for u in served if u.endswith(".zip"))
        served[zurl] = _zip({**FILES, "index.html": b"tampered"},
                            served[zurl.replace(".zip", ".manifest.json")])
        out = W.update(d, _fetcher((rel, served)))
        assert out["updated"] is False and "error" in out, out
        assert W.installed(d)["version"] == "0.1.1"
        assert (d / "lapseer-web" / "current" / "index.html").read_bytes() \
            == INDEX
        assert not [p for p in (d / "lapseer-web").iterdir()
                    if p.name not in ("current", "previous")]


def test_an_older_release_never_replaces_a_newer_install():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        W.update(d, _fetcher(_release("0.2.0")))
        out = W.update(d, _fetcher(_release("0.1.9")))
        assert out["updated"] is False and out["installed"] == "0.2.0", out
        # Not even once its files are damaged; the same release repairs it.
        index = d / "lapseer-web" / "current" / "index.html"
        index.write_bytes(b"x")
        out = W.update(d, _fetcher(_release("0.1.9")))
        assert out["updated"] is False and out["installed"] == "0.2.0", out
        out = W.update(d, _fetcher(_release("0.2.0")))
        assert out["updated"] is True and index.read_bytes() == INDEX, out


def test_an_install_whose_files_were_changed_on_disk_is_not_trusted():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        W.update(d, _fetcher(_release("0.1.1")))
        (d / "lapseer-web" / "current" / "index.html").write_bytes(b"x")
        assert W.installed(d) is None


# --- serving it -------------------------------------------------------------

def _serve(d: Path):
    srv = lapseer.LapseerServer(d / "t.db", d / "docs", d / "ranges", port=0,
                                version="9.9.9",
                                web_dir=d / "lapseer-web" / "current")
    srv.start()
    return srv


def _get(port, path):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
    r = c.getresponse()
    body = r.read()
    hdr = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, body, hdr


def test_the_installed_page_and_only_its_listed_files_are_served():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        W.update(d, _fetcher(_release("0.1.1")))
        cur = d / "lapseer-web" / "current"
        (cur / "assets" / "planted.js").write_bytes(b"not listed")
        srv = _serve(d)
        try:
            code, body, hdr = _get(srv.port, "/lapseer/")
            assert code == 200 and body == INDEX, (code, body)
            assert hdr["cache-control"] == "no-cache", hdr
            assert "worker-src 'self' blob:" in hdr[
                "content-security-policy"], hdr
            code, body, hdr = _get(srv.port, "/lapseer/assets/index-a1.js")
            assert code == 200 and body == JS, code
            assert hdr["content-type"].startswith("text/javascript"), hdr
            assert "immutable" in hdr["cache-control"], hdr
            code, _, hdr = _get(srv.port, "/lapseer/assets/index-b2.css")
            assert code == 200 and hdr["content-type"].startswith(
                "text/css"), hdr
            for path in ("/lapseer/assets/planted.js",
                         "/lapseer/manifest.json",
                         "/lapseer/assets/../index.html",
                         "/lapseer/assets/%2e%2e/index.html",
                         "/lapseer/assets%5cindex-a1.js",
                         "/lapseer/ASSETS/index-a1.js"):
                code, _, _ = _get(srv.port, path)
                assert code == 404, (path, code)
            code, h, _ = _get(srv.port, "/lapseer/v1/hello")
            assert json.loads(h)["page"] == {"version": "0.1.1"}, h
        finally:
            srv.stop()


def test_a_page_whose_files_changed_reads_as_not_installed():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        W.update(d, _fetcher(_release("0.1.1")))
        srv = _serve(d)
        try:
            code, h, _ = _get(srv.port, "/lapseer/v1/hello")
            assert json.loads(h)["page"] == {"version": "0.1.1"}, h
            (d / "lapseer-web" / "current" / "index.html").write_bytes(b"x")
            code, h, _ = _get(srv.port, "/lapseer/v1/hello")
            assert json.loads(h)["page"] is None, h
        finally:
            srv.stop()


def test_without_an_install_the_placeholder_says_how_to_get_the_page():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        srv = _serve(d)
        try:
            code, body, _ = _get(srv.port, "/lapseer/")
            assert code == 200 and b"telemetrist-lapseer --update" in body
            code, h, _ = _get(srv.port, "/lapseer/v1/hello")
            assert json.loads(h)["page"] is None, h
        finally:
            srv.stop()


# --- opening it -------------------------------------------------------------

def test_the_link_prefills_car_track_and_layout():
    url = W.page_url(9668, car="pm3dm_volvo_s40_btcc", track="rt_daytona",
                     layout="tri-oval")
    assert url == ("http://127.0.0.1:9668/lapseer/?car=pm3dm_volvo_s40_btcc"
                   "&track=rt_daytona&layout=tri-oval"), url
    assert W.page_url(9668) == "http://127.0.0.1:9668/lapseer/"
    assert W.page_url(9668, car="a b&c") == \
        "http://127.0.0.1:9668/lapseer/?car=a+b%26c"


def test_the_command_line_installs_and_opens_without_a_running_server():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        opened = []
        rc = W.main(["--update", "--car", "x_car", "--no-browser"],
                    data_dir=d, fetch=_fetcher(_release("0.1.1")),
                    open_url=opened.append, port=9668)
        assert rc == 0 and W.installed(d)["version"] == "0.1.1"
        rc = W.main(["--car", "x_car", "--track", "y"], data_dir=d,
                    fetch=_fetcher(), open_url=opened.append, port=9668)
        assert rc == 0 and opened == [
            "http://127.0.0.1:9668/lapseer/?car=x_car&track=y"], opened


if __name__ == "__main__":
    run_module(globals())
