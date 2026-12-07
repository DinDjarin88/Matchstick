"""Telling the person that a scheduled backup started, finished or needs them.

On a desktop that is a notification bubble (``notify-send``). On a server nobody is looking at
a screen, so a command of the person's choosing can be run as well: a push to their phone, an
email, a webhook. iOS wants the passcode entered on the device before a backup begins, so
hearing that one has started is what makes a scheduled backup practical.
"""

from __future__ import annotations

import os
import shutil
import subprocess

from matchstick import settings

STARTED, COMPLETED, FAILED = "started", "completed", "failed"
HOOK_TIMEOUT = 30


def _desktop(title: str, body: str, urgent: bool) -> bool:
    tool = shutil.which("notify-send")
    if not tool:
        return False
    command = [tool, "--app-name=Matchstick", "--icon=matchstick"]
    if urgent:
        command.append("--urgency=critical")
    command += ["--", title, body]
    try:
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_hook(command: str, event: str, title: str, body: str = "", device: str = "", udid: str = "") -> tuple[bool, str]:
    """Run the person's notification command. Returns (worked, what went wrong).

    The texts are passed in environment variables, never pasted into the command line, so a
    device named ``"; rm -rf ~"`` is just an odd name.
    """
    environment = dict(os.environ)
    environment.update({
        "MATCHSTICK_EVENT": event,
        "MATCHSTICK_TITLE": title,
        "MATCHSTICK_MESSAGE": body,
        "MATCHSTICK_DEVICE": device,
        "MATCHSTICK_UDID": udid,
    })
    try:
        result = subprocess.run(
            command, shell=True, env=environment, capture_output=True, text=True, timeout=HOOK_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return False, f"the command did not finish within {HOOK_TIMEOUT} seconds"
    except OSError as exc:
        return False, str(exc)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return False, f"exit code {result.returncode}" + (f": {detail[-1]}" if detail else "")
    return True, ""


def send(title: str, body: str = "", urgent: bool = False, event: str = "", device: str = "", udid: str = "") -> bool:
    """Notify by every configured means. Returns False when nothing could be delivered."""
    try:
        config = settings.load()
    except Exception:
        return False
    delivered = False
    if config.notifications:
        delivered = _desktop(title, body, urgent)
    if config.notify_command:
        worked, _problem = run_hook(config.notify_command, event or ("failed" if urgent else "info"), title, body, device, udid)
        delivered = delivered or worked
    return delivered
