"""The single conditions test_nothing_lost_unsaid.py rests on, each with a test
of its own: a failure that is not the file's is never taken for one, what a
package lacks is named, and a wait is no failure."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_catalog_away import EXTRAS
from test_interrupted import _went_well
from test_nothing_lost_unsaid import (
    BROKEN,
    EIO,
    FONT,
    WAITS,
    _converts,
    _details,
    _extract,
    _fonts,
    _tracks,
    _until_waited,
)
from test_subtitle_files_away import _looks, _rig, _said

from packager import libv2_records as rec
from packager import packager as pk
from packager.machine import NotReady


def _away(mp: pytest.MonkeyPatch) -> None:
    """The packager's own look at any file fails, whatever a tool says."""
    mp.setattr(pk, "storage_fails", lambda _path: EIO)


def test_a_pass_that_fails_while_the_storage_does_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _tracks(monkeypatch, lambda asked: BROKEN if len(asked) > 1 else None)
    _away(monkeypatch)
    with pytest.raises(NotReady, match=EIO):
        _extract(tmp_path, "subrip", "subrip")
    assert ran == [[0, 1]]                  # and no track is tried alone


def test_a_track_that_runs_over_while_the_storage_fails_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", run)
    _away(monkeypatch)
    with pytest.raises(NotReady, match=EIO):
        _extract(tmp_path, "hdmv_pgs_subtitle")


@pytest.mark.parametrize("tool", ["mkvmerge", "mkvextract"])
def test_a_vobsub_run_that_fails_while_the_storage_does_is_waited_for(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    identified = {"container": {"recognized": True, "type": "Matroska"},
                  "tracks": [{"id": 1, "properties": {"codec_id": "S_VOBSUB"}}]}

    def run(args, **kwargs):
        if args[0] == tool:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(2, args, "Error: it did not work", "")
            return subprocess.CompletedProcess(args, 2, "Error: it did not work", "")
        return subprocess.CompletedProcess(args, 0, json.dumps(identified), "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", run)
    (tmp_path / "subs").mkdir()
    _away(monkeypatch)
    with pytest.raises(NotReady, match=EIO):
        _extract(tmp_path, "dvd_subtitle")


def test_no_memory_is_waited_for_and_not_blamed_on_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tracks(monkeypatch, lambda _asked: os.strerror(errno.ENOMEM))
    with pytest.raises(NotReady, match="no memory") as raised:
        _extract(tmp_path, "subrip")
    assert raised.value.limited


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EROFS], ids=["no-room", "read-only"])
def test_a_run_that_may_not_write_fails_and_leaves_no_track_out(
    number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tracks(monkeypatch, lambda _asked: f"a.vtt: {os.strerror(number)}")
    with pytest.raises(pk.PackageError, match=os.strerror(number)):
        _extract(tmp_path, "subrip")


@pytest.mark.parametrize(("number", "raised"), [
    (errno.EIO, NotReady), (errno.ESTALE, NotReady), (errno.EACCES, pk.PackageError),
], ids=["io", "stale", "denied"])
def test_a_look_that_fails_never_says_that_a_file_is_not_there(
    number: int, raised: type[Exception], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "original.mkv"
    path.write_bytes(b"x")
    assert pk._is_there("x", path) and not pk._is_there("x", tmp_path / "gone.mkv")
    _looks(monkeypatch, path, lambda: number)
    with pytest.raises(raised):
        pk._is_there("x", path)


def test_an_empty_font_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    said = _said(rig)
    monkeypatch.setitem(FONT, "extradata_size", 0)
    ran = _fonts(monkeypatch)
    rig.run()
    _went_well(rig)
    assert "dump" not in ran
    assert _details(said).endswith(" fonts_left_out=fancy.ttf"), _details(said)


def test_an_attachment_of_which_not_even_the_first_bytes_are_had_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    said = _said(rig)
    monkeypatch.setitem(FONT, "tags", {})       # nothing says what it is
    _fonts(monkeypatch, dump=lambda: BROKEN)    # nor does a run give its bytes
    monkeypatch.setattr(rec, "attachment_heads", lambda *_args: {})
    rig.run()
    _went_well(rig)
    assert _details(said).endswith(" fonts_left_out=stream3"), _details(said)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_wait_leaves_no_failed_sentinel(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)
    _converts(monkeypatch, lambda: away[0] if away else None)
    seen: list[Path] = []
    waited = rig.broker.stop.on_wait

    def look(waits: int) -> None:
        seen.extend(tmp_path.rglob(".failed"))
        waited(waits)

    rig.broker.stop.on_wait = look
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS and seen == []
    _went_well(rig)


@pytest.mark.parametrize("job", EXTRAS)
def test_an_extra_whose_storage_fails_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)
    _fonts(monkeypatch, probe=lambda: away[0] if away else None)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)


@pytest.mark.parametrize("job", EXTRAS)
def test_an_extras_step_names_what_its_package_lacks(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _fonts(monkeypatch, probe=lambda: BROKEN)
    rig.run()
    _went_well(rig)
    assert _details(said).endswith(" fonts_left_out=unread"), _details(said)
