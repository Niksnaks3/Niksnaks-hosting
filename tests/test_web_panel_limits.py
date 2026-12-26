"""The web panel when someone leans on it: odd request framing, login floods, idle
connections, and jobs that would write into one server folder at the same time.

Run with:  python -m unittest
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

# Every module below reads DATA_DIR at import, so the folder has to be chosen first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager  # noqa: E402
from niksnaks_hosting.shared.utils.constants import ServerStatus  # noqa: E402
from niksnaks_hosting.web import api, auth  # noqa: E402
from niksnaks_hosting.web import panel as panel_module  # noqa: E402
from niksnaks_hosting.web.auth import (  # noqa: E402
    LOGIN_FAILURES_ALLOWED,
    PASSWORD_CHECKS_AT_ONCE,
    LoginThrottled,
    SessionStore,
    UserStore,
)
from niksnaks_hosting.web.panel import WebPanel  # noqa: E402


def scratch() -> Path:
    return Path(tempfile.mkdtemp(dir=_TMP.name))


def register_server(manager: ServerManager, name: str) -> ServerInfo:
    """A Java server in a folder of its own, known to *manager* only: servers.json is shared."""
    root = scratch() / name
    root.mkdir()
    info = ServerInfo(
        {"id": uuid.uuid4().hex, "name": name, "loader_type": "fabric", "mc_version": "1.21.1", "path": str(root)}
    )
    manager._servers[info.id] = info
    return info


def start_panel(manager: ServerManager) -> WebPanel:
    panel = WebPanel(manager)
    # A users file of its own: the one in the data folder belongs to the other web tests.
    panel.users = UserStore(path=scratch() / "web_users.json")
    panel.sessions = SessionStore(panel.users)
    ok, message = panel.start(0)
    assert ok, message
    return panel


def exchange(port: int, data: bytes, wait: float = 5.0) -> tuple[bytes, bool]:
    """Send *data* as it is and read until the panel hangs up or *wait* runs out.

    Returns what came back, and whether the panel closed the connection.
    """
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as sock:
        sock.sendall(data)
        received = b""
        deadline = time.monotonic() + wait
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return received, False
            sock.settimeout(left)
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                return received, False
            if not chunk:
                return received, True
            received += chunk


def statuses(received: bytes) -> list[int]:
    """The status of every response in *received*, in order."""
    found = []
    while received.startswith(b"HTTP/1."):
        head, _, rest = received.partition(b"\r\n\r\n")
        found.append(int(head.split(b" ", 2)[1]))
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value)
        received = rest[length:]
    return found


def raw_request(method: str, path: str, headers: list[tuple[str, str]], body: bytes = b"") -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "X-Requested-With: fetch"]
    lines += [f"{name}: {value}" for name, value in headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


class PanelCase(unittest.TestCase):
    """A panel of its own, with alice (one server) and boss (an admin)."""

    @classmethod
    def setUpClass(cls):
        cls.manager = ServerManager()
        cls.info = register_server(cls.manager, "Claimed")
        cls.panel = start_panel(cls.manager)
        cls.panel.users.set_user("alice", "alice-password", [cls.info.id], False)
        cls.panel.users.set_user("boss", "boss-password", [], True)
        cls.port = cls.panel._server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.panel.stop()

    def call(self, opener, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        req.add_header("X-Requested-With", "fetch")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def opener(self):
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        opener.jar = jar
        return opener

    def logged_in(self, user: str):
        opener = self.opener()
        status, body, _ = self.call(opener, "POST", "/api/login", {"username": user, "password": f"{user}-password"})
        self.assertEqual(status, 200, body)
        return opener


class RequestFramingTests(PanelCase):
    def test_negative_length_is_refused_at_once(self):
        # Read as "until the browser hangs up", which never came: the login route kept
        # reading without a limit, before anyone had logged in.
        request = raw_request("POST", "/api/login", [("Content-Type", "application/json"), ("Content-Length", "-1")])
        received, closed = exchange(self.port, request + b'{"username": "x", "password": "y"')
        self.assertEqual(statuses(received), [400], received[:200])
        self.assertTrue(closed)

    def test_length_that_is_not_plain_digits_is_refused(self):
        for value in ("abc", "+5", "5_0", "1e3"):
            with self.subTest(value=value):
                received, closed = exchange(self.port, raw_request("POST", "/api/login", [("Content-Length", value)]))
                self.assertEqual(statuses(received), [400], received[:200])
                self.assertTrue(closed)

    def test_two_different_lengths_are_refused(self):
        headers = [("Content-Length", "2"), ("Content-Length", "20")]
        received, closed = exchange(self.port, raw_request("POST", "/api/login", headers, b"{}"))
        self.assertEqual(statuses(received), [400], received[:200])
        self.assertTrue(closed)

    def test_chunked_body_is_refused(self):
        received, closed = exchange(self.port, raw_request("POST", "/api/login", [("Transfer-Encoding", "chunked")]))
        self.assertEqual(statuses(received), [411], received[:200])
        self.assertTrue(closed)

    def test_body_over_the_limit_is_refused_and_read_past(self):
        body = b"x" * (api.MAX_BODY + 1)
        first = raw_request("POST", "/api/login", [("Content-Length", str(len(body)))], body)
        second = raw_request("GET", "/api/me", [("Connection", "close")])
        received, closed = exchange(self.port, first + second)
        self.assertEqual(statuses(received), [413, 401], received[:400])
        self.assertTrue(closed)

    def test_body_too_large_to_read_past_closes_the_connection(self):
        request = raw_request("POST", "/api/login", [("Content-Length", str(api.MAX_ICON_BYTES + 1))])
        received, closed = exchange(self.port, request)
        self.assertEqual(statuses(received), [413], received[:200])
        self.assertIn(b"Connection: close", received)
        self.assertTrue(closed)

    def test_picture_with_negative_length_is_refused(self):
        opener = self.logged_in("alice")
        token = next(c.value for c in opener.jar if c.name == api.SESSION_COOKIE)
        headers = [("Cookie", f"{api.SESSION_COOKIE}={token}"), ("Content-Length", "-1")]
        received, closed = exchange(self.port, raw_request("POST", f"/api/servers/{self.info.id}/icon", headers))
        self.assertEqual(statuses(received), [400], received[:200])
        self.assertTrue(closed)

    def test_body_a_route_does_not_read_is_not_taken_for_the_next_request(self):
        # Logging out has no use for a body. It used to be left on the line, and the next
        # request on the same connection was answered "400 Bad request".
        first = raw_request("POST", "/api/logout", [("Content-Length", "2")], b"{}")
        second = raw_request("GET", "/api/me", [("Connection", "close")])
        received, closed = exchange(self.port, first + second)
        self.assertEqual(statuses(received), [200, 401], received[:400])
        self.assertTrue(closed)

    def test_refusal_before_the_body_is_read_leaves_the_next_request_intact(self):
        # A login that ran out answers before the command is read. The command used to be
        # read as the next request, so logging in again failed with "400 Bad request".
        body = json.dumps({"command": "say hi"}).encode()
        first = raw_request("POST", f"/api/servers/{self.info.id}/console", [("Content-Length", str(len(body)))], body)
        second = raw_request("GET", "/api/me", [("Connection", "close")])
        received, closed = exchange(self.port, first + second)
        self.assertEqual(statuses(received), [401, 401], received[:400])
        self.assertTrue(closed)


class LoginThrottleTests(unittest.TestCase):
    def setUp(self):
        self.store = UserStore(path=scratch() / "users.json")
        self.store.set_user("carol", "right-password", [], False)
        self.store.set_user("dave", "dave-password", [], False)

    def slow_checks(self, delay: float = 0.05):
        """Make every password check take *delay*; returns (names checked, most at once)."""
        checked: list[str] = []
        peak = [0, 0]  # running now, most ever
        lock = threading.Lock()
        original = self.store.verify

        def verify(username, password):
            with lock:
                checked.append(username)
                peak[0] += 1
                peak[1] = max(peak[1], peak[0])
            try:
                time.sleep(delay)
                return original(username, password)
            finally:
                with lock:
                    peak[0] -= 1

        self.store.verify = verify
        return checked, peak

    def test_guesses_sent_at_once_are_all_counted(self):
        sessions = SessionStore(self.store)
        checked, peak = self.slow_checks()
        outcomes: list[object] = []

        def guess(n: int) -> None:
            try:
                outcomes.append(sessions.login("carol", f"guess-{n}", "10.0.0.9"))
            except LoginThrottled:
                outcomes.append("throttled")

        threads = [threading.Thread(target=guess, args=(n,)) for n in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(len(outcomes), 40)
        self.assertLessEqual(len(checked), LOGIN_FAILURES_ALLOWED)
        self.assertEqual(outcomes.count("throttled"), 40 - len(checked))
        self.assertLessEqual(peak[1], PASSWORD_CHECKS_AT_ONCE)
        with self.assertRaises(LoginThrottled):
            sessions.login("carol", "right-password", "10.0.0.9")

    def test_guessing_at_one_name_leaves_the_others_alone(self):
        # Behind a reverse proxy every browser arrives from the proxy's own address.
        sessions = SessionStore(self.store)
        for _ in range(LOGIN_FAILURES_ALLOWED):
            self.assertIsNone(sessions.login("carol", "nope", "127.0.0.1"))
        with self.assertRaises(LoginThrottled):
            sessions.login("carol", "right-password", "127.0.0.1")
        self.assertIsNotNone(sessions.login("dave", "dave-password", "127.0.0.1"))

    def test_the_wait_ends_and_a_success_starts_the_count_afresh(self):
        sessions = SessionStore(self.store)
        with mock.patch.object(auth, "LOGIN_LOCKOUT_S", 0.2):
            for _ in range(LOGIN_FAILURES_ALLOWED):
                sessions.login("carol", "nope", "10.0.0.2")
            with self.assertRaises(LoginThrottled):
                sessions.login("carol", "right-password", "10.0.0.2")
            time.sleep(0.3)
            self.assertIsNotNone(sessions.login("carol", "right-password", "10.0.0.2"))
        for _ in range(LOGIN_FAILURES_ALLOWED - 1):
            self.assertIsNone(sessions.login("carol", "nope", "10.0.0.2"))
        self.assertIsNotNone(sessions.login("carol", "right-password", "10.0.0.2"))

    def test_too_many_checks_at_once_are_turned_away_without_counting(self):
        sessions = SessionStore(self.store)
        for _ in range(PASSWORD_CHECKS_AT_ONCE):
            sessions._checks.acquire()
        try:
            with mock.patch.object(auth, "PASSWORD_CHECK_WAIT_S", 0.1), self.assertRaises(LoginThrottled) as caught:
                sessions.login("carol", "nope", "10.0.0.3")
            self.assertTrue(caught.exception.busy)
        finally:
            for _ in range(PASSWORD_CHECKS_AT_ONCE):
                sessions._checks.release()
        for _ in range(LOGIN_FAILURES_ALLOWED - 1):
            self.assertIsNone(sessions.login("carol", "nope", "10.0.0.3"))
        self.assertIsNotNone(sessions.login("carol", "right-password", "10.0.0.3"))

    def test_made_up_names_cannot_fill_the_memory(self):
        sessions = SessionStore(self.store)
        self.store.verify = lambda username, password: None
        with mock.patch.object(auth, "LOGIN_TRACKED_MAX", 50):
            for _ in range(LOGIN_FAILURES_ALLOWED):
                sessions.login("carol", "nope", "10.0.0.4")
            for n in range(500):
                sessions.login(f"name{n}", "x", "10.0.0.4")
            self.assertLessEqual(len(sessions._tries), 50)
            with self.assertRaises(LoginThrottled):  # the running lockout was kept
                sessions.login("carol", "right-password", "10.0.0.4")

    def test_expired_sessions_are_dropped(self):
        sessions = SessionStore(self.store)
        sessions._sessions["stale"] = ("carol", time.time() - 1)
        self.assertIsNotNone(sessions.login("carol", "right-password", "10.0.0.5"))
        self.assertNotIn("stale", sessions._sessions)


@unittest.skipUnless(os.name == "posix", "file modes are a POSIX matter")
class UsersFileTests(unittest.TestCase):
    def test_saved_users_are_readable_by_this_account_only(self):
        path = scratch() / "users.json"
        UserStore(path=path).set_user("erin", "erin-password", [], False)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["users.json"])

    def test_an_older_readable_file_is_closed_up_on_load(self):
        path = scratch() / "users.json"
        path.write_text(json.dumps({"users": {}}), encoding="utf-8")
        path.chmod(0o644)
        UserStore(path=path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class LoginRouteTests(PanelCase):
    def test_lockout_answers_429_and_says_when_to_retry(self):
        opener = self.opener()
        for _ in range(LOGIN_FAILURES_ALLOWED):
            status, _, _ = self.call(opener, "POST", "/api/login", {"username": "boss", "password": "nope"})
            self.assertEqual(status, 401)
        right = {"username": "boss", "password": "boss-password"}
        status, body, headers = self.call(opener, "POST", "/api/login", right)
        self.assertEqual(status, 429)
        self.assertIn("try again", body["error"])
        self.assertTrue(1 <= int(headers["Retry-After"]) <= auth.LOGIN_LOCKOUT_S)
        self.panel.sessions._tries.clear()


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.manager = ServerManager()

    def test_idle_connection_is_closed(self):
        # Without a timeout of its own, a connection that never sends a byte keeps its
        # thread for good. The test shortens it rather than waiting the real one out.
        self.assertIsNotNone(api.PanelHandler.timeout)
        self.assertLessEqual(api.PanelHandler.timeout, 60)
        with mock.patch.object(api.PanelHandler, "timeout", 0.5):
            panel = start_panel(self.manager)
            try:
                port = panel._server.server_address[1]
                started = time.monotonic()
                received, closed = exchange(port, b"", wait=5.0)
                self.assertTrue(closed, "the panel kept an idle connection open")
                self.assertLess(time.monotonic() - started, 4.0)
                self.assertEqual(received, b"")
            finally:
                panel.stop()

    def test_connections_over_the_limit_are_turned_away(self):
        with mock.patch.object(panel_module, "MAX_CONNECTIONS", 2):
            panel = start_panel(self.manager)
        port = panel._server.server_address[1]
        idle = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(2)]
        try:
            received, closed = exchange(port, raw_request("GET", "/api/me", []))
            self.assertEqual(statuses(received), [503], received[:200])
            self.assertTrue(closed)
        finally:
            for sock in idle:
                sock.close()
        try:
            # Once the idle connections are gone, their places are free again.
            request = raw_request("GET", "/api/me", [("Connection", "close")])
            self.assertTrue(wait_until(lambda: statuses(exchange(port, request)[0]) == [401]))
        finally:
            panel.stop()


class JobClaimTests(PanelCase):
    def tearDown(self):
        while self.manager.is_mod_operation_active(self.info.id):
            self.manager.end_mod_operation(self.info.id)
        process = self.manager.get_existing_process(self.info.id)
        if process:
            process._status = ServerStatus.STOPPED

    def test_claims_are_handed_out_one_at_a_time(self):
        barrier = threading.Barrier(20)
        results: list[bool] = []

        def claim() -> None:
            barrier.wait()
            results.append(self.manager.try_begin_mod_operation(self.info.id))

        threads = [threading.Thread(target=claim) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(results.count(True), 1)
        self.manager.end_mod_operation(self.info.id)
        self.assertFalse(self.manager.is_mod_operation_active(self.info.id))

    def test_updating_is_for_admins(self):
        alice = self.logged_in("alice")
        base = f"/api/servers/{self.info.id}"
        self.assertEqual(self.call(alice, "POST", f"{base}/update", {"mc_version": "1.21.4"})[0], 403)
        self.assertEqual(self.call(alice, "GET", f"{base}/update/versions")[0], 403)
        self.assertEqual(self.call(alice, "GET", f"{base}/update/loader-versions?mc_version=1.21.4")[0], 403)
        status, settings, _ = self.call(alice, "GET", f"{base}/settings")
        self.assertEqual(status, 200)
        self.assertFalse(settings["admin"])

    def test_two_updates_at_once_start_only_one(self):
        boss = self.logged_in("boss")
        gate = threading.Event()
        started: list[str] = []

        def slow_update(server_id, mc_version, loader_version, progress_callback=None, loader_type=None):
            started.append(mc_version)
            gate.wait(10)
            return True, "Updated"

        path = f"/api/servers/{self.info.id}/update"
        wanted = {"mc_version": "1.21.4", "loader_version": "0.16.0"}
        answers: list[tuple[int, dict, object]] = []
        with mock.patch.object(self.manager, "update_server_runtime", slow_update):
            threads = [
                threading.Thread(target=lambda: answers.append(self.call(boss, "POST", path, wanted))) for _ in range(2)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(sorted(a[0] for a in answers), [202, 409])
            refused = next(a for a in answers if a[0] == 409)
            self.assertIn("Something else is running", refused[1]["error"])
            # While it runs, the app's Start button is refused as well.
            self.assertEqual(self.manager.start_server(self.info.id).kind, "mods")
            gate.set()
            job_id = next(a for a in answers if a[0] == 202)[1]["job_id"]
            self.assertTrue(wait_until(lambda: self.call(boss, "GET", f"/api/jobs/{job_id}")[1]["state"] == "done"))
        self.assertEqual(started, ["1.21.4"])
        self.assertFalse(self.manager.is_mod_operation_active(self.info.id))

    def test_jobs_wait_for_one_already_running(self):
        # A mod install started from the app window, say.
        boss = self.logged_in("boss")
        alice = self.logged_in("alice")
        base = f"/api/servers/{self.info.id}"
        mods = self.info.server_dir / "mods"
        mods.mkdir(exist_ok=True)
        (mods / "example.jar").write_bytes(b"jar")
        self.manager.begin_mod_operation(self.info.id)
        try:
            for opener, method, path, body in (
                (boss, "POST", f"{base}/update", {"mc_version": "1.21.4", "loader_version": "0.16.0"}),
                (boss, "POST", f"{base}/backup", {"kind": "world"}),
                (alice, "POST", f"{base}/mods/install", {"project_id": "P1", "version_id": "V1"}),
                (alice, "DELETE", f"{base}/mods/example.jar", None),
            ):
                with self.subTest(path=path):
                    status, answer, _ = self.call(opener, method, path, body)
                    self.assertEqual(status, 409, answer)
                    self.assertIn("Something else is running", answer["error"])
        finally:
            self.manager.end_mod_operation(self.info.id)
        self.assertTrue((mods / "example.jar").exists())
        self.assertEqual(self.call(alice, "DELETE", f"{base}/mods/example.jar")[0], 200)

    def test_installing_into_a_running_server_is_refused(self):
        alice = self.logged_in("alice")
        process = self.manager.get_process(self.info.id)
        path = f"/api/servers/{self.info.id}/mods/install"
        for status in (ServerStatus.RUNNING, ServerStatus.STOPPING):
            with self.subTest(status=status):
                process._status = status
                answer = self.call(alice, "POST", path, {"project_id": "P1", "version_id": "V1"})
                self.assertEqual(answer[0], 409, answer[1])
                self.assertIn("Stop the server", answer[1]["error"])
                self.assertFalse(self.manager.is_mod_operation_active(self.info.id))  # the claim was handed back


if __name__ == "__main__":
    unittest.main()
