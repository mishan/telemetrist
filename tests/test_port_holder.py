"""Who holds a port telemetrist could not bind, said in a sentence.

The bridge port is often held by the server of another chat, which is
normal, and sometimes by a telemetrist whose client is gone, which is not.
Windows can report the owner of a listening socket as PID 0, so the
holder is asked first: a telemetrist names itself in /status.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FakeCollector, get, make_session, run_module  # noqa: E402

from telemetrist import bridge as B, db, ports  # noqa: E402


def _serve(status: dict | None):
    """An HTTP server on a free loopback port answering /status with
    `status`, or 404 everywhere when None. Returns (server, port)."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if status is None or self.path != "/status":
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(status).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _status(pid, parent_pid, version="0.3.0+abc"):
    return {"running": True, "status": "standby",
            "server": {"pid": pid, "parent_pid": parent_pid,
                       "version": version}}


def test_another_chats_live_server_is_named_and_not_called_orphaned():
    srv, port = _serve(_status(os.getpid(), os.getppid()))
    try:
        h = ports.holder(port)
    finally:
        srv.shutdown()
    assert h["telemetrist"] is True and h["pid"] == os.getpid(), h
    assert h["parent_alive"] is True and h["orphaned"] is False, h
    assert str(os.getpid()) in h["summary"], h
    assert "orphan" not in h["summary"].lower(), h
    assert h["how_to_stop"] is None, h


def test_a_server_whose_client_is_gone_is_called_orphaned_with_the_fix():
    srv, port = _serve(_status(os.getpid(), _dead_pid()))
    try:
        h = ports.holder(port)
    finally:
        srv.shutdown()
    assert h["telemetrist"] is True and h["orphaned"] is True, h
    assert "orphan" in h["summary"].lower(), h
    assert f"Stop-Process -Id {os.getpid()}" in h["how_to_stop"] \
        or f"kill {os.getpid()}" in h["how_to_stop"], h


def test_an_older_telemetrist_that_does_not_name_itself_is_still_known():
    srv, port = _serve({"running": True, "status": "standby",
                        "session_id": None})
    try:
        h = ports.holder(port)
    finally:
        srv.shutdown()
    assert h["telemetrist"] is True and h["orphaned"] is None, h
    assert "older" in h["summary"].lower(), h


def test_a_parent_pid_no_os_can_hold_is_unknown_not_a_crash():
    srv, port = _serve(_status(os.getpid(), 2 ** 70))
    try:
        h = ports.holder(port)
    finally:
        srv.shutdown()
    assert h["telemetrist"] is True and h["parent_alive"] is None, h
    assert h["orphaned"] is None, h


def test_another_program_on_the_port_is_not_taken_for_telemetrist():
    srv, port = _serve(None)
    try:
        h = ports.holder(port)
    finally:
        srv.shutdown()
    assert h["answers"] is True and h["telemetrist"] is False, h
    assert "not telemetrist" in h["summary"].lower(), h


def test_a_free_port_says_nothing_is_listening():
    srv, port = _serve(None)
    srv.shutdown()
    srv.server_close()
    h = ports.holder(port)
    assert h["answers"] is False and h["telemetrist"] is False, h
    assert "nothing" in h["summary"].lower(), h


def test_a_listener_that_does_not_speak_http_is_still_described():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]

    def greet():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.sendall(b"SSH-2.0-not-http\r\n")
            c.close()
    threading.Thread(target=greet, daemon=True).start()
    real = ports.os_listener_pid
    try:
        # With and without an OS that names the listener (no lsof).
        for lookup in (real, lambda port: None):
            ports.os_listener_pid = lookup
            h = ports.holder(port)
            assert h["telemetrist"] is False, h
            assert "did not answer" in h["summary"], h
    finally:
        ports.os_listener_pid = real
        srv.close()


def test_a_port_check_does_not_count_as_the_app_checking_in():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.db"
        conn = db.connect(path)
        make_session(conn)
        br = B.Bridge(path, FakeCollector(running=True), 0)
        br.start()
        try:
            h = ports.holder(br.port)
            seen = br.app_seen_at
            get(br.port, "/status")
        finally:
            br.stop()
            conn.close()
    assert h["telemetrist"] is True, h
    assert seen is None, seen
    assert br.app_seen_at is not None


def test_status_names_the_server_process():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.db"
        conn = db.connect(path)
        make_session(conn)
        br = B.Bridge(path, FakeCollector(running=True), 0)
        br.start()
        try:
            st = get(br.port, "/status")
        finally:
            br.stop()
            conn.close()
    assert st["server"]["pid"] == os.getpid(), st
    assert st["server"]["parent_pid"] == os.getppid(), st


def test_a_bridge_that_cannot_bind_says_who_holds_the_port():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.db"
        conn = db.connect(path)
        make_session(conn)
        first = B.Bridge(path, FakeCollector(running=True), 0)
        first.start()
        second = B.Bridge(path, FakeCollector(running=True), first.port)
        try:
            second.start()
            h = second.port_holder(wait=10)
        finally:
            second.stop()
            first.stop()
            conn.close()
    assert h and h["telemetrist"] and h["pid"] == os.getpid(), h
    assert str(os.getpid()) in second.error, second.error
    assert "almost certainly an orphaned" not in second.error, second.error


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
