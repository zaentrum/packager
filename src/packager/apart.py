"""A run on a storage of several, in a process of its own.

A thread that waits for a share whose server is off can't be ended, and what
it waits to do is still done when the server is back, on top of whatever was
done since. A process can be ended. So everything a message does with files
of such a storage runs in one, in a group of its own with the tools it
starts, and the loop that started it watches the storage's mark:

  * the mark not there, or not answering, for GRACE_SECONDS: the group is
    killed, and the step waits for the storage. A tool that is merely slow
    says nothing of the storage: only the mark does.
  * a process that does not end stays on the books (lingering): no title of
    its storage is begun while it does.

The process runs the loop's own handling of the message (worker.Messages),
one try for each poll that hands the message out: whatever it is owed stays
there between two tries, and the loop pauses and polls as it always has."""

from __future__ import annotations

import multiprocessing
import os
import shutil
import signal
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Any

import structlog

from . import storage
from .machine import NotReady

log = structlog.get_logger(__name__)

# How a run's process starts: from a server with no threads of its own.
START_METHOD = "forkserver"
# How long a storage that goes away under a run is waited for.
GRACE_SECONDS = 120.0
# How often its mark is read while a run works.
PROBE_SECONDS = 5.0
# How long a killed process is given to end.
KILL_SECONDS = 10.0


class Again(Exception):
    """The run's process has not finished its message: it is handed out again
    after the usual pause."""


@dataclass(frozen=True)
class Job:
    """What a run's process is started with. `kind`: "item", "extra" or
    "sweep"."""
    kind: str
    storage: storage.Storage
    client: dict[str, Any] | None = None
    id: str = ""
    retry: bool = False
    takein: bool = False
    envelope: dict[str, Any] | None = None
    options: Any = None
    # A sweep's grace period and the work tree it clears.
    sweep: tuple[float, str] | None = None


# ---------------------------------------------------------------- the process

class _Stub:
    """The consumer and the message a run's own Messages sees: the loop's are
    the other process's."""

    def __init__(self) -> None:
        self.committed = False

    def commit(self, message: object = None) -> None:
        self.committed = True

    def seek(self, _to: object) -> None:
        pass

    def topic(self) -> str:
        return "apart"

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return 0

    def value(self) -> bytes:
        return b""


class _NoWait(threading.Event):
    def wait(self, timeout: float | None = None) -> bool:
        return self.is_set()


def _child(pipe: Any, job: Job, tmp: str) -> None:
    os.setsid()                     # its tools end with it
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, signal.SIG_DFL)
    os.environ["TMPDIR"] = tempfile.tempdir = tmp
    storage.current = job.storage
    if START_METHOD != "fork":
        from .main import _configure_logging

        _configure_logging()
    if job.kind == "sweep":
        _sweep_here(pipe, job)
        return

    from . import extras, worker
    from .katalog import KatalogClient

    assert job.client is not None
    client = KatalogClient(**job.client)
    stub = _Stub()
    if job.kind == "extra":
        messages = worker.Messages(stub, _NoWait(), "packager.extra")
        work = partial(extras._handle_extra, job.id, job.envelope or {}, client, job.options)

        def failed(reason: str, *, reason_code: str) -> None:
            client.upsert_extra_step(job.id, "failed", error=reason, reason_code=reason_code)

        alive = partial(extras._extra_alive, job.id, client)
        ids = {"extra_id": job.id}
    else:
        step = worker.TAKEIN_STEP if job.takein else worker.PACKAGE_STEP
        messages = worker.Messages(stub, _NoWait(), "packager")
        work = partial(worker._handle_message, job.id, client, job.options, retry=job.retry,
                       takein=job.takein)
        failed = partial(worker._fail_item, job.id, client, step)
        alive = partial(worker._item_alive, job.id, client, step)
        ids = {"item_id": job.id}
    while not stub.committed and pipe.recv() == "go":
        storage.try_begins()
        messages.handle(stub, work, failed, alive, **ids)
        pipe.send("commit" if stub.committed else "again")


def _sweep_here(pipe: Any, job: Job) -> None:
    """The start's clean-up of one storage."""
    from .main import _sweep_folders

    assert job.sweep is not None
    if pipe.recv() != "go":
        return
    grace_seconds, work_root = job.sweep
    _sweep_folders(grace_seconds, work_root, job.storage)
    pipe.send("commit")


# ---------------------------------------------------------------- its watcher

def _group_left(pid: int) -> bool:
    """Whether a process of the group `pid` led is still there. Orphans of it
    that are this process's to reap (the packager as a container's first) are
    reaped."""
    with suppress(ChildProcessError):
        while os.waitpid(-pid, os.WNOHANG)[0]:
            pass
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:       # macOS: only what has ended is left
        return False
    return True


class Run:
    """One run's process, and what its watcher knows of its storage."""

    def __init__(self, job: Job) -> None:
        self.job = job
        self._tmp = tempfile.mkdtemp(prefix="packager-run-")
        context = multiprocessing.get_context(START_METHOD)
        self._pipe, theirs = context.Pipe()
        self._process = context.Process(target=_child, args=(theirs, job, self._tmp), daemon=True)
        self._process.start()
        theirs.close()
        # Since when the storage has not been there, and when it last answered.
        self._gone: float | None = None
        self._answered = storage.answered(job.storage)
        # When the try in hand began: between two tries nobody asks.
        self._from = 0.0
        self._ended = False

    def _look(self) -> None:
        """Whether the storage is there. One that answers, however late, is: a
        busy one is slow. Its absence counts from its last right answer."""
        began = time.monotonic()
        why = storage.fault(self.job.storage)
        before, self._answered = self._answered, storage.answered(self.job.storage)
        if why is None or (why == storage.NO_ANSWER and self._answered != before):
            self._gone = None
        elif self._gone is None:
            self._gone = max(self._answered or began, self._from)
            log.warning("packager.storage.not_there", storage=self.job.storage.name, why=why)
        if why not in (None, storage.NO_ANSWER):
            with suppress(OSError), open(os.path.join(self._tmp, storage.AWAY_NOTE), "w"):
                pass                    # for the run, which may not have met it

    def _given_up(self) -> bool:
        return self._gone is not None and time.monotonic() - self._gone >= GRACE_SECONDS

    def step(self) -> str:
        """One try of the run's message: "commit" (done with it), "again",
        "away" (the run is ended, its storage gone too long) or "died" (it
        ended by itself). Waits for a storage that is not there before it
        lets the run go on."""
        self._from = time.monotonic()
        self._look()
        while self._gone is not None:
            if self._given_up():
                self.end()
                return "away"
            time.sleep(PROBE_SECONDS)
            self._look()
        try:
            self._pipe.send("go")
            while True:
                if self._pipe.poll(PROBE_SECONDS):
                    said = self._pipe.recv()
                    if said == "commit":
                        self._process.join(KILL_SECONDS)
                        self.end()
                    return said
                self._look()
                if self._given_up():
                    log.error("packager.storage.run_ended", storage=self.job.storage.name,
                              id=self.job.id, kind=self.job.kind)
                    self.end()
                    return "away"
        except (EOFError, OSError):
            self.end()
            return "died"

    def left(self) -> bool:
        """Whether something of the run is still there; what was not is
        cleared away."""
        if self._process.is_alive() or _group_left(self._process.pid or 0):
            return True
        shutil.rmtree(self._tmp, ignore_errors=True)      # this machine's, no storage
        return False

    def end(self) -> None:
        """Kill what is there of the run. What does not end is kept on the
        books of its storage."""
        if self._ended:
            return
        self._ended = True
        if pid := self._process.pid:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
        if self._process.is_alive():      # it may not lead its group yet
            self._process.kill()
        deadline = time.monotonic() + KILL_SECONDS
        self._process.join(KILL_SECONDS)
        while self.left():
            if time.monotonic() >= deadline:
                with _lingering_lock:
                    _lingering.setdefault(self.job.storage.id, []).append(self)
                log.error("packager.storage.run_left", storage=self.job.storage.name,
                          id=self.job.id)
                return
            time.sleep(0.05)


_lingering: dict[str, list[Run]] = {}
_lingering_lock = threading.Lock()


def lingering(of: storage.Storage) -> bool:
    """Whether a run that was killed on the storage is still there."""
    with _lingering_lock:
        left = [run for run in _lingering.get(of.id, []) if run.left()]
        _lingering[of.id] = left
        return bool(left)


def before(of: storage.Storage) -> str | None:
    """Why no run of the storage is begun now; None where one may."""
    if lingering(of):
        return "a run that was ended is still there"
    return storage.fault(of)


class Runs:
    """The run of the message a consumer loop has in hand: one at a time."""

    def __init__(self) -> None:
        self.place: object = None          # the message's, as Messages knows it
        self._run: tuple[object, Run] | None = None

    def ended(self, place: object) -> None:
        """The message is done with: what runs for it ends."""
        if self._run is not None and self._run[0] == place:
            self.close()

    def close(self) -> None:
        if self._run is not None:
            self._run[1].end()
            self._run = None

    def work(self, job: Job, waits: Callable[[], object] | None) -> None:
        """Have the message's run try it. `waits` says on the step that it
        waits for its storage; None where there is no step to say it on.
        Returns once the message is done with; raises Again where it is not,
        NotReady where the run's process ended without a word."""
        if self._run is not None and self._run[0] != self.place:
            self.close()
        if self._run is None:
            if (why := before(job.storage)) is not None:
                log.warning("packager.storage.away", storage=job.storage.name, why=why, id=job.id)
                if waits is not None:
                    waits()
                return
            self._run = (self.place, Run(job))
        said = self._run[1].step()
        if said == "again":
            raise Again
        self._run = None
        if said == "away" and waits is not None:
            waits()
        elif said == "died":
            raise NotReady("the run's process ended without a word", moment=True)


def sweep(of: storage.Storage, grace_seconds: float, work_root: str) -> None:
    """The start's clean-up of one storage, in a process of its own: what it
    began to delete is never carried out after a run of that title."""
    if (why := before(of)) is not None:
        log.warning("packager.sweep.storage_away", storage=of.name, why=why)
        return
    run = Run(Job("sweep", of, sweep=(grace_seconds, work_root)))
    if run.step() != "commit":
        log.error("packager.sweep.ended", storage=of.name)
    run.end()
