"""The lap simulator's own loopback port: its page and the data it needs.

LapSeer, the lap simulator, runs in the browser. It needs a car's data
files and a track layout's racing line from the Assetto Corsa install,
which a page cannot read on its own, and it saves a setup, which has to
go through the same checks as every other setup telemetrist writes.
This serves both, on 127.0.0.1 only, on a port of its own (9668 by
default) so nothing here shares a listener with the in-game app's bridge.

    GET  /lapseer/                     the page (or a note that it is not
                                       installed yet)
    GET  /lapseer/v1/hello             api version, features, this server
    GET  /lapseer/v1/cars              installed cars
    GET  /lapseer/v1/tracks            installed tracks and their layouts
    GET  /lapseer/v1/car/<car>         the car's data files, base64
    GET  /lapseer/v1/line/<track>[/<layout>]   ai/fast_lane.ai, base64
    GET  /lapseer/v1/ranges/<car>      legal setup ranges and screen labels
    GET  /lapseer/v1/setups/<car>/<track>     saved setup names, newest first
    GET  /lapseer/v1/setup/<car>/<track>/<name>   one saved setup's text
    POST /lapseer/v1/setup             write a setup (never overwrites)

Every name in a path must be the plain folder name of something
installed; anything else is refused before a file is touched. Requests
must name this server in Host (a DNS-rebound page cannot), POSTs must be
JSON (a cross-site form cannot send it without a preflight, which gets no
CORS answer), and every response carries a Content-Security-Policy.
"""

import base64
import hashlib
import json
import math
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote

from . import circuit, db, lapseer_web, setups
from .bridge import _ExclusiveHTTPServer

API_VERSION = 1
API_MINOR = 1
FEATURES = ["cars", "tracks", "car", "line", "ranges", "setups", "setup",
            "save"]

# The page computes in a worker it starts from a blob: URL.
CSP = ("default-src 'self'; connect-src 'self'; worker-src 'self' blob:; "
       "frame-ancestors 'none'")
# Built assets carry a content hash in their names, so a name is never
# reused for different bytes.
IMMUTABLE = "public, max-age=31536000, immutable"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript",
    ".mjs": "text/javascript", ".css": "text/css",
    ".json": "application/json", ".svg": "image/svg+xml",
    ".png": "image/png", ".ico": "image/x-icon", ".webp": "image/webp",
    ".woff2": "font/woff2", ".woff": "font/woff",
    ".wasm": "application/wasm", ".txt": "text/plain; charset=utf-8"}
MAX_BODY_BYTES = 256 * 1024
# A car's data folder is a few hundred KB; data.acd the same. Anything far
# past this is not a car's physics.
MAX_CAR_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 8 * 1024 * 1024
# A setup file is a couple of KB.
MAX_SETUP_BYTES = 256 * 1024
LISTING_TTL_S = 30.0
BIND_RETRY_INTERVAL = 5.0

# A folder name AC content uses: no separators, no dots at the ends, no
# "..", nothing a path could be built from.
_PLAIN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .\-+()'&]{0,127}$")
_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

PLACEHOLDER = (
    "<!doctype html><meta charset=utf-8><meta name=color-scheme "
    "content='dark light'><title>LapSeer</title><body style='font:15px "
    "system-ui;padding:24px;max-width:40em'><h1>LapSeer</h1><p>The lap "
    "simulator page is not installed yet. The data it needs is already "
    "being served here. To install the page, run</p><pre>"
    "telemetrist-lapseer --update</pre>")


def plain_name(name) -> bool:
    return (isinstance(name, str) and bool(_PLAIN.match(name))
            and ".." not in name and not name.endswith((".", " ")))


def _ui_name(path: Path, fallback: str) -> str:
    """The display name from a ui_*.json, which AC tools write loosely:
    a byte-order mark, stray control characters, trailing commas."""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return fallback
    raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", raw)
    try:
        name = json.loads(raw).get("name")
    except (ValueError, AttributeError):
        m = re.search(r'"name"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
        name = m.group(1) if m else None
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def _children(d: Path) -> list[Path]:
    try:
        return sorted((p for p in d.iterdir() if p.is_dir()),
                      key=lambda p: p.name.lower())
    except OSError:
        return []


def list_cars(root: Path) -> list[dict]:
    out = []
    for p in _children(root / "content" / "cars"):
        if not plain_name(p.name):
            continue
        has_data = (p / "data").is_dir() or (p / "data.acd").is_file()
        out.append({"folder": p.name,
                    "name": _ui_name(p / "ui" / "ui_car.json", p.name),
                    "hasData": has_data})
    return out


def _line(track_dir: Path, layout: str | None) -> Path:
    base = track_dir / layout if layout else track_dir
    return base / "ai" / "fast_lane.ai"


def list_tracks(root: Path) -> list[dict]:
    out = []
    for p in _children(root / "content" / "tracks"):
        if not plain_name(p.name):
            continue
        layouts = []
        ui = p / "ui"
        for lay in _children(ui):
            if plain_name(lay.name) and (lay / "ui_track.json").is_file():
                layouts.append({
                    "layout": lay.name,
                    "name": _ui_name(lay / "ui_track.json", lay.name),
                    "hasLine": _line(p, lay.name).is_file()})
        out.append({"folder": p.name,
                    "name": _ui_name(ui / "ui_track.json", p.name),
                    "hasLine": _line(p, None).is_file(),
                    "layouts": layouts})
    return out


def _installed(root: Path, kind: str, name: str) -> Path | None:
    """The content folder of that exact name, or None. Matched against a
    listing, never joined first: a name only reaches the disk once it is
    known to be one of the folders there."""
    if not plain_name(name):
        return None
    for p in _children(root / "content" / kind):
        if p.name == name:
            return p
    return None


def car_files(car_dir: Path) -> dict[str, bytes]:
    """The car's physics files: an unpacked data/ folder when there is one
    (it wins in AC too), else data.acd as it is."""
    data = car_dir / "data"
    files: dict[str, bytes] = {}
    total = 0
    if data.is_dir():
        for p in sorted(data.iterdir()):
            if p.is_file():
                # One byte past the budget is enough to know it is over.
                with open(p, "rb") as f:
                    b = f.read(MAX_CAR_BYTES - total + 1)
                total += len(b)
                if total > MAX_CAR_BYTES:
                    raise ValueError("the car's data folder is too large")
                files[p.name] = b
        return files
    acd = car_dir / "data.acd"
    if acd.is_file():
        if acd.stat().st_size > MAX_CAR_BYTES:
            raise ValueError("the car's data.acd is too large")
        files["data.acd"] = acd.read_bytes()
    return files


def saved_setups(docs: Path, car: str, track: str) -> list[str]:
    # `track` is an installed track's folder, so only that folder: a
    # loose match could land on another track's.
    d = setups.setup_dir(docs, car, track, loose=False)
    if d is None:
        return []
    paths = [p for p in d.glob("*.ini") if p.is_file()]
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [p.stem for p in paths]


class LapseerServer:
    def __init__(self, db_path, docs_dir: Path, ranges_dir: Path,
                 port: int = 9668, identity=None, version: str | None = None,
                 game_car=None, web_dir: Path | None = None):
        self._db_path = db_path
        self._docs = Path(docs_dir)
        self._ranges_dir = Path(ranges_dir)
        self._port = port
        self._identity = identity or (lambda: {"pid": os.getpid(),
                                               "parent_pid": os.getppid(),
                                               "version": version})
        self.version = version
        self._game_car = game_car or (lambda: None)
        self._web_dir = web_dir
        self._web_lock = threading.Lock()
        self._web_cache: tuple = (None, None)
        self._server = None
        self._stop = threading.Event()
        self._conn = None
        self._conn_lock = threading.Lock()
        # One save at a time from the name check to the file, so two saves
        # of one new name cannot both pass the check.
        self._save_lock = threading.Lock()
        # Held while publishing or tearing down the listener, so a retry
        # cannot bind after stop().
        self._bind_lock = threading.Lock()
        self._listing: dict[str, tuple[float, list]] = {}
        self.error: str | None = None
        self.holder: dict | None = None

    # -- data ------------------------------------------------------------

    def _db(self, fn, *args):
        with self._conn_lock:
            if self._stop.is_set():
                raise RuntimeError("the LapSeer port is shutting down")
            if self._conn is None:
                self._conn = db.connect(self._db_path)
            return fn(self._conn, *args)

    def _root(self) -> Path | None:
        return circuit.ac_root()

    def _cached(self, kind: str, fn, root: Path) -> list:
        now = time.monotonic()
        hit = self._listing.get(kind)
        if hit and hit[0] > now and hit[2] == root:
            return hit[1]
        val = fn(root)
        self._listing[kind] = (now + LISTING_TTL_S, val, root)
        return val

    def hello(self) -> dict:
        root = self._root()
        out = {"api": {str(API_VERSION): API_MINOR}, "features": FEATURES,
               "telemetrist": self.version, "acFound": root is not None,
               "server": self._identity()}
        m = self.web()
        out["page"] = {"version": m["version"]} if m else None
        try:
            car = self._game_car()
        except Exception:      # noqa: BLE001 - the game is optional
            car = None
        if car:
            out["gameCar"] = car
        return out

    def ranges(self, car: str) -> list[dict] | None:
        def q(conn):
            return [dict(r) for r in conn.execute(
                "SELECT name, label, min_value, max_value, step, units,"
                " display_multiplier, show_clicks_mode, read_only, items_json"
                " FROM setup_ranges WHERE car = ? ORDER BY name", (car,))]
        rows = self._db(q)
        if not rows:
            return None
        out = []
        for r in rows:
            items = r.pop("items_json")
            try:
                r["items"] = json.loads(items) if items else None
            except ValueError:
                r["items"] = None
            r["read_only"] = bool(r["read_only"])
            out.append(r)
        return out

    def save(self, body: dict) -> tuple[int, dict]:
        root = self._root()
        if root is None:
            return 409, {"error": "The Assetto Corsa install was not found, "
                                  "so the car and track cannot be checked. "
                                  "Set TELEMETRIST_AC_ROOT to it."}
        car, track = body.get("car"), body.get("track")
        name, base = body.get("name"), body.get("base")
        values = body.get("values")
        car_dir = _installed(root, "cars", car)
        if car_dir is None:
            return 404, {"error": "That car is not installed."}
        track_dir = _installed(root, "tracks", track)
        if track_dir is None:
            return 404, {"error": "That track is not installed."}
        # From here on, the folder names as read from disk rather than the
        # request's strings: only those ever reach a path.
        car, track = car_dir.name, track_dir.name
        if not isinstance(name, str) or not setups._NAME_RE.match(name):
            return 400, {"error": "The name must be 1-61 letters, digits, "
                                  "spaces, hyphens, dots or underscores, "
                                  "starting with a letter or digit."}
        if not isinstance(values, dict) or not values or not all(
                isinstance(k, str) and _KEY.match(k)
                and isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(v)
                for k, v in values.items()):
            return 400, {"error": "values must be an object of setting "
                                  "names (as in setup files) to numbers."}
        with self._save_lock:
            return self._save(car, track, name, base, values)

    def _save(self, car, track, name, base, values) -> tuple[int, dict]:
        # Resolved once: the completeness check and the write must use one
        # set.
        try:
            ranges, _ = setups.resolve_ranges(
                self._ranges_dir, car, self._db(db.setup_ranges, car))
        except setups.SetupParseError:
            ranges = None       # write_setup refuses it, and says why
        existing = saved_setups(self._docs, car, track)
        if name.lower() in {n.lower() for n in existing}:
            return 409, {"error": f"A setup called '{name}' already exists "
                                  "for this car and track. Choose another "
                                  "name; nothing was written."}
        # The saved setup's own name, never the request's: only names read
        # from the folder reach a path.
        base_name = next((n for n in existing if n == base), None)
        if base is not None:
            if base_name is None:
                return 404, {"error": "The base setup was not found for "
                                      "this car and track."}
        else:
            # A setup file without a setting leaves whatever the car had
            # loaded before it, not the default (tested in AC): a partial
            # file is a different car each time it is loaded.
            missing = sorted(k for k in ranges or ()
                             if k not in values
                             and setups.SETTING_ALIASES.get(k) not in values)
            if missing:
                return 422, {"error": "Without a base setup the values must "
                                      "cover every setting, or the car keeps "
                                      "whatever was loaded before. Missing: "
                                      + ", ".join(missing) + "."}
        try:
            report = setups.write_setup(
                self._docs, self._ranges_dir, car, track, name, values,
                base_name,
                game_ranges=ranges,
                display=self._db(db.setup_display, car),
                overwrite=False, allow_unclamped=False, loose=False)
        except setups.SetupExistsError:
            return 409, {"error": f"A setup called '{name}' already exists "
                                  "for this car and track. Nothing was "
                                  "written."}
        except setups.UnclampedWriteError:
            return 422, {"error": "telemetrist does not know this car's "
                                  "legal setup ranges yet. Start Assetto "
                                  "Corsa with the telemetrist app enabled "
                                  "and open the setup screen once, then "
                                  "save again."}
        except setups.EmptySetupError as e:
            return 422, {"error": str(e)}
        except (ValueError, FileNotFoundError) as e:
            return 400, {"error": str(e)}
        self._listing.pop("setups", None)
        return 201, report

    def read_saved(self, car: str, track: str, name: str) -> tuple[int, dict]:
        """One saved setup's file, by its name exactly as the listing gives
        it: the request's name is only compared, never put in a path."""
        missing = (404, {"error": "No saved setup of that name for this car "
                                  "and track."})
        listed = next((n for n in saved_setups(self._docs, car, track)
                       if n == name), None)
        d = setups.setup_dir(self._docs, car, track, loose=False)
        if listed is None or d is None:
            return missing
        f = d / f"{listed}.ini"
        try:
            if f.stat().st_size > MAX_SETUP_BYTES:
                return 413, {"error": "The setup file is too large."}
            raw = f.read_bytes()
        except OSError:
            return missing
        return 200, {"name": listed,
                     "text": raw.decode("utf-8-sig", errors="replace")}

    # -- HTTP --------------------------------------------------------------

    def start(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "telemetrist-lapseer"
            sys_version = ""

            def log_message(self, *a):  # stdio is MCP's channel
                pass

            def _send(self, code, body, ctype="application/json",
                      cache="no-store"):
                if not isinstance(body, bytes):
                    body = (json.dumps(body).encode() if ctype ==
                            "application/json" else str(body).encode())
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", cache)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _host_ok(self) -> bool:
                port = self.server.server_address[1]
                return self.headers.get("Host", "") in (
                    f"127.0.0.1:{port}", f"localhost:{port}")

            def _parts(self) -> list[str] | None:
                """The path's segments after /lapseer/v1/, decoded, or None
                when the path is not one this port serves."""
                path = self.path.partition("?")[0]
                if not path.startswith("/lapseer/v1/"):
                    return None
                return [unquote(p) for p in
                        path[len("/lapseer/v1/"):].split("/")]

            def do_GET(self):
                try:
                    self._get()
                except Exception as e:  # noqa: BLE001
                    self._send(500, {"error": f"{type(e).__name__}: {e}"})

            def _get(self):
                if not self._host_ok():
                    return self._send(403, {"error": "forbidden"})
                path = self.path.partition("?")[0]
                if path == "/lapseer":
                    self.send_response(301)
                    self.send_header("Location", "/lapseer/")
                    self.send_header("Content-Security-Policy", CSP)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/lapseer/":
                    return self._send(200, srv.page(), "text/html; "
                                      "charset=utf-8", cache="no-cache")
                p = self._parts()
                if p is None:
                    rel = path[len("/lapseer/"):] if path.startswith(
                        "/lapseer/") else ""
                    data = srv.web_file(rel) if rel else None
                    if data is None:
                        return self._send(404, {"error": "not found"})
                    ext = rel[rel.rfind("."):].lower() if "." in rel else ""
                    return self._send(
                        200, data, CONTENT_TYPES.get(
                            ext, "application/octet-stream"),
                        cache="no-cache" if rel == "index.html"
                        else IMMUTABLE)
                if p == ["hello"]:
                    return self._send(200, srv.hello())
                root = srv._root()
                if p[0] in ("cars", "tracks", "car", "line", "ranges",
                            "setups", "setup") \
                        and root is None:
                    return self._send(409, {
                        "error": "The Assetto Corsa install was not found. "
                                 "Set TELEMETRIST_AC_ROOT to it."})
                if p == ["cars"]:
                    return self._send(200, {"cars": srv._cached(
                        "cars", list_cars, root)})
                if p == ["tracks"]:
                    return self._send(200, {"tracks": srv._cached(
                        "tracks", list_tracks, root)})
                if len(p) == 2 and p[0] == "car":
                    d = _installed(root, "cars", p[1])
                    if d is None:
                        return self._send(404, {
                            "error": "That car is not installed."})
                    files = car_files(d)
                    if not files:
                        return self._send(404, {
                            "error": "The car has neither a data folder nor "
                                     "a data.acd."})
                    return self._send(200, {
                        "files": {k: base64.b64encode(v).decode()
                                  for k, v in files.items()},
                        "from": "install"})
                if len(p) in (2, 3) and p[0] == "line":
                    d = _installed(root, "tracks", p[1])
                    if d is None:
                        return self._send(404, {
                            "error": "That track is not installed."})
                    layout = p[2] if len(p) == 3 else None
                    if layout is not None:
                        lays = {l["layout"] for t in srv._cached(
                            "tracks", list_tracks, root)
                            if t["folder"] == p[1] for l in t["layouts"]}
                        if layout not in lays:
                            return self._send(404, {
                                "error": "The track has no layout of that "
                                     "name."})
                    f = _line(d, layout)
                    if not f.is_file():
                        return self._send(404, {
                            "error": "This layout has no racing line "
                                     "(ai/fast_lane.ai), so it cannot be "
                                     "simulated."})
                    if f.stat().st_size > MAX_LINE_BYTES:
                        return self._send(413, {
                            "error": "The racing line file is too large."})
                    return self._send(200, {
                        "line": base64.b64encode(f.read_bytes()).decode()})
                if len(p) == 2 and p[0] == "ranges":
                    if _installed(root, "cars", p[1]) is None:
                        return self._send(404, {
                            "error": "That car is not installed."})
                    rows = srv.ranges(p[1])
                    if rows is None:
                        return self._send(404, {
                            "error": "telemetrist has no setup ranges for "
                                     "this car yet: open its setup screen "
                                     "once with the telemetrist app "
                                     "enabled."})
                    return self._send(200, {"ranges": rows})
                if len(p) == 3 and p[0] == "setups":
                    car = _installed(root, "cars", p[1])
                    track = _installed(root, "tracks", p[2])
                    if car is None or track is None:
                        return self._send(404, {
                            "error": "That car or track is not installed."})
                    return self._send(200, {"setups": saved_setups(
                        srv._docs, car.name, track.name)})
                if len(p) == 4 and p[0] == "setup":
                    car = _installed(root, "cars", p[1])
                    track = _installed(root, "tracks", p[2])
                    if car is None or track is None:
                        return self._send(404, {
                            "error": "That car or track is not installed."})
                    code, out = srv.read_saved(car.name, track.name, p[3])
                    return self._send(code, out)
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                try:
                    self._post()
                except Exception as e:  # noqa: BLE001
                    self._send(500, {"error": f"{type(e).__name__}: {e}"})

            def _post(self):
                if not self._host_ok():
                    return self._send(403, {"error": "forbidden"})
                ctype = self.headers.get("Content-Type", "").split(";")[0]
                if ctype.strip().lower() != "application/json":
                    return self._send(415, {"error": "JSON only"})
                if self._parts() != ["setup"]:
                    return self._send(404, {"error": "not found"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    n = -1
                if not 0 < n <= MAX_BODY_BYTES:
                    return self._send(413 if n > 0 else 400,
                                      {"error": "bad body length"})
                raw = self.rfile.read(n)
                if len(raw) != n:
                    return self._send(400, {"error": "incomplete body"})
                try:
                    body = json.loads(raw)
                except ValueError:
                    return self._send(400, {"error": "bad JSON"})
                if not isinstance(body, dict):
                    return self._send(400, {"error": "bad JSON"})
                code, out = srv.save(body)
                return self._send(code, out)

            def do_OPTIONS(self):
                # No CORS: a preflight from another origin gets nothing it
                # can use.
                self._send(405, {"error": "no"})

            do_PUT = do_DELETE = do_PATCH = do_OPTIONS

        self._handler = Handler
        if not self._try_bind():
            threading.Thread(target=self._retry, daemon=True).start()

    # -- the page ----------------------------------------------------------

    def web(self) -> dict | None:
        """The installed page's manifest, or None with no page installed or
        one whose files no longer match it. Checked again whenever any
        file in the folder changes."""
        if not self._web_dir:
            return None
        key = []
        try:
            for p in sorted(Path(self._web_dir).rglob("*")):
                st = p.stat()
                key.append((p.as_posix(), st.st_mtime_ns, st.st_size,
                            st.st_ino, st.st_ctime_ns))
        except OSError:
            return None
        with self._web_lock:
            if self._web_cache[0] != key:
                self._web_cache = (key, lapseer_web.read_install(
                    self._web_dir))
            return self._web_cache[1]

    def web_file(self, path: str) -> bytes | None:
        """A file of the installed page, only by a path its manifest lists
        and only while its bytes are still the ones listed. The request's
        path is looked up, never joined onto a folder."""
        m = self.web()
        f = next((f for f in m["files"] if f["path"] == path), None) \
            if m else None
        if f is None:
            return None
        try:
            data = Path(self._web_dir).joinpath(
                *f["path"].split("/")).read_bytes()
        except OSError:
            return None
        if len(data) != f["size"] or \
                hashlib.sha256(data).hexdigest() != f["sha256"]:
            return None
        return data

    def page(self) -> bytes:
        return self.web_file("index.html") or PLACEHOLDER.encode()

    def _try_bind(self) -> bool:
        with self._bind_lock:
            if self._stop.is_set():
                return True
            try:
                self._server = _ExclusiveHTTPServer(
                    ("127.0.0.1", self._port), self._handler)
            except (OSError, OverflowError) as e:
                if self.holder is None:
                    self.error = f"LapSeer port {self._port} is taken: {e}"
                return False
            self.error = None
            self.holder = None
            self._port = self._server.server_address[1]
            threading.Thread(target=self._server.serve_forever,
                             daemon=True).start()
            return True

    def _retry(self):
        from . import ports
        self.holder = ports.holder(self._port)
        self.error = (f"LapSeer port {self._port} is taken. "
                      f"{self.holder['summary']}")
        while not self._stop.wait(BIND_RETRY_INTERVAL):
            if self._try_bind():
                return

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/lapseer/"

    def stop(self):
        with self._bind_lock:
            self._stop.set()
            server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        with self._conn_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
