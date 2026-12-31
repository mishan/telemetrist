"""DiRT Rally 2.0, read from its UDP telemetry or a recording of it.

The game sends one packet per frame to 127.0.0.1:20777 when
Documents\\My Games\\DiRT Rally 2.0\\hardwaresettings\\
hardware_settings_config.xml has <udp enabled="true" extradata="3" .../>.
With extradata 3 a packet is 66 little-endian floats, 264 bytes; the layout
is Codemasters' "extradata" format as cm-telemetry's DiRT Rally 2.0 module
reads it. Per-wheel fields come rear-left, rear-right, front-left,
front-right.

What it does not carry: the car, the stage's name, tyre pressures or
temperatures, wear, fuel, weather, opponents. A stage is named by its length
until something better is known, and every tyre channel is stored as zero
with TYRES false so nothing reads it as a measurement.

A stage is a lap here: one timed run from the start to the finish. The
game's own handling of the start, the finish, a restart and a pause is read
from its fields as described below, as a recording of real stages showed it.
"""

import math
import socket
import struct
import threading
import time

from .base import Frame, SessionInfo
from .dr2_names import CARS, STAGES

TITLE = "DiRT Rally 2.0"
CAPABILITIES: dict = {}
# What the packet leaves out that the lap tools otherwise read. Wheels off
# the road are stored as 0 too, which must not read as a clean run.
LACKS = ("tyres", "fuel", "track_limits")
# A road from A to B: a turn past the finish is not the next one.
STAGES_NOT_LAPS = True
# A wheel's slip here is its speed against the car's: 0 rolling, above 0
# spinning, -1 stopped. It says when a wheel locks, not which axle slides in
# a corner, which is what the other games' slip is read for.
SLIP_IS_RATIO = True
CALIBRATION: dict = {"LOCKUP_SLIP": 0.8}
# Nothing in the packet is a tyre pressure, temperature or ride height; the
# samples table needs a number, so those are stored as 0 and this says not
# to read them.
TYRES = False
# A Reader knows only the stages it saw finish, and a tool opens a new one
# each time, so its last and best times come from the stored stages.
TIMES = False
# Most cars are known by their figures (_car), but not all, and the setup is
# the driver's to name (db.set_driving).
NAMES_CAR = False

PORT = 20777
FLOATS = 66
SIZE = FLOATS * 4
# The game's packets before extradata=3 are 64 floats; fields past that are
# then missing, not zero.
MIN_SIZE = 64 * 4
SETTING = ('DiRT Rally 2.0 is not sending telemetry: in Documents\\My Games\\'
           'DiRT Rally 2.0\\hardwaresettings\\hardware_settings_config.xml set '
           '<udp enabled="true" extradata="3" port="20777" .../>, with the '
           'game closed')

# Float indexes, from cm-telemetry's dirt/rally2.rs.
TIME, LAP_TIME, LAP_DISTANCE, TOTAL_DISTANCE = 0, 1, 2, 3
POS_X, POS_Y, POS_Z = 4, 5, 6
SPEED = 7                                  # m/s
VEL_X, VEL_Y, VEL_Z = 8, 9, 10
ROLL_X, ROLL_Y, ROLL_Z = 11, 12, 13        # the car's right vector
PITCH_X, PITCH_Y, PITCH_Z = 14, 15, 16     # the car's forward vector
SUSP_POS = (17, 18, 19, 20)                # RL RR FL FR, mm
SUSP_VEL = (21, 22, 23, 24)
WHEEL_SPEED = (25, 26, 27, 28)             # m/s
THROTTLE, STEER, BRAKE, CLUTCH, GEAR = 29, 30, 31, 32, 33
G_LAT, G_LON = 34, 35
LAP = 36                                   # 0 on a stage, 1 once finished
RPM = 37                                   # engine rate / 10
POSITION = 39
BRAKE_TEMP = (51, 52, 53, 54)              # RL RR FL FR, °C
TOTAL_LAPS, TRACK_LENGTH, LAST_LAP_TIME = 60, 61, 62
MAX_RPM, IDLE_RPM, GEARS = 63, 64, 65      # / 10, / 10

# WHEELS order (fl, fr, rl, rr) from the packet's (rl, rr, fl, fr).
TO_WHEELS = (2, 3, 0, 1)
# DiRT reports reverse as 10.
REVERSE = 10
# No new packet for this long is the game in its menus or closed. Longer
# than a loading screen's stutter, shorter than walking away mid-stage.
OFF_AFTER_S = 5.0
# A packet this long unchanged in game time is the game paused.
PAUSED_AFTER_S = 0.5
# Leaving a stage the game can send a last packet with a stage clock of 1e18
# seconds; no stage runs for a day.
MAX_CLOCK_S = 86400.0


def decode(raw: dict[str, bytes]) -> tuple:
    """The packet's floats, padded with None past what the game sent."""
    data = raw.get("udp") or b""
    n = min(len(data), SIZE) // 4
    values = struct.unpack_from(f"<{n}f", data) if n else ()
    return tuple(values) + (None,) * (FLOATS - n)


def _count(raw: dict[str, bytes]) -> int:
    return int.from_bytes(raw.get("count") or b"\0", "little")


class Listener:
    """The game's packets as they arrive, kept to the latest one.

    One per process: only one socket can hold the port, and both the
    recorder and a live_snapshot read it. Started on first use.
    """

    def __init__(self, port: int = PORT, host: str = "127.0.0.1"):
        self.port = port
        self._lock = threading.Lock()
        self._latest = b""
        self._count = 0
        self._at = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._sock.bind((host, port))
        except OSError as e:
            self._sock.close()
            raise RuntimeError(
                f"cannot listen for {TITLE} on UDP port {port}: {e}. Another "
                f"program (SimHub, a motion rig, another server) may hold "
                f"it") from None
        self._sock.settimeout(0.5)
        self._stopped = threading.Event()
        threading.Thread(target=self._run, daemon=True,
                         name="dr2-udp").start()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                data = self._sock.recv(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) >= MIN_SIZE:
                with self._lock:
                    self._latest = data[:SIZE]
                    self._at = time.monotonic()
                    self._count += 1

    def raw(self) -> dict[str, bytes]:
        """The latest packet, or none once the game has gone quiet: a tool's
        new Reader has no earlier read to tell an old packet by."""
        with self._lock:
            quiet = (self._at is None
                     or time.monotonic() - self._at > OFF_AFTER_S)
            return {"udp": b"" if quiet else self._latest,
                    "count": self._count.to_bytes(8, "little")}

    def close(self) -> None:
        self._stopped.set()
        self._sock.close()


_listener: Listener | None = None
_listener_lock = threading.Lock()


def listener() -> Listener:
    global _listener
    with _listener_lock:
        if _listener is None:
            _listener = Listener()
        return _listener


class Pages:
    """The latest packet, as a Reader reads pages. Closing it leaves the
    shared listener running for the next reader."""

    def __init__(self):
        self._listener = listener()

    def raw(self) -> dict[str, bytes]:
        return self._listener.raw()

    def close(self) -> None:
        pass


def scrub(raw: dict[str, bytes]) -> dict[str, bytes]:
    """Nothing to scrub: the packet names nobody."""
    return raw


def describe(raw: dict[str, bytes]) -> dict:
    p = decode(raw)
    return {"car": _car(p), "track": _stage(p), "track_config": "",
            "game_version": [f"udp {len(raw.get('udp') or b'')} bytes"]}


class Snapshot:
    """One packet as a recording holds it."""

    def __init__(self, raw: dict[str, bytes]):
        self._raw = raw

    def raw(self) -> dict[str, bytes]:
        return self._raw

    def close(self) -> None:
        pass


def pages_from_raw(raw: dict[str, bytes]) -> Snapshot:
    return Snapshot(raw)


# Closer than this, in meters, two stages' lengths are one length: the game
# sends the same figure every time.
SAME_LENGTH_M = 0.05
SAME_RATE = 0.05
# Where the car stood at the start of a stage of this length, for the few
# lengths two stages share. Kept for the process: a tool's Reader is opened
# mid-stage, where the position says nothing.
_start_z: dict[int, float] = {}


def _stage(p: tuple) -> str:
    """The stage's name, or its length where the list has none."""
    length = p[TRACK_LENGTH]
    if not length or length <= 0:
        return ""
    key = round(length)
    if abs(p[LAP_DISTANCE] or 0.0) < 30.0 and p[POS_Z] is not None:
        _start_z[key] = p[POS_Z]
    named = [(name, z) for name, m, z in STAGES
             if abs(m - length) < SAME_LENGTH_M]
    if len(named) > 1 and key in _start_z:
        named = [min(named, key=lambda s: abs(s[1] - _start_z[key]))]
    return " or ".join(name for name, _ in named) or f"stage {key} m"


def _car(p: tuple) -> str:
    """The car with these figures, "A or B" where two share them, or ""."""
    if not p[MAX_RPM] or not p[IDLE_RPM] or not p[GEARS]:
        return ""
    return " or ".join(
        name for name, top, idle, gears in CARS
        if abs(top - p[MAX_RPM]) < SAME_RATE
        and abs(idle - p[IDLE_RPM]) < SAME_RATE and gears == round(p[GEARS]))


def _clock(seconds) -> str:
    if not seconds or seconds <= 0:
        return "-:--:---"
    ms = round(seconds * 1000)
    return f"{ms // 60000}:{ms // 1000 % 60:02d}:{ms % 1000:03d}"


def _ms(seconds) -> int:
    return round(seconds * 1000) if seconds and seconds > 0 else 0


def _gear(g) -> int:
    if g is None:
        return 0
    g = round(g)
    return -1 if g < 0 or g == REVERSE else g


class Reader:
    """DiRT's packets read as Frames.

    Stateful, one per run of the collector: the game has no lap count to
    give, so the Reader counts finished stages itself, and it is the
    Reader that tells a paused game from a closed one, from when packets
    last arrived and whether the game's clock moved.

    - Before the start the stage clock reads 0 and the car is on the line:
      "pause", so the countdown is not sampled.
    - A finish is the LAP field stepping from 0 to 1, with LAST_LAP_TIME
      the stage's time and the stage clock back at 0 on the same packet;
      were LAST_LAP_TIME 0, the clock one packet earlier stands in.
      The read that crosses it is live, so the collector stores the stage;
      from the next until the clock restarts is "pause": the roll-out past
      the finish belongs to no stage.
    - A restart puts the stage clock back without a finish: counted in
      `restarts`, and read "off" once where the clock is seen at 0, so the
      collector keeps the abandoned run as an unfinished lap.
    - Paused, packets keep coming with the game's clock (TIME) frozen.
      Leaving the stage sends one packet of zeros and then nothing.

    All four as a recording of the game showed them (tests/recordings).
    """

    name = "dr2"

    def __init__(self, pages):
        self._pages = pages
        self._finished = 0
        self._lap_field = None
        self._done = False          # past the finish, until the next start
        self._last_count = None
        self._count_at = None
        self._game_time = None
        self._time_at = None
        self._best = 0.0
        self._last = 0.0
        self._clock = 0.0
        self._restarts = 0
        self._tick = -1
        self._lock = threading.Lock()

    def now(self) -> float:
        return getattr(self._pages, "now", time.monotonic)()

    def wait(self, seconds: float) -> None:
        getattr(self._pages, "wait", time.sleep)(seconds)

    def close(self) -> None:
        self._pages.close()

    def _status(self, raw: dict, p: tuple) -> str:
        now = self.now()
        count = _count(raw)
        if count != self._last_count:
            self._last_count, self._count_at = count, now
        # Leaving a stage the game sends one packet of zeros, stage length
        # included, and then nothing.
        if not raw.get("udp") or self._count_at is None \
                or now - self._count_at > OFF_AFTER_S \
                or not p[TRACK_LENGTH] \
                or not 0 <= (p[LAP_TIME] or 0.0) < MAX_CLOCK_S:
            return "off"
        if p[TIME] != self._game_time:
            self._game_time, self._time_at = p[TIME], now
        if self._time_at is not None and now - self._time_at > PAUSED_AFTER_S:
            return "pause"
        return "live"

    def read(self) -> Frame:
        # The snapshot Reader is shared by the pit wall's threads.
        with self._lock:
            return self._read()

    def _read(self) -> Frame:
        raw = self._pages.raw()
        p = decode(raw)
        status = self._status(raw, p)
        clock = p[LAP_TIME] or 0.0
        if not 0 <= clock < MAX_CLOCK_S:
            clock = 0.0

        lap_field = p[LAP]
        # Past the finish before this read: the read that crosses it stays
        # live, as the collector only counts a stage on a live read.
        rolling_out = self._done
        finishing = (self._lap_field is not None and lap_field is not None
                     and lap_field > self._lap_field)
        if finishing:
            self._finished += 1
            self._done = True
            # The stage clock is already back at 0 on the finishing packet,
            # so the fallback is the clock one packet earlier.
            self._last = (p[LAST_LAP_TIME]
                          if p[LAST_LAP_TIME] and p[LAST_LAP_TIME] > 0
                          else self._clock)
            if self._last > 0 and (not self._best or self._last < self._best):
                self._best = self._last
        if lap_field is not None:
            self._lap_field = lap_field
        if self._done and lap_field == 0 and clock > 0:
            self._done = rolling_out = False

        if status == "live" and not finishing and (rolling_out or clock <= 0):
            status = "pause"
        # The clock going back without a finish is a restart, wherever the run
        # ended: near the start the car hardly moves back, and near the finish
        # the jump looks like a line crossing. Back at 0 it reads as leaving
        # the stage, so the run is kept even if no other is started; a clock
        # first seen past 0 is told by the count.
        if clock < self._clock and not finishing and not self._done:
            self._restarts += 1
            if clock <= 0 and status != "off":
                status = "off"
        self._clock = clock
        if not finishing:
            self._tick = _count(raw)

        length = p[TRACK_LENGTH] or 0.0
        dist = p[LAP_DISTANCE] or 0.0
        pos = min(max(dist / length, 0.0), 1.0) if length > 0 else 0.0
        speed = p[SPEED] or 0.0

        def wheels(idx):
            return tuple(p[idx[i]] for i in TO_WHEELS)

        spin = wheels(WHEEL_SPEED)
        slip = tuple(0.0 if w is None else (w - speed) / max(speed, 1.0)
                     for w in spin)
        fx, fz = p[PITCH_X], p[PITCH_Z]
        # DiRT measures heading the other way round from AC, and pitch too;
        # positions, steering and g already have AC's signs. These are the
        # signs the analysis and the maps assume, checked on a recorded
        # stage.
        heading = (math.atan2(-fx, fz)
                   if fx is not None and fz is not None else None)
        pitch = (-math.asin(max(-1.0, min(1.0, p[PITCH_Y])))
                 if p[PITCH_Y] is not None else None)
        roll = (math.asin(max(-1.0, min(1.0, p[ROLL_Y])))
                if p[ROLL_Y] is not None else None)
        world = ((p[POS_X], p[POS_Y], p[POS_Z])
                 if p[POS_X] is not None else None)
        return Frame(
            status=status,
            session_type="stage",
            completed_laps=self._finished,
            last_lap_ms=_ms(self._last),
            lap_time_ms=_ms(clock),
            norm_pos=pos,
            in_pit_lane=False,
            # The finishing packet is the stage's last, and the collector
            # has already sampled the one before it; a new tick here would
            # sample it again into the next stage, which is all roll-out.
            tick=self._tick if finishing else _count(raw),
            position=(round(p[POSITION]) if p[POSITION]
                      and p[POSITION] > 0 else None),
            race_laps=None,
            time_left_ms=None,
            checkered=False,
            speed_kmh=speed * 3.6,
            gas=p[THROTTLE] or 0.0, brake=p[BRAKE] or 0.0,
            steer=p[STEER] or 0.0,
            gear=_gear(p[GEAR]),
            rpm=round((p[RPM] or 0.0) * 10),
            acc_lat=p[G_LAT] or 0.0, acc_lon=p[G_LON] or 0.0,
            slip=slip,
            pressure_psi=(0.0,) * 4,
            core_temp_c=(0.0,) * 4,
            ride_height_m=(0.0, 0.0),
            tyres_out=0,
            world_pos=world,
            heading=heading, pitch=pitch, roll=roll,
            tc_active=None, abs_active=None,
            wear=(None,) * 4,
            damage=None,
            fuel_l=None,
            air_temp=None, road_temp=None,
            tyre_compound="",
            clock_text=(_clock(clock), _clock(self._last),
                        _clock(self._best)),
            restarts=self._restarts,
            suspension_mm=(None if p[SUSP_POS[0]] is None else
                           ((p[SUSP_POS[2]] + p[SUSP_POS[3]]) / 2,
                            (p[SUSP_POS[0]] + p[SUSP_POS[1]]) / 2)))

    def session(self) -> SessionInfo:
        p = decode(self._pages.raw())
        length = p[TRACK_LENGTH]
        return SessionInfo(car=_car(p), track=_stage(p),
                           track_length_m=length if length and length > 0
                           else None)


def live() -> Reader:
    """DiRT Rally 2.0's packets, as the game sends them."""
    return Reader(Pages())


_snapshot: Reader | None = None
_snapshot_lock = threading.Lock()


def snapshot() -> Reader:
    """The Reader for callers that read one frame at a time. Kept, as
    telling a pause from driving and timing a finish need the reads
    before; apart from the recorder's, whose reads it must not take."""
    global _snapshot
    with _snapshot_lock:
        if _snapshot is None:
            _snapshot = Reader(Pages())
        return _snapshot
