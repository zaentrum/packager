"""The deletion gate's comparison of two essences, for the tests of what a
package keeps of its original."""

from __future__ import annotations

from typing import Any

from packager import libv2_records as rec

# What no pair of essences can tell: whether an original has closed captions
# or fields takes a read of it (test_measured_real.py asks the whole gate).
UNREAD = ("closedCaptions", "interlaced")


def lost(source: dict[str, Any], package: dict[str, Any]) -> list[str]:
    """What an original's essence has that its package's has not."""
    return [k for k in rec.deletion_gate([source], package, {}) if k not in UNREAD]
