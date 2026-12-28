"""A catalog that is away, comes back, or dies in between, and a packager
that does: every run ends with the package recorded once, and no handoff is
deleted before the catalog has the package and the step.

Both loops run on both layouts against a stand-in for the catalog that
keeps what it is told (steps, versions, an extra's state) and a broker that
hands an uncommitted message out again: when the loop seeks back to it, and
after a restart. The packaging is the real one, with stand-ins for its
binaries (test_library_flow.py). The waits are read, not waited.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from confluent_kafka import KafkaError, KafkaException, TopicPartition
from structlog.testing import capture_logs
from test_library_flow import (
    EXTRA,
    ITEM,
    NEXT_VERSION,
    VERSION,
    Binaries,
    ExtraShare,
    Share,
    _handoff,
    _Killed,
)

from packager import extras, library, worker
from packager import packager as pk
from packager.katalog import KatalogClient

BASE = "http://catalog.test"
TOPIC = "stube.consumed"
THIRD_VERSION = "88d2bbbb-4444-4d4e-8f5a-60718293a4b5"

# The calls of a run, as the stand-in names them.
RECORD, STEPS, COMPLETE, STEP = "record", "steps", "packaging-complete", "step"
SETTINGS = "settings"


class Stop(threading.Event):
    """The stop signal; its waits take no time. `on_wait` is told how many
    there have been."""

    def __init__(self) -> None:
        super().__init__()
        self.waited: list[float | None] = []
        self.on_wait: Callable[[int], None] = lambda _n: None
        self.seconds = 0.0                   # the loops' clock (worker.clock)

    def wait(self, timeout: float | None = None) -> bool:
        self.waited.append(timeout)
        self.seconds += timeout or 0.0
        if len(self.waited) > 100:
            raise AssertionError("waited for ever")
        self.on_wait(len(self.waited))
        return self.is_set()


class Message:
    def __init__(self, value: dict, offset: int) -> None:
        self._value = json.dumps(value).encode()
        self._offset = offset

    def value(self) -> bytes:
        return self._value

    def error(self) -> None:
        return None

    def topic(self) -> str:
        return TOPIC

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return self._offset


class Broker:
    """One partition: a consumer starts at the committed offset. Ends the
    loop once every message has been polled."""

    def __init__(self, events: list[dict], timeline: list) -> None:
        self.messages = [Message(e, i) for i, e in enumerate(events)]
        self.timeline = timeline
        self.committed = 0
        self.position = 0
        self.polls = 0
        self.stop = Stop()
        self.seek_fails = False

    def consumer(self, **_kw: object) -> Broker:
        self.position = self.committed
        return self

    def subscribe(self, _topics: list[str]) -> None:
        pass

    def poll(self, _timeout: float) -> Message | None:
        self.polls += 1
        if self.position >= len(self.messages):
            self.stop.set()
            return None
        self.position += 1
        return self.messages[self.position - 1]

    def seek(self, to: TopicPartition) -> None:
        if self.seek_fails:
            self.position = len(self.messages)       # another consumer's now
            raise KafkaException(KafkaError(KafkaError._STATE))
        self.position = to.offset

    def commit(self, message: Message) -> None:
        self.committed = message.offset() + 1
        self.timeline.append("commit")

    def close(self) -> None:
        pass


def answer(how: object) -> httpx.Response:
    """A failing call: a status, a 200 with this body, an answer as it is,
    or an error."""
    if isinstance(how, Exception):
        raise how
    if isinstance(how, httpx.Response):
        return how
    if isinstance(how, str):
        return httpx.Response(200, text=how)
    return httpx.Response(int(str(how)))


class Catalog:
    """What the catalog keeps, and how its calls fail."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.steps = {"transcode": "done", "package": "pending"}
        self.state = "transcoded"            # an extra's
        self.settings: dict[str, str] = {}
        self.versions = {VERSION: "building"}
        self.rows = 0                        # packages recorded (a legacy one replaces its row)
        self.errors: list[str] = []
        self.details: list[str] = []         # what a step in progress says
        self.heard: list[float] = []         # when it was said to run
        self.posts = 0
        # The next answers of a call, one each; None: as it should be.
        self.answers: dict[str, list[object]] = {}
        # What a call always meets.
        self.always: dict[str, object] = {}
        self.token: object = None
        # The packager dies as it makes this call: before the catalog has it,
        # or after, its answer lost.
        self.dies: tuple[str, str] | None = None
        self.other_calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, get = request.url.path, request.method == "GET"
        if path == "/token":
            if self.token is not None:
                return answer(self.token)
            return httpx.Response(200, json={"access_token": "t", "expires_in": 0})
        body = json.loads(request.content or b"null")
        if path == "/api/settings":
            call = SETTINGS
        elif path.endswith("/packaging-complete"):
            call = COMPLETE
        elif path.endswith("/steps"):
            call = STEPS
        elif "/steps/" in path:
            call = STEP if body["status"] != "in_progress" else "heartbeat"
        elif get:
            call = RECORD
        else:
            self.other_calls.append(path)
            return httpx.Response(200, json={})
        if call in self.always:
            return answer(self.always[call])
        if self.answers.get(call):
            how = self.answers[call].pop(0)
            if how is not None:
                return answer(how)
        if self.dies == (call, "before"):
            self.dies = None
            raise _Killed
        response = self._serve(call, path, body)
        if self.dies == (call, "after"):
            self.dies = None
            raise _Killed
        return response

    def _serve(self, call: str, path: str, body: dict | None) -> httpx.Response:
        if call == RECORD:
            return httpx.Response(200, json=self.rig.record(self))
        if call == STEPS:
            return httpx.Response(200, json={"steps": self.steps})
        if call == SETTINGS:
            return httpx.Response(200, json={k: {"valueText": v} for k, v in self.settings.items()})
        assert body is not None
        if call == COMPLETE:
            self.posts += 1
            self._package(body)
            return httpx.Response(200, json={"packaged": True})
        step, status = path.rsplit("/", 1)[1], body["status"]
        self.steps[step] = status
        if status == "in_progress":
            self.heard.append(self.rig.broker.stop.seconds)
            if self.rig.extra:
                self.state = "packaging"
            if "details" in body:
                self.details.append(body["details"])
        if status != "in_progress":
            self.rig.timeline.append((step, status))
            self.rig.look()
        if status == "failed":
            self.errors.append(body["error"])
        return httpx.Response(200, json={})

    def _package(self, body: dict) -> None:
        self.rig.timeline.append("package")
        self.rig.look()
        if self.rig.extra:
            self.rows += self.state != "ready"
            self.state = "ready"
        elif self.rig.v2:
            version = body["versionId"]
            assert Path(body["versionDir"], "version.json").is_file()
            if self.versions[version] == "building":
                self.rows += 1
                self.versions[version] = "taken" if body.get("takenIn") else "complete"
        else:
            self.rows = 1


class Rig:
    """One loop on one layout, restarted as a test asks, with one catalog,
    one broker and one share."""

    def __init__(self, kind: str, share: Share, binaries: Binaries,
                 monkeypatch: pytest.MonkeyPatch) -> None:
        what, layout = kind.split("-")
        self.extra, self.takein, self.v2 = what == "extra", what == "takein", layout == "v2"
        self.step = "takein" if self.takein else "package"
        self.share, self.binaries, self.monkeypatch = share, binaries, monkeypatch
        monkeypatch.setattr(pk, "PACKAGES_ROOT", share.lib / "packages")
        self.timeline: list = []
        self.x = ExtraShare(share)
        name = f"extra-{EXTRA}" if self.extra else ITEM
        self.inbox = (share.work / "inbox" if self.v2 else share.legacy_inbox) / name
        if not self.takein:
            _handoff(self.inbox)
        self._record = self.x.record() if self.extra else share.record()
        if not self.v2:
            del self._record["library"]
        self.catalog = Catalog(self)
        if self.takein:
            self.catalog.steps = {"takein": "pending", "transcode": "failed"}
        self.broker = Broker([self.event()], self.timeline)
        monkeypatch.setattr(worker, "clock", lambda: self.broker.stop.seconds)
        # Whether the handoff was there at each write of a result.
        self.seen: list[bool] = []

    def event(self, **fields: str) -> dict:
        key = {"extraId": EXTRA} if self.extra else {"itemId": ITEM}
        return {"eventId": "e1", **key, "step": self.step, "status": "done", **fields}

    def away(self, call: str, how: object, times: int) -> None:
        """The next `times` tries of a call fail. A 401 is asked once more
        with a new token, in the same try."""
        self.catalog.answers[call] = [how] * times * (2 if how == 401 else 1)

    def look(self) -> None:
        self.seen.append(self.takein or self.inbox.exists())

    def record(self, catalog: Catalog) -> dict:
        """The worker record, as the catalog's state has it by now."""
        body = copy.deepcopy(self._record)
        if self.extra:
            return {**body, "state": catalog.state}
        if not self.v2:
            return body
        lib, build = body["library"], body["library"]["build"]
        current = next((v for v, s in catalog.versions.items() if s == "complete"), None)
        taken = next((v for v, s in catalog.versions.items() if s == "taken"), None)
        if taken or current:
            home = self.share.item_dir / "versions" / str(taken or VERSION)
            body["path"] = str(home / "original.mkv")
            lib["source"]["recorded"] = True
        if taken:
            build["mode"], version = "add", taken
        else:
            build["mode"] = ("repackage" if current else "takein" if self.takein else "establish")
            version = next((v for v, s in catalog.versions.items() if s == "building"), None)
            if version is None:
                version = NEXT_VERSION if len(catalog.versions) == 1 else THIRD_VERSION
                catalog.versions[version] = "building"
            if not current:
                build["originalName"] = "original.mkv"
        build.update(versionId=version, stagingDir=str(self.share.work / "staging" / version),
                     versionDir=str(self.share.item_dir / "versions" / version))
        if current:
            lib["current"] = {"versionId": current,
                              "dir": str(self.share.item_dir / "versions" / current)}
        return body

    def run(self) -> list[dict]:
        """A packager from its start until the broker has no more messages,
        or until it dies."""
        self.broker.stop.clear()
        client = KatalogClient(BASE, f"{BASE}/token", "worker", "not-a-secret")
        client._http = httpx.Client(transport=httpx.MockTransport(self.catalog))
        module = extras if self.extra else worker
        self.monkeypatch.setattr(module, "build_consumer", self.broker.consumer)
        loop = extras.run_extras_worker if self.extra else worker.run_worker
        with capture_logs() as logs:
            loop(client, "broker.test:9092", "group", TOPIC, "PLAINTEXT", 0.0, self.broker.stop,
                 pk.PackageOptions(old_package_grace_seconds=0))
        return logs

    def dies(self) -> None:
        with pytest.raises(_Killed):
            self.run()

    def package_whole(self) -> bool:
        if self.extra:
            root = self.x.extra_dir if self.v2 else pk._item_root(EXTRA, "extra")
        else:
            root = self.share.version_dir if self.v2 else pk._item_root(ITEM, "movie")
        return (root / ("version.json" if self.takein else ".complete")).is_file()

    def ended_well(self, *, builds: int = 1) -> None:
        """The package recorded once, then the step, then the handoff gone,
        then the commit; and the handoff was there at every write."""
        assert self.package_whole()
        assert self.catalog.rows == 1
        assert self.catalog.steps.get(self.step) == "done"
        assert self.catalog.errors == [] and self.catalog.other_calls == []
        assert self.timeline[-3:] == ["package", (self.step, "done"), "commit"]
        assert self.timeline.count("commit") == 1 and self.broker.committed == 1
        assert self.seen and all(self.seen)
        assert not self.inbox.exists()
        assert not self.share.work.joinpath("staging", VERSION).exists()
        assert self.binaries.builds == (0 if self.takein else builds)


ITEMS = ["item-v1", "item-v2"]
EXTRAS = ["extra-v1", "extra-v2"]
PACKAGES = [*ITEMS, *EXTRAS]
ALL = [*PACKAGES, "takein-v2"]


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def rigs(kinds: list[str]):
    return pytest.mark.parametrize("rig", kinds, indirect=True)


NO_ROUTE = httpx.ConnectError("no route to 192.0.2.1")
AWAY = [401, 403, 408, 429, 502, 503, 504, NO_ROUTE, httpx.ReadTimeout("slow")]
away = pytest.mark.parametrize("how", AWAY, ids=lambda h: str(h) if isinstance(h, int)
                               else type(h).__name__)


def events(logs: list[dict], *names: str) -> list[dict]:
    return [e for e in logs if e["event"].split("catalog.")[-1] in names
            and ".catalog." in e["event"]]


# ------------------------------------------------- a result is sent until taken

@rigs(ALL)
@away
def test_a_package_the_catalog_did_not_take_is_handed_over_again(rig: Rig, how) -> None:
    rig.away(COMPLETE, how, 14)                           # longer than a plain 500 is waited on
    logs = rig.run()
    rig.ended_well()
    assert rig.catalog.posts == 1
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * 14
    # One line each time: the title and the reason, no address.
    said = events(logs, "unrecorded")
    prefix, key, ident = (("packager.extra", "extra_id", EXTRA) if rig.extra
                          else ("packager", "item_id", ITEM))
    reason = f"http {how}" if isinstance(how, int) else type(how).__name__
    assert said == [{"event": f"{prefix}.catalog.unrecorded", "log_level": "error", key: ident,
                     "reason": reason}] * 14


@rigs(ALL)
@away
def test_a_done_the_catalog_did_not_take_keeps_the_handoff_until_it_is(rig: Rig, how) -> None:
    rig.away(STEP, how, 14)
    there: list[bool] = []
    rig.broker.stop.on_wait = lambda _n: there.append(rig.takein or rig.inbox.exists())
    rig.run()
    rig.ended_well()
    assert there == [True] * 14
    assert rig.catalog.posts == 1                         # recorded: not handed over again


@rigs(ALL)
def test_no_token_is_an_outage_whatever_its_endpoint_says(rig: Rig) -> None:
    def back(waits: int) -> None:
        if waits == 14:
            rig.catalog.token = None

    rig.catalog.token = 400
    rig.broker.stop.on_wait = back
    rig.run()
    rig.ended_well()


@rigs(ALL)
def test_the_consumer_stays_in_its_group_while_it_waits(rig: Rig) -> None:
    # It polls between two waits, each far below the poll interval the
    # broker allows, and takes up no later message before this one is done.
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.catalog.answers[COMPLETE] = [503] * 20
    rig.run()
    assert rig.broker.stop.waited == [30.0] * 20
    assert rig.broker.polls == 20 + 2 + 1                 # the waits, the two messages, the end
    assert rig.timeline[-2:] == ["commit", "commit"] and rig.broker.committed == 2
    assert rig.catalog.rows == 1 and rig.catalog.posts == 1


@rigs(PACKAGES)
def test_a_partition_taken_away_while_it_waits_is_not_committed(rig: Rig) -> None:
    rig.catalog.answers[COMPLETE] = [503]
    rig.broker.seek_fails = True
    rig.run()
    assert rig.broker.committed == 0 and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_stop_ends_the_wait_and_the_next_start_ends_the_run(rig: Rig) -> None:
    rig.catalog.always[COMPLETE] = 503
    rig.broker.stop.on_wait = lambda _n: rig.broker.stop.set()
    rig.run()
    assert rig.broker.committed == 0 and rig.inbox.exists() and rig.catalog.rows == 0
    rig.catalog.always.clear()
    rig.run()
    rig.ended_well(builds=1 if rig.v2 else 2)


# ----------------------------------------------------------- a restart in between

@rigs(ALL)
@pytest.mark.parametrize("at", [(COMPLETE, "before"), (COMPLETE, "after"), (STEP, "before")],
                         ids=lambda at: "-".join(at))
def test_a_packager_that_dies_between_two_records_ends_the_same_way(rig: Rig, at) -> None:
    rig.catalog.dies = at
    rig.dies()
    assert rig.takein or rig.inbox.exists()
    assert rig.broker.committed == 0
    recorded = at != (COMPLETE, "before")
    assert rig.catalog.rows == recorded
    rig.run()
    if rig.extra and recorded:
        # The catalog's word is the extra's state, ready by the package
        # alone: the message is only acked. What was not deleted stays, for
        # the transcoder to empty.
        assert rig.catalog.rows == 1 and rig.catalog.state == "ready"
        assert rig.broker.committed == 1 and rig.binaries.builds == 1 and rig.inbox.exists()
        return
    if rig.v2 and recorded:
        # The record names the next version by now: it is not built.
        assert rig.catalog.posts == 1
        assert not (rig.share.item_dir / "versions" / NEXT_VERSION).exists()
    # A legacy package is made again from its handoff, over the same row.
    rig.ended_well(builds=1 if rig.v2 else 2)


@rigs(ALL)
def test_a_packager_that_dies_once_the_step_is_recorded_does_nothing_again(rig: Rig) -> None:
    rig.catalog.dies = (STEP, "after")
    rig.dies()
    before = list(rig.timeline)
    rig.run()
    assert rig.timeline == [*before, "commit"]
    assert rig.catalog.rows == 1 and rig.binaries.builds == (0 if rig.takein else 1)
    if rig.v2 and not rig.extra and not rig.takein:
        # The staging folder says whose the handoff is: both go now.
        assert not rig.inbox.exists() and not rig.share.staging.exists()
    else:
        assert rig.takein or rig.inbox.exists()


def test_a_finished_run_deletes_no_other_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    rig.catalog.dies = (STEP, "after")
    rig.dies()
    _encode_again(rig)
    rig.run()
    assert rig.timeline[-1] == "commit" and rig.inbox.exists()


@rigs(ALL)
def test_a_packager_that_dies_before_the_commit_does_nothing_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def dies(message: Message) -> None:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(rig.broker, "commit", dies)
        rig.dies()
    rig.run()
    rig.ended_well()


@rigs(ITEMS)
def test_a_restart_during_the_outage(rig: Rig) -> None:
    rig.catalog.always[STEP] = 503

    def dies(waits: int) -> None:
        if waits == 3:
            raise _Killed

    rig.broker.stop.on_wait = dies
    rig.dies()
    assert rig.catalog.rows == 1 and rig.inbox.exists()
    rig.broker.stop.on_wait = lambda _n: None
    rig.catalog.always.clear()
    rig.run()
    rig.ended_well(builds=1 if rig.v2 else 2)


def test_a_new_encode_after_such_a_restart_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The version is recorded, the step is not, and the item was encoded
    # again before the packager is back: its new handoff is not the one the
    # recorded version was made from.
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    rig.catalog.dies = (STEP, "before")
    rig.dies()
    _encode_again(rig)
    rig.run()
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    assert not rig.inbox.exists()


# ------------------------------------------- what cannot be read is asked again

UNREAD = [*AWAY, 500, "<html>", "{}", '{"steps": null}', "[]", httpx.DecodingError("no gzip")]
unread = pytest.mark.parametrize("how", UNREAD, ids=lambda h: str(h) if not isinstance(
    h, Exception) else type(h).__name__)


@rigs([*ITEMS, "takein-v2"])
@unread
def test_steps_that_cannot_be_read_never_make_a_finished_package_again(rig: Rig, how) -> None:
    rig.catalog.steps[rig.step] = "done"
    rig.away(STEPS, how, 3)
    rig.inbox.mkdir(parents=True, exist_ok=True)
    rig.run()
    assert rig.binaries.builds == 0 and rig.timeline == ["commit"]
    assert len(rig.broker.stop.waited) == 3
    assert rig.inbox.exists()


@rigs(ITEMS)
@unread
def test_steps_that_cannot_be_read_never_pass_a_stale_handover(rig: Rig, how) -> None:
    rig.catalog.steps["transcode"] = "in_progress"
    rig.away(STEPS, how, 3)
    logs = rig.run()
    assert rig.binaries.builds == 0 and rig.timeline == ["commit"]
    assert "packager.item.stale_handover" in [e["event"] for e in logs]
    assert rig.inbox.exists()


@rigs(ALL)
@pytest.mark.parametrize("how", [503, 500, "<html>", "{}"])
def test_a_record_that_cannot_be_read_is_asked_for_again(rig: Rig, how) -> None:
    if rig.extra and how == "{}":
        pytest.skip("an extra's record has no field of its own that must be there")
    rig.catalog.answers[RECORD] = [how] * 3
    logs = rig.run()
    rig.ended_well()
    assert len(events(logs, "unavailable")) == 3


@rigs(ALL)
def test_a_record_that_stays_a_500_fails_its_own_step_after_five_minutes(rig: Rig) -> None:
    rig.catalog.always[RECORD] = 500
    logs = rig.run()
    assert sum(rig.broker.stop.waited) == worker.CATALOG_ERROR_SECONDS == 300
    assert rig.timeline == [(rig.step, "failed"), "commit"]
    assert rig.catalog.errors == ["catalog: http 500"]
    assert rig.catalog.other_calls == []                 # no step of another worker
    assert len(events(logs, "given_up")) == 1
    assert rig.takein or rig.inbox.exists()


@rigs([*ITEMS, "takein-v2"])
def test_a_finished_step_is_not_failed_for_a_record_that_stays_a_500(rig: Rig) -> None:
    rig.catalog.always[RECORD] = 500
    rig.catalog.steps[rig.step] = "done"
    # Away as the failure is due: what the step says is asked for again.
    rig.catalog.answers[STEPS] = [503]
    rig.run()
    assert rig.catalog.steps[rig.step] == "done" and rig.timeline == ["commit"]


@rigs(ITEMS)
def test_steps_that_stay_a_500_fail_the_step(rig: Rig) -> None:
    rig.catalog.always[STEPS] = 500
    rig.run()
    assert rig.timeline == [("package", "failed"), "commit"]
    assert rig.binaries.builds == 0 and rig.inbox.exists()


@rigs(ITEMS)
@pytest.mark.parametrize("status", [400, 404, 410])
def test_steps_the_catalog_refuses_are_not_no_steps(rig: Rig, status: int) -> None:
    rig.catalog.always[STEPS] = status
    rig.run()
    assert rig.broker.stop.waited == []
    assert rig.catalog.errors == [f"catalog: http {status}"]
    assert rig.binaries.builds == 0 and rig.inbox.exists()


# ---------------------------------------------- no package without the settings

def _languages(logs: list[dict]) -> list[tuple]:
    """The languages each package was made with, and how many of its audio
    tracks they show."""
    return [(e["whitelist"], e["audio_visible"]) for e in logs
            if e["event"] == "packager.lang_filter"]


@rigs(PACKAGES)
@pytest.mark.parametrize(("how", "times"), [*((h, 14) for h in AWAY), (500, 3), ("<html>", 3),
                                            ("[]", 3), ("null", 3)],
                         ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v))
def test_settings_that_cannot_be_read_are_asked_for_again(rig: Rig, how, times: int) -> None:
    rig.catalog.settings = {"packager.language_whitelist": "nl, de",
                            "packager.keep_original_if_single": "false"}
    rig.away(SETTINGS, how, times)
    logs = rig.run()
    rig.ended_well()
    assert _languages(logs) == [(["nl", "de"], 0)]
    assert len(events(logs, "unavailable")) == len(rig.broker.stop.waited) == times


@rigs(PACKAGES)
def test_settings_that_stay_a_500_fail_the_step_after_five_minutes(rig: Rig) -> None:
    rig.catalog.always[SETTINGS] = 500
    rig.run()
    assert sum(rig.broker.stop.waited) == 300
    assert rig.timeline == [("package", "failed"), "commit"]
    assert rig.catalog.errors == ["catalog: http 500"]
    assert rig.binaries.builds == 0 and rig.inbox.exists()


@rigs(PACKAGES)
def test_settings_the_catalog_refuses_are_not_no_settings(rig: Rig) -> None:
    rig.catalog.always[SETTINGS] = 400
    rig.run()
    assert rig.broker.stop.waited == [] and rig.catalog.errors == ["catalog: http 400"]
    assert rig.binaries.builds == 0 and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_catalog_without_settings_gets_the_defaults_and_a_log_line(rig: Rig) -> None:
    rig.catalog.always[SETTINGS] = 404
    logs = rig.run()
    rig.ended_well()
    assert _languages(logs) == [(None, 1)]
    assert [e["log_level"] for e in logs if e["event"] == "settings.none"] == ["warning"]


# ------------------------------------------------------------------- failures

@rigs(PACKAGES)
@away
def test_a_failure_before_the_start_is_sent_until_it_is_taken(rig: Rig, how) -> None:
    (rig.inbox / "renditions.json").write_text('{"version": 9}')
    rig.away(STEP, how, 14)
    rig.run()
    assert rig.timeline == [("package", "failed"), "commit"]
    assert rig.catalog.errors == ["transcoder handoff: renditions.json version 9 not supported"]
    assert len(rig.broker.stop.waited) == 14
    assert rig.inbox.exists() and rig.binaries.builds == 0


@rigs(PACKAGES)
def test_a_failed_run_is_not_run_again_for_a_failure_not_taken(rig: Rig) -> None:
    def fails(_out: Path) -> None:
        raise pk.PackageError("no space left")

    rig.binaries.hooks.append(fails)
    rig.catalog.answers[STEP] = [503, 500, NO_ROUTE]
    rig.run()
    assert rig.binaries.builds == 1
    assert rig.catalog.errors == ["no space left"] and rig.inbox.exists()


@rigs(ALL)
@pytest.mark.parametrize("call", [COMPLETE, STEP])
def test_a_result_that_stays_a_500_fails_the_step_after_five_minutes(rig: Rig, call: str) -> None:
    # The failure is taken: the eleventh try is the last of the result.
    rig.catalog.answers[call] = [500] * 11
    rig.run()
    assert sum(rig.broker.stop.waited) == 300
    assert rig.timeline[-2:] == [(rig.step, "failed"), "commit"]
    assert rig.catalog.errors == ["catalog: http 500"]
    assert rig.package_whole() and (rig.takein or rig.inbox.exists())
    if call == STEP:
        return
    # The catalog's retry records it, from what is there.
    rig.broker.messages.append(Message(rig.event(status="retry"), 1))
    rig.run()
    assert rig.catalog.rows == 1 and rig.catalog.steps[rig.step] == "done"
    assert rig.binaries.builds == (0 if rig.takein else 1 if rig.v2 else 2)
    assert not rig.inbox.exists()


@rigs(ALL)
@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_a_package_the_catalog_refuses_for_good_does_not_wait(rig: Rig, status: int) -> None:
    rig.catalog.always[COMPLETE] = status
    logs = rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert rig.catalog.rows == 0 and (rig.takein or rig.inbox.exists())
    gone = [e["event"] for e in logs if e["event"].endswith(".gone")]
    if status == 404:
        assert rig.timeline == ["commit"] and len(gone) == 1
    else:
        assert rig.timeline == [(rig.step, "failed"), "commit"] and gone == []
        assert rig.catalog.errors[0].startswith(
            f"packaging-complete: the catalog answered {status}")


@rigs(ALL)
@pytest.mark.parametrize("status", [400, 404, 409, 422])
@pytest.mark.parametrize("failure", [False, True])
def test_a_step_the_catalog_refuses_for_good_does_not_wait(
    rig: Rig, status: int, failure: bool,
) -> None:
    rig.catalog.always[STEP] = status
    if failure:
        rig.catalog.always[COMPLETE] = 422
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert rig.takein or rig.inbox.exists()              # the step is not recorded


# ------------------------------------------- what is our own fault never waits

@rigs(PACKAGES)
@pytest.mark.parametrize("value", [float("nan"), "\ud800"], ids=["nan", "surrogate"])
def test_a_package_that_cannot_be_sent_fails_its_step(rig: Rig, value: object) -> None:
    contract = rig.inbox / "renditions.json"
    doc = json.loads(contract.read_text())
    doc["source"]["frameRate"] = value
    contract.write_text(json.dumps(doc))
    rig.run()
    assert rig.broker.stop.waited == [] and rig.catalog.posts == 0
    assert rig.timeline == [("package", "failed"), "commit"]
    assert rig.catalog.errors[0].startswith("worker bug: ")
    assert rig.package_whole() and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_failure_is_recorded_whatever_its_text_holds(rig: Rig) -> None:
    # A file name that is no UTF-8 is a text with a lone surrogate.
    def fails(_out: Path) -> None:
        raise pk.PackageError("no such file: a\udcff.mkv")

    rig.binaries.hooks.append(fails)
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert rig.catalog.errors == ["no such file: a\\udcff.mkv"]


@rigs(ITEMS)
def test_an_event_no_call_can_name_ends_with_a_log_line(rig: Rig) -> None:
    # Neither its record can be asked for nor its failure sent.
    rig.broker.messages.insert(0, Message({**rig.event(), "itemId": "\ud800"}, 0))
    rig.broker.messages[1]._offset = 1
    logs = rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 2
    [lost] = [e for e in logs if e["event"] == "packager.failure_unsendable"]
    assert (lost["partition"], lost["offset"]) == (0, 0) and "surrogates" in lost["reason"]
    assert rig.catalog.steps["package"] == "done" and rig.binaries.builds == 1


# ------------------------------------------------- a failure that stays a 500

@rigs(PACKAGES)
def test_a_failure_that_stays_a_500_leaves_the_step_running(rig: Rig) -> None:
    # The catalog takes that the step runs, and not that it failed: a step
    # that runs and says nothing more is retried by the catalog.
    (rig.inbox / "renditions.json").write_text('{"version": 9}')
    rig.catalog.always[STEP] = 500
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    logs = rig.run()
    assert rig.catalog.steps["package"] == "in_progress"
    assert rig.catalog.details == [
        "failed, but the catalog did not record it (http 500): the packager's log says why"] * 2
    assert sum(rig.broker.stop.waited) == 2 * 300
    assert rig.broker.committed == 2 and rig.inbox.exists() and rig.binaries.builds == 0
    said = events(logs, "failure_unrecorded")
    assert [(e["partition"], e["offset"]) for e in said] == [(0, 0), (0, 1)]
    assert said[0]["reason"] == "http 500"
    assert said[0]["error"] == "transcoder handoff: renditions.json version 9 not supported"


@rigs(PACKAGES)
def test_a_failure_waits_while_the_catalog_records_nothing(rig: Rig) -> None:
    # Every write is a 500, as with a full disk: not this title's fault.
    (rig.inbox / "renditions.json").write_text('{"version": 9}')
    rig.catalog.always.update({STEP: 500, "heartbeat": 500})

    def back(waits: int) -> None:
        assert rig.broker.committed == 0
        if waits == 40:
            rig.catalog.always.clear()

    rig.broker.stop.on_wait = back
    rig.run()
    assert len(rig.broker.stop.waited) == 40
    assert rig.timeline == [("package", "failed"), "commit"]
    assert rig.catalog.errors == ["transcoder handoff: renditions.json version 9 not supported"]


@rigs(PACKAGES)
def test_the_failure_of_a_read_has_its_own_five_minutes(rig: Rig) -> None:
    rig.catalog.always[RECORD] = 500
    rig.catalog.answers[STEP] = [500] * 10
    rig.run()
    assert sum(rig.broker.stop.waited) == 2 * 300
    assert rig.catalog.errors == ["catalog: http 500"] and rig.broker.committed == 1


# ----------------------------------------- a finished run and the next request

@pytest.mark.parametrize("handoff", ["none", "left there"])
def test_a_staging_folder_left_behind_does_not_swallow_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: str,
) -> None:
    # Done, but neither its staging folder nor its handoff could be removed,
    # and the title is packaged again on request: from the same handoff, or
    # from the original.
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    if handoff == "none":
        library._remove(rig.inbox)
        rig.catalog.steps["transcode"] = "not_applicable"
    with monkeypatch.context() as m:
        m.setattr(library, "_remove", lambda _path: False)
        m.setattr(library, "_cleared", lambda _staging: False)
        rig.run()
    assert rig.catalog.steps["package"] == "done" and rig.binaries.builds == 1
    assert rig.share.staging.exists()
    rig.catalog.steps["package"] = "pending"
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.run()
    assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    assert not rig.inbox.exists()


def test_a_sentinel_that_cannot_be_removed_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == rig.share.staging / pk.SENTINEL:
            raise PermissionError(13, "Permission denied")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    logs = rig.run()
    assert rig.catalog.steps["package"] == "done" and rig.broker.committed == 1
    assert [e["dir"] for e in logs if e["event"] == "packager.staging.sentinel_left"] == [
        str(rig.share.staging)]


# ---------------------------------------------- the handoff and the original

def _encode_again(rig: Rig) -> None:
    """The transcoder's next handoff in the inbox, for the same file."""
    _handoff(rig.inbox)
    contract = rig.inbox / "renditions.json"
    later = contract.stat().st_mtime_ns + 60_000_000_000
    contract.write_text(json.dumps({**json.loads(contract.read_text()), "timestampOffset": 0.0}))
    os.utime(contract, ns=(later, later))


@rigs(["item-v1"])
def test_the_original_is_never_packaged_over_the_renditions_encoded_for_it(rig: Rig) -> None:
    # The transcode is done and its handoff is gone, whatever took it.
    rig.run()
    live = {p: p.read_bytes() for p in pk._item_root(ITEM, "movie").rglob("*") if p.is_file()}
    rig.catalog.steps["package"] = "failed"
    rig.broker.messages.append(Message(rig.event(status="retry"), 1))
    rig.run()
    assert rig.binaries.builds == 1
    assert rig.catalog.errors == [f"the transcode step is done, but its handoff is not in "
                                  f"{rig.inbox}: transcode the item again"]
    assert {p: p.read_bytes() for p in live} == live


@rigs(["item-v1"])
@pytest.mark.parametrize("transcode", ["not_applicable", "skipped"])
def test_an_original_that_needed_no_encode_is_packaged(rig: Rig, transcode: str) -> None:
    for f in rig.inbox.iterdir():
        f.unlink()
    rig.inbox.rmdir()
    rig.catalog.steps["transcode"] = transcode
    rig.run()
    assert rig.binaries.builds == 1 and rig.catalog.steps["package"] == "done"


@rigs(PACKAGES)
@pytest.mark.parametrize("by_now", ["encoding", "encoded"])
@pytest.mark.parametrize("call", [COMPLETE, STEP])
def test_a_handoff_written_while_it_waits_is_kept_for_its_own_run(
    rig: Rig, by_now: str, call: str,
) -> None:
    # Encoded again in between: the transcoder emptied the inbox, and has
    # written its renditions.json (encoded) or not yet (encoding).
    def again(waits: int) -> None:
        if waits == 1:
            if by_now == "encoded":
                _encode_again(rig)
            else:
                (rig.inbox / "renditions.json").unlink()
            (rig.inbox / "v1.mkv").write_bytes(b"the new one")
            rig.catalog.steps["package"] = "pending"

    rig.catalog.answers[call] = [503]
    rig.broker.stop.on_wait = again
    rig.run()
    assert (rig.inbox / "v1.mkv").read_bytes() == b"the new one"
    assert rig.catalog.rows == 1 and rig.broker.committed == 1
    if rig.extra:
        return                       # its state is ready by the package alone
    # The step is the new run's: done now, its handover would be only acked.
    assert rig.catalog.steps["package"] == "pending"
    if by_now == "encoded":
        rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
        rig.run()
        assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
        assert not rig.inbox.exists()


@pytest.mark.parametrize("says", ["the run's note", "the times"])
def test_a_version_of_an_earlier_encode_is_recorded_and_the_new_one_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, says: str,
) -> None:
    # The run died before its version was recorded, and the item was encoded
    # again: the version in place is reported as what it is, and the new
    # handoff goes into a version of its own, not away with the old one's.
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    if says == "the times":
        library.remove_staging(rig.share.staging)        # the startup sweep's, a day later
    _encode_again(rig)
    rig.run()
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    assert rig.binaries.builds == 2
    assert rig.timeline == ["package", "package", ("package", "done"), "commit"]
    assert all(rig.seen) and not rig.inbox.exists()


def _no_note(rig: Rig, how: str) -> None:
    """A run whose handoff nothing says, dead before its version was
    recorded."""
    rig.catalog.dies = (COMPLETE, "before")
    with rig.monkeypatch.context() as m:
        if how == "unreadable":
            m.setattr(library, "handoff_id", lambda _inbox: library.UNREADABLE)
        rig.dies()
    if how == "gone":
        library.remove_staging(rig.share.staging)


def test_a_version_whose_note_cannot_say_its_handoff_goes_by_the_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    _no_note(rig, "unreadable")
    _encode_again(rig)
    rig.run()
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    assert not rig.inbox.exists()                        # packaged, by the second


@pytest.mark.parametrize("how", ["unreadable", "gone"])
def test_a_handoff_nothing_says_was_packaged_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    # It is no newer than the version, which does not prove it is the one the
    # version was made from: it may have been written while that was built.
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    _no_note(rig, how)
    logs = rig.run()
    assert rig.binaries.builds == 1 and rig.catalog.steps["package"] == "done"
    assert rig.inbox.exists()
    assert [e["dir"] for e in logs if e["event"] == "packager.inbox.kept"] == [str(rig.inbox)]


def test_two_handoffs_that_cannot_be_read_are_not_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The version is recorded, the step is not, and the item was encoded again.
    rig = Rig("item-v2", Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    monkeypatch.setattr(library, "handoff_id", lambda _inbox: library.UNREADABLE)
    rig.catalog.dies = (STEP, "before")
    rig.dies()
    _encode_again(rig)
    rig.run()
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    assert rig.binaries.builds == 2 and rig.inbox.exists()


@rigs(["extra-v2"])
@pytest.mark.parametrize("died", [False, True], ids=["recorded", "died"])
def test_a_new_encode_of_an_extra_in_place_is_kept(rig: Rig, died: bool) -> None:
    # The extra's folder is never written over, so the package in place is
    # reported again. The new encode is not in it.
    if died:
        rig.catalog.dies = (COMPLETE, "before")
        rig.dies()
    else:
        rig.run()
        rig.catalog.state = "transcoded"
        rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    _encode_again(rig)
    new = {p.name: p.read_bytes() for p in rig.inbox.iterdir()}
    logs = rig.run()
    assert rig.binaries.builds == 1 and rig.catalog.state == "ready"
    assert {p.name: p.read_bytes() for p in rig.inbox.iterdir()} == new
    assert [e["dir"] for e in logs if e["event"] == "packager.inbox.kept"] == [str(rig.inbox)]


@rigs(["extra-v2"])
def test_the_same_handoff_of_an_extra_is_packaged_once_and_goes(rig: Rig) -> None:
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    rig.run()
    rig.ended_well()


@rigs(PACKAGES)
def test_a_handoff_that_cannot_be_told_is_kept(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library, "handoff_id", lambda _inbox: library.UNREADABLE)
    rig.run()
    assert rig.catalog.steps["package"] == "done" and rig.inbox.exists()
