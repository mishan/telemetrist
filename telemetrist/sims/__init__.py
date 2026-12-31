"""The games the server can read, and what differs between them."""

from .. import config
from . import ac, ams2, dr2

GAMES = {ac.Reader.name: ac, ams2.Reader.name: ams2,
         dr2.Reader.name: dr2}


def chosen() -> str:
    """The game to read, from TELEMETRIST_SIM."""
    name = config.env("SIM", "ac").strip().lower()
    if name not in GAMES:
        raise RuntimeError(f"TELEMETRIST_SIM is {name!r}; it can be "
                           + ", ".join(GAMES))
    return name


def calibration(sim: str, name: str, default):
    """The threshold `name` for game `sim`.

    The game's own value where it differs, else `default`: the thresholds
    were tuned on Assetto Corsa, and each game lists only what it changes
    in its module's CALIBRATION.
    """
    return getattr(GAMES.get(sim), "CALIBRATION", {}).get(name, default)


def names_car(sim: str) -> bool:
    """Whether game `sim` says what car is driven. Where it does not, the
    driver names it, and the name stays until they change it (db.driving)."""
    return getattr(GAMES.get(sim), "NAMES_CAR", True)


def slip_is_ratio(sim: str) -> bool:
    """Whether game `sim` gives each wheel's speed against the car's (below 0
    braking, -1 locked) and not a tyre's combined slip, always above 0."""
    return getattr(GAMES.get(sim), "SLIP_IS_RATIO", False)


def is_stage(sim: str) -> bool:
    """Whether game `sim`'s laps are stages, from A to B, not a circuit."""
    return getattr(GAMES.get(sim), "STAGES_NOT_LAPS", False)


# What each capability lets the driver have, for saying it is missing.
CAPABILITY_TEXT = {
    "opponents": "opponents' positions and names",
    "suspension": "suspension travel",
    "setup_values": "the setup on the car",
    "messages": "messages shown in the game",
    "setup_files": "setup files the server can read and write",
    "track_sections": "corner names from the track's files",
    # Every game has these but one that lists them in its LACKS.
    "tyres": "tyre pressures, temperatures or wear",
    "fuel": "fuel",
    "track_limits": "how many wheels are off the road",
}


def capabilities(sim: str) -> dict[str, str]:
    """What game `sim` provides beyond recording laps, and through what."""
    return getattr(GAMES.get(sim), "CAPABILITIES", {})


def unsupported(sim: str, capability: str) -> dict | None:
    """A tool's answer when game `sim` lacks `capability`, else None."""
    lacks = getattr(GAMES.get(sim), "LACKS", ())
    if capability in capabilities(sim) or (
            capability in ("tyres", "fuel", "track_limits")
            and capability not in lacks):
        return None
    title = getattr(GAMES.get(sim), "TITLE", sim)
    return {"error": f"{title} does not provide "
                     f"{CAPABILITY_TEXT[capability]}",
            "unsupported": capability, "sim": sim}
