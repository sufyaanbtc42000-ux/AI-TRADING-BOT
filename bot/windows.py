"""Keep a Windows PC and its Command Prompt window from pausing the bot."""

import logging
import sys

log = logging.getLogger(__name__)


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
