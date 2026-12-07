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

from matchstick import backup_job, cli, device, paths, schedule, systemd, web, webauth
from matchstick.backup_job import BackupOutcome
from matchstick.models import NETWORK, Device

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
        app = web.WebApp(runner=runner, discoverer=discoverer, scan_interval=kw.pop("scan_interval", 0.1),
                         measure_sizes=kw.pop("measure_sizes", False))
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
    monkeypatch.setattr("matchstick.settings.load", lambda: __import__("matchstick").settings.Settings(backup_dir=str(root)))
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
    from matchstick import settings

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
    from matchstick import settings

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
    assert 'ExecStart="/opt/venv/bin/python" "-m" "matchstick" "web" "serve" "--tailscale" "--port" "8787"' in unit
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


def sign_in(url: str, password: str, username: str = "") -> str:
    status, headers, _ = call(url, "/api/login", {"username": username, "password": password})
    assert status == 200
    return headers["Set-Cookie"].split(";")[0]


def seen(url: str, cookie: str) -> dict:
    status, _, body = call(url, "/api/state", cookie=cookie)
    assert status == 200
    return json.loads(body)


async def two_wifi_devices() -> device.Discovery:
    found = [
        Device(udid=UDID, connection=NETWORK, via=device.VIA_MOBDEV2, name="Sam's iPhone", paired=True, transports=[NETWORK]),
        Device(udid=OTHER, connection=NETWORK, via=device.VIA_MOBDEV2, name="Kitchen iPad", paired=True, transports=[NETWORK]),
    ]
    return device.Discovery(devices=found, wifi_scanned=True)


def test_without_a_password_the_page_is_open_and_says_so(served):
    url, _ = served()
    assert b"/api/state" in get(url, "/")[2]
    shown = state(url)
    assert shown["login"] is False and shown["account"] is None and shown["accounts"] is None


def test_with_a_password_nothing_is_shown_or_started_before_signing_in(served):
    webauth.set_password("correct horse")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _ = served(runner=runner)

    status, headers, body = call(url, "/")
    assert status == 200 and b"Sign in" in body and b"/api/state" not in body and b"Sam's iPhone" not in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    status, _, body = call(url, "/api/state")
    assert status == 401 and b"Sam's iPhone" not in body
    for path in ("/api/backup", "/api/cancel", "/api/scan", "/api/accounts", "/api/password"):
        assert call(url, path, {"udid": UDID})[0] == 401
    assert not runner.requests
    assert call(url, "/healthz")[0] == 200  # a monitor can still ask whether it is up

    status, headers, body = call(url, "/api/login", {"password": "wrong horse"})
    assert status == 401 and "Set-Cookie" not in headers and json.loads(body)["error"] == "Wrong name or password."
    assert call(url, "/api/login", {"username": "nobody", "password": "correct horse"})[0] == 401


def test_the_right_password_signs_in_and_signing_out_ends_it(served):
    webauth.set_password("correct horse")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _ = served(runner=runner)

    status, headers, _ = call(url, "/api/login", {"password": "correct horse"})  # no name means the admin
    flags = headers["Set-Cookie"]
    assert status == 200 and "HttpOnly" in flags and "SameSite=Strict" in flags and "Path=/" in flags
    cookie = flags.split(";")[0]
    assert sign_in(url, "correct horse", "Admin ")  # names are not case-sensitive

    assert b"/api/state" in call(url, "/", cookie=cookie)[2]
    shown = seen(url, cookie)
    assert shown["login"] is True and (shown["account"]["name"], shown["account"]["admin"]) == ("admin", True)
    wait_for(lambda: seen(url, cookie)["devices"])
    assert call(url, "/api/backup", {"udid": UDID}, cookie=cookie)[0] == 200
    wait_for(lambda: runner.requests)

    status, headers, _ = call(url, "/api/logout", {})
    assert status == 200 and "Max-Age=0" in headers["Set-Cookie"]


def test_a_session_ends_with_time_tampering_or_a_new_password(served):
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    book = webauth.load()
    admin, sam = book.get("admin"), book.get("sam")
    token = webauth.new_session(book, admin, now=1000.0)
    assert webauth.session_account(book, token, now=1000.0 + webauth.SESSION_SECONDS - 1) == admin
    assert webauth.session_account(book, token, now=1000.0 + webauth.SESSION_SECONDS + 1) is None
    expires, rest = token.split(".", 1)
    assert webauth.session_account(book, f"{int(expires) + 10**6}.{rest}", now=1000.0) is None  # a later expiry, old signature
    sams = webauth.new_session(book, sam, now=1000.0)
    assert webauth.session_account(book, sams.replace(".sam.", ".admin."), now=1000.0) is None  # no promoting yourself
    for junk in ("", "x", "1.2.3", "é.é.é.é", "...", "9999999999.admin.aa.", "9999999999.ghost.aa.bb"):
        assert webauth.session_account(book, junk) is None

    url, _ = served()
    cookie, sams_cookie = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam")
    assert call(url, "/api/state", cookie=cookie)[0] == 200
    webauth.set_password("another horse")  # no restart: the running page sees it at once
    assert call(url, "/api/state", cookie=cookie)[0] == 401
    assert call(url, "/api/state", cookie=sams_cookie)[0] == 200  # only the admin's sessions ended
    assert call(url, "/api/login", {"password": "correct horse"})[0] == 401
    assert call(url, "/api/state", cookie=sign_in(url, "another horse"))[0] == 200
    webauth.remove_account("sam")
    assert call(url, "/api/state", cookie=sams_cookie)[0] == 401

    assert webauth.clear() and not webauth.clear()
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


def test_passwords_are_stored_hashed_and_private():
    with pytest.raises(webauth.AuthError, match="at least 8"):
        webauth.set_password("short")
    assert not webauth.has_password()
    webauth.set_password("correct horse")
    path = paths.web_accounts_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert "correct horse" not in path.read_text()
    admin = webauth.load().get("admin")
    assert admin.admin and webauth.password_matches(admin, "correct horse")
    assert not webauth.password_matches(admin, "correct horsf") and not webauth.password_matches(admin, "")
    assert not webauth.password_matches(admin, "x" * (webauth.MAX_PASSWORD_LENGTH + 1))


def test_a_damaged_accounts_file_keeps_everyone_out_until_the_admin_password_is_set_again(served):
    webauth.set_password("correct horse")
    paths.web_accounts_file().write_text("{not json")
    url, _ = served()
    assert webauth.has_password() and call(url, "/api/state")[0] == 401
    assert call(url, "/api/login", {"password": "correct horse"})[0] == 401
    webauth.set_password("fresh password")
    assert call(url, "/api/state", cookie=sign_in(url, "fresh password"))[0] == 200


def test_the_single_password_of_an_earlier_version_becomes_the_admin_account():
    import hashlib

    salt, secret = b"s" * 16, b"k" * 32
    digest = hashlib.scrypt(b"correct horse", salt=salt, n=2**14, r=8, p=1, dklen=32)
    old = paths.web_auth_file()
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps({"salt": salt.hex(), "hash": digest.hex(), "n": 2**14, "r": 8, "p": 1, "secret": secret.hex()}))

    book = webauth.load()
    assert list(book.accounts) == ["admin"] and webauth.check_login(book, "", "correct horse").admin
    webauth.add_account("sam", "sams password")  # the first change writes the new file and retires the old one
    assert paths.web_accounts_file().exists() and not old.exists()
    assert webauth.check_login(webauth.load(), "admin", "correct horse") is not None


def test_accounts_have_rules_and_the_admin_account_stays():
    with pytest.raises(webauth.AuthError, match="admin password first"):
        webauth.add_account("sam", "sams password")
    webauth.set_password("correct horse")
    webauth.add_account("Sam", "sams password")
    for bad in ("", "has space", "dot.ted", "-dash", "x" * 33):
        with pytest.raises(webauth.AuthError, match="account name"):
            webauth.add_account(bad, "some password")
    with pytest.raises(webauth.AuthError, match="already"):
        webauth.add_account("sam", "another password")
    with pytest.raises(webauth.AuthError, match="cannot be removed"):
        webauth.remove_account("admin")
    with pytest.raises(webauth.AuthError, match="no account"):
        webauth.set_password("some password", "ghost")
    with pytest.raises(webauth.AuthError, match="no account"):
        webauth.assign(UDID, "ghost")

    webauth.assign(UDID, "sam")
    webauth.assign(OTHER, "sam")
    webauth.add_account("kim", "kims password")
    webauth.assign(UDID.replace("-", ""), "kim")  # one owner at most, however the identifier is written
    book = webauth.load()
    assert book.owner_of(UDID) == "kim" and book.owner_of(OTHER) == "sam" and len(book.get("kim").devices) == 1
    assert book.get("kim").may_use(UDID) and not book.get("sam").may_use(UDID) and book.get("admin").may_use(UDID)
    assert webauth.unassign(UDID) and not webauth.unassign(UDID)
    webauth.set_password("sams new password", "sam")
    assert webauth.load().get("sam").devices == (OTHER,)  # a new password keeps the devices
    webauth.remove_account("sam")
    assert webauth.load().owner_of(OTHER) == ""


def test_an_account_sees_and_backs_up_only_its_own_devices(served, make_backup, root, monkeypatch):
    monkeypatch.setattr("matchstick.settings.load", lambda: __import__("matchstick").settings.Settings(backup_dir=str(root)))
    make_backup(UDID, name="Sam's iPhone")
    make_backup(OTHER, name="Kitchen iPad")
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.add_account("kim", "kims password")
    webauth.assign(UDID, "sam")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"), hold=True)
    url, _ = served(runner=runner, discoverer=two_wifi_devices)
    admin, sam, kim = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam"), sign_in(url, "kims password", "kim")
    wait_for(lambda: len(seen(url, admin)["devices"]) == 2)

    as_admin = seen(url, admin)
    assert {d["name"]: d["owner"] for d in as_admin["devices"]} == {"Sam's iPhone": "sam", "Kitchen iPad": ""}
    assert [a["name"] for a in as_admin["accounts"]] == ["admin", "kim", "sam"]
    assert as_admin["accounts"][2]["devices"] == [{"udid": UDID, "name": "Sam's iPhone"}]

    as_sam = seen(url, sam)
    assert [d["name"] for d in as_sam["devices"]] == ["Sam's iPhone"] and as_sam["devices"][0]["owner"] is None
    assert as_sam["accounts"] is None and (as_sam["account"]["name"], as_sam["account"]["admin"]) == ("sam", False)
    assert "Kitchen iPad" not in json.dumps(as_sam)
    assert seen(url, kim)["devices"] == []

    status, _, body = call(url, "/api/backup", {"udid": OTHER}, cookie=sam)
    assert status == 403 and b"does not belong" in body and not runner.requests
    assert call(url, "/api/backup", {"udid": UDID}, cookie=kim)[0] == 403
    assert call(url, "/api/backup", {"udid": UDID}, cookie=sam)[0] == 200
    assert runner.started.wait(5)

    as_kim = seen(url, kim)  # somebody else's backup: only that the server is busy
    assert as_kim["run"] is None and as_kim["busy_elsewhere"] is True and "Sam" not in json.dumps(as_kim)
    assert seen(url, sam)["run"]["name"] == "Sam's iPhone" and seen(url, sam)["busy_elsewhere"] is False
    status, _, body = call(url, "/api/cancel", {}, cookie=kim)
    assert status == 409 and b"not of one of your devices" in body and not runner.cancelled.is_set()
    assert call(url, "/api/cancel", {}, cookie=sam)[0] == 200
    assert runner.cancelled.wait(5)
    wait_for(lambda: seen(url, sam)["run"]["active"] is False)
    after = seen(url, kim)  # the finished run is still nobody else's business
    assert after["run"] is None and after["busy_elsewhere"] is False and after["history"] == []
    assert seen(url, admin)["run"]["name"] == "Sam's iPhone"


def test_only_an_admin_changes_accounts_from_the_page(served):
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    url, _ = served(discoverer=two_wifi_devices)
    admin, sam = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam")

    status, _, body = call(url, "/api/accounts", {"action": "add", "name": "kim", "password": "kims password"}, cookie=sam)
    assert status == 403 and webauth.load().get("kim") is None
    assert call(url, "/api/accounts", {"action": "assign", "udid": UDID, "name": "sam"}, cookie=sam)[0] == 403

    def manage(**body):
        status, _, raw = call(url, "/api/accounts", body, cookie=admin)
        return status, json.loads(raw)

    assert manage(action="add", name="kim", password="kims password")[0] == 200
    assert manage(action="add", name="kim", password="kims password") == (409, {"error": "There is already an account called 'kim'."})
    assert manage(action="add", name="lee", password="short")[0] == 409
    assert manage(action="assign", udid=UDID, name="kim")[0] == 200 and webauth.load().owner_of(UDID) == "kim"
    assert manage(action="assign", udid="not a device", name="kim")[0] == 409
    assert manage(action="unassign", udid=UDID)[0] == 200 and webauth.load().owner_of(UDID) == ""
    assert manage(action="password", name="kim", password="kims new password")[0] == 200
    assert call(url, "/api/state", cookie=sign_in(url, "kims new password", "kim"))[0] == 200
    assert manage(action="remove", name="admin")[0] == 409 and manage(action="nonsense")[0] == 400
    assert manage(action="remove", name="kim")[0] == 200 and webauth.load().get("kim") is None

    assert manage(action="add", name="boss", password="boss password", admin=True)[0] == 200
    boss = sign_in(url, "boss password", "boss")
    assert seen(url, boss)["accounts"] is not None
    assert call(url, "/api/accounts", {"action": "remove", "name": "boss"}, cookie=boss)[0] == 409  # not yourself


def test_anyone_signed_in_can_change_their_own_password(served):
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    url, _ = served()
    sam = sign_in(url, "sams password", "sam")

    status, _, body = call(url, "/api/password", {"current": "wrong", "new": "sams new password"}, cookie=sam)
    assert status == 403 and call(url, "/api/state", cookie=sam)[0] == 200
    assert call(url, "/api/password", {"current": "sams password", "new": "short"}, cookie=sam)[0] == 409
    status, headers, _ = call(url, "/api/password", {"current": "sams password", "new": "sams new password"}, cookie=sam)
    assert status == 200
    assert call(url, "/api/state", cookie=sam)[0] == 401  # the old session ended...
    assert call(url, "/api/state", cookie=headers["Set-Cookie"].split(";")[0])[0] == 200  # ...this browser got a new one
    assert sign_in(url, "sams new password", "sam") and call(url, "/api/login", {"username": "sam", "password": "sams password"})[0] == 401


def test_web_password_command_sets_and_removes_the_admin_password(monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("correct horse\n"))
    assert cli.main(["web", "password", "--stdin"]) == 0
    assert "Password set" in capsys.readouterr().out and webauth.check_login(webauth.load(), "admin", "correct horse")
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli.main(["web", "password", "--stdin"]) != 0
    assert "at least 8" in capsys.readouterr().err and webauth.check_login(webauth.load(), "admin", "correct horse")

    monkeypatch.setattr("sys.stdin", io.StringIO("sams password\n"))
    assert cli.main(["web", "account", "add", "sam", "--stdin"]) == 0
    assert cli.main(["web", "password", "--remove"]) != 0  # other accounts exist: say so, remove nothing
    assert "sam" in capsys.readouterr().err and webauth.load().get("sam") is not None
    assert cli.main(["web", "account", "remove", "sam"]) == 0
    assert cli.main(["web", "password", "--remove"]) == 0 and not webauth.has_password()
    assert cli.main(["web", "password", "--remove"]) == 0 and "No password was set" in capsys.readouterr().out


def test_web_account_commands(monkeypatch, capsys, make_backup, root):
    import io

    monkeypatch.setattr("matchstick.settings.load", lambda: __import__("matchstick").settings.Settings(backup_dir=str(root)))
    make_backup(UDID, name="Sam's iPhone")
    webauth.set_password("correct horse")
    monkeypatch.setattr("sys.stdin", io.StringIO("sams password\n"))
    assert cli.main(["web", "account", "add", "sam", "--stdin"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("boss password\n"))
    assert cli.main(["web", "account", "add", "boss", "--admin", "--stdin"]) == 0
    assert webauth.load().get("boss").admin and not webauth.load().get("sam").admin

    assert cli.main(["web", "account", "assign", "sam", "Sam's iPhone"]) == 0  # by name, as everywhere else
    assert webauth.load().owner_of(UDID) == "sam"
    capsys.readouterr()
    assert cli.main(["web", "account", "list"]) == 0
    out = capsys.readouterr().out
    assert "admin" in out and "boss" in out and "sam" in out and "Sam's iPhone" in out

    monkeypatch.setattr("sys.stdin", io.StringIO("sams new password\n"))
    assert cli.main(["web", "account", "password", "sam", "--stdin"]) == 0
    assert webauth.check_login(webauth.load(), "sam", "sams new password")
    assert cli.main(["web", "account", "unassign", UDID]) == 0 and webauth.load().owner_of(UDID) == ""
    assert cli.main(["web", "account", "remove", "ghost"]) != 0
    assert cli.main(["web", "account", "remove", "admin"]) != 0
    assert cli.main(["web", "account", "remove", "sam"]) == 0 and webauth.load().get("sam") is None


# -- where backups are kept, and how much of it an account may use -----------------------


def use_root(monkeypatch, root):
    """Settings that live in memory for one test, starting at ``root``; returns the holder."""
    held = {"config": __import__("matchstick").settings.Settings(backup_dir=str(root))}
    monkeypatch.setattr("matchstick.settings.load", lambda: held["config"])
    monkeypatch.setattr("matchstick.settings.save", lambda config: held.update(config=config))
    return held


def test_only_an_admin_sees_or_changes_where_backups_are_kept(served, make_backup, root, tmp_path, monkeypatch):
    held = use_root(monkeypatch, root)
    make_backup(UDID, "Sam's iPhone")
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.assign(UDID, "sam")
    url, app = served()
    admin, sam = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam")
    wait_for(lambda: seen(url, sam)["devices"])

    as_admin = seen(url, admin)
    assert as_admin["backup_dir"] == str(root) and as_admin["free_space"] and as_admin["storage_editable"] is True
    assert as_admin["devices"][0]["backup"]["path"] == str(root / UDID)
    as_sam = seen(url, sam)
    assert as_sam["backup_dir"] is None and as_sam["free_space"] is None and as_sam["storage_editable"] is False
    assert as_sam["devices"][0]["backup"]["path"] is None and str(root) not in json.dumps(as_sam)

    elsewhere = tmp_path / "bigger drive" / "backups"
    assert call(url, "/api/storage", {"path": str(elsewhere)}, cookie=sam)[0] == 403
    assert held["config"].backup_dir == str(root)
    for bad in ("", "relative/folder"):
        assert call(url, "/api/storage", {"path": bad}, cookie=admin)[0] == 409
    blocker = tmp_path / "a file"
    blocker.write_text("x")
    assert call(url, "/api/storage", {"path": str(blocker)}, cookie=admin)[0] == 409

    status, _, body = call(url, "/api/storage", {"path": str(elsewhere)}, cookie=admin)
    assert status == 200 and str(elsewhere) in json.loads(body)["message"] and elsewhere.is_dir()
    assert held["config"].backup_dir == str(elsewhere) and seen(url, admin)["backup_dir"] == str(elsewhere)
    assert seen(url, admin)["devices"][0]["backup"] is None  # the old backups are not moved


def test_the_storage_location_cannot_change_during_a_backup_or_without_a_login(served, root, tmp_path, monkeypatch):
    held = use_root(monkeypatch, root)
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"), hold=True)
    url, _ = served(runner=runner)
    assert call(url, "/api/storage", {"path": str(tmp_path / "x")})[0] == 409  # an open page is nobody's admin
    webauth.set_password("correct horse")
    admin = sign_in(url, "correct horse")
    wait_for(lambda: seen(url, admin)["devices"])
    assert call(url, "/api/backup", {"udid": UDID}, cookie=admin)[0] == 200 and runner.started.wait(5)
    status, _, body = call(url, "/api/storage", {"path": str(tmp_path / "x")}, cookie=admin)
    assert status == 409 and b"A backup is running" in body and held["config"].backup_dir == str(root)


def test_a_failed_run_does_not_tell_an_ordinary_account_where_backups_are_kept(served, root, monkeypatch):
    use_root(monkeypatch, root)
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.assign(UDID, "sam")
    failure = BackupOutcome(ok=False, title="Backup Folder Not Accessible", message=f"Cannot write {root}/x", details=str(root))
    url, _ = served(runner=ScriptedRunner(failure))
    admin, sam = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam")
    wait_for(lambda: seen(url, sam)["devices"])
    assert call(url, "/api/backup", {"udid": UDID}, cookie=sam)[0] == 200
    wait_for(lambda: seen(url, sam)["run"]["active"] is False)
    told = seen(url, sam)["run"]
    assert str(root) not in json.dumps(told) and told["message"] == "Cannot write the backup storage/x"
    assert seen(url, admin)["run"]["details"] == str(root)


def test_an_account_at_its_quota_cannot_start_another_backup(served, make_backup, root, monkeypatch):
    use_root(monkeypatch, root)
    make_backup(UDID, "Sam's iPhone", payload_bytes=40_000)
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.assign(UDID, "sam")
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"))
    url, _ = served(runner=runner, measure_sizes=True)
    admin, sam = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam")
    wait_for(lambda: seen(url, sam)["account"]["used_known"] and seen(url, sam)["devices"])
    used = seen(url, sam)["account"]["used"]
    assert used >= 40_000 and seen(url, sam)["account"]["quota"] is None

    def manage(cookie, **body):
        status, _, raw = call(url, "/api/accounts", body, cookie=cookie)
        return status, json.loads(raw)

    assert manage(sam, action="quota", name="sam", quota=10**12)[0] == 403  # not your own quota either
    for bad in (0, -5, "lots", True):
        assert manage(admin, action="quota", name="sam", quota=bad)[0] == 409
    assert manage(admin, action="quota", name="ghost", quota=1000)[0] == 409
    assert manage(admin, action="quota", name="sam", quota=30_000) == (200, {"ok": True, "message": "'sam' may now use 30.0 KB of storage."})

    as_admin = seen(url, admin)
    assert [(a["name"], a["quota"], a["used"]) for a in as_admin["accounts"]] == [("admin", None, 0), ("sam", 30_000, used)]
    assert seen(url, sam)["account"]["quota"] == 30_000
    status, _, body = call(url, "/api/backup", {"udid": UDID}, cookie=sam)
    assert status == 409 and b"of its 30.0 KB of storage" in body and not runner.requests
    assert call(url, "/api/backup", {"udid": UDID}, cookie=admin)[0] == 409  # the quota is the account's, whoever asks

    assert manage(admin, action="quota", name="sam", quota=None)[0] == 200 and webauth.load().get("sam").quota is None
    assert call(url, "/api/backup", {"udid": UDID}, cookie=sam)[0] == 200


def test_a_running_backup_is_stopped_when_its_account_really_goes_over_quota(served, make_backup, root, monkeypatch):
    use_root(monkeypatch, root)
    folder = make_backup(UDID, "Sam's iPhone", payload_bytes=1_000)
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.assign(UDID, "sam")
    webauth.set_quota("sam", 50_000)
    written = [0]
    monkeypatch.setattr(web, "QUOTA_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(web, "process_written", lambda pid: written[0])
    runner = ScriptedRunner(BackupOutcome(ok=True, title="Backup Complete", message="Backup complete"), hold=True)
    url, _ = served(runner=runner, measure_sizes=True)
    sam = sign_in(url, "sams password", "sam")
    wait_for(lambda: seen(url, sam)["account"]["used_known"] and seen(url, sam)["devices"])
    assert call(url, "/api/backup", {"udid": UDID}, cookie=sam)[0] == 200 and runner.started.wait(5)

    written[0] = 80_000  # an incremental backup replacing files: much written, nothing more on disk
    time.sleep(0.4)
    assert seen(url, sam)["run"]["active"] is True and not runner.cancelled.is_set()

    (folder / "new files").write_bytes(b"x" * 80_000)
    written[0] = 170_000
    wait_for(lambda: seen(url, sam)["run"]["active"] is False)
    stopped = seen(url, sam)["run"]
    assert runner.cancelled.is_set() and stopped["title"] == "Storage Quota Reached" and stopped["cancelled"] is False
    assert "storage quota of 50.0 KB" in stopped["message"] and (folder / "new files").exists()  # what was saved is kept

    def refused():
        status, _, body = call(url, "/api/backup", {"udid": UDID}, cookie=sam)
        return status == 409 and b"of its 50.0 KB of storage" in body

    wait_for(refused)


def test_quotas_are_kept_with_the_account(monkeypatch, capsys):
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.assign(UDID, "sam")
    for bad in (0, -1, 1.5, True, "1"):
        with pytest.raises(webauth.AuthError, match="greater than zero"):
            webauth.set_quota("sam", bad)
    with pytest.raises(webauth.AuthError, match="no account"):
        webauth.set_quota("ghost", 1000)
    webauth.set_quota("sam", 200 * 10**9)
    webauth.set_password("sams new password", "sam")  # a new password keeps the quota and the devices
    sam = webauth.load().get("sam")
    assert sam.quota == 200 * 10**9 and sam.devices == (UDID,)

    assert cli.main(["web", "account", "quota", "sam", "1.5T"]) == 0 and webauth.load().get("sam").quota == 1500 * 10**9
    assert "1.5 TB" in capsys.readouterr().out
    assert cli.main(["web", "account", "list"]) == 0 and "storage quota: 1.5 TB" in capsys.readouterr().out
    assert cli.main(["web", "account", "quota", "sam", "plenty"]) != 0 and webauth.load().get("sam").quota == 1500 * 10**9
    assert cli.main(["web", "account", "quota", "sam", "none"]) == 0 and webauth.load().get("sam").quota is None


def test_pictures_of_a_device_go_only_to_who_may_see_it(served, monkeypatch):
    from matchstick import homescreen

    homescreen.save(UDID, [], [], b"\x89PNG wallpaper", {"com.example.app": b"\x89PNG icon"})
    icon = homescreen.icon_name("com.example.app")
    folder = homescreen.images_dir()
    folder.mkdir(parents=True)
    (folder / "iPhone14,5.png").write_bytes(b"\x89PNG body")
    webauth.set_password("correct horse")
    webauth.add_account("sam", "sams password")
    webauth.add_account("kim", "kims password")
    webauth.assign(UDID, "sam")
    url, _ = served()
    admin, sam, kim = sign_in(url, "correct horse"), sign_in(url, "sams password", "sam"), sign_in(url, "kims password", "kim")
    wait_for(lambda: seen(url, sam)["devices"])

    shown = seen(url, sam)["devices"][0]
    assert shown["screen"]["wallpaper"] is True and shown["image"] == {"stamp": shown["image"]["stamp"], "screen": None}
    for cookie in (sam, admin):
        status, headers, body = call(url, f"/api/picture/{UDID}/wallpaper?v=1", cookie=cookie)
        assert status == 200 and body == b"\x89PNG wallpaper" and headers["Content-Type"] == "image/png"
        assert headers["Cache-Control"].startswith("private")
        assert call(url, f"/api/picture/{UDID}/{icon}", cookie=cookie)[2] == b"\x89PNG icon"
        assert call(url, f"/api/picture/{UDID}/body", cookie=cookie)[2] == b"\x89PNG body"
    for path in (f"/api/picture/{UDID}/wallpaper", f"/api/picture/{UDID}/{icon}", f"/api/picture/{UDID}/body"):
        assert call(url, path, cookie=kim)[0] == 404  # not hers: as if it were not there
        assert call(url, path)[0] == 401
    for path in (f"/api/picture/{UDID}/layout.json", f"/api/picture/{UDID}/..%2Fx", f"/api/picture/{UDID}", "/api/picture/x/wallpaper",
                 f"/api/picture/{OTHER}/wallpaper", f"/api/picture/{UDID}/wallpaper/extra"):
        assert call(url, path, cookie=admin)[0] == 404, path
