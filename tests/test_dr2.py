"""DiRT Rally 2.0's UDP telemetry: the packet layout, reading it as Frames,
and a stage stored as a lap.

The packets are built in memory from the published layout, and read from a
recording of the game: a 7.84 km stage driven start to finish in 6:18.928 as
the game timed it, then a second run of it paused once and restarted.
"""

import json
import math
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import run_module  # noqa: E402

from telemetrist.sims import dr2, recording  # noqa: E402

LENGTH = 4120.0


def _packet(**fields) -> bytes:
    """A 264-byte packet: named fields by their dr2 index constant."""
    values = [0.0] * dr2.FLOATS
    values[dr2.TRACK_LENGTH] = LENGTH
    for name, value in fields.items():
        index = getattr(dr2, name.upper())
        if isinstance(index, tuple):
            for i, v in zip(index, value):
                values[i] = v
        else:
            values[index] = value
    return struct.pack(f"<{dr2.FLOATS}f", *values)


class _Clock:
    """Pages with a hand-moved clock, as a recording's replay has."""

    def __init__(self):
        self.t = 0.0
        self.data = b""
        self.count = 0

    def send(self, packet: bytes) -> None:
        self.data, self.count = packet, self.count + 1

    def raw(self):
        return {"udp": self.data, "count": self.count.to_bytes(8, "little")}

    def now(self):
        return self.t

    def wait(self, s):
        self.t += s

    def close(self):
        pass


def test_the_packet_is_read_at_the_published_offsets():
    """Byte offsets from cm-telemetry's dirt/rally2.rs, as float indexes."""
    assert (dr2.SIZE, dr2.SPEED * 4, dr2.THROTTLE * 4, dr2.GEAR * 4,
            dr2.RPM * 4, dr2.TRACK_LENGTH * 4, dr2.LAST_LAP_TIME * 4) == (
        264, 28, 116, 132, 148, 244, 248)
    assert [i * 4 for i in dr2.SUSP_POS] == [68, 72, 76, 80]
    assert [i * 4 for i in dr2.BRAKE_TEMP] == [204, 208, 212, 216]
    # A 64-float packet, from extradata below 3, reads its missing tail as
    # unknown rather than zero.
    short = dr2.decode({"udp": _packet()[:dr2.MIN_SIZE]})
    assert short[64:] == (None, None), short[60:]
    assert short[dr2.TRACK_LENGTH] == LENGTH


def test_the_wheels_are_put_in_front_left_first_order():
    """The packet runs rear-left, rear-right, front-left, front-right."""
    pages = _Clock()
    pages.send(_packet(lap_time=10.0, speed=20.0, time=1.0,
                       wheel_speed=(21.0, 22.0, 30.0, 20.0)))
    f = dr2.Reader(pages).read()
    # fl spinning half again faster than the car, rr rolling with it.
    assert [round(s, 2) for s in f.slip] == [0.5, 0.0, 0.05, 0.1], f.slip


def test_units_and_gears_come_out_as_the_rest_of_the_server_reads_them():
    pages = _Clock()
    pages.send(_packet(time=1.0, lap_time=5.0, speed=25.0, rpm=650.0,
                       gear=10.0, lap_distance=LENGTH / 4))
    f = dr2.Reader(pages).read()
    assert f.speed_kmh == 90.0 and f.rpm == 6500, (f.speed_kmh, f.rpm)
    assert f.gear == -1, "DiRT's reverse is 10"
    assert f.norm_pos == 0.25 and f.lap_time_ms == 5000
    # A car facing along +x has a forward vector with no z at all.
    pages.send(_packet(time=1.1, lap_time=5.1, pitch_x=1.0, pitch_z=0.0))
    assert dr2.Reader(pages).read().heading == -math.pi / 2
    # No tyre channel is a measurement, and the weather is unknown.
    assert dr2.TYRES is False and f.air_temp is None


def test_off_pause_and_live_come_from_when_packets_arrive():
    pages = _Clock()
    r = dr2.Reader(pages)
    assert r.read().status == "off", "no packet yet"
    pages.send(_packet(time=1.0, lap_time=0.0))
    assert r.read().status == "pause", "on the line before the start"
    pages.send(_packet(time=2.0, lap_time=1.0))
    assert r.read().status == "live"
    # Packets still arriving, the game's clock stopped: paused.
    pages.t += 1.0
    pages.send(_packet(time=2.0, lap_time=1.0))
    assert r.read().status == "pause"
    # Nothing at all for longer than a loading screen: off.
    pages.t += dr2.OFF_AFTER_S + 1
    assert r.read().status == "off"


def test_a_finish_counts_a_stage_with_its_time_and_the_roll_out_is_not_sampled():
    pages = _Clock()
    r = dr2.Reader(pages)
    pages.send(_packet(time=1.0, lap_time=100.0, lap=0.0,
                       lap_distance=LENGTH - 5))
    assert r.read().completed_laps == 0
    pages.t += 0.1
    pages.send(_packet(time=1.1, lap_time=100.2, lap=1.0,
                       last_lap_time=100.15, lap_distance=LENGTH + 2))
    f = r.read()
    # Live on the read that finishes, so the collector stores the stage;
    # paused after it, so the roll-out is not sampled into the next.
    assert (f.completed_laps, f.last_lap_ms, f.status) == (1, 100150,
                                                           "live"), f
    pages.t += 0.1
    pages.send(_packet(time=1.2, lap_time=100.2, lap=1.0,
                       last_lap_time=100.15, lap_distance=LENGTH + 4))
    assert r.read().status == "pause"
    # Were LAST_LAP_TIME 0, the stage clock would have to stand in -- the
    # one from the packet before, as the game puts it back to 0 on the
    # finishing packet itself.
    r2 = dr2.Reader(_Clock())
    p2 = r2._pages
    p2.send(_packet(time=1.0, lap_time=88.0, lap=0.0))
    r2.read()
    p2.send(_packet(time=1.1, lap_time=0.0, lap=1.0))
    assert r2.read().last_lap_ms == 88000


def _replay(packets, gap=1 / 60) -> list[dict]:
    """Store a sequence of packets as a recording, replay it into a
    database, and return its laps."""
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        rec, out = Path(d) / "stage.simrec", Path(d) / "out.db"
        w = recording.Writer(rec, {"sim": "dr2", "pages": {"udp": dr2.SIZE,
                                                           "count": 8}})
        for i, packet in enumerate(packets):
            w.write(i * gap, {"udp": packet,
                              "count": (i + 1).to_bytes(8, "little")})
        w.close()
        recording.replay_into(rec, out, timeout=60)
        conn = db.connect(out)
        session = dict(conn.execute("SELECT * FROM sessions").fetchone())
        laps = [dict(r) for r in conn.execute(
            "SELECT * FROM laps ORDER BY id")]
        conn.close()
    return session, laps


def _run(seconds, start_t=0.0, finish=True, hz=60):
    """A stage driven at a steady speed: the line, the run, the finish."""
    out = [_packet(time=start_t, lap_time=0.0)] * 30      # the countdown
    n = int(seconds * hz)
    for i in range(1, n + 1):
        out.append(_packet(time=start_t + i / hz, lap_time=i / hz,
                           speed=LENGTH / seconds,
                           lap_distance=LENGTH * i / n))
    if finish:
        # As the game sends it: the clock back at 0 from the finishing
        # packet on, the time in LAST_LAP_TIME, then a packet of zeros.
        out += [_packet(time=start_t + seconds + k / hz,
                        lap_time=0.0, lap=1.0, last_lap_time=seconds,
                        lap_distance=LENGTH + k)
                for k in range(1, 30)]
        out.append(struct.pack(f"<{dr2.FLOATS}f", *[0.0] * dr2.FLOATS))
    return out


def test_a_finished_stage_is_stored_as_a_timed_lap_of_that_stage():
    session, laps = _replay(_run(20.0))
    assert (session["sim"], session["track"]) == ("dr2", "stage 4120 m")
    assert session["track_length_m"] == LENGTH
    done = [l for l in laps if l["complete"]]
    assert [(l["lap_time_ms"], l["out_lap"]) for l in done] == [(20000, 0)]


def test_a_restart_keeps_the_abandoned_run_unfinished():
    """Back to the start partway down a stage: that run is kept, unfinished,
    and the next run is the timed one -- wherever the restart came, near
    the start and near the finish included, where the jump back looks like
    nothing or like a line crossing."""
    for driven in (60, 600, 1140):      # 5%, half and 95% of the stage
        packets = (_run(20.0, finish=False)[:30 + driven]
                   + _run(20.0, start_t=50.0))
        _, laps = _replay(packets)
        assert [(l["complete"], l["lap_time_ms"] if l["complete"] else None,
                 l["complete"] or l["lap_time_ms"] < 20000)
                for l in laps] == [(0, None, True), (1, 20000, 1)], \
            (driven, laps)


REAL = (Path(__file__).resolve().parent / "recordings"
        / "dr2_stage_7840.simrec")


class _Ticks:
    """A recording read packet by packet at its own times."""

    def __init__(self):
        self.t, self.r = 0.0, {}

    def raw(self):
        return self.r

    def now(self):
        return self.t

    def close(self):
        pass


def test_the_games_start_finish_pause_and_restart_read_as_they_happened():
    pages = _Ticks()
    reader = dr2.Reader(pages)
    changes = []
    _, ticks = recording.read(REAL)
    for t, raw in ticks:
        pages.t, pages.r = t, raw
        f = reader.read()
        state = (f.status, f.completed_laps)
        if not changes or changes[-1][1:] != state:
            changes.append((round(t), *state))
    pages.t += dr2.OFF_AFTER_S + 1
    assert reader.read().status == "off"
    assert changes == [
        (2, "pause", 0),     # on the line, the countdown
        (22, "live", 0),     # the start
        (401, "live", 1),    # the finish, read live so it is stored
        (401, "pause", 1),   # the roll-out past it
        (409, "off", 1),     # out of the stage: a packet of zeros
        (478, "pause", 1),   # back on the line for a second run
        (485, "live", 1),
        (511, "pause", 1),   # paused 25 s in, for two seconds
        (513, "live", 1),
        (518, "pause", 1),   # the pause menu
        (521, "off", 1),     # the restart, 10% down the stage
        (521, "pause", 1),   # back on the line
    ], changes


def test_a_stage_driven_in_the_game_replays_to_the_time_it_showed():
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "real.db"
        recording.replay_into(REAL, out, timeout=600)
        conn = db.connect(out)
        sessions = [dict(r) for r in conn.execute("SELECT * FROM sessions")]
        laps = [dict(r) for r in conn.execute("SELECT * FROM laps")]
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM samples ORDER BY lap_id, t_ms")]
        conn.close()
    # One session per run; the second run ends in a restart 10% down the
    # stage, kept unfinished.
    assert [(s["sim"], s["track"]) for s in sessions] == \
        [("dr2", "stage 7840 m")] * 2, sessions
    assert abs(sessions[0]["track_length_m"] - 7840.18) < 0.01
    # The game's time, and nothing from the roll-out past the finish.
    assert [(l["session_id"], l["complete"]) for l in laps] \
        == [(sessions[0]["id"], 1), (sessions[1]["id"], 0)], laps
    assert (laps[0]["lap_time_ms"], laps[0]["out_lap"]) == (378928, 0), laps
    ranges = {"norm_pos": (0, 1), "speed_kmh": (0, 200), "gas": (0, 1),
              "brake": (0, 1), "steer": (-1, 1), "acc_lat": (-3, 3),
              "rpm": (500, 10500), "gear": (-1, 6)}
    for col, (lo, hi) in ranges.items():
        values = [r[col] for r in rows]
        assert lo <= min(values) and max(values) <= hi, (col, min(values),
                                                         max(values))
    _axes_match_ac(rows)


def _axes_match_ac(rows):
    """AC's signs, which analysis and the maps assume: heading is the
    direction of travel as atan2(-dx, dz) of the positions, lateral g
    opposes the way the path turns, roll goes with lateral g and pitch with
    longitudinal g. Against the path rather than the steering, as AMS2's
    check is: on gravel the driver countersteers through every slide."""
    def wrap(a):
        return (a + math.pi) % (2 * math.pi) - math.pi
    off, opposed = [], []
    for a, b in zip(rows, rows[1:]):
        dx, dz = b["pos_x"] - a["pos_x"], b["pos_z"] - a["pos_z"]
        dt = (b["t_ms"] - a["t_ms"]) / 1000
        if b["lap_id"] != a["lap_id"] or not 0 < dt <= 0.1 \
                or math.hypot(dx, dz) < 0.5:
            continue
        # The body's heading against the path: the median is the slip angle
        # of a rally car, a few degrees.
        off.append(abs(wrap(math.atan2(-dx, dz) - b["heading"])))
        rate = wrap(b["heading"] - a["heading"]) / dt
        if b["speed_kmh"] > 30 and abs(rate) > 0.3 and abs(b["acc_lat"]) > 0.3:
            opposed.append(b["acc_lat"] * rate < 0)
    off.sort()
    assert off[len(off) // 2] < 0.1, off[len(off) // 2]
    assert sum(opposed) > 0.9 * len(opposed), sum(opposed) / len(opposed)

    def cov(x, y):
        mx, my = sum(x) / len(x), sum(y) / len(y)
        return sum((a - mx) * (b - my) for a, b in zip(x, y))
    assert cov([r["roll"] for r in rows], [r["acc_lat"] for r in rows]) > 0
    assert cov([r["pitch"] for r in rows], [r["acc_lon"] for r in rows]) > 0


def test_single_reads_keep_what_earlier_ones_saw():
    """live_snapshot and the pit wall read one frame at a time. Whether the
    game is paused, and the last stage's time, need the reads before."""
    pages = _Clock()
    saved = dr2._listener, dr2._snapshot
    dr2._listener, dr2._snapshot = pages, None
    try:
        pages.send(_packet(time=1.0, lap_time=88.0, lap=0.0))
        dr2.snapshot().read()
        pages.send(_packet(time=1.1, lap_time=0.0, lap=1.0,
                           last_lap_time=88.0))
        assert dr2.snapshot().read().last_lap_ms == 88000
        pages.send(_packet(time=2.0, lap_time=5.0, lap=0.0))
        dr2.snapshot().read()
        time.sleep(dr2.PAUSED_AFTER_S + 0.1)    # the game's clock stands
        assert dr2.snapshot().read().status == "pause"
    finally:
        dr2._listener, dr2._snapshot = saved


_STANDBY_PROBE = """
import json
from telemetrist import server
from telemetrist.sims import dr2
print(json.dumps({"game": server._game_now(),
                  "bound": dr2._listener is not None}))
"""


def test_an_instance_that_is_not_recording_leaves_the_port_alone():
    """The game sends to one port, and only one program can hold it: a
    snapshot in another chat's server must not take it from the
    recorder."""
    got = _probe(_STANDBY_PROBE, TELEMETRIST_SIM="dr2",
                 TELEMETRIST_NO_AUTOSTART="1")
    assert got["game"]["status"] == "not running", got
    assert "recording" in got["game"]["why"], got
    assert got["bound"] is False, got


def test_the_listener_takes_the_games_packets_off_the_port():
    try:
        listener = dr2.Listener(port=0)
    except RuntimeError as e:      # no loopback in this sandbox
        print(f"  skipped: {e}")
        return
    try:
        port = listener._sock.getsockname()[1]
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out.sendto(_packet(speed=12.5), ("127.0.0.1", port))
        out.sendto(b"too short", ("127.0.0.1", port))
        out.close()
        deadline = time.monotonic() + 5
        while (dr2._count(listener.raw()) == 0
               and time.monotonic() < deadline):
            time.sleep(0.01)
        raw = listener.raw()
        assert dr2._count(raw) == 1, "a short packet is not a packet"
        assert dr2.decode(raw)[dr2.SPEED] == 12.5
    finally:
        listener.close()



_NO_TYRES_PROBE = """
import json
from telemetrist import db, server
from telemetrist.db import SAMPLE_COLUMNS

conn = server._conn
sid = db.create_session(conn, car="", track="stage 4120 m", track_config="",
                        tyre_compound="", air_temp=None, road_temp=None,
                        sim="dr2")
server._active_session = lambda explicit=None: sid

def lap(n, speed):
    rows = []
    for i in range(40):
        row = dict.fromkeys(SAMPLE_COLUMNS[1:], 0.0)
        row.update(t_ms=i * 2500, norm_pos=i / 40, speed_kmh=speed + i % 3,
                   gas=1.0, pos_x=i * 100.0)
        rows.append(tuple(row[c] for c in SAMPLE_COLUMNS[1:]))
    return db.store_lap(conn, sid, n, 100000 + n * 300, True, rows)

ids = [lap(n, 100.0 + n) for n in range(1, 9)]
print(json.dumps({
    "lap_summary": json.loads(server.lap_summary(ids[-1])),
    "stint_wear": json.loads(server.stint_wear(sid)),
    "compare_runs": json.loads(server.compare_runs(ids[:4], ids[4:])),
    "lap_trace": json.loads(server.lap_trace(
        ids[-1], channels=["speed_kmh", "press_fl", "core_rr", "ride_f"])),
}))
"""

def _probe(source: str, **env) -> dict:
    """Run `source` against a server of its own and return what it prints."""
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, TELEMETRIST_DATA=d,
                   TELEMETRIST_BRIDGE_PORT="0",
                   PYTHONPATH=os.pathsep.join(
                       [str(Path(__file__).resolve().parent.parent),
                        os.environ.get("PYTHONPATH", "")]), **env)
        proc = subprocess.run([sys.executable, "-c", source], env=env,
                              capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# Where a tool puts tyre readings, at any depth of its answer.
_TYRE_KEYS = {"tyres", "pressure_target", "pressure_vs_ideal"}


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


def test_no_tool_reports_the_zeros_stored_for_tyres_as_readings():
    """The packet has no tyre or ride-height data and its laps store zeros
    in their place; a zero there is not a cold tyre, so no answer may carry
    one."""
    got = _probe(_NO_TYRES_PROBE)
    for tool, out in got.items():
        assert "error" not in out and out, (tool, out)
        leaked = _TYRE_KEYS & set(_keys(out))
        assert not leaked, (tool, leaked)
    rows = got["lap_trace"]["rows"]
    assert rows and all(r["speed_kmh"] for r in rows), rows
    assert {(r["press_fl"], r["core_rr"], r["ride_f"]) for r in rows} \
        == {(None, None, None)}, rows
    metrics = got["compare_runs"]["metrics"]
    assert "baseline" in metrics["lap_time_ms"], metrics
    for key in ("fl_core_temp", "fl_pressure_end"):
        assert metrics[key]["verdict"] == "not measured", metrics[key]


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
