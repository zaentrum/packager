"""Kafka event-consumer worker loop.

The packager is the TERMINAL stage of the catalog pipeline. It CONSUMES
`stube.catalog.item.transcoded` (group `packager-workers`), packages the
item the transcoder just finished, and produces NOTHING downstream.

Lifecycle contract (mirrors the analyzer + transcoder consumers):
  * Block on `consumer.poll`; exit cleanly on SIGTERM / SIGINT (the
    `stop` event set by main's signal handler).
  * Per message: parse envelope → itemId → get_item detail →
    idempotency guard on the `package` step (finished: done,
    not_applicable or skipped — nothing to do, also for a retry the
    catalog sent before the step finished) → a handover whose transcode
    is not finished is stale (sent before a re-encode reset the step; the
    run now waiting sends its own) and only acked → run the EXISTING packaging
    body (unchanged) with all its katalog HTTP writes → commit the
    offset. The offset is committed ONLY after the item is fully
    processed (or definitively failed), so a crash mid-work reprocesses
    the message; that reprocess is safe because the katalog
    (item_id, step) unique index + the step-status guard make packaging
    idempotent.
  * The end of a run is in this order, each only once the one before it
    is there: the package in its place → the catalog has recorded it →
    the step → the handoff deleted → the message committed (Result).
  * A catalog that cannot answer a read (katalog.Unavailable), or has not
    taken what became of an item (katalog.Unrecorded), leaves the message
    uncommitted: it is taken up again until the catalog answers, and only
    what is still owed is sent (Messages). A failure is recorded on the
    step of the job, never on another.
  * A record that names its files by their volumes (mounts.py) has nothing of
    the title touched where a name can't be used here (_unplaced).
  * A record that says its subtitle files were withheld runs nothing: its
    message waits as for a record that can't be had (_told), and no step is
    written meanwhile.
  * A malformed / unknown-item message is committed and skipped so a
    poison message can't wedge the partition.
  * A run asks the catalog again right before it puts what it built in place
    (removed_meanwhile): a title removed meanwhile gets nothing.

Per-item work is fully serial inside one worker — packaging is
CPU-bound and disk-bound. To scale, add Deployment replicas; the Kafka
consumer group rebalances partitions across them.

Source-file selection: when katalog-transcoder ran ahead of us it
leaves a handoff under `{PACKAGES_ROOT}/_inbox/{itemId}/` —
`renditions.json` listing N video rungs (prepared.mkv / v1.mkv / ... or
the original for a stream-copied rung), or just `prepared.mkv` from an
older transcoder. `packager.renditions.resolve_inputs` reads it. When no
handoff exists (the transcoder marked the source not_applicable because
it was already HEVC) we fall through to the original source path — never
while the transcode step says done: its handoff is gone, and a package of
the original would replace one of the renditions encoded for it.

Library v2: a worker record with a `library` block is packaged into the
title's record in the library tree instead (library.package_version):
from the record's inboxDir, else from a handoff left in
`{PACKAGES_ROOT}/_inbox/{itemId}/` before the layout switched — never
from the original while the transcode step says done and its handoff is
gone. Its packaging-complete takes the v2 payload, and the step is done
only once the catalog has taken it.

Takein jobs (library v2): the catalog sends them on the same topic, the
envelope's `step` "takein", for a title whose original goes into its
version folder with no package (library.take_in). Their guard is the
`takein` step's, as the package step's is a package job's; a takein has
no transcode, so no handover of one is stale. A package job whose record's
mode is takein, or a takein job whose record's mode is another, is only
acked: the catalog sends the job its record names.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Protocol

import httpx
import structlog

from . import apart, library, mounts, names, reasons
from . import storage as storages
from .events import (
    build_consumer,
    is_retry,
    is_takein,
    parse_envelope,
    parse_item_id,
    rewind,
)
from .katalog import (
    ADD,
    TAKEIN,
    ClaimedItem,
    Handover,
    KatalogClient,
    Refused,
    Unavailable,
    Unrecorded,
    spelling,
)
from .machine import NotReady, check, checked, out_of_memory
from .packager import PACKAGES_ROOT, PackageOptions, StereoLoudness, package_item, probe_source
from .renditions import (
    MADE_FROM_KEYS,
    REENCODE,
    ContractError,
    PackageInputs,
    resolve_inputs,
)

log = structlog.get_logger(__name__)

# The owning step for this worker. If it's already finished on a
# redelivered event we skip the (expensive) packaging work.
PACKAGE_STEP = "package"
# A takein job's step (library v2): the original into its version folder,
# no package.
TAKEIN_STEP = "takein"
# The transcoder's step: done means it left a handoff.
TRANSCODE_STEP = "transcode"

# The package step's statuses that need no run: `done` (packaged), and
# `not_applicable` / `skipped` (final by the catalog's word). The catalog
# retries none of them.
FINISHED_STATUSES = frozenset({"done", "not_applicable", "skipped"})

# How long a single consumer.poll() blocks before returning None. Short
# enough that the stop event is honoured promptly on SIGTERM.
_POLL_TIMEOUT_SECONDS = 1.0

# How long a message waits before it is taken up again: the catalog cannot
# say anything about its work (katalog.Unavailable), or has not taken what
# became of it (katalog.Unrecorded). A stop ends the wait.
CATALOG_PAUSE_SECONDS = 30.0

# How long one message is waited on, in all, for the answers that may be its
# one title's fault (`limited`: a plain 500, to a read or to a result, or an
# answer that cannot be read). After that the title fails, and the next
# message goes on once the catalog has recorded that. An outage is waited out.
CATALOG_ERROR_SECONDS = 300.0

# How often a message is taken up again whose run met its share gone for a
# moment (NotReady.moment). The next such run fails its title: a whole run
# may take hours, and something else than a share may be at work.
MOMENTS = 3

# How often a message is taken up again whose run met a read that ran out of
# its time (NotReady.slow): such a run is hours. The next one fails its title.
SLOW_READS = 2

# How often a message that waits for the machine reports that its run goes on.
# The catalog takes a run silent for two hours for dead and sends its event
# again, maybe to another worker: two would build one title in one folder.
REPORT_SECONDS = 600.0
# And after how long without such a report it may have, or soon will: well
# below those two hours.
SILENT_SECONDS = 3600.0
# What the catalog says of an item's step, and of an extra, whose run goes on.
RUNS = frozenset({"in_progress", "packaging"})

clock = time.monotonic


_INBOX_ROOT = PACKAGES_ROOT / "_inbox"


class Result:
    """What is left to do once a package is in its place, in this order,
    each only once the one before it is recorded: `hand_over` (the catalog
    records the package), `done` (the step), `finish` (what the run no
    longer needs is deleted). Called again after a wait, by the loop, it goes
    on where it stopped. The other ends delete nothing:
      * `refused`: the catalog refuses the package for good;
      * `overtaken`: the title was encoded again since the run began. The
        step is the new run's by now, and so is the inbox;
      * the catalog refuses the step, or has nothing to record it on (`done`
        answers False)."""

    def __init__(
        self, *, hand_over: Callable[[], Handover], refused: Callable[[Handover], object],
        done: Callable[[], bool], finish: Callable[[Handover], object],
        overtaken: Callable[[], bool] = lambda: False,
    ) -> None:
        self._hand_over = hand_over
        self._refused = refused
        self._done = done
        self._finish = finish
        self._overtaken = overtaken
        self._handed: Handover | None = None

    def __call__(self) -> None:
        try:
            if self._handed is None:
                self._handed = self._hand_over()
            if self._overtaken():
                return
            if not self._handed.taken:
                self._refused(self._handed)
                return
            if not self._done():
                return
        except Unrecorded as e:
            if e.failure:
                raise
            raise Unrecorded(e.reason, self, failure=False, limited=e.limited) from e
        except NotReady as e:     # what is left can't be done yet
            e.then = self
            raise
        self._finish(self._handed)


@dataclass
class _Wait:
    """A message that waits for the machine: what for, what the catalog said
    of its step (None: not asked yet), and when it last did (at first, when
    the wait began)."""
    error: NotReady
    heard: float
    word: str | None = None
    unseen: bool = False    # a look at what it waits for raised, and that was said


class Failed(Protocol):
    """Records on a job's own step that it could not be done, why, and the
    reason's code."""

    def __call__(self, reason: str, *, reason_code: str) -> object: ...


def _given_up_code(error: Unavailable | Unrecorded) -> str:
    """The reason code of a message that was waited on for too long, or met its
    wait too often: a read out of its time is timed-out."""
    slow = isinstance(error, NotReady) and error.slow
    return reasons.TIMED_OUT if slow else reasons.OTHER


class Messages:
    """What a consumer loop does with each message, and what it keeps of
    those it takes up again. `event` begins the names it logs by."""

    def __init__(self, consumer: Any, stop: threading.Event, event: str) -> None:
        self._consumer = consumer
        self._stop = stop
        self._event = event
        # What a message is still owed once its work is over: what became of
        # the title, while the catalog has not taken it. By partition, offset
        # and value, what sends it again. The value, because a broker that
        # lost its log gives the offset to another one.
        self._owed: dict[tuple[int, int, bytes], Callable[[], object]] = {}
        # And how long a message has been waited on for a catalog's 500.
        self._errored: dict[tuple[int, int, bytes], float] = {}
        # And what the machine must be able to do before it is tried again.
        self._not_ready: dict[tuple[int, int, bytes], _Wait] = {}
        # And which filled the disk already, and how often one met its share
        # gone for a moment, and a read that ran out of its time.
        self._filled: set[tuple[int, int, bytes]] = set()
        self._moments: dict[tuple[int, int, bytes], int] = {}
        self._slow: dict[tuple[int, int, bytes], int] = {}
        # The process of a message's run, for a title on a storage of several.
        self.runs = apart.Runs()

    def handle(self, msg: Any, work: Callable[[], object], failed: Failed,
               alive: Callable[[bool], tuple[str, bool]] = lambda _first: ("", True),
               **ids: str) -> None:
        """_try, and the two ends a title on a storage of several has besides:
        the catalog says it waits for its storage (the message is done with,
        and sent again), or its run's own process has not finished (it is
        handed out again)."""
        place = (msg.partition(), msg.offset(), msg.value())
        self.runs.place = place
        try:
            self._try(place, msg, work, failed, alive, ids)
        except storages.Waits as e:
            log.warning(f"{self._event}.storage.waits", **ids, reason=e.reason)
            self._end(place, msg)
        except apart.Again:
            self._again(msg)

    def _try(self, place: tuple[int, int, bytes], msg: Any, work: Callable[[], object],
             failed: Failed, alive: Callable[[bool], tuple[str, bool]],
             ids: dict[str, str]) -> None:
        """Do the message's `work`, or send what it is still owed, and commit
        it once the catalog has what became of it. Until then it stays
        uncommitted and the next poll hands it out again, after a pause: the
        consumer keeps polling, and stays in its group. `failed` records on
        the job's own step that it could not be done, and why. `alive` says
        what the catalog has of that step, reporting it again where it says
        that it runs, and whether the catalog took that; told True until it
        has answered once in this wait (reported)."""
        if (waits_for := self._not_ready.get(place)) is not None:
            if (over := self._over(place, waits_for, alive)) is not None:
                # No failure either: it would be written over another run's.
                log.warning(f"{self._event}.wait_over", **ids, reason=over)
                self._end(place, msg)
                return
            try:
                why = waits_for.error.still()
            except Exception as e:    # not known: the wait goes on, the loop with it
                if not waits_for.unseen:
                    waits_for.unseen = True
                    log.exception(f"{self._event}.look_failed", **ids,
                                  error=mounts.as_names(str(e))[:300])
                self._again(msg)
                return
            if why is not None:
                log.error(f"{self._event}.not_ready", **ids, reason=why)
                self._again(msg)
                return
            del self._not_ready[place]
        try:
            try:
                self._do(self._owed.get(place, work))
            except (Unavailable, Unrecorded) as e:
                if not self._waited_out(place, e) and not self._too_often(place, e):
                    raise
                if isinstance(e, Unrecorded) and e.failure:
                    # The failure itself is not taken. The catalog retries a
                    # step that runs and says nothing more, so the title is
                    # not lost once it has taken that much. Where it takes no
                    # word at all, nothing may find the title again (a first
                    # event's step that never ran): the message is kept.
                    if not e.left_running():
                        raise
                    log.error(f"{self._event}.catalog.failure_unrecorded", **ids,
                              reason=e.reason, error=e.error, partition=place[0], offset=place[1])
                else:
                    # A read or a result failed for good. Nothing is deleted
                    # for it; only the failure is still owed.
                    whose = "packager" if isinstance(e, NotReady) else "catalog"
                    log.error(f"{self._event}.{whose}.given_up", **ids, reason=e.reason)
                    self._fail(place, failed, f"{whose}: {e.reason}", ids,
                               reason_code=_given_up_code(e))
            except Refused as e:
                log.error(f"{self._event}.catalog.refused", **ids, reason=e.reason)
                self._fail(place, failed, f"catalog: {e.reason}", ids, reason_code=reasons.OTHER)
            except (storages.Waits, apart.Again):
                raise
            except Exception as e:
                # The packaging body reports its own errors on the step;
                # anything that escapes is a bug. Fail it + commit, to avoid
                # a poison loop (reprocessing wouldn't help).
                log.exception(f"{self._event}.process_unexpected", **ids,
                              error=mounts.as_names(str(e))[:300])
                self._fail(place, failed, f"worker bug: {e}", ids, reason_code=reasons.OTHER)
        except NotReady as e:
            # No title could be packaged now. The work waits, and is not even
            # tried, until the machine can do it.
            log.error(f"{self._event}.not_ready", **ids, reason=e.reason)
            self._not_ready[place] = _Wait(e, clock())
            if e.then is not None:
                self._owed[place] = e.then
            self._again(msg)
            return
        except Unavailable as e:
            log.error(f"{self._event}.catalog.unavailable", **ids, reason=e.reason)
            self._again(msg)
            return
        except Unrecorded as e:
            log.error(f"{self._event}.catalog.unrecorded", **ids, reason=e.reason)
            self._owed[place] = e.again
            self._again(msg)
            return
        self._end(place, msg)

    def _end(self, place: tuple[int, int, bytes], msg: Any) -> None:
        self._owed.pop(place, None)
        self._errored.pop(place, None)
        self._not_ready.pop(place, None)
        self._filled.discard(place)
        self._moments.pop(place, None)
        self._slow.pop(place, None)
        self.runs.ended(place)
        self._consumer.commit(message=msg)

    def _over(self, place: tuple[int, int, bytes], wait: _Wait,
              alive: Callable[[bool], tuple[str, bool]]) -> str | None:
        """Why the work of a message that waits for the machine is no longer
        this run's, None while it is. Asked after the first pause and every
        REPORT_SECONDS from then on, always before the machine is, so that no
        work is taken up again after a longer silence. A report that can't be
        made is made again after the next pause. After SILENT_SECONDS without
        one a step the catalog has as running is given up: it retries that
        once it is silent. One it may not have as running waits on: a first
        event's step is retried only once it runs."""
        if place in self._owed and wait.error.then is None:
            return None                      # only its failure is left to send
        now = clock()
        silent = now - wait.heard
        if wait.word is not None and silent < REPORT_SECONDS:
            return None
        try:
            word, taken = alive(wait.word is None)
        except Refused as e:                 # an answer: there is no such step
            return f"no step: {e.reason}" if wait.word in RUNS else None
        except Unavailable:
            word, taken = wait.word or "", False
        if not taken:
            return "no report taken" if word in RUNS and silent >= SILENT_SECONDS else None
        if wait.word is not None and word != wait.word:
            return f"the step is {word}"
        if word in RUNS and silent >= SILENT_SECONDS:
            return "silent for too long"
        wait.word, wait.heard = word, now
        return None

    def _too_often(self, place: tuple[int, int, bytes], error: Unavailable | Unrecorded) -> bool:
        """Whether the message's run has filled the disk a second time, met
        its share gone for a moment more than MOMENTS times, or a read out of
        its time more than SLOW_READS times."""
        if not isinstance(error, NotReady):
            return False
        if error.slow:
            self._slow[place] = self._slow.get(place, 0) + 1
            return self._slow[place] > SLOW_READS
        if error.moment:
            self._moments[place] = self._moments.get(place, 0) + 1
            return self._moments[place] > MOMENTS
        if not error.full:
            return False
        again = place in self._filled
        self._filled.add(place)
        return again

    @staticmethod
    def _do(work: Callable[[], object]) -> None:
        try:
            work()
        except (Unavailable, Unrecorded, Refused):
            raise
        except Exception as e:
            if out_of_memory(e):
                raise NotReady("no memory", limited=True) from e
            raise

    def _fail(self, place: tuple[int, int, bytes], failed: Failed, reason: str,
              ids: dict[str, str], *, reason_code: str) -> None:
        # Owed from here on, whatever comes of sending it, with a wait of its
        # own for a catalog's 500.
        reason = mounts.as_names(reason)      # before it is cut: names, then the length
        self._owed[place] = lambda: failed(reason[:500], reason_code=reason_code)
        self._errored.pop(place, None)
        try:
            self._owed[place]()
        except (ValueError, TypeError, httpx.InvalidURL) as e:
            # An id no call can name, so no title's: sending it again meets
            # the same, and the next message would never be reached.
            log.exception(f"{self._event}.failure_unsendable", **ids,
                          reason=mounts.as_names(str(e))[:300],
                          error=reason[:500], partition=place[0], offset=place[1])
        except (Unavailable, Unrecorded, storages.Waits):
            raise
        except Exception as e:
            # Anything else says nothing about this title, and would lose the
            # next ones too: the failure stays owed.
            log.exception(f"{self._event}.failure_unsent", **ids,
                          error=mounts.as_names(str(e))[:300])
            raise NotReady(type(e).__name__) from e

    def _again(self, msg: Any) -> None:
        rewind(self._consumer, msg)
        self._stop.wait(CATALOG_PAUSE_SECONDS)

    def _waited_out(self, place: tuple[int, int, bytes],
                    error: Unavailable | Unrecorded) -> bool:
        """Whether the message at `place` has been waited on for long enough
        to fail its title. Where it has not, the wait that follows is
        counted (seconds by message)."""
        if not error.limited:
            return False
        waited = self._errored.get(place, 0.0)
        if waited >= CATALOG_ERROR_SECONDS:
            return True
        self._errored[place] = waited + CATALOG_PAUSE_SECONDS
        return False


# What the catalog keeps of a title's source, in the names of the
# transcoder's renditions.json source block (packaging-complete reads
# them, as it reads the v1 manifest's names).
SOURCE_KEYS = ("codec", "width", "height", "durationMs", "bitRate")


def _source_block(inputs: PackageInputs | None, original: str) -> dict[str, Any]:
    """The source block of the packaging-complete call: renditions.json's
    `source` (the transcoder's probe of the original), completed by a
    probe of the original for whatever it doesn't say — all of it when
    there is no handoff (a source that needed no encode, a takein: no
    inputs), the duration and bit rate when the transcoder predates them.
    The package's own probe can't stand in: for an encoded v0 it reads the
    encode. Only the catalog gets this; the on-disk manifest (v2) keeps no
    source block."""
    raw = inputs.contract.get("source") if inputs is not None else None
    # null is unknown, and so is a 0 / "" for one of the five (a size the
    # transcoder's probe didn't get); other keys (hdr: false) pass as they are,
    # but those that name the file the handoff was made from, which are the
    # packager's to check (renditions.MADE_FROM_KEYS).
    block = {k: v for k, v in raw.items()
             if v is not None and (v or k not in SOURCE_KEYS) and k not in MADE_FROM_KEYS
             } if isinstance(raw, dict) else {}
    if any(k not in block for k in SOURCE_KEYS) and os.path.exists(original):
        for key, value in probe_source(Path(original)).items():
            block.setdefault(key, value)
    return block


def _parse_settings(raw: dict[str, str]) -> tuple[list[str], bool]:
    """Extract the packager-visible bits from the settings map. Bad
    values fall back to safe defaults — a malformed setting must never
    take down the worker, since the operator may be mid-edit when we
    claim the next item."""
    csv = raw.get("packager.language_whitelist", "")
    whitelist = [
        t.strip().lower() for t in csv.split(",")
        if t.strip()
    ]
    fallback_raw = raw.get("packager.keep_original_if_single", "true").strip().lower()
    keep_original = fallback_raw in ("true", "1", "yes")
    return whitelist, keep_original


# The packager.stereo_loudness setting's range: a target outside it is a
# typo, not a mix (-23 is the broadcast loudness, -16 a loud stream).
STEREO_LOUDNESS_RANGE = (-35.0, -10.0)


def _with_settings(options: PackageOptions | None, raw: dict[str, str]) -> PackageOptions:
    """The options a run packages with, by the settings: the integrated
    loudness a quiet stereo rendition is lifted to (packager.stereo_loudness,
    LUFS, e.g. "-20"; "off" lifts none). Unset, blank or not a number in
    STEREO_LOUDNESS_RANGE: the options' own (STEREO_LOUDNESS by default)."""
    options = options or PackageOptions()
    value = raw.get("packager.stereo_loudness", "").strip().lower()
    if not value:
        return options
    if value in ("off", "none", "false"):
        return replace(options, stereo_loudness=None)
    try:
        target = float(value.removesuffix("lufs").strip())
    except ValueError:
        target = math.nan
    low, high = STEREO_LOUDNESS_RANGE
    if not low <= target <= high:
        log.warning("packager.settings.stereo_loudness_ignored", value=value)
        return options
    return replace(options, stereo_loudness=target)


def _missing_details(missing: list[str] | None) -> str:
    """Which listed renditions the package lacks, for a done step's details;
    nothing where it lacks none, or nothing says."""
    return f" missing={','.join(missing)}" if missing else ""


def _lacks_details(lacks: dict[str, list[str]] | None) -> str:
    """What else the package lacks that the title has (packager.LACKS), by
    name, for a done step's details; nothing where nothing is known to be
    lacking."""
    return "".join(f" {name}={','.join(names)}" for name, names in (lacks or {}).items())


def _details(manifest: dict[str, Any], seconds: float,
             stereo: StereoLoudness | None = None,
             missing: list[str] | None = None,
             lacks: dict[str, list[str]] | None = None) -> str:
    """The `done` step's details: the top rung's codec, the audio and
    subtitle counts and the run's seconds, the ladder and the 5.1 group
    where there are any. Read from a manifest or a package.json alike. Then
    what the stereo loudness did with the shown tracks (StereoLoudness:
    st_lift= st_keep= st_skip=, or st=off), where this run made the package,
    the listed renditions it lacks (missing=) and what else it lacks that
    the title has, last, as a file's name may hold anything: an end of the
    original that can't be decoded (end_missing=), HDR10 metadata not known
    whole (hdr10=partial), sound the transcoder left out (sound_left_out=),
    WebVTT subtitles without an HLS rendition (subs_no_rendition=), fonts
    (fonts_left_out=), subtitles (subs_left_out=) and subtitle files not
    found (subs_missing=)."""
    renditions = manifest.get("renditions") or {}
    video = renditions.get("video") or []
    surround = renditions.get("audioSurround") or []
    codec = video[0].get("codec") if video else "?"
    return (
        f"v={codec} a={len(renditions.get('audio') or [])} "
        f"subs={len(manifest.get('subtitles') or [])} dur_s={seconds}"
        + (f" vr={len(video)}" if len(video) > 1 else "")
        + (f" a51={len(surround)}" if surround else "")
        + (stereo.details if stereo is not None else "")
        + _missing_details(missing)
        + _lacks_details(lacks)
    )


def _process_one(
    item: ClaimedItem,
    client: KatalogClient,
    options: PackageOptions | None = None,
) -> None:
    """Run packaging for one item. Heartbeats the package step at start
    (in_progress) and end (done / failed). The step-status writes here
    are the STATE the Activity monitor reads — they are the source of
    truth for pipeline progress, not the (now removed) claim state.

    A record with a library block packages into the library v2 tree
    (_process_library); one whose block can't be worked from fails the
    step, and is never packaged into the package store instead."""
    _told(item)
    if _unplaced(item, client, PACKAGE_STEP):
        return
    with checked(_built_in(item)):
        _package_one(item, client, options)


def _unplaced(item: ClaimedItem, client: KatalogClient, step: str) -> bool:
    """Whether the names of a record can't be used here, and what is said of it
    on the job's step: a volume this packager lacks and a storage that is away
    wait; a name that is none, and one that leads out of the volumes, fail.
    Nothing of the title is touched. False for a record of full paths."""
    fault = item.fault or mounts.check(item.opened)
    if fault is None:
        return False
    # A take-in the catalog recorded before its step was told reads "add" by now: it
    # is the take-in's still, and says that it waits.
    other = item.mode not in (TAKEIN, ADD) if step == TAKEIN_STEP else item.mode == TAKEIN
    if other:
        # Another job's record: the catalog sends the job its record names.
        log.warning("packager.item.record_of_another_job", item_id=item.id, step=step,
                    mode=item.mode)
    elif fault.answer == names.NOT_MOUNTED:
        _waits(item.id, client, step, f"not-mounted:{fault.volume}")
    elif fault.answer == names.STORAGE_AWAY:
        _waits(item.id, client, step, storages.WAITS_AWAY)
    else:
        log.warning("packager.item.name_refused", item_id=item.id, reason=fault.answer)
        _run_failed(item.id, client, unusable(fault), reason_code=reasons.OTHER, step=step)
    return True


def unusable(fault: names.NameFault) -> str:
    """Why a step failed for a name of its record, in words."""
    words = {names.MALFORMED: "is not a file's name",
             names.OUTSIDE: "leads out of the volumes this packager reads"}
    return f"worker record: a name in it {words[fault.answer]} ({fault.answer})"


def _told(item: ClaimedItem) -> None:
    """Nothing is run from a record whose subtitle files the catalog withheld:
    their storage is away, and it hands such a record out where the title's
    steps do not say it is the packager's turn, as with none at all. The
    message waits, as for a record that can't be had, and record and steps
    are read again (Messages)."""
    if item.subtitle_files_withheld:
        raise Unavailable("subtitle files withheld")


def _legacy_inbox(storage: storages.Storage | None, record_inbox: str, inbox: Path) -> Path:
    """The package store's inbox of a title (`inbox`), where a handoff from
    before the layout switched may lie. A title on a storage the package store
    is not on has none: its handoff and package stay on its storage, and
    another one is never asked. The record's own inbox then stands for it."""
    return inbox if storage is None or storage.holds(inbox) else Path(record_inbox)


def _built_in(item: ClaimedItem) -> Path:
    """The folder a run of the item writes what it builds under."""
    if item.library is not None:
        return Path(item.library.build.staging_dir).parent
    return _INBOX_ROOT.parent


def _removed(item_id: str, step: str) -> None:
    """A run of a title the catalog no longer knows ends here: nothing more
    is written for it, and its message is done."""
    log.warning("packager.item.gone", item_id=item_id, step=step)


def removed_meanwhile(ask: Callable[[], bool], client: KatalogClient, event: str,
                      **ids: str) -> bool:
    """Whether the title (or the extra) was removed while its run worked,
    asked right before the run puts what it built in place (`ask`: title_gone
    or extra_gone). A catalog that can't be asked has not said so: the run
    waits, with what it built, and asks again. A plain 500 is waited for as
    long as everywhere (CATALOG_ERROR_SECONDS), then the run goes on, and its
    handover meets the same. A packager that stops ends the wait with nothing
    put in place and the message uncommitted."""
    waited = 0.0
    while True:
        try:
            return ask()
        except Unavailable as e:
            if e.limited:
                if waited >= CATALOG_ERROR_SECONDS:
                    log.error(f"{event}.catalog.not_asked", **ids, reason=e.reason)
                    return False
                waited += CATALOG_PAUSE_SECONDS
            log.error(f"{event}.catalog.unavailable", **ids, reason=e.reason)
        if client.pause(CATALOG_PAUSE_SECONDS):
            raise NotReady("the packager stops")


def _package_one(
    item: ClaimedItem, client: KatalogClient, options: PackageOptions | None,
) -> None:
    if item.library_error is not None:
        log.warning("packager.item.library_refused", item_id=item.id, error=item.library_error)
        _run_failed(item.id, client, item.library_error, reason_code=reasons.OTHER)
        return
    if item.library is not None:
        _process_library(item, client, options)
        return
    inbox = _INBOX_ROOT / item.id
    handoff = library.handoff_id(inbox)
    try:
        inputs = resolve_inputs(inbox, item.path)
    except ContractError as e:
        check(e, _built_in(item))
        log.warning("packager.item.bad_handoff", item_id=item.id, error=str(e))
        _run_failed(item.id, client, f"transcoder handoff: {e}", reason_code=e.reason_code)
        return
    library.check_seen(inputs, inbox, {inbox: handoff})
    if inputs.kind == "original" and client.get_steps(item.id).get(TRANSCODE_STEP) == "done":
        # Its handoff is gone: the original would be packaged over the
        # renditions that were encoded for it.
        check(None, _built_in(item), back=partial(library.has_handoff, inbox))
        log.warning("packager.item.handoff_missing", item_id=item.id)
        _run_failed(item.id, client, (
            f"the transcode step is done, but its handoff is not in {inbox}: "
            f"transcode the item again"), reason_code=reasons.OTHER)
        return
    effective_path = str(inputs.primary.path)
    log.info(
        "packager.item.start",
        item_id=item.id,
        title=item.title,
        type=item.type,
        path=effective_path,
        source=inputs.kind,
        video_renditions=len(inputs.video),
    )

    if not os.path.exists(effective_path):
        # Either the original source vanished between scan and claim,
        # or — if we'd picked up a prepared.mkv — the file disappeared
        # between the existence check and now. Don't keep retrying;
        # flag it so an operator can re-scan / re-run the transcoder.
        msg = f"source file missing: {effective_path}"
        check(None, _built_in(item), back=partial(os.path.exists, effective_path))
        log.warning("packager.item.missing_file", item_id=item.id, path=effective_path)
        _run_failed(item.id, client, msg, reason_code=reasons.FILE_MISSING)
        return

    # Fetch the language whitelist + anime fallback at claim time so
    # an operator's Settings edit takes effect on the very next item. The
    # stereo loudness setting too. Settings that can't be read are waited
    # for (Messages), before the step says the run has begun: a package made
    # without them would not be made again.
    settings = client.settings()
    language_whitelist, keep_original = _parse_settings(settings)
    options = _with_settings(options, settings)

    if client.upsert_step(item.id, "in_progress") is None:
        _removed(item.id, PACKAGE_STEP)
        return

    t0 = time.monotonic()
    stereo = StereoLoudness()
    missing: list[str] = []
    lacks: dict[str, list[str]] = {}
    try:
        manifest = package_item(
            # The source as the catalog has it: v0 (inputs.primary) may be
            # the transcoder's encode of it, and the catalog's per-track
            # languages count the source's tracks.
            item.id, item.path, item_type=item.type,
            language_whitelist=language_whitelist,
            keep_original_if_single=keep_original,
            track_languages=item.track_languages,
            subtitle_files=item.subtitle_files,
            # Catalog identity passed through to the manifest so the
            # package self-describes even if the DB is later lost.
            # See ClaimedItem.tmdb_id for the movie-vs-episode rule.
            title=item.title,
            year=item.year,
            series_title=item.series_title,
            season_number=item.season_number,
            episode_number=item.episode_number,
            tmdb_id=item.tmdb_id,
            inputs=inputs,
            options=options,
            stereo=stereo,
            missing=missing,
            lacks=lacks,
            gone=lambda: removed_meanwhile(lambda: client.title_gone(item.id), client,
                                           "packager", item_id=item.id),
        )
    except library.TitleGone:
        _removed(item.id, PACKAGE_STEP)
        return
    except NotReady:            # a file that can't be read (yet)
        raise
    except Exception as e:
        check(e, _built_in(item))
        # package_item already wrote `.failed` to the package dir and
        # logged the trace; surface the message into the audit row so
        # ops can see why it failed without grepping pod logs.
        log.exception("packager.item.failed", item_id=item.id,
                      error=mounts.as_names(str(e))[:300])
        _run_failed(item.id, client, str(e), reason_code=_run_code(e, effective_path))
        return

    # `package_item` returns the manifest dict on success and raises on
    # failure — no second-class status field. The `.complete` sentinel
    # is also written by package_item itself before it returns.
    seconds = round(time.monotonic() - t0, 2)
    renditions = manifest.get("renditions", {}) if isinstance(manifest, dict) else {}
    video_renditions = renditions.get("video", []) if isinstance(renditions, dict) else []
    audio_renditions = renditions.get("audio", []) if isinstance(renditions, dict) else []
    subtitles = manifest.get("subtitles", []) if isinstance(manifest, dict) else []
    surround_renditions = (
        renditions.get("audioSurround", []) if isinstance(renditions, dict) else []
    )
    video_codec = (
        video_renditions[0].get("codec")
        if video_renditions and isinstance(video_renditions[0], dict)
        else "?"
    )
    details = (
        f"v={video_codec} a={len(audio_renditions)} "
        f"subs={len(subtitles)} dur_s={seconds}"
        + (f" vr={len(video_renditions)}" if len(video_renditions) > 1 else "")
        + (f" a51={len(surround_renditions)}" if surround_renditions else "")
        + stereo.details
        + _missing_details(missing)
        + _lacks_details(lacks)
    )
    # Mirror the manifest into the catalog DB so the Object Page Files
    # facet picks up codec/resolution/bitrate + the packaged-asset row
    # + per-track SubtitleAssets without a separate scan pass, and the
    # source asset its exact probe (the source block). The step is done, and
    # the handoff goes, only once the catalog has it.
    source = _source_block(inputs, item.path)
    payload = {**manifest, "source": source} if source else manifest

    def finish(_handed: Handover) -> None:
        library.drop_handoff(inbox, handoff, missing)
        log.info(
            "packager.item.done",
            item_id=item.id,
            title=item.title,
            seconds=seconds,
            video_codec=video_codec,
            audio_tracks=len(audio_renditions),
            subtitles=len(subtitles),
        )

    _item_result(item.id, client, lambda: client.packaging_complete(item.id, payload),
                 details, finish, handoffs={inbox: handoff})()


def _item_result(
    item_id: str, client: KatalogClient, hand_over: Callable[[], Handover], details: str,
    finish: Callable[[Handover], object], *, step: str = PACKAGE_STEP,
    handoffs: dict[Path, str | None] | None = None, leave_step: bool = False,
) -> Result:
    """The Result of an item's run: its package step, or its takein step.
    `handoffs`: what the item's inboxes held as the run began. With
    leave_step, `finish` follows the package's record alone."""
    def refused(handed: Handover) -> None:
        if handed.status == 404:
            # The title is gone: there is nothing to record a failure on.
            log.warning("packager.item.gone", item_id=item_id, step=step)
            return
        _run_failed(item_id, client, f"packaging-complete: {handed.error}",
                    reason_code=reasons.OTHER, step=step)

    def done() -> bool:
        if leave_step or client.upsert_step(item_id, "done", details=details, step=step,
                                            reason_code=reasons.COMPLETE):
            return True
        log.error("packager.item.step_refused", item_id=item_id, step=step)
        return False

    away = "the inbox's folder is not there: is the share away?"

    def overtaken() -> bool:
        again = library.encoded_again(handoffs or {})
        if again is None:      # nothing is known: the message waits (Result)
            raise NotReady(away, lambda: away if library.encoded_again(handoffs or {}) is None
                           else None)
        if again:
            log.warning("packager.item.overtaken", item_id=item_id)
        return again

    return Result(hand_over=hand_over, refused=refused, done=done, finish=finish,
                  overtaken=overtaken)


def _process_library(
    item: ClaimedItem,
    client: KatalogClient,
    options: PackageOptions | None = None,
) -> None:
    """Package an item whose worker record carries a library block into
    its version folder (library.package_version) and hand the version to
    the catalog (contract section 2.5). The step is done only once the
    catalog has taken it, a 2xx; until then the staging folder and the
    handoff stay. A version in the record the catalog refused (a stale
    version, a broken chain) stays as it is, and the step fails.

    An original a run that died left in its staging folder goes back where
    it came from first. A run whose mode renamed the original into its
    version folder finds it there once that folder is in the record (its
    handover was lost: library.original_at), and its handover names the
    original's place there."""
    lib = item.library
    assert lib is not None
    legacy_inbox = _legacy_inbox(lib.storage, lib.inbox_dir, _INBOX_ROOT / item.id)
    if lib.build.mode == TAKEIN:
        # The catalog takes this title in with no package: the takein job
        # it sends for that does it, and reports its own step.
        log.warning("packager.item.takein_record", item_id=item.id,
                    version_id=lib.build.version_id)
        return
    staging = Path(lib.build.staging_dir)
    if not library.restore_original(staging):
        check(None, _built_in(item))
        log.error("packager.item.original_in_staging", item_id=item.id, staging=str(staging))
        _run_failed(item.id, client, library.kept(staging), reason_code=reasons.OTHER)
        return
    original = library.original_at(item)
    handoffs = {p: library.handoff_id(p) for p in (Path(lib.inbox_dir), legacy_inbox)}
    try:
        inputs, inbox = library.handoff(lib.inbox_dir, legacy_inbox, original)
    except ContractError as e:
        check(e, _built_in(item))
        log.warning("packager.item.bad_handoff", item_id=item.id, error=str(e))
        _run_failed(item.id, client, f"transcoder handoff: {e}", reason_code=e.reason_code)
        return
    library.check_seen(inputs, inbox, handoffs)
    handoff = handoffs[inbox] if inbox is not None else None
    if (recorded := library.recorded_run(lib, handoff)) is not None:
        _finish_recorded(item, client, recorded, inbox, handoffs)
        return
    if inbox is None and client.get_steps(item.id).get(TRANSCODE_STEP) == "done":
        check(None, _built_in(item), back=lambda: library.has_handoff(Path(lib.inbox_dir)) or (
            not inputs.passed_over and library.has_handoff(legacy_inbox)))
        # Its handoff is gone: packaging the original instead would make a
        # package of another encode than the one the step reported.
        looked = (f"is in neither {lib.inbox_dir} nor {legacy_inbox}"
                  if legacy_inbox != Path(lib.inbox_dir) else f"is not in {lib.inbox_dir}")
        msg = f"the transcode step is done, but its handoff {looked}: transcode the item again"
        if inputs.passed_over:
            # What to do comes before the folder: the step keeps 500 characters.
            msg = (f"transcoder handoff: {inputs.passed_over}: {REENCODE} (the transcode step is "
                   f"done, and the only handoff is the old one in {legacy_inbox})")
        log.warning("packager.item.handoff_missing", item_id=item.id)
        _run_failed(item.id, client, msg, reason_code=reasons.OTHER)
        return
    effective_path = str(inputs.primary.path)
    log.info("packager.item.start", item_id=item.id, title=item.title, type=item.type,
             path=effective_path, source=inputs.kind, video_renditions=len(inputs.video),
             layout="v2", version_id=lib.build.version_id)
    if not os.path.exists(effective_path):
        check(None, _built_in(item), back=partial(os.path.exists, effective_path))
        log.warning("packager.item.missing_file", item_id=item.id, path=effective_path)
        _run_failed(item.id, client, f"source file missing: {effective_path}",
                    reason_code=reasons.FILE_MISSING)
        return

    settings = client.settings()
    language_whitelist, keep_original = _parse_settings(settings)
    if client.upsert_step(item.id, "in_progress") is None:
        _removed(item.id, PACKAGE_STEP)
        return
    t0 = time.monotonic()
    try:
        placed = library.package_version(
            item, inputs, options=_with_settings(options, settings),
            language_whitelist=language_whitelist, keep_original_if_single=keep_original,
            handoff=handoff, gone=partial(removed_meanwhile, partial(client.title_gone, item.id),
                                          client, "packager", item_id=item.id))
    except library.TitleGone:
        _removed(item.id, PACKAGE_STEP)
        return
    except NotReady:
        raise
    except Exception as e:
        check(e, _built_in(item))
        log.exception("packager.item.failed", item_id=item.id,
                      error=mounts.as_names(str(e))[:300])
        _run_failed(item.id, client, str(e), reason_code=_run_code(e, effective_path))
        return
    seconds = round(time.monotonic() - t0, 2)

    payload = library.version_payload(
        lib, placed, _source_block(inputs, str(placed.original or original)))
    details = _details(placed.package, seconds, placed.stereo,
                       library.missing_of(Path(lib.build.staging_dir)),
                       library.lacks_of(Path(lib.build.staging_dir)))
    # Only one that was there already can be: this run's own is of this handoff.
    older = placed.reported_again and library.of_older_handoff(lib, inbox, handoff)
    packaged = library.packaged_handoff(lib.build.staging_dir, handoff)

    def finish(handed: Handover) -> None:
        library.finish(lib.build.staging_dir, inbox, packaged)
        log.info("packager.item.done", item_id=item.id, title=item.title, seconds=seconds,
                 version_id=lib.build.version_id, package_id=placed.package.get("packageId"),
                 reported_again=placed.reported_again or None, details=details,
                 superseded=handed.answer.get("superseded"))

    def package_the_newer(_handed: Handover) -> None:
        # The version in place was an earlier encode's: the catalog has it
        # now, and the record names the next version to build, from the
        # handoff that waits. The step and the handoff are that run's.
        library.finish(lib.build.staging_dir)
        newer = client.get_item(item.id)
        if newer is None:
            log.warning("packager.item.unknown", item_id=item.id)
        elif newer.library is not None and newer.library.build.version_id == lib.build.version_id:
            _run_failed(item.id, client, (
                f"version {lib.build.version_id} is of an earlier encode, and the record "
                f"still names it as the one to build"), reason_code=reasons.OTHER)
        else:
            _process_one(newer, client, options)

    if older:
        log.warning("packager.item.older_version", item_id=item.id,
                    version_id=lib.build.version_id)
    # Until the catalog takes it, the version is in the record and nothing
    # plays it. One it refuses stays as it is; a retry reports it again.
    _item_result(item.id, client, lambda: client.packaging_complete_v2(
        item.id, payload, **spelling(item)), details,
        package_the_newer if older else finish, handoffs=handoffs, leave_step=older)()


def _finish_recorded(
    item: ClaimedItem, client: KatalogClient, staging: Path, inbox: Path | None,
    handoffs: dict[Path, str | None],
) -> None:
    """The end of a run that died once the catalog had recorded its version:
    the step, then its staging folder and its handoff. Nothing is built, and
    the version is not handed over again."""
    assert item.library is not None and item.library.current is not None
    version_id = item.library.current["versionId"]
    log.info("packager.item.recorded_already", item_id=item.id, version_id=version_id)

    def finish(_handed: Handover) -> None:
        library.finish(str(staging), inbox, handoffs[inbox] if inbox is not None else None)
        log.info("packager.item.done", item_id=item.id, title=item.title, version_id=version_id,
                 reported_again=True)

    _item_result(item.id, client, lambda: Handover(True, 200, {}, None),
                 f"version={version_id} recorded before a restart"
                 + _missing_details(library.missing_of(staging))
                 + _lacks_details(library.lacks_of(staging)),
                 finish, handoffs=handoffs)()


def _finish_deleting(item: ClaimedItem) -> None:
    """What a run that died after its step was recorded did not delete: its
    staging folder, and the handoff it packaged. Only on the v2 layout,
    where the staging folder says whose they are, for the version the
    catalog has recorded, its step done. Left there, the folder would pass
    a later run without a handoff for this one (library.recorded_run)."""
    if item.library is None or mounts.check(item.opened) is not None:
        return
    lib = item.library
    for inbox in (Path(lib.inbox_dir),
                  _legacy_inbox(lib.storage, lib.inbox_dir, _INBOX_ROOT / item.id)):
        handoff = library.handoff_id(inbox)
        if (staging := library.recorded_run(item.library, handoff)) is not None:
            library.finish(str(staging), inbox, handoff)


def _process_takein(item: ClaimedItem, client: KatalogClient) -> None:
    """Take an item's original into its version folder with no package
    (library.take_in) and hand the version to the catalog: the takein
    step, done only once the catalog has taken it (a 2xx). A takein has
    no transcode and no handoff. A record whose block can't be worked from
    fails the step; one whose mode is not takein is another job's — the
    catalog sends the job its record names — and is only acked."""
    _told(item)
    if _unplaced(item, client, TAKEIN_STEP):
        return
    with checked(_built_in(item)):
        _take_one_in(item, client)


def _take_one_in(item: ClaimedItem, client: KatalogClient) -> None:
    if item.library_error is not None:
        log.warning("packager.takein.library_refused", item_id=item.id, error=item.library_error)
        _run_failed(item.id, client, item.library_error, reason_code=reasons.OTHER,
                    step=TAKEIN_STEP)
        return
    lib = item.library
    if lib is not None and library.recorded_takein(lib):
        # A run that died once the catalog had recorded the version: the step
        # is all that is left.
        log.info("packager.takein.recorded_already", item_id=item.id,
                 version_id=lib.build.version_id)
        _item_result(item.id, client, lambda: Handover(True, 200, {}, None),
                     f"version={lib.build.version_id} recorded before a restart"
                     + _lacks_details(library.lacks_of(Path(lib.build.staging_dir))),
                     lambda _handed: library.finish(lib.build.staging_dir), step=TAKEIN_STEP)()
        return
    if lib is None or lib.build.mode != TAKEIN:
        log.warning("packager.takein.not_a_takein", item_id=item.id,
                    mode=lib.build.mode if lib is not None else None)
        return
    staging = Path(lib.build.staging_dir)
    if not library.restore_original(staging):
        check(None, _built_in(item))
        log.error("packager.item.original_in_staging", item_id=item.id, staging=str(staging))
        _run_failed(item.id, client, library.kept(staging), reason_code=reasons.OTHER,
                    step=TAKEIN_STEP)
        return
    original = library.original_at(item)
    log.info("packager.takein.start", item_id=item.id, title=item.title, type=item.type,
             path=original, version_id=lib.build.version_id)
    if not os.path.exists(original):
        check(None, _built_in(item), back=partial(os.path.exists, original))
        log.warning("packager.item.missing_file", item_id=item.id, path=original)
        _run_failed(item.id, client, f"source file missing: {original}",
                    reason_code=reasons.FILE_MISSING, step=TAKEIN_STEP)
        return

    if client.upsert_step(item.id, "in_progress", step=TAKEIN_STEP) is None:
        _removed(item.id, TAKEIN_STEP)
        return
    t0 = time.monotonic()
    try:
        placed = library.take_in(item, gone=partial(
            removed_meanwhile, partial(client.title_gone, item.id, step=TAKEIN_STEP),
            client, "packager", item_id=item.id))
    except library.TitleGone:
        _removed(item.id, TAKEIN_STEP)
        return
    except NotReady:
        raise
    except Exception as e:
        check(e, _built_in(item))
        log.exception("packager.takein.failed", item_id=item.id,
                      error=mounts.as_names(str(e))[:300])
        _run_failed(item.id, client, str(e), reason_code=_run_code(e, original),
                    step=TAKEIN_STEP)
        return
    seconds = round(time.monotonic() - t0, 2)
    payload = library.version_payload(lib, placed,
                                      _source_block(None, str(placed.original or original)))
    name = placed.original.name if placed.original is not None else None
    lacks = library.lacks_of(Path(lib.build.staging_dir))

    def finish(_handed: Handover) -> None:
        library.finish(lib.build.staging_dir)
        log.info("packager.takein.done", item_id=item.id, title=item.title, seconds=seconds,
                 version_id=lib.build.version_id, original=str(placed.original),
                 reported_again=placed.reported_again or None)

    _item_result(item.id, client, lambda: client.packaging_complete_v2(
        item.id, payload, **spelling(item)),
                 f"original={name} dur_s={seconds}" + _lacks_details(lacks), finish,
                 step=TAKEIN_STEP)()


def _run_code(e: BaseException, source: str) -> str:
    """The reason code of a run that `e` ended: file-missing where the read of
    `source`, the file it packages, found none, else what `e` says."""
    if isinstance(e, FileNotFoundError) and e.filename and str(e.filename) == source:
        return reasons.FILE_MISSING
    return reasons.code_of(e)


def _fail_item(item_id: str, client: KatalogClient, step: str, reason: str, *,
               reason_code: str) -> None:
    """Record that an item's job could not be done, on its own step. Not on
    one that is finished already, where the catalog can say: a failure over
    it would send the item again, its handoff gone."""
    status = None
    try:
        status = client.get_steps(item_id).get(step)
    except Refused:
        pass
    except Unavailable as e:
        if not e.limited:
            raise
    if status in FINISHED_STATUSES:
        log.info("packager.item.already_done", item_id=item_id, status=status, step=step)
        return
    client.upsert_step(item_id, "failed", error=reason, step=step, reason_code=reason_code)


def own_failure(record: Callable[[], object], error: str) -> None:
    """Record a run's own failure with `record` (_fail_item,
    extras._fail_extra), which writes nothing over a step another run of the
    title has finished: two runs share a title's staging folder, and the
    slower one fails on what the faster one took away. Where the catalog
    can't say how the step stands, or does not take the failure, the run's
    message waits, and that alone is done again, the question first: the run
    is not."""
    again = partial(own_failure, record, error)
    try:
        record()
    except Unrecorded as e:
        raise Unrecorded(e.reason, again, failure=True, limited=e.limited, error=e.error,
                         left_running=e.left_running) from e
    except Unavailable as e:
        raise Unrecorded(e.reason, again, failure=True, limited=e.limited, error=error) from e


def _run_failed(
    item_id: str, client: KatalogClient, reason: str, *, reason_code: str,
    step: str = PACKAGE_STEP,
) -> None:
    """A run of an item failed: own_failure, on its step."""
    reason = mounts.as_names(reason)[:500]
    own_failure(partial(_fail_item, item_id, client, step, reason, reason_code=reason_code),
                reason)


def reported(word: str, waiting: str | None, runs: str,
             report: Callable[[], bool]) -> tuple[str, bool]:
    """Messages.handle's `alive`, for a step (or an extra) the catalog has as
    `word`: said to run again where it runs. One that is `waiting` for its
    worker is said to run too, and is `runs` once the catalog took that: it
    counts an event it sent again, and nobody starts, for a failed run after
    a while, and sends the next one."""
    if word in RUNS:
        return word, report()
    if word == waiting:
        return (runs, True) if report() else (word, False)
    return word, True


def _item_alive(item_id: str, client: KatalogClient, step: str,
                first: bool) -> tuple[str, bool]:
    return reported(client.get_steps(item_id).get(step, "missing"),
                    "pending" if first else None, "in_progress",
                    partial(client.upsert_step, item_id, "in_progress", step=step))


def _handle_message(
    item_id: str,
    client: KatalogClient,
    options: PackageOptions | None = None,
    *,
    retry: bool = False,
    takein: bool = False,
    runs: apart.Runs | None = None,
) -> None:
    """Resolve, guard, and package a single item — or take it in, for a
    takein job. Any error that the packaging body owns is already
    attributed to the `package` step by `_process_one` (to the `takein`
    step by `_process_takein`); this wrapper only owns the resolve +
    idempotency guard. The caller commits, except on Unavailable and
    Unrecorded (Messages).

    Of a title on a storage of several (item.storage), what touches its
    files happens in a process of its own (apart.py), which runs this same
    function."""
    # 1. Resolve the full item detail from the itemId on the event.
    item = client.get_item(item_id)
    if item is None:
        log.warning("packager.item.unknown", item_id=item_id)
        return
    over_to: Callable[[Callable[[], object] | None], None] | None = None
    if item.storage is not None and storages.current is None:
        job = apart.Job("item", item.storage, client.made_from, item_id, retry, takein,
                        options=options)
        over_to = partial((runs or apart.Runs()).work, job)

    # 2. Idempotency guard: on a redelivered event whose package step (a
    #    takein job's takein step) has already finished, skip the
    #    expensive work. The packager is
    #    TERMINAL, so there is nothing downstream to re-emit — just
    #    return and let the caller commit. A `retry` (the catalog sent
    #    the trigger again for a failed or silent step) finds its step
    #    finished when the run the reaper took for dead reported done
    #    after all: one log line, nothing else.
    step = TAKEIN_STEP if takein else PACKAGE_STEP
    steps = client.get_steps(item_id)
    status = steps.get(step)
    if status in FINISHED_STATUSES:
        if retry:
            log.info("packager.retry.already_finished", item_id=item_id, status=status, step=step)
        else:
            log.info("packager.item.already_done", item_id=item_id, status=status, step=step)
        if status == "done" and not takein:
            if over_to is not None:
                over_to(None)          # nothing is said on a finished step
            else:
                _finish_deleting(item)
        return
    waits_away = partial(_waits, item_id, client, step, storages.WAITS_AWAY)
    if takein:
        # A takein has no transcode, so its job is no handover of one: the
        # stale-handover guard below is the package job's.
        if over_to is not None:
            over_to(waits_away)
            return
        try:
            _process_takein(item, client)
        except storages.NoRoom:
            _waits(item_id, client, step, storages.WAITS_NO_ROOM)
        return

    # 3. A stale handover: the transcoder writes its step's end before it
    #    sends `transcoded`, so an event whose transcode is not finished
    #    was sent before that step was reset — a re-encode, or package
    #    now, after a pause left the event unconsumed. Packaging it would
    #    package the old handoff (or the original) and finish the package
    #    step, and the handover of the run now waiting would find it done:
    #    the new encode would never be packaged. That run sends its own.
    transcode = steps.get(TRANSCODE_STEP)
    if transcode is not None and transcode not in FINISHED_STATUSES:
        log.info("packager.item.stale_handover", item_id=item_id,
                 transcode=transcode, retry=retry)
        return

    # 4. Run the packaging body with all its katalog HTTP writes
    #    (upsert_step, packaging_complete).
    if over_to is not None:
        over_to(waits_away)
        return
    try:
        _process_one(item, client, options)
    except storages.NoRoom:
        _waits(item_id, client, step, storages.WAITS_NO_ROOM)


def _waits(item_id: str, client: KatalogClient, step: str, reason: str) -> None:
    """A step that waits for its title's storage: pending, with what for, and
    no failure. The catalog sends it again. Raises Unrecorded until it has
    taken that."""
    def unfinished() -> bool:
        return client.get_steps(item_id).get(step) not in FINISHED_STATUSES

    log.warning("packager.item.waits", item_id=item_id, step=step, waits_for=reason)
    unless_finished(unfinished, partial(client.upsert_step, item_id, "pending",
                                        details=f"waits_for={reason}", step=step))


def unless_finished(unfinished: Callable[[], bool], record: Callable[[], object]) -> None:
    """Record that a step waits, but not over one that is done: a run ended
    for its storage may have said so already, and then only left something
    behind. Where the catalog can't say, that alone is done again
    (Unrecorded), the question first."""
    try:
        if not unfinished():
            return
    except Refused:                   # no such step: nothing is written over
        pass
    except Unavailable as e:
        raise Unrecorded(e.reason, partial(unless_finished, unfinished, record), failure=False,
                         limited=e.limited) from e
    record()


def run_worker(
    client: KatalogClient,
    brokers: str,
    group_id: str,
    consume_topic: str,
    security_protocol: str,
    error_sleep: float,
    stop: threading.Event,
    options: PackageOptions | None = None,
) -> None:
    """Blocking Kafka consumer loop. Exits when `stop` is set (SIGTERM
    handler in main). Offsets are committed manually only after an item
    is fully processed (or definitively skipped/failed), and the catalog
    has what became of it (Messages)."""
    consumer = build_consumer(
        brokers=brokers,
        group_id=group_id,
        security_protocol=security_protocol,
    )
    consumer.subscribe([consume_topic])
    client.pause = stop.wait
    log.info(
        "packager.consumer.start",
        brokers=brokers,
        group_id=group_id,
        topic=consume_topic,
        security_protocol=security_protocol,
    )
    messages = Messages(consumer, stop, "packager")
    try:
        while not stop.is_set():
            try:
                msg = consumer.poll(_POLL_TIMEOUT_SECONDS)
            except Exception as e:
                # Transient broker / client error — back off, then retry.
                log.exception("packager.consumer.poll_failed", error=str(e)[:300])
                stop.wait(error_sleep)
                continue

            if msg is None:
                continue
            if msg.error():
                # Rebalance notices etc. surface as errors; log and skip
                # (no offset to commit — nothing was delivered).
                log.warning("packager.consumer.msg_error", error=str(msg.error()))
                continue

            item_id = parse_item_id(msg.value())
            if item_id is None:
                # Malformed / missing itemId: commit + skip so a poison
                # message can't wedge the partition.
                consumer.commit(message=msg)
                continue

            envelope = parse_envelope(msg.value())
            takein = is_takein(envelope)
            # Commits only AFTER the item is fully processed (or definitively
            # failed). A crash before that reprocesses the message on the
            # next poll — safe by the katalog (item_id, step) unique index +
            # the done-step guard above.
            messages.handle(
                msg,
                partial(_handle_message, item_id, client, options, retry=is_retry(envelope),
                        takein=takein, runs=messages.runs),
                partial(_fail_item, item_id, client, TAKEIN_STEP if takein else PACKAGE_STEP),
                partial(_item_alive, item_id, client, TAKEIN_STEP if takein else PACKAGE_STEP),
                item_id=item_id)
    finally:
        messages.runs.close()
        consumer.close()
        log.info("packager.consumer.stopped")
