"""The extras mode: the trailers, teasers, featurettes and other bonus
material of a title.

The catalog keeps an extra apart from its title, as a row of its own
keyed by its extraId, and the packager packages it on its own, in a
package category of its own: `extras/<aa>/<extraId>/` under
PACKAGES_ROOT, never inside the title's folder. A title packaged again
retires everything in its folder that its new manifest doesn't name, and
the playback service takes every folder with a `.complete` in a title
category for a title. The chain is short, with no analyzer and no
trickplay:

    <prefix>catalog.extra.queued       catalog -> transcoder
    <prefix>catalog.extra.transcoded   transcoder -> packager (this loop)

This consumer runs on a thread of its own, in a consumer group of its
own (`packager-extras`): the item loop takes one message at a time, so
a long film's run would otherwise hold every trailer up behind it. The
price is up to two runs at once per pod, one item's and one extra's.

Per message, as the item loop does it (worker.run_worker):
  1. The extraId from the envelope, a lower-case UUID. Malformed -> warn,
     commit, skip.
  2. `GET /api/analyze/extras/{id}`. Unknown or removed (404), a record
     that says it was removed, or an extra in state `missing` (its file
     is gone) -> log, commit, skip: nothing written.
  3. `ready` is finished: nothing runs. The transcoder sends `transcoded`
     again for an extra past its transcode whenever a trigger reaches it
     again, so this is the duplicate of a run that finished; a retry the
     catalog sent for it is only acked. `pending`, `queued` and
     `transcoding` are only acked too: the extra is being encoded again,
     and the event of that run comes. The others package: `transcoded`;
     `packaging`, a run that died (an extra's events share one partition,
     so no other run is at work); `failed`, given up on before this event
     was read, which nothing else would package.
  4. The package step goes `in_progress`, and the transcoder's handoff
     in `_inbox/extra-<extraId>/` (the unchanged renditions.json
     contract; a `"file": null` rung, or no handoff at all, is the
     extra's source as it is) is packaged with package_item: type
     `extra`, no trickplay, the manifest naming its title (`parentId`)
     and its kind (`extraKind`). The packager's options and language
     settings are an item's.
  5. `POST /api/extras/{id}/packaging-complete` with the manifest and the
     source block. Only once the catalog has taken it is the step `done`,
     and only then the handoff removed (worker.Result). When the catalog
     refuses it, the step fails: only its word makes an extra playable.
  6. A catalog that cannot answer the record, or has not taken what became
     of the extra, leaves the message uncommitted, as in the item loop
     (worker.Messages).

A record with a library block (library v2) is packaged into its title's
`extras/<extraId>/` in the library tree instead, built in the record's
staging folder and renamed into place (library.package_extra), from the
record's inbox, else from a handoff left in `_inbox/extra-<extraId>/`
before the layout switched. Its packaging-complete takes the v2 payload;
the step is done, as always, only once the catalog has taken it.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import structlog

from . import apart, library, mounts, names, reasons
from . import storage as storages
from .events import build_consumer, is_retry, parse_envelope, parse_extra_id
from .katalog import ClaimedExtra, Handover, KatalogClient, Refused, Unavailable, spelling
from .machine import NotReady, check, checked
from .packager import (
    PACKAGES_ROOT,
    PackageOptions,
    StereoLoudness,
    iso639_2,
    needs_encode,
    package_item,
)
from .renditions import PACKAGE_EXTRA, ContractError, resolve_inputs
from .worker import (
    Messages,
    Result,
    _details,
    _legacy_inbox,
    _parse_settings,
    _run_code,
    _source_block,
    _with_settings,
    own_failure,
    removed_meanwhile,
    reported,
    unless_finished,
    unusable,
)

log = structlog.get_logger(__name__)

# The type an extra's package is of: its manifest's `type`, and its
# package category `extras` (packager._CATEGORY_BY_TYPE).
EXTRA_TYPE = "extra"

# The state of an extra whose package the catalog has taken. A
# `transcoded` event for it is a duplicate of a run that finished.
FINISHED_STATES = frozenset({"ready"})

# The states before a transcode ends. The transcoder records its end before
# it sends `transcoded`, so an event that meets one was sent before the
# catalog put the extra back to be encoded again. Every trigger of an extra
# goes to the transcoder, which sends an event of its own for that run; its
# inbox is empty or half written until then.
ENCODED_AGAIN_STATES = frozenset({"pending", "queued", "transcoding"})

# The scanner's state for an extra whose file is gone; the catalog
# queues the extra again if the file comes back.
MISSING_STATE = "missing"

# How long a single consumer.poll() blocks before returning None, as in
# the item loop: the stop event is honoured promptly on SIGTERM.
_POLL_TIMEOUT_SECONDS = 1.0

_INBOX_ROOT = PACKAGES_ROOT / "_inbox"


def extra_inbox_dir(extra_id: str) -> Path:
    """An extra's handoff from the transcoder, beside the items'
    `_inbox/<itemId>/`: `_inbox/extra-<extraId>/`."""
    return _INBOX_ROOT / f"extra-{extra_id}"


def _fail_extra(extra_id: str, client: KatalogClient, reason: str, *,
                reason_code: str) -> None:
    """worker._fail_item for a run of an extra: record that it failed, but not
    on an extra that is ready already, where the catalog can say."""
    extra = None
    try:
        extra = client.get_extra(extra_id)
    except Refused:
        pass
    except Unavailable as e:
        if not e.limited:
            raise
    if extra is not None and extra.state in FINISHED_STATES:
        log.info("packager.extra.already_done", extra_id=extra_id, state=extra.state)
        return
    client.upsert_extra_step(extra_id, "failed", error=reason, reason_code=reason_code)


def _run_failed(extra_id: str, client: KatalogClient, reason: str, *,
                reason_code: str) -> None:
    """A run of an extra failed: worker.own_failure, on its step."""
    reason = mounts.as_names(reason)[:500]
    own_failure(partial(_fail_extra, extra_id, client, reason, reason_code=reason_code),
                reason)


def _extra_result(
    extra_id: str, client: KatalogClient, hand_over: Callable[[], Handover], details: str,
    finish: Callable[[Handover], object],
) -> Result:
    """The Result of an extra's run."""
    def refused(handed: Handover) -> None:
        if handed.status == 404:
            # The extra is gone: there is nothing to record a failure on.
            log.warning("packager.extra.gone", extra_id=extra_id)
            return
        _run_failed(extra_id, client, f"packaging-complete: {handed.error}",
                    reason_code=reasons.OTHER)

    def done() -> bool:
        if client.upsert_extra_step(extra_id, "done", details=details,
                                    reason_code=reasons.COMPLETE):
            return True
        log.error("packager.extra.step_refused", extra_id=extra_id)
        return False

    return Result(hand_over=hand_over, refused=refused, done=done, finish=finish)


def _removed(extra_id: str) -> None:
    """A run of an extra the catalog no longer knows ends here: nothing is put
    in place for it, and its message is done."""
    log.warning("packager.extra.gone", extra_id=extra_id)


def _gone_asked(extra_id: str, client: KatalogClient) -> Callable[[], bool]:
    """worker.removed_meanwhile for a run of an extra."""
    return lambda: removed_meanwhile(lambda: client.extra_gone(extra_id), client,
                                     "packager.extra", extra_id=extra_id)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _process_extra(
    extra: ClaimedExtra,
    envelope: dict[str, Any],
    client: KatalogClient,
    options: PackageOptions | None = None,
) -> None:
    """Package one extra into extras/<aa>/<extraId>/ and hand its package
    to the catalog. Every outcome is written to the extra's package step:
    in_progress at the start, then done or failed. A record with a library
    block packages into its title's extras/<extraId>/ in the library v2
    tree instead (_process_extra_library); one whose block can't be worked
    from fails the step."""
    if _unplaced(extra, client):
        return
    with checked(_built_in(extra)):
        _package_one_extra(extra, envelope, client, options)


def _unplaced(extra: ClaimedExtra, client: KatalogClient) -> bool:
    """worker._unplaced for an extra."""
    fault = extra.fault or mounts.check(extra.opened)
    if fault is None:
        return False
    if fault.answer == names.NOT_MOUNTED:
        _waits(extra.id, client, f"not-mounted:{fault.volume}")
    elif fault.answer == names.STORAGE_AWAY:
        _waits(extra.id, client, storages.WAITS_AWAY)
    else:
        log.warning("packager.extra.name_refused", extra_id=extra.id, reason=fault.answer)
        _run_failed(extra.id, client, unusable(fault), reason_code=reasons.OTHER)
    return True


def _built_in(extra: ClaimedExtra) -> Path:
    """The folder a run of the extra writes what it builds under."""
    if extra.library is not None:
        return Path(extra.library.staging_dir).parent
    return _INBOX_ROOT.parent


def _package_one_extra(
    extra: ClaimedExtra, envelope: dict[str, Any], client: KatalogClient,
    options: PackageOptions | None,
) -> None:
    if extra.library_error is not None:
        log.warning("packager.extra.library_refused", extra_id=extra.id, error=extra.library_error)
        _run_failed(extra.id, client, extra.library_error, reason_code=reasons.OTHER)
        return
    if extra.library is not None:
        _process_extra_library(extra, client, options)
        return
    # The record names the title and the kind; the event's are the fallback.
    parent_id = extra.parent_id or _text(envelope.get("parentId"))
    kind = extra.kind or _text(envelope.get("kind"))
    if not parent_id:
        # The playback service serves an extra's package under its title
        # only: one that names none would never play.
        log.warning("packager.extra.no_parent", extra_id=extra.id)
        _run_failed(extra.id, client, "the extra's record has no parentId",
                    reason_code=reasons.OTHER)
        return
    if not extra.path:
        log.warning("packager.extra.no_path", extra_id=extra.id)
        _run_failed(extra.id, client, "the extra's record has no path",
                    reason_code=reasons.OTHER)
        return

    inbox = extra_inbox_dir(extra.id)
    handoff = library.handoff_id(inbox)
    try:
        inputs = resolve_inputs(inbox, extra.path, PACKAGE_EXTRA)
    except ContractError as e:
        check(e, _built_in(extra))
        log.warning("packager.extra.bad_handoff", extra_id=extra.id, error=str(e))
        _run_failed(extra.id, client, f"transcoder handoff: {e}", reason_code=e.reason_code)
        return
    library.check_seen(inputs, inbox, {inbox: handoff})
    effective_path = str(inputs.primary.path)
    log.info(
        "packager.extra.start",
        extra_id=extra.id,
        parent_id=parent_id,
        parent_title=extra.parent_title or None,
        kind=kind,
        title=extra.title,
        path=effective_path,
        source=inputs.kind,
        video_renditions=len(inputs.video),
    )
    if not os.path.exists(effective_path):
        # The extra's file, or a rung the transcoder wrote, is gone: flag
        # it rather than retry blindly; the scanner marks a gone file
        # missing.
        msg = f"source file missing: {effective_path}"
        check(None, _built_in(extra), back=partial(os.path.exists, effective_path))
        log.warning("packager.extra.missing_file", extra_id=extra.id, path=effective_path)
        _run_failed(extra.id, client, msg, reason_code=reasons.FILE_MISSING)
        return

    # The language settings at claim time, as for an item: the DEFAULT=YES
    # pick and the visibility of a trailer's tracks follow the operator's;
    # its stereo loudness too.
    settings = client.settings()
    language_whitelist, keep_original = _parse_settings(settings)
    options = _with_settings(options, settings)
    client.upsert_extra_step(extra.id, "in_progress")
    track_languages = _track_languages(extra)

    t0 = time.monotonic()
    stereo = StereoLoudness()
    missing: list[str] = []
    lacks: dict[str, list[str]] = {}
    try:
        manifest = package_item(
            extra.id, extra.path, item_type=EXTRA_TYPE,
            language_whitelist=language_whitelist,
            keep_original_if_single=keep_original,
            title=extra.title,
            inputs=inputs,
            options=options,
            track_languages=track_languages,
            trickplay=False,
            manifest_extra={"parentId": parent_id, "extraKind": kind},
            stereo=stereo,
            missing=missing,
            lacks=lacks,
            gone=_gone_asked(extra.id, client),
        )
    except library.TitleGone:
        _removed(extra.id)
        return
    except NotReady:            # a file that can't be read (yet)
        raise
    except Exception as e:
        # package_item wrote `.failed` into the extra's folder and logged
        # the trace; the live package, if any, is as it was.
        check(e, _built_in(extra))
        log.exception("packager.extra.failed", extra_id=extra.id,
                      error=mounts.as_names(str(e))[:300])
        _run_failed(extra.id, client, str(e), reason_code=_run_code(e, effective_path))
        return
    seconds = round(time.monotonic() - t0, 2)

    source = _source_block(inputs, extra.path)
    payload = {**manifest, "source": source} if source else manifest
    details = _details(manifest, seconds, stereo, missing, lacks)

    def finish(handed: Handover) -> None:
        library.drop_handoff(inbox, handoff, missing)
        log.info(
            "packager.extra.done",
            extra_id=extra.id,
            parent_id=parent_id,
            kind=kind,
            details=details,
            packaged=handed.answer.get("packaged"),
        )

    _extra_result(extra.id, client, lambda: client.extra_packaging_complete(extra.id, payload),
                  details, finish)()


def _track_languages(extra: ClaimedExtra) -> list[dict[str, Any]] | None:
    """What the extra speaks, when the catalog names it, names its first
    audio track over the file's own tag, as a title's track languages do:
    a trailer is one picture with one sound, and the file's tag is often
    und, or wrong (one registered as zxx has no dialogue)."""
    language = iso639_2(extra.language)
    return [{"kind": "audio", "ordinal": 0, "language": language}] if language else None


def _process_extra_library(
    extra: ClaimedExtra,
    client: KatalogClient,
    options: PackageOptions | None = None,
) -> None:
    """Package an extra whose record carries a library block into its
    title's extras/<extraId>/ (library.package_extra) and hand it to the
    catalog (contract section 2.6). Done only once the catalog has taken
    it, as for every extra."""
    lib = extra.library
    assert lib is not None
    if not extra.path:
        log.warning("packager.extra.no_path", extra_id=extra.id)
        _run_failed(extra.id, client, "the extra's record has no path",
                    reason_code=reasons.OTHER)
        return
    legacy_inbox = _legacy_inbox(lib.storage, lib.inbox_dir, extra_inbox_dir(extra.id))
    handoffs = {p: library.handoff_id(p) for p in (Path(lib.inbox_dir), legacy_inbox)}
    try:
        inputs, inbox = library.handoff(lib.inbox_dir, legacy_inbox, extra.path, PACKAGE_EXTRA)
    except ContractError as e:
        check(e, _built_in(extra))
        log.warning("packager.extra.bad_handoff", extra_id=extra.id, error=str(e))
        _run_failed(extra.id, client, f"transcoder handoff: {e}", reason_code=e.reason_code)
        return
    library.check_seen(inputs, inbox, handoffs)
    # A stale handoff was passed over: the extra's own file goes into the
    # package only if it needs no renditions of its own.
    if inputs.passed_over and os.path.exists(extra.path) \
            and (why := needs_encode(Path(extra.path))):
        msg = (f"transcoder handoff: {inputs.passed_over}, and this file needs an encode of its "
               f"own ({why}): {PACKAGE_EXTRA} (the old handoff is in "
               f"{extra_inbox_dir(extra.id)})")
        log.warning("packager.extra.needs_encode", extra_id=extra.id, why=why)
        _run_failed(extra.id, client, msg, reason_code=reasons.OTHER)
        return
    effective_path = str(inputs.primary.path)
    log.info("packager.extra.start", extra_id=extra.id, kind=extra.kind, title=extra.title,
             path=effective_path, source=inputs.kind, video_renditions=len(inputs.video),
             layout="v2", extra_dir=lib.extra_dir)
    if not os.path.exists(effective_path):
        check(None, _built_in(extra), back=partial(os.path.exists, effective_path))
        log.warning("packager.extra.missing_file", extra_id=extra.id, path=effective_path)
        _run_failed(extra.id, client, f"source file missing: {effective_path}",
                    reason_code=reasons.FILE_MISSING)
        return

    handoff = handoffs[inbox] if inbox is not None else None
    settings = client.settings()
    language_whitelist, keep_original = _parse_settings(settings)
    client.upsert_extra_step(extra.id, "in_progress")
    t0 = time.monotonic()
    try:
        placed = library.package_extra(
            extra, inputs, options=_with_settings(options, settings),
            language_whitelist=language_whitelist, keep_original_if_single=keep_original,
            track_languages=_track_languages(extra), handoff=handoff,
            gone=_gone_asked(extra.id, client))
    except library.TitleGone:
        _removed(extra.id)
        return
    except NotReady:
        raise
    except Exception as e:
        check(e, _built_in(extra))
        log.exception("packager.extra.failed", extra_id=extra.id,
                      error=mounts.as_names(str(e))[:300])
        _run_failed(extra.id, client, str(e), reason_code=_run_code(e, effective_path))
        return
    seconds = round(time.monotonic() - t0, 2)

    payload = library.extra_payload(extra.id, lib, placed, _source_block(inputs, extra.path))
    details = _details(placed.package, seconds, placed.stereo,
                       library.missing_of(Path(lib.staging_dir)),
                       library.lacks_of(Path(lib.staging_dir)))
    # An extra in place already may be of an earlier encode: the handoff goes
    # only where the run that built it says it was made from this one.
    packaged = library.packaged_handoff(lib.staging_dir, handoff)

    def finish(_handed: Handover) -> None:
        library.finish(lib.staging_dir, inbox, packaged)
        log.info("packager.extra.done", extra_id=extra.id, kind=extra.kind, details=details,
                 package_id=placed.package.get("packageId"),
                 reported_again=placed.reported_again or None)

    _extra_result(extra.id, client, lambda: client.extra_packaging_complete_v2(
        extra.id, payload, **spelling(extra)), details, finish)()


def _extra_alive(extra_id: str, client: KatalogClient, first: bool) -> tuple[str, bool]:
    """worker._item_alive for an extra, by its state. A report moves an extra
    of any state to `packaging`, so none is made for one in another."""
    extra = client.get_extra(extra_id)
    return reported("gone" if extra is None or extra.removed else extra.state,
                    "transcoded" if first else None, "packaging",
                    partial(client.upsert_extra_step, extra_id, "in_progress"))


def _handle_extra(
    extra_id: str,
    envelope: dict[str, Any],
    client: KatalogClient,
    options: PackageOptions | None = None,
    *,
    runs: apart.Runs | None = None,
) -> None:
    """Resolve, guard and package one extra. The packaging body attributes
    its own errors to the package step; this wrapper owns the resolve and
    the guards. The caller commits, except on Unavailable and Unrecorded
    (worker.Messages)."""
    retry = is_retry(envelope)
    extra = client.get_extra(extra_id)
    if extra is None:
        log.info("packager.extra.unresolved", extra_id=extra_id, retry=retry)
        return
    if extra.removed:
        log.info("packager.extra.removed_skip", extra_id=extra_id)
        return
    if extra.state == MISSING_STATE:
        log.info("packager.extra.missing_skip", extra_id=extra_id, path=extra.path)
        return
    if extra.state in FINISHED_STATES:
        if retry:
            # The catalog took a slow run for dead and sent the trigger
            # again; the run finished since.
            log.info("packager.extra.retry.already_finished", extra_id=extra_id,
                     state=extra.state)
        else:
            log.info("packager.extra.already_done", extra_id=extra_id, state=extra.state)
        return
    if extra.state in ENCODED_AGAIN_STATES:
        log.info("packager.extra.stale_handover", extra_id=extra_id, state=extra.state,
                 retry=retry)
        return
    if extra.storage is not None and storages.current is None:
        # On a storage of several: in a process of its own (apart.py).
        job = apart.Job("extra", extra.storage, client.made_from, extra_id, envelope=envelope,
                        options=options)
        (runs or apart.Runs()).work(job, partial(_waits, extra_id, client, storages.WAITS_AWAY))
        return
    try:
        _process_extra(extra, envelope, client, options)
    except storages.NoRoom:
        _waits(extra_id, client, storages.WAITS_NO_ROOM)


def _waits(extra_id: str, client: KatalogClient, reason: str) -> None:
    """worker._waits for an extra."""
    def unfinished() -> bool:
        extra = client.get_extra(extra_id)
        return extra is None or extra.state not in FINISHED_STATES

    log.warning("packager.extra.waits", extra_id=extra_id, waits_for=reason)
    unless_finished(unfinished, partial(client.upsert_extra_step, extra_id, "pending",
                                        details=f"waits_for={reason}"))


def run_extras_worker(
    client: KatalogClient,
    brokers: str,
    group_id: str,
    consume_topic: str,
    security_protocol: str,
    error_sleep: float,
    stop: threading.Event,
    options: PackageOptions | None = None,
) -> None:
    """Blocking consume loop for the extras, the twin of the item loop
    (worker.run_worker): one message at a time, the offset committed only
    once the extra is fully processed (or definitively skipped or
    failed) and the catalog has what became of it, so a crash mid-run
    packages it again. Exits when `stop` is set."""
    consumer = build_consumer(
        brokers=brokers,
        group_id=group_id,
        security_protocol=security_protocol,
    )
    consumer.subscribe([consume_topic])
    client.pause = stop.wait
    log.info(
        "packager.extra.consumer.start",
        brokers=brokers,
        group_id=group_id,
        topic=consume_topic,
        security_protocol=security_protocol,
    )
    messages = Messages(consumer, stop, "packager.extra")
    try:
        while not stop.is_set():
            try:
                msg = consumer.poll(_POLL_TIMEOUT_SECONDS)
            except Exception as e:
                # Transient broker / client error — back off, then retry.
                log.exception("packager.extra.consumer.poll_failed", error=str(e)[:300])
                stop.wait(error_sleep)
                continue

            if msg is None:
                continue
            if msg.error():
                log.warning("packager.extra.consumer.msg_error", error=str(msg.error()))
                continue

            raw = msg.value()
            extra_id = parse_extra_id(raw)
            if extra_id is None:
                # Malformed / no extraId: commit + skip so a poison message
                # can't wedge the partition.
                log.warning("packager.extra.malformed", value=str(raw)[:200])
                consumer.commit(message=msg)
                continue

            def failed(reason: str, *, reason_code: str, extra_id: str = extra_id) -> None:
                client.upsert_extra_step(extra_id, "failed", error=reason, reason_code=reason_code)

            messages.handle(
                msg, partial(_handle_extra, extra_id, parse_envelope(raw), client, options,
                             runs=messages.runs),
                failed, partial(_extra_alive, extra_id, client), extra_id=extra_id)
    finally:
        messages.runs.close()
        consumer.close()
        log.info("packager.extra.consumer.stopped")
