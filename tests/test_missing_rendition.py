"""A rendition the handoff lists and the package lacks: the title is packaged
without it, the step's details name it, and the handoff stays, whichever way
the run ends, also after a restart. A handoff is deleted only where the
package holds every rendition it lists.

On the rig of test_catalog_away.py: both loops, both layouts."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_catalog_away import (
    COMPLETE,
    PACKAGES,
    STEP,
    Message,
    Rig,
    rigs,
)
from test_library_flow import VERSION, Binaries, Share

from packager import library
from packager import packager as pk
from packager.katalog import ClaimedItem, KatalogClient


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


@pytest.fixture
def done(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The details of every step the packager reports done."""
    said: list[str] = []
    real = KatalogClient._put_step

    def put_step(self, path, status, error, details, event, **ids):
        if status == "done":
            said.append(details)
        return real(self, path, status, error, details, event, **ids)

    monkeypatch.setattr(KatalogClient, "_put_step", put_step)
    return said


def _finished(rig: Rig) -> None:
    """The package is recorded and its step done: only the handoff is in
    question."""
    assert rig.package_whole() and rig.catalog.rows == 1 and rig.catalog.errors == []
    assert rig.catalog.steps["package"] == "done" and rig.broker.committed == 1


def _kept(rig: Rig) -> None:
    assert (rig.inbox / "renditions.json").is_file()


def _whys(logs: list[dict]) -> list[str]:
    return [e["why"] for e in logs if e["event"] == "packager.inbox.kept"]


LACKS = "the package lacks renditions it lists"
UNSAID = "nothing says the package holds every rendition it lists"


@rigs(PACKAGES)
def test_a_lower_rendition_that_is_not_there_keeps_the_handoff(
    rig: Rig, done: list[str],
) -> None:
    (rig.inbox / "v1.mkv").unlink()
    logs = rig.run()
    _finished(rig)
    _kept(rig)
    assert [d.split()[-1] for d in done] == ["missing=v1"]
    assert [(e["why"], e["missing"]) for e in logs if e["event"] == "packager.inbox.kept"] == [
        (LACKS, ["v1"])]


@rigs(PACKAGES)
@pytest.mark.parametrize("how", ["probe", "remux", "no codec"])
def test_a_rendition_lost_while_the_run_reads_it_keeps_the_handoff(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    probe, copy = pk._ffprobe, pk._run_copy

    def ffprobe(path: Path) -> pk._Probe:
        if Path(path).name != "v1.mkv":
            return probe(path)
        if how == "probe":
            raise subprocess.CalledProcessError(1, ["ffprobe"])
        found = probe(path)
        if how == "no codec":
            del found.video["codec_name"]
        return found

    def run_copy(label: str, *args) -> None:
        if how == "remux" and label == "remux v1":
            raise pk.PackageError("ffmpeg failed")
        copy(label, *args)

    monkeypatch.setattr(pk, "_ffprobe", ffprobe)
    monkeypatch.setattr(pk, "_run_copy", run_copy)
    rig.run()
    _finished(rig)
    _kept(rig)
    assert [d.split()[-1] for d in done] == ["missing=v1"]


@rigs(PACKAGES)
def test_a_list_without_lower_renditions_is_packaged_as_before(
    rig: Rig, done: list[str],
) -> None:
    contract = rig.inbox / "renditions.json"
    said = json.loads(contract.read_text())
    contract.write_text(json.dumps({**said, "video": said["video"][:1]}))
    (rig.inbox / "v1.mkv").unlink()
    rig.run()
    rig.ended_well()
    assert len(done) == 1 and "missing" not in done[0]


@rigs(["item-v2", "extra-v2"])
def test_a_rendition_of_a_codec_the_library_does_not_take_is_left_out_by_rule(
    rig: Rig, done: list[str],
) -> None:
    rig.binaries.rung_codec = "h264"
    rig.run()
    rig.ended_well()
    assert len(done) == 1 and "missing" not in done[0]


@rigs(PACKAGES)
def test_a_missing_top_rendition_fails_the_step_and_keeps_the_handoff(rig: Rig) -> None:
    contract = rig.inbox / "renditions.json"
    said = json.loads(contract.read_text())
    said["video"][0]["file"] = "prepared.mkv"            # not there
    contract.write_text(json.dumps(said))
    rig.run()
    assert rig.timeline == [("package", "failed"), "commit"]
    assert "top rendition missing" in rig.catalog.errors[0]
    _kept(rig)


# ------------------------------------------------------- after a restart

def _without_v1(rig: Rig) -> Path:
    rung = rig.inbox / "v1.mkv"
    rung.unlink()
    return rung


def _staging(rig: Rig) -> Path:
    return rig.x.staging if rig.extra else rig.share.staging


@rigs(["item-v2"])
def test_a_restart_before_the_step_still_keeps_the_handoff(rig: Rig, done: list[str]) -> None:
    rung = _without_v1(rig)
    rig.catalog.dies = (STEP, "before")
    rig.dies()
    rung.write_bytes(b"x")                    # there again: the package lacks it
    logs = rig.run()
    _finished(rig)
    _kept(rig)
    assert rig.binaries.builds == 1
    assert done[-1] == f"version={VERSION} recorded before a restart missing=v1"
    assert _whys(logs) == [LACKS]


@rigs(["item-v2"])
def test_a_restart_after_the_step_still_keeps_the_handoff(rig: Rig) -> None:
    rung = _without_v1(rig)
    rig.catalog.dies = (STEP, "after")
    rig.dies()
    rung.write_bytes(b"x")
    logs = rig.run()                          # a redelivery of a done step
    _finished(rig)
    _kept(rig)
    assert rig.binaries.builds == 1 and _whys(logs) == [LACKS]
    assert not _staging(rig).exists()


@rigs(["item-v2", "extra-v2"])
def test_a_package_reported_again_still_keeps_the_handoff(rig: Rig, done: list[str]) -> None:
    rung = _without_v1(rig)
    rig.catalog.dies = (COMPLETE, "before")   # in place, and never handed over
    rig.dies()
    rung.write_bytes(b"x")
    logs = rig.run()
    _finished(rig)
    _kept(rig)
    assert rig.binaries.builds == 1 and done[-1].split()[-1] == "missing=v1"
    assert _whys(logs) == [LACKS]


@rigs(["item-v1", "extra-v1"])
def test_the_package_store_builds_again_after_a_restart_and_asks_again(rig: Rig) -> None:
    # No record says what the first run built: the second run builds its own,
    # and with every rendition there the handoff goes.
    rung = _without_v1(rig)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    rung.write_bytes(b"x")
    rig.run()
    rig.ended_well(builds=2)


@pytest.mark.parametrize(("rig", "call"), [
    ("item-v2", COMPLETE),                    # reported again
    ("item-v2", STEP),                        # recorded before the restart
    ("extra-v2", COMPLETE),
], indirect=["rig"])
def test_a_package_whose_sentinel_does_not_say_keeps_the_handoff(rig: Rig, call: str) -> None:
    rig.catalog.dies = (call, "before")
    rig.dies()
    # As an older packager wrote it.
    sentinel = _staging(rig) / pk.SENTINEL
    said = json.loads(sentinel.read_text())
    del said["missing"]
    sentinel.write_text(json.dumps(said))
    logs = rig.run()
    _finished(rig)
    _kept(rig)
    assert _whys(logs) == [UNSAID]


@rigs(["item-v2", "extra-v2"])
def test_a_package_another_run_put_in_place_keeps_the_handoff(
    rig: Rig, tmp_path: Path,
) -> None:
    # The folder appears while this run builds: what this run built says
    # nothing about what that one holds.
    place = rig.x.extra_dir if rig.extra else rig.share.version_dir
    aside = tmp_path / "aside"
    rung = _without_v1(rig)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    place.rename(aside)
    if not rig.extra:
        shutil.copy2(aside / "original.mkv", rig.share.original)
    rung.write_bytes(b"x")
    rig.binaries.hooks.append(lambda _out: aside.rename(place))
    logs = rig.run()
    _finished(rig)
    _kept(rig)
    assert rig.binaries.builds == 2 and _whys(logs) == [UNSAID]


@rigs(["item-v2"])
def test_a_package_added_to_a_version_that_lacks_a_rendition_keeps_the_handoff(
    rig: Rig,
) -> None:
    record = rig.share.record()
    record["library"]["build"].update(mode="takein", originalName="original.mkv")
    library.take_in(ClaimedItem.from_json(record))
    rig.catalog.versions = {VERSION: "taken"}
    _without_v1(rig)
    rig.broker.messages = [Message(rig.event(), 0)]
    logs = rig.run()
    assert [e for e in logs if e["event"] == "packager.library.package_added"]
    assert rig.package_whole() and rig.catalog.steps["package"] == "done"
    _kept(rig)
    assert _whys(logs) == [LACKS]
