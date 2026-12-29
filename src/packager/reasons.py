"""Why a run of a step ended, as the code a report names in `reasonCode`
(the catalog's table of reasons). The code is set where the thing happens:
an argument of the report, or an attribute of what is raised there. No code
is read out of a text; what has none is OTHER."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

COMPLETE = "complete"
FILE_MISSING = "file-missing"
FILE_UNREADABLE = "file-unreadable"
DISC_IMAGE = "disc-image"
ENCODE_FAILED = "encode-failed"
NOT_WHOLE = "not-whole"
TIMED_OUT = "timed-out"
OTHER = "other"

# The codes a report may name, by the status that ends the run. A status that
# is none of these (in_progress, pending) ends nothing and names no code.
BY_STATUS: dict[str, frozenset[str]] = {
    "done": frozenset({COMPLETE}),
    "failed": frozenset({FILE_MISSING, FILE_UNREADABLE, DISC_IMAGE, ENCODE_FAILED, NOT_WHOLE,
                         TIMED_OUT, OTHER}),
}

# A disc image, by its file's extension, as the catalog tells one.
DISC_IMAGE_SUFFIXES = frozenset({".iso", ".img"})


def check(status: str, code: str | None) -> None:
    """TypeError where a report of `status` can't name `code`: a status that
    ends a run without one of its codes, any other with one."""
    allowed = BY_STATUS.get(status)
    if allowed is None:
        if code is not None:
            raise TypeError(f"a {status} report ends nothing: it names no reason code")
    elif code not in allowed:
        raise TypeError(f"a {status} report needs a reason code of its own, not {code!r}")


def code_of(error: object) -> str:
    """The code of what ended a run: the one it carries, else the one of a
    tool that ran out of its time or ended with a fault; OTHER for none."""
    code = getattr(error, "reason_code", None)
    if code is not None:
        return code
    if isinstance(error, subprocess.TimeoutExpired):
        return TIMED_OUT
    if isinstance(error, subprocess.CalledProcessError):
        return ENCODE_FAILED
    return OTHER


def gone(path: str | os.PathLike[str]) -> bool:
    """Whether no file is at `path`."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def unread(path: str | os.PathLike[str]) -> str:
    """The code of a file that could not be read."""
    if gone(path):
        return FILE_MISSING
    if Path(path).suffix.lower() in DISC_IMAGE_SUFFIXES:
        return DISC_IMAGE
    return FILE_UNREADABLE
