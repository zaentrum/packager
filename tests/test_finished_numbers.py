"""Finished packages are given their numbers (finished_numbers.py): only by
hand, only a whole package, nothing but the numbers, and a run that is stopped
or meets another leaves every record whole or one the next run finishes."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import pytest
from test_measured import AAC, ASS, GROUP, LAVC, VTT, init, rendition, segment

from packager import finished_numbers as fin
from packager import libv2_records as rec

ITEM = "c0ffee00-0000-4000-8000-0000000000f1"
OTHER = "c0ffee00-0000-4000-8000-0000000000f2"
SOURCE = "5011ce00-0000-4000-8000-0000000000f1"
VERSION = "7e510000-0000-4000-8000-0000000000f1"
AT = "2026-10-06T10:00:00Z"
SURROUND = [(1536, 0)] * 3


def _source(item_dir: Path, codec: str = "dts", channels: int = 6) -> None:
    folder = item_dir / "sources" / SOURCE
    folder.mkdir(parents=True)
    body = rec.json_bytes({"sourceId": SOURCE, "streams": [
        {"index": 0, "type": "video", "codec": "h264"},
        {"index": 1, "type": "audio", "codec": codec, "channels": channels}]})
    (folder / "source.json").write_bytes(body)
    (folder / "checksums.sha256").write_bytes(
        rec.checksums([rec.record_entry("source.json", body)])[0])


def _close(folder: Path, **more: object) -> None:
    """The records of a version folder as a packager before the numbers wrote
    them; `more` is what its record says otherwise."""
    version = rec.json_bytes({"versionId": VERSION, "sourceIds": [SOURCE], "originalFiles": []})
    (folder / "version.json").write_bytes(version)
    listed = [rec.record_entry("version.json", version),
              *rec.package_files(str(folder), rec.PACKAGE_DIRS)]
    manifest = {
        "packagedAt": AT, "packager": "packager", "durationMs": 2002,
        "renditions": {
            "video": [{"id": "v0", "dir": "hls/v0", "codec": "hvc1", "segments": 2}],
            "audio": [{"id": "a0", "dir": "hls/a0", "codec": "mp4a.40.2", "segments": 1,
                       "sourceStreamIndex": 1}],
            "audioSurround": [{"id": "a1", "dir": "hls/a1", "codec": "ec-3", "segments": 1,
                               "sourceStreamIndex": 1, "channels": 6}]},
        "subtitles": [{"id": "sub0", "path": "subs/0.vtt", "format": "webvtt",
                       "styled": {"path": "subs/0.ass", "format": "ass"}}]}
    package, _ = rec.package_record(VERSION, manifest, listed)
    package.update(more)
    body = rec.json_bytes(package)
    (folder / "checksums.sha256").write_bytes(rec.checksums(listed)[0])
    (folder / "package.json").write_bytes(body)
    (folder / ".complete").write_bytes(rec.complete(body))


def _version(root: Path, item: str = ITEM, **more: object) -> Path:
    item_dir = root / "movies" / item[:2] / item
    folder = item_dir / "versions" / VERSION
    rendition(folder / "hls/v0", init(1000, edits=[(0, 80)]), segment(0, GROUP),
              segment(160, GROUP))
    rendition(folder / "hls/a0", init(48000, rate=48000), segment(0, AAC, LAVC))
    rendition(folder / "hls/a1", init(48000, rate=48000), segment(0, SURROUND))
    (folder / "hls/master.m3u8").write_text("#EXTM3U\n")
    (folder / "subs").mkdir()
    (folder / "subs/0.vtt").write_text(VTT)
    (folder / "subs/0.ass").write_text(ASS)
    _source(item_dir)
    _close(folder, **more)
    return folder


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def _record(folder: Path) -> dict:
    return json.loads((folder / "package.json").read_text())


def _numbers(package: dict) -> list[dict]:
    kinds = package["renditions"]
    entries = [*kinds["video"], *kinds["audio"], *kinds["audioSurround"], *package["subtitles"],
               *(s["styled"] for s in package["subtitles"])]
    return [{k: v for k, v in e.items() if k in ("startMs", "pictures", "cues", "emptyCues")}
            for e in entries]


GIVEN = [{"startMs": 0, "pictures": 8}, {"startMs": 21}, {"startMs": 5},
         {"cues": 2, "emptyCues": 0}, {"cues": 1, "emptyCues": 0}]


def test_a_dry_run_writes_nothing(tmp_path: Path, capsys) -> None:
    _version(tmp_path)
    before = _tree(tmp_path)
    assert fin.main([str(tmp_path)]) == 0
    assert _tree(tmp_path) == before
    said = capsys.readouterr().out
    assert "8 added" in said and "--apply writes them" in said


def test_a_package_is_given_its_numbers_and_nothing_else(tmp_path: Path, capsys) -> None:
    folder = _version(tmp_path)
    before, was = _tree(folder), _record(folder)
    assert _numbers(was) == [{}] * 5
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert "8 added" in capsys.readouterr().out
    after, now = _tree(folder), _record(folder)
    assert {n for n in after if after[n] != before.get(n)} == {"package.json", ".complete"}
    assert set(after) == set(before)
    assert _numbers(now) == GIVEN
    assert rec.chain_problems(str(folder), full=True) == []
    # Without the numbers it is the record it was, to its createdAt.
    for e in [*(r for kind in now["renditions"].values() for r in kind),
              *now["subtitles"], now["subtitles"][0]["styled"]]:
        for key in ("startMs", "pictures", "cues", "emptyCues"):
            e.pop(key, None)
    assert rec.json_bytes(now) == before["package.json"]
    # What it replaced is kept.
    kept = _tree(tmp_path / fin.JOURNAL / "before")
    assert sorted(kept.values()) == sorted([before["package.json"], before[".complete"]])


def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    _version(tmp_path)
    assert fin.main([str(tmp_path), "--apply"]) == 0
    before = _tree(tmp_path)
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert _tree(tmp_path) == before


def test_only_the_items_asked_for(tmp_path: Path) -> None:
    one, other = _version(tmp_path), _version(tmp_path, OTHER)
    assert fin.main([str(tmp_path), "--apply", "--items", OTHER]) == 0
    assert _numbers(_record(one)) == [{}] * 5 and _numbers(_record(other)) == GIVEN


def test_the_versions_of_an_episode_too(tmp_path: Path) -> None:
    folder = _version(tmp_path / "x")
    item = folder.parent.parent
    episode = tmp_path / "series" / "ab" / OTHER / "episodes" / ITEM
    episode.parent.mkdir(parents=True)
    item.rename(episode)
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert _numbers(_record(episode / "versions" / VERSION)) == GIVEN


# ---------------------------------------------------------------- what gets none

def _damage(folder: Path, name: str) -> None:
    """Another byte in a file, its size as it was."""
    data = bytearray((folder / name).read_bytes())
    data[-1] ^= 1
    (folder / name).write_bytes(data)


@pytest.mark.parametrize(("spoil", "why"), [
    (lambda f: _damage(f, "subs/0.ass"), "subs/0.ass is not the file its checksum names"),
    (lambda f: _damage(f, "hls/v0/playlist.m3u8"), "playlist.m3u8 is not the file"),
    (lambda f: _damage(f, "hls/a0/init.mp4"), "init.mp4 is not the file"),
    (lambda f: (f / "hls/v0/seg-00002.m4s").unlink(), "which is not here"),
    (lambda f: (f / ".complete").write_text("sha256:" + "0" * 64 + "\n"), "does not name"),
    (lambda f: _close(f, state="stale"), "not complete"),
    (lambda f: (f / "package.json").write_text("{"), "can't be read"),
])
def test_a_package_that_is_not_whole_is_a_conflict(tmp_path: Path, capsys, spoil, why: str) -> None:
    folder = _version(tmp_path)
    good = _version(tmp_path, OTHER)
    spoil(folder)
    before = _tree(folder)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    assert why in capsys.readouterr().out
    assert _tree(folder) == before
    assert _numbers(_record(good)) == GIVEN                # and the others get theirs


def test_pending_checksums_and_an_unfinished_package_are_passed_over(
    tmp_path: Path, capsys,
) -> None:
    pending, unfinished = _version(tmp_path), _version(tmp_path, OTHER)
    _close(pending, checksums={"file": "checksums.sha256", "algorithm": "sha256", "pending": True})
    (unfinished / ".complete").unlink()
    before = _tree(tmp_path / "movies")
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert _tree(tmp_path / "movies") == before
    assert "0 finished package(s)" in capsys.readouterr().out


def test_a_number_that_is_there_stays_and_another_one_is_a_conflict(
    tmp_path: Path, capsys,
) -> None:
    folder = _version(tmp_path)
    package = _record(folder)
    package["renditions"]["video"][0]["pictures"] = 8
    _close(folder, **package)
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert _numbers(_record(folder)) == GIVEN
    other = _version(tmp_path, OTHER)
    package = _record(other)
    package["renditions"]["video"][0]["pictures"] = 11
    _close(other, **package)
    before = _tree(other)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    assert "says pictures 11, and has 8" in capsys.readouterr().out
    assert _tree(other) == before


@pytest.mark.parametrize(("codec", "channels", "start"), [
    ("dts", 6, 5),              # encoded: ffmpeg's 256 samples lie before it
    ("ac3", 6, 5),
    ("eac3", 6, 0),             # a copy: nothing does
    ("eac3", 8, None),          # neither is known
    (None, 6, None),
])
def test_how_a_surround_sound_was_made(tmp_path: Path, capsys, codec, channels, start) -> None:
    folder = _version(tmp_path)
    source = folder.parent.parent / "sources" / SOURCE
    for p in source.iterdir():
        p.unlink()
    source.rmdir()
    _source(folder.parent.parent, codec or "eac3", channels)
    if codec is None:                                    # a record its checksums don't hold
        body = (source / "source.json").read_bytes()
        (source / "source.json").write_bytes(body + b"\n")
    assert fin.main([str(tmp_path), "--apply"]) == 0
    said = _record(folder)["renditions"]["audioSurround"][0]
    assert said.get("startMs") == start and ("startMs" in said) == (start is not None)
    assert ("left out hls/a1: startMs" in capsys.readouterr().out) == (start is None)


# ---------------------------------------------------------------- stopped, and two at once

class Stopped(Exception):
    pass


@pytest.mark.parametrize("step", range(10))
def test_a_run_stopped_anywhere_is_finished_by_the_next(
    tmp_path: Path, monkeypatch, step: int,
) -> None:
    whole = tmp_path / "whole"
    folder = _version(whole)
    before = _tree(folder)
    assert fin.main([str(whole), "--apply"]) == 0
    goal = _tree(folder)
    root = tmp_path / "library"
    folder = _version(root)
    seen = 0
    real_sync, real_replace = os.fsync, os.replace

    def stop() -> None:
        nonlocal seen
        seen += 1
        if seen == step + 1:
            raise Stopped

    monkeypatch.setattr(fin.os, "fsync", lambda fd: (stop(), real_sync(fd)))
    monkeypatch.setattr(fin.os, "replace", lambda a, b: (stop(), real_replace(a, b)))
    with pytest.raises(Stopped):
        fin.main([str(root), "--apply"])
    monkeypatch.undo()
    left = _tree(folder)
    # The record is the old one or the new one, whole; and where .complete
    # doesn't name it, no reader takes the package for finished.
    assert left["package.json"] in (before["package.json"], goal["package.json"])
    assert left[".complete"] == (before if step < 9 else goal)[".complete"]
    if left["package.json"] != before["package.json"] and step < 9:
        assert rec.chain_problems(str(folder)) == [".complete does not name this package.json"]
        assert fin.main([str(root)]) == 1                 # a dry run doesn't finish it
    assert fin.main([str(root), "--apply"]) == 0
    assert _tree(folder) == goal
    assert rec.chain_problems(str(folder), full=True) == []


def test_a_record_of_another_writer_is_not_finished(tmp_path: Path, monkeypatch) -> None:
    folder = _version(tmp_path)
    real = fin._put
    monkeypatch.setattr(fin, "_put", lambda p, d, **kw: (_ for _ in ()).throw(Stopped)
                        if p.name == ".complete" and p.parent == folder else real(p, d, **kw))
    with pytest.raises(Stopped):
        fin.main([str(tmp_path), "--apply"])
    monkeypatch.undo()
    ours, named = (folder / "package.json").read_bytes(), (folder / ".complete").read_bytes()
    # Another package.json; and ours, with a .complete that names a third one.
    for package, complete in ((b"{}", named), (ours, b"sha256:" + b"1" * 64 + b"\n")):
        (folder / "package.json").write_bytes(package)
        (folder / ".complete").write_bytes(complete)
        before = _tree(folder)
        assert fin.main([str(tmp_path), "--apply"]) == 1
        assert _tree(folder) == before


def test_a_run_stopped_while_it_wrote_its_journal(tmp_path: Path) -> None:
    folder = _version(tmp_path)
    journal = tmp_path / fin.JOURNAL / "numbers.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"after": "sha256:12')
    assert fin.main([str(tmp_path), "--apply"]) == 0
    assert _numbers(_record(folder)) == GIVEN
    cut, *lines = journal.read_text().splitlines()
    assert cut == '{"after": "sha256:12'
    assert [json.loads(x)["op"] for x in lines] == ["write", "written"]


def _other_writes(folder: Path, name: str, at: int, monkeypatch) -> bytes:
    """Another writer's `name`, put there while this run writes its file `at`
    (0: package.json, 1: .complete) to the disk, right before its rename."""
    other = b"{}\n" if name == "package.json" else b"sha256:" + b"1" * 64 + b"\n"
    real, written = os.fsync, []

    def sync(fd: int) -> None:
        real(fd)
        new = folder / ("package.json.tmp", ".complete.tmp")[at]
        if new.exists() and not written:
            written.append((folder / name).write_bytes(other))

    monkeypatch.setattr(fin.os, "fsync", sync)
    return other


@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("name", ["package.json", ".complete"])
def test_a_file_another_writes_right_before_the_rename_stays(
    tmp_path: Path, monkeypatch, capsys, name: str, at: int,
) -> None:
    folder = _version(tmp_path)
    files = set(_tree(folder))
    other = _other_writes(folder, name, at, monkeypatch)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    assert "written again meanwhile" in capsys.readouterr().out
    assert (folder / name).read_bytes() == other
    assert set(_tree(folder)) == files, "nothing of the run is left"
    assert ("startMs" in (folder / "package.json").read_text()) == (
        at == 1 and name == ".complete")


def test_a_package_another_is_about_to_write_again_stays(tmp_path: Path, monkeypatch) -> None:
    # Its .complete is taken away first.
    folder = _version(tmp_path)
    before, real = _tree(folder), fin._put

    def put(path: Path, data: bytes, **kw) -> None:
        if path.parent == folder:
            (folder / ".complete").unlink(missing_ok=True)
        real(path, data, **kw)

    monkeypatch.setattr(fin, "_put", put)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    del before[".complete"]
    assert _tree(folder) == before


def test_a_file_another_writes_while_a_run_is_finished_stays(tmp_path: Path, monkeypatch) -> None:
    folder = _version(tmp_path)
    old = (folder / ".complete").read_bytes()
    assert fin.main([str(tmp_path), "--apply"]) == 0
    journal = tmp_path / fin.JOURNAL / "numbers.jsonl"
    journal.write_text(journal.read_text().splitlines()[0] + "\n")
    (folder / ".complete").write_bytes(old)               # stopped between the two renames
    other = _other_writes(folder, ".complete", 1, monkeypatch)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    assert (folder / ".complete").read_bytes() == other


def test_a_second_run_at_the_same_time_writes_nothing(tmp_path: Path) -> None:
    folder = _version(tmp_path)
    before = _tree(folder)
    with fin.Journal(tmp_path).alone():
        with pytest.raises(SystemExit, match="another run"):
            fin.main([str(tmp_path), "--apply"])
        assert _tree(folder) == before
        assert fin.main([str(tmp_path)]) == 0             # a dry run may
    assert fin.main([str(tmp_path), "--apply"]) == 0


def test_without_a_lock_nothing_is_written(tmp_path: Path, monkeypatch) -> None:
    folder = _version(tmp_path)
    before = _tree(folder)

    def refused(_f, _how) -> None:
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", refused)
    with pytest.raises(SystemExit, match="gives no lock"):
        fin.main([str(tmp_path), "--apply"])
    assert _tree(folder) == before


def test_a_record_written_meanwhile_stays(tmp_path: Path, monkeypatch, capsys) -> None:
    folder = _version(tmp_path)
    real = fin.numbered

    def slow(f: Path):
        found = real(f)
        _close(folder, role="derived")
        return found

    monkeypatch.setattr(fin, "numbered", slow)
    assert fin.main([str(tmp_path), "--apply"]) == 1
    assert "written again meanwhile" in capsys.readouterr().out
    assert _record(folder)["role"] == "derived" and _numbers(_record(folder)) == [{}] * 5
    assert rec.chain_problems(str(folder)) == []


def test_nothing_but_a_person_starts_it() -> None:
    src = Path(fin.__file__).parent
    assert [p.name for p in src.glob("*.py")
            if "finished_numbers" in p.read_text() and p.name != "finished_numbers.py"] == []
