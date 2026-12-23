"""Placing what a run finished: the library's share gone as it does, its empty
mount point left, and two runs of one title, the slower of which finds that
the faster one did everything.

On the rig of test_catalog_away.py."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from test_catalog_away import ALL, BASE, COMPLETE, EXTRAS, ITEMS, STEP, STEPS, Rig
from test_library_flow import EXTRA, ITEM, Binaries, Share

from packager import extras, library, machine, records, worker
from packager import packager as pk
from packager.katalog import KatalogClient


def _rig(kind: str, tmp_path: Path, mp: pytest.MonkeyPatch) -> Rig:
    rig = Rig(kind, Share(tmp_path, mp), Binaries(mp), mp)
    pk.PACKAGES_ROOT.mkdir(exist_ok=True)
    return rig


class _Mount:
    """The library's share at its mount point: gone, the mount point is an
    empty folder."""

    def __init__(self, lib: Path, tmp_path: Path) -> None:
        self.lib, self.away = lib, tmp_path / "away"
        self.gone = False
        self.made: list[str] | None = None       # what was made in the mount point

    def go(self) -> None:
        self.lib.rename(self.away)
        self.lib.mkdir()
        self.gone = True

    def back(self) -> None:
        if self.gone:
            self.made = sorted(str(p.relative_to(self.lib)) for p in self.lib.rglob("*"))
            shutil.rmtree(self.lib)
            self.away.rename(self.lib)
            self.gone = False


def _once(mp: pytest.MonkeyPatch, owner: object, name: str, first: Callable[[], object],
          *, nth: int = 1, when: Callable[..., bool] = lambda *_a, **_k: True) -> list[int]:
    """Do `first` right before the nth call of owner.name that `when`
    takes. Returns the calls seen."""
    real = getattr(owner, name)
    calls: list[int] = []

    def hooked(*args, **kwargs):
        if when(*args, **kwargs):
            calls.append(1)
            if len(calls) == nth:
                first()
        return real(*args, **kwargs)

    mp.setattr(owner, name, hooked)
    return calls


def _ended(rig: Rig) -> None:
    assert rig.catalog.errors == []
    assert rig.catalog.state == "ready" if rig.extra else rig.catalog.steps[rig.step] == "done"
    assert rig.package_whole()
    assert rig.broker.committed == len(rig.broker.messages)


# ------------------------------------------- the share gone as a run places

# What each job places: on library v2 a takein and an item's first version the
# source record, then the version; an extra its folder. The package store's
# layout swaps a package in.
PLACES = [("item-v1", 1), ("extra-v1", 1), ("item-v2", 1), ("item-v2", 2), ("extra-v2", 1),
          ("takein-v2", 1), ("takein-v2", 2)]


@pytest.mark.parametrize(("kind", "nth"), PLACES,
                         ids=[f"{kind}-{nth}" for kind, nth in PLACES])
def test_a_share_gone_right_before_a_run_places_gets_nothing_in_its_mount_point(
    kind: str, nth: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(kind, tmp_path, monkeypatch)
    mount = _Mount(rig.share.lib, tmp_path)
    owner, name = (library, "place") if rig.v2 else (pk, "_swap_in")
    calls = _once(monkeypatch, owner, name, mount.go, nth=nth)
    rig.broker.stop.on_wait = lambda _waits: mount.back()
    rig.run()
    assert len(calls) >= nth and mount.made == []
    assert rig.broker.stop.waited
    _ended(rig)


@pytest.mark.parametrize("kind", ["item-v2", "extra-v2", "takein-v2"])
def test_a_share_gone_between_the_look_and_the_first_folder_gets_nothing(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(kind, tmp_path, monkeypatch)
    mount = _Mount(rig.share.lib, tmp_path)
    calls = _once(monkeypatch, os, "mkdir", mount.go,
                  when=lambda path, *_a, **_k: Path(path).name == "movies")
    rig.broker.stop.on_wait = lambda _waits: mount.back()
    rig.run()
    assert calls and mount.made == []
    assert rig.broker.stop.waited
    _ended(rig)


def test_a_share_gone_as_an_original_goes_back_gets_nothing_in_its_mount_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    share = Share(tmp_path, monkeypatch)
    library.open_staging(share.staging)
    (share.staging / "version").mkdir()
    library.move_original_in(share.original, share.staging / "version" / "original.mkv",
                             share.staging)
    mount = _Mount(share.lib, tmp_path)
    with monkeypatch.context() as hooks:
        _once(hooks, os, "mkdir", mount.go,
              when=lambda path, *_a, **_k: Path(path).name == "incoming")
        assert not library.restore_original(share.staging)
    mount.back()
    assert mount.made == []
    assert library.restore_original(share.staging) and share.original.is_file()


def test_no_folder_is_made_beside_a_folder_that_is_not_there(tmp_path: Path) -> None:
    (tmp_path / "library").mkdir()
    held = tmp_path / "library" / ".work" / "staging"
    target = tmp_path / "library" / "movies" / "f0"
    with pytest.raises(machine.FolderMissing):
        machine.make_beside(held, target)
    assert not any((tmp_path / "library").iterdir())
    held.mkdir(parents=True)
    machine.make_beside(held, target)
    machine.make_beside(held, target)            # there already: as it is
    assert target.is_dir()


def test_an_original_goes_back_into_a_folder_that_was_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    share = Share(tmp_path, monkeypatch)
    library.open_staging(share.staging)
    (share.staging / "version").mkdir()
    library.move_original_in(share.original, share.staging / "version" / "original.mkv",
                             share.staging)
    shutil.rmtree(share.work / "incoming")
    assert library.restore_original(share.staging) and share.original.is_file()


# ----------------------------------------------------- two runs of one title

def _another_run(rig: Rig) -> None:
    """A second run of the title, start to end."""
    client = KatalogClient(BASE, f"{BASE}/token", "worker", "not-a-secret")
    client._http = httpx.Client(transport=httpx.MockTransport(rig.catalog))
    options = pk.PackageOptions(old_package_grace_seconds=0)
    if rig.extra:
        extras._handle_extra(EXTRA, rig.event(), client, options)
    else:
        worker._handle_message(ITEM, client, options, takein=rig.takein)


@pytest.mark.parametrize("kind", ALL)
def test_a_run_that_finds_its_folder_gone_records_nothing_over_the_other(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(kind, tmp_path, monkeypatch)
    if rig.takein:
        owner, name = records, "probe_original"
    else:
        owner, name = library if rig.v2 else pk, "_verify_staged"
    calls = _once(monkeypatch, owner, name, lambda: _another_run(rig))
    rig.run()
    assert len(calls) >= 2
    _ended(rig)


@pytest.mark.parametrize("kind", [*ITEMS, *EXTRAS])
def test_a_run_that_first_looks_once_the_handoff_is_gone_records_nothing_over_the_other(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other run packaged it and deleted it: this one finds none, which
    alone would fail the step."""
    rig = _rig(kind, tmp_path, monkeypatch)
    calls = _once(monkeypatch, library, "handoff_id", lambda: _another_run(rig))
    rig.run()
    assert len(calls) >= 2
    _ended(rig)


@pytest.mark.parametrize("kind", ALL)
def test_a_run_whose_package_is_refused_after_the_other_records_no_failure(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(kind, tmp_path, monkeypatch)
    serve = rig.catalog._serve
    handed: list[int] = []

    def refuses_the_slower(call: str, path: str, body: dict | None):
        if call == COMPLETE:
            handed.append(1)
            if len(handed) == 1:
                _another_run(rig)
                return httpx.Response(409, json={"error": "there already"})
        return serve(call, path, body)

    rig.catalog._serve = refuses_the_slower        # type: ignore[method-assign]
    rig.run()
    assert len(handed) >= 2
    assert rig.catalog.errors == []
    assert rig.catalog.state == "ready" if rig.extra else rig.catalog.steps[rig.step] == "done"
    assert rig.broker.committed == 1


def _fails_its_check(rig: Rig, mp: pytest.MonkeyPatch, then: Callable[[], object]) -> None:
    """The run's package fails the check of what was staged."""
    def fails(*_a, **_k) -> None:
        then()
        raise pk.PackageError("package incomplete")

    mp.setattr(library if rig.v2 else pk, "_verify_staged", fails)


def _finished(rig: Rig) -> None:
    """Another run records the title done."""
    if rig.extra:
        rig.catalog.state = "ready"
    else:
        rig.catalog.steps[rig.step] = "done"


@pytest.mark.parametrize("kind", [*ITEMS, *EXTRAS])
def test_a_failure_the_catalog_did_not_take_is_not_sent_over_another_runs_done(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(kind, tmp_path, monkeypatch)
    _fails_its_check(rig, monkeypatch, lambda: rig.away(STEP, 503, 1))
    rig.broker.stop.on_wait = lambda _waits: _finished(rig)
    rig.run()
    assert rig.broker.stop.waited and rig.broker.committed == 1
    assert rig.catalog.errors == [] and rig.binaries.builds == 1


@pytest.mark.parametrize("kind", [*ITEMS, *EXTRAS])
def test_a_failure_waits_for_a_catalog_that_cannot_say_how_the_title_stands(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And the run is not made again for it."""
    rig = _rig(kind, tmp_path, monkeypatch)
    call = "record" if rig.extra else STEPS
    _fails_its_check(rig, monkeypatch, lambda: rig.away(call, 503, 2))
    rig.run()
    assert len(rig.broker.stop.waited) == 2 and rig.broker.committed == 1
    assert rig.catalog.errors == ["package incomplete"] and rig.binaries.builds == 1
    assert (rig.step, "failed") in rig.timeline
