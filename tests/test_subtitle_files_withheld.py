"""A record the catalog hands out without its subtitle files, and says so
(`subtitleFilesWithheld`): nothing is packaged or taken in from it, nothing is
written to a step, and the event waits for a record that names them.

On the rig of test_catalog_away.py, through the real client."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from test_catalog_away import COMPLETE, NEXT_VERSION, Catalog, Rig, _encode_again, rigs
from test_library_flow import VERSION, Binaries, Share, _handoff
from test_library_modes import _taken_in

from packager import worker
from packager.katalog import KatalogClient, Unavailable

JOBS = ["item-v1", "item-v2", "takein-v2"]


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def _records(rig: Rig, mark: object, reads: range) -> None:
    """The records of these reads, counted from 1, come with `mark` for their
    subtitle files; the others as they are."""
    record, read = rig.record, [0]

    def told(catalog: Catalog) -> dict:
        read[0] += 1
        body = record(catalog)
        if read[0] in reads:
            body = {k: v for k, v in body.items() if k != "subtitleFiles"}
            body["subtitleFilesWithheld"] = mark
        return body

    rig.record = told                               # type: ignore[method-assign]


def _written(rig: Rig) -> list:
    """Everything the catalog was told: reports that a run goes on, step ends,
    packages and commits."""
    return [*rig.catalog.heard, *rig.timeline]


@rigs(JOBS)
def test_a_record_without_its_subtitle_files_is_waited_on_and_read_again(rig: Rig) -> None:
    # Longer than a plain 500 is waited on: no failure, as for an outage.
    _records(rig, True, range(1, 15))
    meanwhile: list = []
    rig.broker.stop.on_wait = lambda _n: meanwhile.extend([*_written(rig), rig.binaries.builds])
    logs = rig.run()
    assert meanwhile == [0] * 14                    # nothing built, nothing written
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 14
    assert [e["reason"] for e in logs if e["event"] == "packager.catalog.unavailable"] \
        == ["subtitle files withheld"] * 14
    rig.ended_well()


@rigs(["item-v2", "takein-v2"])
def test_a_record_that_says_none_were_withheld_runs(rig: Rig) -> None:
    _records(rig, False, range(1, 2))
    rig.run()
    assert rig.broker.stop.waited == []
    rig.ended_well()


@rigs(["item-v1", "item-v2"])
@pytest.mark.parametrize("now", [{"transcode": "pending"}, {"package": "done"}],
                         ids=["encoded again", "finished"])
def test_the_steps_are_read_again_while_it_waits(rig: Rig, now: dict) -> None:
    _records(rig, True, range(1, 100))
    rig.broker.stop.on_wait = lambda n: rig.catalog.steps.update(now) if n == 2 else None
    rig.run()
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 2
    assert rig.timeline == ["commit"] and rig.binaries.builds == 0 and rig.catalog.heard == []


@rigs(["item-v1", "item-v2"])
@pytest.mark.parametrize("steps", [
    {},
    {"package": "pending"},
    {"transcode": "skipped", "package": "pending"},
    {"transcode": "done", "package": "failed"},
    {"transcode": "done", "package": "failed", "takein": "done"},
], ids=["no step at all", "no transcode step", "no encode needed", "failed before",
        "taken in after it failed"])
def test_whenever_the_job_would_run_it_waits(rig: Rig, steps: dict) -> None:
    rig.catalog.steps = dict(steps)
    _records(rig, True, range(1, 4))
    rig.run()
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 3
    rig.ended_well()


# The two states in which the catalog answers a record of a title taken in,
# its subtitle file's storage away: an add that would build a package with no
# subtitles.
@pytest.mark.parametrize("steps", [
    {},
    {"transcode": "done", "package": "failed", "takein": "done"},
], ids=["no step at all", "taken in after it failed"])
def test_an_add_is_not_built_without_the_subtitle_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: dict,
) -> None:
    share, binaries = Share(tmp_path, monkeypatch), Binaries(monkeypatch)
    add = _taken_in(share)
    assert add["subtitleFiles"] and add["library"]["build"]["mode"] == "add"
    _handoff(Path(add["library"]["inboxDir"]))
    record = {k: v for k, v in add.items() if k != "subtitleFiles"}
    record["subtitleFilesWithheld"] = True
    writes: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        if request.method != "GET":
            writes.append(request.url.path)
        if request.url.path.endswith("/steps"):
            return httpx.Response(200, json={"steps": steps})
        return httpx.Response(200, json=record)

    client = KatalogClient("http://catalog.test", "http://catalog.test/token", "worker", "secret")
    client._http = httpx.Client(transport=httpx.MockTransport(answer))
    with pytest.raises(Unavailable, match="subtitle files withheld"):
        worker._handle_message(record["id"], client)
    assert binaries.builds == 0 and writes == []


@rigs(["item-v2"])
def test_the_newer_encode_waits_for_its_subtitle_files_too(rig: Rig) -> None:
    # A run that died before its handover, and another encode since: the
    # version in place is reported, then the record is read again for the next.
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    _encode_again(rig)
    _records(rig, True, range(2, 3))
    builds: list[int] = []
    rig.broker.stop.on_wait = lambda _n: builds.append(rig.binaries.builds)
    rig.run()
    assert builds == [1]                            # not built without them
    assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
