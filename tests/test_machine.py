"""What keeps every title from being packaged fails none of them: a full disk,
a share that is gone or read-only, a missing program, an address no call can
use, a client closed at the stop. And what fails one title still does.

On the rig of test_catalog_away.py: both loops, both layouts."""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path

import httpx
import pytest
from test_catalog_away import ALL, PACKAGES, Message, Rig, rigs
from test_library_flow import Binaries, Share, _Killed

from packager import library, machine
from packager import packager as pk
from packager.katalog import KatalogClient, NoToken, Unavailable

DISK = shutil._ntuple_diskusage


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def _queue(rig: Rig, more: int = 2) -> None:
    for n in range(1, 1 + more):
        rig.broker.messages.append(Message(rig.event(eventId=f"e{n + 1}"), n))


def _built_under(rig: Rig) -> Path:
    if rig.v2:
        return rig.share.work / "staging"
    return rig.share.legacy_inbox.parent


def _breaks(rig: Rig, monkeypatch: pytest.MonkeyPatch, until: int, code: int) -> list[bool]:
    """The folder runs build under takes no file, until that many waits."""
    broken = [True]
    real = machine.tempfile.TemporaryFile

    def temporary(*args, **kwargs):
        if broken[0] and Path(kwargs["dir"]) == _built_under(rig):
            raise OSError(code, os.strerror(code))
        return real(*args, **kwargs)

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0
        assert rig.timeline == []
        broken[0] = waits < until

    monkeypatch.setattr(machine.tempfile, "TemporaryFile", temporary)
    rig.broker.stop.on_wait = on_wait
    return broken


@rigs(PACKAGES)
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EACCES, errno.EROFS, errno.ESTALE, errno.EIO],
                         ids=errno.errorcode.get)
def test_a_share_that_takes_no_file_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    broken = _breaks(rig, monkeypatch, 40, code)

    def fails(_out: Path) -> None:
        if broken[0]:
            raise OSError(code, os.strerror(code))

    rig.binaries.hooks.append(fails)
    logs = rig.run()
    rig.ended_well(builds=2)                             # not tried again while it waited
    said = [e for e in logs if e["event"].endswith(".not_ready")]
    assert len(said) == len(rig.broker.stop.waited) == 40
    assert said[0]["reason"] == f"{os.strerror(code)}: {_built_under(rig)}"


@rigs(ALL)
def test_files_that_are_gone_with_their_share_fail_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Path(rig.record(rig.catalog)["path"])
    away = source.with_name("away")
    source.rename(away)
    if not rig.takein:
        library._remove(rig.inbox)
    rig.catalog.steps["transcode"] = "not_applicable"
    broken = _breaks(rig, monkeypatch, 40, errno.ENOTCONN)
    check = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        check(waits)
        if not broken[0]:
            away.rename(source)

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 40
    assert rig.catalog.errors == [] and rig.catalog.rows == 1 and rig.broker.committed == 1


@rigs(PACKAGES)
def test_an_error_that_escapes_a_run_asks_the_machine_too(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _breaks(rig, monkeypatch, 3, errno.EACCES)
    real = library.handoff_id

    def handoff_id(inbox: Path) -> str | None:
        if broken[0]:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(inbox)

    monkeypatch.setattr(library, "handoff_id", handoff_id)
    rig.run()
    rig.ended_well()
    assert len(rig.broker.stop.waited) == 3


@rigs(PACKAGES)
@pytest.mark.parametrize("free", [1, 11], ids=["full", "room again"])
@pytest.mark.parametrize("how", ["ours", "a program's"])
def test_a_full_disk_waits_and_a_title_too_big_for_it_fails(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, free: int, how: str,
) -> None:
    room = [free]
    monkeypatch.setattr(machine.shutil, "disk_usage",
                        lambda _path: DISK(100 << 30, 0, room[0] << 30))

    def fails(_out: Path) -> None:
        if rig.binaries.builds > 1:
            return
        if how == "ours":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        raise pk.PackageError("ffmpeg failed: av_write_frame(): No space left on device")

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0 and rig.timeline == []
        if waits == 12:
            room[0] = 50

    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = on_wait
    rig.run()
    if free == 1:
        assert len(rig.broker.stop.waited) == 12
        rig.ended_well(builds=2)
    else:
        assert rig.broker.stop.waited == []
        assert rig.timeline == [("package", "failed"), "commit"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_missing_program_fails_no_title(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    there = [False]
    monkeypatch.setattr(machine.shutil, "which", lambda _name: "/bin/x" if there[0] else None)

    def fails(_out: Path) -> None:
        if not there[0]:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "ffmpeg")

    def on_wait(waits: int) -> None:
        there[0] = waits == 20

    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 20
    rig.ended_well(builds=2)


@rigs(PACKAGES)
@pytest.mark.parametrize("times", [3, 100])
def test_no_memory_is_tried_again_for_five_minutes(rig: Rig, times: int) -> None:
    def fails(_out: Path) -> None:
        if rig.binaries.builds <= times:
            raise MemoryError

    rig.binaries.hooks.append(fails)
    rig.run()
    if times == 3:
        rig.ended_well(builds=4)
    else:
        assert sum(rig.broker.stop.waited) == 300
        assert rig.catalog.errors == ["packager: no memory"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_one_bad_file_fails_its_title(rig: Rig) -> None:
    # The machine writes where it should: the error is this title's.
    def fails(_out: Path) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", "/x/one file.mkv")

    rig.binaries.hooks.append(fails)
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert rig.timeline == [("package", "failed"), "commit"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_failure_our_own_fault_keeps_from_being_sent_is_kept(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (rig.inbox / "renditions.json").write_text('{"version": 9}')
    real = KatalogClient._put_step
    calls = []

    def put_step(self, path, status, *args, **ids):
        calls.append(status)
        if status == "failed" and len(calls) < 12:
            raise RuntimeError("broken")
        return real(self, path, status, *args, **ids)

    monkeypatch.setattr(KatalogClient, "_put_step", put_step)
    rig.run()
    assert rig.timeline == [("package", "failed"), "commit"]


# ------------------------------------------------------------------- the client

@pytest.mark.parametrize("url", ["http://catalog.test\n", "http://catalog.test:80x"])
def test_an_address_no_call_can_use_stops_the_start(url: str) -> None:
    for base, token in ((url, "http://a.test/token"), ("http://a.test", url)):
        with pytest.raises(httpx.InvalidURL):
            KatalogClient(base, token, "w", "x")


@pytest.mark.parametrize("token", [None, "t"], ids=["token", "call"])
def test_a_closed_client_is_an_outage(token: str | None) -> None:
    client = KatalogClient("http://a.test", "http://a.test/token", "w", "x")
    client._token, client._token_expires_at = token, 1e12
    client.close()
    with pytest.raises(NoToken):
        client._request("GET", "/x")
    with pytest.raises(Unavailable) as away:
        client.get_steps("x")
    assert away.value.limited is False


@rigs(PACKAGES)
def test_a_client_closed_at_the_stop_commits_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue(rig)
    real = KatalogClient._hand_over

    def hand_over(self, *args, **ids):
        self.close()
        rig.broker.stop.set()
        return real(self, *args, **ids)

    monkeypatch.setattr(KatalogClient, "_hand_over", hand_over)
    rig.run()
    assert rig.broker.committed == 0 and rig.timeline == [] and rig.inbox.exists()


# ------------------------------------------------- a crash in each of the deletes

@rigs(["item-v2"])
@pytest.mark.parametrize("handoff", ["encoded", "none"])
@pytest.mark.parametrize("at", ["first file", "last file", "folder", "sentinel", "staging"])
def test_a_crash_in_the_deletes_leaves_no_handoff_behind(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, handoff: str, at: str,
) -> None:
    if handoff == "none":
        library._remove(rig.inbox)
        rig.catalog.steps["transcode"] = "not_applicable"
    names = {"last file": rig.inbox / "renditions.json", "folder": rig.inbox,
             "staging": rig.share.staging}
    real_remove, real_unlink = library._remove, Path.unlink

    def remove(path: Path) -> bool:
        if path == names.get(at):
            raise _Killed
        gone = real_remove(path)
        if at == "first file" and path.parent == rig.inbox:
            raise _Killed
        return gone

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if at == "sentinel" and self == rig.share.staging / pk.SENTINEL:
            raise _Killed
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as m:
        m.setattr(library, "_remove", remove)
        m.setattr(Path, "unlink", unlink)
        if handoff == "none" and at in ("first file", "last file", "folder"):
            rig.run()                                    # nothing of the kind to delete
        else:
            rig.dies()
    rig.run()
    assert rig.catalog.rows == 1 and rig.catalog.posts == 1 and rig.binaries.builds == 1
    assert rig.catalog.steps["package"] == "done" and rig.broker.committed == 1
    if at != "folder":                                   # an empty one, for the transcoder
        assert not rig.inbox.exists()
    else:
        assert not rig.inbox.exists() or list(rig.inbox.iterdir()) == []
    # Asked for again, it is packaged again, or says what it needs.
    rig.catalog.steps["package"] = "pending"
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.run()
    if handoff == "none":
        assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    else:
        assert rig.catalog.steps["package"] == "failed"
        assert "transcode the item again" in rig.catalog.errors[0]


@rigs(["item-v2"])
def test_a_handoff_that_loses_a_rendition_is_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = library._remove

    def remove(path: Path) -> bool:
        return path.name != "v1.mkv" and path != rig.inbox and real(path)

    (rig.inbox / "v1.mkv").write_bytes(b"x")
    monkeypatch.setattr(library, "_remove", remove)
    rig.run()
    assert rig.catalog.steps["package"] == "done"
    assert [p.name for p in rig.inbox.iterdir()] == ["v1.mkv"]
    assert library.handoff_id(rig.inbox) is None


# ------------------------------------------------- when the settings are read

@rigs(PACKAGES)
def test_a_step_that_waits_for_the_settings_does_not_say_it_runs(rig: Rig) -> None:
    said: list[str] = []
    rig.catalog.answers["settings"] = [503] * 3
    rig.broker.stop.on_wait = lambda _n: said.append(rig.catalog.steps["package"])
    rig.run()
    assert said == ["pending"] * 3
    rig.ended_well()
