"""HTTP client for the katalog Spring app.

Calls in scope for the packager (a PURE Kafka consumer — it no longer
polls a claim endpoint; the itemId arrives on the
`stube.catalog.item.transcoded` topic):
  * `GET  /api/analyze/items/{id}` — fetch the full item detail from
    the itemId carried on the Kafka event (the event carries only the
    id; the client never trusts a payload-supplied path).
  * `GET  /api/analyze/items/{id}/steps` — read the current step
    statuses for the idempotency guard (skip work if package has
    already finished).
  * `PUT  /api/analyze/items/{id}/steps/package` — flip the step to
    in_progress / done / failed as the worker progresses
    (`steps/takein` for a takein job of the library v2 layout). A
    failure of any kind is recorded there, on the step it belongs to.
  * `POST /api/items/{id}/packaging-complete` — mirror the on-disk
    manifest into the catalog DB after a successful package, with a
    `source` block (codec, width, height, durationMs, bitRate) the
    catalog keeps as the title's source asset.

The extras mode (extras.py) makes the same kinds of call for an extra
of a title — a trailer, a featurette — which the catalog keeps and the
packager packages apart from its title:
  * `GET  /api/analyze/extras/{id}` — the extra's worker record (its
    title, parent, kind, source path and state). 404 when the catalog
    doesn't know it or has removed it.
  * `PUT  /api/analyze/extras/{id}/steps/package` — the extra's
    package step, with the body an item's step takes.
  * `POST /api/extras/{id}/packaging-complete` — the manifest (and the
    source block) of the extra's package, which makes it playable.

And one call of its own (rules.py): `PUT /api/analyze/rules/packager`,
the rules this packager runs with, at its start and every ten minutes.

When the catalog runs the library v2 layout, both worker records carry a
`library` block (the title's folders in the library tree, below) and the
two packaging-complete calls take the v2 payload instead, which the
catalog must take (a 2xx) before the step is done (library.py).

Every call asks for names (mounts.ASK), and a worker record that answers
with them is turned into this container's paths as it is read, here: the
fields of ITEM_PLACES and EXTRA_PLACES.

A read the catalog cannot answer raises Unavailable, and a result it has
not taken Unrecorded: the consumer loops (worker.Messages) leave the
message uncommitted and ask, or send, again.

Token refresh on 401 is handled here so the worker loop stays
straightforward. Pattern is mirrored from katalog-analyzer; the two
clients are intentionally parallel so anyone reading both sees the same
shape.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

import httpx
import structlog

from . import libv2_records as rec
from . import mounts, names, reasons
from . import storage as storages

log = structlog.get_logger(__name__)

# The fields of a worker record that hold a place, a full path or a file's
# name (mounts.read), and those of them whose files a run opens: what is not
# made yet (a staging or a version folder) is not asked of the disk.
# library.source.libraryPath, build.originalName and original.name are no
# places.
ITEM_PLACES = ("path", "subtitleFiles.*.path", "library.root", "library.storage.root",
               "library.itemDir", "library.source.recordDir", "library.inboxDir",
               "library.build.stagingDir", "library.build.versionDir", "library.current.dir")
ITEM_OPENED = ("path", "subtitleFiles.*.path", "library.itemDir", "library.inboxDir")
EXTRA_PLACES = ("path", "library.storage.root", "library.itemDir", "library.inboxDir",
                "library.stagingDir", "library.extraDir")
EXTRA_OPENED = ("path", "library.itemDir", "library.inboxDir")

# Keycloak default for client_credentials is 300 s; refresh 30 s ahead
# so we never send a token within seconds of expiry.
TOKEN_REFRESH_LEAD_SECONDS = 30

# How long the catalog may take to answer a packaging-complete. It looks at
# every file of a package-store package in the request: a long title in many
# renditions has tens of thousands of segments, and a call given up before the
# answer is cancelled there and starts again with the next one, without end.
# 70,000 files at 8 ms each, a share with cold caches; far below the two hours
# of silence after which the catalog takes a run for dead.
PACKAGING_COMPLETE_SECONDS = 600.0

# Statuses that say nothing about the title asked for: the catalog takes no
# call from this worker (401, 403), or none just now (408, 429).
AWAY_STATUSES = frozenset({401, 403, 408, 429})


class Unavailable(Exception):
    """The catalog cannot answer a read: it is not reached, does not answer
    in time, answers 5xx or one of AWAY_STATUSES, or what nothing can be
    read from; no token can be had, whatever its endpoint says. Nothing is
    known about the work then, so its message must not be committed. A
    catalog's other 4xx is not this (Refused).

    `limited`: the catalog answered, and it may be this one title it cannot
    answer for (a plain 500, an answer that cannot be read), so the loops
    do not wait for it for ever."""

    def __init__(self, reason: str, *, limited: bool = False) -> None:
        super().__init__(reason)
        # The error's class name or the status: never an address.
        self.reason = reason
        self.limited = limited


class NoToken(Exception):
    """No token can be had, or none that a call can carry, whatever its
    endpoint says, or the client is closed: an outage, as a catalog that is
    not reached."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# What a call meets that got no answer of the catalog's. Any other exception
# is this packager's own (a body that can't be encoded, an address that can't
# be written): asking again meets it again, so it never waits.
NO_ANSWER = (httpx.RequestError, NoToken)


class Refused(Exception):
    """The catalog answers a read with a 4xx that asking again won't change:
    the title fails with it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Unrecorded(Exception):
    """The catalog has not taken what became of a title, so its message must
    not be committed, and nothing that follows from it may happen. `again`
    sends it again, with what is to follow, and redoes nothing else.

    `failure`: the record says the title failed (`error`: with what).
    `limited`: it met a plain 500, and is waited for as long as a read that
    does. A failure is given up then only once `left_running` answers True:
    the catalog has taken that the step runs, and retries a step it hears
    nothing more of."""

    def __init__(self, reason: str, again: Callable[[], object], *, failure: bool,
                 limited: bool = False, error: str | None = None,
                 left_running: Callable[[], bool] = lambda: False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.again = again
        self.failure = failure
        self.limited = limited
        self.error = error
        self.left_running = left_running


# ---------------------------------------------------------- the library block
#
# A worker record carries a `library` block when the catalog's setting
# library.layout is v2 (contract platform-library/1): the folders of the
# title's record in the library tree, which the packager writes into
# (library.py), and the version it builds, how (its mode) and under which
# name its original goes into it. Without the block the packager works as
# it always has, into the package store. Every path and name in it is the
# catalog's: the packager never works one out itself.

LIBRARY_CONTRACT = 1

# What a run of a version does (library.build.mode), as the catalog decides
# it: `establish` builds a source's first version, its package and its
# original; `takein` a version that keeps its original and has no package;
# `add` builds the package of a version that holds only its original;
# `repackage` a new version of a source whose version has a package, with
# no original. A record without a mode is a run as before the catalog knew
# them, which builds as `repackage` does.
ESTABLISH, TAKEIN, ADD, REPACKAGE = "establish", "takein", "add", "repackage"
BUILD_MODES = (ESTABLISH, TAKEIN, ADD, REPACKAGE)
# The modes that rename the original into the version folder they build.
MOVES_ORIGINAL = frozenset({ESTABLISH, TAKEIN})

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_QH1 = re.compile(r"sha256:[0-9a-f]{64}")


class LibraryRecordError(ValueError):
    """A library block the packager can't work from: the step fails with
    this message. A record that carries a library block is never packaged
    into the package store instead."""


@dataclass(frozen=True)
class LibrarySource:
    """library.source: the original this run packages, as the catalog
    recorded it at its arrival."""
    source_id: str
    # Whether sources/<sourceId>/ is in the record already (an earlier
    # version of the same original wrote it).
    recorded: bool
    record_dir: str           # <itemDir>/sources/<sourceId>
    library_path: str         # relative to the arrivals root
    size_bytes: int | None
    qh1: str | None
    # For a file that holds several episodes, the item ids of those it
    # holds, in episode order, this item — their holder — first, as the
    # catalog linked them; empty for a file of one episode.
    covers: tuple[str, ...] = ()


@dataclass(frozen=True)
class LibraryBuild:
    """library.build: the version this run builds. Its id stays the same
    across retries until a package for it is recorded complete. For an
    `add`, the version folder is the one there already, which holds the
    original."""
    version_id: str
    staging_dir: str          # <workRoot>/staging/<versionId>
    version_dir: str          # <itemDir>/versions/<versionId>
    created_by: str
    chapters: list[dict[str, Any]]
    chapters_from: str | None
    segments: list[dict[str, Any]]
    # One of BUILD_MODES; None in a record from before the catalog named one.
    mode: str | None = None
    # The name the original gets in the version folder (original.mkv), for
    # a mode that renames it there (MOVES_ORIGINAL); None for the others.
    original_name: str | None = None
    # versionDir as the record names it, where it holds names: what goes back
    # to the catalog. None where it holds full paths.
    version_name: str | None = None


@dataclass(frozen=True)
class ItemLibrary:
    """An item's library block (GET /api/analyze/items/{id})."""
    root: str
    item_dir: str
    inbox_dir: str            # the transcoder's handoff
    source: LibrarySource
    build: LibraryBuild
    # The item's complete version, {"versionId", "dir"}, or None.
    current: dict[str, Any] | None = None
    # The storage its folders are on, of several; None with one.
    storage: storages.Storage | None = None


@dataclass(frozen=True)
class ExtraLibrary:
    """An extra's library block (GET /api/analyze/extras/{id})."""
    item_dir: str             # its title's folder
    inbox_dir: str
    staging_dir: str          # <workRoot>/staging/extra-<extraId>
    extra_dir: str            # <itemDir>/extras/<extraId>
    recorded: bool
    # What extra.json takes from the catalog: kind, title, localizedTitles,
    # language, seasonNumber, origin, createdAt, createdBy.
    record: dict[str, Any]
    # The file the package is made from, {name, sizeBytes, qh1}, as the
    # catalog took it in; None when the record names none.
    original: dict[str, Any] | None = None
    # As an item's.
    storage: storages.Storage | None = None


@dataclass(frozen=True)
class Handover:
    """The catalog's answer to a packaging-complete: `taken` for a 2xx;
    else it refused the package for good, `status` and `error` saying why.
    No answer, and one that says nothing of the package, is no Handover:
    Unrecorded."""
    taken: bool
    status: int
    answer: dict[str, Any]
    error: str | None


def _block(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LibraryRecordError(f"worker record: {where} is not an object")
    return raw


def _contract(lib: dict[str, Any]) -> None:
    contract = lib.get("contract")
    if contract != LIBRARY_CONTRACT or isinstance(contract, bool):
        raise LibraryRecordError(
            f"worker record: library contract {contract!r} is not supported "
            f"(this packager writes contract {LIBRARY_CONTRACT})")


def _abs_path(obj: dict[str, Any], key: str, where: str) -> str:
    """An absolute, normalised path: no '..', no '//', no trailing '/'."""
    value = obj.get(key)
    if not isinstance(value, str) or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise LibraryRecordError(f"worker record: {where}.{key} is not an absolute path: {value!r}")
    return value


def _uuid(obj: dict[str, Any], key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise LibraryRecordError(
            f"worker record: {where}.{key} is not a lower-case UUID: {value!r}")
    return value


def _size(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LibraryRecordError(f"worker record: {where} is not a size: {value!r}")
    return value


def _qh1(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _QH1.fullmatch(value):
        raise LibraryRecordError(f"worker record: {where} is not sha256:<hex>: {value!r}")
    return value


def _in(path: str, folder: str, name: str, where: str) -> None:
    """The record's own rule for a folder (contract section 2.1), checked,
    never applied: the packager renames into these folders, so one the rule
    doesn't give is refused rather than written."""
    want = os.path.join(folder, name)
    if path != want:
        raise LibraryRecordError(f"worker record: {where} {path} is not {want}")


def _storage(lib: dict[str, Any], **folders: str) -> storages.Storage | None:
    """library.storage, with several storages: where the run reads the mark
    before it writes anything, and what every folder it writes in is on."""
    raw = lib.get("storage")
    if raw is None:
        return None
    try:
        storage = storages.parse(raw)
    except ValueError as e:
        raise LibraryRecordError(f"worker record: library.storage {e}") from None
    for key, path in folders.items():
        if not storage.holds(path):
            raise LibraryRecordError(
                f"worker record: library.{key} {path} is not on its storage, {storage.root}")
    return storage


def _marks(value: Any, where: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise LibraryRecordError(f"worker record: {where} is not a list")
    return [m for m in value if isinstance(m, dict)]


def _mode(value: Any) -> str | None:
    if value is None or value in BUILD_MODES:
        return value
    raise LibraryRecordError(f"worker record: library.build.mode is not one of "
                             f"{', '.join(BUILD_MODES)}: {value!r}")


def _original_name(value: Any) -> str:
    """The name the catalog gives the original in its version folder,
    checked by the record logic's own rule (original.<ext>, or
    original-<n>.<ext> for a part of a version split into several), never
    made up: the packager renames the original to it."""
    if not isinstance(value, str) or not rec.ORIGINAL_NAME_RE.fullmatch(value):
        raise LibraryRecordError(f"worker record: library.build.originalName is not the name "
                                 f"of an original in its version folder (original.<ext>): "
                                 f"{value!r}")
    return value


def _covers(value: Any, item_id: str, item_type: str | None) -> tuple[str, ...]:
    """library.source.covers: the episodes a file of several holds, by
    their item ids — lower-case UUIDs, each once, the item's own first, as
    its holder; only an episode's file covers any. None or none at all
    for a file of one episode."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise LibraryRecordError(f"worker record: library.source.covers is not a list: {value!r}")
    bad = [c for c in value if not isinstance(c, str) or not _UUID.fullmatch(c)]
    if bad:
        raise LibraryRecordError(f"worker record: library.source.covers names {bad[0]!r}, which "
                                 f"is not an episode's id (a lower-case UUID)")
    if len(set(value)) != len(value):
        raise LibraryRecordError(f"worker record: library.source.covers names an episode more "
                                 f"than once: {value!r}")
    if value and value[0] != item_id:
        raise LibraryRecordError(f"worker record: library.source.covers begins with {value[0]}, "
                                 f"not with this item, {item_id}: a file's holder is listed first")
    if value and item_type not in (None, "episode"):
        raise LibraryRecordError(f"worker record: library.source.covers names episodes, and the "
                                 f"file of a {item_type} holds none")
    return tuple(value)


def parse_item_library(raw: Any, item_id: str, item_type: str | None = None) -> ItemLibrary:
    """The library block of item `item_id`'s record (of `item_type`, when
    it is known). Raises LibraryRecordError when it can't be worked from —
    and with the catalog's own words when it says the item can't be
    recorded yet (`blocked`)."""
    lib = _block(raw, "library")
    _contract(lib)
    blocked = lib.get("blocked")
    if blocked is not None:
        if not isinstance(blocked, str) or not blocked.strip():
            raise LibraryRecordError(f"worker record: library.blocked is not a reason: {blocked!r}")
        raise LibraryRecordError(blocked.strip())
    root = _abs_path(lib, "root", "library")
    item_dir = _abs_path(lib, "itemDir", "library")
    if not item_dir.startswith(root.rstrip("/") + "/"):
        raise LibraryRecordError(f"worker record: library.itemDir {item_dir} is not under {root}")
    src = _block(lib.get("source"), "library.source")
    source = LibrarySource(
        source_id=_uuid(src, "sourceId", "library.source"),
        recorded=src.get("recorded") is True,
        record_dir=_abs_path(src, "recordDir", "library.source"),
        library_path=src.get("libraryPath") if isinstance(src.get("libraryPath"), str) else "",
        size_bytes=_size(src.get("sizeBytes"), "library.source.sizeBytes"),
        qh1=_qh1(src.get("qh1"), "library.source.qh1"),
        covers=_covers(src.get("covers"), item_id, item_type),
    )
    _in(source.record_dir, os.path.join(item_dir, "sources"), source.source_id,
        "library.source.recordDir")
    b = _block(lib.get("build"), "library.build")
    chapters_from = b.get("chaptersFrom")
    mode = _mode(b.get("mode"))
    build = LibraryBuild(
        version_id=_uuid(b, "versionId", "library.build"),
        staging_dir=_abs_path(b, "stagingDir", "library.build"),
        version_dir=_abs_path(b, "versionDir", "library.build"),
        created_by=b["createdBy"] if isinstance(b.get("createdBy"), str) else "",
        chapters=_marks(b.get("chapters"), "library.build.chapters"),
        chapters_from=chapters_from if isinstance(chapters_from, str) else None,
        segments=_marks(b.get("segments"), "library.build.segments"),
        mode=mode,
        original_name=_original_name(b.get("originalName")) if mode in MOVES_ORIGINAL else None,
    )
    _in(build.version_dir, os.path.join(item_dir, "versions"), build.version_id,
        "library.build.versionDir")
    _in(build.staging_dir, os.path.dirname(build.staging_dir), build.version_id,
        "library.build.stagingDir")
    current = lib.get("current")
    inbox_dir = _abs_path(lib, "inboxDir", "library")
    return ItemLibrary(
        root=root, item_dir=item_dir,
        inbox_dir=inbox_dir,
        source=source, build=build,
        current=current if isinstance(current, dict) else None,
        storage=_storage(lib, itemDir=item_dir, inboxDir=inbox_dir,
                         **{"build.stagingDir": build.staging_dir}),
    )


def parse_extra_library(raw: Any, extra_id: str) -> ExtraLibrary:
    """An extra record's library block, for the extra `extra_id`. Raises
    LibraryRecordError when it can't be worked from."""
    lib = _block(raw, "library")
    _contract(lib)
    item_dir = _abs_path(lib, "itemDir", "library")
    staging_dir = _abs_path(lib, "stagingDir", "library")
    extra_dir = _abs_path(lib, "extraDir", "library")
    _in(extra_dir, os.path.join(item_dir, "extras"), extra_id, "library.extraDir")
    _in(staging_dir, os.path.dirname(staging_dir), f"extra-{extra_id}", "library.stagingDir")
    original = lib.get("original")
    if original is not None:
        original = _block(original, "library.original")
        _size(original.get("sizeBytes"), "library.original.sizeBytes")
        _qh1(original.get("qh1"), "library.original.qh1")
    inbox_dir = _abs_path(lib, "inboxDir", "library")
    return ExtraLibrary(
        item_dir=item_dir,
        inbox_dir=inbox_dir,
        staging_dir=staging_dir,
        extra_dir=extra_dir,
        recorded=lib.get("recorded") is True,
        record=_block(lib.get("record"), "library.record"),
        original=original,
        storage=_storage(lib, itemDir=item_dir, inboxDir=inbox_dir, stagingDir=staging_dir),
    )


@dataclass
class ClaimedItem:
    id: str
    type: str
    title: str
    year: int | None
    duration_ms: int | None
    path: str
    # Episode coordinates + parent series title — only populated when
    # type=='episode'. The packager writes them into the manifest so
    # an episode package is self-describing ("Ghosts S01E03 Spies")
    # even if the catalog DB is lost. Series TMDB ID is also surfaced
    # so the operator can re-fetch all metadata from TMDB later.
    season_number: int | None = None
    episode_number: int | None = None
    series_title: str | None = None
    series_tmdb_id: str | None = None
    movie_tmdb_id: str | None = None
    # The catalog's language for a track where it knows better than the
    # file's tag: [{"kind": "audio" | "subtitle", "ordinal": 0,
    # "language": "eng"}], `ordinal` counting the source's tracks of that
    # kind in ffprobe order. Passed on as sent; package_item checks every
    # entry. Empty when the record has none.
    track_languages: list[dict[str, Any]] = field(default_factory=list)
    # Subtitle files next to the source: [{"path": "/abs/movie.en.srt",
    # "language": "eng", "label": "English", "forced": false}], with the
    # catalog's id of each ("id") in a library v2 record. Passed on as
    # sent, like track_languages.
    subtitle_files: list[dict[str, Any]] = field(default_factory=list)
    # The catalog could not tell the subtitle files and left them out of this
    # record, for a worker that reads none: nothing is packaged or taken in
    # from it (worker._told).
    subtitle_files_withheld: bool = False
    # The library block (v2): None in a record without one, which packages
    # into the package store as always. library_error says why a record's
    # block can't be worked from (or the catalog's `blocked`); the step then
    # fails with it.
    library: ItemLibrary | None = None
    library_error: str | None = None
    # Of a record that holds names: why one of them can't be used here (then
    # no path of it is opened, and library is None), the names to check on the
    # disk before a run (mounts.check), and the record's build mode.
    fault: names.NameFault | None = None
    opened: tuple[str, ...] = ()
    mode: str | None = None
    # Whether the record held names: its hand-over then asks how the catalog
    # spells a place now (_spelled).
    named: bool = False

    @property
    def storage(self) -> storages.Storage | None:
        """The storage its folders are on, of several."""
        return self.library.storage if self.library is not None else None

    @property
    def tmdb_id(self) -> str | None:
        """The single TMDB ID applicable to this item's media type —
        the series ID for episodes, the movie ID for movies."""
        if self.type == "episode":
            return self.series_tmdb_id
        return self.movie_tmdb_id

    @classmethod
    def from_json(cls, body: dict[str, Any], record: mounts.Record | None = None) -> ClaimedItem:
        """`record`: the answer `body` as mounts.read it, its places this
        container's paths; None reads the body as it is."""
        sent = body.get("library")
        if record is not None:
            body = record.body
        fault = record.fault if record is not None else None
        library, library_error = None, None
        if body.get("library") is not None and fault is None:
            try:
                library = parse_item_library(body["library"], body["id"], body.get("type"))
            except LibraryRecordError as e:
                library_error = str(e)
        if library is not None and record is not None and record.named:
            library = replace(library, build=replace(
                library.build, version_name=_name(sent["build"]["versionDir"])))
        build = sent.get("build") if isinstance(sent, dict) else None
        return cls(
            id=body["id"],
            type=body["type"],
            title=body.get("title") or "",
            year=body.get("year"),
            duration_ms=body.get("durationMs"),
            path=body["path"],
            season_number=body.get("seasonNumber"),
            episode_number=body.get("episodeNumber"),
            series_title=body.get("seriesTitle") or None,
            series_tmdb_id=body.get("seriesTmdbId"),
            movie_tmdb_id=body.get("movieTmdbId"),
            track_languages=_objects(body.get("trackLanguages")),
            subtitle_files=_objects(body.get("subtitleFiles")),
            subtitle_files_withheld=body.get("subtitleFilesWithheld") is True,
            library=library,
            library_error=library_error,
            fault=fault,
            opened=record.opened if record is not None else (),
            mode=build.get("mode") if isinstance(build, dict) else None,
            named=record is not None and record.named,
        )


def _name(value: str) -> str | None:
    """A place as the record names it, which a run's sentinel keeps beside the
    path: None for a full path."""
    return None if value.startswith("/") else value


def spelling(title: ClaimedItem | ClaimedExtra) -> dict[str, str]:
    """What the v2 hand-over of a title whose record held names takes beside its
    payload (packaging_complete_v2); nothing for one that held full paths."""
    if not title.named or title.library is None:
        return {}
    return {"item_dir": title.library.item_dir}


def _under(payload: dict[str, Any], item_dir: str, theirs: str) -> dict[str, Any]:
    """A hand-over's places (versionDir, extraDir, original.path), which lie under
    its title's folder `item_dir`, under `theirs`, that folder as the catalog
    spells it."""
    def turned(path: str) -> str:
        return theirs + path[len(item_dir):] if path.startswith(item_dir + "/") else path

    out = dict(payload)
    for key in ("versionDir", "extraDir"):
        if key in out:
            out[key] = turned(out[key])
    if "original" in out:
        out["original"] = {**out["original"], "path": turned(out["original"]["path"])}
    return out


def _named_of(body: Any, headers: Mapping[str, str]) -> bool:
    """Whether an answer says the catalog speaks names."""
    return mounts.read(body, headers, ()).named


def _refuses(code: int) -> bool:
    """Whether an answer refuses for good what was sent: a 4xx, but for those
    that say the catalog takes no call (AWAY_STATUSES)."""
    return 400 <= code < 500 and code not in AWAY_STATUSES


def _says_gone(resp: httpx.Response, words: str) -> bool:
    """Whether an answer says the catalog knows the title, or the extra, no
    longer: a 404 in its own `words`, which name it ("no such item: <id>",
    "no such extra: <id>"). A 404 with other words, or none, says no such
    thing: a proxy answers so too, or a wrong address."""
    if resp.status_code != 404:
        return False
    try:
        return resp.json()["error"] == words
    except (ValueError, KeyError, TypeError):
        return False


def _waits_for(resp: httpx.Response) -> str | None:
    """What a 503 says the title waits for: its storage is away, or has no
    room. None for any other."""
    try:
        reason = resp.json()["reason"]
    except (ValueError, KeyError, TypeError):
        return None
    return reason if isinstance(reason, str) and reason in storages.WAITS else None


def _sendable(text: str) -> str:
    """`text` as JSON can carry it: a file name that is no UTF-8 is read with
    lone surrogates, which are written as their escapes."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _reason(e: Exception) -> str:
    """Why a call got no answer: the token endpoint's status, else the
    error's class name. Never an address."""
    if isinstance(e, NoToken):
        return e.reason
    if isinstance(e, httpx.HTTPStatusError):
        return f"http {e.response.status_code}"
    return type(e).__name__


def _steps_of(body: Any) -> dict[str, str]:
    """{step: status} of a step list's answer; raises when it holds none."""
    return {str(k): str(v) for k, v in body["steps"].items()}


def _settings_of(body: Any) -> dict[str, str]:
    """{key: valueText} of the settings' answer; raises when it is no
    object."""
    return {k: (v.get("valueText") or "") for k, v in body.items() if isinstance(v, dict)}


def _objects(value: Any) -> list[dict[str, Any]]:
    """The JSON objects of an optional list field; [] when it is absent,
    null or not a list."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


@dataclass
class ClaimedExtra:
    """One extra of a title (a trailer, a featurette), as its worker
    record names it: its own source file, packaged on its own, never
    inside its title's package."""
    id: str
    parent_id: str
    kind: str
    title: str
    path: str
    state: str
    parent_title: str = ""
    # What the extra speaks, as the catalog names it (BCP 47 or ISO
    # 639-2, "en", "zxx"); empty when it names none.
    language: str = ""
    # The catalog answers 404 for a removed extra; a record that says it
    # was removed all the same is treated as gone.
    removed: bool = False
    # The library block (v2), as an item's: None without one; why one
    # can't be worked from in library_error.
    library: ExtraLibrary | None = None
    library_error: str | None = None
    # As an item's.
    fault: names.NameFault | None = None
    opened: tuple[str, ...] = ()
    named: bool = False

    @property
    def storage(self) -> storages.Storage | None:
        return self.library.storage if self.library is not None else None

    @classmethod
    def from_json(cls, extra_id: str, body: dict[str, Any],
                  record: mounts.Record | None = None) -> ClaimedExtra:
        """The record of `extra_id`, the id the request named: it names
        the extra's inbox and package folders. `record` as an item's."""
        if record is not None:
            body = record.body
        fault = record.fault if record is not None else None
        library, library_error = None, None
        if body.get("library") is not None and fault is None:
            try:
                library = parse_extra_library(body["library"], extra_id)
            except LibraryRecordError as e:
                library_error = str(e)
        return cls(
            id=extra_id,
            parent_id=str(body.get("parentId") or ""),
            kind=str(body.get("kind") or ""),
            title=str(body.get("title") or ""),
            path=str(body.get("path") or ""),
            state=str(body.get("state") or "").lower(),
            parent_title=str(body.get("parentTitle") or ""),
            language=str(body.get("language") or ""),
            removed=bool(body.get("removedAt") or body.get("removed")),
            library=library,
            library_error=library_error,
            fault=fault,
            opened=record.opened if record is not None else (),
            named=record is not None and record.named,
        )


class KatalogClient:
    def __init__(
        self,
        base_url: str,
        token_url: str,
        client_id: str,
        client_secret: str,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token_url = token_url
        # An address no call can use stops the start, instead of failing
        # every title.
        for url in (self._base, self._token_url):
            httpx.URL(url)
        # What a run's own process makes its client from (apart.py).
        self.made_from: dict[str, Any] = {
            "base_url": base_url, "token_url": token_url, "client_id": client_id,
            "client_secret": client_secret, "timeout_seconds": timeout_seconds}
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = httpx.Client(timeout=timeout_seconds)
        self._package_timeout = httpx.Timeout(timeout_seconds, read=PACKAGING_COMPLETE_SECONDS)
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        # How a run waits for the catalog while it holds what it built; True
        # once the packager stops. Its loop's stop signal's (worker, extras).
        self.pause: Callable[[float], bool] = threading.Event().wait

    def close(self) -> None:
        self._http.close()

    # ---------------------------------------------------------------- auth
    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires_at:
            return self._token
        resp = self._http.post(
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
        )
        resp.raise_for_status()
        body = resp.json()
        self._token = body["access_token"]
        ttl = int(body.get("expires_in", 60))
        self._token_expires_at = time.time() + ttl - TOKEN_REFRESH_LEAD_SECONDS
        log.debug("oidc.token_refreshed", expires_in=ttl)
        return self._token

    def _headers(self) -> dict[str, str]:
        try:
            token = self._ensure_token()
            token.encode("ascii")        # as a header carries it
        except Exception as e:
            raise NoToken(_reason(e)) from e
        return {"Authorization": f"Bearer {token}", **mounts.ASK}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self._base}{path}"
        for attempt in range(2):
            headers = self._headers()
            try:
                resp = self._http.request(method, url, headers=headers, **kwargs)
            except RuntimeError as e:
                if self._http.is_closed:     # the packager stops: no title's fault
                    raise NoToken("closed") from e
                raise
            if resp.status_code == 401 and attempt == 0:
                # Token revoked or rotated; refresh and retry once.
                self._token = None
                self._token_expires_at = 0
                continue
            return resp
        return resp  # type: ignore[return-value]

    def _read(self, path: str, parse: Callable[..., Any], *, headed: bool = False) -> Any:
        """A GET the worker's next step depends on: parse(its JSON), with the
        answer's headers too where `headed`, None for
        a 404. Raises Unavailable when no token can be had, no answer comes,
        it is a 5xx or one of AWAY_STATUSES, or it cannot be read, and
        Refused for any other status that is no 2xx."""
        try:
            resp = self._request("GET", path)
        except NO_ANSWER as e:
            raise Unavailable(_reason(e), limited=isinstance(e, httpx.DecodingError)) from e
        code = resp.status_code
        if code == 404:
            return None
        if code == 503 and (waits := _waits_for(resp)) is not None:
            raise storages.Waits(waits)
        if code >= 500 or code in AWAY_STATUSES:
            raise Unavailable(f"http {code}", limited=code == 500)
        if not 200 <= code < 300:
            raise Refused(f"http {code}")
        try:
            return parse(resp.json(), resp.headers) if headed else parse(resp.json())
        except Exception as e:  # an answer nothing can be read from
            raise Unavailable(type(e).__name__, limited=True) from e

    # ------------------------------------------------------------ settings
    def settings(self) -> dict[str, str]:
        """Fetch the global key/value settings as a flat {key: valueText}
        map. Empty, and logged, only for a catalog without settings (404):
        the callers' own defaults are then the ones to package with. A
        failed read is not that. The package would get languages and a
        loudness nobody set, and nothing would make it again. Raises as
        _read."""
        settings = self._read("/api/settings", _settings_of)
        if settings is None:
            log.warning("settings.none", note="the catalog has no settings: the defaults are used")
            return {}
        return settings

    # -------------------------------------------------------------- items
    def get_item(self, item_id: str) -> ClaimedItem | None:
        """Fetch one item's full detail from the itemId carried on the
        Kafka event. The katalog endpoint returns the full shape
        {id,type,title,year,durationMs,path,seasonNumber,episodeNumber,
        seriesTitle,seriesTmdbId,movieTmdbId} — everything the packager
        writes into a self-describing manifest — and, optionally,
        trackLanguages and subtitleFiles. Returns None on 404 (the
        item was deleted between the transcoder producing the event and
        us consuming it) so the caller can commit + skip the message.
        Raises as _read."""
        def parse(body: Any, headers: Mapping[str, str]) -> ClaimedItem:
            return ClaimedItem.from_json(
                body, mounts.read(body, headers, ITEM_PLACES, ITEM_OPENED))

        return self._read(f"/api/analyze/items/{item_id}", parse, headed=True)

    # ------------------------------------------------------------- steps
    def get_steps(self, item_id: str) -> dict[str, str]:
        """Return the current status of every analyze step on `item_id`
        as a flat {step: status} map. Used by the consumer's idempotency
        guard: if `package` has already finished (done, not_applicable,
        skipped) we skip the (expensive) packaging work on a redelivered
        or retried event. A list that cannot be had is unknown, never
        empty: a finished package would be made again, from the original
        once its handoff is gone, and a stale handover taken for the one
        due. Raises as _read, and Refused for a 404 too."""
        steps = self._read(f"/api/analyze/items/{item_id}/steps", _steps_of)
        if steps is None:
            raise Refused("http 404")
        return steps

    def upsert_step(
        self,
        item_id: str,
        status: str,
        *,
        error: str | None = None,
        details: str | None = None,
        step: str = "package",
        reason_code: str | None = None,
    ) -> bool | None:
        """Move the package step — or `step`, the takein step of a takein
        job — to `status`. The endpoint is idempotent via ON CONFLICT
        (item_id, step). Whether the catalog recorded it. `in_progress` is
        best-effort: logged and swallowed, but for a title the catalog no
        longer knows, which is None. Any other status records what became
        of the title, and raises Unrecorded while the catalog has not taken
        it; False when it refuses it for good. A status that ends the run
        names its `reason_code`, any other none (reasons.check)."""
        return self._put_step(f"/api/analyze/items/{item_id}/steps/{step}", status, error, details,
                              reason_code, "package.step", item_id=item_id, step=step)

    def title_gone(self, item_id: str, *, step: str = "package") -> bool:
        """Whether the title was removed, asked right before a run puts what
        it built in place. Answers and raises as _gone."""
        return self._gone(f"/api/analyze/items/{item_id}/steps/{step}", f"no such item: {item_id}",
                          "package.step", item_id=item_id, step=step)

    def extra_gone(self, extra_id: str) -> bool:
        """title_gone for an extra, removed by itself or with its title."""
        return self._gone(f"/api/analyze/extras/{extra_id}/steps/package",
                          f"no such extra: {extra_id}", "package.extra_step", extra_id=extra_id)

    def _gone(self, path: str, words: str, event: str, **ids: str) -> bool:
        """Asked by a report that the run goes on, as at its start. True only
        for the catalog's own 404 for this one (_says_gone). False where it
        takes the report, or refuses it without saying that. Raises
        Unavailable where it can't be asked: no answer, no token, a 5xx, one
        of AWAY_STATUSES, or a 404 that is not in its words."""
        try:
            resp = self._request("PUT", path, json={"status": "in_progress"})
        except NO_ANSWER as e:
            raise Unavailable(_reason(e), limited=isinstance(e, httpx.DecodingError)) from e
        code = resp.status_code
        if 200 <= code < 300:
            return False
        log.warning(f"{event}.upsert_failed", **ids, status="in_progress", http=code,
                    body=resp.text[:300])
        if _says_gone(resp, words):
            return True
        if code == 404 or code >= 500 or code in AWAY_STATUSES:
            raise Unavailable(f"http {code}", limited=code == 500)
        return False

    def _put_step(self, path: str, status: str, error: str | None, details: str | None,
                  reason_code: str | None, event: str, **ids: str) -> bool | None:
        reasons.check(status, reason_code)
        body: dict[str, Any] = {"status": status}
        if reason_code is not None:
            body["reasonCode"] = reason_code
        if error is not None:
            body["error"] = mounts.as_names(_sendable(error))[:500]
        if details is not None:
            body["details"] = mounts.as_names(_sendable(details))
        failure = status == "failed"

        def again() -> bool:
            return self._put_step(path, status, error, details, reason_code, event, **ids)

        def unrecorded(reason: str, limited: bool) -> Unrecorded:
            def left_running() -> bool:
                return self._put_step(path, "in_progress", None, (
                    f"failed, but the catalog did not record it ({reason}): the packager's log "
                    f"says why"), None, event, **ids)

            return Unrecorded(reason, again, failure=failure, limited=limited,
                              error=body.get("error"), left_running=left_running)

        try:
            resp = self._request("PUT", path, json=body)
        except Exception as e:
            log.warning(f"{event}.upsert_exception", **ids, status=status, error=str(e)[:200])
            if status == "in_progress":
                return False
            if not isinstance(e, NO_ANSWER):
                raise
            raise unrecorded(_reason(e), isinstance(e, httpx.DecodingError)) from e
        code = resp.status_code
        if 200 <= code < 300:
            return True
        log.warning(f"{event}.upsert_failed", **ids, status=status, http=code,
                    body=resp.text[:300])
        if status == "in_progress" and _says_gone(resp, f"no such item: {ids.get('item_id')}"):
            return None
        if status == "in_progress" or _refuses(code):
            return False
        raise unrecorded(f"http {code}", code == 500)

    def packaging_complete(self, item_id: str, manifest: dict[str, Any]) -> Handover:
        """Tell katalog-app a package landed on disk so it can mirror
        the manifest into the catalog DB (PlaybackAssets codec/res/
        bitrate, packaged PlaybackAsset row, SubtitleAssets rows). The
        step is done only when this is taken; see _hand_over.

        Idempotent on the server side: the endpoint replaces the
        kind='packaged' row and the SubtitleAssets set, so retries
        from a re-deploy or pod restart converge to the same shape."""
        return self._hand_over(f"/api/items/{item_id}/packaging-complete", manifest,
                               item_id=item_id)

    def packaging_complete_v2(self, item_id: str, payload: dict[str, Any], *,
                              item_dir: str | None = None) -> Handover:
        """Hand the catalog a version the packager put in the library tree
        (contract section 2.5): the step is done only when this is taken,
        a 2xx. A 409 (a stale version: a re-encode started meanwhile) and a
        422 (a broken chain) are refusals. A version taken already gets the
        same answer again. item_dir: of a record that held names, its title's
        folder here (_spelled)."""
        spell = None if item_dir is None else partial(
            self._spelled, f"/api/analyze/items/{item_id}", item_dir, payload)
        return self._hand_over(f"/api/items/{item_id}/packaging-complete", payload,
                               spell=spell, item_id=item_id)

    def _spelled(self, record: str, item_dir: str,
                 payload: dict[str, Any]) -> dict[str, Any] | None:
        """`payload`, whose places lie under its title's folder `item_dir` here,
        with them as the catalog spells them now. Whether it takes names is asked
        of its settings, a question of no title and with no effect, whose answer
        has the header every answer has. A title's record asks more: with several
        storages the catalog then looks for the room of the title's running
        step, which a package that is made needs no longer, and holds the step
        where there is none. So the record is read only where the header is
        missing, a catalog rolled back during the run, for its own spelling of
        the folder. None when it knows the title no longer. Raises as _read."""
        if self._read("/api/settings", _named_of, headed=True):
            return _under(payload, item_dir, mounts.table().name(item_dir))

        def parse(body: Any, headers: Mapping[str, str]) -> tuple[bool, Any]:
            named = mounts.read(body, headers, ()).named
            lib = body.get("library")
            return named, lib.get("itemDir") if isinstance(lib, dict) else None

        got = self._read(record, parse, headed=True)
        if got is None:
            return None
        named, theirs = got
        if not isinstance(theirs, str) or theirs.startswith("/") == named:
            # A record with no folder of this form: this container's own, in the
            # answer's form.
            theirs = mounts.table().name(item_dir) if named else item_dir
        return _under(payload, item_dir, theirs)

    def _hand_over(self, path: str, payload: dict[str, Any], *,
                   spell: Callable[[], dict[str, Any] | None] | None = None,
                   **ids: str) -> Handover:
        """POST a package to the catalog: its Handover, taken or refused for
        good (a 4xx outside AWAY_STATUSES). Raises Unrecorded when it says
        neither. `spell`: what is sent instead of `payload`, asked for each
        time it is sent; the message waits while it can't be had."""
        def again() -> Handover:
            return self._hand_over(path, payload, spell=spell, **ids)

        sent: dict[str, Any] | None = payload
        if spell is not None:
            try:
                sent = spell()
            except (Unavailable, Refused, storages.Waits) as e:
                reason = str(getattr(e, "reason", e))
                log.warning("packaging_complete.form_unknown", **ids, reason=reason)
                raise Unrecorded(reason, again, failure=False,
                                 limited=getattr(e, "limited", False)) from e
            if sent is None:
                return Handover(False, 404, {}, "the catalog knows the title no longer")
        try:
            resp = self._request("POST", path, json=sent, timeout=self._package_timeout)
        except NO_ANSWER as e:
            log.warning("packaging_complete.exception", **ids, error=str(e)[:200])
            raise Unrecorded(_reason(e), again, failure=False,
                             limited=isinstance(e, httpx.DecodingError)) from e
        code = resp.status_code
        try:
            body = resp.json()
        except ValueError:
            body = None
        answer = body if isinstance(body, dict) else {}
        if 200 <= code < 300:
            return Handover(True, code, answer, None)
        log.warning("packaging_complete.refused", **ids, status=code, body=resp.text[:300])
        if _refuses(code):
            return Handover(False, code, answer,
                            f"the catalog answered {code}: {resp.text.strip()[:300]}")
        raise Unrecorded(f"http {code}", again, failure=False, limited=code == 500)

    # ------------------------------------------------------------- extras
    def get_extra(self, extra_id: str) -> ClaimedExtra | None:
        """Fetch one extra's worker record, from the extraId on a consumed
        `catalog.extra.transcoded` event: {id, type, parentId, parentType,
        parentTitle, kind, title, language, seasonNumber, path, state}.
        None when the catalog doesn't know the extra or has removed it
        (404): the extras loop then logs, commits and skips. Raises as
        _read."""
        def parse(body: Any, headers: Mapping[str, str]) -> ClaimedExtra:
            return ClaimedExtra.from_json(
                extra_id, body, mounts.read(body, headers, EXTRA_PLACES, EXTRA_OPENED))

        return self._read(f"/api/analyze/extras/{extra_id}", parse, headed=True)

    def upsert_extra_step(
        self,
        extra_id: str,
        status: str,
        *,
        error: str | None = None,
        details: str | None = None,
        reason_code: str | None = None,
    ) -> bool:
        """Move an extra's package step to `status` (in_progress, done or
        failed), with the body an item's step takes; the catalog moves the
        extra's state with it. Answers and raises as upsert_step."""
        return self._put_step(f"/api/analyze/extras/{extra_id}/steps/package", status, error,
                              details, reason_code, "package.extra_step", extra_id=extra_id)

    def extra_packaging_complete(self, extra_id: str, manifest: dict[str, Any]) -> Handover:
        """Hand the catalog an extra's package: its manifest, with the
        source block. The catalog records it (codec, size, peak bit rate,
        package size) and makes the extra playable, and answers {extraId,
        itemId, packaged, durationMs}: only its word makes an extra
        playable."""
        return self._hand_over(f"/api/extras/{extra_id}/packaging-complete", manifest,
                               extra_id=extra_id)

    def extra_packaging_complete_v2(self, extra_id: str, payload: dict[str, Any], *,
                                    item_dir: str | None = None) -> Handover:
        """Hand the catalog an extra the packager put in its title's
        extras/<extraId>/ (contract section 2.6). Taken only with a 2xx.
        item_dir as packaging_complete_v2's."""
        spell = None if item_dir is None else partial(
            self._spelled, f"/api/analyze/extras/{extra_id}", item_dir, payload)
        return self._hand_over(f"/api/extras/{extra_id}/packaging-complete", payload,
                               spell=spell, extra_id=extra_id)

    def put_rules(self, worker: str, payload: dict[str, Any]) -> httpx.Response:
        """Report the rules `worker` runs with (rules.py), and answer the
        catalog's response as it is: the reporter tells an older catalog's
        404 from a refusal. Raises on a transport error."""
        return self._request("PUT", f"/api/analyze/rules/{worker}", json=payload)
