"""The lap simulator's loopback port: what it serves and what it refuses.

The page runs in a browser, so this port is reachable from any page the
driver opens. These pin that it answers only its own paths, only to a
request that names it in Host, only JSON in a POST, only names of
installed content, and that a save never replaces a file.
"""

import base64
import http.client
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import (FakeCollector, make_session, post_body_late,  # noqa: E402
                     run_module)

from telemetrist import bridge as B, db, lapseer, ports, setups  # noqa: E402

CAR, ACD_CAR, TRACK = "test_car", "packed_car", "test_track"
RANGES = {"FRONT_BIAS": (50, 80, 1), "FUEL": (0, 60, 1),
          "COMPOUND": (0, 2, 1)}


def _install(d: Path) -> tuple[Path, Path]:
    """A fake AC install and documents folder under d."""
    root, docs = d / "ac", d / "docs"
    car = root / "content" / "cars" / CAR
    (car / "data").mkdir(parents=True)
    (car / "data" / "car.ini").write_text("[INFO]\nSCREEN_NAME=Test\n")
    (car / "data" / "final.rto").write_text("13/44|3.385\n13/43|3.308\n")
    (car / "ui").mkdir()
    (car / "ui" / "ui_car.json").write_text(
        '﻿{"name": "Test Car",\t"brand": "X",}', encoding="utf-8")
    packed = root / "content" / "cars" / ACD_CAR
    packed.mkdir(parents=True)
    (packed / "data.acd").write_bytes(b"\x07\x00\x00\x00acd")
    t = root / "content" / "tracks" / TRACK
    for lay, line in (("full", True), ("short", False)):
        (t / "ui" / lay).mkdir(parents=True)
        (t / "ui" / lay / "ui_track.json").write_text(
            json.dumps({"name": f"Test {lay}"}))
        if line:
            (t / lay / "ai").mkdir(parents=True)
            (t / lay / "ai" / "fast_lane.ai").write_bytes(b"LINE")
    (docs / "setups" / CAR / TRACK).mkdir(parents=True)
    return root, docs


def _server(d: Path):
    root, docs = _install(d)
    os.environ["TELEMETRIST_AC_ROOT"] = str(root)
    path = d / "t.db"
    conn = db.connect(path)
    for name, (lo, hi, step) in RANGES.items():
        conn.execute(
            "INSERT INTO setup_ranges (car, name, label, min_value,"
            " max_value, step, display_multiplier, units, read_only,"
            " updated_at) VALUES (?,?,?,?,?,?,1,'',0,0)",
            (CAR, name, name.title(), lo, hi, step))
    conn.commit()
    conn.close()
    srv = lapseer.LapseerServer(path, docs, d / "ranges", port=0,
                              version="9.9.9")
    srv.start()
    return srv, docs


def _req(port, method, path, body=None, host=None, ctype=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers["Content-Type"] = ctype or "application/json"
        headers["Content-Length"] = str(len(data))
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    raw = r.read()
    hdr = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = raw
    return r.status, payload, hdr


def _with_server(fn):
    before = os.environ.get("TELEMETRIST_AC_ROOT")
    try:
        with tempfile.TemporaryDirectory() as d:
            srv, docs = _server(Path(d))
            try:
                return fn(srv, docs)
            finally:
                srv.stop()
    finally:
        if before is None:
            os.environ.pop("TELEMETRIST_AC_ROOT", None)
        else:
            os.environ["TELEMETRIST_AC_ROOT"] = before


def _files(docs):
    return sorted(p.name for p in (docs / "setups").rglob("*") if p.is_file())


# --- what it serves ---------------------------------------------------------

def test_hello_names_the_api_and_the_server_process():
    def t(srv, docs):
        code, h, hdr = _req(srv.port, "GET", "/lapseer/v1/hello")
        assert code == 200 and h["api"] == {"1": 1}, h
        assert h["acFound"] is True and h["telemetrist"] == "9.9.9", h
        assert h["server"]["pid"] == os.getpid(), h
        assert "save" in h["features"] and "setup" in h["features"], h
        assert hdr["content-security-policy"] == lapseer.CSP, hdr
    _with_server(t)


def test_the_port_check_recognizes_the_lap_sim_port_as_telemetrist():
    def t(srv, docs):
        h = ports.holder(srv.port)
        assert h["telemetrist"] is True and h["pid"] == os.getpid(), h
        assert h["orphaned"] is False, h
    _with_server(t)


def test_cars_and_tracks_are_listed_with_display_names_and_lines():
    def t(srv, docs):
        _, cars, _ = _req(srv.port, "GET", "/lapseer/v1/cars")
        by = {c["folder"]: c for c in cars["cars"]}
        assert by[CAR]["name"] == "Test Car" and by[CAR]["hasData"], by
        assert by[ACD_CAR]["name"] == ACD_CAR and by[ACD_CAR]["hasData"], by
        _, tr, _ = _req(srv.port, "GET", "/lapseer/v1/tracks")
        (track,) = tr["tracks"]
        lays = {l["layout"]: l for l in track["layouts"]}
        assert lays["full"]["hasLine"] and not lays["short"]["hasLine"], lays
        assert lays["full"]["name"] == "Test full", lays
    _with_server(t)


def test_a_cars_files_come_from_its_data_folder_or_its_acd():
    def t(srv, docs):
        code, c, _ = _req(srv.port, "GET", f"/lapseer/v1/car/{CAR}")
        assert code == 200 and c["from"] == "install", c
        assert base64.b64decode(c["files"]["final.rto"]).startswith(b"13/44")
        code, c, _ = _req(srv.port, "GET", f"/lapseer/v1/car/{ACD_CAR}")
        assert list(c["files"]) == ["data.acd"], c
        assert base64.b64decode(c["files"]["data.acd"])[:4] == b"\x07\0\0\0"
    _with_server(t)


def test_the_racing_line_or_a_sentence_saying_what_is_missing():
    def t(srv, docs):
        code, l, _ = _req(srv.port, "GET", f"/lapseer/v1/line/{TRACK}/full")
        assert code == 200 and base64.b64decode(l["line"]) == b"LINE", l
        code, l, _ = _req(srv.port, "GET", f"/lapseer/v1/line/{TRACK}/short")
        assert code == 404 and "fast_lane.ai" in l["error"], l
        code, l, _ = _req(srv.port, "GET", f"/lapseer/v1/line/{TRACK}/nope")
        assert code == 404 and "layout" in l["error"], l
    _with_server(t)


def test_ranges_and_saved_setups_newest_first():
    def t(srv, docs):
        code, r, _ = _req(srv.port, "GET", f"/lapseer/v1/ranges/{CAR}")
        names = {x["name"] for x in r["ranges"]}
        assert code == 200 and names == set(RANGES), r
        code, r, _ = _req(srv.port, "GET", f"/lapseer/v1/ranges/{ACD_CAR}")
        assert code == 404, r
        d = docs / "setups" / CAR / TRACK
        for i, n in enumerate(("old", "new")):
            (d / f"{n}.ini").write_text("[FUEL]\nVALUE=10\n")
            os.utime(d / f"{n}.ini", (time.time() + i, time.time() + i))
        _, s, _ = _req(srv.port, "GET", f"/lapseer/v1/setups/{CAR}/{TRACK}")
        assert s["setups"] == ["new", "old"], s
    _with_server(t)


def test_a_saved_setup_is_read_back_whole_by_its_listed_name():
    def t(srv, docs):
        d = docs / "setups" / CAR / TRACK
        text = "[FRONT_BIAS]\r\nVALUE=62\r\n\r\n[TYRES]\r\nVALUE=1\r\n"
        (d / "My Race v2.ini").write_bytes(text.encode())
        code, r, _ = _req(srv.port, "GET",
                          f"/lapseer/v1/setup/{CAR}/{TRACK}/My%20Race%20v2")
        assert code == 200 and r == {"name": "My Race v2", "text": text}, r
        # Only by the name as listed: no other spelling, no extension, no
        # setup of another car or track.
        for name in ("my%20race%20v2", "My%20Race%20v2.ini", "missing"):
            code, r, _ = _req(srv.port, "GET",
                              f"/lapseer/v1/setup/{CAR}/{TRACK}/{name}")
            assert code == 404 and r["error"].endswith("."), (name, r)
            assert "missing" not in r["error"].lower(), r
        code, r, _ = _req(srv.port, "GET", f"/lapseer/v1/setup/{ACD_CAR}/"
                          f"{TRACK}/My%20Race%20v2")
        assert code == 404, r
        (d / "huge.ini").write_bytes(b"[FUEL]\nVALUE=1\n" +
                                     b";" * (lapseer.MAX_SETUP_BYTES + 1))
        code, r, _ = _req(srv.port, "GET",
                          f"/lapseer/v1/setup/{CAR}/{TRACK}/huge")
        assert code == 413, r
    _with_server(t)


def test_a_save_is_written_through_the_setup_checks():
    def t(srv, docs):
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "sim_v1", "base": None,
            "values": {"FRONT_BIAS": 99, "FUEL": 20, "TYRES": 1}})
        assert code == 201, r
        assert r["clamped"]["FRONT_BIAS"]["written"] == 80, r
        text = (docs / "setups" / CAR / TRACK / "sim_v1.ini").read_text()
        assert "[TYRES]\nVALUE=1" in text and "[COMPOUND]" not in text, text
    _with_server(t)


def test_a_save_of_a_number_json_cannot_carry_is_refused():
    def t(srv, docs):
        for bad in (b"Infinity", b"-Infinity", b"NaN"):
            body = (b'{"car": "%s", "track": "%s", "name": "x", "values": '
                    b'{"FRONT_BIAS": 60, "FUEL": %s, "COMPOUND": 0}}'
                    % (CAR.encode(), TRACK.encode(), bad))
            code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", body)
            assert code == 400, (bad, code, r)
        assert _files(docs) == [], _files(docs)
    _with_server(t)


def test_another_tracks_folder_is_neither_listed_nor_written_to():
    def t(srv, docs):
        # No folder of the track's own; another track's name starts with it.
        (docs / "setups" / CAR / TRACK).rmdir()
        other = docs / "setups" / CAR / f"{TRACK}_1966"
        other.mkdir()
        (other / "mine.ini").write_text("[FUEL]\nVALUE=10\n")
        _, s, _ = _req(srv.port, "GET", f"/lapseer/v1/setups/{CAR}/{TRACK}")
        assert s["setups"] == [], s
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "mine",
            "values": {"FRONT_BIAS": 60, "FUEL": 20, "TYRES": 1}})
        assert code == 201, r
        assert (docs / "setups" / CAR / TRACK / "mine.ini").is_file(), r
        assert sorted(p.name for p in other.iterdir()) == ["mine.ini"]
        assert (other / "mine.ini").read_text() == "[FUEL]\nVALUE=10\n"
    _with_server(t)


def test_a_save_without_a_base_must_cover_every_setting():
    def t(srv, docs):
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "partial",
            "values": {"FRONT_BIAS": 60}})
        assert code == 422 and "FUEL" in r["error"], r
        assert _files(docs) == [], _files(docs)
    _with_server(t)


def test_a_save_on_a_base_keeps_the_bases_other_settings():
    def t(srv, docs):
        d = docs / "setups" / CAR / TRACK
        (d / "base.ini").write_text(
            "[FRONT_BIAS]\nVALUE=60\n[FUEL]\nVALUE=30\n[TYRES]\nVALUE=2\n")
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "on_base", "base": "base",
            "values": {"FRONT_BIAS": 65}})
        assert code == 201, r
        got = setups.read_setup(docs.parent / "docs", CAR, TRACK, "on_base")
        assert got["FUEL"] == 30 and got["FRONT_BIAS"] == 65, got
    _with_server(t)


# --- what it refuses ----------------------------------------------------------

def test_a_name_that_exists_is_refused_whatever_its_case():
    def t(srv, docs):
        d = docs / "setups" / CAR / TRACK
        (d / "Mine.ini").write_text("[FUEL]\nVALUE=10\n")
        before = (d / "Mine.ini").read_bytes()
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "mine",
            "values": {"FRONT_BIAS": 60, "FUEL": 1, "COMPOUND": 0}})
        assert code == 409, r
        assert (d / "Mine.ini").read_bytes() == before
        assert _files(docs) == ["Mine.ini"], _files(docs)
    _with_server(t)


def test_only_its_own_paths_are_answered():
    def t(srv, docs):
        for path in ("/status", "/dash", "/", "/lapseerx", "/lapseer/v2/hello",
                     "/lapseer/v1/", "/lapseer/v1/hello/x"):
            code, _, hdr = _req(srv.port, "GET", path)
            assert code == 404, (path, code)
            assert hdr["content-security-policy"] == lapseer.CSP, path
            assert "access-control-allow-origin" not in hdr, path
    _with_server(t)


def test_the_bridge_answers_no_lapseer_path():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.db"
        conn = db.connect(path)
        make_session(conn)
        br = B.Bridge(path, FakeCollector(running=True), 0)
        br.start()
        try:
            code, _, _ = _req(br.port, "GET", "/lapseer/")
            code2, _, _ = _req(br.port, "GET", "/lapseer/v1/hello")
        finally:
            br.stop()
            conn.close()
    assert code == 404 and code2 == 404, (code, code2)


def test_a_foreign_host_is_refused():
    def t(srv, docs):
        for host in ("evil.example", f"evil.example:{srv.port}",
                     "127.0.0.1", f"127.0.0.1:{srv.port + 1}"):
            code, _, hdr = _req(srv.port, "GET", "/lapseer/v1/hello",
                                host=host)
            assert code == 403, host
            assert hdr["content-security-policy"] == lapseer.CSP
        code, _, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "x",
            "values": {"FRONT_BIAS": 60, "FUEL": 1, "COMPOUND": 0}},
            host="evil.example")
        assert code == 403 and _files(docs) == [], _files(docs)
    _with_server(t)


def test_a_post_that_is_not_json_is_refused():
    def t(srv, docs):
        body = json.dumps({"car": CAR, "track": TRACK, "name": "x",
                           "values": {"FRONT_BIAS": 60, "FUEL": 1,
                                      "COMPOUND": 0}}).encode()
        for ctype in ("text/plain", "application/x-www-form-urlencoded",
                      "multipart/form-data"):
            code, _, _ = _req(srv.port, "POST", "/lapseer/v1/setup", body,
                              ctype=ctype)
            assert code == 415, ctype
        assert _files(docs) == [], _files(docs)
        code, _, hdr = _req(srv.port, "OPTIONS", "/lapseer/v1/setup")
        assert "access-control-allow-origin" not in hdr
    _with_server(t)


def test_a_refusal_waits_for_the_body_so_the_page_can_read_it():
    def t(srv, docs):
        js = {"Content-Type": "application/json"}
        for path, headers, want in (
                ("/lapseer/v1/setup", {"Content-Type": "text/plain"}, 415),
                ("/lapseer/v1/setup", {**js, "Host": "evil.example"}, 403),
                ("/lapseer/v1/nothing", js, 404)):
            got = post_body_late(srv.port, path, headers)
            assert got == want, (path, headers, got)
    _with_server(t)


def test_names_that_could_walk_out_of_the_content_folders_are_refused():
    def t(srv, docs):
        outside = Path(os.environ["TELEMETRIST_AC_ROOT"]) / "secret"
        outside.mkdir()
        (outside / "data.acd").write_bytes(b"secret")
        for name in ("..", "%2e%2e", "..%2fsecret", "%2e%2e%2fsecret",
                     "x%5c..%5csecret", "C:%5cWindows", "test_car%2f..",
                     "%00", ".hidden", "test_car%20"):
            for route in (f"/lapseer/v1/car/{name}",
                          f"/lapseer/v1/line/{name}",
                          f"/lapseer/v1/line/{TRACK}/{name}",
                          f"/lapseer/v1/ranges/{name}",
                          f"/lapseer/v1/setups/{name}/{TRACK}",
                          f"/lapseer/v1/setup/{name}/{TRACK}/x",
                          f"/lapseer/v1/setup/{CAR}/{name}/x",
                          f"/lapseer/v1/setup/{CAR}/{TRACK}/{name}"):
                code, body, _ = _req(srv.port, "GET", route)
                assert code == 404, (route, code, body)
                assert b"secret" not in json.dumps(body).encode(), route
        for car, track, name in (("..", TRACK, "x"), (CAR, "..", "x"),
                                 (CAR, TRACK, "../x"), (CAR, TRACK, "a\\b"),
                                 (CAR, f"{TRACK}/..", "x")):
            code, _, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
                "car": car, "track": track, "name": name,
                "values": {"FRONT_BIAS": 60, "FUEL": 1, "COMPOUND": 0}})
            assert code in (400, 404), (car, track, name, code)
        assert _files(docs) == [], _files(docs)
    _with_server(t)


def test_the_page_is_a_plain_note_until_it_is_installed():
    def t(srv, docs):
        code, page, hdr = _req(srv.port, "GET", "/lapseer/")
        assert code == 200 and b"not installed" in page, page
        assert hdr["cache-control"] == "no-cache", hdr
        assert hdr["content-security-policy"] == lapseer.CSP
    _with_server(t)


def test_the_pages_own_body_saves_on_a_base_setup():
    """What the page sends, from LapSeer's fileValues: gears in the
    files' numbering, the final drive and gear set as list indexes, bias,
    wing and fuel -- the Volvo at Daytona's run, on a base setup."""
    def t(srv, docs):
        conn = db.connect(srv._db_path)
        for name, lo, hi in (("INTERNAL_GEAR_7", 0, 13),
                             ("FINAL_RATIO", 0, 11), ("GEARSET", 0, 3),
                             ("WING_1", 0, 10)):
            conn.execute(
                "INSERT INTO setup_ranges (car, name, label, min_value,"
                " max_value, step, display_multiplier, units, read_only,"
                " updated_at) VALUES (?,?,?,?,?,1,1,'',0,0)",
                (CAR, name, name, lo, hi))
        conn.commit()
        conn.close()
        d = docs / "setups" / CAR / TRACK
        (d / "v8.ini").write_text("".join(
            f"[{k}]\nVALUE={v}\n" for k, v in (
                ("FRONT_BIAS", 77), ("FUEL", 23), ("TYRES", 1),
                ("INTERNAL_GEAR_7", 13), ("FINAL_RATIO", 10),
                ("ARB_FRONT", 32600))))
        code, r, _ = _req(srv.port, "POST", "/lapseer/v1/setup", {
            "car": CAR, "track": TRACK, "name": "lapseer_daytona",
            "base": "v8", "values": {"INTERNAL_GEAR_7": 12,
                                     "FINAL_RATIO": 11, "FRONT_BIAS": 78,
                                     "FUEL": 34, "GEARSET": 2,
                                     "WING_1": 4}})
        assert code == 201, r
        assert r["clamped"] == {} and r["unknown_sections"] == [], r
        got = setups.read_setup(docs, CAR, TRACK, "lapseer_daytona")
        assert got["INTERNAL_GEAR_7"] == 12 and got["FINAL_RATIO"] == 11, got
        assert got["FRONT_BIAS"] == 78 and got["FUEL"] == 34, got
        assert got["GEARSET"] == 2 and got["WING_1"] == 4, got
        # The base's settings the page did not set are kept, untouched.
        assert got["ARB_FRONT"] == 32600 and got["TYRES"] == 1, got
    _with_server(t)


def test_write_setup_files_the_tyre_setting_under_the_files_name():
    # The game's ranges call it COMPOUND, a setup.ini's TYRES; either
    # spelling is checked against either.
    file_ranges = {"TYRES": (0, 2, 1)}
    for asked, ranges in (("COMPOUND", RANGES), ("TYRES", RANGES),
                          ("COMPOUND", file_ranges), ("TYRES", file_ranges)):
        with tempfile.TemporaryDirectory() as d:
            docs = Path(d)
            (docs / "setups" / CAR / TRACK).mkdir(parents=True)
            r = setups.write_setup(docs, docs / "ranges", CAR, TRACK, "t",
                                   {asked: 2}, game_ranges=ranges)
            text = (docs / "setups" / CAR / TRACK / "t.ini").read_text()
        assert r["written"] == {"TYRES": 2}, (asked, ranges, r)
        assert "[TYRES]\nVALUE=2" in text and "[COMPOUND]" not in text, text


def test_both_spellings_of_the_tyre_setting_are_refused():
    with tempfile.TemporaryDirectory() as d:
        docs = Path(d)
        (docs / "setups" / CAR / TRACK).mkdir(parents=True)
        try:
            setups.write_setup(docs, docs / "ranges", CAR, TRACK, "t",
                               {"COMPOUND": 2, "TYRES": 1},
                               game_ranges=RANGES)
        except ValueError as e:
            assert "one setting" in str(e), e
        else:
            raise AssertionError("both spellings were accepted")
        assert _files(docs) == [], _files(docs)


def test_a_live_compound_identifies_the_file_with_that_tyre():
    with tempfile.TemporaryDirectory() as d:
        docs = Path(d)
        folder = docs / "setups" / CAR / TRACK
        folder.mkdir(parents=True)
        for name, tyre in (("soft", 0), ("hard", 2)):
            (folder / f"{name}.ini").write_text(
                f"[FUEL]\nVALUE=30\n[TYRES]\nVALUE={tyre}\n")
        r = setups.identify_setup(docs, CAR, TRACK,
                                  {"FUEL": 30, "COMPOUND": 2})
    assert r["match"] == "hard", r


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
