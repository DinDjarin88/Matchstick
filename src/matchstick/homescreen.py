"""What a device's home screen looked like when it was last reachable, and pictures of devices.

Two things the web page puts in a device's card:

* The home screen: the wallpaper, the dock and the first page of apps, as the device's SpringBoard
  service hands them to a computer it trusts (`device.capture_home_screen` does the asking). Kept
  under ``paths.state_dir()/screens/<udid>/`` so it can be shown while the device is away. It is
  personal (a photo, the apps somebody uses), so the folder is private to its owner and the page
  serves it only to the device's account and to admins.

* A picture of the device's body, when the person running the server has put one in
  ``paths.config_dir()/device-images/``. Matchstick ships none: product photographs belong to their
  makers. Without one the page draws the device itself. See `body_image`.

Pure file handling; nothing here talks to a device.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from matchstick import paths, store

MAX_AGE_SECONDS = 30 * 60  # ask a reachable device again after this long
MAX_ICONS = 40  # the dock and one page; nobody needs the whole library drawn in a thumbnail
WALLPAPER_PIXELS = 900  # longest side kept; the page shows it a couple of hundred pixels tall
ICON_PIXELS = 120
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}

_UDID = re.compile(r"[0-9A-Fa-f-]{24,40}")
_ICON = re.compile(r"[0-9a-f]{40}")
_WIDGET_SPANS = {"small": (2, 2), "medium": (4, 2), "large": (4, 4), "extraLarge": (4, 4)}


def _folder(udid: str) -> Path:
    if not _UDID.fullmatch(udid):
        raise ValueError(f"not a device identifier: {udid!r}")
    return paths.state_dir() / "screens" / udid


def icon_name(bundle_id: str) -> str:
    """The file an app's icon is kept under: a hash, so that no bundle identifier can name a path."""
    return hashlib.sha1(bundle_id.encode("utf-8")).hexdigest()


# -- reading what the device said --------------------------------------------------------


def _item(entry: Any) -> Optional[dict[str, Any]]:
    """One thing on a home screen page: an app, a folder or a widget. None for what is not understood."""
    if not isinstance(entry, dict):
        return None
    if isinstance(entry.get("iconLists"), list) or entry.get("listType") == "folder":
        return {"kind": "folder", "name": str(entry.get("displayName") or "")}
    bundle = entry.get("bundleIdentifier") or entry.get("displayIdentifier")
    if entry.get("elementType") == "widget" or entry.get("iconType") == "custom" or "gridSize" in entry:
        wide, tall = _WIDGET_SPANS.get(str(entry.get("gridSize") or "small"), (2, 2))
        return {"kind": "widget", "name": str(entry.get("displayName") or ""), "w": wide, "h": tall}
    if isinstance(bundle, str) and bundle:
        return {"kind": "app", "name": str(entry.get("displayName") or ""), "bundle": bundle, "icon": icon_name(bundle)}
    return None


def parse_icon_state(state: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(dock, first page) out of SpringBoard's icon state: a list whose first entry is the dock."""
    if not isinstance(state, list) or not state:
        return [], []
    lists = [entry for entry in state if isinstance(entry, list)]
    dock = [item for item in map(_item, lists[0]) if item] if lists else []
    page = [item for item in map(_item, lists[1]) if item] if len(lists) > 1 else []
    return dock[:8], page[: MAX_ICONS - len(dock[:8])]


def wanted_icons(dock: list[dict[str, Any]], page: list[dict[str, Any]], udid: str) -> list[str]:
    """Bundle identifiers on show whose icon is not on disk yet."""
    folder = _folder(udid) / "icons"
    return [i["bundle"] for i in (*dock, *page) if i["kind"] == "app" and not (folder / f"{i['icon']}.png").exists()]


# -- keeping it --------------------------------------------------------------------------


def _shrunk(png: bytes, longest: int) -> bytes:
    """The image no larger than it will ever be shown. Unchanged when Pillow is missing or it is not an image."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png)) as image:
            if max(image.size) <= longest:
                return png
            image.thumbnail((longest, longest))
            out = io.BytesIO()
            image.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        return png


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_bytes(data)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def stale(udid: str, now: Optional[float] = None) -> bool:
    """Is it time to ask the device again?"""
    try:
        path = _folder(udid) / "layout.json"
        stamp = path.stat().st_mtime
    except (OSError, ValueError):
        return True
    layout = store.read_json(path, None)
    if not isinstance(layout, dict) or not layout.get("complete", True) or "snapshot" not in layout:
        return True  # the last capture ran out of time (or predates snapshots): carry on at the next chance
    return (time.time() if now is None else now) - stamp > MAX_AGE_SECONDS


def save(
    udid: str, dock: list[dict[str, Any]], page: list[dict[str, Any]], wallpaper: Optional[bytes], icons: dict[str, bytes],
    complete: bool = True, snapshot: bool = False,
) -> None:
    """Keep one capture. A wallpaper the device would not give leaves the previous one in place.

    ``snapshot`` says the wallpaper is the device's own rendering of the whole home screen, apps
    included, so nothing is to be drawn over it.
    """
    folder = _folder(udid)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    for bundle, png in icons.items():
        if png:
            _write(folder / "icons" / f"{icon_name(bundle)}.png", _shrunk(png, ICON_PIXELS))
    if wallpaper:
        _write(folder / "wallpaper.png", _shrunk(wallpaper, WALLPAPER_PIXELS))

    def public(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in item.items() if k != "bundle"} for item in items]

    _write(folder / "layout.json", json.dumps({"dock": public(dock), "page": public(page), "complete": complete, "snapshot": snapshot}).encode("utf-8"))


def load(udid: str) -> Optional[dict[str, Any]]:
    """What the page needs to draw the home screen, or None when there is no capture."""
    try:
        folder = _folder(udid)
        layout = store.read_json(folder / "layout.json", None)
        stamp = int((folder / "layout.json").stat().st_mtime)
    except (OSError, ValueError):
        return None
    if not isinstance(layout, dict):
        return None

    def usable(items: Any) -> list[dict[str, Any]]:
        out = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("kind") not in ("app", "folder", "widget"):
                continue
            icon = str(item.get("icon") or "")
            has_icon = bool(_ICON.fullmatch(icon)) and (folder / "icons" / f"{icon}.png").exists()
            out.append({
                "kind": item["kind"], "name": str(item.get("name") or ""), "icon": icon if has_icon else "",
                "w": int(item.get("w") or 1), "h": int(item.get("h") or 1),
            })
        return out

    wallpaper = folder / "wallpaper.png"
    with contextlib.suppress(OSError):
        stamp = max(stamp, int(wallpaper.stat().st_mtime))
    return {
        "stamp": stamp, "wallpaper": wallpaper.exists(), "snapshot": bool(layout.get("snapshot")) and wallpaper.exists(),
        "dock": usable(layout.get("dock")), "page": usable(layout.get("page")),
    }


def picture_file(udid: str, what: str) -> Optional[Path]:
    """The file behind 'wallpaper' or an icon's name, or None. Nothing else can be asked for."""
    try:
        folder = _folder(udid)
    except ValueError:
        return None
    if what == "wallpaper":
        path = folder / "wallpaper.png"
    elif _ICON.fullmatch(what):
        path = folder / "icons" / f"{what}.png"
    else:
        return None
    return path if path.is_file() else None


def forget(udid: str) -> None:
    import shutil

    with contextlib.suppress(ValueError):
        shutil.rmtree(_folder(udid), ignore_errors=True)


# -- pictures of the device itself ---------------------------------------------------------


def images_dir() -> Path:
    return paths.config_dir() / "device-images"


def body_image(product_type: str, colour: str = "") -> Optional[dict[str, Any]]:
    """A picture of this model that the person running the server has supplied, or None.

    Looked for in `images_dir` as ``<ProductType>-<colour>.<ext>`` (the colour code the device
    reports, letters and digits only) and then ``<ProductType>.<ext>``, where the extension is png,
    jpg or webp. A file of the same name ending in ``.json`` may say where the screen is in the
    picture, as percentages of its width and height: ``{"screen": [left, top, width, height]}``;
    the home screen is then shown there.
    """
    product = re.sub(r"[^A-Za-z0-9,]", "", product_type or "")
    if not product:
        return None
    code = re.sub(r"[^A-Za-z0-9]", "", colour or "")
    folder = images_dir()
    for stem in ([f"{product}-{code}"] if code else []) + [product]:
        for extension, kind in IMAGE_TYPES.items():
            path = folder / f"{stem}{extension}"
            if not path.is_file():
                continue
            screen = None
            box = store.read_json(folder / f"{stem}.json", None)
            numbers = box.get("screen") if isinstance(box, dict) else None
            if isinstance(numbers, list) and len(numbers) == 4 and all(
                isinstance(n, (int, float)) and not isinstance(n, bool) and 0 <= n <= 100 for n in numbers
            ):
                screen = [float(n) for n in numbers]
            return {"path": path, "type": kind, "stamp": int(path.stat().st_mtime), "screen": screen}
    return None
