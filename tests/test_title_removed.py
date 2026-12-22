"""A title removed while the packager works on it: the run writes nothing
more, the original stays where it was and the message is done. Only the
catalog's "no such item" says so.

On the rig of test_catalog_away.py, through the real client."""

from __future__ import annotations

import httpx
import pytest
from test_catalog_away import ITEM, NO_ROUTE, Rig, rigs
from test_library_flow import Binaries, Catalog, Share
from test_library_modes import NAME, _taken_in, go


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


@pytest.fixture
def share(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Share:
    return Share(tmp_path, monkeypatch)


@pytest.fixture
def binaries(monkeypatch: pytest.MonkeyPatch) -> Binaries:
    return Binaries(monkeypatch)


def _unknown() -> httpx.Response:
    """What the catalog answers a step of a title there is not."""
    return httpx.Response(404, json={"error": f"no such item: {ITEM}"})


def _nothing_of_it(rig: Rig, logs: list[dict], original: bytes) -> None:
    assert rig.broker.committed == 1 and rig.broker.stop.waited == []
    assert rig.timeline == ["commit"]                        # no result, no package
    assert rig.catalog.rows == 0 and rig.catalog.errors == []
    assert [e["step"] for e in logs if e["event"] == "packager.item.gone"] == [rig.step]
    assert rig.share.original.read_bytes() == original
    assert not rig.share.item_dir.exists()                   # no folder in the library
    assert not rig.share.staging.exists()
    assert not (rig.share.lib / "packages" / "movies").exists()
    assert rig.takein or rig.inbox.exists()                  # the handoff is not this run's


@rigs(["item-v1", "item-v2", "takein-v2"])
def test_a_title_removed_before_the_run_writes_keeps_its_original_where_it_is(rig: Rig) -> None:
    original = rig.share.original.read_bytes()
    rig.catalog.answers["heartbeat"] = [_unknown()]
    logs = rig.run()
    assert rig.binaries.builds == 0
    _nothing_of_it(rig, logs, original)


@rigs(["item-v2", "takein-v2"])
def test_a_title_removed_during_the_run_leaves_no_folder_in_the_library(rig: Rig) -> None:
    original = rig.share.original.read_bytes()
    rig.catalog.answers["heartbeat"] = [None, _unknown()]     # asked again, before the move
    logs = rig.run()
    assert rig.binaries.builds == (0 if rig.takein else 1)
    _nothing_of_it(rig, logs, original)


def test_a_title_removed_while_its_package_is_added_keeps_its_version_as_it_was(
    binaries: Binaries, share: Share,
) -> None:
    add = _taken_in(share)
    original = (share.version_dir / NAME).read_bytes()

    class Removed(Catalog):
        def title_gone(self, _id: str, **_kw: object) -> bool:
            return True

    catalog = Removed()
    go(add, catalog)
    assert binaries.builds == 1 and catalog.statuses == ["in_progress"]
    assert catalog.handovers == []
    assert sorted(p.name for p in share.version_dir.iterdir()) == sorted([NAME, "version.json"])
    assert (share.version_dir / NAME).read_bytes() == original
    assert not share.staging.exists()


# Each a new answer: a 404 that does not name the title among them.
OTHERS = {
    "400": lambda: 400,
    "404, no words": lambda: 404,
    "404, a page": lambda: httpx.Response(404, text="404 page not found"),
    "404, other words": lambda: httpx.Response(404, json={"error": "no such route"}),
    "404, a list": lambda: httpx.Response(404, json=["no such item"]),
    "409": lambda: 409,
    "410": lambda: httpx.Response(410, json={"error": f"no such item: {ITEM}"}),
    "500": lambda: 500,
    "503": lambda: 503,
    "no answer": lambda: NO_ROUTE,
}


@rigs(["item-v1", "item-v2", "takein-v2"])
@pytest.mark.parametrize("how", OTHERS.values(), ids=OTHERS)
def test_no_other_answer_ends_a_run(rig: Rig, how) -> None:
    rig.catalog.answers["heartbeat"] = [how(), how()]         # both times it is asked
    logs = rig.run()
    rig.ended_well()
    assert [e for e in logs if e["event"] == "packager.item.gone"] == []
