"""The start-up sweep beside a run of the same title: the sweep finds the
folder of a run that died long ago, and the title's next run makes it anew.
Neither may cost the other its original, of which there is one. With one
storage the two are threads of one process, with several two processes. And
what a NAS puts into a staging folder keeps no title from its package."""

from __future__ import annotations

import errno
import fcntl
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from test_catalog_away import Rig
from test_interrupted import _rig
from test_late_rename import _films, _run_until_done, _several

from packager import library
from packager import packager as pk

SEVERAL = pytest.mark.parametrize("several", [False, True], ids=["one", "several"])


def _with_a_dead_run(several: bool, folder: Path, mp: pytest.MonkeyPatch) -> Rig:
    rig = (_several if several else _rig)("item-v2", folder, mp)
    mp.setattr(library, "_waits", lambda _path: time.sleep(0.01))
    (rig.share.staging / "version" / "hls").mkdir(parents=True)
    (rig.share.staging / pk.SENTINEL).write_text("{}")
    _aged(rig.share.staging)
    return rig


def _aged(folder: Path) -> None:
    long_ago = time.time() - 3 * 24 * 3600
    for path in [*folder.rglob("*"), folder]:
        os.utime(path, (long_ago, long_ago))


class Sweeper(threading.Thread):
    """The sweep, held where it calls `self.here()` until it may go on."""

    def __init__(self, rig: Rig) -> None:
        super().__init__(daemon=True)
        self.rig, self.there, self.go_on = rig, threading.Event(), threading.Event()
        self.removed: int | None = None

    def run(self) -> None:
        self.removed = library.sweep_staging(self.rig.share.work)

    def here(self) -> None:
        if threading.current_thread() is self:
            self.there.set()
            assert self.go_on.wait(20)

    def ends(self) -> None:
        self.go_on.set()
        self.join(20)
        assert not self.is_alive()


def _held_once_it_emptied_the_folder(sweeper: Sweeper, mp: pytest.MonkeyPatch) -> None:
    emptied = library._emptied

    def held(staging_dir: Path) -> bool:
        said = emptied(staging_dir)
        sweeper.here()
        return said

    mp.setattr(library, "_emptied", held)


def _held_before_it_looks_again(sweeper: Sweeper, mp: pytest.MonkeyPatch) -> None:
    swept = library._staging_held

    def held(root: Path) -> object:
        sweeper.here()
        return swept(root)

    mp.setattr(library, "_staging_held", held)


def _when_the_run(at: str, rig: Rig, mp: pytest.MonkeyPatch, do: Callable[[], None]) -> None:
    done: list[int] = []

    def once() -> None:
        if not done:
            done.append(1)
            do()

    if at == "made its folder":
        opened = library.open_staging

        def opens(*args: object) -> None:
            opened(*args)
            once()

        mp.setattr(library, "open_staging", opens)
    elif at == "builds":
        rig.binaries.hooks.append(lambda _root: once())
    else:
        rename = os.rename

        def moves(src: object, dst: object, **kw: object) -> None:
            rename(src, dst, **kw)
            if Path(str(dst)) == rig.share.staging / "version" / "original.mkv":
                once()

        mp.setattr(os, "rename", moves)


def _packaged(rig: Rig, film: bytes) -> None:
    assert _films(rig, film) == [rig.share.version_dir / "original.mkv"]
    assert rig.catalog.steps["package"] == "done" and rig.catalog.errors == []


@SEVERAL
def test_a_run_waits_for_the_sweep_in_its_folder(
        several: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _with_a_dead_run(several, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    sweeper = Sweeper(rig)
    _held_once_it_emptied_the_folder(sweeper, monkeypatch)
    sweeper.start()
    assert sweeper.there.wait(20)
    built: list[int] = []

    def later() -> None:
        time.sleep(0.5)
        built.append(rig.binaries.builds)
        sweeper.ends()

    other = threading.Thread(target=later)
    other.start()
    _run_until_done(rig)
    other.join()
    assert built == [0] and sweeper.removed == 1
    _packaged(rig, film)


@SEVERAL
def test_a_run_leaves_an_original_to_the_sweep_that_puts_it_back(
        several: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _with_a_dead_run(several, tmp_path, monkeypatch)
    film, staging = rig.share.original.read_bytes(), rig.share.staging
    staged = staging / "version" / "original.mkv"
    library.move_original_in(rig.share.original, staged, staging)
    _aged(staging)
    sweeper, put_back = Sweeper(rig), library._put_back

    def held(*args: Path) -> bool:
        sweeper.here()
        return put_back(*args)

    monkeypatch.setattr(library, "_put_back", held)
    sweeper.start()
    assert sweeper.there.wait(20)
    found: list[bool] = []

    def later() -> None:
        time.sleep(0.5)
        found.extend(p.is_relative_to(staging) for p in _films(rig, film))
        sweeper.ends()

    other = threading.Thread(target=later)
    other.start()
    _run_until_done(rig)
    other.join()
    assert found == [True] and sweeper.removed == 1
    _packaged(rig, film)


@SEVERAL
@pytest.mark.parametrize("at", ["made its folder", "builds", "moved its original"])
def test_a_sweep_leaves_a_run_that_began_since_it_looked(
        at: str, several: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _with_a_dead_run(several, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    sweeper = Sweeper(rig)
    _held_before_it_looks_again(sweeper, monkeypatch)
    _when_the_run(at, rig, monkeypatch, sweeper.ends)
    sweeper.start()
    assert sweeper.there.wait(20)
    _run_until_done(rig)
    assert sweeper.removed == 0
    _packaged(rig, film)


@SEVERAL
@pytest.mark.parametrize("at", ["made its folder", "builds", "moved its original"])
def test_a_sweep_that_nothing_holds_back_leaves_a_run_all_the_same(
        at: str, several: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # No lock: the run is another machine's, or the storage refuses one.
    def flock(*_args: object) -> None:
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))

    monkeypatch.setattr(fcntl, "flock", flock)
    rig = _with_a_dead_run(several, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    sweeper = Sweeper(rig)
    _held_once_it_emptied_the_folder(sweeper, monkeypatch)
    _when_the_run(at, rig, monkeypatch, sweeper.ends)
    sweeper.start()
    assert sweeper.there.wait(20)
    _run_until_done(rig)
    assert sweeper.removed == 0
    _packaged(rig, film)


def test_the_sweep_passes_over_a_folder_another_keeps(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _with_a_dead_run(False, tmp_path, monkeypatch)
    monkeypatch.setattr(library, "_LOCK_SECONDS", 0)
    other = os.open(rig.share.staging.parent, os.O_RDONLY)
    fcntl.flock(other, fcntl.LOCK_EX)
    assert library.sweep_staging(rig.share.work) == 0 and rig.share.staging.is_dir()
    os.close(other)
    assert library.sweep_staging(rig.share.work) == 1 and not rig.share.staging.exists()
    # And there is no file more in the work tree for it.
    assert list(rig.share.staging.parent.iterdir()) == []


@pytest.mark.parametrize("name", ["version/original.mkv", "version.ended/original.mkv",
                                  library.ORIGINAL_NOTE])
def test_what_may_be_an_original_is_never_removed_by_a_listing(name: str, tmp_path: Path) -> None:
    there = tmp_path / "staging" / name
    there.parent.mkdir(parents=True)
    there.write_text("film")
    (tmp_path / "staging" / pk.SENTINEL).write_text("{}")
    assert not library._cleared(tmp_path / "staging")
    assert there.read_text() == "film" and (tmp_path / "staging" / pk.SENTINEL).exists()


# ---------------------------------------------------- what a NAS puts there

@SEVERAL
@pytest.mark.parametrize("met_by", ["run", "sweep"])
@pytest.mark.parametrize("name", [".@__thumb/default.jpg", "@eaDir/default.jpg", ".DS_Store"])
def test_what_a_nas_made_in_a_dead_runs_folder_goes_with_it(
        name: str, met_by: str, several: bool, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _with_a_dead_run(several, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    made = rig.share.staging / "version" / name
    made.parent.mkdir(exist_ok=True)
    made.write_bytes(b"thumb")
    _aged(rig.share.staging)
    if met_by == "sweep":
        assert library.sweep_staging(rig.share.work) == 1
        assert not rig.share.staging.exists()
    _run_until_done(rig)
    _packaged(rig, film)
