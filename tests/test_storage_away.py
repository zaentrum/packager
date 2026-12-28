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
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from test_catalog_away import TOPIC, Rig
from test_library_flow import EXTRA, ITEM, VERSION, Binaries, Share

from packager import apart, extras, library, main, storage, worker
from packager import packager as pk
from packager.katalog import KatalogClient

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
    """Let a read that waits for the FIFO come back."""
    with suppress(OSError):
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))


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
    fifo = hang(title.root)
    reads = threading.active_count()
    for _ in range(3):
        title.rig.broker.committed = 0
        title.run()
    assert said == [("pending", AWAY)] * 3
    assert threading.active_count() <= reads + 1        # one thread waits, not three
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


# ---------------------------------------------------------------- no room

@pytest.mark.parametrize("what", ["ENOSPC", "EDQUOT", "a tool's words"])
def test_a_write_without_room_waits_and_leaves_nothing(title: Title, said: list,
                                                       what: str) -> None:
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


def test_a_full_temporary_folder_is_no_full_storage(title: Title, said: list) -> None:
    def full(_out: Path) -> None:
        import tempfile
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

    title.during.append(lambda _out: monkeypatch.setattr(os, "fsync", full))
    title.run()
    assert said == [("pending", NO_ROOM)]
    assert not title.share.version_dir.exists() and not title.share.source_dir.exists()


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
