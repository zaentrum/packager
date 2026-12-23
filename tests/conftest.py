"""The waits of the code that a test does not sit through."""

from __future__ import annotations

import pytest

from packager import packager as pk


@pytest.fixture(autouse=True)
def _no_pause_before_a_second_look(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pk, "_SECOND_LOOK_SECONDS", 0)
