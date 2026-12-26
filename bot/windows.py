"""Windows only: start at sign-in, and keep the PC and the window from pausing the bot."""

import logging
import os
import sys
from pathlib import Path

from .config import ConfigError

log = logging.getLogger(__name__)
STARTUP_FILE = r"Microsoft\Windows\Start Menu\Programs\Startup\ai-trading-bot.bat"


def startup_line(start_bat: str, encoding: str = "oem") -> bytes:
    """The line for the Startup folder, in the form Command Prompt will read at sign-in."""
    # In a batch file a percent sign only stands for itself when it is doubled.
    line = '@"{}"\r\n'.format(start_bat.replace("%", "%%"))
    try:
        return line.encode(encoding)
    except UnicodeEncodeError:
        raise ConfigError(
            "The name of the bot's folder has letters that Windows cannot use at sign-in. "
            "Move the bot to a folder with plain letters, then run autostart.bat again."
        ) from None


def autostart(folder: Path, script: str = "start.bat") -> str:
    """Start `folder`'s start.bat whenever the user signs in to Windows.
    autostart.bat turns it off again by itself: that must work even if Python does not."""
    appdata = os.environ.get("APPDATA")
    if sys.platform != "win32" or not appdata:
        raise ConfigError("Autostart is for Windows only.")
    try:
        name = STARTUP_FILE if script == "start.bat" else STARTUP_FILE.replace(".bat", "-mt5.bat")
        (Path(appdata) / name).write_bytes(startup_line(str(folder / script)))
    except OSError as e:
        raise ConfigError(f"Could not turn autostart on: {e}") from None
    return "Autostart is on: the bot will start when you sign in to Windows."


def keep_running() -> None:
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Stop Windows from sleeping when idle (the screen may still turn off).
    es_continuous, es_system_required = 0x80000000, 0x00000001
    kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
    if not kernel32.SetThreadExecutionState(es_continuous | es_system_required):
        log.warning("Could not prevent sleep. Turn sleep off in Windows power settings.")

    # QuickEdit: one click in the window freezes the program until a key is pressed.
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    std_input = kernel32.GetStdHandle(0xFFFFFFF6)  # STD_INPUT_HANDLE (-10)
    mode = wintypes.DWORD()
    if kernel32.GetConsoleMode(std_input, ctypes.byref(mode)):
        quick_edit, extended_flags = 0x0040, 0x0080
        kernel32.SetConsoleMode(std_input, (mode.value & ~quick_edit) | extended_flags)
