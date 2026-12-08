"""Run the web page's own JavaScript against a stand-in for the browser.

There is no browser in the test environment, but Qt ships a JavaScript engine. It predates
``async``/``await``, so those two words are stripped and the stand-in ``fetch`` answers at once;
everything else is the script exactly as it is served. This catches what the HTTP tests cannot:
a typo in the page, a field the script expects and the server does not send, a button that posts
the wrong thing.
"""

from __future__ import annotations

import json
import re

import pytest

from matchstick import web

QtQml = pytest.importorskip("PySide6.QtQml")
QtCore = pytest.importorskip("PySide6.QtCore")

from conftest import OTHER, UDID  # noqa: E402

BROWSER = r"""
var posts = [], reloaded = false, serverState = null, elements = {}, answer = { status: 200, ok: true, body: { message: 'ok' } };
function Node(tag) {
  this.tag = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.hidden = false;
  this.textContent = ''; this.className = ''; this.value = ''; this.checked = false; this.disabled = false;
  this.classList = { add: function () {}, remove: function () {} }; this.style = {};
}
Node.prototype.append = function () { for (var i = 0; i < arguments.length; i++) this.children.push(arguments[i]); };
Node.prototype.replaceChildren = function () { this.children = Array.prototype.slice.call(arguments); };
Node.prototype.setAttribute = function (k, v) { this.attrs[k] = v; if (k === 'value') this.value = v; };
Node.prototype.addEventListener = function (k, f) { this.listeners[k] = f; };
Node.prototype.select = function () {};
Node.prototype.remove = function () {};
Node.prototype.contains = function (other) {
  if (other === this) return true;
  for (var i = 0; i < this.children.length; i++) if (typeof this.children[i] !== 'string' && this.children[i].contains(other)) return true;
  return false;
};
// What a browser would hand back as the element's markup: enough of it to tell two drawings apart.
Object.defineProperty(Node.prototype, 'outerHTML', { get: function () {
  var kids = this.children.map(function (k) { return typeof k === 'string' ? k : k.outerHTML; }).join('');
  return '<' + this.tag + ' ' + JSON.stringify([this.attrs, this.className, this.textContent, this.hidden, this.style.cssText || '']) + '>' + kids;
} });
function byId(id) { if (!elements[id]) { elements[id] = new Node(id); elements[id].id = id; } return elements[id]; }
var copied = [], timers = [], selection = null, canCopy = true;
var navigator = {}, window = { isSecureContext: false };
var document = {
  hidden: false,
  createElement: function (tag) {
    var node = new Node(tag);
    if (tag === 'select') Object.defineProperty(node, 'value', { get: function () { return this.children.length ? this.children[0].value : ''; } });
    return node;
  },
  createElementNS: function (space, tag) { return new Node(tag); },
  querySelector: function (selector) { return byId(selector.replace('#', '')); },
  getElementById: byId,
  addEventListener: function () {},
  body: new Node('body'),
  getSelection: function () { return selection; },
  execCommand: function (what) { if (what === 'copy' && canCopy) { copied.push(document.body.children[document.body.children.length - 1].value); return true; } return false; },
};
var location = { reload: function () { reloaded = true; } };
function setInterval() {} function setTimeout(f) { timers.push(f); } function clearTimeout() {}
function confirm() { return true; }
function fetch(path, options) {
  if (options && options.method === 'POST') {
    posts.push([path, JSON.parse(options.body)]);
    return { status: answer.status, ok: answer.ok, json: function () { return answer.body; } };
  }
  return { status: 200, ok: true, json: function () { return serverState; } };
}
function text(node) {
  if (typeof node === 'string') return node;
  var out = node.textContent || '';
  if (node.attrs && node.attrs.placeholder) out += ' [' + node.attrs.placeholder + ']';
  for (var i = 0; i < node.children.length; i++) out += ' ' + text(node.children[i]);
  return out;
}
function find(node, tag, label, found) {
  found = found || [];
  if (typeof node === 'string') return found;
  if (node.tag === tag && (label === undefined || text(node).indexOf(label) >= 0)) found.push(node);
  for (var i = 0; i < node.children.length; i++) find(node.children[i], tag, label, found);
  return found;
}
"""


class Page:
    """One of the two pages, loaded into the engine with a pretend server behind it."""

    def __init__(self, html: str, state: dict | None = None) -> None:
        self._app = QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])
        self.engine = QtQml.QJSEngine()
        self.run(BROWSER)
        self.run(f"serverState = {json.dumps(state)};")
        script = re.search(r'<script nonce="__NONCE__">(.*?)</script>', html, re.S).group(1)
        self.run(re.sub(r"\b(async|await)\s+", "", script))

    def run(self, code: str):
        result = self.engine.evaluate(code)
        assert not result.isError(), f"line {result.property('lineNumber').toInt()}: {result.toString()}"
        return result.toVariant()

    def text(self, element: str) -> str:
        return self.run(f"text(byId({json.dumps(element)}))")

    def hidden(self, element: str) -> bool:
        return bool(self.run(f"byId({json.dumps(element)}).hidden"))

    def click(self, element: str, label: str, nth: int = 0) -> None:
        self.run(f"find(byId({json.dumps(element)}), 'button', {json.dumps(label)})[{nth}].listeners.click();")

    def type(self, element: str, placeholder: str, value: str, nth: int = 0) -> None:
        self.run(
            f"find(byId({json.dumps(element)}), 'input').filter(function (n) {{ return (n.attrs.placeholder || '')"
            f".indexOf({json.dumps(placeholder)}) >= 0; }})[{nth}].value = {json.dumps(value)};"
        )

    def posts(self) -> list:
        return json.loads(self.run("(function () { var p = JSON.stringify(posts); posts = []; return p; })()"))


def a_device(udid: str, name: str, owner=None, **more) -> dict:
    return {
        "udid": udid, "name": name, "model": "iPhone 13", "ios_version": "18.5", "visible": True, "routes": ["Wi-Fi"],
        "address": "192.168.1.42", "paired": True, "trusted": True, "wifi_enabled": True, "will_encrypt": False, "note": "",
        "busy": False, "owner": owner, "incomplete": False, "schedule": None, "product_type": "iPhone14,5",
        "last_seen": "2026-01-01T11:00:00+00:00", "screen": None, "image": None,
        "details": {"serial": "F2LXXXXXXX", "battery": "81", "charging": "yes", "capacity": "128000000000",
                    "free": "32000000000", "build": "22F76", "model_number": "MLPG3", "region": "X/A"},
        "backup": {"date": "2026-01-01T10:00:00+00:00", "size": 1000, "encrypted": False, "full": True, "apps": 3, "path": "/b"},
        **more,
    }


USED_NOTHING = {"quota": None, "used": 0, "used_known": True}


def a_state(**more) -> dict:
    return {
        "version": "0", "host": "server", "now": "2026-01-01T12:00:00+00:00", "backup_dir": "/backups", "backup_dir_warning": "",
        "free_space": 5_000_000_000, "devices": [], "scanning": False, "scanned": True, "scan_error": "", "run": None,
        "busy_elsewhere": False, "history": [], "schedule_log": [], "notify_command": True, "login": False, "account": None,
        "accounts": None, "storage_editable": False, **more,
    }


def admin_state() -> dict:
    return a_state(
        login=True, account={"name": "admin", "admin": True, **USED_NOTHING}, storage_editable=True,
        devices=[a_device(UDID, "Sam's iPhone", owner="sam"), a_device(OTHER, "Kitchen iPad", owner="")],
        accounts=[
            {"name": "admin", "admin": True, "devices": [], **USED_NOTHING},
            {"name": "sam", "admin": False, "devices": [{"udid": UDID, "name": "Sam's iPhone"}],
             "quota": 200 * 10**9, "used": 120 * 10**9, "used_known": True},
        ],
    )


def test_the_open_page_draws_devices_and_no_account_sections():
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone")]))
    assert "Sam's iPhone" in page.text("devices") and "Back up now" in page.text("devices")
    assert page.hidden("account") and page.hidden("admin") and page.hidden("logout")
    page.click("devices", "Back up now")
    assert page.posts() == [["/api/backup", {"udid": UDID, "mode": "auto", "route": "wifi"}]]


def test_the_admin_manages_accounts_from_the_page():
    page = Page(web.PAGE, admin_state())
    assert not page.hidden("account") and not page.hidden("admin") and not page.hidden("logout")
    assert "Account sam" in page.text("devices") and "Account none" in page.text("devices")
    listed = page.text("accounts")
    assert "sam" in listed and "Sam's iPhone" in listed and "Add an account" in listed

    page.click("accounts", "Take away")
    assert page.posts() == [["/api/accounts", {"action": "unassign", "udid": UDID}]]
    page.click("accounts", "Give this device", nth=1)  # on sam's card: the only device that is not sam's
    assert page.posts() == [["/api/accounts", {"action": "assign", "udid": OTHER, "name": "sam"}]]
    page.type("accounts", "New password for sam", "sams new password")
    page.click("accounts", "Set password", nth=1)
    assert page.posts() == [["/api/accounts", {"action": "password", "name": "sam", "password": "sams new password"}]]
    page.click("accounts", "Remove account")  # only sam has the button: not admin, not yourself
    assert page.posts() == [["/api/accounts", {"action": "remove", "name": "sam"}]]

    page.type("accounts", "Name (small letters", "kim")
    page.type("accounts", "Password (8 characters", "kims password")
    page.click("accounts", "Add account")
    assert page.posts() == [["/api/accounts", {"action": "add", "name": "kim", "password": "kims password", "admin": False}]]

    page.type("me", "Current password", "old one")
    page.type("me", "New password", "new password")
    page.click("me", "Change password")
    assert page.posts() == [["/api/password", {"current": "old one", "new": "new password"}]]


def test_an_ordinary_account_sees_its_devices_and_no_account_management():
    kim = {"name": "kim", "admin": False, "quota": 50 * 10**9, "used": 20 * 10**9, "used_known": False}
    state = a_state(login=True, account=kim, busy_elsewhere=True, backup_dir=None, free_space=None)
    page = Page(web.PAGE, state)
    assert page.hidden("storage") and "/backups" not in page.text("folder")
    assert page.text("usage") == "Storage: 20.0 GB or more (still measuring) of 50.0 GB used"
    assert "No device belongs to your account yet" in page.text("devices")
    assert "backing up another device" in page.text("scan")
    assert not page.hidden("account") and page.hidden("admin") and "kim" in page.text("me")
    assert page.text("accounts").strip() == ""

    state["devices"] = [a_device(UDID, "Kim's iPhone")]
    page = Page(web.PAGE, state)
    assert "Kim's iPhone" in page.text("devices") and "Account" not in page.text("devices")
    assert page.run("find(byId('devices'), 'button', 'Back up now')[0].attrs.disabled") == ""  # waits for the other backup


def test_a_signed_out_answer_sends_the_browser_back_to_the_sign_in_page():
    page = Page(web.PAGE, admin_state())
    page.run("answer = { status: 401, ok: false, body: { error: 'Sign in first.' } };")
    page.click("accounts", "Take away")
    assert page.run("reloaded") is True


def test_the_sign_in_page_posts_the_name_and_password():
    page = Page(web.LOGIN_PAGE)
    page.run("byId('username').value = ' Sam '; byId('password').value = 'sams password';")
    page.run("byId('login').listeners.submit({ preventDefault: function () {} });")
    assert page.posts() == [["/api/login", {"username": "Sam", "password": "sams password"}]]
    assert page.run("reloaded") is True

    page = Page(web.LOGIN_PAGE)
    page.run("answer = { status: 401, ok: false, body: { error: 'Wrong name or password.' } };")
    page.run("byId('login').listeners.submit({ preventDefault: function () {} });")
    assert page.run("byId('problem').textContent") == "Wrong name or password." and page.run("reloaded") is False


def test_the_admin_sets_quotas_and_the_storage_location_from_the_page():
    page = Page(web.PAGE, admin_state())
    assert not page.hidden("storage") and "/backups" in page.text("folder")
    listed = page.text("accounts")
    assert "Storage: 120 GB of 200 GB used" in listed and "Storage: 0 B used, no limit" in listed and "Storage location" in listed
    assert page.run("find(byId('accounts'), 'input').filter(function (n) { return n.attrs.value === '200'; }).length") == 1

    page.type("accounts", "Storage quota in GB", "350,5", nth=1)  # sam's; a comma is how half the world writes it
    page.click("accounts", "Set quota", nth=1)
    assert page.posts() == [["/api/accounts", {"action": "quota", "name": "sam", "quota": 350_500_000_000}]]
    page.type("accounts", "Storage quota in GB", "", nth=1)
    page.click("accounts", "Set quota", nth=1)
    assert page.posts() == [["/api/accounts", {"action": "quota", "name": "sam", "quota": None}]]
    page.type("accounts", "Storage quota in GB", "lots", nth=1)
    page.click("accounts", "Set quota", nth=1)
    assert page.posts() == []  # nonsense is caught on the page

    page.run("find(byId('accounts'), 'input')[0].value = ' /mnt/bigger/backups ';")
    page.click("accounts", "Change location")
    assert page.posts() == [["/api/storage", {"path": "/mnt/bigger/backups"}]]


def test_usage_updates_without_rebuilding_the_forms():
    state = admin_state()
    page = Page(web.PAGE, state)
    page.type("accounts", "New password for sam", "half typed")
    state["accounts"][1]["used"] = 130 * 10**9  # a backup is running: the number moves every refresh
    page.run(f"serverState = {json.dumps(state)};")
    page.click("devices", "Back up now")  # any action ends with a refresh
    assert "Storage: 130 GB of 200 GB used" in page.text("accounts")
    typed = "find(byId('accounts'), 'input').filter(function (n) { return n.value === 'half typed'; }).length"
    assert page.run(typed) == 1


FRAME = "find(byId('devices'), 'div').filter(function (n) { return /^(phone|photo)/.test(n.className); })[0]"


def test_a_device_card_shows_its_picture_and_what_is_known_about_it():
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone")]))
    card = page.text("devices")
    for fact in ("Model iPhone 13", "iOS 18.5 (22F76)", "Capacity 128 GB", "Free on device 32.0 GB", "Battery 81%, charging",
                 "Serial number F2LXXXXXXX", "Model number MLPG3 X/A", "Model identifier iPhone14,5", "Last seen now", f"UDID {UDID}",
                 "Backup size 1.0 KB", "Device storage: 96.0 GB used of 128 GB", "Connected", "81%"):
        assert fact in card, fact
    assert page.run(FRAME + ".className") == "phone notch lit"
    assert page.run(FRAME + ".attrs['aria-label']") == "iPhone 13, reachable"
    assert page.run("find(byId('devices'), 'div').filter(function (n) { return n.style.cssText === 'width:75.0%'; }).length") == 1

    away = a_device(UDID, "Sam's iPhone", visible=False, routes=[], details={}, backup=None, product_type="")
    page = Page(web.PAGE, a_state(devices=[away]))
    card = page.text("devices")
    assert "Not reachable now" in card and "Last backup none yet" in card and "Battery" not in card and "Device storage" not in card
    assert page.run(FRAME + ".className") == "phone island"


def test_the_drawn_body_follows_the_model_and_takes_the_colour_of_the_case():
    shapes = {"iPad13,1": "tablet", "iPhone9,3": "button", "iPhone10,1": "button", "iPhone10,3": "notch", "iPhone12,8": "button",
              "iPhone14,5": "notch", "iPhone14,6": "button", "iPhone15,2": "island", "iPhone17,3": "island", "iPod9,1": "button",
              "": "island", "Watch6,1": "island"}
    for product, shape in shapes.items():
        page = Page(web.PAGE, a_state(devices=[a_device(UDID, "A device", product_type=product, details={})]))
        assert page.run(FRAME + ".className") == f"phone {shape} lit", product

    for details, style in (({"enclosure": "#e1e4e3"}, "--case:#e1e4e3"), ({"colour": "#3b3b3c", "enclosure": "2"}, "--case:#3b3b3c"),
                           ({"enclosure": "2", "colour": "1"}, None), ({"enclosure": "red; background:url(x)"}, None)):
        page = Page(web.PAGE, a_state(devices=[a_device(UDID, "A device", details=details)]))
        assert page.run(FRAME + ".style.cssText") == style, details


def test_the_screen_shows_the_home_screen_the_device_gave():
    icon = "a" * 40
    screen = {"stamp": 77, "wallpaper": True, "snapshot": False,
              "dock": [{"kind": "app", "name": "Phone", "icon": icon, "w": 1, "h": 1}],
              "page": [{"kind": "app", "name": "Notes", "icon": "b" * 40, "w": 1, "h": 1},
                       {"kind": "app", "name": "No icon yet", "icon": "", "w": 1, "h": 1},
                       {"kind": "folder", "name": "Work", "icon": "", "w": 1, "h": 1},
                       {"kind": "widget", "name": "Weather", "icon": "", "w": 4, "h": 2}]}
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone", screen=screen)]))
    images = json.loads(page.run(
        "JSON.stringify(find(byId('devices'), 'img').map(function (n) { return [n.className, n.attrs.src, n.attrs.alt]; }))"))
    assert images == [["wall", f"/api/picture/{UDID}/wallpaper?v=77", ""],
                      ["app", f"/api/picture/{UDID}/{'b' * 40}", "Notes"], ["app", f"/api/picture/{UDID}/{icon}", "Phone"]]
    tiles = json.loads(page.run("JSON.stringify(find(byId('devices'), 'span').map(function (n) { return n.className; }))"))
    assert "app blank" in tiles and "app widget w4 h2" in tiles and tiles.count("app blank") == 2
    assert "81%" not in page.text("devices").split("Connected")[0]  # the battery number gives way to the real screen
    assert page.run(FRAME + ".attrs['aria-label']") == "iPhone 13, reachable, with its home screen"


def test_nothing_is_drawn_over_the_devices_own_picture_of_its_home_screen():
    screen = {"stamp": 9, "wallpaper": True, "snapshot": True,
              "dock": [{"kind": "app", "name": "Phone", "icon": "a" * 40, "w": 1, "h": 1}],
              "page": [{"kind": "app", "name": "Notes", "icon": "b" * 40, "w": 1, "h": 1}]}
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone", screen=screen)]))
    images = json.loads(page.run("JSON.stringify(find(byId('devices'), 'img').map(function (n) { return n.attrs.src; }))"))
    assert images == [f"/api/picture/{UDID}/wallpaper?v=9"]  # the picture alone: no icons doubled on top of it


def test_a_supplied_picture_of_the_model_replaces_the_drawing():
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone", image={"stamp": 5, "screen": None})]))
    assert page.run(FRAME + ".className") == "photo lit"
    assert page.run("find(byId('devices'), 'img')[0].attrs.src") == f"/api/picture/{UDID}/body?v=5"
    assert page.run("find(" + FRAME + ", 'div').length") == 1  # no screen laid over it without knowing where it is

    placed = a_device(UDID, "Sam's iPhone", image={"stamp": 5, "screen": [6, 3, 88, 94]},
                      screen={"stamp": 1, "wallpaper": True, "snapshot": True, "dock": [], "page": []})
    page = Page(web.PAGE, a_state(devices=[placed]))
    inset = "find(" + FRAME + ", 'div').filter(function (n) { return /^screen/.test(n.className); })[0]"
    assert page.run(inset + ".style.cssText") == "left:6%;top:3%;width:88%;height:94%"
    assert page.run("find(" + inset + ", 'img')[0].attrs.src") == f"/api/picture/{UDID}/wallpaper?v=1"


# -- redrawing only what changed, and copying a value by clicking it ---------------------------

SERIAL = "find(byId('devices'), 'b').filter(function (n) { return n.textContent === 'F2LXXXXXXX' || n.was; })[0]"


def refresh(page: Page, state: dict) -> None:
    page.run(f"serverState = {json.dumps(state)};")
    page.click("devices", "Back up now")  # any action ends with a refresh
    page.posts()


def test_an_unchanged_page_is_left_alone_so_a_selection_survives_the_refresh():
    state = a_state(devices=[a_device(UDID, "Sam's iPhone")], history=[])
    page = Page(web.PAGE, state)
    page.run("var before = byId('devices').children[0], line = byId('history').children[0], folder = byId('folder').children[0];")
    refresh(page, state)
    assert page.run("byId('devices').children[0] === before && byId('history').children[0] === line && byId('folder').children[0] === folder")

    state["devices"][0]["details"]["battery"] = "80"
    refresh(page, state)
    assert page.run("byId('devices').children[0] !== before") and "Battery 80%" in page.text("devices")
    assert page.run("byId('folder').children[0] === folder")  # only the part that changed was redrawn


def test_a_part_with_selected_text_is_not_redrawn_until_the_selection_is_gone():
    state = a_state(devices=[a_device(UDID, "Sam's iPhone")])
    page = Page(web.PAGE, state)
    page.run(f"var before = byId('devices').children[0], picked = {SERIAL};")
    page.run("selection = { isCollapsed: false, rangeCount: 1, anchorNode: picked, focusNode: picked };")
    state["devices"][0]["details"]["battery"] = "80"
    refresh(page, state)
    assert page.run("byId('devices').children[0] === before") and "Battery 81%" in page.text("devices")
    assert page.text("host") == "on server"  # the rest of the page still follows the server

    page.run("selection = { isCollapsed: true, rangeCount: 1, anchorNode: picked, focusNode: picked };")
    refresh(page, state)
    assert "Battery 80%" in page.text("devices")


def test_what_has_happened_stays_open_while_the_backup_card_updates():
    run = {"udid": UDID, "name": "Sam's iPhone", "active": True, "status": "Backing up…", "route_used": "Network", "full": False,
           "waiting": False, "passcode_wanted": False, "percent": 10.0, "written": 1000, "rate": 10.0, "elapsed": 5,
           "eta_seconds": None, "eta_at": None, "log": ["Starting backup…"]}
    state = a_state(devices=[a_device(UDID, "Sam's iPhone", busy=True)], run=run)
    page = Page(web.PAGE, state)
    details = "find(byId('run'), 'details')[0]"
    assert page.run(details + ".attrs.open === undefined")
    page.run(f"var d = {details}; d.open = true; d.listeners.toggle();")
    state["run"] = {**run, "elapsed": 7, "log": ["Starting backup…", "Looking for the device…"]}
    page.run(f"serverState = {json.dumps(state)};")
    page.click("run", "Stop")
    assert page.run(details + ".attrs.open === ''") and "Looking for the device…" in page.text("run")


def test_clicking_a_value_copies_it_and_says_so_for_a_moment():
    state = a_state(devices=[a_device(UDID, "Sam's iPhone")])
    page = Page(web.PAGE, state)
    page.run(f"var value = {SERIAL}; value.was = true; value.listeners.click();")
    assert json.loads(page.run("JSON.stringify(copied)")) == ["F2LXXXXXXX"]
    assert page.run("value.textContent") == "Value copied" and page.run("value.attrs.title") == "Click to copy"

    page.run("value.listeners.click();")  # a second click while the notice is up copies nothing new
    assert page.run("copied.length") == 1
    state["devices"][0]["details"]["battery"] = "80"
    refresh(page, state)  # and the refresh does not wipe the notice out
    assert page.run("value.textContent") == "Value copied"

    page.run("timers.forEach(function (f) { f(); }); timers = [];")
    assert page.run("value.textContent") == "F2LXXXXXXX"

    # Every fact can be copied, and so can the name and the backup folder.
    assert page.run("find(byId('devices'), 'b').every(function (n) { return /copy/.test(n.className); })")
    page.run("find(byId('folder'), 'div')[0].listeners.click();")
    assert json.loads(page.run("JSON.stringify(copied)"))[-1] == "/backups"


def test_selecting_by_hand_is_not_a_click_to_copy_and_a_refused_copy_says_so():
    page = Page(web.PAGE, a_state(devices=[a_device(UDID, "Sam's iPhone")]))
    page.run(f"var value = {SERIAL}; selection = {{ isCollapsed: false, rangeCount: 1, anchorNode: value, focusNode: value }};")
    page.run("value.listeners.click();")
    assert page.run("copied.length") == 0 and page.run("value.textContent") == "F2LXXXXXXX"

    page.run("selection = null; canCopy = false; value.listeners.click();")
    assert page.run("value.textContent") == "Could not copy"

    page.run("navigator.clipboard = { writeText: function (t) { copied.push('api:' + t); } }; window.isSecureContext = true;")
    page.run("timers.forEach(function (f) { f(); }); timers = []; value.listeners.click();")
    assert json.loads(page.run("JSON.stringify(copied)")) == ["api:F2LXXXXXXX"]
