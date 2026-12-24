"""The catalog is asked once more right before a run puts what it built in
place, on every layout and for an extra. A title removed meanwhile gets
nothing; a catalog that can't be asked has not said so, and is waited for with
what was built.

On the rig of test_catalog_away.py, through the real client."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs
from test_catalog_away import ALL, NO_ROUTE, Rig, rigs
from test_library_flow import EXTRA, ITEM, VERSION, Binaries, Catalog, Share, _Killed
from test_library_modes import NAME, _taken_in, go

from packager import library, worker
from packager import packager as pk


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def _gone(rig: Rig, ident: str | None = None) -> httpx.Response:
    """What the catalog answers a report of one there is not."""
    what, own = ("extra", EXTRA) if rig.extra else ("item", ITEM)
    return httpx.Response(404, json={"error": f"no such {what}: {ident or own}"})


def _asked(rig: Rig, *answers: object) -> None:
    """The answers of the reports that a run goes on: the one at its start,
    then those right before it puts what it built in place."""
    rig.catalog.answers["heartbeat"] = [None, *answers]


def _built(rig: Rig) -> bool:
    """Whether what a run built is in a staging folder, and not in place."""
    if rig.v2:
        root = rig.share.work / "staging" / (f"extra-{EXTRA}" if rig.extra else VERSION)
        return root.is_dir() and any(root.rglob("*.m4s" if not rig.takein else "version.json"))
    root = pk._item_root(EXTRA, "extra") if rig.extra else pk._item_root(ITEM, "movie")
    return any((root / pk.STAGING_DIR).rglob("*.m4s")) and not (root / "hls").exists()


def _placed(rig: Rig) -> Path:
    if rig.extra:
        return rig.x.extra_dir if rig.v2 else pk._item_root(EXTRA, "extra")
    return rig.share.version_dir if rig.v2 else pk._item_root(ITEM, "movie")


def _nothing_of_it(rig: Rig, logs: list[dict]) -> None:
    assert rig.broker.committed == 1
    assert rig.timeline == ["commit"]                        # no result, no package
    assert rig.catalog.rows == 0 and rig.catalog.errors == []
    what = "packager.extra.gone" if rig.extra else "packager.item.gone"
    assert [e["event"] for e in logs if e["event"].endswith(".gone")] == [what]
    assert not _placed(rig).exists()
    if rig.v2:
        assert not rig.share.work.joinpath("staging").exists() \
            or list(rig.share.work.joinpath("staging").iterdir()) == []
        assert not rig.share.item_dir.joinpath("versions").exists()
        assert not rig.share.item_dir.joinpath("sources").exists()
    assert rig.takein or rig.inbox.exists()                  # the handoff is not this run's


@rigs(ALL)
def test_a_title_removed_while_it_was_built_gets_nothing(rig: Rig) -> None:
    original = rig.share.original.read_bytes()
    _asked(rig, _gone(rig))
    logs = rig.run()
    assert rig.binaries.builds == (0 if rig.takein else 1)
    assert rig.broker.stop.waited == []
    _nothing_of_it(rig, logs)
    assert rig.share.original.read_bytes() == original


@rigs(["item-v1", "extra-v1"])
def test_the_package_in_place_before_stays(rig: Rig) -> None:
    root = _placed(rig)
    root.mkdir(parents=True)
    (root / ".complete").write_text("an earlier run's\n")
    _asked(rig, _gone(rig))
    rig.run()
    assert sorted(p.name for p in root.iterdir()) == [".complete"]
    assert (root / ".complete").read_text() == "an earlier run's\n"


@rigs(["item-v1", "extra-v1"])
def test_an_empty_folder_that_was_there_before_stays(rig: Rig) -> None:
    root = _placed(rig)
    root.mkdir(parents=True)
    _asked(rig, _gone(rig))
    rig.run()
    assert root.is_dir() and list(root.iterdir()) == []


# Each says nothing of the title: a 404 among them that is not the catalog's
# own, or not of this one.
CANT_BE_ASKED = {
    "no answer": lambda rig: NO_ROUTE,
    "401": lambda rig: 401,
    "403": lambda rig: 403,
    "408": lambda rig: 408,
    "429": lambda rig: 429,
    "502": lambda rig: 502,
    "503": lambda rig: 503,
    "404, no words": lambda rig: 404,
    "404, a page": lambda rig: httpx.Response(404, text="404 page not found"),
    "404, other words": lambda rig: httpx.Response(404, json={"error": "no such route"}),
    "404, a list": lambda rig: httpx.Response(404, json=["no such item"]),
    "404, another one": lambda rig: _gone(rig, "11111111-2222-4333-8444-555555555555"),
}


@rigs(ALL)
@pytest.mark.parametrize("how", CANT_BE_ASKED.values(), ids=CANT_BE_ASKED)
def test_a_catalog_that_cant_be_asked_is_waited_for_with_what_was_built(rig: Rig, how) -> None:
    # Longer than a plain 500 is waited on. A 401 is asked once more with a
    # new token, in the same try.
    tries = 2 if how(rig) == 401 else 1
    _asked(rig, *[how(rig) for _ in range(14 * tries)])
    meanwhile: list[tuple[bool, bool, list]] = []
    rig.broker.stop.on_wait = lambda _n: meanwhile.append(
        (_built(rig), _placed(rig).joinpath(".complete").exists(), list(rig.timeline)))
    logs = rig.run()
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 14
    assert meanwhile == [(True, False, [])] * 14
    assert [e for e in logs if e["event"].endswith(".gone")] == []
    rig.ended_well()                                         # built once


@rigs(ALL)
def test_gone_after_a_wait_drops_what_was_built(rig: Rig) -> None:
    _asked(rig, 503, 503, _gone(rig))
    logs = rig.run()
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 2
    _nothing_of_it(rig, logs)


@rigs(["item-v1", "extra-v1"])
def test_what_another_put_into_the_title_s_folder_stays(rig: Rig) -> None:
    _asked(rig, 503, _gone(rig))
    root = _placed(rig)
    rig.broker.stop.on_wait = lambda _n: (root / "poster.jpg").write_text("another's\n")
    rig.run()
    assert rig.broker.committed == 1 and rig.catalog.errors == []
    assert [p.name for p in root.iterdir()] == ["poster.jpg"]


@rigs(ALL)
@pytest.mark.parametrize("how", [500, httpx.DecodingError("not gzip")], ids=["500", "undecoded"])
def test_a_plain_500_is_not_waited_for_without_end(rig: Rig, how: object) -> None:
    _asked(rig, *[how] * 11)
    logs = rig.run()
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 10
    assert len([e for e in logs if e["event"].endswith(".catalog.not_asked")]) == 1
    rig.ended_well()


@rigs(ALL)
@pytest.mark.parametrize("how", [400, 409, 410, 422])
def test_another_refusal_does_not_say_the_title_is_gone(rig: Rig, how: int) -> None:
    _asked(rig, how)
    rig.run()
    assert rig.broker.stop.waited == []
    rig.ended_well()


@rigs(ALL)
def test_a_packager_that_stops_while_it_waits_puts_nothing_in_place(rig: Rig) -> None:
    _asked(rig, 503)
    rig.broker.stop.on_wait = lambda _n: rig.broker.stop.set()
    rig.run()
    assert rig.broker.committed == 0 and rig.timeline == []
    assert rig.catalog.errors == []
    assert not _placed(rig).joinpath(".complete").exists()
    assert not _placed(rig).joinpath("version.json").exists()


@rigs(["item-v1", "item-v2", "takein-v2"])
def test_a_404_of_another_title_does_not_end_a_run_as_it_begins(rig: Rig) -> None:
    rig.catalog.answers["heartbeat"] = [_gone(rig, "11111111-2222-4333-8444-555555555555")]
    rig.run()
    rig.ended_well()


def test_the_rest_of_an_add_is_not_put_in_place_for_a_title_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    share, binaries = Share(tmp_path, monkeypatch), Binaries(monkeypatch)
    add = _taken_in(share)
    original = (share.version_dir / NAME).read_bytes()

    def dies(src: Path, dst: Path, *_rest: object) -> None:
        if Path(dst) == share.version_dir / "package.json":
            raise _Killed
        rename(src, dst)

    rename = library.os.rename
    with monkeypatch.context() as m:
        m.setattr(library.os, "rename", dies)
        with pytest.raises(_Killed):
            go(add, Catalog())
    before = sorted(p.name for p in share.version_dir.iterdir())
    assert ".complete" not in before and share.staging.exists()

    class Removed(Catalog):
        def title_gone(self, _id: str, **_kw: object) -> bool:
            return True

    catalog = Removed()
    with capture_logs() as logs:
        go(add, catalog)
    assert [e["event"] for e in logs if e["event"].endswith(".gone")] == ["packager.item.gone"]
    assert catalog.handovers == [] and binaries.builds == 1
    assert sorted(p.name for p in share.version_dir.iterdir()) == before
    assert (share.version_dir / NAME).read_bytes() == original
    assert not share.staging.exists()
