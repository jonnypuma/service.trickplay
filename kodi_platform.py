"""Which system Kodi runs on, where Python cannot tell."""

from __future__ import annotations

import xbmc


def is_android() -> bool:
    """True on Android, where Python itself reports plain Linux."""
    return xbmc.getCondVisibility("System.Platform.Android") == 1  # True counts as 1
