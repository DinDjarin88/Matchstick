"""The web page for servers: state, starting and stopping a backup, and its guards."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from phosphor_linux import backup_job, cli, device, paths, schedule, systemd, web, webauth
from phosphor_linux.backup_job import BackupOutcome
from phosphor_linux.models import NETWORK, Device

from conftest import OTHER, UDID


class FakeProcess:
    pid = os.getpid()


class ScriptedRunner:
    """Plays the backup process: status, the passcode line on stderr, progress, then a result."""

    def __init__(self, outcome: BackupOutcome, hold: bool = False) -> None:
        self.outcome = outcome
        self.hold = hold
        self.requests: list[backup_job.BackupRequest] = []
        self.started = threading.Event()
        self.cancelled = threading.Event()

    async def __call__(self, request, on_event, *, on_stderr, on_process):
        self.requests.append(request)
        on_process(FakeProcess())
        on_event({"event": "status", "text": "Looking for the device…"})
        on_stderr("WARNING - Please enter the device passcode to continue the backup")
        self.started.set()
        try:
            if self.hold:
                await asyncio.sleep(3600)
            on_stderr("INFO - Device passcode prompt dismissed")
            on_event({"event": "connected", "route": "Network", "full": True})
            on_event({"event": "status", "text": "Backing up over Wi-Fi (full)…"})
            on_event({"event": "progress", "percent": 42.0})
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return self.outcome


async def one_wifi_device() -> device.Discovery:
    found = Device(udid=UDID, connection=NETWORK, via=device.VIA_MOBDEV2, name="Sam's iPhone",
                   product_type="iPhone14,5", ios_version="18.5", address="100.64.0.5",
                   paired=True, wifi_enabled=True, transports=[NETWORK])
    return device.Discovery(devices=[found], wifi_scanned=True)


@pytest.fixture
def served(request):
    """A running server on a free local port; the test picks the runner and the discoverer."""
    servers = []

    def start(runner=None, discoverer=one_wifi_device, **kw):
        app = web.WebApp(runner=runner, discoverer=discoverer, scan_interval=kw.pop("scan_interval", 0.1), measure_sizes=False)
        server = web.Server("127.0.0.1", 0, app)
        app.start()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        servers.append((server, app, thread))
        return server.url, app

    yield start
    for server, app, thread in servers:
        server.shutdown()
        server.server_close()
        app.stop()
        thread.join(timeout=5)


def get(url: str, path: str = "/api/state"):
    with urllib.request.urlopen(url.rstrip("/") + path, timeout=5) as response:
        return response.status, dict(response.headers), response.read()


def post(url: str, path: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body or {}).encode()
    request = urllib.request.Request(url.rstrip("/") + path, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def state(url: str) -> dict:
    return json.loads(get(url)[2])


# -- the page and its guards ---------------------------------------------------------


def test_page_is_served_with_a_nonce_locked_csp(served):
    url, _app = served()
    status, headers, body = get(url, "/")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    csp = headers["Content-Security-Policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in body.decode() and "__NONCE__" not in body.decode()
    assert headers["Cache-Control"] == "no-store"
    assert get(url, "/healthz")[2] == b"ok\n"


def test_unknown_paths_are_404(served):
    url, _app = served()
    with pytest.raises(urllib.error.HTTPError) as error:
        get(url, "/etc/passwd")
    assert error.value.code == 404


def test_cross_site_posts_are_refused(served):
    url, _app = served()
    status, data = post(url, "/api/scan", headers={"Origin": "http://evil.example"})
    assert status == 403 and "refused" in data["error"]
    status, data = post(url, "/api/scan", headers={"Sec-Fetch-Site": "cross-site"})
    assert status == 403
    # The page's own requests carry a matching Origin.
    status, data = post(url, "/api/scan", headers={"Origin": url.rstrip("/")})
    assert status == 200 and data["ok"]


def test_posts_must_be_json(served):
    url, _app = served()
    request = urllib.request.Request(url + "api/backup", data=b"udid=x", method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=5)
    assert error.value.code == 415


# -- state -------------------------------------------------------------------------------


def test_state_lists_the_visible_device_with_its_backup_and_schedule(served, make_backup, root, monkeypatch):
    monkeypatch.setattr("phosphor_linux.settings.load", lambda: __import__("phosphor_linux").settings.Settings(backup_dir=str(root)))
    make_backup(UDID, "Sam's iPhone", hours_ago=2)
    schedule.configure(UDID, "Sam's iPhone", enabled=True, frequency=schedule.DAILY, preferred_hour=21, preferred_minute=30)
    url, _app = served()
    wait_for(lambda: state(url)["scanned"])
    data = state(url)
    assert data["backup_dir"] == str(root) and data["run"] is None
    (found,) = data["devices"]
    assert found["name"] == "Sam's iPhone" and found["visible"] and found["routes"] == ["Wi-Fi"]
    assert found["model"] == "iPhone 13" and found["trusted"] and found["address"] == "100.64.0.5"
    assert found["backup"]["date"] and found["backup"]["full"] and not found["incomplete"]
    assert found["schedule"]["enabled"] and found["schedule"]["describe"].startswith("Daily at 21:30")


def test_devices_with_a_backup_but_out_of_reach_are_still_listed(served, make_backup, root, monkeypatch):
    from phosphor_linux import settings

    monkeypatch.setattr(settings, "load", lambda: settings.Settings(backup_dir=str(root)))
    make_backup(OTHER, "Old iPad")

    async def nothing() -> device.Discovery:
        return device.Discovery(wifi_scanned=True)

    url, _app = served(discoverer=nothing)
    wait_for(lambda: state(url)["scanned"])
    (found,) = state(url)["devices"]
    assert found["udid"] == OTHER and found["name"] == "Old iPad" and not found["visible"] and found["routes"] == []


def test_a_broken_scan_is_reported_not_fatal(served):
    async def broken() -> device.Discovery:
        raise RuntimeError("mDNS is off")

    url, _app = served(discoverer=broken)
    wait_for(lambda: state(url)["scan_error"])
    assert "mDNS is off" in state(url)["scan_error"]


# -- running a backup --------------------------------------------------------------------


def test_backup_runs_to_completion_and_the_page_sees_each_stage(served, root, monkeypatch):
    from phosphor_linux import settings

    monkeypatch.setattr(settings, "load", lambda: settings.Settings(backup_dir=str(root), stall_timeout_minutes=7))
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete", route="Network", full=True, udid=UDID))
    url, app = served(runner=runner)
    wait_for(lambda: state(url)["scanned"])

    status, data = post(url, "/api/backup", {"udid": UDID, "mode": "auto", "route": "wifi"})
    assert status == 200 and data["message"] == "Backing up Sam's iPhone."
    wait_for(lambda: (state(url)["run"] or {}).get("finished"))

    data = state(url)
    run = data["run"]
    assert run["ok"] and run["percent"] == 100.0 and not run["active"] and run["route_used"] == "Network" and run["full"] is True
    assert "asking for its passcode" in "\n".join(run["log"]) and "Passcode accepted." in run["log"]
    assert run["passcode_wanted"] is False
    (request,) = runner.requests
    assert request.udid == UDID and request.root == root and request.route == device.ROUTE_WIFI and request.stall_timeout == 7 * 60
    # Finished runs move to the history list once something else starts; until then they are "run".
    assert data["history"] == []


def test_only_one_backup_at_a_time_and_cancel_stops_it(served):
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"), hold=True)
    url, app = served(runner=runner)
    wait_for(lambda: state(url)["scanned"])

    assert post(url, "/api/backup", {"udid": UDID})[0] == 200
    assert runner.started.wait(5)
    run = state(url)["run"]
    assert run["active"] and run["passcode_wanted"] and run["written"] >= 0
    status, data = post(url, "/api/backup", {"udid": OTHER})
    assert status == 409 and "already running" in data["error"]
    status, data = post(url, "/api/scan")
    assert status == 409 and "paused" in data["error"]
    (found,) = [d for d in state(url)["devices"] if d["udid"] == UDID]
    assert found["busy"]

    status, data = post(url, "/api/cancel")
    assert status == 200
    assert runner.cancelled.wait(5)
    wait_for(lambda: (state(url)["run"] or {}).get("finished"))
    run = state(url)["run"]
    assert run["cancelled"] and run["title"] == "Backup Cancelled" and not run["active"]
    assert post(url, "/api/cancel")[0] == 409


def test_bad_backup_requests_are_rejected_before_anything_runs(served):
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _app = served(runner=runner)
    assert post(url, "/api/backup", {"udid": "../../etc"})[0] == 409
    assert post(url, "/api/backup", {"udid": UDID, "mode": "sideways"})[0] == 409
    assert post(url, "/api/backup", {"udid": UDID, "route": "carrier-pigeon"})[0] == 409
    assert runner.requests == []


def test_a_runner_that_blows_up_becomes_a_failed_run(served):
    async def broken(request, on_event, *, on_stderr, on_process):
        raise RuntimeError("no loop for you")

    url, _app = served(runner=broken)
    assert post(url, "/api/backup", {"udid": UDID})[0] == 200
    wait_for(lambda: (state(url)["run"] or {}).get("finished"))
    run = state(url)["run"]
    assert run["ok"] is False and "no loop for you" in run["details"]


def test_the_real_spawn_backup_relays_stderr_and_the_process(root, monkeypatch):
    """The hooks the page relies on, against the real child process (which fails fast: no device)."""
    monkeypatch.setattr(backup_job, "backup_command", lambda request: [
        "python3", "-c", "import sys; print('noise', file=sys.stderr); print('{\"event\": \"result\", \"ok\": false, \"title\": \"T\", \"message\": \"m\"}')",
    ])
    lines, pids = [], []
    outcome = asyncio.run(backup_job.spawn_backup(
        backup_job.BackupRequest(UDID, root), on_stderr=lines.append, on_process=lambda p: pids.append(p.pid),
    ))
    assert lines == ["noise"] and len(pids) == 1 and pids[0] > 0
    assert outcome.title == "T"


def test_process_written_reads_this_process():
    before = web.process_written(os.getpid())
    assert before is not None
    Path("/dev/null").write_bytes(b"x" * 4096)
    assert web.process_written(os.getpid()) >= before + 4096
    assert web.process_written(2**22 + 12345) is None


# -- addresses -------------------------------------------------------------------------


def test_tailscale_address_comes_from_the_tailscale_command(monkeypatch):
    calls = []

    def fake_run(command, **kw):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="100.64.0.9\n", stderr="")

    monkeypatch.setattr(web.subprocess, "run", fake_run)
    assert web.tailscale_address() == "100.64.0.9"
    assert calls == [["tailscale", "ip", "-4"]]
    assert web.resolve_host(None, False) == web.DEFAULT_HOST
    assert web.resolve_host("0.0.0.0", False) == "0.0.0.0"


def test_tailscale_problems_are_explained(monkeypatch):
    def missing(command, **kw):
        raise FileNotFoundError("tailscale")

    monkeypatch.setattr(web.subprocess, "run", missing)
    with pytest.raises(web.WebError, match="not installed"):
        web.tailscale_address()

    def stopped(command, **kw):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="Tailscale is stopped.")

    monkeypatch.setattr(web.subprocess, "run", stopped)
    with pytest.raises(web.WebError, match="Tailscale is stopped"):
        web.tailscale_address()


def test_serve_explains_a_busy_port(served):
    url, _app = served()
    port = int(url.rsplit(":", 1)[1].rstrip("/"))
    with pytest.raises(web.WebError, match="Cannot listen"):
        web.serve("127.0.0.1", port, app=web.WebApp(discoverer=one_wifi_device, measure_sizes=False))


# -- the background service and the command line -----------------------------------------


def test_web_service_unit_restarts_and_carries_the_options(monkeypatch):
    monkeypatch.setattr(systemd.sys, "executable", "/opt/venv/bin/python")
    unit = systemd.web_service_unit(["--tailscale", "--port", "8787"])
    assert 'ExecStart="/opt/venv/bin/python" "-m" "phosphor_linux" "web" "serve" "--tailscale" "--port" "8787"' in unit
    assert "Restart=on-failure" in unit and "StartLimitIntervalSec=0" in unit and "WantedBy=default.target" in unit


class FakeSystemctl:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.on = False

    def __call__(self, *args, timeout=20):
        self.calls.append(args)
        if args[0] == "is-enabled":
            return subprocess.CompletedProcess(args, 0, stdout="enabled\n" if self.on else "disabled\n", stderr="")
        if args[0] == "is-active":
            return subprocess.CompletedProcess(args, 0, stdout="active\n" if self.on else "inactive\n", stderr="")
        if args[0] in ("enable", "restart"):
            self.on = True
        if args[0] == "disable":
            self.on = False
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def test_web_install_and_uninstall_drive_systemd(monkeypatch, capsys):
    fake = FakeSystemctl()
    monkeypatch.setattr(systemd, "_systemctl", fake)
    monkeypatch.setattr(systemd, "available", lambda: True)
    monkeypatch.setattr(systemd, "_linger", lambda: True)
    monkeypatch.setattr(web, "tailscale_address", lambda: "100.64.0.9")

    assert cli.main(["web", "install", "--tailscale", "--port", "9000"]) == 0
    out = capsys.readouterr().out
    assert "Web page service: running" in out and "Open: http://100.64.0.9:9000/" in out
    unit = systemd.web_unit_path().read_text()
    assert '"--tailscale" "--port" "9000"' in unit
    assert ("daemon-reload",) in fake.calls and ("restart", systemd.WEB_SERVICE_NAME) in fake.calls

    assert cli.main(["web", "status"]) == 0
    assert "running" in capsys.readouterr().out

    assert cli.main(["web", "uninstall"]) == 0
    assert not systemd.web_unit_path().exists()
    assert ("disable", "--now", systemd.WEB_SERVICE_NAME) in fake.calls
    assert "not installed" in capsys.readouterr().out


def test_web_install_without_tailscale_running_is_a_clear_error(monkeypatch, capsys):
    def stopped(command, **kw):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="Tailscale is stopped.")

    monkeypatch.setattr(web.subprocess, "run", stopped)
    assert cli.main(["web", "install", "--tailscale"]) == 1
    assert "Tailscale is installed but gave no address" in capsys.readouterr().err
    assert not systemd.web_unit_path().exists()


def test_web_serve_prints_the_address_then_stops(monkeypatch, capsys):
    def fake_serve(hosts, port, app=None, announce=None):
        for host in hosts:
            announce(f"http://{host}:{port}/")

    monkeypatch.setattr(web, "serve", fake_serve)
    assert cli.main(["web", "serve", "--host", "0.0.0.0", "--port", "8080"]) == 0
    out = capsys.readouterr().out
    assert "http://0.0.0.0:8080/" in out and "Warning: listening on every address" in out


def test_time_left_comes_from_how_fast_the_percentage_moves():
    run = web.Run(udid=UDID, name="Sam's iPhone", mode="auto", route="wifi")
    assert run.seconds_left(now=0) is None  # nothing reported yet
    run.note_percent(2.0, now=100.0)
    run.note_percent(2.2, now=160.0)
    assert run.seconds_left(now=160.0) is None  # too little movement to judge
    run.note_percent(12.0, now=1100.0)  # 10 points in 1000 s: 100 s a point, 88 points to go
    assert run.seconds_left(now=1100.0) == pytest.approx(8800)
    assert run.seconds_left(now=1400.0) == pytest.approx(8500)  # counts down between reports
    state = run.to_dict()
    assert state["eta_seconds"] is not None and state["eta_at"]

    run.waiting = True  # the link dropped: no promise while nothing is moving
    assert run.seconds_left(now=1400.0) is None and run.to_dict()["eta_at"] is None
    run.waiting = False
    run.reset_estimate()  # a new connection starts its own measurement
    assert run.seconds_left(now=1500.0) is None


def test_the_page_can_listen_on_several_addresses(monkeypatch):
    monkeypatch.setattr(web, "tailscale_address", lambda: "100.64.0.9")
    assert web.resolve_hosts(["192.168.1.10"], True) == ["100.64.0.9", "192.168.1.10"]
    assert web.resolve_hosts(["10.0.0.1", "10.0.0.1"], False) == ["10.0.0.1"]
    assert web.resolve_hosts(None, False) == [web.DEFAULT_HOST]
    args = cli.build_parser().parse_args(["web", "install", "--tailscale", "--host", "192.168.1.10"])
    assert cli._web_arguments(args) == ["--tailscale", "--host", "192.168.1.10"]


# -- signing in ----------------------------------------------------------------------


def call(url: str, path: str, body: dict | None = None, cookie: str = ""):
    """A request that also hands back the response headers: (status, headers, body bytes)."""
    request = urllib.request.Request(url.rstrip("/") + path, method="POST" if body is not None else "GET")
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def sign_in(url: str, password: str) -> str:
    status, headers, _ = call(url, "/api/login", {"password": password})
    assert status == 200
    return headers["Set-Cookie"].split(";")[0]


def test_without_a_password_the_page_is_open_and_says_so(served):
    url, _ = served()
    assert b"/api/state" in get(url, "/")[2]
    assert state(url)["login"] is False


def test_with_a_password_nothing_is_shown_or_started_before_signing_in(served):
    webauth.set_password("correct horse")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _ = served(runner=runner)

    status, headers, body = call(url, "/")
    assert status == 200 and b"Sign in" in body and b"/api/state" not in body and b"Sam's iPhone" not in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    status, _, body = call(url, "/api/state")
    assert status == 401 and b"Sam's iPhone" not in body
    for path in ("/api/backup", "/api/cancel", "/api/scan"):
        assert call(url, path, {"udid": UDID})[0] == 401
    assert not runner.requests
    assert call(url, "/healthz")[0] == 200  # a monitor can still ask whether it is up

    status, headers, body = call(url, "/api/login", {"password": "wrong horse"})
    assert status == 401 and "Set-Cookie" not in headers and json.loads(body)["error"] == "Wrong password."


def test_the_right_password_signs_in_and_signing_out_ends_it(served):
    webauth.set_password("correct horse")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _ = served(runner=runner)

    status, headers, _ = call(url, "/api/login", {"password": "correct horse"})
    flags = headers["Set-Cookie"]
    assert status == 200 and "HttpOnly" in flags and "SameSite=Strict" in flags and "Path=/" in flags
    cookie = flags.split(";")[0]

    assert b"/api/state" in call(url, "/", cookie=cookie)[2]
    status, _, body = call(url, "/api/state", cookie=cookie)
    assert status == 200 and json.loads(body)["login"] is True
    wait_for(lambda: json.loads(call(url, "/api/state", cookie=cookie)[2])["devices"])
    assert call(url, "/api/backup", {"udid": UDID}, cookie=cookie)[0] == 200
    wait_for(lambda: runner.requests)

    status, headers, _ = call(url, "/api/logout", {})
    assert status == 200 and "Max-Age=0" in headers["Set-Cookie"]


def test_a_session_ends_with_time_tampering_or_a_new_password(served):
    webauth.set_password("correct horse")
    record = webauth.load()
    token = webauth.new_session(record, now=1000.0)
    assert webauth.session_valid(record, token, now=1000.0 + webauth.SESSION_SECONDS - 1)
    assert not webauth.session_valid(record, token, now=1000.0 + webauth.SESSION_SECONDS + 1)
    expires, rest = token.split(".", 1)
    assert not webauth.session_valid(record, f"{int(expires) + 10**6}.{rest}", now=1000.0)  # a later expiry, old signature
    for junk in ("", "x", "1.2.3", "é.é.é", "..", "9999999999.aa."):
        assert not webauth.session_valid(record, junk)

    url, _ = served()
    cookie = sign_in(url, "correct horse")
    assert call(url, "/api/state", cookie=cookie)[0] == 200
    webauth.set_password("another horse")  # no restart: the running page sees it at once
    assert call(url, "/api/state", cookie=cookie)[0] == 401
    assert call(url, "/api/login", {"password": "correct horse"})[0] == 401
    assert call(url, "/api/state", cookie=sign_in(url, "another horse"))[0] == 200

    assert webauth.clear_password() and not webauth.clear_password()
    assert call(url, "/api/state")[0] == 200


def test_guessing_is_slowed_down_per_address(served):
    now = [0.0]
    throttle = webauth.Throttle(clock=lambda: now[0])
    for _ in range(webauth.FREE_ATTEMPTS):
        assert throttle.wait_seconds("10.0.0.1") == 0
        throttle.failed("10.0.0.1")
    assert throttle.wait_seconds("10.0.0.1") == 2.0 and throttle.wait_seconds("10.0.0.2") == 0  # someone else is not locked out
    now[0] += 2.0
    assert throttle.wait_seconds("10.0.0.1") == 0
    for _ in range(20):
        throttle.failed("10.0.0.1")
    assert throttle.wait_seconds("10.0.0.1") == webauth.MAX_WAIT_SECONDS
    now[0] += webauth.FORGET_AFTER_SECONDS + 1
    assert throttle.wait_seconds("10.0.0.1") == 0
    throttle.failed("10.0.0.3")
    throttle.succeeded("10.0.0.3")
    assert throttle.wait_seconds("10.0.0.3") == 0
    for n in range(webauth.TRACKED_ADDRESSES + 50):
        throttle.failed(f"a{n}")
    assert len(throttle._failures) == webauth.TRACKED_ADDRESSES

    webauth.set_password("correct horse")
    url, app = served()
    for _ in range(webauth.FREE_ATTEMPTS):
        assert call(url, "/api/login", {"password": "nope"})[0] == 401
    status, headers, body = call(url, "/api/login", {"password": "correct horse"})  # even the right one has to wait
    assert status == 429 and int(headers["Retry-After"]) >= 1 and b"Try again in" in body


def test_the_password_is_stored_hashed_and_private():
    with pytest.raises(webauth.AuthError, match="at least 8"):
        webauth.set_password("short")
    assert not webauth.has_password()
    webauth.set_password("correct horse")
    path = paths.web_auth_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert "correct horse" not in path.read_text()
    record = webauth.load()
    assert webauth.password_matches(record, "correct horse")
    assert not webauth.password_matches(record, "correct horsf") and not webauth.password_matches(record, "")
    assert not webauth.password_matches(record, "x" * (webauth.MAX_PASSWORD_LENGTH + 1))
    path.write_text("{not json")
    assert webauth.load() is None  # an unreadable file switches the login off rather than locking the owner out


def test_web_password_command_sets_and_removes_it(monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("correct horse\n"))
    assert cli.main(["web", "password", "--stdin"]) == 0
    assert "Password set" in capsys.readouterr().out and webauth.password_matches(webauth.load(), "correct horse")
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli.main(["web", "password", "--stdin"]) != 0
    assert "at least 8" in capsys.readouterr().err and webauth.password_matches(webauth.load(), "correct horse")
    assert cli.main(["web", "password", "--remove"]) == 0 and not webauth.has_password()
    assert cli.main(["web", "password", "--remove"]) == 0 and "No password was set" in capsys.readouterr().out
