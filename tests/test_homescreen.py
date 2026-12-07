"""The home screen a device hands over, kept on disk, and pictures of devices supplied by the server's owner."""

from __future__ import annotations

import asyncio
import io
import json
import os

import pytest

from matchstick import device, homescreen, paths

from conftest import OTHER, UDID


def png(width: int = 4, height: int = 4) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(out, format="PNG")
    return out.getvalue()


ICON_STATE = [
    [{"bundleIdentifier": "com.apple.mobilephone", "displayName": "Phone"}, {"displayIdentifier": "com.apple.mobilesafari"}],
    [
        {"bundleIdentifier": "com.apple.mobilenotes", "displayName": "Notes"},
        {"displayName": "Work", "listType": "folder", "iconLists": [[{"bundleIdentifier": "com.example.inside"}]]},
        {"iconType": "custom", "elementType": "widget", "gridSize": "medium", "displayName": "Weather"},
        {"something": "else"},
        "not even a dictionary",
    ],
    [{"bundleIdentifier": "com.example.second-page"}],
]


class FakeBoard:
    """Stands in for the SpringBoard service: one instance per connection, like the real one."""

    opened = 0
    asked: list[str] = []
    poster_wallpaper = False
    slow_icons = False

    def __init__(self, lockdown) -> None:
        type(self).opened += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def get_icon_state(self):
        return ICON_STATE

    async def get_icon_pngdata(self, bundle_id: str) -> bytes:
        if self.slow_icons:
            await asyncio.sleep(3600)
        type(self).asked.append(bundle_id)
        return png(300, 300)

    async def get_wallpaper_preview_image(self, name: str) -> bytes:
        if self.poster_wallpaper:
            raise RuntimeError("no preview")
        return png(1200, 2600)

    async def get_wallpaper_pngdata(self) -> bytes:
        return png(20, 40)


@pytest.fixture
def board(monkeypatch):
    from pymobiledevice3.services import springboard

    FakeBoard.opened, FakeBoard.asked, FakeBoard.poster_wallpaper, FakeBoard.slow_icons = 0, [], False, False
    monkeypatch.setattr(springboard, "SpringBoardServicesService", FakeBoard)
    monkeypatch.setattr(device, "CAPTURE_HOME_SCREEN", True)
    return FakeBoard


def test_the_layout_is_read_defensively():
    dock, page = homescreen.parse_icon_state(ICON_STATE)
    assert [(i["kind"], i["name"]) for i in dock] == [("app", "Phone"), ("app", "")]
    assert [(i["kind"], i["name"]) for i in page] == [("app", "Notes"), ("folder", "Work"), ("widget", "Weather")]
    assert (page[2]["w"], page[2]["h"]) == (4, 2) and page[0]["icon"] == homescreen.icon_name("com.apple.mobilenotes")
    for nonsense in (None, [], {}, "text", [None, 3], [[None, 3]]):
        assert homescreen.parse_icon_state(nonsense) == ([], [])


def test_the_devices_own_picture_of_its_home_screen_is_enough(board):
    from PIL import Image

    assert asyncio.run(device.capture_home_screen(object(), UDID)) is True
    assert board.asked == [] and board.opened == 1  # one request: no layout, no icons to fetch or draw over it
    shown = homescreen.load(UDID)
    assert shown["snapshot"] is True and shown["wallpaper"] is True and shown["page"] == [] and shown["dock"] == []
    folder = paths.state_dir() / "screens" / UDID
    assert folder.stat().st_mode & 0o777 == 0o700 and (folder / "wallpaper.png").stat().st_mode & 0o777 == 0o600
    assert max(Image.open(folder / "wallpaper.png").size) == homescreen.WALLPAPER_PIXELS
    assert not homescreen.stale(UDID)


def test_without_that_picture_the_wallpaper_and_apps_are_kept_privately_and_shrunk(board):
    from PIL import Image

    board.poster_wallpaper = True  # no rendering of the home screen on offer
    assert asyncio.run(device.capture_home_screen(object(), UDID)) is True
    assert board.asked == ["com.apple.mobilephone", "com.apple.mobilesafari", "com.apple.mobilenotes"]  # what is on show, no more

    shown = homescreen.load(UDID)
    assert shown["wallpaper"] is True and shown["snapshot"] is False
    assert [i["name"] for i in shown["page"]] == ["Notes", "Work", "Weather"]
    assert all(i["icon"] for i in shown["dock"]) and "bundle" not in json.dumps(shown)
    folder = paths.state_dir() / "screens" / UDID
    assert folder.stat().st_mode & 0o777 == 0o700 and (folder / "wallpaper.png").stat().st_mode & 0o777 == 0o600
    assert max(Image.open(homescreen.picture_file(UDID, shown["dock"][0]["icon"])).size) == homescreen.ICON_PIXELS

    assert asyncio.run(device.capture_home_screen(object(), UDID)) is False  # fresh: the device is left alone
    assert homescreen.stale(UDID, now=os.path.getmtime(folder / "layout.json") + homescreen.MAX_AGE_SECONDS + 1)
    assert homescreen.load(OTHER) is None


def test_nothing_is_asked_unless_the_page_wants_it(board, monkeypatch):
    monkeypatch.setattr(device, "CAPTURE_HOME_SCREEN", False)
    assert asyncio.run(device.capture_home_screen(object(), UDID)) is False and board.opened == 0
    monkeypatch.setattr(device, "CAPTURE_HOME_SCREEN", True)
    assert asyncio.run(device.capture_home_screen(object(), "not a device")) is False and board.opened == 0


def test_a_wallpaper_without_a_preview_falls_back_and_a_slow_device_is_resumed(board, monkeypatch):
    from PIL import Image

    board.poster_wallpaper, board.slow_icons = True, True
    monkeypatch.setattr(device, "HOME_SCREEN_TIMEOUT", 0.2)
    assert asyncio.run(device.capture_home_screen(object(), UDID)) is True  # the layout and wallpaper made it; icons did not
    shown = homescreen.load(UDID)
    assert shown["wallpaper"] and Image.open(homescreen.picture_file(UDID, "wallpaper")).size == (20, 40)
    assert [i["icon"] for i in shown["dock"]] == ["", ""] and homescreen.stale(UDID)

    board.slow_icons = False
    assert asyncio.run(device.capture_home_screen(object(), UDID)) is True
    assert all(i["icon"] for i in homescreen.load(UDID)["dock"]) and not homescreen.stale(UDID)


def test_only_known_names_reach_a_file():
    homescreen.save(UDID, [], [], png(), {"com.example.app": png()})
    old = paths.state_dir() / "screens" / UDID / "layout.json"
    old.write_text(json.dumps({"dock": [], "page": [], "complete": True}))  # written before snapshots were known
    assert homescreen.stale(UDID) and homescreen.load(UDID)["snapshot"] is False
    assert homescreen.picture_file(UDID, "wallpaper") is not None
    assert homescreen.picture_file(UDID, homescreen.icon_name("com.example.app")) is not None
    for what in ("layout.json", "../wallpaper", "icons", "", "A" * 40, homescreen.icon_name("com.example.other")):
        assert homescreen.picture_file(UDID, what) is None, what
    for udid in ("../../etc", "", "x" * 30):
        assert homescreen.picture_file(udid, "wallpaper") is None and homescreen.load(udid) is None
    homescreen.forget(UDID)
    assert homescreen.load(UDID) is None


def test_a_picture_of_the_model_is_found_by_model_and_colour():
    folder = homescreen.images_dir()
    assert homescreen.body_image("iPhone14,5", "3") is None  # none shipped
    folder.mkdir(parents=True)
    (folder / "iPhone14,5.png").write_bytes(png())
    (folder / "iPhone14,5-3.jpg").write_bytes(png())
    (folder / "iPhone14,5-3.json").write_text(json.dumps({"screen": [6, 3, 88, 94]}))
    (folder / "iPhone14,5.json").write_text(json.dumps({"screen": [6, 3, 88, 940]}))  # out of range: ignored

    exact = homescreen.body_image("iPhone14,5", "3")
    assert exact["path"].name == "iPhone14,5-3.jpg" and exact["type"] == "image/jpeg" and exact["screen"] == [6.0, 3.0, 88.0, 94.0]
    general = homescreen.body_image("iPhone14,5", "#aa/../bb")
    assert general["path"].name == "iPhone14,5.png" and general["screen"] is None
    assert homescreen.body_image("iPhone14,5")["path"].name == "iPhone14,5.png"
    assert homescreen.body_image("iPad13,1") is None
    assert homescreen.body_image("../iPhone14,5")["path"].parent == folder  # cleaned up, so it cannot leave the folder
    assert homescreen.body_image("") is None
