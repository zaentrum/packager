"""Reading the transcoder's handoff (`_inbox/{itemId}/`).

Three shapes, newest first:

  * `renditions.json` (contract v1, written last by the transcoder): N
    video rungs. v0 carries every audio + subtitle track — from its
    `file` or, when `"file": null`, from the item's original source. All
    inbox files share one timeline (the source shifted by
    `timestampOffset`); `segmentSeconds` is the keyframe interval the
    rungs were encoded with.
  * `prepared.mkv` alone (an older transcoder): one rung.
  * nothing: package the original source (an HEVC source the
    transcoder had no reason to touch).

renditions.json names the file it was made from by its size and quick hash
(`source.sizeBytes`, `source.qh1`). One made from another file than the
title's is refused: its encodes are of the old file, and a `"file": null`
rung is read from the new one. (One exception, in library.handoff: on the v2
layout, one left in the package store's inbox is passed over.)

`soundLeftOut`, only where there are any, names the source's sound streams
that v0 does not carry, by ffprobe's stream index; packager.py holds it
against the original.

See the transcoder's README "Rendition contract" for the full schema.
"""

from __future__ import annotations

import errno
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from . import libv2_records as rec
from . import reasons
from .machine import missed

log = structlog.get_logger(__name__)

CONTRACT_FILE = "renditions.json"
PREPARED_FILE = "prepared.mkv"
SUPPORTED_VERSIONS = {1}

# The keys of the `source` block that name the file the handoff was made from.
MADE_FROM_KEYS = ("sizeBytes", "qh1")

# What gets a title's handoff made again: an item's, and an extra's, which has
# no re-encode.
REENCODE = "re-encode it"
PACKAGE_EXTRA = "package the extra again (packageExtra)"


class ContractError(RuntimeError):
    """renditions.json exists but can't be used (bad JSON, unknown
    version, v0 missing, made from another file). The package step fails
    with this message, its report names `reason_code` (reasons)."""

    def __init__(self, message: str, reason_code: str = reasons.OTHER) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class OtherFileError(ContractError):
    """renditions.json was made from another file than the title's. `differs`
    says how, without what to do about it."""

    def __init__(self, differs: str, remedy: str) -> None:
        super().__init__(f"{differs}: {remedy}")
        self.differs = differs


@dataclass(frozen=True)
class VideoInput:
    """One video rung to package."""
    id: str               # v0, v1, ... (the HLS rendition dir name)
    path: Path
    label: str = "source"
    # What made the rung's stream: "copy" for the original's own stream,
    # played as it is; an encoder's name ("h264_nvenc", "libx265") or
    # "transcoder" for an encode; None where nothing says (the manifest
    # then leaves it out). Only a "copy" is named "Original" downstream.
    encoder: str | None = "copy"
    # How the packager's remux treats this file's timestamps:
    #   "normalize" — ffmpeg default (shift to start at 0): the legacy path
    #   "keep"      — -copyts: already on the contract's shared timeline
    #   "offset"    — -copyts + -output_ts_offset: the ORIGINAL source,
    #                 moved onto the shared timeline
    timeline: str = "normalize"
    # What the handoff's list calls the rung (its id), whatever number the
    # package gives it; "" without a list.
    listed: str = ""


@dataclass(frozen=True)
class PackageInputs:
    video: list[VideoInput]
    kind: str                        # "contract" | "prepared" | "original"
    segment_seconds: int | None = None
    timestamp_offset: float = 0.0
    contract: dict[str, Any] = field(default_factory=dict)
    # How the file of a handoff that was passed over differs (OtherFileError);
    # "" when none was.
    passed_over: str = ""
    # The lower rungs the handoff lists whose file is not there, by the
    # list's names: what a package made from these inputs lacks.
    missing: tuple[str, ...] = ()
    # The source's sound streams, by index, that the handoff says v0 does not
    # carry (soundLeftOut).
    sound_left_out: tuple[int, ...] = ()

    @property
    def primary(self) -> VideoInput:
        """v0: the file that carries the audio and subtitle tracks."""
        return self.video[0]


def resolve_inputs(inbox: Path, original: str, remedy: str = REENCODE) -> PackageInputs:
    contract_path = inbox / CONTRACT_FILE
    if contract_path.exists():
        return _from_contract(contract_path, inbox, Path(original), remedy)
    prepared = inbox / PREPARED_FILE
    if prepared.exists():
        return PackageInputs(video=[VideoInput("v0", prepared, encoder="transcoder")],
                             kind="prepared")
    return PackageInputs(video=[VideoInput("v0", Path(original))], kind="original")


def check_made_from(source: object, original: Path, remedy: str = REENCODE) -> None:
    """Raise ContractError unless `original`, the title's file, is the one
    the handoff's `source` block names: OtherFileError where it is another,
    ContractError where it can't be read. A block that names none (an older
    transcoder) says nothing, and passes."""
    named = source if isinstance(source, dict) else {}
    size, quick = (named.get(key) for key in MADE_FROM_KEYS)
    if size is None and quick is None:
        return
    try:
        now = original.stat().st_size
        if size is not None and now != size:
            differs = f"{size} bytes, the file now {now}"
        elif quick is not None and rec.qh1(str(original)) != quick:
            differs = "same size, another quick hash"
        else:
            return
    except FileNotFoundError as e:
        raise ContractError(f"source file missing: {original}", reasons.FILE_MISSING) from e
    except OSError as e:
        raise ContractError(f"source file unreadable: {original}: {e.strerror}",
                            reasons.FILE_UNREADABLE) from e
    raise OtherFileError(f"made from another file than {original.name} ({differs})", remedy)


def _from_contract(path: Path, inbox: Path, original: Path, remedy: str) -> PackageInputs:
    try:
        contract = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ContractError(f"unreadable {CONTRACT_FILE}: {e}") from e
    version = contract.get("version")
    if version not in SUPPORTED_VERSIONS:
        raise ContractError(f"{CONTRACT_FILE} version {version!r} not supported")
    rungs = contract.get("video") or []
    if not rungs:
        raise ContractError(f"{CONTRACT_FILE} lists no video renditions")
    check_made_from(contract.get("source"), original, remedy)
    left_out = _sound_left_out(contract, remedy)

    offset = float(contract.get("timestampOffset") or 0.0)
    inputs: list[VideoInput] = []
    missing: list[str] = []
    for i, rung in enumerate(rungs):
        listed = str(rung.get("id") or f"v{i}")
        name = rung.get("file")
        if name:
            file = inbox / Path(str(name)).name  # never escape the inbox
            timeline = "keep"
        else:
            file, timeline = original, "offset"
        if not file.exists():
            missed(f"the rendition {listed} is not there", os.strerror(errno.ENOENT), file)
            if i == 0:
                # Without a file of its own the rung is the title's file.
                raise ContractError(f"top rendition missing: {file}",
                                    reasons.NOT_WHOLE if name else reasons.FILE_MISSING)
            # The title plays without a lower rung, so it is packaged; the
            # handoff stays (library.drop_handoff).
            log.warning("packager.contract.rung_missing", rung=rung.get("id"), path=str(file))
            missing.append(listed)
            continue
        inputs.append(VideoInput(
            id=f"v{len(inputs)}",
            path=file,
            label=str(rung.get("label") or ("source" if i == 0 else f"v{i}")),
            encoder=_encoder_of(rung),
            timeline=timeline,
            listed=listed,
        ))
    seg = contract.get("segmentSeconds")
    return PackageInputs(
        video=inputs,
        missing=tuple(missing),
        kind="contract",
        segment_seconds=int(seg) if seg else None,
        timestamp_offset=offset,
        contract=contract,
        sound_left_out=left_out,
    )


def _sound_left_out(contract: dict[str, Any], remedy: str) -> tuple[int, ...]:
    """The contract's soundLeftOut, () without it. ContractError for anything
    but a list of whole numbers: read any other way, it could let a package
    lose sound unsaid."""
    if "soundLeftOut" not in contract:
        return ()
    named = contract["soundLeftOut"]
    if not isinstance(named, list) or not all(type(i) is int for i in named):
        raise ContractError(f"{CONTRACT_FILE}: soundLeftOut is not a list of stream numbers "
                            f"({json.dumps(named)[:100]}): {remedy}")
    return tuple(sorted(set(named)))


def _encoder_of(rung: dict[str, Any]) -> str | None:
    """What made a contract rung's stream: its `encoder` where the contract
    names one; else "copy" for a rung with `"file": null`, which is the
    original's own stream, or for one whose `mode` is "copy"; else None.
    A rung with a file of its own is an encode unless the contract says it
    is a copy: a missing encoder never makes it one."""
    encoder = rung.get("encoder")
    if isinstance(encoder, str) and encoder.strip():
        return encoder.strip()
    if not rung.get("file") or rung.get("mode") == "copy":
        return "copy"
    return None
