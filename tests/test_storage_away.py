"""A title on a storage of several (library.storage in its record): what of its
files is touched runs in a process of its own, and a storage that is missing,
empty, another one's or does not answer is never taken for one that lost its
files. With one storage, nothing of this: the record names none.

The catalog is test_catalog_away.py's, over real HTTP, since a run's process
makes a client of its own; the binaries are test_library_flow.py's, carried
into that process by starting it as a fork (one test starts it as it is
started in the image). A storage that does not answer is a FIFO in the
mark's place: reading it blocks, as reading a share does whose server is
off."""

from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from test_catalog_away import TOPIC, Message, Rig, _handoff
from test_library_flow import EXTRA, ITEM, VERSION, Binaries, Share

from packager import apart, extras, library, machine, main, renditions, storage, worker
from packager import packager as pk
from packager.katalog import KatalogClient

# As they are, before a test's stand-ins take their place.
TRICKPLAY, FONTS = pk._generate_trickplay, pk._font_attachments

PLATFORM, STORAGE_ID = "6b1f0f9e-platform", "1d9c4a7b-storage"
AWAY, NO_ROOM = "waits_for=storage-away", "waits_for=no-room"


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The limits of a few seconds, and nothing of one test left to the next."""
    monkeypatch.setenv("no_proxy", "*")          # no lookup after a fork (macOS)
    monkeypatch.setattr(apart, "START_METHOD", "fork")
    monkeypatch.setattr(apart, "PROBE_SECONDS", 0.1)
    monkeypatch.setattr(apart, "GRACE_SECONDS", 1.5)
    monkeypatch.setattr(storage, "MARK_SECONDS", 0.5)
    monkeypatch.setattr(storage, "VOLUMES", Path("/nonexistent/volumes"))
    monkeypatch.setattr(storage, "_looks", {})
    monkeypatch.setattr(storage, "_was_away", False)
    monkeypatch.setattr(apart, "_lingering", {})
    yield


def mark(root: Path, storage_id: str = STORAGE_ID, platform: str = PLATFORM,
         name: str = "media") -> Path:
    path = root / storage.MARK
    path.unlink(missing_ok=True)
    path.write_text(json.dumps({"platform": platform, "storage": storage_id, "name": name}))
    return path


def hang(root: Path) -> Path:
    """The mark's place becomes one whose read does not return."""
    path = root / storage.MARK
    path.unlink(missing_ok=True)
    os.mkfifo(path)
    return path


def release(fifo: Path) -> None:
    """Let every read that waits for the FIFO come back. A reader that sleeps
    in its open misses a writer that has gone again before it wakes (macOS),
    so there is one for a moment, again and again, until nobody reads."""
    end = time.monotonic() + 30
    while time.monotonic() < end:
        try:
            writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:                              # no reader
            return
        time.sleep(0.01)
        os.close(writer)
        time.sleep(0.01)                             # for its read to see the end


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._serve()

    do_PUT = do_POST = do_GET

    def _serve(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        request = httpx.Request(self.command, f"http://catalog{self.path}", content=body or None)
        answer = self.server.catalog(request)
        said = answer.read()
        self.send_response(answer.status_code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def served() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def binaries(monkeypatch: pytest.MonkeyPatch) -> Binaries:
    return Binaries(monkeypatch)


class Title:
    """One message of a title (or of an extra) whose storage is the share."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
                 served: ThreadingHTTPServer, kind: str = "item-v2",
                 several: bool = True) -> None:
        self.share = Share(tmp_path, monkeypatch)
        self.root = self.share.lib
        self.rig = Rig(kind, self.share, binaries, monkeypatch)
        self.catalog = self.rig.catalog
        self.calls: list[str] = []
        self.served = served
        served.catalog = self._asked
        self.url = f"http://127.0.0.1:{served.server_address[1]}"
        self.monkeypatch = monkeypatch
        self.ran = tmp_path / "ran"              # who built, one process id a line
        binaries.hooks.append(self._built)
        self.during: list = []
        if several:
            self.name_storage()
            mark(self.root)

    def name_storage(self, **fields: str) -> None:
        self.rig._record["library"]["storage"] = {
            "id": STORAGE_ID, "name": "media", "platform": PLATFORM, "root": str(self.root),
            **fields}

    def _asked(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/token":
            self.calls.append(f"{request.method} {request.url.path}")
        return self.catalog(request)

    def _built(self, out_root: Path) -> None:
        with open(self.ran, "a") as f:
            f.write(f"{os.getpid()}\n")
        for hook in self.during:
            hook(out_root)

    def builders(self) -> list[int]:
        return [int(line) for line in self.ran.read_text().split()] if self.ran.exists() else []

    def run(self) -> None:
        self.rig.broker.stop.clear()
        client = KatalogClient(self.url, f"{self.url}/token", "worker", "not-a-secret")
        module = extras if self.rig.extra else worker
        self.monkeypatch.setattr(module, "build_consumer", self.rig.broker.consumer)
        loop = extras.run_extras_worker if self.rig.extra else worker.run_worker
        loop(client, "broker.test:9092", "group", TOPIC, "PLAINTEXT", 0.0, self.rig.broker.stop,
             pk.PackageOptions(old_package_grace_seconds=0))

    def step(self) -> str | None:
        return self.catalog.steps.get("package")

    def reported(self) -> list[tuple[str, str | None]]:
        """The ends of a step the catalog was told, with their details."""
        return self.said

    def made(self) -> list[str]:
        """Every file of the share, but the versions' and runs' own ids."""
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.name != storage.MARK)


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Every PUT of a step that is no heartbeat, as (status, details)."""
    from test_catalog_away import Catalog

    calls: list[tuple] = []
    serve = Catalog._serve

    def noted(self: Catalog, call: str, path: str, body: dict | None) -> httpx.Response:
        if "/steps/" in path and body is not None and body["status"] != "in_progress":
            calls.append((body["status"], body.get("details")))
        return serve(self, call, path, body)

    monkeypatch.setattr(Catalog, "_serve", noted)
    return calls


@pytest.fixture
def title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
          served: ThreadingHTTPServer, said: list) -> Title:
    return Title(tmp_path, monkeypatch, binaries, served)


def waited_away(t: Title, said: list) -> None:
    """The step waits for the storage, no failure, and the message is done."""
    assert said == [("pending", AWAY)]
    assert t.catalog.errors == [] and t.catalog.posts == 0
    assert t.rig.broker.committed == 1


# ---------------------------------------------------------------- one storage

def test_one_storage_is_as_before_and_several_make_the_same_package(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
        served: ThreadingHTTPServer, said: list) -> None:
    one = Title(tmp_path / "one", monkeypatch, binaries, served, several=False)

    def never(*_args: object) -> None:
        raise AssertionError("asked of one storage")

    with monkeypatch.context() as m:             # not one access more
        m.setattr(storage, "_read", never)
        m.setattr(apart, "Run", never)
        one.run()
    assert one.builders() == [os.getpid()]       # built by the loop itself
    assert said[-1][0] == "done"
    before, calls = one.made(), list(one.calls)

    said.clear()
    several = Title(tmp_path / "several", monkeypatch, binaries, served)
    several.run()
    assert said[-1][0] == "done" and several.rig.broker.committed == 1
    assert several.builders() != [os.getpid()] and len(several.builders()) == 1
    assert several.made() == before              # the same paths
    # The run's process reads record and steps once more, and no other call differs.
    record, steps = f"GET /api/analyze/items/{ITEM}", f"GET /api/analyze/items/{ITEM}/steps"
    assert several.calls == [record, steps, *calls]


def test_a_run_started_as_in_the_image(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
        served: ThreadingHTTPServer, said: list) -> None:
    """Not as a fork: what a run's process is started with reaches it."""
    monkeypatch.setattr(apart, "START_METHOD", "forkserver")
    monkeypatch.setattr(apart, "GRACE_SECONDS", 60.0)
    t = Title(tmp_path, monkeypatch, binaries, served)
    t.catalog.steps["transcode"] = "skipped"
    t.rig._record["path"] = str(t.root / "not-there.mkv")
    t.run()
    assert said == [("failed", None)] and "not-there.mkv" in t.catalog.errors[0]
    assert t.rig.broker.committed == 1


# ---------------------------------------------------------------- before a run

def test_a_503_that_says_it_waits_fails_nothing(title: Title, said: list) -> None:
    for reason in ("storage-away", "no-room"):
        title.catalog.always["record"] = httpx.Response(
            503, json={"error": f"it waits for its storage: {reason}", "reason": reason})
        title.rig.broker.committed = 0
        title.run()
        assert title.rig.broker.committed == 1 and said == []
    assert title.builders() == [] and title.rig.broker.stop.waited == []


def test_any_other_503_keeps_the_message(title: Title, said: list) -> None:
    title.catalog.answers["record"] = [httpx.Response(503, json={"error": "starting"})]
    title.run()
    assert title.rig.broker.stop.waited != [] and said[-1][0] == "done"


@pytest.mark.parametrize("how", ["missing", "empty", "other platform", "other storage", "hangs",
                                 "garbage"])
def test_a_storage_that_is_not_there_gets_nothing(title: Title, said: list, how: str) -> None:
    if how in ("missing", "empty"):
        (title.root / storage.MARK).unlink()
    if how == "empty":
        title.rig._record["library"]["storage"]["root"] = str(title.root)
        (title.root / "movies").mkdir(exist_ok=True)
    elif how == "other platform":
        mark(title.root, platform="another")
    elif how == "other storage":
        mark(title.root, storage_id="another")
    elif how == "garbage":
        (title.root / storage.MARK).write_text("{")
    elif how == "hangs":
        fifo = hang(title.root)
    before = title.made()
    title.monkeypatch.setattr(apart, "GRACE_SECONDS", 30.0)    # said at once, not after it
    began = time.monotonic()
    title.run()
    assert time.monotonic() - began < 10
    waited_away(title, said)
    assert title.builders() == [] and title.made() == before
    if how == "hangs":
        release(fifo)


def test_one_that_is_back_is_packaged_and_one_read_is_out_at_a_time(
        title: Title, said: list) -> None:
    # The marks' reads alone: the catalog here has threads too, one a request.
    def reads() -> set[threading.Thread]:
        return {t for t in threading.enumerate() if t.name == "packager-mark"}

    fifo = hang(title.root)
    before = reads()
    for _ in range(3):
        title.rig.broker.committed = 0
        title.run()
    assert said == [("pending", AWAY)] * 3
    assert len(reads() - before) == 1                   # one thread waits, not three
    release(fifo)
    assert storage._looks[str(title.root)].done.wait(30)   # the read that was out is over
    said.clear()
    mark(title.root)
    title.rig.broker.committed = 0
    title.run()
    assert said[-1][0] == "done"


# ---------------------------------------------------------------- under a run

def _a_tool(root: Path) -> None:
    """A tool of the run that would go on for long, its process id noted."""
    tool = subprocess.Popen(["sleep", "600"])
    (root.parent / "tool").write_text(str(tool.pid))


def _ended(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("how", ["missing", "hangs"])
def test_a_storage_that_goes_under_a_run_ends_it(title: Title, said: list, how: str) -> None:
    def goes(_out: Path) -> None:
        _a_tool(title.root)
        if how == "missing":
            (title.root / storage.MARK).unlink()
        else:
            hang(title.root)
        time.sleep(600)                              # a call that does not return

    title.during.append(goes)
    began = time.monotonic()
    title.run()
    took = time.monotonic() - began
    assert apart.GRACE_SECONDS <= took < 30
    waited_away(title, said)
    [run] = title.builders()
    assert _ended(run) and _ended(int((title.root.parent / "tool").read_text()))
    # Nothing was cleaned on a storage that is away: its staging folder stays.
    assert title.share.staging.is_dir() and not title.share.version_dir.exists()
    assert apart._lingering.get(STORAGE_ID, []) == []
    if how == "hangs":
        release(title.root / storage.MARK)


def test_a_storage_that_comes_back_in_time_is_waited_for(title: Title, said: list) -> None:
    def blinks(_out: Path) -> None:
        kept = title.root / "kept-mark"
        os.rename(title.root / storage.MARK, kept)
        time.sleep(0.5)
        os.rename(kept, title.root / storage.MARK)

    title.during.append(blinks)
    title.run()
    assert [status for status, _ in said] == ["done"] and title.share.version_dir.is_dir()


def test_a_tool_that_is_slow_is_no_storage_that_is_away(title: Title, said: list) -> None:
    title.during.append(lambda _out: time.sleep(apart.GRACE_SECONDS * 2))
    title.run()
    assert [status for status, _ in said] == ["done"]


@pytest.mark.parametrize("gone", [False, True])
def test_a_run_that_fails_with_its_storage_gone_is_no_failure(
        title: Title, said: list, gone: bool) -> None:
    """An empty mount answers at once: an error, not a hang."""
    def fails(_out: Path) -> None:
        if gone:
            (title.root / storage.MARK).unlink()
        raise OSError(errno.ENOENT, "No such file or directory", str(title.root / "x"))

    title.during.append(fails)
    title.run()
    if gone:
        waited_away(title, said)
    else:
        assert said == [("failed", None)]


def test_a_run_whose_process_ends_by_itself_is_tried_again(title: Title, said: list) -> None:
    def dies_once(_out: Path) -> None:
        flag = title.root.parent / "died"
        if not flag.exists():
            flag.touch()
            os.kill(os.getpid(), signal.SIGKILL)

    title.during.append(dies_once)
    title.run()
    assert said[-1][0] == "done" and len(title.builders()) == 2


def test_while_a_run_is_still_there_no_title_of_its_storage_is_begun(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stuck:
        def left(self) -> bool:
            return True

    apart._lingering[STORAGE_ID] = [Stuck()]
    monkeypatch.setattr(apart, "Run", lambda _job: pytest.fail("a run was begun"))
    title.run()
    waited_away(title, said)
    # A title of another storage goes on.
    other = storage.Storage("other", "archive", PLATFORM, str(title.root))
    mark(title.root, storage_id="other")
    assert apart.before(other) is None


def test_a_storage_back_after_a_failed_write_is_tried_again(title: Title, said: list) -> None:
    def fails_once(_out: Path) -> None:
        flag = title.root.parent / "failed"
        if flag.exists():
            return
        flag.touch()
        kept = title.root / "kept-mark"
        os.rename(title.root / storage.MARK, kept)
        threading.Timer(0.6, os.rename, (kept, title.root / storage.MARK)).start()
        raise OSError(errno.EIO, "Input/output error", str(title.root / "x"))

    title.during.append(fails_once)
    title.run()
    assert [status for status, _ in said] == ["done"] and len(title.builders()) == 2


def test_a_run_that_does_not_end_stays_on_the_books(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    def goes(_out: Path) -> None:
        (title.root / storage.MARK).unlink()
        time.sleep(600)

    real = apart._group_left
    monkeypatch.setattr(apart, "KILL_SECONDS", 0.2)
    monkeypatch.setattr(apart, "_group_left", lambda _pid: True)
    title.during.append(goes)
    title.run()
    assert len(apart._lingering[STORAGE_ID]) == 1
    mark(title.root)                             # back, with the run still there
    title.during.clear()
    said.clear()
    title.rig.broker.committed = 0
    title.run()
    waited_away(title, said)
    assert len(title.builders()) == 1
    monkeypatch.setattr(apart, "_group_left", real)
    said.clear()
    title.rig.broker.committed = 0
    title.run()
    assert said[-1][0] == "done"


def test_a_finished_step_cleans_nothing_on_a_storage_that_is_away(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:        # a run that ended before it cleaned up
        m.setattr(library, "finish", lambda *_args, **_kwargs: None)
        title.run()
    assert said[-1][0] == "done" and title.share.inbox.is_dir()
    said.clear()
    (title.root / storage.MARK).unlink()
    before = title.made()
    title.rig.broker.committed = 0
    title.run()
    assert title.rig.broker.committed == 1 and said == [] and title.made() == before
    mark(title.root)
    title.rig.broker.committed = 0
    title.run()
    assert not title.share.inbox.exists() and said == []


def test_a_done_step_is_not_said_to_wait(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    def goes(*_args: object, **_kw: object) -> None:
        (title.root / storage.MARK).unlink()
        time.sleep(600)

    monkeypatch.setattr(library, "finish", goes)
    # The catalog may be away as well: asked again, it is still not said.
    ask, asked = title._asked, []

    def once_away(request: httpx.Request) -> httpx.Response:
        if said and request.method == "GET" and not asked:
            asked.append(request.url.path)
            return httpx.Response(503, json={"error": "starting"})
        return ask(request)

    title.served.catalog = once_away
    title.run()
    assert asked and [status for status, _ in said] == ["done"]
    assert title.rig.broker.committed == 1


def test_a_done_extra_is_not_said_to_wait(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
        served: ThreadingHTTPServer, said: list) -> None:
    t = Title(tmp_path, monkeypatch, binaries, served, kind="extra-v2")

    def goes(*_args: object, **_kw: object) -> None:
        (t.root / storage.MARK).unlink()
        time.sleep(600)

    monkeypatch.setattr(library, "finish", goes)
    t.run()
    assert [status for status, _ in said] == ["done"] and t.rig.broker.committed == 1


@pytest.mark.parametrize("times", [0.8, 1.6])
def test_a_storage_that_answers_slowly_is_not_away(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch, times: float) -> None:
    # Every read of its mark comes back right, some after the limit.
    real, me, slow = storage._read, os.getpid(), title.root.parent / "slow"

    def read(root: str) -> tuple:
        if os.getpid() == me and slow.exists():
            time.sleep(storage.MARK_SECONDS * times)
        return real(root)

    def works(_out: Path) -> None:
        slow.touch()
        time.sleep(apart.GRACE_SECONDS * 3)

    monkeypatch.setattr(storage, "_read", read)
    title.during.append(works)
    title.run()
    assert [status for status, _ in said] == ["done"]


def test_an_absence_counts_from_the_last_right_answer(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    of = storage.Storage(STORAGE_ID, "media", PLATFORM, str(tmp_path))
    run = object.__new__(apart.Run)
    run.job, run._tmp = apart.Job("item", of), str(tmp_path / "tmp")
    run._gone, run._from = None, 0.0
    mark(tmp_path)
    assert storage.fault(of) is None
    answered = run._answered = storage.answered(of)
    time.sleep(0.2)
    mark(tmp_path, storage_id="another")          # an answer, not a right one
    run._look()
    assert run._gone == answered == storage.answered(of)
    run._gone, run._from = None, answered + 0.1  # or the try's begin: nobody asked before
    run._look()
    assert run._gone == run._from
    mark(tmp_path)
    run._look()
    assert run._gone is None and storage.answered(of) > answered


def test_a_mark_read_that_began_earlier_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # What it says may be of before the storage went.
    go, reads = threading.Event(), []

    def read(_root: str) -> tuple:
        reads.append(len(reads))
        mine = reads[-1]
        if mine == 0:
            go.wait(10)
        return {"read": mine}, None

    monkeypatch.setattr(storage, "_read", read)
    first = threading.Thread(target=storage.look, args=("/there", 5.0))
    first.start()
    while not reads:
        time.sleep(0.01)
    threading.Timer(0.2, go.set).start()
    assert storage.look("/there", 5.0) == ({"read": 1}, None)
    first.join()


def test_a_mark_says_nothing_while_its_volume_does_not_answer(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A share's client may have the mark itself in its cache.
    mark(tmp_path)
    of = storage.Storage(STORAGE_ID, "media", PLATFORM, str(tmp_path))
    assert storage.mark_fault(of) is None

    def fails(_root: object) -> None:
        raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))

    monkeypatch.setattr(os, "statvfs", fails)
    assert os.strerror(errno.ESTALE) in str(storage.mark_fault(of))


def test_a_storage_is_asked_before_each_further_try(title: Title, said: list) -> None:
    # It goes between two tries: the second begins once it is back.
    seen = title.root.parent / "seen"

    def tries(_out: Path) -> None:
        with open(seen, "a") as f:
            f.write(f"{(title.root / storage.MARK).exists()}\n")
        if len(title.builders()) == 1:
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE), str(title.root / "x"))

    def between(_waits: int) -> None:
        kept = title.root.parent / "kept-mark"
        os.rename(title.root / storage.MARK, kept)
        threading.Timer(0.8, os.rename, (kept, title.root / storage.MARK)).start()

    title.during.append(tries)
    title.rig.broker.stop.on_wait = between
    title.run()
    assert seen.read_text().split() == ["True", "True"]
    assert [status for status, _ in said] == ["done"]


def test_a_run_has_a_temporary_folder_of_its_own(title: Title, said: list) -> None:
    seen = title.root.parent / "tmp"
    title.during.append(lambda _out: seen.write_text(
        f"{tempfile.gettempdir()}\n{os.environ['TMPDIR']}"))
    title.run()
    ours, env = seen.read_text().split()
    assert ours == env != tempfile.gettempdir() and Path(ours).name.startswith("packager-run-")
    assert said[-1][0] == "done" and not Path(ours).exists()


def test_the_run_of_another_message_is_ended_first(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    class Fake:
        def __init__(self, job: apart.Job) -> None:
            self.id = job.id
            order.append(f"{self.id} begins")

        def step(self) -> str:
            return "again"

        def end(self) -> None:
            order.append(f"{self.id} ends")

    monkeypatch.setattr(apart, "Run", Fake)
    monkeypatch.setattr(apart, "before", lambda _of: None)
    of, runs = storage.Storage("s", "media", "p", "/there"), apart.Runs()
    for place, item in ((1, "a"), (1, "a"), (2, "b")):
        runs.place = place
        with pytest.raises(apart.Again):
            runs.work(apart.Job("item", of, id=item), None)
    assert order == ["a begins", "a ends", "b begins"]


@pytest.mark.parametrize("waits", [storage.Waits("no-room"), storage.NoRoom()],
                         ids=["the catalog's", "no room"])
def test_a_wait_is_no_error_the_machine_is_asked_about(
        waits: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine, "check", lambda *_args: pytest.fail("asked"))
    with pytest.raises(type(waits)), machine.checked():
        raise waits


# ---------------------------------------------------------------- what is left out

def _away_for_a_moment(t: Title, seconds: float) -> None:
    kept = t.root.parent / "kept-mark"
    os.rename(t.root / storage.MARK, kept)
    time.sleep(seconds)
    os.rename(kept, t.root / storage.MARK)


@pytest.mark.parametrize(("says", "away"), [
    ("v1.mkv: No such file or directory", None),     # an empty mount, and back at once
    ("v1.mkv: Permission denied", None),
    ("Invalid data found when processing input", "then"),    # only its watcher saw it
    ("Invalid data found when processing input", "later"),   # after the look that missed it
])
def test_no_rendition_is_left_out_for_a_moment_without_the_storage(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch, says: str,
        away: str | None) -> None:
    real, tried = pk._ffprobe, title.root.parent / "tried"

    def probe(path: Path) -> pk._Probe:
        if Path(path).name != "v1.mkv" or tried.exists():
            return real(path)
        tried.touch()
        if away == "then":
            _away_for_a_moment(title, 0.6)
        raise subprocess.CalledProcessError(1, ["ffprobe"], stderr=says)

    monkeypatch.setattr(pk, "_ffprobe", probe)
    if away == "later":
        title.during.append(lambda _out: len(title.builders()) == 1
                            and _away_for_a_moment(title, 0.6))
    title.run()
    assert [status for status, _ in said] == ["done"] and "missing" not in said[0][1]
    assert (title.share.version_dir / "hls" / "v1").is_dir()


def test_a_rendition_that_can_not_be_read_is_left_out_as_ever(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    real = pk._ffprobe

    def probe(path: Path) -> pk._Probe:
        if Path(path).name == "v1.mkv":
            raise subprocess.CalledProcessError(1, ["ffprobe"], stderr="Invalid data found")
        return real(path)

    monkeypatch.setattr(pk, "_ffprobe", probe)
    title.run()
    assert [status for status, _ in said] == ["done"] and "missing=v1" in said[0][1]
    assert title.rig.broker.stop.waited == []


def test_one_that_can_not_be_read_is_left_out_once_a_try_has_its_storage_throughout(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    real, tries = pk._ffprobe, title.root.parent / "tries"

    def probe(path: Path) -> pk._Probe:
        if Path(path).name != "v1.mkv":
            return real(path)
        with open(tries, "a") as f:
            f.write("tried\n")
        if tries.read_text().count("tried") == 1:
            _away_for_a_moment(title, 0.6)
        raise subprocess.CalledProcessError(1, ["ffprobe"], stderr="Invalid data found")

    monkeypatch.setattr(pk, "_ffprobe", probe)
    title.run()
    assert [status for status, _ in said] == ["done"] and "missing=v1" in said[0][1]
    assert tries.read_text().count("tried") == 2


def test_a_full_temporary_folder_costs_no_rendition(
        title: Title, said: list, binaries: Binaries, monkeypatch: pytest.MonkeyPatch) -> None:
    def ffmpeg(label: str, args: list[str]) -> None:
        if label == "remux v1":
            failed = pk.PackageError(f"ffmpeg {label} exited 228: {os.strerror(errno.ENOSPC)}")
            failed.wrote = args[-1]
            raise failed
        binaries._ffmpeg(label, args)

    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", ffmpeg)
    figures(monkeypatch, title.root, 0)                  # nor is it the storage's room
    title.run()
    assert said == [("failed", None)]


def test_no_subtitle_file_is_left_out_for_a_moment_without_the_storage(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    real, looks = pk._read_subtitle, []

    def look(f: pk._SubtitleFile) -> pk._SubtitleFile:
        looks.append(f)
        if len(looks) <= 2:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(f.path))
        return real(f)

    monkeypatch.setattr(pk, "_read_subtitle", look)
    title.run()
    assert [status for status, _ in said] == ["done"] and "subs_missing" not in said[0][1]


@pytest.mark.parametrize("says", ["No such file or directory", "", "No space left on device"])
def test_no_scrub_pictures_are_left_out_for_the_storage(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch, says: str) -> None:
    # "": the tool ends well, and what it wrote is not there.
    real, tried = pk.run_tool, title.root.parent / "tried"

    def tool(args: list[str], **kw: object) -> subprocess.CompletedProcess:
        if not str(args[-1]).endswith("sprite-%04d.jpg"):
            return real(args, **kw)
        full = says.startswith("No space")
        if says and (full or not tried.exists()):
            tried.touch()
            raise subprocess.CalledProcessError(228, args, stderr=f"{args[-1]}: {says}")
        if not says and not tried.exists():
            tried.touch()
            _away_for_a_moment(title, 0.6)
        else:
            Path(str(args[-1]).replace("%04d", "0000")).write_bytes(b"\xff\xd8jpg")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(pk, "run_tool", tool)
    monkeypatch.setattr(pk, "_generate_trickplay", TRICKPLAY)
    title.run()
    if says.startswith("No space"):
        assert said == [("failed", None)]        # a quota: the storage shows room
    else:
        assert [status for status, _ in said] == ["done"]
        assert (title.share.version_dir / "trickplay" / "thumbnails.vtt").is_file()


@pytest.fixture
def on_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> storage.Storage:
    """This process as a run's own, on a storage that is there."""
    mark(tmp_path)
    of = storage.Storage(STORAGE_ID, "media", PLATFORM, str(tmp_path))
    monkeypatch.setattr(storage, "current", of)
    return of


def _text_rendition(root: Path, monkeypatch: pytest.MonkeyPatch, says: str) -> bool:
    def shaka(*_args: object) -> None:
        raise pk.PackageError(f"packager text s0 exited 1: {says}")

    monkeypatch.setattr(pk, "_run_shaka", shaka)
    entry = {"id": "sub0", "path": "0.vtt", "format": "webvtt", "visible": True}
    pk._package_text_tracks([entry], root, 6)
    return entry.get("_no_rendition") is True


def _fonts(root: Path, monkeypatch: pytest.MonkeyPatch, says: str) -> bool:
    def tool(args: list[str], **_kw: object) -> None:
        raise subprocess.CalledProcessError(1, args, stderr=says)

    monkeypatch.setattr(pk, "run_tool", tool)
    left_out: list[str] = []
    FONTS(root / "0.vtt", left_out)
    return left_out == ["unread"]


def _unlisted_codec(root: Path, monkeypatch: pytest.MonkeyPatch, says: str) -> bool:
    if says != "bad data":
        monkeypatch.setattr(storage, "_was_away", True)
    monkeypatch.setattr(pk, "_ffprobe", lambda _path: pk._Probe("", 1, {}, [], []))
    missing: list[str] = []
    pk._remux_video(pk.VideoInput("v1", root / "0.vtt"), root, 0.0, missing=missing)
    return missing == ["v1"]


@pytest.mark.parametrize("part", [_text_rendition, _fonts, _unlisted_codec])
def test_what_a_tool_was_not_given_is_not_left_out(
        part: Callable, on_storage: storage.Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(on_storage.root)
    (root / "0.vtt").write_text("WEBVTT\n")
    assert part(root, monkeypatch, "bad data")               # the file's own fault
    with pytest.raises(machine.NotReady):
        part(root, monkeypatch, os.strerror(errno.ENOENT))
    monkeypatch.setattr(storage, "_was_away", False)
    if part is _text_rendition:                              # one storage: as ever
        monkeypatch.setattr(storage, "current", None)
        assert part(root, monkeypatch, os.strerror(errno.ENOENT))


def test_a_listed_rendition_not_there_for_one_look_is_waited_for(
        on_storage: storage.Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(on_storage.root)
    for name in ("v0.mkv", "v1.mkv"):
        (root / name).write_bytes(b"x")
    (root / renditions.CONTRACT_FILE).write_text(json.dumps({
        "version": 1, "video": [{"id": "v0", "file": "v0.mkv"}, {"id": "v1", "file": "v1.mkv"}]}))
    real, missed = Path.exists, []

    def exists(self: Path) -> bool:
        if self.name == "v1.mkv" and not missed:
            missed.append(self)
            return False
        return real(self)

    with monkeypatch.context() as m:
        m.setattr(Path, "exists", exists)
        with pytest.raises(machine.NotReady):
            renditions.resolve_inputs(root, str(root / "v0.mkv"))
    (root / "v1.mkv").unlink()
    assert renditions.resolve_inputs(root, str(root / "v0.mkv")).missing == ("v1",)


def test_an_absence_of_an_earlier_try_says_nothing_of_this_one(
        on_storage: storage.Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(on_storage.root)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    assert not storage.was_away()
    (root / storage.AWAY_NOTE).touch()                       # its watcher's
    assert storage.was_away()
    storage.try_begins()
    assert not storage.was_away()
    (root / storage.MARK).unlink()
    with pytest.raises(OSError, match="is away"):
        storage.ensure()
    mark(root)
    assert storage.was_away()


# ---------------------------------------------------------------- no room

def figures(monkeypatch: pytest.MonkeyPatch, root: Path, free: int | Callable[[], int]) -> None:
    """What the disks say they have free: the storage at `root` so much, every
    other one enough."""
    def usage(path: object) -> object:
        left = 500 << 30
        if Path(str(path)).is_relative_to(root):
            left = free() if callable(free) else free
        return shutil._ntuple_diskusage(1000 << 30, (1000 << 30) - left, left)

    monkeypatch.setattr(shutil, "disk_usage", usage)


ROOM = 200 << 30


def test_no_room_is_only_said_where_the_storage_shows_it(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    # A write's own error names no file: it may be another disk's, or a quota
    # the storage's figures do not show. That title fails, and is seen.
    def full(_out: Path) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    figures(monkeypatch, title.root, ROOM)
    title.during.append(full)
    title.run()
    assert said == [("failed", None)] and title.rig.broker.committed == 1


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2", "extra-v2", "add"])
def test_the_room_is_looked_at_before_what_the_run_wrote_is_gone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
        served: ThreadingHTTPServer, said: list, kind: str) -> None:
    t = Title(tmp_path, monkeypatch, binaries, served,
              kind="takein-v2" if kind == "add" else kind)
    if kind == "add":
        t.run()
        t.rig.takein, t.rig.step = False, "package"
        t.catalog.steps = {"transcode": "done", "package": "pending"}
        _handoff(t.rig.inbox)
        t.rig.broker.messages = [Message(t.rig.event(), 0)]
        t.rig.broker.committed = 0
        said.clear()
    work = t.share.work / "staging"
    figures(monkeypatch, t.root, lambda: 0 if any(work.glob("*/*/hls/half")) else ROOM)

    def full(out: Path) -> None:
        (out / "hls").mkdir(exist_ok=True)
        (out / "hls" / "half").write_bytes(b"half")
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    if kind == "takein-v2":
        monkeypatch.setattr(library, "_source_of",
                            lambda *_args: full(t.share.staging / "version"))
    t.during.append(full)
    t.run()
    assert said == [("pending", NO_ROOM)]


@pytest.mark.parametrize(("free", "what"), [(0, "waits"), (ROOM, "fails")])
def test_a_run_that_fails_where_a_test_write_finds_no_room(
        free: int, what: str, on_storage: storage.Storage,
        monkeypatch: pytest.MonkeyPatch) -> None:
    # Its own error says nothing of room.
    root = Path(on_storage.root)
    real = tempfile.TemporaryFile

    def temporary(*args: object, **kw: object) -> object:
        if Path(str(kw["dir"])) == root:
            raise OSError(errno.EDQUOT, os.strerror(errno.EDQUOT))
        return real(*args, **kw)

    monkeypatch.setattr(tempfile, "TemporaryFile", temporary)
    figures(monkeypatch, root, free)
    if what == "waits":
        with pytest.raises(storage.NoRoom):
            machine.check(ValueError("half a file"), root)
    else:
        machine.check(ValueError("half a file"), root)       # the title's own failure


@pytest.mark.parametrize("what", ["ENOSPC", "EDQUOT", "a tool's words"])
def test_a_write_without_room_waits_and_leaves_nothing(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    figures(monkeypatch, title.root, 0)

    def full(out: Path) -> None:
        (out / "hls").mkdir(parents=True, exist_ok=True)
        (out / "hls" / "half").write_bytes(b"half")
        if what == "a tool's words":
            raise pk.PackageError("ffmpeg x exited 1: av_interleaved_write_frame(): "
                                  "No space left on device")
        number = errno.ENOSPC if what == "ENOSPC" else errno.EDQUOT
        raise OSError(number, os.strerror(number), str(out / "half"))

    title.during.append(full)
    title.run()
    assert said == [("pending", NO_ROOM)] and title.catalog.errors == []
    assert title.rig.broker.committed == 1
    assert not title.share.staging.exists() and not title.share.version_dir.exists()
    assert title.share.original.is_file() and title.share.inbox.exists()


def test_a_full_temporary_folder_is_no_full_storage(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    figures(monkeypatch, title.root, 0)

    def full(_out: Path) -> None:
        failed = pk.PackageError(f"ffmpeg x exited 1: {os.strerror(errno.ENOSPC)}")
        failed.wrote = os.path.join(tempfile.gettempdir(), "x.mp4")
        raise failed

    title.during.append(full)
    title.run()
    assert said == [("failed", None)]


def test_what_does_not_reach_the_disk_is_not_put_in_place(
        title: Title, said: list, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(_fd: int) -> None:
        raise OSError(errno.EDQUOT, os.strerror(errno.EDQUOT))

    figures(monkeypatch, title.root, 0)
    title.during.append(lambda _out: monkeypatch.setattr(os, "fsync", full))
    title.run()
    assert said == [("pending", NO_ROOM)]
    assert not title.share.version_dir.exists() and not title.share.source_dir.exists()


def _synced(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The files and folders flushed, by their inodes."""
    seen: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: seen.append(os.fstat(fd).st_ino))
    return seen


def test_a_flush_takes_every_file_and_every_folder(
        on_storage: storage.Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Path(on_storage.root) / "version"
    (folder / "hls" / "v0").mkdir(parents=True)
    (folder / "hls" / "v0" / "init.mp4").write_bytes(b"x")
    (folder / "version.json").write_text("{}")
    seen = _synced(monkeypatch)
    storage.flush(folder)
    assert sorted(seen) == sorted(p.stat().st_ino for p in [folder, *folder.rglob("*")])


def test_a_folder_that_can_not_be_listed_fails_the_flush(
        on_storage: storage.Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Path(on_storage.root) / "version"
    (folder / "hls").mkdir(parents=True)
    real = os.scandir

    def scandir(path: object) -> object:
        if Path(str(path)).name == "hls":
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(OSError, match=os.strerror(errno.EIO)):
        storage.flush(folder)


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2"])
def test_the_original_moves_once_its_package_is_on_the_disk(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    # And then each rename is put there, before the version is handed over.
    rig = Rig(kind, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)
    root, share = rig.share.lib, rig.share
    mark(root)
    monkeypatch.setattr(storage, "current",
                        storage.Storage(STORAGE_ID, "media", PLATFORM, str(root)))
    flushed, seen, flush, names = [], _synced(monkeypatch), storage.flush, storage.flush_names
    arrival = share.original.parent.stat().st_ino

    def noted(folder: Path) -> None:
        flushed.append((folder.name, share.original.exists()))
        flush(folder)

    moved = []

    def named(*folders: Path) -> None:
        moved.append([f.name for f in folders])
        names(*folders)

    monkeypatch.setattr(storage, "flush", noted)
    monkeypatch.setattr(storage, "flush_names", named)
    rig.run()
    assert rig.catalog.steps[rig.step] == "done"
    assert flushed == [("source", True), ("version", True)]
    assert moved[-2:] == [["version", share.original.parent.name], ["versions", VERSION]]
    assert {arrival, share.version_dir.stat().st_ino, share.version_dir.parent.stat().st_ino,
            share.source_dir.parent.stat().st_ino} <= set(seen)


def test_a_source_staged_again_asks_for_the_mark_before_the_first_one_goes(
        on_storage: storage.Storage) -> None:
    root = Path(on_storage.root)
    (root / "source").mkdir()
    (root / storage.MARK).unlink()
    item = type("Item", (), {"id": ITEM})()

    def moved() -> None:
        raise library._Moved("it changed")

    with pytest.raises(OSError, match="is away"):
        library._again_while_moved(item, root, moved)
    assert (root / "source").is_dir()


# ---------------------------------------------------------------- deletions

def test_a_deletion_asks_for_the_mark_right_before(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "staging").mkdir()
    (tmp_path / "staging" / "a").write_text("a")
    monkeypatch.setattr(storage, "current",
                        storage.Storage(STORAGE_ID, "media", PLATFORM, str(tmp_path)))
    for make in (lambda: None, lambda: mark(tmp_path, platform="another")):
        make()
        assert not pk._remove(tmp_path / "staging")
        assert not pk._remove(tmp_path / "staging" / "a")
        with pytest.raises(OSError, match="is away"):
            pk._rmtree(tmp_path / "staging")
        assert (tmp_path / "staging" / "a").is_file()
    mark(tmp_path)
    assert pk._remove(tmp_path / "staging")


# ---------------------------------------------------------------- the record

def test_a_folder_off_its_storage_is_refused(title: Title, said: list) -> None:
    title.name_storage(root=str(title.root / "movies"))
    title.run()
    assert said == [("failed", None)] and "is not on its storage" in title.catalog.errors[0]
    assert title.builders() == []


def test_the_package_stores_inbox_on_another_storage_is_never_asked(
        tmp_path: Path) -> None:
    on = storage.Storage(STORAGE_ID, "archive", PLATFORM, str(tmp_path / "archive"))
    record = str(tmp_path / "archive" / ".work" / "inbox" / ITEM)
    elsewhere = tmp_path / "katalog" / "packages" / "_inbox" / ITEM
    assert worker._legacy_inbox(on, record, elsewhere) == Path(record)
    assert worker._legacy_inbox(None, record, elsewhere) == elsewhere


# ---------------------------------------------------------------- extras

@pytest.mark.parametrize("how", ["there", "missing", "goes", "503"])
def test_an_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
                  served: ThreadingHTTPServer, said: list, how: str) -> None:
    t = Title(tmp_path, monkeypatch, binaries, served, kind="extra-v2")
    if how == "503":
        t.catalog.always["record"] = httpx.Response(
            503, json={"error": "it waits for its storage: no-room", "reason": "no-room"})
        t.run()
        assert said == [] and t.rig.broker.committed == 1 and t.builders() == []
        assert t.rig.broker.stop.waited == []
        return
    if how == "missing":
        (t.root / storage.MARK).unlink()
    elif how == "goes":
        def goes(_out: Path) -> None:
            (t.root / storage.MARK).unlink()
            time.sleep(600)

        t.during.append(goes)
    t.run()
    assert t.rig.broker.committed == 1 and t.catalog.errors == []
    if how == "there":
        assert said[-1][0] == "done" and t.catalog.state == "ready"
        assert t.builders() != [os.getpid()]
    else:
        assert said == [("pending", AWAY)] and t.catalog.posts == 0


def test_an_extra_without_room_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     binaries: Binaries, served: ThreadingHTTPServer,
                                     said: list) -> None:
    t = Title(tmp_path, monkeypatch, binaries, served, kind="extra-v2")
    figures(monkeypatch, t.root, 0)

    def full(out: Path) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(out / "x"))

    t.during.append(full)
    t.run()
    assert said == [("pending", NO_ROOM)] and EXTRA in " ".join(t.calls)
    assert not (t.share.work / "staging" / f"extra-{EXTRA}").exists()


def test_a_takein_on_a_storage_that_is_not_there(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
        served: ThreadingHTTPServer, said: list) -> None:
    t = Title(tmp_path, monkeypatch, binaries, served, kind="takein-v2")
    (t.root / storage.MARK).unlink()
    before = t.made()
    t.run()
    assert said == [("pending", AWAY)] and t.made() == before and t.rig.broker.committed == 1
    mark(t.root)
    said.clear()
    t.rig.broker.committed = 0
    t.run()
    assert said[-1][0] == "done" and t.share.version_dir.is_dir()


# ---------------------------------------------------------------- the sweep

def _dead_run(work: Path) -> Path:
    staging = work / "staging" / VERSION
    staging.mkdir(parents=True)
    (staging / pk.SENTINEL).write_text("{}")
    os.utime(staging / pk.SENTINEL, (0, 0))
    return staging


def _storages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> dict[str, Path]:
    """The first storage and further volumes, each with a dead run's folder
    and its mark."""
    roots = {"media": tmp_path / "katalog",
             **{name: tmp_path / "volumes" / name for name in names}}
    monkeypatch.setattr(storage, "VOLUMES", tmp_path / "volumes")
    monkeypatch.setattr(pk, "PACKAGES_ROOT", roots["media"] / "packages")
    for name, root in roots.items():
        _dead_run(root / ".work")
        mark(root, storage_id=f"id-{name}", name=name)
    return roots


def swept(root: Path) -> bool:
    return not (root / ".work" / "staging" / VERSION).exists()


def test_each_connected_storage_is_swept_by_itself(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _storages(tmp_path, monkeypatch, "gone", "hangs", "other", "there")
    (roots["gone"] / storage.MARK).unlink()
    fifo = hang(roots["hangs"])
    mark(roots["other"], platform="another", name="other")
    began = time.monotonic()
    main._sweep(600.0, str(roots["media"] / ".work"))
    assert time.monotonic() - began < 20
    assert {name: swept(root) for name, root in roots.items()} == {
        "media": True, "there": True, "gone": False, "hangs": False, "other": False}
    release(fifo)


def test_a_storage_that_goes_under_its_sweep_ends_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _storages(tmp_path, monkeypatch, "there")
    real = main._sweep_folders

    def goes(grace: float, work: str, of: storage.Storage | None = None) -> None:
        if of is not None and of.name == "there":
            (Path(of.root) / storage.MARK).unlink()
            time.sleep(600)
        real(grace, work, of)

    monkeypatch.setattr(main, "_sweep_folders", goes)
    began = time.monotonic()
    main._sweep(600.0, str(roots["media"] / ".work"))
    assert time.monotonic() - began < 20
    assert swept(roots["media"]) and not swept(roots["there"])
    assert apart._lingering.get("id-there", []) == []


def test_without_the_first_storage_no_other_is_touched(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _storages(tmp_path, monkeypatch, "there")
    (roots["media"] / storage.MARK).unlink()
    main._sweep(600.0, str(roots["media"] / ".work"))
    assert not swept(roots["media"]) and not swept(roots["there"])


def test_further_volumes_that_are_no_storages_change_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _storages(tmp_path, monkeypatch, "films")
    for root in roots.values():
        (root / storage.MARK).unlink()
    monkeypatch.setattr(apart, "sweep", lambda *_args: pytest.fail("a sweep apart"))
    main._sweep(600.0, str(roots["media"] / ".work"))
    assert swept(roots["media"]) and not swept(roots["films"])
