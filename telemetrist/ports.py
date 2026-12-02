"""Who is holding a loopback port telemetrist wanted, in one sentence.

A bind that fails is usually the server of another chat holding the
port, which is how several chats share one game and harmless. Sometimes
it is a telemetrist whose client has gone away, and then nothing works
until it is stopped. Telling the two apart is what this is for.

The holder is asked first: a telemetrist names its own process and its
parent's in /status. Asking the operating system comes second, because
Windows can report a listening socket's owner as PID 0 (System Idle
Process), which names nobody.
"""

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request

ASK_TIMEOUT_S = 1.0
PROBE_HEADER = "X-Telemetrist-Probe"


def _ask(port: int, timeout: float,
         path: str = "/status") -> tuple[bool, dict | None]:
    """(something answered, its JSON at `path` if it gave one)."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        # The probe header keeps a telemetrist holder from counting this
        # as its in-game app checking in.
        headers={"Host": f"127.0.0.1:{port}", PROBE_HEADER: "1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(65536)
    except urllib.error.HTTPError:
        return True, None
    except (OSError, ValueError, http.client.HTTPException):
        return False, None
    try:
        data = json.loads(body)
    except ValueError:
        return True, None
    return True, data if isinstance(data, dict) else None


def _connects(port: int, timeout: float) -> bool:
    # Something holds the port even when the OS will not say what.
    try:
        socket.create_connection(("127.0.0.1", port), timeout).close()
    except OSError:
        return False
    return True


def _is_telemetrist(status: dict | None) -> bool:
    # Every telemetrist's /status has carried these two, since the first;
    # the LapSeer port's hello carries its api and server instead.
    return bool(status) and (("running" in status and "status" in status)
                             or ("api" in status and "server" in status))


def pid_alive(pid: int | None) -> bool | None:
    """Whether a process is running; None when it cannot be told."""
    # Past 2**31 is no PID: POSIX raises on it, and Windows would truncate
    # it to some other process's.
    if not isinstance(pid, int) or not 0 < pid < 2 ** 31:
        return None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        query_limited = 0x1000
        h = k32.OpenProcess(query_limited, False, pid)
        if not h:
            # 87, invalid parameter: no such process. Anything else (access
            # denied) means it exists and belongs to someone else.
            return False if ctypes.get_last_error() == 87 else True
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return None
            return code.value == 259            # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _run(cmd: list[str]) -> str:
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW",
                                      0x08000000)
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=5, check=False, **kw).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def os_listener_pid(port: int) -> int | None:
    """The PID the OS gives for the listener on 127.0.0.1:port, if any.

    0 comes back as None: Windows says System Idle Process for a socket
    whose owner it cannot name.
    """
    if sys.platform == "win32":
        pat = re.compile(rf"^\s*TCP\s+(?:127\.0\.0\.1|0\.0\.0\.0):{port}\s+"
                         r"\S+\s+LISTENING\s+(\d+)\s*$")
        for line in _run(["netstat", "-ano", "-p", "TCP"]).splitlines():
            m = pat.match(line)
            if m and int(m.group(1)) > 0:
                return int(m.group(1))
        return None
    out = _run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"])
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            return int(line[1:])
    return None


def process_name(pid: int | None) -> str | None:
    # Past 2**31 is no PID: POSIX raises on it, and Windows would truncate
    # it to some other process's.
    if not isinstance(pid, int) or not 0 < pid < 2 ** 31:
        return None
    if sys.platform == "win32":
        out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
        m = re.match(r'^"([^"]+)",', out.strip())
        return m.group(1) if m else None
    return _run(["ps", "-o", "comm=", "-p", str(pid)]).strip() or None


def stop_command(pid: int) -> str:
    return (f"Stop-Process -Id {pid}" if sys.platform == "win32"
            else f"kill {pid}")


def holder(port: int, timeout: float = ASK_TIMEOUT_S) -> dict:
    """Who is on 127.0.0.1:port, and a sentence saying so.

    `telemetrist`: it answered /status the way telemetrist does.
    `orphaned`: a telemetrist whose parent -- the client, or the
    supervisor between -- is no longer running; None when that cannot be
    told (an older telemetrist does not report its parent). `how_to_stop`
    is given only for an orphan: stopping another chat's live server
    would break that chat.
    """
    answers, status = _ask(port, timeout)
    if answers and not _is_telemetrist(status):
        # The LapSeer port answers its hello, not /status.
        _, hello = _ask(port, timeout, "/lapseer/v1/hello")
        if _is_telemetrist(hello):
            status = hello
    tm = _is_telemetrist(status) if answers else False
    me = (status or {}).get("server") if tm else None
    me = me if isinstance(me, dict) else {}
    pid = me.get("pid") if isinstance(me.get("pid"), int) else None
    parent = (me.get("parent_pid") if isinstance(me.get("parent_pid"), int)
              else None)
    if pid is None:
        pid = os_listener_pid(port)
    parent_alive = pid_alive(parent) if parent is not None else None
    orphaned = (None if parent_alive is None else not parent_alive) \
        if tm else None
    out = {"port": port, "answers": answers, "telemetrist": tm, "pid": pid,
           "parent_pid": parent, "parent_alive": parent_alive,
           "version": me.get("version") if tm else None,
           "process": process_name(pid), "orphaned": orphaned,
           "how_to_stop": None}
    who = f"process {pid}" + (f" ({out['process']})" if out["process"]
                              else "") if pid else "a process the OS will not name"
    if tm and orphaned:
        out["how_to_stop"] = stop_command(pid) if pid else None
        out["summary"] = (
            f"Port {port} is held by an orphaned telemetrist, {who}: the "
            f"program that started it (process {parent}) is gone, so no "
            f"chat is using it. Stop it with: {stop_command(pid)}"
            if pid else
            f"Port {port} is held by an orphaned telemetrist whose process "
            f"the OS will not name; restarting Windows clears it.")
    elif tm and orphaned is False:
        out["summary"] = (
            f"Port {port} is held by another telemetrist, {who}"
            + (f", version {out['version']}" if out["version"] else "")
            + ", started by a program that is still running -- most likely "
              "the server of another open chat. That is normal: it serves "
              "the in-game app and the pages for every chat.")
    elif tm:
        out["summary"] = (
            f"Port {port} is held by an older telemetrist, or one that "
            f"cannot tell which program started it, {who}. If no other chat "
            f"is open, "
            f"it is probably orphaned"
            + (f"; stop it with: {stop_command(pid)}" if pid else "") + ".")
    elif answers:
        out["summary"] = (
            f"Port {port} is held by a program that is not telemetrist, "
            f"{who}. Close it, or give telemetrist another port.")
    elif pid or _connects(port, timeout):
        out["summary"] = (
            f"Port {port} is held by {who}, which did not answer over HTTP "
            f"within {timeout:g} s.")
    else:
        out["summary"] = (
            f"Nothing is listening on port {port} now"
            + ". A port freed this recently may still be closing; it "
              "clears within a few minutes.")
    return out
