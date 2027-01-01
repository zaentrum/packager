"""Per-item CMAF packager.

Takes the transcoder's handoff (one or more video renditions, see
`packager.renditions`) or the original source, runs shaka-packager to
emit a streaming-friendly CMAF/HLS tree under
/var/lib/katalog/packages/{category}/{shard}/{itemId}/, and writes the
manifest.json that chino-stream reads when deciding whether to serve a
pre-packaged item or fall through to on-demand transcode.

Design rules:
* Video is passthrough. We never re-encode here. Every rendition must be
  hevc/h264 (the transcoder produced or chose them); anything else fails
  the package job. The init segment of every HEVC rung in PQ gets the
  original's HDR10 static metadata, which shaka-packager leaves out
  (hdr10.py).
* N video renditions -> one master with one variant per rendition and
  audio group, plus one I-frame playlist per rendition. The master is
  assembled by `packager.hls` from shaka's media playlists.
* Audio: every source track becomes an AAC-LC 48 kHz stereo rendition
  (group "audio" — what every browser decodes), one of more than two
  channels downmixed under full scale (_stereo_filter), one whose mix is
  quiet lifted to the stereo loudness (_lift_stereo). A source track with
  more than two channels (with SURROUND_AUDIO) that a client offers, or
  the default one, additionally gets a 5.1 E-AC-3 (or AC-3) rendition,
  first per language, in group "audio-surround", shown or hidden as its
  stereo rendition is, one of more than six channels folded under full
  scale (_surround_filter); one the language settings hide gets none,
  but where none of those is surround, the first surround one for the
  film keeps its own, hidden (_surround_plan).
  Exactly one rendition per group is DEFAULT=YES: the preferred-language track;
  in the 5.1 group its companion, else the 5.1 rendition of its
  language, else that of the first preferred language with one, else the
  first — a shown one before a hidden one.
* Subtitles are extracted to sidecar files (WebVTT for text, native
  bitmap formats for PGS/VobSub/DVB) exactly as before; the subtitle
  files next to the source (the item record's subtitleFiles) are
  converted to WebVTT and join them. A styled track (ASS/SSA), embedded
  or a file, keeps its script as it is beside its WebVTT copy (N.ass,
  the entry's `styled`), and the fonts the original carries as
  attachments are taken into subs/fonts/ as their bytes are (the
  manifest's `fonts`): a client that draws styles opts into both, every
  other one shows the WebVTT copy as before. WebVTT tracks are
  additionally packaged as HLS subtitle renditions (hls/sN/); the master
  references them (TYPE=SUBTITLES, FORCED=YES where flagged) only when
  HLS_SUBTITLES is on, so clients that draw their own sidecar subtitles
  aren't surprised by in-manifest ones. At most one subtitle is
  `default` in the manifest: a forced one, not in a foreign language.
* All state is on disk under the per-item output directory, which is
  never moved or created again. `.complete` says the package in it is
  whole and live. A run builds the next one in `.next/` (its sentinel
  `.next/.packaging`) and swaps it in only once it is complete, so
  readers get the old package or the new one, never a half-written one,
  and a run that fails (`.failed`) leaves the live package as it was.
"""

from __future__ import annotations

import codecs
import errno
import json
import math
import os
import posixpath
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import zlib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from fractions import Fraction
from functools import cache, partial
from itertools import pairwise
from pathlib import Path
from typing import Any, TypeVar

import structlog

from . import cutoff, fragments, hdr10, hls, measured, mounts, reasons, regions, storage
from . import libv2_records as rec
from .fonts import font_format, font_names
from .machine import (
    STORAGE_WORDS,
    NotReady,
    make_below,
    make_folder,
    missed,
    no_room_for,
    out_of_memory,
    run_tool,
    storage_fails,
)
from .renditions import (
    PACKAGE_EXTRA,
    REENCODE,
    PackageInputs,
    VideoInput,
    check_made_from,
)

log = structlog.get_logger("packager")

# Where katalog-stream looks for packaged items. Must match the
# mountPath in k8s/{analyzer,stream}-deployment.yaml. On the first volume, at
# this service's own place for it (MEDIA_VOLUMES).
PACKAGES_ROOT = Path(mounts.media_place()) / "packages"

# Per-category sharding under PACKAGES_ROOT keeps any single directory
# under ~50 entries even at tens of thousands of items per category —
# filesystem directory ops (readdir on NFS, especially) get visibly
# slow once a directory holds thousands of entries. Layout:
#   /var/lib/katalog/packages/{category}/{shard}/{itemId}/...
# where category is movies/shows/music (derived from katalog's item
# type) or extras, and shard is the first two hex chars of the item
# uuid. The stream service probes categories on read to find the
# package — it only knows the item id, not the type.
_CATEGORY_BY_TYPE = {
    "movie": "movies",
    "episode": "shows",
    "series": "shows",
    "season": "shows",
    "album": "music",
    "track": "music",
    "song": "music",
    # An extra of a title (a trailer, a featurette: extras.py) has a
    # category of its own, so its package is never inside its title's
    # folder: a title packaged again retires everything in its folder that
    # its new manifest doesn't name (_swap_in).
    "extra": "extras",
}


def _item_root(item_id: str, item_type: str | None) -> Path:
    """Return the on-disk package root for one item."""
    category = _CATEGORY_BY_TYPE.get((item_type or "").lower(), "other")
    shard = (item_id[:2] or "00").lower()
    return PACKAGES_ROOT / category / shard / item_id


def _find_existing_root(item_id: str) -> Path | None:
    """Probe every category for an existing package directory for the
    given item id. Returns the first hit, or None when nothing is on
    disk yet. Used by package_status when the caller doesn't know
    item.type (chino-api admin GET hits this path)."""
    shard = (item_id[:2] or "00").lower()
    categories = [*set(_CATEGORY_BY_TYPE.values()), "other"]
    for category in categories:
        path = PACKAGES_ROOT / category / shard / item_id
        if path.exists():
            return path
    return None


# A run builds the next package in this folder inside the item folder, in
# the item folder's own layout (hls/, subs/, trickplay/, manifest.json),
# and moves it into place only once it is complete (_swap_in). Its
# sentinel, .packaging, is in there too.
STAGING_DIR = ".next"
SENTINEL = ".packaging"
MANIFEST_FILE = "manifest.json"
# A live entry the swap replaces is renamed <name>.old-<UTC stamp> beside
# it, in the item folder, and removed once the grace period is over.
_OLD = ".old-"
_STAMP = "%Y%m%dT%H%M%S.%fZ"
_REPLACED = re.compile(r"^(?P<name>.+)\.old-(?P<stamp>\d{8}T\d{6}\.\d{6}Z)$")
# How long a replaced package stays by default: well past a segment read
# under NFS load and an NFS client's cache of the folder it was in
# (acdirmax, 60 s by default), so a request that started on the old
# package ends on it.
OLD_PACKAGE_GRACE_SECONDS = 600.0
# A staging folder whose run started longer ago than this is a dead run's:
# no run lasts that long, as one that did would have lost its Kafka
# partition (max.poll.interval.ms, 24 h). A younger one may be another
# replica's live run.
STALE_STAGING_SECONDS = 24 * 3600.0

# Segment length in seconds. Same value the legacy on-demand pipeline
# used; long enough to amortize HTTP overhead, short enough for snappy
# seeks. shaka-packager cuts at the first keyframe of each window, so
# the transcoder forces keyframes at this interval (and tells us the
# value it used in renditions.json, which wins over this default).
SEGMENT_SECONDS = 6

# Manifest schema version. Bump in lockstep with
# stream/internal/pkgmanifest/manifest.go's CurrentVersion when the
# on-disk shape changes incompatibly.
#
# v2 (this version): drops the `source` block entirely (source files
# may not be retained long-term), lifts the catalog identity onto the
# manifest itself (title / type / year / tmdbId / for episodes
# seriesTitle + seasonNumber + episodeNumber + episodeCode). The
# package directory then self-describes the item even if the catalog
# DB is lost. durationMs moves to the top level since the stream
# service needs it for the HLS playlist. Additive since: several
# renditions.video entries, renditions.audioSurround, subtitles[].hls
# and the hls block — readers that don't know them ignore them.
#
# v1: had source.{path,mtime,size,container,videoCodec,resolution,
# frameRate,bitrateBps}. The stream side still reads v1 packages
# unchanged (Source struct in manifest.go is optional now).
MANIFEST_VERSION = 2

# HLS group ids. "audio" is what shaka has always written for the stereo
# group; clients key on nothing else.
AUDIO_GROUP = "audio"
SURROUND_GROUP = "audio-surround"
SUBTITLE_GROUP = "subs"

# The video codecs a rendition may have: passthrough only, never an
# encode here. A library v2 package takes HEVC only (library.py).
VIDEO_CODECS = ("hevc", "h264")
_CODEC_NAMES = {"hevc": "HEVC", "h264": "H.264"}

# The stereo rendition every audio track gets: its codec (an ffmpeg encoder
# name) and its bit rate. The rules report names both (rules.py).
STEREO_CODEC = "aac"
STEREO_BITRATE = "192k"
_STEREO_FORMAT = "aformat=sample_rates=48000:channel_layouts=stereo"
# The stereo downmix of a track of more than two channels (_stereo_filter).
# Its matrix is the usual one, ffmpeg's default: a front channel into its
# side as it is, the centre into both sides and a surround into its own at
# -3 dB, a back centre into both at -6 dB, the LFE left out (ffmpeg 8 takes an
# AC-3's or E-AC-3's own mix levels instead; these are the same on every
# version). A side's gains sum to 2.41 from a 5.1 (3.12 from a 7.1), and
# ffmpeg scales them down for an integer output only, never for the float
# samples AAC is encoded from: a hot 5.1 mix came out at +3 dBFS, which a
# player clips as it decodes to 16 bits. So the gains are normalised to sum
# to 1, which cannot exceed full scale, made up again to 3 dB under the plain
# matrix (_DOWNMIX_LEVEL; a 2.1, which sums nothing, stays as it is), and held
# under -3 dBFS by a lookahead limiter (10 ms ahead, 100 ms release, its delay
# compensated: the timestamps are as before). A programme's coherent peaks
# reach the limiter now and then; the AAC encode overshoots its input by up
# to 1.5 dB at a transient (more with 5 ms ahead), so the decoded peaks stay
# under -1 dBFS.
_M3DB = math.sqrt(0.5)
_DOWNMIX_GAINS = {  # (left, right)
    "FL": (1.0, 0.0), "FR": (0.0, 1.0), "FC": (_M3DB, _M3DB), "LFE": (0.0, 0.0),
    "BL": (_M3DB, 0.0), "BR": (0.0, _M3DB), "SL": (_M3DB, 0.0), "SR": (0.0, _M3DB),
    "BC": (0.5, 0.5),
}
# The layouts made of those channels, by the names ffprobe gives them (ffmpeg
# -layouts). Any other layout of more than two channels (a 7.1(wide), a
# 5.1.2, one ffprobe has no name for) gets ffmpeg's own matrix normalised
# (rematrix_maxval=1), no make-up, and the limiter (_STEREO_FALLBACK_MATRIX).
_DOWNMIX_LAYOUTS = {
    "2.1": "FL+FR+LFE", "3.0": "FL+FR+FC", "3.0(back)": "FL+FR+BC",
    "3.1": "FL+FR+FC+LFE", "4.0": "FL+FR+FC+BC", "quad": "FL+FR+BL+BR",
    "quad(side)": "FL+FR+SL+SR", "4.1": "FL+FR+FC+LFE+BC", "5.0": "FL+FR+FC+BL+BR",
    "5.0(side)": "FL+FR+FC+SL+SR", "5.1": "FL+FR+FC+LFE+BL+BR",
    "5.1(side)": "FL+FR+FC+LFE+SL+SR", "6.0": "FL+FR+FC+BC+SL+SR",
    "hexagonal": "FL+FR+FC+BL+BR+BC", "6.1": "FL+FR+FC+LFE+BC+SL+SR",
    "6.1(back)": "FL+FR+FC+LFE+BL+BR+BC", "7.0": "FL+FR+FC+BL+BR+SL+SR",
    "7.1": "FL+FR+FC+LFE+BL+BR+SL+SR", "octagonal": "FL+FR+FC+BL+BR+BC+SL+SR",
}
_DOWNMIX_LEVEL = _M3DB
_DOWNMIX_LIMITER = "alimiter=limit=-3dB:attack=10:release=100:level=disabled:latency=enabled"
# ffmpeg's matrix normalised reaches full scale, and the AAC encode overshoots
# that: the fallback goes behind the limiter too, the stereo layout fixed
# right after the matrix, one layout, not a choice, so that the resample
# which normalises is the one that downmixes (the limiter takes any layout:
# left open, the source's channels could pass it and a resample after it
# downmix them unnormalised; the 5.1 fallback, left a choice, gave its
# encoders a mono). Where the limiter doesn't act, it is that matrix sample
# for sample.
_STEREO_FALLBACK_MATRIX = f"aresample=48000:rematrix_maxval=1,{_STEREO_FORMAT}"
# What the remuxes shaka-packager packages from leave out of the original:
# its global metadata (the container's title and its other tags) and its
# chapters, so nothing of them can reach a package's media, whatever
# shaka-packager would carry over. The streams' own metadata is copied as
# before: the languages the renditions are named by. ffmpeg writes its own
# muxer tags (encoder), which say nothing of the original.
NO_GLOBAL_METADATA = ("-map_metadata", "-1", "-map_chapters", "-1")
# The stereo rendition's loudness (_lift_stereo). Downloads and phones play
# the stereo rendition, and a film's mix, made for a cinema or a living
# room, comes out of the downmix at -28 to -34 LUFS: too quiet for a phone
# or headphones. So the signal a stereo rendition is made from (after the
# downmix) is measured first (EBU R128: integrated loudness, loudness range),
# and a rendition that would be quieter than the target
# (options.stereo_loudness, STEREO_LOUDNESS by default) by more than
# _LIFT_WITHIN is made again from it, its integrated loudness lifted to the
# target by at most _LIFT_MAX (its quiet passages may rise more: the make-up
# after the compressor lifts what it doesn't bring down). Only lifted: a mix
# at the target or above, one too short to measure (_LIFT_MIN_SECONDS) and a
# silent one (_SILENT: nothing passes the absolute gate) are made as before,
# a stereo track's sample for sample. The tracks measured are those a client
# offers and the default one, which plays whatever the settings show. The
# 5.1 companions and the copied tracks are never touched.
STEREO_LOUDNESS = -20.0
_LIFT_WITHIN = 1.0
_LIFT_MAX = 14.0
_LIFT_MIN_SECONDS = 3.0
_SILENT = -70.0
# The lift (_lift_filter): the gain, then a gentle compressor whose
# threshold is _LIFT_THRESHOLD over the lifted mix's integrated loudness, so
# that dialogue passes it untouched and only the loudest passages are
# brought down, slowly; the make-up of what it and the limiter take off the
# integrated loudness (0.1 to 4 LU), measured in one run at two make-ups
# (_LIFT_PROBES) and taken on the line between them; a lookahead limiter for
# what is left of the peaks, its delay compensated. The gain into the limiter
# alone left it 8.7 dB to take off a film's loudest peaks lifted 13 dB;
# with the compressor before it, no more than 6, more than 3 for 0.1 % of
# the time, and the dialogue's level moves by under 0.5 dB (on a synthetic
# film of bursts 30 dB over its dialogue: 12.7 dB, and 9.8). ffmpeg's
# loudnorm, two-pass, falls back to its dynamic mode on a film mix (its true
# peak leaves no linear gain) and moves the dialogue by 3 to 7 dB, its
# loudness up to 4 LU off the target. The AAC encode overshoots the limiter
# by up to 2 dB: the decoded AAC is measured (its true peak only there, once),
# and one whose true peak is not under _LIFT_TRUE_PEAK, or whose loudness is
# more than _LIFT_TOLERANCE off the level the lift puts it at (what the
# limiter takes too), is made again with the limiter that much lower and the
# make-up that much corrected, once.
_LIFT_THRESHOLD = 8.0
_LIFT_COMPRESSOR = "ratio=2:attack=50:release=500:knee=2.82843:detection=rms:link=maximum"
_LIFT_CEILING = -4.0
_LIFT_TRUE_PEAK = -2.0
_LIFT_TOLERANCE = 0.5
_LIFT_PROBES = (0.0, 4.0)
# Every ffmpeg run of a lift has a timeout, a generous one: _LIFT_TIMEOUT
# seconds and _LIFT_TIMEOUT_PER_SECOND for every second of the track (a run
# takes a fraction of it). One that runs over is killed, and the track is
# made as before (SKIPPED).
_LIFT_TIMEOUT = 600.0
_LIFT_TIMEOUT_PER_SECOND = 2.0
# The limiter keeps its own timestamps only while each frame it is given
# starts where the last one ended; at the first that doesn't (timestamps a
# container's time base rounded, a millisecond in Matroska) it takes the
# frame's own and forgets the delay it compensates: the rest comes 10 ms
# late. A rendition made with the downmix's limiter has that already, and
# its lift the same; one made without it (a mono or stereo track) is lifted
# from timestamps counted from its first sample (_LIFT_RETIME). Its timing
# is the rendition's own, then: its first timestamp, its packets, its length
# to the source's rounding (_LIFT_TIMING_SLACK, seconds).
_LIFT_RETIME = "asettb=1/sr,asetpts=STARTPTS+N"
_LIFT_TIMING_SLACK = 0.002
# The signals (_stereo_signals): FLAC of 24 bits, under half a gigabyte an
# hour (float PCM: 1.4), in NUT, every packet's timestamp kept, in blocks of
# an AAC frame's 1024 samples, so that where a source's timestamps are not
# contiguous the lift's limiter meets them as the rendition's did. 24 bits
# are its signal to a step (-138 dBFS). Full scale clips only what a lossy
# decoder overshoots it by (the downmix is normalised): in a mix quiet
# enough to be lifted those are peaks that the lift's limiter takes down by
# more than the clip did. None of the source's metadata goes into them.
# Written for the tracks measured only (the others are packaged as before),
# and only where the temp folder keeps, with an upper bound of them written
# (_SIGNAL_BYTES_PER_SECOND each: FLAC's worst case, 24-bit PCM and its
# frames, 2.1 % over it on random samples), more free than _LIFT_TEMP_FLOOR
# bytes and _LIFT_TEMP_SHARE of its file system. The temp folder is on the
# node's own file system: under 10 % free there the kubelet evicts pods, and
# where its images share it, under 15 % it removes the images no pod uses
# first; 12 % keeps the signals clear of eviction. The remux is written as
# before, not counted. A signal is decoded on one thread (_SIGNAL_INPUT): the
# FLAC decoder's frame threads only cost.
_SIGNAL_CODEC = ("-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24",
                 "-frame_size", "1024", *NO_GLOBAL_METADATA)
_SIGNAL_INPUT = ("-threads", "1")
_SIGNAL_BYTES_PER_SECOND = 48000 * 2 * 3 * 1.025
_LIFT_TEMP_FLOOR = 30e9
_LIFT_TEMP_SHARE = 0.12
# How many tracks are lifted at once: each lift is a few ffmpeg runs of one
# thread or two, and nothing else runs meanwhile (the CPUs the deployment
# gives a packager).
_LIFT_WORKERS = 4
# The surround companion's layout: every one is a 5.1, a copy of a 5.1 of
# the target codec or an encode made one (_surround_plan). The rules
# report names it (rules.py).
SURROUND_LAYOUT = "5.1"
SURROUND_CHANNELS = 6
# The tracks that get a companion: those a client offers, and the default
# one ("shown"); a track the language whitelist hides gets none, but where
# none of those is surround, the first surround track for the film keeps
# its own, hidden (_surround_plan). The rules report names it (rules.py).
SURROUND_TRACKS = "shown"
_SURROUND_FORMAT = (
    f"aformat=sample_rates=48000:channel_layouts={SURROUND_LAYOUT}(side)|{SURROUND_LAYOUT}"
)
_SURROUND_CODECS = {"eac3": "ec-3", "ac3": "ac-3"}
# The 5.1 companion encoded from a track of more than six channels
# (_surround_filter). ffmpeg's own matrix folds the channels a 5.1 hasn't got
# into the ones it has, a 7.1's back pair into the surrounds at -3 dB: a
# surround's gains sum to 1.71, scaled down for an integer output only, never
# for the float samples AC-3 and E-AC-3 are encoded from. A loud 7.1 came out
# at +3.7 dBFS. So the matrix is explicit: a channel the 5.1(side) has into
# itself as it is (a back pair into the surrounds where the layout has no
# side pair), a back pair beside a side pair into the surrounds at -3 dB, a
# back centre into both surrounds at -3 dB, a front left or right of centre
# into its front and the centre at -3 dB (where it sits between them). Its
# gains are normalised so that no channel's sum to more than 1, made up again
# to 3 dB under the plain matrix (_DOWNMIX_LEVEL) and held under -3 dBFS by
# the stereo downmix's limiter (_DOWNMIX_LIMITER). 3 dB down, a channel that
# is a source channel as it is (the fronts, the centre, the LFE) reaches the
# ceiling at full scale and no further: the limiter holds the folded sums
# alone. The E-AC-3 and AC-3 encodes overshoot it by up to 1.1 dB at a
# transient of a programme (its decoded peaks stayed under -1 dBFS on every
# test mix) and by up to 3 dB on a full-scale square wave, still under full
# scale. A track of six channels or fewer is made a 5.1 as before
# (_SURROUND_FORMAT): a 5.1 isn't rematrixed.
_SURROUND_CHANNEL_NAMES = ("FL", "FR", "FC", "LFE", "SL", "SR")  # 5.1(side)
_SURROUND_FOLDS = {"BL": ("SL",), "BR": ("SR",), "BC": ("SL", "SR"),
                   "FLC": ("FL", "FC"), "FRC": ("FR", "FC")}
# The layouts of more than six channels made of those, by ffprobe's names
# (ffmpeg -layouts). Any other (one with height channels, a 5.1.2 or a 7.1.4,
# one ffprobe has no name for) gets ffmpeg's own matrix normalised
# (rematrix_maxval=1), no make-up, and the limiter: the normalised samples
# reach full scale, and the encode overshoots that by up to 0.8 dB on noise,
# 3 dB on a square wave. The 5.1(side) is fixed right after the matrix, one
# layout, not a choice: so that the resample which normalises it is the one
# that folds, and the encoder gets a 5.1 (left a choice of two through the
# limiter, the AC-3 and E-AC-3 encoders were given a mono).
_SURROUND_FALLBACK = (
    f"aresample=48000:rematrix_maxval=1,aformat=sample_rates=48000:channel_layouts="
    f"{SURROUND_LAYOUT}(side),{_DOWNMIX_LIMITER},{_SURROUND_FORMAT}"
)
_SURROUND_FOLD_LAYOUTS = {
    "6.1": "FL+FR+FC+LFE+BC+SL+SR", "6.1(back)": "FL+FR+FC+LFE+BL+BR+BC",
    "6.1(front)": "FL+FR+LFE+FLC+FRC+SL+SR", "7.0": "FL+FR+FC+BL+BR+SL+SR",
    "7.0(front)": "FL+FR+FC+FLC+FRC+SL+SR", "7.1": "FL+FR+FC+LFE+BL+BR+SL+SR",
    "7.1(wide)": "FL+FR+FC+LFE+BL+BR+FLC+FRC", "7.1(wide-side)": "FL+FR+FC+LFE+FLC+FRC+SL+SR",
    "octagonal": "FL+FR+FC+BL+BR+BC+SL+SR",
}


@dataclass(frozen=True)
class PackageOptions:
    """Packager-wide knobs (env, see config.py)."""
    segment_seconds: int = SEGMENT_SECONDS
    # "eac3" | "ac3" | "off" — the 5.1 companion of >= 6-channel tracks.
    surround_codec: str = "eac3"
    surround_bitrate: str = "448k"
    # Reference the WebVTT renditions from the master (TYPE=SUBTITLES).
    hls_subtitles: bool = False
    # Language preference for DEFAULT=YES; empty = the whitelist order.
    preferred_languages: tuple[str, ...] = field(default_factory=tuple)
    # Seconds a package replaced by a new one stays on disk.
    old_package_grace_seconds: float = OLD_PACKAGE_GRACE_SECONDS
    # The integrated loudness (LUFS) a quiet stereo rendition is lifted to
    # (_lift_stereo); None: none is. The packager.stereo_loudness setting.
    stereo_loudness: float | None = STEREO_LOUDNESS


def _episode_code(season: int | None, episode: int | None) -> str | None:
    """Format season/episode as S01E03, S101E233, … — at least two
    digits per field, more when the number is wider. Returns None if
    either component is missing (we'd be writing a malformed code)."""
    if season is None or episode is None:
        return None
    return f"S{season:02d}E{episode:02d}"

# Trickplay (scrub-preview thumbnails) parameters. The defaults match
# the common convention (and shaka's own trickplay docs): one ~16:9
# frame every 10 s, tiled 10x10 per sprite-sheet JPG. That's ~30 KB
# per sprite and 1 sprite per ~16.7 min of source, so a 90 min movie
# produces ~6 sprites + a small VTT. The player loads the VTT once
# and pulls one tiny sprite as the cursor enters each 1000 s window.
TRICKPLAY_INTERVAL_SEC = 10
TRICKPLAY_THUMB_WIDTH = 320
TRICKPLAY_THUMB_HEIGHT = 180
TRICKPLAY_GRID_COLS = 10
TRICKPLAY_GRID_ROWS = 10


class PackageError(RuntimeError):
    """Raised when a packaging job fails. The message is written to
    .failed so operators can see what went wrong, `reason_code` into the
    step's report (reasons)."""

    def __init__(self, message: str, reason_code: str = reasons.OTHER) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class TitleGone(Exception):
    """The title was removed while its run worked: the catalog knows it no
    longer, and nothing the run built is put in place. No failure."""


# What a package lacks that its title has, under the names a done step's
# details give them, in their order; a file's name may hold anything, so the
# names come last.
LACKS = ("end_missing", "hdr10", "sound_left_out", "subs_no_rendition", "fonts_left_out",
         "subs_left_out", "subs_missing")


def lacking(found: dict[str, list[str]]) -> dict[str, list[str]]:
    """What of `found` a package lacks, by the names of LACKS in their
    order."""
    return {name: found[name] for name in LACKS if found.get(name)}

# A tool's words where the machine is at fault, not the file it read: these
# fail the run, and machine.check says what becomes of it.
_NOT_THE_FILES = tuple(os.strerror(n) for n in (errno.ENOSPC, errno.EDQUOT, errno.EROFS,
                                                errno.EACCES))


def _blame(what: str, said: str, *paths: Path) -> None:
    """Raise where a tool's failure, in its words `said`, is not the fault of
    the file it failed on: NotReady where the storage fails (the tool says
    so, or one of `paths` can't be read here either) or there is no memory,
    PackageError where there is no room or it may not write. On a storage of
    several, NotReady too where it was away for it (machine.missed). Returns
    where the failure is the file's."""
    if os.strerror(errno.ENOMEM) in said:
        raise NotReady(f"{what}: no memory", limited=True)
    missed(what, said, *paths)

    def still() -> str | None:
        return next((why for p in paths if (why := storage_fails(p))), None)

    why = next((words for words in STORAGE_WORDS if words in said), None) or still()
    if why is not None:
        raise NotReady(f"{what}: {why}", still, moment=True)
    if any(words in said for words in _NOT_THE_FILES):
        raise PackageError(f"{what}: {said[-500:]}")


def _blame_storage(what: str, error: Exception | str, *paths: Path) -> None:
    """_blame before something is left out of a package, on a storage of
    several: what one storage does not give is left out as it always was."""
    if storage.current is not None:
        _blame(what, error if isinstance(error, str) else _tool_said(error), *paths)


# A tool that could not write, in its words: no room, or nowhere to write to.
_CANNOT_WRITE = tuple(os.strerror(n) for n in (errno.ENOSPC, errno.EDQUOT, errno.EROFS))
# The signals that end a tool from outside: the kernel out of memory, a stop, a
# limit. A crash (SIGSEGV, SIGABRT) may be the file's doing.
_KILLED = frozenset(-n for n in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGKILL,
                                 signal.SIGTERM, signal.SIGXCPU, signal.SIGXFSZ))
# mkvextract's words as it aborts on a write (or a read) that failed.
_MKV_IO_FAILED = "reading from/writing to the file error"


class _MachineFailed(PackageError):
    """A tool's run that failed for the machine's sake (_blame_machine): what
    goes on after a failure of the file's lets this one through."""


def _blame_machine(what: str, run: Exception | subprocess.CompletedProcess,
                   wrote: Path | None = None) -> None:
    """Raise where a tool's run (what it raised, or what it ended with) failed
    for the machine's sake, before anything is left out of a package for it,
    on one storage as on several: NotReady where there is no memory or no
    process to be had; _MachineFailed where the tool could not write or was
    killed, so the step fails and is tried again. `wrote`: what it wrote,
    for machine.check; a tool does not always say that the disk was full
    (shaka-packager, mkvextract), so that folder is asked too. Returns where
    the failure may be the file's."""
    out = [getattr(run, "stderr", None), getattr(run, "stdout", None)]
    cmd = getattr(run, "cmd", None) or getattr(run, "args", None) or [""]
    name = Path(str(cmd[0])).name
    if not name.startswith("mkv"):       # mkvtoolnix says its errors on stdout
        del out[1]
    said = "\n".join(t for t in out if isinstance(t, str)).strip() or str(run)
    if os.strerror(errno.ENOMEM) in said or (isinstance(run, BaseException) and out_of_memory(run)):
        raise NotReady(f"{what}: no memory", limited=True)
    why = None
    if any(words in said for words in _CANNOT_WRITE) or (
            name == "mkvextract" and _MKV_IO_FAILED in said):
        why = said[-500:]
    elif wrote is not None:
        folder = wrote if wrote.is_dir() else wrote.parent
        if folder.is_dir() and no_room_for((folder,)):
            why = f"{os.strerror(errno.ENOSPC)}: {said[-300:]}"
    if why is not None:
        failed = _MachineFailed(f"{what}: {why}")
        if wrote is not None:
            failed.wrote = str(wrote)
        raise failed
    code = getattr(run, "returncode", None)
    # ffmpeg ends with 255 for a signal it catches, and for EPERM, which it says.
    if code in _KILLED or (code == 255 and name == "ffmpeg"
                           and os.strerror(errno.EPERM) not in said):
        raise _MachineFailed(f"{what}: {name or 'the tool'} was killed (exit {code})",
                             reasons.ENCODE_FAILED)


class _ToolFailed(PackageError):
    """A tool that failed twice on a file the storage gives: it can't read
    it (`why`)."""

    def __init__(self, what: str, why: str, reason_code: str = reasons.OTHER) -> None:
        super().__init__(f"{what}: {why}", reason_code)
        self.why = why


def _tool_said(error: Exception) -> str:
    """What a tool's run that raised says of why."""
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{error.cmd[0]} ran over {round(error.timeout)} s: killed"
    if isinstance(error, subprocess.CalledProcessError):
        said = error.stderr if isinstance(error.stderr, str) else ""
        return f"{error.cmd[0]} exited {error.returncode}: {said.strip()[-500:]}"
    return str(error)


T = TypeVar("T")


def _by_tool(what: str, path: Path, run: Callable[[], T]) -> T:
    """run(), a tool's read of the file at `path`, and once more where it
    fails: a tool that fails is not "there is none". A storage that fails it
    is waited for (_blame); a tool that fails twice raises _ToolFailed. One
    that can't be started raises as it is (machine.check)."""
    for last in (False, True):
        try:
            return run()
        except (subprocess.SubprocessError, ValueError, rec.AttachmentTimeout) as e:
            why = _tool_said(e)
            _blame(what, why, path)
            if last:
                raise _ToolFailed(what, why, reasons.unread(path)) from e
            log.warning("packager.tool.retry", what=what, path=str(path), error=why[-300:])
    raise AssertionError("unreached")


def _in_time(what: str, path: Path, run: Callable[[], T]) -> Callable[[], T]:
    """`run`, a read of the file at `path`, that a run of a title makes once:
    one that runs out of its time would take as long again. The title is taken
    up again only so often (NotReady.slow) and then fails; a storage that is
    away is waited for as ever."""
    def once() -> T:
        try:
            return run()
        except subprocess.TimeoutExpired as e:
            why = _tool_said(e)
            _blame(what, why, path)
            raise NotReady(f"{what}: {why[-200:]}: check the original and its storage, "
                           "then package it again", slow=True) from e
    return once


def _exit_code(reads: Iterable[Path]) -> str:
    """The reason code of a tool's run that ended with a fault: a file it read
    is gone, or the tool failed."""
    return reasons.FILE_MISSING if any(map(reasons.gone, reads)) else reasons.ENCODE_FAILED


def _run_ffmpeg_capturing(label: str, args: list[str], timeout: float | None = None) -> None:
    """Run an ffmpeg invocation capturing stderr so failures surface
    the actual diagnostic instead of the bare exit code.

    subprocess.run(check=True) raises CalledProcessError on non-zero
    exit but its str(e) is a one-line `Command '[...]' returned
    non-zero exit status 1.` — useless when triaging failures on the
    bulk-packaging queue. Capturing stderr + raising PackageError
    with a 1500-char snippet keeps the .failed sentinel actionable. Its
    stderr is read as UTF-8 whatever bytes a file's tags bring into it; a
    run over `timeout` seconds is killed (PackageError). One that says a
    read or a write failed is waited for, however it ends (run_tool).
    """
    reads = [Path(args[i + 1]) for i, a in enumerate(args[:-1]) if a == "-i"]
    try:
        result = run_tool(args, reads=reads, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise PackageError(f"ffmpeg {label} ran over {timeout:.0f} s and was killed",
                           reasons.TIMED_OUT) from e
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        failed = PackageError(
            f"ffmpeg {label} exited {result.returncode}: {stderr[-1500:] or '(no stderr)'}",
            _exit_code(reads),
        )
        failed.wrote = args[-1]        # which disk a full one is (machine.check)
        failed.cmd, failed.returncode = args, result.returncode      # _blame_machine
        raise failed


@dataclass
class _Probe:
    container: str
    duration_ms: int
    video: dict[str, Any]
    audio: list[dict[str, Any]]
    subtitles: list[dict[str, Any]]
    # Absolute stream index of `video` (the first non-cover-art video).
    video_index: int | None = None
    # The container's overall bit rate (bit/s), None when ffprobe has none.
    bit_rate: int | None = None
    # The file's start (seconds), the earliest of its streams as ffprobe
    # reads them: where ffmpeg's own normalisation puts a pass's 0 (_origin).
    # None when ffprobe has none.
    start_time: float | None = None
    # Of v0, the transcoder's encode: the source's sound streams, by their
    # index there, that it does not carry (the handoff's soundLeftOut).
    left_out: tuple[int, ...] = ()


def package_item(
    item_id: str,
    source_path: str,
    item_type: str | None = None,
    *,
    language_whitelist: list[str] | None = None,
    keep_original_if_single: bool = True,
    title: str | None = None,
    year: int | None = None,
    series_title: str | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
    tmdb_id: str | None = None,
    inputs: PackageInputs | None = None,
    options: PackageOptions | None = None,
    track_languages: list[Any] | None = None,
    subtitle_files: list[Any] | None = None,
    trickplay: bool = True,
    manifest_extra: dict[str, Any] | None = None,
    stereo: StereoLoudness | None = None,
    missing: list[str] | None = None,
    lacks: dict[str, list[str]] | None = None,
    gone: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """Package one item synchronously. Returns the written manifest; a
    `stereo` given is set to what the stereo loudness did (StereoLoudness),
    a `missing` given gets the listed renditions the package lacks
    (Built.missing), and a `lacks` given what else it lacks that the title
    has (Built.lacks).

    The new package is built in the item folder's staging folder and
    swapped in only once it is complete; until then an existing package
    stays live, untouched, and a run that fails leaves it so. A package
    it replaces is removed after options.old_package_grace_seconds. Safe
    to retry: what an earlier run left in the staging folder is cleared
    first. Concurrent calls for the same item_id are NOT serialised here
    — the caller owns the queue.

    item_type is katalog's classification (movie/episode/album/…) and
    decides which top-level category directory the package lands under.

    `source_path` is the item's source file, as the catalog has it.
    `inputs` is the resolved transcoder handoff (packager.renditions);
    None packages `source_path` as the single rendition, as before.
    `inputs.primary` (v0) carries the audio and subtitle tracks: the
    source itself, or the transcoder's encode of it.

    track_languages is the item record's trackLanguages: per-track
    language overrides, [{"kind": "audio" | "subtitle", "ordinal": N,
    "language": "eng"}], N the track's place among the source's tracks
    of that kind in ffprobe order. A track's language is its override,
    else its tag, else und, everywhere: the remux, the manifest, the
    playlists, the whitelist and the DEFAULT pick. Malformed entries are
    ignored (_track_overrides).

    subtitle_files is the item record's subtitleFiles: subtitle files
    next to the source, [{"path": "/abs/movie.en.srt", "language": "eng",
    "label": "English", "forced": false}] (.srt, .vtt, .ass, .ssa). Each
    is converted to WebVTT and packaged after the source's own subtitle
    tracks, as one of them (_subtitle_files, _convert_subtitle_files); an
    ASS or SSA script keeps itself beside its WebVTT copy (_styled_file).
    All of them are looked at before anything is made (_looked_at): a run
    that can't read one waits (NotReady), or fails.

    language_whitelist is a list of lowercased ISO 639-1/2 codes
    (`en`, `de`, `zh`, …). Tracks (audio + subtitle) whose language
    tag is in the list get `visible: True` in the manifest; the rest
    get `visible: False`. Every audio track is still encoded into the
    HLS tree — the player consults the visibility flag when building its
    language menu, but a power-user / future toggle can opt back in
    without re-packaging. An empty/None list marks every track
    visible. When the whitelist would mark nothing visible AND
    `keep_original_if_single` is True AND the source has exactly one
    distinct language tag, every track is marked visible — covers
    the anime / foreign-only case where en/de/zh wouldn't otherwise
    match. The whitelist order is also the language preference for the
    DEFAULT=YES audio track unless options.preferred_languages is set.
    Loaded from the Settings entity by the worker on each item so an
    operator edit takes effect on the next item.

    trickplay False leaves the scrub-preview sprites out: no trickplay/
    folder, no `trickplay` in the manifest. An extra of a title (a
    trailer) is packaged so: the clients play it without scrub previews.

    manifest_extra adds keys to the manifest's top level, as they are:
    an extra's `parentId` and `extraKind`. It never replaces a key the
    packager writes; one that would fails the run (PackageError).

    `gone`, asked right before the package is swapped in, is whether the
    title was removed meanwhile: then nothing is put in place, the staging
    folder goes, and the item folder too where this run made it and it is
    empty (TitleGone)."""
    options = options or PackageOptions()
    inputs = _inputs_of(source_path, inputs)

    out_root = _item_root(item_id, item_type)
    # Everything below writes into the staging folder; the live package,
    # if there is one, plays on until _swap_in.
    stage = out_root / STAGING_DIR
    outside: list[str] = []
    sub_files = [_looked_at(f)
                 for f in _subtitle_files(subtitle_files, Path(source_path), outside=outside)]

    made = False
    try:
        made = not os.path.lexists(out_root)
        _open_staging(out_root, options.old_package_grace_seconds)
        built = build_package(
            item_id, source_path, item_type, stage, inputs=inputs, options=options,
            language_whitelist=language_whitelist,
            keep_original_if_single=keep_original_if_single,
            title=title, year=year, series_title=series_title,
            season_number=season_number, episode_number=episode_number, tmdb_id=tmdb_id,
            track_languages=track_languages, subtitle_files=sub_files,
            trickplay=trickplay, manifest_extra=manifest_extra, outside=outside,
        )
        manifest = built.manifest
        _write_atomic(stage / MANIFEST_FILE, json.dumps(manifest, indent=2).encode())

        # Only a whole package replaces the live one. The live one is kept
        # beside it for the grace period, for the requests that started on
        # it, then removed.
        _verify_staged(stage)
        if gone():
            raise TitleGone(item_id)
        replaced = _swap_in(out_root, stage)
        if stereo is not None and built.stereo is not None:
            vars(stereo).update(vars(built.stereo))
        if missing is not None:
            missing.extend(built.missing)
        if lacks is not None:
            lacks.update(built.lacks)
        log.info("packager.complete", item_id=item_id, dir=str(out_root),
                 replaced=[p.name for p in replaced] or None)
        _remove_after(replaced, options.old_package_grace_seconds)
        return manifest

    except TitleGone:       # only what this run made goes
        shutil.rmtree(stage, ignore_errors=True)
        if made:
            with suppress(OSError):      # it holds something: not this run's
                out_root.rmdir()
        raise
    except NotReady:        # a wait is no failure: only the staging folder goes
        shutil.rmtree(stage, ignore_errors=True)
        raise
    except Exception as e:
        # The live package is as it was (a swap that fails moves it back);
        # only this run's staging folder goes.
        shutil.rmtree(stage, ignore_errors=True)
        _write_failed(out_root, e)
        log.exception("packager.failed", item_id=item_id, error=str(e))
        raise


def _inputs_of(source_path: str, inputs: PackageInputs | None) -> PackageInputs:
    """The inputs a run packages: the transcoder's handoff, or the source
    as the single rendition. Raises PackageError when v0 is not there."""
    if inputs is None:
        inputs = PackageInputs(video=[VideoInput("v0", Path(source_path))], kind="original")
    src = inputs.primary.path
    if not src.exists():
        raise PackageError(f"source not found: {src}", reasons.FILE_MISSING)
    return inputs


# What became of a shown track's stereo rendition (_lift_one): lifted;
# kept, made as before on purpose (at the target or above, too short to
# measure, silent); skipped, made as before though it may be quiet (no
# signal for the temp space, a measurement or an encode that failed, a lift
# not kept for its true peak or its timing).
LIFTED, KEPT, SKIPPED = "lift", "keep", "skip"


@dataclass
class StereoLoudness:
    """What the stereo loudness did with a run's measured tracks (those a
    client offers and the default), each counted once (LIFTED, KEPT,
    SKIPPED); `off`: it had no target; `known`: a run said so. The done
    step's details say it (`details`); nothing where it isn't known."""
    known: bool = False
    off: bool = False
    lifted: int = 0
    kept: int = 0
    skipped: int = 0

    @property
    def details(self) -> str:
        if not self.known:
            return ""
        if self.off:
            return " st=off"
        return f" st_lift={self.lifted} st_keep={self.kept} st_skip={self.skipped}"


def _stereo_loudness_of(audio_meta: list[dict[str, Any]], target: float | None) -> StereoLoudness:
    """The count of what _prepare_source marked its shown tracks' entries
    with (`_lift`), the marks taken off them."""
    done = [entry.pop("_lift") for entry in audio_meta if "_lift" in entry]
    if target is None:
        return StereoLoudness(known=True, off=True)
    return StereoLoudness(known=True, lifted=done.count(LIFTED), kept=done.count(KEPT),
                          skipped=done.count(SKIPPED))


@dataclass
class Built:
    """What build_package left in its folder: the manifest that describes
    it (the v2 manifest, written by the caller), the probe of v0 it was
    made from (with the catalog's track languages), and the subtitle file
    next to the source each of its subtitles from one was converted from,
    by subtitle id ("sub3"); and what the stereo loudness did (in no record:
    the done step's details). missing: the renditions the handoff lists that
    the package lacks because their file is not there or can't be read or
    remuxed, by the list's names. lacks: what else the title has and the
    package lacks, by the step details' names (LACKS). losses: what of the
    original the package lacks that no comparison of essences shows, as
    package.json's fidelity.losses lists it. scan: what the transcoder found
    of the original's fields and did about them, its contract's `scan` as it
    says it, None for a handoff without one."""
    manifest: dict[str, Any]
    probe: _Probe
    from_files: dict[str, _SubtitleFile]
    stereo: StereoLoudness | None = None
    missing: tuple[str, ...] = ()
    lacks: dict[str, list[str]] = field(default_factory=dict)
    losses: tuple[dict[str, Any], ...] = ()
    scan: Any = None


def build_package(
    item_id: str,
    source_path: str,
    item_type: str | None,
    stage: Path,
    *,
    inputs: PackageInputs,
    options: PackageOptions,
    language_whitelist: list[str] | None = None,
    keep_original_if_single: bool = True,
    title: str | None = None,
    year: int | None = None,
    series_title: str | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
    tmdb_id: str | None = None,
    track_languages: list[Any] | None = None,
    subtitle_files: list[_SubtitleFile] | None = None,
    trickplay: bool = True,
    manifest_extra: dict[str, Any] | None = None,
    codecs: tuple[str, ...] = VIDEO_CODECS,
    outside: list[str] | None = None,
) -> Built:
    """Build one package into `stage`, a folder the caller made and owns:
    hls/ (the media playlists, the master), subs/ and trickplay/. Writes
    nothing beside them and no manifest; package_item's arguments, as it
    passes them (see there). `codecs` are the video codecs a rendition may
    have: v0 in another fails the run, a lower rung in another is left out.
    `subtitle_files` are the record's entries the caller took
    (_subtitle_files) and looked at (_looked_at), `outside` the names of
    those it did not take. Raises on any failure, leaving what it wrote."""
    src = inputs.primary.path
    segment_seconds = inputs.segment_seconds or options.segment_seconds
    probe = _ffprobe(src)
    if probe.video.get("codec_name") not in codecs:
        names = " and ".join(_CODEC_NAMES.get(c, c) for c in codecs)
        allowed = ("are the allowed input codecs" if len(codecs) > 1
                   else "is the allowed input codec")
        raise PackageError(
            f"video codec {probe.video.get('codec_name')!r} not supported "
            f"(passthrough only; {names} {allowed})"
        )
    overrides = _track_overrides(track_languages)
    original = (_probe_of_source(src, Path(source_path))
                if overrides or inputs.sound_left_out else None)
    # What v0 lacks of the original's sound, passed over wherever its tracks
    # are matched to the original's (_source_ordinals).
    if inputs.sound_left_out:
        _check_left_out(probe, original, inputs.sound_left_out,
                        PACKAGE_EXTRA if item_type == "extra" else REENCODE)
        probe = replace(probe, left_out=inputs.sound_left_out)
        log.info("packager.sound_left_out", item_id=item_id, streams=list(probe.left_out))
    # The catalog's language for a track wins over the file's tag.
    if overrides:
        probe = _with_track_languages(probe, overrides, original)

    # The subtitle files next to the source come after its own
    # subtitle tracks, as tracks like them.
    sub_files = subtitle_files or []

    # Resolve client-visibility windows for audio + subtitle
    # tracks from the language whitelist. Tracks ALWAYS get
    # packaged — `visible` is just a hint for the player UI.
    audio_visible = _visible_indices(
        probe.audio, language_whitelist,
        keep_original_if_single=keep_original_if_single,
    )
    sub_visible = _visible_indices(
        [*probe.subtitles, *({"tags": {"language": f.language}} for f in sub_files)],
        language_whitelist,
        keep_original_if_single=keep_original_if_single,
    )
    preferred = list(options.preferred_languages) or list(language_whitelist or [])
    default_audio = _pick_default_audio(probe.audio, audio_visible, preferred)
    surround = _surround_plan(probe.audio, audio_visible, options, default_audio)
    default_surround = _pick_default_surround(surround, probe.audio, default_audio, preferred,
                                              audio_visible)
    log.info(
        "packager.lang_filter",
        whitelist=language_whitelist or None,
        preferred=preferred or None,
        audio_total=len(probe.audio),
        audio_visible=len(audio_visible),
        default_audio=default_audio,
        surround=[s.source_index for s in surround] or None,
        default_surround=default_surround,
        sub_total=len(probe.subtitles),
        subtitle_files=len(sub_files) or None,
        sub_visible=len(sub_visible),
        track_languages=len(overrides) or None,
        video_renditions=len(inputs.video),
        inputs=inputs.kind,
    )

    # Stage everything through ffmpeg: shaka-packager doesn't encode
    # audio — it only packages — and doesn't read MKV for HEVC/H.264.
    # Subtitles are extracted next to the package.
    # v0 as a cut MP4: what its copy needs for the pictures hidden at its start.
    zero = _zero_of(inputs.primary.timeline, inputs.timestamp_offset, probe)
    hidden_start = _hidden_start(src, probe, zero)
    if hidden_start:
        log.info("packager.hidden_start", path=str(src))
    with tempfile.TemporaryDirectory(prefix=f"pkg-{item_id}-") as tmp:
        tmpdir = Path(tmp)
        packaging_source, audio_meta, surround_meta = _prepare_source(
            src, probe, tmpdir,
            audio_visible_indices=audio_visible,
            default_index=default_audio,
            surround=surround,
            surround_default=default_surround,
            timeline=inputs.primary.timeline,
            ts_offset=inputs.timestamp_offset,
            stereo_loudness=options.stereo_loudness,
            hidden_start=hidden_start,
        )
        stereo = _stereo_loudness_of(audio_meta, options.stereo_loudness)
        videos = [_StagedVideo(inputs.primary, packaging_source, probe,
                               ticked=bool(hidden_start))]
        missing = list(inputs.missing)
        for rung in inputs.video[1:]:
            staged = _remux_video(rung, tmpdir, inputs.timestamp_offset, codecs, missing=missing)
            if staged is not None:
                videos.append(staged)
        # On the remux's origin (_origin): the first video frame at 0, or
        # where the contract puts it.
        subs_left_out = list(outside or [])
        fonts_left_out: list[str] = []
        subtitle_meta = _extract_subtitles(
            src, probe, stage / "subs",
            visible_indices=sub_visible,
            timeline=inputs.primary.timeline,
            ts_offset=inputs.timestamp_offset,
            left_out=subs_left_out,
            hidden_start=bool(hidden_start),
        )
        converted = _convert_subtitle_files(
            sub_files, stage / "subs", tmpdir,
            first=len(probe.subtitles), visible_indices=sub_visible,
            shift=_file_shift(inputs.primary.timeline, inputs.timestamp_offset, probe),
            left_out=subs_left_out,
        )
        # subN of a file is numbered on from the source's own tracks, in
        # the order of the files (a file that failed keeps its number).
        from_files = {e["id"]: sub_files[int(e["id"].removeprefix("sub")) - len(probe.subtitles)]
                      for e in converted}
        subtitle_meta += converted
        # The fonts the original carries, which its styled subtitles are
        # drawn with: the original's own, as a transcoder's encode of it
        # (v0) carries none.
        font_meta = _extract_fonts(Path(source_path), stage / "subs", tmpdir, fonts_left_out)
        audio_language = (_track_language(probe.audio[default_audio])
                          if default_audio is not None else None)
        default_subtitle = _pick_default_subtitle(subtitle_meta, audio_language)
        for i, entry in enumerate(subtitle_meta):
            entry["default"] = i == default_subtitle
        log.info("packager.subs.default", audio_language=audio_language,
                 subtitle=subtitle_meta[default_subtitle]["id"]
                 if default_subtitle is not None else None)
        hdr10_found = _hdr10_metadata(inputs, probe, Path(source_path), videos)
        video_meta, audio_meta, surround_meta = _run_shaka_packager(
            packaging_source, videos, audio_meta, surround_meta, stage,
            segment_seconds=segment_seconds,
            hls_subtitles=options.hls_subtitles,
            subtitle_meta=subtitle_meta,
            hdr10_metadata=hdr10_found,
        )
        if probe.left_out:
            # A track's idx is its place in v0, which the catalog takes for
            # its place in the original where no ordinal says otherwise.
            at = _source_ordinals(probe.audio, original.audio, probe.left_out)
            for entry in [*audio_meta, *surround_meta]:
                entry["ordinal"] = at[entry["idx"]]
        remedy = PACKAGE_EXTRA if item_type == "extra" else REENCODE
        _check_lengths(stage / "hls", _as_packaged(videos, [*audio_meta, *surround_meta],
                                                   inputs.timestamp_offset),
                       Path(source_path), remedy)
        if hidden_start:
            _check_not_longer(stage / "hls" / inputs.primary.id / "playlist.m3u8", probe, zero)
        unread = _check_against_original(
            stage / "hls", videos, [*audio_meta, *surround_meta], inputs, Path(source_path),
            remedy)
        _check_whole(Path(source_path), [v.rung.path for v in videos], remedy)

    # Trickplay runs against the original source — only 1 frame
    # per TRICKPLAY_INTERVAL_SEC, so HEVC decode cost is small
    # (~30 s on a 90 min movie) and we don't need the
    # transmuxed intermediate to still exist.
    trickplay_meta = (_generate_trickplay(src, probe, stage / "trickplay")
                      if trickplay else None)

    # v2 manifest: self-describing catalog metadata at the top
    # level, no `source` block. If the catalog DB is ever lost,
    # the on-disk package alone tells you what the item is
    # (title, TMDB ID, episode coordinates) and how to reconstruct
    # the DB row from TMDB.
    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "itemId": item_id,
        "type": item_type or "",
        "title": title or "",
        "year": year,
        "tmdbId": tmdb_id,
        "durationMs": probe.duration_ms,
        "packagedAt": datetime.now(UTC).isoformat(),
        "packager": _packager_version(),
        "renditions": {
            "video": video_meta,
            # Stereo AAC, one per source track: what /info lists.
            "audio": audio_meta,
            # 5.1 companions (group audio-surround); a separate key so
            # readers that count or list `audio` see the same tracks
            # as before.
            "audioSurround": surround_meta,
        },
        "subtitles": subtitle_meta,
        # The fonts a styled subtitle is drawn with, where the original
        # carried any; a client that shows the WebVTT copies needs none.
        **({"fonts": font_meta} if font_meta else {}),
        "hls": {
            "master": "hls/master.m3u8",
            "segmentSeconds": segment_seconds,
            "audioGroups": ([AUDIO_GROUP] if audio_meta else [])
            + ([SURROUND_GROUP] if surround_meta else []),
            "subtitleGroup": SUBTITLE_GROUP if (
                options.hls_subtitles and any(s.get("hls") for s in subtitle_meta)
            ) else None,
        },
    }
    # What the files just written hold, as the deletion gate asks it of a
    # package's record; what can't be told is left out.
    measured.measure(manifest, stage)
    if item_type == "episode":
        # Episodes need their own coordinates + the parent series
        # title so the package self-describes as "Ghosts S01E03
        # Spies" with no DB lookup needed.
        manifest["seriesTitle"] = series_title or ""
        manifest["seasonNumber"] = season_number
        manifest["episodeNumber"] = episode_number
        ec = _episode_code(season_number, episode_number)
        if ec is not None:
            manifest["episodeCode"] = ec
    if trickplay_meta is not None:
        manifest["trickplay"] = trickplay_meta
    if manifest_extra:
        # Added, never replacing: the playback service and the catalog
        # read the packager's keys, and the swap checks what they name.
        clash = sorted(set(manifest_extra) & set(manifest))
        if clash:
            raise PackageError(f"manifest_extra would replace {', '.join(clash)}")
        manifest.update(manifest_extra)
    # The handoff's file, compared once more: one written over while this ran
    # fails the run before anything is put in place or handed over.
    check_made_from(inputs.contract.get("source"), Path(source_path),
                    PACKAGE_EXTRA if item_type == "extra" else REENCODE)
    found = {
        "end_missing": [name for name, _loss in unread],
        "hdr10": ["partial"] if hdr10_found is not None and hdr10_found.partial else [],
        "sound_left_out": [f"stream{i}" for i in probe.left_out],
        # _package_text_tracks' mark, taken off the entries.
        "subs_no_rendition": [s["id"] for s in subtitle_meta if s.pop("_no_rendition", False)],
        "fonts_left_out": fonts_left_out,
        "subs_left_out": subs_left_out,
        "subs_missing": [f.path.name for f in sub_files if f.gone],
    }
    if missing or lacking(found) or (trickplay and trickplay_meta is None):
        # Its storage may have been seen away only after the look that missed it.
        missed("the package lacks something", "")
    return Built(manifest, probe, from_files, stereo, tuple(missing), lacking(found),
                 tuple(loss for _name, loss in unread), inputs.contract.get("scan"))


def _open_staging(out_root: Path, grace_seconds: float) -> Path:
    """Create the run's staging folder, empty but for its sentinel.

    The item folder itself is never moved, emptied or created again (NFS
    bind mount lives here): chino-stream caches its path for the life of
    a pod and stats its .complete, other pods' NFS clients hold its handle
    (a folder created again is another inode, and their next request on
    the old handle fails), and chino-stream lists the shard folders,
    taking every folder in them with a .complete for an item, so nothing
    may go beside it. The next package is built inside it instead.

    What an earlier run left in it goes first: its staging folder (a run
    that crashed; an item packages on one replica at a time, as its
    events share a Kafka partition) and the packages it replaced whose
    grace period is over."""
    make_folder(PACKAGES_ROOT)              # a new volume has none yet
    make_below(PACKAGES_ROOT, out_root)
    _remove_replaced(out_root, grace_seconds)
    stage = out_root / STAGING_DIR
    if os.path.lexists(stage):
        _rmtree(stage)
    stage.mkdir()
    (stage / SENTINEL).write_text(json.dumps({
        "started_at": datetime.now(UTC).isoformat(),
        "pid": os.getpid(),
        "host": socket.gethostname(),
    }))
    return stage


def _verify_staged(stage: Path, manifest: dict[str, Any] | None = None) -> None:
    """Refuse a staged package that isn't whole: every playlist the master
    or the manifest names is there and ends (#EXT-X-ENDLIST), and every
    init section, segment, sidecar, styled original, font and trickplay
    sprite they reference is there, inside the package and, but for a
    sidecar (a track without a cue extracts to an empty file), not empty.
    The manifest is the staged
    manifest.json unless given (a library v2 package.json, which names its
    files under the same keys). Raises PackageError."""
    if manifest is None:
        manifest = json.loads((stage / MANIFEST_FILE).read_text())
    listings: dict[str, dict[str, int]] = {}
    missing: dict[str, None] = {}  # an ordered set: I-frame playlists name the segments again

    def size(rel: str) -> int | None:
        # One listing per folder: a film has thousands of segments, and
        # a folder listing is one NFS round trip where a stat each is not.
        folder, name = posixpath.split(rel)
        if folder not in listings:
            try:
                with os.scandir(stage / folder) as it:
                    listings[folder] = {e.name: e.stat(follow_symlinks=False).st_size
                                        for e in it if e.is_file(follow_symlinks=False)}
            except OSError:
                listings[folder] = {}
        return listings[folder].get(name)

    def need(base: str, uri: str, *, empty_ok: bool = False) -> str | None:
        rel = posixpath.normpath(posixpath.join(base, uri))
        if "://" in uri or posixpath.isabs(uri) or rel == ".." or rel.startswith("../"):
            missing[f"{uri} (outside the package)"] = None
            return None
        n = size(rel)
        if n is None or (n == 0 and not empty_ok):
            missing[rel if n is None else f"{rel} (empty)"] = None
            return None
        return rel

    playlists: dict[str, str] = {}  # rel path -> the folder its URIs resolve from
    master = need("", (manifest.get("hls") or {}).get("master") or "hls/master.m3u8")
    if master:
        for uri in hls.playlist_uris((stage / master).read_text()):
            rel = need(posixpath.dirname(master), uri)
            if rel:
                playlists[rel] = posixpath.dirname(rel)
    renditions = manifest.get("renditions") or {}
    for entry in [*renditions.get("video", []), *renditions.get("audio", []),
                  *renditions.get("audioSurround", [])]:
        if rel := need(entry["dir"], "playlist.m3u8"):
            playlists[rel] = entry["dir"]
    for sub in manifest.get("subtitles") or []:
        need("", sub["path"], empty_ok=True)
        if sub.get("format") == "vobsub":
            need("", posixpath.splitext(sub["path"])[0] + ".sub", empty_ok=True)
        if (sub.get("styled") or {}).get("path"):
            need("", sub["styled"]["path"])
        if sub.get("hls") and (rel := need(sub["hls"], "playlist.m3u8")):
            playlists[rel] = sub["hls"]
    for font in manifest.get("fonts") or []:
        need("", font["path"])
    for rel, folder in playlists.items():
        text = (stage / rel).read_text()
        if "#EXT-X-ENDLIST" not in text:
            missing[f"{rel} (no #EXT-X-ENDLIST)"] = None
        for uri in dict.fromkeys(hls.playlist_uris(text)):
            need(folder, uri)
    trickplay = manifest.get("trickplay")
    if trickplay and (vtt := need("", trickplay["vttPath"])):
        sprites = re.findall(r"^([^#\s]+\.jpg)#", (stage / vtt).read_text(), re.MULTILINE)
        for sprite in dict.fromkeys(sprites):
            need(posixpath.dirname(vtt), sprite)
    if missing:
        names = list(missing)
        raise PackageError(
            f"package incomplete, not swapped in: {len(names)} missing: "
            + ", ".join(names[:5]) + (", ..." if len(names) > 5 else ""),
            reasons.NOT_WHOLE,
        )


def _swap_in(out_root: Path, stage: Path) -> list[Path]:
    """Move the staged package into the item folder in place of the live
    one. Returns what it replaced, renamed <name>.old-<stamp> beside it.

    Entry by entry, subs/ and trickplay/ first and hls/ (the master's
    tree) last: the live one is renamed within the item folder, so NFS
    clients that have it cached keep reading it (the grace period), and
    the staged one moved up from the staging folder, which no reader has
    ever looked into. Between the two renames the entry is missing.
    manifest.json is replaced last, in one rename: readers get the old
    manifest or the new one, whole, and the new one only once everything
    it names is in place. A failure up to there moves everything back.
    Then what the old package had beyond the new one is retired too, and
    .complete is written."""
    stamp = datetime.now(UTC).strftime(_STAMP)
    names = sorted((p.name for p in stage.iterdir() if p.name not in (SENTINEL, MANIFEST_FILE)),
                   key=lambda name: (name == "hls", name))
    replaced: list[Path] = []
    moved: list[tuple[Path, Path]] = []
    try:
        for name in names:
            live = out_root / name
            if os.path.lexists(live):
                old = out_root / f"{name}{_OLD}{stamp}"
                os.rename(live, old)
                moved.append((live, old))
                replaced.append(old)
            os.rename(stage / name, live)
            moved.append((stage / name, live))
        os.replace(stage / MANIFEST_FILE, out_root / MANIFEST_FILE)
    except BaseException:
        for src, dst in reversed(moved):
            try:
                os.rename(dst, src)
            except OSError as e:
                log.error("packager.swap.undo_failed", path=str(dst), error=str(e)[:200])
        raise
    # The new manifest names none of what is left: a trickplay folder the
    # new run didn't write, a stray file of an older packager.
    keep = {*names, MANIFEST_FILE, STAGING_DIR, ".complete", ".failed"}
    for entry in sorted(out_root.iterdir()):
        if entry.name in keep or _REPLACED.match(entry.name):
            continue
        old = out_root / f"{entry.name}{_OLD}{stamp}"
        try:
            os.rename(entry, old)
            replaced.append(old)
        except OSError as e:
            log.warning("packager.swap.retire_failed", path=str(entry), error=str(e)[:200])
    _write_atomic(out_root / ".complete", (datetime.now(UTC).isoformat() + "\n").encode())
    (out_root / ".failed").unlink(missing_ok=True)
    shutil.rmtree(stage, ignore_errors=True)
    return replaced


def _remove_after(paths: list[Path], seconds: float) -> None:
    """Remove a replaced package once the grace period is over, on a timer
    thread. When the process exits first, the item's next run or the
    startup sweep (sweep_leftovers) removes it."""
    if not paths:
        return

    def remove() -> None:
        gone = [p.name for p in paths if _remove(p)]
        log.info("packager.replaced.removed", dir=str(paths[0].parent), removed=gone)

    if seconds <= 0:
        remove()
        return
    timer = threading.Timer(seconds, remove)
    timer.daemon = True
    timer.start()


def _remove_replaced(item_root: Path, grace_seconds: float) -> int:
    """Remove the entries of replaced packages in one item folder whose
    grace period is over (by the stamp in their names). Returns how many
    went."""
    now = time.time()
    removed = 0
    try:
        with os.scandir(item_root) as it:
            names = [e.name for e in it]
    except OSError:
        return 0
    for name in names:
        m = _REPLACED.match(name)
        if not m:
            continue
        try:
            at = datetime.strptime(m["stamp"], _STAMP).replace(tzinfo=UTC).timestamp()
        except ValueError:
            continue
        if at + grace_seconds <= now and _remove(item_root / name):
            removed += 1
    return removed


def sweep_leftovers(
    grace_seconds: float, *, stale_after_seconds: float = STALE_STAGING_SECONDS,
) -> int:
    """Clear what runs that ended uncleanly left in the item folders: the
    packages swaps replaced whose grace period is over (their timer died
    with its process) and the staging folders of runs that started more
    than stale_after_seconds ago (the run died; a younger one may be
    another replica's, at work). Returns how many entries went. Walks
    every item folder, so it runs at startup off the worker thread."""
    t0 = time.monotonic()
    cutoff = time.time() - stale_after_seconds
    items = removed = 0
    for category in sorted({*_CATEGORY_BY_TYPE.values(), "other"}):
        for shard in _subdirs(PACKAGES_ROOT / category):
            for item in _subdirs(shard):
                items += 1
                removed += _remove_replaced(item, grace_seconds)
                stage = item / STAGING_DIR
                if _started_before(stage, cutoff) and _remove(stage):
                    log.info("packager.sweep.dead_run", dir=str(item))
                    removed += 1
    log.info("packager.sweep.done", items=items, removed=removed,
             elapsed_s=round(time.monotonic() - t0, 1))
    return removed


def _subdirs(path: Path) -> list[Path]:
    try:
        with os.scandir(path) as it:
            return [Path(e.path) for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _started_before(stage: Path, cutoff: float) -> bool:
    """Whether the run a staging folder belongs to started before cutoff,
    by its sentinel (the folder itself when the run died before writing
    one). False without a staging folder."""
    for path in (stage / SENTINEL, stage):
        try:
            return path.stat().st_mtime < cutoff
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return False


def _rmtree(path: Path) -> None:
    """shutil.rmtree that passes over what is gone already: the startup
    sweep's thread and a run remove the same old staging folder. On a storage
    of several, its mark is read right before (storage.ensure), and what a
    step of a killed run still brings into it goes with it."""
    def failed(_function: object, _path: str, info: tuple) -> None:
        if not isinstance(info[1], FileNotFoundError):
            raise info[1]

    storage.ensure()
    if storage.current is not None:
        with suppress(OSError):
            shutil.rmtree(path, onerror=failed)
            return
    shutil.rmtree(path, onerror=failed)


def _remove(path: Path) -> bool:
    try:
        if path.is_dir() and not path.is_symlink():
            _rmtree(path)
        else:
            storage.ensure()
            path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("packager.remove_failed", path=str(path), error=str(e)[:200])
        return False
    return True


def _write_failed(out_root: Path, error: Exception) -> None:
    """The .failed sentinel, for operators. Best effort: an item folder
    that can't be written must not hide the error that failed the run."""
    try:
        (out_root / ".failed").write_text(
            json.dumps({"error": str(error), "at": datetime.now(UTC).isoformat()}, indent=2)
        )
    except OSError as e:
        log.warning("packager.failed_unwritable", dir=str(out_root), error=str(e)[:200])


def _ffprobe(path: Path) -> _Probe:
    try:
        out = run_tool(
            [
                "ffprobe",
                "-v", "error",
                "-print_format", "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            reads=(path,),
            capture_output=True,
            check=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as e:
        e.reason_code = reasons.unread(path)  # ffprobe refuses the file
        raise
    raw = json.loads(out.stdout)
    fmt = raw.get("format", {})
    duration_ms = int(float(fmt.get("duration", "0")) * 1000)
    streams = raw.get("streams", [])

    videos = [s for s in streams if s.get("codec_type") == "video"]
    # Cover art rides along as a "video" stream with attached_pic set;
    # the picture is the first video stream that isn't one.
    video = next(
        (s for s in videos if not (s.get("disposition") or {}).get("attached_pic")),
        videos[0] if videos else {},
    )
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
    try:
        bit_rate = int(fmt.get("bit_rate") or 0) or None
    except (TypeError, ValueError):
        bit_rate = None
    return _Probe(
        container=fmt.get("format_name", ""),
        duration_ms=duration_ms,
        video=video,
        audio=audio,
        subtitles=subtitles,
        video_index=video.get("index") if video else None,
        bit_rate=bit_rate,
        start_time=_start_time(fmt),
    )


def probe_source(path: Path) -> dict[str, Any]:
    """What the catalog keeps of a title's source file, in the names of
    the transcoder's renditions.json source block: ffprobe's codec name
    and the picture's coded size (`codec`, `width`, `height`), the
    container's duration and overall bit rate (`durationMs`, `bitRate`).
    What ffprobe can't tell is left out; {} when the file can't be probed, or
    not read: the package is in its place by then, and a wait would build it
    again."""
    try:
        probe = _ffprobe(path)
    except (OSError, ValueError, subprocess.CalledProcessError, NotReady) as e:
        log.warning("packager.source_probe_failed", path=str(path), error=str(e)[:200])
        return {}
    out: dict[str, Any] = {}
    if probe.video.get("codec_name"):
        out["codec"] = str(probe.video["codec_name"]).lower()
    width, height = int(probe.video.get("width") or 0), int(probe.video.get("height") or 0)
    if width > 0 and height > 0:
        out["width"], out["height"] = width, height
    if probe.duration_ms > 0:
        out["durationMs"] = probe.duration_ms
    if probe.bit_rate:
        out["bitRate"] = probe.bit_rate
    return out


# The transcoder's default caps for a movie or an extra (its README, "Caps"):
# the video bit rate up to 1080 lines and of a 4K picture, and the file size.
# A file above one is encoded, not played as it is.
_CAP_BPS_1080, _CAP_BPS_4K = 8_000_000, 14_000_000
_CAP_BYTES = 15 * 1024 ** 3


def needs_encode(path: Path) -> str | None:
    """Why this file cannot go into a library package as it is, as far as the
    file itself says: a codec such a package does not take, or above a default
    cap. None when it can. A file that cannot be probed cannot."""
    try:
        probe = _ffprobe(path)
        size = path.stat().st_size
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        return f"it can't be probed: {e}"
    codec = str(probe.video.get("codec_name") or "unknown").lower()
    if codec != "hevc":
        return f"video codec {codec}"
    width, height = int(probe.video.get("width") or 0), int(probe.video.get("height") or 0)
    cap = _CAP_BPS_4K if height >= 2000 or width >= 3200 else _CAP_BPS_1080
    # The video's own rate where the stream says it, else the file's less what
    # its audio streams say.
    rate = int(probe.video.get("bit_rate") or 0) or max(0, (probe.bit_rate or 0) - sum(
        int(a.get("bit_rate") or 0) for a in probe.audio))
    if rate > cap:
        return f"{rate / 1_000_000:.1f} Mbit/s of video, above {cap // 1_000_000}"
    if size > _CAP_BYTES:
        return f"{size} bytes, above 15 GiB"
    return None


# ISO 639-2 (bibliographic + terminology) -> 639-1 for the languages a
# catalog realistically carries, so a whitelist / preference of "de"
# matches tracks tagged "ger" or "deu" (and "en" matches "eng").
_ISO639_1 = {
    "eng": "en", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr",
    "spa": "es", "ita": "it", "jpn": "ja", "zho": "zh", "chi": "zh",
    "por": "pt", "rus": "ru", "nld": "nl", "dut": "nl", "swe": "sv",
    "nor": "no", "nob": "nb", "nno": "nn", "dan": "da", "fin": "fi",
    "pol": "pl", "ces": "cs", "cze": "cs", "slk": "sk", "slo": "sk",
    "hun": "hu", "ron": "ro", "rum": "ro", "tur": "tr", "ell": "el",
    "gre": "el", "heb": "he", "ara": "ar", "hin": "hi", "kor": "ko",
    "tha": "th", "vie": "vi", "ukr": "uk", "hrv": "hr", "srp": "sr",
    "slv": "sl", "bul": "bg", "cat": "ca", "ind": "id", "msa": "ms",
    "may": "ms", "fas": "fa", "per": "fa", "isl": "is", "ice": "is",
    "roh": "rm", "lat": "la", "est": "et", "lav": "lv", "lit": "lt",
}


def _lang_key(tag: str | None) -> str:
    """Comparable language key: ISO 639-1 when known ('ger' -> 'de'),
    the bare primary subtag otherwise ('de-CH' -> 'de', 'gsw' -> 'gsw')."""
    t = (tag or "und").strip().lower().replace("_", "-").split("-")[0]
    return _ISO639_1.get(t, t) or "und"


# ISO 639-1 -> ISO 639-2: _ISO639_1 turned round, the terminology code
# where a language has two ('de' -> 'deu'), as the table lists it first.
_ISO639_2 = {two: three for three, two in reversed(_ISO639_1.items())}


def iso639_2(tag: str | None) -> str | None:
    """A language as BCP 47 or ISO 639-2 names it ('en', 'pt-BR', 'eng',
    'zxx') as the ISO 639-2 code a trackLanguages override takes: its
    primary subtag, a two-letter one by _ISO639_2, a three-letter one as
    it is. None for und, a two-letter code the table doesn't know, and
    anything else."""
    t = (tag or "").strip().lower().replace("_", "-").split("-")[0]
    if len(t) == 2:
        return _ISO639_2.get(t)
    return t if _LANGUAGE_CODE.match(t) and t != "und" else None


def _track_language(stream: dict[str, Any]) -> str:
    """The track's language: the lowercased language tag of a probed
    audio/subtitle stream, which is its trackLanguages override once
    _with_track_languages has run. Falls back to 'und' (the IETF
    undefined tag) for tracks without an explicit tag — those are
    *always* kept regardless of the whitelist so a missing/wrong tag
    doesn't silently hide a source's only track."""
    tags = stream.get("tags") or {}
    return (tags.get("language") or "und").lower()


# The kinds of track a trackLanguages entry names.
_TRACK_KINDS = ("audio", "subtitle")
_LANGUAGE_CODE = re.compile(r"^[a-z]{3}$")


def _language_code(value: Any) -> str | None:
    """A language as the item record spells it: an ISO 639-2 code, B or T
    form ('ger', 'deu'), zxx and und included, lowercased. None for
    anything else."""
    if not isinstance(value, str):
        return None
    code = value.strip().lower()
    return code if _LANGUAGE_CODE.match(code) else None


def _track_overrides(entries: list[Any] | None) -> dict[tuple[str, int], str]:
    """The item record's trackLanguages as {(kind, ordinal): language}. An
    entry counts when its kind is "audio" or "subtitle", its ordinal an
    int >= 0 (the track's place among the source's tracks of that kind,
    in ffprobe order) and its language a code (_language_code); any other
    is ignored, logged. A track named twice takes the last entry."""
    out: dict[tuple[str, int], str] = {}
    for entry in entries or []:
        ok = isinstance(entry, dict)
        kind = entry.get("kind") if ok else None
        ordinal = entry.get("ordinal") if ok else None
        language = _language_code(entry.get("language")) if ok else None
        if (kind not in _TRACK_KINDS or not isinstance(ordinal, int)
                or isinstance(ordinal, bool) or ordinal < 0 or language is None):
            log.warning("packager.track_language.ignored", entry=str(entry)[:200])
            continue
        out[(kind, ordinal)] = language
    return out


def _source_ordinals(
    packaged: list[dict[str, Any]], source: list[dict[str, Any]] | None,
    left_out: tuple[int, ...] = (),
) -> list[int]:
    """Each packaged track's ordinal among the source's tracks of its kind.
    The packaged file (v0) is the source itself or the transcoder's encode
    of it, which carries every audio track (but those its handoff leaves
    out, `left_out` by stream index, which are passed over) and the subtitle
    tracks Matroska can stream-copy, in the source's order: each of its
    tracks is the source's next one of the same codec. Without the source's
    tracks, or when they don't line up, the packaged order is the
    source's."""
    same = list(range(len(packaged)))
    if source is None:
        return same
    out: list[int] = []
    j = 0
    for stream in packaged:
        codec = stream.get("codec_name")
        while j < len(source) and (source[j].get("codec_name") != codec
                                   or source[j].get("index") in left_out):
            j += 1
        if j == len(source):
            return same
        out.append(j)
        j += 1
    return out


def _with_track_languages(
    probe: _Probe, overrides: dict[tuple[str, int], str], source: _Probe | None,
) -> _Probe:
    """The probe with each audio and subtitle track's language tag replaced
    by its override, found by the track's ordinal in the source
    (_source_ordinals; `source` is the source's probe when v0 is an encode
    of it). A track without an override keeps its tag; an override that
    names no packaged track is ignored, logged."""
    applied: list[str] = []
    used: set[tuple[str, int]] = set()

    def apply(kind: str, streams: list[dict[str, Any]],
              in_source: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        ordinals = _source_ordinals(streams, in_source, probe.left_out)
        for stream, ordinal in zip(streams, ordinals, strict=True):
            language = overrides.get((kind, ordinal))
            if language is None:
                out.append(stream)
                continue
            used.add((kind, ordinal))
            applied.append(f"{kind} {ordinal}: {_track_language(stream)} -> {language}")
            out.append({**stream, "tags": {**(stream.get("tags") or {}), "language": language}})
        return out

    audio = apply("audio", probe.audio, source.audio if source else None)
    subtitles = apply("subtitle", probe.subtitles, source.subtitles if source else None)
    log.info("packager.track_languages", applied=applied or None,
             unmatched=[f"{k} {o}" for k, o in sorted(set(overrides) - used)] or None)
    return replace(probe, audio=audio, subtitles=subtitles)


def _probe_of_source(packaged: Path, source: Path) -> _Probe | None:
    """The source's own probe when the packaged file (v0) is the
    transcoder's encode of it, for _source_ordinals: the trackLanguages
    ordinals count the source's tracks. None when v0 is the source, or the
    source is not there. A probe that fails is not "there is none", or the
    languages would go to other tracks: a storage that fails it is waited for,
    and a file that fails it twice fails the run (_by_tool)."""
    what = "the original's tracks can't be read"
    if packaged == source or not _is_there(what, source):
        return None
    return _by_tool(what, source, lambda: _ffprobe(source))


def _check_left_out(
    packaged: _Probe, original: _Probe | None, left_out: tuple[int, ...], remedy: str,
) -> None:
    """Refuse a handoff whose soundLeftOut doesn't say truly which of the
    original's sound v0 lacks: the package would lose sound unsaid, or give
    one track another's language. It may name sound streams of the original
    alone, and v0's tracks have to be the others, in their order, by codec
    (the transcoder copies each). A package without sound is one whose
    handoff names them all.

    A track of another channel count than the one it stands for is refused
    where that count is one a named track of its codec has: the handoff may
    name the wrong one. A count that differs alone refuses nothing: ffprobe
    tells a cut file's count of the start it hides, and v0 carries the sound
    from the film's start on, which may have another layout."""
    if original is None:
        raise PackageError("the handoff leaves sound out (soundLeftOut), and v0 is no encode of "
                           f"an original that is there: {remedy}")
    streams = [s.get("index") for s in original.audio]
    if unknown := [str(i) for i in left_out if i not in streams]:
        raise PackageError(f"the handoff's soundLeftOut names stream {', '.join(unknown)}, no "
                           f"sound track of the original: {remedy}")
    kept = [s for s in original.audio if s.get("index") not in left_out]
    if kept and not packaged.audio:
        had = ", ".join(_heard(_track_language(s)) for s in original.audio)
        raise PackageError(f"the package has no sound and its source has ({had}): {remedy}",
                           reasons.NOT_WHOLE)
    named = {(s.get("codec_name"), s.get("channels")) for s in original.audio
             if s.get("index") in left_out and s.get("channels")}
    if ([s.get("codec_name") for s in packaged.audio] != [s.get("codec_name") for s in kept]
            or any(b.get("channels") and a.get("channels") != b["channels"]
                   and (a.get("codec_name"), a.get("channels")) in named
                   for a, b in zip(packaged.audio, kept, strict=True))):
        raise PackageError("v0's sound tracks are not the original's without those the handoff "
                           f"leaves out ({len(packaged.audio)} against {len(kept)}): {remedy}",
                           reasons.NOT_WHOLE)


# The tags that name no language: undetermined, and no linguistic content
# (a track without dialogue). No whitelist hides such a track, and no
# subtitle is foreign to it.
_NO_LANGUAGE = frozenset({"und", "zxx"})


def _visible_indices(
    streams: list[dict[str, Any]],
    whitelist: list[str] | None,
    *,
    keep_original_if_single: bool,
) -> set[int]:
    """Return the set of stream indices marked *visible to the client*
    given the language whitelist. We never *drop* tracks at the
    packager level — every audio and every text subtitle is still
    encoded into the packaged output so a power-user / future feature
    can opt back into the hidden tracks. The whitelist only controls
    which tracks the standard UI lists in its menu.

    Rules, in order:
      1. Empty/None whitelist → every track is visible.
      2. Streams tagged 'und' (undefined) are always visible — better
         to surface a wrongly-tagged track than hide the only one — and
         so are those tagged 'zxx' (no linguistic content): no language
         to filter by, and often a dialogue-free film's only track.
      3. Streams whose language is in the whitelist are visible, compared
         as ISO 639-1 keys ('ger'/'deu' match 'de').
      4. If the result is empty AND `keep_original_if_single` is True
         AND the source has exactly one distinct language, mark every
         stream visible. Anime / foreign-only fallback.
    """
    if not whitelist:
        return set(range(len(streams)))
    wanted = {_lang_key(w) for w in whitelist}
    visible: set[int] = set()
    for i, s in enumerate(streams):
        key = _lang_key(_track_language(s))
        if key in _NO_LANGUAGE or key in wanted:
            visible.add(i)
    if visible:
        return visible
    if keep_original_if_single:
        distinct = {_lang_key(_track_language(s)) for s in streams}
        distinct -= _NO_LANGUAGE
        if len(distinct) == 1:
            return set(range(len(streams)))
    return visible


def _is_commentary(stream: dict[str, Any]) -> bool:
    """Whether an audio track is a commentary, as the record logic reads its
    stream: its disposition says so (comment), or its title does
    (libv2_records' says_commentary: "Commentary", "Kommentar",
    "Commentaire", "Comentario", "Commento", "Commentaar", unless a negation
    takes it back, as "No commentary" and "Kommentarlos" do)."""
    disp = stream.get("disposition") or {}
    return bool(disp.get("comment")) or rec.says_commentary((stream.get("tags") or {}).get("title"))


def _is_description(stream: dict[str, Any]) -> bool:
    """Whether an audio track is an audio description, as the record logic
    reads its stream (libv2_records' audio_purpose): by its disposition
    (visual_impaired, descriptions) or its title."""
    return rec.audio_purpose(stream)[0] == "description"


def _is_main_audio(stream: dict[str, Any]) -> bool:
    """Whether an audio track is for the film as it plays: no commentary
    (_is_commentary) and no audio description (_is_description). Neither is
    ever the default nor its language's 5.1 companion."""
    return not (_is_commentary(stream) or _is_description(stream))


def _pick_default_audio(
    streams: list[dict[str, Any]],
    visible: set[int],
    preferred: list[str],
) -> int | None:
    """The one audio track marked DEFAULT=YES: the first preferred
    language that has a track wins; within a language, a visible track for
    the film as it plays — no commentary, no audio description
    (_is_main_audio) — flagged default in the source, else the first one. No
    preference match -> the source's default-flagged track, else the first
    visible track. A commentary or an audio description is the default only
    where nothing else of its language is there."""
    if not streams:
        return None

    def rank(i: int) -> tuple[bool, bool, bool, int]:
        s = streams[i]
        return (
            i not in visible,
            not _is_main_audio(s),
            not (s.get("disposition") or {}).get("default"),
            i,
        )

    keys = [_lang_key(_track_language(s)) for s in streams]
    for pref in preferred:
        want = _lang_key(pref)
        candidates = [i for i, k in enumerate(keys) if k == want]
        if candidates:
            return min(candidates, key=rank)
    return min(range(len(streams)), key=rank)


def _pick_default_subtitle(
    entries: list[dict[str, Any]], audio_language: str | None,
) -> int | None:
    """The one subtitle track marked default, if any (the manifest's
    `default`): a visible forced track (it shows what the audio doesn't
    say in its language: a line in another one, a sign) that isn't in a
    foreign language. In the language of the default audio track first,
    else in no known language; any forced track when the audio's language
    isn't known (und, zxx, no audio). No other track is default, whatever
    the source flags: ffmpeg flags the first subtitle default when a file
    has several and flags none (Sintel's German on an English film, after
    the transcoder's remux), and full subtitles shown by themselves are the
    viewer's choice, not the package's."""
    forced = [i for i, e in enumerate(entries) if e.get("forced") and e.get("visible", True)]
    audio = _lang_key(audio_language)
    if audio in _NO_LANGUAGE:
        return forced[0] if forced else None
    keys = {i: _lang_key(entries[i].get("language")) for i in forced}
    same = [i for i in forced if keys[i] == audio]
    unknown = [i for i in forced if keys[i] in _NO_LANGUAGE]
    return (same or unknown or [None])[0]


@dataclass(frozen=True)
class _SurroundTrack:
    source_index: int
    mode: str        # "copy" | "encode"
    codec: str       # ffmpeg codec name: eac3 | ac3
    hls_codec: str   # CODECS token: ec-3 | ac-3
    bitrate: str


def _surround_plan(
    streams: list[dict[str, Any]],
    visible: set[int],
    options: PackageOptions,
    default_index: int | None = None,
) -> list[_SurroundTrack]:
    """Which source tracks get a 5.1 companion: every surround track — more
    than two channels, as a record's essence counts surround — that a
    client offers (`visible`) or that is the default one (`default_index`),
    but a commentary or an audio description (_is_main_audio), the first
    such track per language (a second English one would be a duplicate; an
    audio description first in its language would take its main track's
    place). A track the language whitelist hides, and that isn't the
    default, gets none where one of those gets one: no client offers it,
    and its stereo rendition is made as before. Where none of those is
    surround, though, the first surround track for the film keeps its
    companion, hidden though it is, and no other: a package keeps a 5.1 of
    an original that has one, so its record's essence keeps surround and
    the deletion gate doesn't hold the original for it. The default one
    keeps its companion where it is hidden too (no track shown, or a
    preferred language the whitelist hides). A hidden track's companion is
    hidden as its stereo rendition is. Stream-copied when the track already
    is a 5.1 of the target codec (an E-AC-3 5.1, Atmos included), encoded to
    5.1 otherwise: DTS, TrueHD, FLAC, PCM, AC-3 when the target is E-AC-3, a
    7.1 downmixed, fewer channels upmixed."""
    codec = (options.surround_codec or "off").lower()
    if codec not in _SURROUND_CODECS:
        return []
    film = [i for i, s in enumerate(streams)
            if int(s.get("channels") or 0) > 2 and _is_main_audio(s)]
    offered = [i for i in film if i in visible or i == default_index]
    plan: list[_SurroundTrack] = []
    seen: set[str] = set()
    for i in offered or film[:1]:
        s = streams[i]
        channels = int(s.get("channels") or 0)
        key = _lang_key(_track_language(s))
        if key in seen:
            continue
        seen.add(key)
        same = (s.get("codec_name") or "").lower() == codec and channels == SURROUND_CHANNELS
        plan.append(_SurroundTrack(i, "copy" if same else "encode", codec,
                                   _SURROUND_CODECS[codec], options.surround_bitrate))
    return plan


def _pick_default_surround(
    plan: list[_SurroundTrack],
    streams: list[dict[str, Any]],
    default_index: int | None,
    preferred: list[str],
    visible: set[int] | None = None,
) -> int | None:
    """The source index of the one 5.1 rendition marked DEFAULT=YES, so the
    5.1 group has exactly one, as the stereo group does: a visible one
    (`visible`, None: all) before a hidden one; the default stereo track's
    own companion; else the 5.1 rendition in the default track's language
    (a companion of another track of it); else the one in the first
    preferred language that has one; else the first. None without 5.1
    renditions. (The plan holds at most one per language.)"""
    if not plan:
        return None
    default_key = (_lang_key(_track_language(streams[default_index]))
                   if default_index is not None else None)
    wanted = [_lang_key(p) for p in preferred]

    def rank(s: _SurroundTrack) -> tuple[bool, bool, bool, int]:
        key = _lang_key(_track_language(streams[s.source_index]))
        return (visible is not None and s.source_index not in visible,
                s.source_index != default_index, key != default_key,
                wanted.index(key) if key in wanted else len(wanted))

    return min(plan, key=rank).source_index




@dataclass(frozen=True)
class _Origin:
    """Where a package's 0 is on its input's timeline, the same for every
    ffmpeg pass that writes a track or a script of the package: the
    transmux (the video, the stereo renditions and their signals, the 5.1
    companions), a rung's remux, a subtitle track's sidecar and the script
    of a styled one. With `copyts`, the input's timestamps are kept
    (-copyts); without, they are ffmpeg's own normalisation, counted from
    the file's start. Either way every output moves them by `offset`
    seconds (-output_ts_offset). `lead`: how long before the package's 0
    the input's earliest stream starts, where it does (an audio track's
    priming before the first video frame), else 0."""
    copyts: bool = False
    offset: float = 0.0
    lead: float = 0.0
    # An MP4 read with its edit list as a plain shift of each track's times
    # (_extract_subtitles, a hidden start).
    shifted: bool = False

    @property
    def input_args(self) -> list[str]:
        edits = ["-advanced_editlist", "0"] if self.shifted else []
        return [*edits, *(["-copyts"] if self.copyts else [])]

    @property
    def output_args(self) -> list[str]:
        """An output's own: each output file of a run takes them."""
        return _ts_offset(self.offset)

    @property
    def signal_args(self) -> list[str]:
        """A stereo rendition's signal's (_stereo_signals): the MP4's
        timeline, `lead` later, so that it starts at 0 or after it. NUT holds
        no time before 0: its muxer moved such a signal by its first
        timestamp, and its lift came out that much later than its rendition
        (_lift_args moves it back)."""
        return _ts_offset(self.offset + self.lead)


def _ts_offset(seconds: float) -> list[str]:
    seconds = round(seconds, 6)
    return ["-output_ts_offset", f"{seconds:.6f}"] if seconds else []


# ffmpeg's normalisation puts a pass's 0 at the file's start, the earliest of
# its streams, and that is not the same instant on every version: ffmpeg 7.1
# reads a Matroska audio track with a codec delay (an AAC track ffmpeg muxed:
# 1024 samples, 21 ms at 48 kHz; Opus: 6.5 ms) from that delay before 0, 9.0
# from 0. The first video frame is at the same time on both: a package's 0 is
# that frame (_origin). The normalisation itself stays: under -copyts, ffmpeg
# leaves the timestamp jumps of an MPEG-TS source as they are (a recording
# whose clock jumps by an hour came out an hour long), which it otherwise
# makes continuous.
#
# A run over a container whose timestamps may jump (its demuxer's
# AVFMT_TS_DISCONT: MPEG-TS, MPEG-PS, FLV, Ogg and these) is not normalised by
# the file's start but by the start of the streams it reads (ffmpeg's
# "Correcting start time" of its input), and not alike on every version: 9.0
# by the later of the file's start and the earliest of those streams, 7.1 by
# the earliest of them (in its correct_input_start_times the seek's start
# binds as `(start + cond) ? seek : 0`). A run that reads the video and the
# audio starts at the earliest of them on both (no file's start is later).
# One that reads none of them, a subtitle run, differs where a subtitle starts
# over 1 s before them (the file's start leaves it out, and 9.0 put the run's
# events that much early). Such a run keeps its timestamps (-copyts), the
# first frame moved to 0: ffmpeg makes the clock jumps of a run continuous
# from its video and audio packets alone, so it loses nothing by it.
_TS_DISCONT = frozenset({"mpegts", "mpegtsraw", "mpeg", "flv", "live_flv", "kux", "ogg", "hls",
                         "m4v", "dhav", "dvdvideo", "ty", "rcwt"})


def _origin(timeline: str, ts_offset: float, probe: _Probe,
            streams: list[dict[str, Any]] | None = None) -> _Origin:
    """The package's origin on an input of `timeline` (VideoInput.timeline),
    `probe` its probe, for a run that reads `streams` of it (None: the
    video and every audio stream, as the transmux): `keep`, the contract's
    shared timeline as it is (-copyts); `offset`, the original moved onto
    it by the contract's timestampOffset (`ts_offset`, -copyts);
    `normalize`, ffmpeg's normalisation of that run (_normalised_by), moved
    by its distance to the first video frame (the video stream's
    start_time), which lands that frame at 0 — nothing where the run's
    normalisation starts with it, as before; a run over a container whose
    timestamps may jump that reads neither video nor audio, its timestamps
    kept and that frame moved to 0 (_TS_DISCONT). A track that starts before
    that frame (an audio track's priming, a lead) starts before 0, and the
    MP4's edit list trims what is before 0, as ever (the origin's `lead`);
    a subtitle event, its sidecar keeps from 0 (_clip_before_zero). A
    `normalize` input whose video has no start is ffmpeg's normalisation
    alone, as before."""
    if timeline in ("keep", "offset"):
        offset = ts_offset if timeline == "offset" else 0.0
        # Kept, the earliest stream is at the file's start.
        return _Origin(copyts=True, offset=offset,
                       lead=_lead_of((probe.start_time or 0.0) + offset))
    video = _start_time(probe.video)
    if video is None:
        return _Origin()
    if streams is not None and _jumps(probe) and not any(
            s is probe.video or any(s is a for a in probe.audio) for s in streams):
        return _Origin(copyts=True, offset=-video)
    # Normalised, the earliest stream is at 0 (ffmpeg normalises by no start
    # where the file has none).
    offset = round((_normalised_by(probe, streams) or 0.0) - video, 6)
    return _Origin(offset=offset, lead=_lead_of(offset))


def _jumps(probe: _Probe) -> bool:
    """Whether the input's container may jump in time (_TS_DISCONT)."""
    return bool(set(probe.container.split(",")) & _TS_DISCONT)


def _normalised_by(probe: _Probe, streams: list[dict[str, Any]] | None) -> float | None:
    """The time ffmpeg's normalisation of a run puts at 0: the file's start,
    or, in a container whose timestamps may jump (_TS_DISCONT), the earliest
    start of the streams the run reads (`streams`; None: the video and every
    audio stream), which is no earlier than the file's start for a run that
    reads them."""
    if not _jumps(probe):
        return probe.start_time
    read = [probe.video, *probe.audio] if streams is None else streams
    starts = [s for s in map(_start_time, read) if s is not None]
    return min(starts) if starts else probe.start_time


def _file_shift(timeline: str, ts_offset: float, probe: _Probe) -> float:
    """How far the package's origin moves a subtitle file next to the
    source: its times count from the media file's start, as a player counts
    them — the start of the source's own clock (Matroska's, MP4's: 0), or a
    container's whose clock runs from elsewhere, an MPEG-TS's (_TS_DISCONT),
    its file's start — and go where the source's own times go (_raw_shift);
    on a contract, the source moved onto its timeline (timestampOffset),
    whatever file v0 is."""
    start = (probe.start_time or 0.0) if _jumps(probe) else 0.0
    if timeline == "keep":
        return round(ts_offset, 6)
    return round(_raw_shift(timeline, ts_offset, probe) + start, 6)


def _raw_shift(timeline: str, ts_offset: float, probe: _Probe) -> float:
    """How far the package's origin moves a time on the input's own clock
    (its timestamps as they are, -copyts): a file that keeps that clock —
    mkvextract's VobSub pair — is moved by as much to be on it. As is, the
    first video frame to 0 (no video start: the file's start, ffmpeg's
    normalisation); on a contract's input, its offset."""
    if timeline == "keep":
        return 0.0
    if timeline == "offset":
        return ts_offset
    video = _start_time(probe.video)
    return round(-(video if video is not None else (probe.start_time or 0.0)), 6)


def _lead_of(earliest: float) -> float:
    """How long before the package's 0 a stream starting at `earliest`
    there starts; 0 for one at 0 or after it."""
    return round(max(0.0, -earliest), 6)


def _start_time(entry: dict[str, Any]) -> float | None:
    """A probed stream's or format's start_time in seconds; None where it
    has none."""
    try:
        start = float(entry.get("start_time"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return start if math.isfinite(start) else None


@dataclass(frozen=True)
class _StereoChain:
    """A stereo rendition's filters in two: `signal` makes the 48 kHz stereo
    signal it is made from (the downmix), `rest` the rendition of it as it
    always was (the make-up, `makeup` dB, and the limiter; '' for nothing)."""
    signal: str
    makeup: float = 0.0
    rest: str = ""


def _stereo_filter(stream: dict[str, Any]) -> str:
    """The filters that make a source track's stereo rendition, 48 kHz
    stereo, by the track's channels and channel_layout as ffprobe has them
    (_stereo_chain)."""
    chain = _stereo_chain(stream)
    return ",".join(part for part in (chain.signal, chain.rest) if part)


def _stereo_chain(stream: dict[str, Any]) -> _StereoChain:
    """Mono or stereo: _STEREO_FORMAT, as ever. A layout of _DOWNMIX_LAYOUTS:
    the normalised matrix (pan), then, where its gains sum to more than the
    make-up gives back, the resample to 48 kHz (so nothing after the limiter
    can raise a peak), the make-up to _DOWNMIX_LEVEL under the plain matrix,
    the limiter. Any other layout: ffmpeg's own matrix, normalised, and the
    limiter (_STEREO_FALLBACK_MATRIX)."""
    channels = int(stream.get("channels") or 0)
    if channels <= 2:
        return _StereoChain(_STEREO_FORMAT)
    names = _DOWNMIX_LAYOUTS.get(str(stream.get("channel_layout") or ""), "").split("+")
    if len(names) != channels:
        return _StereoChain(_STEREO_FALLBACK_MATRIX, rest=f"{_DOWNMIX_LIMITER},{_STEREO_FORMAT}")
    rows = [[(name, _DOWNMIX_GAINS[name][side]) for name in names if _DOWNMIX_GAINS[name][side]]
            for side in (0, 1)]
    total = max(sum(gain for _, gain in row) for row in rows)
    pan = "pan=stereo|" + "|".join(
        out + "=" + "+".join(f"{gain / total:.4g}*{name}" for name, gain in row)
        for out, row in zip(("FL", "FR"), rows, strict=True))
    makeup = 20 * math.log10(total * _DOWNMIX_LEVEL)
    if makeup <= 0:
        return _StereoChain(f"{pan},{_STEREO_FORMAT}")
    return _StereoChain(f"{pan},aresample=48000", round(makeup, 2),
                        f"volume={makeup:.2f}dB,{_DOWNMIX_LIMITER},{_STEREO_FORMAT}")


def _stereo_split(stream: dict[str, Any], i: int) -> str:
    """_stereo_filter, the signal the rendition is made from split off to
    [l{i}] (asplit) before the rest: the same rendition, and its signal. The
    sample format is fixed before the split, as the AAC encoder takes it:
    left open, the signal's FLAC (s32) would choose it for the resample a
    mono or stereo track's format makes, and the rendition would change."""
    chain = _stereo_chain(stream)
    split = f"{chain.signal},aformat=sample_fmts=fltp,asplit=2[l{i}]"
    return f"{split}[r{i}];[r{i}]{chain.rest}" if chain.rest else split


@dataclass(frozen=True)
class _Loudness:
    """A signal's loudness as ffmpeg's ebur128 measures it (EBU R128, ITU-R
    BS.1770 gating): integrated (LUFS), its range (LU) and its true peak
    (dBTP; -inf when not measured), over `seconds`."""
    integrated: float
    lra: float
    true_peak: float
    seconds: float


_SUMMARY = {
    "integrated": re.compile(r"\bI:\s+(-?[\d.]+) LUFS"),
    "lra": re.compile(r"\bLRA:\s+(-?[\d.]+) LU\b"),
    "true_peak": re.compile(r"\bTrue peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS"),
}


def _measure_loudness(path: Path, filters: str = "", *, true_peak: bool = False,
                      timeout: float | None = None) -> _Loudness | None:
    """The loudness of an audio file's first stream, through `filters`
    first where there are any (ebur128's summary; its true peak only where
    asked, -inf else; its length from ffmpeg's last progress); None when it
    can't be measured, or not within `timeout` seconds (the run killed). A
    failure of the machine's raises (_blame_machine)."""
    meter = f"ebur128=peak={'true' if true_peak else 'none'}:framelog=quiet"
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-progress", "pipe:1",
            *_SIGNAL_INPUT, "-i", str(path), "-map", "0:a:0",
            "-af", f"{filters},{meter}" if filters else meter, "-f", "null", "-"]
    try:
        result = run_tool(args, reads=(path,), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        _blame_machine("the loudness can't be measured", e)
        log.warning("packager.loudness.failed", path=str(path), error=str(e)[:200])
        return None
    if result.returncode != 0:
        _blame_machine("the loudness can't be measured", result)
    summary = result.stderr.rpartition("Summary:")[2]
    found = {key: pattern.search(summary) for key, pattern in _SUMMARY.items()}
    seconds = re.findall(r"^out_time_us=(\d+)$", result.stdout, re.M)
    if (result.returncode != 0 or not seconds or not found["integrated"] or not found["lra"]
            or (true_peak and not found["true_peak"])):
        log.warning("packager.loudness.failed", path=str(path), code=result.returncode,
                    error=result.stderr.strip()[-300:])
        return None
    peak = found["true_peak"]
    return _Loudness(float(found["integrated"].group(1)), float(found["lra"].group(1)),
                     float(peak.group(1)) if peak else -math.inf, int(seconds[-1]) / 1e6)


def _stereo_lift(loudness: _Loudness | None, makeup: float, target: float | None) -> float | None:
    """How many dB a stereo rendition is lifted over the level it has
    without (its signal's integrated loudness and the downmix's make-up):
    to the target, by at most _LIFT_MAX. None where it is left as it is:
    no target, no measurement, too short, silent, or within _LIFT_WITHIN of
    the target or above it."""
    if target is None or loudness is None:
        return None
    if loudness.seconds < _LIFT_MIN_SECONDS or loudness.integrated <= _SILENT:
        return None
    level = loudness.integrated + makeup
    if level >= target - _LIFT_WITHIN:
        return None
    return round(min(target - level, _LIFT_MAX), 2)


def _lift_compressor(gain: float, level: float, retime: bool = False) -> str:
    """The gain (dB) and the compressor, its threshold _LIFT_THRESHOLD over
    `level`, the integrated loudness the gain lifts the signal to; with
    `retime`, the timestamps counted from the first sample before them."""
    threshold = min(max(10 ** ((level + _LIFT_THRESHOLD) / 20), 1 / 1024), 1.0)
    return (f"{_LIFT_RETIME + ',' if retime else ''}volume={gain:.2f}dB,"
            f"acompressor=threshold={threshold:.5f}:{_LIFT_COMPRESSOR}")


def _lift_limiter(ceiling: float = _LIFT_CEILING) -> str:
    return f"alimiter=limit={ceiling:.1f}dB:attack=10:release=100:level=disabled:latency=enabled"


def _lift_filter(gain: float, level: float, makeup: float, ceiling: float = _LIFT_CEILING,
                 retime: bool = False) -> str:
    """The filters that make a lifted stereo rendition of its signal: the
    gain and the compressor (_lift_compressor), the make-up after it (dB),
    the limiter at `ceiling` (dBFS), the format."""
    return (f"{_lift_compressor(gain, level, retime)},volume={makeup:.2f}dB,"
            f"{_lift_limiter(ceiling)},{_STEREO_FORMAT}")


def _lift_makeup(signal: Path, gain: float, level: float, retime: bool = False,
                 timeout: float | None = None) -> float | None:
    """The make-up after the compressor that puts the lifted signal at
    `level`, the limiter's share in it: the lift measured in one run at the
    two make-ups of _LIFT_PROBES (the signal decoded once, the compressor's
    output split to both), and the make-up on the line between the two
    loudnesses that is at `level`, from none to twice the higher probe (a
    mix that would need more is one the limiter would flatten). None when
    it can't be measured; a failure of the machine's raises
    (_blame_machine)."""
    graph = f"[0:a:0]{_lift_compressor(gain, level, retime)},asplit=2[p0][p1];" + ";".join(
        f"[p{n}]volume={makeup:.2f}dB,{_lift_limiter()},ebur128@probe{n}=peak=none"
        f":framelog=quiet[m{n}]" for n, makeup in enumerate(_LIFT_PROBES))
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", *_SIGNAL_INPUT, "-i", str(signal),
            "-filter_complex", graph, "-map", "[m0]", "-f", "null", "-", "-map", "[m1]",
            "-f", "null", "-"]
    try:
        result = run_tool(args, reads=(signal,), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        _blame_machine("the lift's make-up can't be measured", e)
        log.warning("packager.loudness.failed", path=str(signal), error=str(e)[:200])
        return None
    if result.returncode != 0:
        _blame_machine("the lift's make-up can't be measured", result)
    found = [re.search(rf"\[ebur128@probe{n} @ [^]]*\] Summary:.*?\bI:\s+(-?[\d.]+) LUFS",
                       result.stderr, re.S) for n in range(2)]
    if result.returncode != 0 or not all(found):
        log.warning("packager.loudness.failed", path=str(signal), code=result.returncode,
                    error=result.stderr.strip()[-300:])
        return None
    (low, high), (at_low, at_high) = _LIFT_PROBES, (float(m.group(1)) for m in found if m)
    if at_high - at_low < 0.1 * (high - low):
        log.warning("packager.stereo.makeup_flat", path=str(signal), at_low=at_low, at_high=at_high)
        return None
    makeup = low + (level - at_low) * (high - low) / (at_high - at_low)
    return round(min(max(makeup, 0.0), 2 * high), 2)


def _lift_args(signal: Path, filters: str, out: Path, language: str,
               lead: float = 0.0) -> list[str]:
    """The ffmpeg run that makes a lifted stereo rendition of its signal,
    encoded as every stereo rendition is, its timestamps as they are: the
    signal is on the transmux's timeline, `lead` seconds later where the
    transmux starts before 0 (_Origin.signal_args), which it is moved back
    by."""
    return ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning", "-copyts",
            *_SIGNAL_INPUT, "-i", str(signal), "-map", "0:a:0", "-af", filters,
            "-c:a", STEREO_CODEC, "-b:a", STEREO_BITRATE, "-metadata:s:a:0", f"language={language}",
            *NO_GLOBAL_METADATA, *_ts_offset(-lead), "-movflags", "+faststart", str(out)]


def _same_timing(lifted: dict[str, Any] | None, rendition: dict[str, Any] | None) -> bool:
    """Whether a lifted rendition has its rendition's timing (_audio_timing):
    the same time base, first timestamp and packets, its length within
    _LIFT_TIMING_SLACK."""
    if lifted is None or rendition is None:
        return False
    if any(lifted.get(key) != rendition.get(key) for key in ("time_base", "start_pts",
                                                            "nb_frames")):
        return False
    try:
        apart = abs(int(lifted["duration_ts"]) - int(rendition["duration_ts"]))
        return apart * Fraction(str(lifted["time_base"])) <= _LIFT_TIMING_SLACK
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return False


def _audio_timing(path: Path, stream: str) -> dict[str, Any] | None:
    """An audio stream's timing as ffprobe reads it from its container: its
    time base, first timestamp, length and packets."""
    try:
        out = run_tool(
            ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
             "stream=time_base,start_pts,duration_ts,nb_frames", "-of", "json", str(path)],
            reads=(path,), capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True, stdin=subprocess.DEVNULL, timeout=120)
        streams = json.loads(out.stdout).get("streams") or []
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        _blame_machine("a stereo rendition's timing can't be read", e)
        return None
    return streams[0] if len(streams) == 1 else None


def _shown(probe: _Probe, visible: set[int] | None, default: int | None = None) -> list[int]:
    """The tracks the loudness measures: those a client offers (`visible`;
    None: all) and the default one (DEFAULT=YES in the master, and played,
    whatever the settings show)."""
    return [i for i in range(len(probe.audio))
            if visible is None or i in visible or i == default]


def _stereo_signals(probe: _Probe, tmpdir: Path, target: float | None,
                    visible: set[int] | None, default: int | None = None) -> dict[int, Path]:
    """The signals written beside the transmux for the loudness, by track:
    of the tracks measured (_shown), with a target, and where the temp
    folder keeps the free space _SIGNAL_CODEC's comment says with an upper
    bound of them written. None else, logged with the reason. A temp folder
    that can't say what it has free raises, as the disk that failed
    (machine.check)."""
    tracks = _shown(probe, visible, default)
    if target is None or not tracks:
        return {}
    bound = probe.duration_ms / 1000 * _SIGNAL_BYTES_PER_SECOND * len(tracks)
    usage = shutil.disk_usage(tmpdir)
    floor = max(_LIFT_TEMP_FLOOR, _LIFT_TEMP_SHARE * usage.total)
    reason = ("length unknown" if probe.duration_ms <= 0
              else "temp space" if usage.free - bound < floor else None)
    if reason:
        log.warning("packager.stereo.lift_skipped", reason=reason, tracks=len(tracks),
                    free=usage.free, total=usage.total, bound=round(bound), floor=round(floor))
        return {}
    return {i: tmpdir / f"stereo{i}.nut" for i in tracks}


def _lift_stereo(probe: _Probe, signals: dict[int, Path], transmuxed: Path,
                 target: float, *, lead: float = 0.0) -> dict[int, tuple[str, Path | None]]:
    """What became of the stereo rendition of every track whose signal was
    written beside the transmux, by track (_lift_one: LIFTED and its MP4,
    KEPT or SKIPPED), _LIFT_WORKERS at once, each run within its timeout
    (_LIFT_TIMEOUT); the signals `lead` seconds later than the transmux
    (_Origin.signal_args). A track whose lift fails keeps the rendition it
    has (SKIPPED), but for a failure of the machine's, which fails the run or
    has it wait (_blame_machine); each signal is removed once done, and an
    MP4 not kept."""
    timeout = _LIFT_TIMEOUT + _LIFT_TIMEOUT_PER_SECOND * max(probe.duration_ms, 0) / 1000

    def lift(i: int, signal: Path) -> tuple[str, Path | None]:
        done: tuple[str, Path | None] = (SKIPPED, None)
        try:
            done = _lift_one(i, probe.audio[i], signal, transmuxed, target, timeout=timeout,
                             lead=lead)
        except (NotReady, _MachineFailed):    # not a lift's doing
            raise
        except Exception as e:  # a failed lift costs its track the lift, never the package
            _blame_machine(f"the stereo rendition of track {i} can't be lifted", e,
                           signal.with_suffix(".mp4"))
            log.warning("packager.stereo.lift_failed", track=i,
                        error=f"{type(e).__name__}: {e}"[:300])
        finally:
            signal.unlink(missing_ok=True)
            if done[0] != LIFTED:
                signal.with_suffix(".mp4").unlink(missing_ok=True)
        return done

    with ThreadPoolExecutor(max_workers=max(1, min(_LIFT_WORKERS, len(signals)))) as pool:
        runs = {i: pool.submit(lift, i, signal) for i, signal in signals.items()}
    return {i: run.result() for i, run in runs.items()}


def _lift_one(i: int, stream: dict[str, Any], signal: Path, transmuxed: Path,
              target: float, *, timeout: float | None = None,
              lead: float = 0.0) -> tuple[str, Path | None]:
    """The signal's loudness, and where it is quiet (_stereo_lift), the
    rendition made of it lifted: its make-up measured (_lift_makeup), then
    encoded, the AAC decoded and measured with its true peak, on the
    transmux's timeline (the signal `lead` seconds later: _lift_args).
    One whose true peak is not under _LIFT_TRUE_PEAK (it is measured to 0.1
    dB) or whose loudness is more than _LIFT_TOLERANCE off the lift's level
    is made again, once: the limiter that much (and 0.5 dB) lower, the
    make-up that much corrected; one still over the true peak is not kept.
    Kept only with the timing of the rendition in the transmux (stream a:i,
    _same_timing). LIFTED and the MP4; KEPT where the mix needs no lift;
    SKIPPED where it couldn't be measured or lifted. Every run within
    `timeout` seconds."""
    chain = _stereo_chain(stream)
    loudness = _measure_loudness(signal, timeout=timeout)
    lift = _stereo_lift(loudness, chain.makeup, target)
    log.info("packager.stereo.loudness", track=i, target=target,
             integrated=loudness.integrated if loudness else None,
             lra=loudness.lra if loudness else None,
             seconds=loudness.seconds if loudness else None, downmix_makeup=chain.makeup,
             before=round(loudness.integrated + chain.makeup, 2) if loudness else None,
             lift=lift)
    if loudness is None:
        return SKIPPED, None
    if lift is None:
        return KEPT, None
    gain = round(chain.makeup + lift, 2)
    level = loudness.integrated + gain
    retime = not chain.rest  # no limiter of its own (_LIFT_RETIME)
    makeup = _lift_makeup(signal, gain, level, retime, timeout)
    if makeup is None:
        return SKIPPED, None
    out = signal.with_suffix(".mp4")
    ceiling = _LIFT_CEILING
    for again in (False, True):
        _run_ffmpeg_capturing(f"stereo {i}", _lift_args(
            signal, _lift_filter(gain, level, makeup, ceiling, retime), out,
            _track_language(stream), lead), timeout=timeout)
        made = _measure_loudness(out, true_peak=True, timeout=timeout)
        if made is None:
            return SKIPPED, None
        over = made.true_peak >= _LIFT_TRUE_PEAK
        off = abs(made.integrated - level) > _LIFT_TOLERANCE
        if again and over:
            log.warning("packager.stereo.lift_over_peak", track=i, true_peak=made.true_peak)
            return SKIPPED, None
        if again or not (over or off):
            break
        if over:
            ceiling -= made.true_peak - _LIFT_TRUE_PEAK + 0.5
        if off:
            makeup = round(makeup + level - made.integrated, 2)
    timing, before = _audio_timing(out, "a:0"), _audio_timing(transmuxed, f"a:{i}")
    if not _same_timing(timing, before):
        log.warning("packager.stereo.lift_timing", track=i, lifted=timing, rendition=before)
        return SKIPPED, None
    log.info("packager.stereo.lifted", track=i, gain=gain, makeup=makeup, ceiling=ceiling,
             integrated=made.integrated, lra=made.lra, true_peak=made.true_peak)
    return LIFTED, out


def _surround_filter(stream: dict[str, Any]) -> str:
    """The filters that make a source track's encoded 5.1 companion, 48 kHz
    5.1, by the track's channels and channel_layout as ffprobe has them. Six
    channels or fewer: _SURROUND_FORMAT, as ever. A layout of
    _SURROUND_FOLD_LAYOUTS: its matrix normalised (pan; a layout without an
    LFE leaves it silent), the resample to 48 kHz, the make-up to
    _DOWNMIX_LEVEL under the plain matrix, the limiter (every one of them
    folds a channel into one it has, so every one sums to more than the
    make-up gives back). Any other layout: ffmpeg's own matrix, normalised,
    and the limiter (_SURROUND_FALLBACK)."""
    channels = int(stream.get("channels") or 0)
    if channels <= SURROUND_CHANNELS:
        return _SURROUND_FORMAT
    names = _SURROUND_FOLD_LAYOUTS.get(str(stream.get("channel_layout") or ""), "").split("+")
    if len(names) != channels:
        return _SURROUND_FALLBACK
    rows: dict[str, list[tuple[str, float]]] = {out: [] for out in _SURROUND_CHANNEL_NAMES}
    for name in sorted(names, key=lambda name: name not in rows):  # its own channels first
        into = (name,) if name in rows else _SURROUND_FOLDS[name]
        # A channel the 5.1 has as it is, and a back pair where there is no
        # side pair (it is the surrounds then); any other at -3 dB.
        gain = 1.0 if len(into) == 1 and (into[0] == name or into[0] not in names) else _M3DB
        for out in into:
            rows[out].append((name, gain))
    total = max(sum(gain for _, gain in row) for row in rows.values())
    pan = f"pan={SURROUND_LAYOUT}(side)|" + "|".join(
        out + "=" + "+".join(f"{gain / total:.4g}*{name}" for name, gain in row)
        for out, row in rows.items() if row)
    makeup = 20 * math.log10(total * _DOWNMIX_LEVEL)
    return f"{pan},aresample=48000,volume={makeup:.2f}dB,{_DOWNMIX_LIMITER},{_SURROUND_FORMAT}"


def _prepare_source(
    src: Path, probe: _Probe, tmpdir: Path,
    *,
    audio_visible_indices: set[int] | None = None,
    default_index: int | None = None,
    surround: list[_SurroundTrack] | None = None,
    surround_default: int | None = None,
    timeline: str = "normalize",
    ts_offset: float = 0.0,
    stereo_loudness: float | None = None,
    hidden_start: str = "",
) -> tuple[Path, list[dict[str, Any]], list[dict[str, Any]]]:
    """Return an MP4 shaka-packager can consume (v0 video stream-copied,
    then one AAC stereo track per source audio track, then the 5.1
    companions) + the stereo and surround track metadata.

    shaka-packager only accepts MP4/fMP4/TS as input containers for
    HEVC — feeding it an MKV makes the WebM demuxer choke ("Unsupported
    video codec"). So we always remux (video copy, no re-encode).

    Timing: every output on the package's origin (_origin, by `timeline`
    and `ts_offset`): the first video frame at 0, or where the contract
    puts it, as the subtitles' sidecars are (_extract_subtitles).

    Stereo: every source track is re-encoded to AAC-LC 48 kHz stereo
    192 kbps — even tracks that are already AAC — for a correctness
    guarantee: every stereo rendition has identical channel count,
    sample rate, and known channel layout. 5.1 / 7.1 source audio left
    as-is with channel_layout=unknown is what Chrome's MSE rejects with
    CHUNK_DEMUXER_ERROR_APPEND_FAILED. The channel conversion is done in
    the filter graph (_stereo_filter: aformat, and for more than two
    channels a downmix that stays under full scale), never by per-stream
    `-ac:a:N`, which silently no-ops for channel counts.

    Loudness: with a `stereo_loudness`, the signal each shown stereo
    rendition is made from (_stereo_chain) is written beside the MP4 in the
    same run (asplit; the source is read once) where the temp folder has the
    space (_stereo_signals), and a rendition whose mix is quiet
    is made again from it, lifted, into an MP4 of its own (_lift_stereo):
    its entry names that file (`_input`), which shaka packages it from. The
    entry of every shown track says what became of it (`_lift`: LIFTED,
    KEPT, SKIPPED), which build_package counts and takes off.

    Surround: per `_surround_plan`, a stream copy or an E-AC-3/AC-3 5.1
    encode at 48 kHz of the same decoded audio (asplit, one decode), a
    track of more than six channels folded under full scale
    (_surround_filter), any other made a 5.1 as before. The one marked
    default is `surround_default` (`_pick_default_surround`).

    audio_meta is a list of dicts with keys {idx, codec, language,
    title, channels, default, visible}, in source order (audio_meta[N]
    is the Nth audio stream of the MP4 after the video)."""
    surround = surround or []
    origin = _origin(timeline, ts_offset, probe)
    log.info(
        "packager.prepare",
        strategy="remux_to_mp4",
        container=probe.container,
        audio_count=len(probe.audio),
        non_aac=[s.get("codec_name") for s in probe.audio if s.get("codec_name") != "aac"],
        surround=[f"{s.source_index}:{s.mode}" for s in surround] or None,
        timeline=timeline,
        origin_offset=origin.offset,
    )
    transmuxed = tmpdir / "transmux.mp4"
    vmap = f"0:{probe.video_index}" if probe.video_index is not None else "0:v:0"
    hevc = probe.video.get("codec_name") == "hevc"
    src_input, hevc_args = (_hevc_input(src, probe.video_index, probe.container, tmpdir) if hevc
                            else (str(src), []))
    args = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
        *origin.input_args,
        "-i", src_input,
        "-map", vmap,
        "-c:v", "copy",
        *_video_filters(hevc_args, hidden_start),
    ]
    if hevc:
        # Tag HEVC as hvc1 so MP4 readers (and shaka-packager) recognise
        # the codec — many MKV→MP4 muxers leave it as hev1, which some
        # tools then reject. ONLY for HEVC sources; forcing it on H.264
        # makes ffmpeg refuse with "Tag hvc1 incompatible with output
        # codec id '27' (avc1)".
        args += ["-tag:v", "hvc1"]

    encode_surround = {s.source_index for s in surround if s.mode == "encode"}
    signals = _stereo_signals(probe, tmpdir, stereo_loudness, audio_visible_indices,
                              default_index)
    chains: list[str] = []
    for i, stream in enumerate(probe.audio):
        stereo = _stereo_split(stream, i) if i in signals else _stereo_filter(stream)
        if i in encode_surround:
            chains += [
                f"[0:a:{i}]asplit=2[as{i}][am{i}]",
                f"[as{i}]{stereo}[s{i}]",
                f"[am{i}]{_surround_filter(stream)}[m{i}]",
            ]
        else:
            chains.append(f"[0:a:{i}]{stereo}[s{i}]")
    if chains:
        args += ["-filter_complex", ";".join(chains)]

    out = 0
    for i, stream in enumerate(probe.audio):
        args += [
            "-map", f"[s{i}]",
            f"-c:a:{out}", STEREO_CODEC, f"-b:a:{out}", STEREO_BITRATE,
            f"-metadata:s:a:{out}", f"language={_track_language(stream)}",
        ]
        out += 1
    for s in surround:
        if s.mode == "copy":
            args += ["-map", f"0:a:{s.source_index}", f"-c:a:{out}", "copy"]
        else:
            args += ["-map", f"[m{s.source_index}]", f"-c:a:{out}", s.codec,
                     f"-b:a:{out}", s.bitrate]
        args += [f"-metadata:s:a:{out}",
                 f"language={_track_language(probe.audio[s.source_index])}"]
        out += 1

    # No subtitle / data streams in the intermediate — subtitles are
    # extracted separately to sidecar files — and none of the original's
    # global metadata (NO_GLOBAL_METADATA).
    args += ["-sn", "-dn", *NO_GLOBAL_METADATA, *origin.output_args,
             "-movflags", "+faststart", str(transmuxed)]
    # The stereo renditions' signals (_SIGNAL_CODEC), on the MP4's timeline
    # (where it starts before 0, that much later: _Origin.signal_args).
    for i, path in signals.items():
        args += ["-map", f"[l{i}]", *_SIGNAL_CODEC, *origin.signal_args, "-f", "nut", str(path)]
    _run_copy("transmux", args, src_input, src, transmuxed, probe)
    # What became of each shown track's stereo rendition; one without a
    # signal is one the temp space left out.
    lifts: dict[int, tuple[str, Path | None]] = (
        {i: (SKIPPED, None) for i in _shown(probe, audio_visible_indices, default_index)}
        if stereo_loudness is not None else {})
    if signals:
        lifts.update(_lift_stereo(probe, signals, transmuxed, stereo_loudness,
                                  lead=origin.lead))

    # Visibility is attached per-meta-entry, not by dropping tracks —
    # every audio stream is packaged into the HLS tree; the client
    # decides which to show in the language menu using the `visible`
    # flag. Exactly one entry is the default.
    meta: list[dict[str, Any]] = []
    for i, s in enumerate(probe.audio):
        entry = _audio_meta_from_stream(i, s, transcoded=True)
        entry["visible"] = (
            audio_visible_indices is None or i in audio_visible_indices
        )
        entry["default"] = i == default_index
        if i in lifts:
            entry["_lift"], lifted = lifts[i]
            if lifted is not None:
                entry["_input"] = lifted
        meta.append(entry)
    surround_meta: list[dict[str, Any]] = []
    for s in surround:
        stream = probe.audio[s.source_index]
        tags = stream.get("tags") or {}
        surround_meta.append({
            "idx": s.source_index,
            "codec": s.hls_codec,
            "language": _track_language(stream),
            "title": tags.get("title") or "",
            # As its stereo rendition (_audio_meta_from_stream); never a
            # commentary or an audio description, which have no 5.1
            # (_surround_plan).
            **_audio_marks(stream),
            # Always a 5.1: a copy is one (_surround_plan), an encode is made one.
            "channels": SURROUND_CHANNELS,
            "default": s.source_index == surround_default,
            # Shown where its stereo rendition is.
            "visible": audio_visible_indices is None or s.source_index in audio_visible_indices,
            "mode": s.mode,
        })
    return transmuxed, meta, surround_meta


@dataclass(frozen=True)
class _StagedVideo:
    rung: VideoInput
    mp4: Path
    probe: _Probe
    ticked: bool = False   # its first pictures last a tick each (_squeeze)


def _remux_video(
    rung: VideoInput, tmpdir: Path, ts_offset: float, codecs: tuple[str, ...] = VIDEO_CODECS,
    *, missing: list[str] | None = None,
) -> _StagedVideo | None:
    """Stream-copy a lower rung's video into an MP4 for shaka, on the
    shared timeline (_origin of its own timeline: a contract's rung keeps
    it, -copyts). A rung that can't be packaged (or whose codec isn't
    one of `codecs`) is skipped (logged): the item still gets its top
    rendition. One that can't be read or remuxed is added to `missing`,
    as one whose file is not there is; one of another codec is left out by
    rule, and is not. A failure of the machine's leaves nothing out: it
    fails the run, or has it wait (_blame_machine)."""
    def lost() -> None:
        if missing is not None:
            missing.append(rung.listed or rung.id)

    try:
        probe = _ffprobe(rung.path)
    except (subprocess.CalledProcessError, ValueError) as e:
        _blame_machine(f"the rendition {rung.id} can't be read", e)
        _blame_storage(f"the rendition {rung.id} can't be read", e, rung.path)
        log.warning("packager.rung.probe_failed", rung=rung.id, error=str(e)[:300])
        lost()
        return None
    codec = probe.video.get("codec_name")
    if codec not in codecs:
        if not codec:                     # not known to be another codec
            _blame_storage(f"the rendition {rung.id} names no codec", "", rung.path)
            lost()
        log.warning("packager.rung.unsupported_codec", rung=rung.id, codec=codec)
        return None
    target = tmpdir / f"{rung.id}.mp4"
    vmap = f"0:{probe.video_index}" if probe.video_index is not None else "0:v:0"
    origin = _origin(rung.timeline, ts_offset, probe, [probe.video])
    rung_input, hevc_args = (_hevc_input(rung.path, probe.video_index, probe.container, tmpdir,
                                         name=rung.id)
                             if codec == "hevc" else (str(rung.path), []))
    args = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
        *origin.input_args,
        "-i", rung_input,
        "-map", vmap, "-c:v", "copy",
        *([*hevc_args, "-tag:v", "hvc1"] if codec == "hevc" else []),
        "-an", "-sn", "-dn", *NO_GLOBAL_METADATA, *origin.output_args,
        "-movflags", "+faststart", str(target),
    ]
    try:
        _run_copy(f"remux {rung.id}", args, rung_input, rung.path, target, probe)
    except _MachineFailed:            # the look at a copy made through the head
        raise
    except PackageError as e:
        _blame_machine(f"the rendition {rung.id} can't be remuxed", e, target)
        _blame_storage(f"the rendition {rung.id} can't be remuxed", e, rung.path)
        log.warning("packager.rung.remux_failed", rung=rung.id, error=str(e)[:300])
        lost()
        return None
    return _StagedVideo(rung, target, probe)


# An HEVC stream's parameter sets (VPS, SPS, PPS) are in its decoder
# configuration record, the hvcC its container carries (a Matroska
# CodecPrivate), and may be in the stream as well. Some files' hvcC names
# none of them: their parameter sets are in the stream only. FFmpeg's MP4
# muxer (since 7.1) rebuilds the hvcC it is handed, needs a VPS, an SPS
# and a PPS in it for an hvc1 track, and without them writes an empty hvcC
# box, which shaka-packager can't parse ("Failed to parse hevc"). The
# stream is then copied through Annex B (hevc_mp4toannexb): it reaches the
# muxer without a decoder configuration, and the muxer builds a whole one
# from the parameter sets of the first frame. Nothing is re-encoded, and
# every other stream is copied exactly as before.
_HEVC_PARAMETER_SETS = frozenset({32, 33, 34})  # VPS, SPS, PPS
_DUMP_LINE = re.compile(r"[0-9a-f]{8}: ")


# A Matroska original stores no decode times. FFmpeg's demuxer derives each
# packet's from the presentation times and the stream's reorder delay, which it
# takes from the SPS in the decoder configuration record. Where the record
# holds no parameter sets, that delay is not known while the first packets are
# timed: the first takes its own presentation time as its decode time, the
# next ones follow on from it, and a B-picture of the first group, shown
# before them, has a presentation time below its decode time, which FFmpeg's
# muxing step raises to it. The copy is whole, bit for bit, but mistimed at
# its start: a picture the original shows at 42 ms comes at 82 ms, and the MP4
# has no edit list, its first decode time being its first presentation time.
# Every output of the run gets the same times, on ffmpeg 7.1 and 9.0 alike,
# with Annex B or without. An MP4 original keeps its decode times and is not
# affected. So a Matroska original whose record lacks them is read through a
# head of its own file whose CodecPrivate is a whole record, the one FFmpeg's
# MP4 muxer builds from the first packet's parameter sets (that packet copied
# through Annex B), and the rest of the file where it is (the concat and
# subfile protocols; nothing is copied): the demuxer knows the delay from the
# first packet, as for any other original, and the stream is copied as one
# with its parameter sets in its record. The head's SeekHead, which stands
# before its Tracks, becomes a Void, so that nothing seeks by the offsets it
# held.
#
# The head is taken only for a layout a test proves (tests/test_hevc_parameter_
# sets.py, tests/test_hevc_parameter_sets_real.py); anything else takes main's
# path, the file itself through the Annex B round trip as every such file was
# copied before, and its start may be mistimed (packager.hevc.start_mistimed).
# The layouts: FFmpeg's and mkvmerge's, the Segment's elements before its first
# Cluster within _HEAD_LIMIT and no more than _HEAD_ELEMENTS of them, an Info
# before Tracks (the head hides a SeekHead that might name one after it), only
# _BEFORE_TRACKS before Tracks and _AFTER_TRACKS between it and the first
# Cluster (no SeekHead there, whose offsets the head would make stale), in
# Tracks only TrackEntries and a CRC-32 of the six-byte form at its head, and
# exactly one HEVC TrackEntry whose record lacks parameter sets, holding no
# CRC-32 and no ContentEncodings (a compressed CodecPrivate), whose NAL
# length size is the one of the record built for it. Before the run, the join
# is proven: the first _PROOF_PACKETS packets of the file read through the head
# are its own, every one's stream, time, size and bytes (_first_packets_differ),
# or the head is not taken. After the run, a copy through the head must have
# the original's video length (_head_copy_off); a copy that hasn't, or that
# fails outright, is made again as before (_run_copy). Neither sees a copy of
# the right length whose samples don't decode, which is why such layouts are
# refused before any run.
_EBML_HEADER, _SEGMENT, _SEEKHEAD, _TRACKS = 0x1A45DFA3, 0x18538067, 0x114D9B74, 0x1654AE6B
_CLUSTER, _TRACK_ENTRY, _CODEC_ID, _CODEC_PRIVATE = 0x1F43B675, 0xAE, 0x86, 0x63A2
_EBML_CRC32, _EBML_VOID, _INFO, _TAGS = 0xBF, 0xEC, 0x1549A966, 0x1254C367
_CHAPTERS, _ATTACHMENTS, _CONTENT_ENCODINGS = 0x1043A770, 0x1941A469, 0x6D80
_BEFORE_TRACKS = frozenset({_SEEKHEAD, _EBML_VOID, _INFO})
_AFTER_TRACKS = frozenset({_EBML_VOID, _TAGS, _ATTACHMENTS, _CHAPTERS})
_HEAD_LIMIT = 16 << 20
_HEAD_ELEMENTS = 1024
_PROOF_PACKETS = 48


def _hevc_input(path: Path, stream_index: int | None, container: str, tmpdir: Path,
                name: str = "v0") -> tuple[str, list[str]]:
    """The input a stream copy of the HEVC stream at stream_index reads, and
    what the copy needs on top to become an hvc1 track shaka-packager reads:
    the file and nothing where its record holds its parameter sets; else a
    Matroska file read through a head with a whole record
    (_whole_record_input); else the file through the Annex B round trip."""
    if not _parameter_sets_in_band_only(path, stream_index):
        return str(path), []
    if "matroska" in container.split(","):
        url = _whole_record_input(path, stream_index, tmpdir, name)
        if url is not None:
            log.info("packager.hevc.whole_record", path=str(path), stream=stream_index)
            return url, []
        log.warning("packager.hevc.start_mistimed", path=str(path), stream=stream_index)
    log.info("packager.hevc.in_band_parameter_sets", path=str(path), stream=stream_index)
    return str(path), ["-bsf:v", "hevc_mp4toannexb"]


# An MP4 or MOV whose start was cut off without converting it keeps the whole
# group of pictures the cut falls into, and its edit list hides those before
# the cut. Where pictures are decoded out of their order, the first of them is
# presented later than it is decoded, at a time before 0: shaka-packager refuses
# such a track ("Unsupported negative pts"). And the list itself does not carry
# a package: a player that plays through media source extensions drops a picture
# before 0 and every one after it up to the next key picture, so what follows
# the cut would be lost. So the copy of such a file hides nothing: each hidden
# picture gets one tick of time, directly before the first one shown, and a
# player decodes them and goes straight on (the setts filter, _squeeze). Every
# picture's bytes and every shown picture's time stay, but the first one's,
# which begins those few ticks later.
_TICKS = 90000      # a second of the copy has at least this many


def _setts_prescales() -> bool:
    """Whether this ffmpeg's setts filter has `prescale`. From ffmpeg 8.1 on it
    brings what its expressions give over to the output's time base, unless
    they are told to work in that one (prescale); before, they read the
    source's times and give the output's."""
    return "-prescale" in run_tool(
        ["ffmpeg", "-hide_banner", "-h", "bsf=setts"], capture_output=True, check=True, text=True,
        errors="replace", stdin=subprocess.DEVNULL, timeout=60).stdout


def _hidden_start(path: Path, probe: _Probe, zero: float) -> str:
    """The bitstream filter (_squeeze) a copy of the picture of the file at
    `path` needs, "" for none: it needs one where its first picture is a key
    picture the file's edit list hides, before `zero` (_zero_of), and is
    presented later than it is decoded. A file that begins with no key picture
    is copied as ever: ffmpeg's copy leaves out what comes before the first key
    picture, before any filter sees it.

    Such a file is packaged only where what its edit list hides of the picture
    is all before what it shows, as a cut at its start leaves it: a picture
    hidden among or after the shown ones (an edit list that cuts the end too,
    or a middle) would be shown by a package: PackageError."""
    if "mov" not in probe.container.split(",") or probe.video_index is None:
        return ""

    def first() -> str:
        return run_tool(
            ["ffprobe", "-v", "error", "-select_streams", str(probe.video_index),
             "-show_entries", "packet=pts_time,dts_time,flags", "-read_intervals", "%+#1",
             "-of", "compact=p=0", str(path)], reads=(path,), capture_output=True, check=True,
            text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=3600).stdout

    what = "the source's first picture can't be read"
    listed = _by_tool(what, path, _in_time(what, path, first))
    said = dict(part.split("=", 1) for part in listed.partition("\n")[0].split("|") if "=" in part)
    shown, decoded = _seconds(said.get("pts_time")), _seconds(said.get("dts_time"))
    if not ({"K", "D"} <= set(said.get("flags", "")) and shown is not None
            and decoded is not None and shown < zero and shown != decoded):
        return ""
    tick = Fraction(str(probe.video.get("time_base")))
    return _source_packets(path, zero, partial(
        _squeeze, probe.video_index, tick, prescale=_setts_prescales()))


def _squeeze(
    index: int, tick: Fraction, lines: Iterable[str], _zero: float, *, prescale: bool = False,
) -> str:
    """The setts filter for stream `index`, its times in ticks of `tick`
    seconds, by ffprobe's listing of the file's packets (_source_packets): the
    pictures it marks as discarded get one tick each of the copy's finer time
    base, in the order they are presented in, and the first one shown follows
    them. PackageError where one of them is presented after a shown picture.
    `prescale`: the expressions work in the copy's time base (_setts_prescales)."""
    # (presented, decoded, hidden) of every picture decoded before the first
    # shown one is presented: no hidden picture can come later.
    head: list[tuple[int, int, bool]] = []
    hidden_until, shown_from = -math.inf, math.inf
    for line in lines:
        said = dict(part.split("=", 1) for part in line.strip().split("|") if "=" in part)
        shown, decoded = _seconds(said.get("pts_time")), _seconds(said.get("dts_time"))
        if said.get("stream_index") != str(index) or shown is None or decoded is None:
            continue
        pts, dts = round(shown / tick), round(decoded / tick)
        hidden = "D" in said.get("flags", "")
        if not head or head[-1][1] < shown_from:
            head.append((pts, dts, hidden))
        if hidden:
            hidden_until = max(hidden_until, pts)
        else:
            shown_from = min(shown_from, pts)
    if not hidden_until < shown_from < math.inf:
        raise PackageError(
            "the source's edit list leaves out pictures at its end or in its middle, which a "
            "package would show: check or replace the original, or convert it")

    last = max(i for i, (_, _, hidden) in enumerate(head) if hidden)
    first_pts, first_dts, _ = head[0]
    # The shortest time between two decode times: two pictures presented that
    # far apart or further get two places.
    step = min(b[1] - a[1] for a, b in pairwise(head[:last + 2]) if b[1] > a[1])
    places = [round((pts - first_pts) / step) for pts, _, hidden in head if hidden]
    lowest = min(places)        # below 0 for a picture presented before the key picture
    span = int(shown_from) - first_pts
    count = round(span / step) - lowest
    finer = max(1, math.ceil(_TICKS * tick))
    # The hidden pictures' ticks must end before the second shown picture, and
    # their decode times lie before the next picture's, which must be no later
    # than the first shown one is presented (as it is wherever decode times
    # follow the times presented at, and where there is such a picture).
    resume = head[last + 1][1] if last + 1 < len(head) else math.inf
    if count >= step * finer or resume > shown_from:
        raise PackageError(
            "the pictures hidden before the source's start can't be packaged: check or replace "
            "the original, or convert it")
    # Up to the last hidden picture the decode times are a tick apart, but a
    # shown one among them keeps its own.
    kept = "".join(f"-lte(N,{i})*{(head[i + 1][1] - head[i][1]) * finer - 1}"
                   for i in range(last + 1) if not head[i][2])
    # The expressions read the source's times and give the copy's ticks; where
    # they are prescaled they read the copy's ticks too.
    read, given = (finer, 1) if prescale else (1, finer)
    since = "PTS-STARTPTS"
    start = f"(STARTPTS+{span * read})*{given}"
    # The key picture first: a picture presented before it in the file (a
    # leading one, of an open group, which no later picture refers to) takes a
    # tick after it. A player that plays through media source extensions drops
    # a group whose key picture is not presented first.
    place = (f"round(({since})/{step * read})"
             f"+if(lt({since},0),{1 - lowest},gt({since},0)*{-lowest})")
    expressions = {
        **({"prescale": "1"} if prescale else {}),
        "time_base": str(tick / finer),
        "pts": (f"if(lt({since},{span * read}),{start}+{place},"
                f"if(lt({since},{span * read + 1}),{start}+{count},PTS*{given}))"),
        "dts": (f"if(lt(N,{last + 1}),(STARTDTS+{(resume - first_dts) * read})*{given}"
                f"-({last + 1}-N){kept},DTS*{given})"),
        "duration": f"DURATION*{given}",
    }
    return "setts=" + ":".join(f"{name}={value}".replace(",", "\\,")
                               for name, value in expressions.items())


def _video_filters(hevc_args: list[str], squeeze: str) -> list[str]:
    """The bitstream filters of a video copy: `hevc_args` (_hevc_input's), and
    `squeeze` (_hidden_start). One -bsf:v takes them all: of two, ffmpeg takes
    the last."""
    if not squeeze:
        return hevc_args
    return ["-bsf:v", ",".join([*hevc_args[1:], squeeze])]


def _run_copy(label: str, args: list[str], used: str, path: Path, made: Path,
              probe: _Probe) -> None:
    """Run a stream copy that reads `used` and writes the video to `made`; its
    original's probe is `probe`. One that read a Matroska file through a head
    with a whole record (_whole_record_input) and failed, or made a copy
    _head_copy_off finds off, is run again as without one: the file itself,
    through the Annex B round trip, as every such file was copied before. A
    failure of the machine's raises instead (_blame_machine)."""
    try:
        _run_ffmpeg_capturing(label, args)
    except PackageError as e:
        if used == str(path):
            raise
        _blame_machine(f"ffmpeg {label}", e, made)
        log.warning("packager.hevc.whole_record_failed", label=label, path=str(path),
                    error=str(e)[:300])
        _run_ffmpeg_capturing(label, _annex_b_instead(args, used, path))
        return
    if used == str(path):
        return
    off = _head_copy_off(made, probe)
    if off is not None:
        log.warning("packager.hevc.whole_record_off", label=label, path=str(path), why=off)
        _run_ffmpeg_capturing(label, _annex_b_instead(args, used, path))


def _head_copy_off(made: Path, probe: _Probe) -> str | None:
    """Why a copy made through the head is not kept, None where it is: its
    video not as long as the original's (within 0.1 %, at least 0.5 s). It
    sees a copy cut short or retimed, not one of the right length that
    doesn't decode. A failure of the machine's raises (_blame_machine)."""
    try:
        out = run_tool(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=duration", "-of", "json", str(made)], reads=(made,),
            capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL, timeout=120)
        streams = json.loads(out.stdout).get("streams") or []
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        _blame_machine("the copy can't be probed", e)
        return f"the copy can't be probed: {str(e)[:200]}"
    if len(streams) != 1:
        return "the copy has no video stream"
    got = _seconds(streams[0].get("duration"))
    wants = _video_seconds(probe)
    if got is None or (wants and not any(abs(got - w) <= max(0.5, 0.001 * w) for w in wants)):
        return f"its video is {got} s, the original's {' or '.join(map(str, wants))} s"
    return None


def _seconds(value: Any) -> float | None:
    """Seconds from a probe's number or a tag's HH:MM:SS.fraction; None."""
    text = str(value or "").strip()
    try:
        if ":" not in text:
            return float(text) if text and text != "N/A" else None
        h, m, sec = text.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except ValueError:
        return None


def _video_seconds(probe: _Probe) -> list[float]:
    """What the original's video may last, a copy counting from its first
    picture: its stream's duration; else its DURATION tag's (Matroska), or the
    file's. Where the video starts late the tag may be the track's own length
    (mkvmerge's) or count from 0 (FFmpeg's muxer's), so it is taken as it is
    or less that start, and the file's own duration tells them apart where it
    can: start plus tag past the file's end leaves only less the start, start
    plus tag at the file's end only as it is. None known: []."""
    seconds = _seconds(probe.video.get("duration"))
    if seconds is not None:
        return [seconds]
    tags = probe.video.get("tags") or {}
    end = next((s for k, v in tags.items() if k.upper().startswith("DURATION")
                and (s := _seconds(v)) is not None), None)
    whole = probe.duration_ms / 1000 if probe.duration_ms else None
    if end is None:
        end = whole
    if end is None:
        return []
    start = max(0.0, _seconds(probe.video.get("start_time")) or 0.0)
    if not start:
        return [end]
    if whole is not None:
        slack = max(0.5, 0.001 * whole)
        if start + end > whole + slack:     # counted from 0
            return [end - start]
        if abs(start + end - whole) <= slack:   # the track's own length, to the file's end
            return [end]
    return [end, end - start]


def _annex_b_instead(args: list[str], used: str, path: Path) -> list[str]:
    """`args` reading the file at path itself, its video copied through Annex B,
    where they read it through the input `used`."""
    out = [str(path) if a == used else a for a in args]
    at = next(i for i in range(len(out) - 1) if out[i:i + 2] == ["-c:v", "copy"])
    return [*out[:at + 2], "-bsf:v", "hevc_mp4toannexb", *out[at + 2:]]


def _whole_record_input(path: Path, stream_index: int | None, tmpdir: Path,
                        name: str) -> str | None:
    """An ffmpeg input that is the Matroska file at path with a whole hvcC in
    the CodecPrivate of its HEVC track: a head written in tmpdir, then the
    file's own bytes from the end of its Tracks. None where it can't be made.
    A failure of the machine's, at the read of the file or the write of the
    head, raises instead (_blame_machine, _blame)."""
    source = os.path.abspath(path)
    head = tmpdir / f"{name}-head.mkv"
    if "|" in source or "|" in str(head):   # the concat protocol's separator
        return None
    record = _whole_hvcc(Path(source), stream_index, tmpdir / f"{name}-record.mp4")
    if record is None:
        return None
    try:
        rest = _matroska_head(Path(source), record, head)
    except (OSError, ValueError, IndexError, StopIteration) as e:   # a 0x00 lead byte: next()
        if isinstance(e, OSError):      # the file's read, or the head's write
            _blame_machine("a head can't be written", e, head)
            _blame("a head can't be written", str(e), Path(source))
        log.warning("packager.hevc.head_failed", path=source, error=str(e)[:200])
        return None
    if rest is None:
        return None
    url = f"concat:{head}|subfile,,start,{rest},end,0,,:{source}"
    try:
        differ = _first_packets_differ(source, url)
    except (NotReady, _MachineFailed):  # the machine's doing, not the proof's
        raise
    except Exception as e:              # nothing in the proof fails a package: not proven
        differ = f"the proof failed: {type(e).__name__}: {str(e)[:160]}"
    if differ is not None:
        log.warning("packager.hevc.head_unproven", path=source, why=differ)
        return None
    return url


def _first_packets_differ(source: str, url: str) -> str | None:
    """How the first _PROOF_PACKETS packets read through the head differ from
    the file's own (every stream's: its index, time, size and bytes), None
    where they don't. They come from the first Cluster, where the head ends:
    a join off by a byte that matters there, a dropped Cluster or another
    timestamp scale shows in them. A cover picture's packet is left out on
    both sides: no copy maps it, and one attached behind the Clusters is found
    only through the SeekHead the head makes a Void. A failure of the
    machine's raises (_blame_machine)."""
    def first(url: str) -> list[tuple[Any, ...]] | None:
        try:
            out = run_tool(
                ["ffprobe", "-v", "error", "-read_intervals", f"%+#{_PROOF_PACKETS + 8}",
                 "-show_entries", "packet=stream_index,pts_time,size,data_hash:stream=index"
                 ":stream_disposition=attached_pic", "-show_data_hash", "md5", "-of", "json",
                 url],
                reads=(Path(source),), capture_output=True, text=True, check=True,
                stdin=subprocess.DEVNULL, timeout=120)
            got = json.loads(out.stdout)
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as e:
            _blame_machine("the first packets can't be read", e)
            return None
        covers = {st.get("index") for st in got.get("streams") or []
                  if isinstance(st, dict) and (st.get("disposition") or {}).get("attached_pic")}
        packets = [(p.get("stream_index"), p.get("pts_time"), p.get("size"), p.get("data_hash"))
                   for p in got.get("packets") or []
                   if isinstance(p, dict) and p.get("stream_index") not in covers]
        return packets[:_PROOF_PACKETS]
    own, read = first(source), first(url)
    if not own or read is None:
        return "the first packets can't be read"
    if read != own:
        at = next((i for i, (a, b) in enumerate(zip(own, read, strict=False)) if a != b),
                  min(len(own), len(read)))
        return (f"packet {at} differs: {read[at] if at < len(read) else None} "
                f"for {own[at] if at < len(own) else None}")
    return None


def _whole_hvcc(path: Path, stream_index: int | None, out: Path) -> bytes | None:
    """The hvcC FFmpeg's MP4 muxer builds from the first packet's parameter
    sets (that packet copied through Annex B); None where it holds none. A
    failure of the machine's raises (_blame_machine)."""
    try:
        run_tool(
            ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-map", f"0:{stream_index}" if stream_index is not None else "0:v:0",
             "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-tag:v", "hvc1", "-frames:v", "1",
             "-an", "-sn", "-dn", "-f", "mp4", str(out)],
            reads=(path,), capture_output=True, text=True, errors="replace", check=True,
            stdin=subprocess.DEVNULL, timeout=120)
        record = _codec_private(out, 0)
    except (OSError, subprocess.SubprocessError) as e:
        _blame_machine("a stream's decoder configuration can't be read", e, out)
        log.warning("packager.hevc.record_failed", path=str(path), error=str(e)[:200])
        return None
    finally:
        out.unlink(missing_ok=True)
    return record if record is not None and not _hvcc_lacks_parameter_sets(record) else None


def _ebml_element(data: bytes, p: int) -> tuple[int, int, int, int, int]:
    """(id, start, payload start, end, size width) of the element at p; end is
    -1 for an unknown size."""
    lead = data[p]
    id_len = next(n for n in range(1, 5) if lead & (0x80 >> (n - 1)))
    eid = int.from_bytes(data[p:p + id_len], "big")
    q = p + id_len
    first = data[q]
    width = next(n for n in range(1, 9) if first & (0x80 >> (n - 1)))
    value = int.from_bytes(data[q:q + width], "big") & ((1 << (7 * width)) - 1)
    unknown = value == (1 << (7 * width)) - 1
    return eid, p, q + width, -1 if unknown else q + width + value, width


def _ebml_size(value: int, width: int | None = None) -> bytes:
    """An EBML size field holding value, `width` bytes long (the shortest
    where None); all ones is reserved for an unknown size."""
    width = width or next(w for w in range(1, 9) if value < (1 << (7 * w)) - 1)
    if value >= (1 << (7 * width)) - 1:
        raise ValueError(f"{value} does not fit {width} bytes")
    return ((1 << (7 * width)) | value).to_bytes(width, "big")


def _ebml_children(data: bytes, start: int, end: int) -> list[tuple[int, int, int, int, int]]:
    """The elements in data[start:end], no more than _HEAD_ELEMENTS of them."""
    out, p = [], start
    while p < end:
        if len(out) >= _HEAD_ELEMENTS:
            raise ValueError(f"more than {_HEAD_ELEMENTS} elements")
        el = _ebml_element(data, p)
        if el[3] < 0 or el[3] > end:
            raise ValueError("a child element without a size, or past its parent")
        out.append(el)
        p = el[3]
    return out


def _ebml_void(total: int) -> bytes:
    """An EBML Void element `total` bytes long, in all."""
    for width in range(1, 9):
        payload = total - 1 - width
        if payload >= 0 and payload < (1 << (7 * width)) - 1:
            return bytes([_EBML_VOID]) + _ebml_size(payload, width) + bytes(payload)
    raise ValueError(f"no Void of {total} bytes")


def _matroska_head(path: Path, record: bytes, head: Path) -> int | None:
    """Write `head`: the Matroska file's start up to and including its Tracks,
    the CodecPrivate of its one HEVC track that lacks parameter sets replaced
    by `record`, its SeekHead by a Void, the sizes and a CRC-32 that hold them
    made true. Returns where in the file the bytes after its Tracks start;
    None where the file is not laid out as a test proves (see above)."""
    with open(path, "rb") as f:
        data = f.read(_HEAD_LIMIT)
    eid, _, _, end, _ = _ebml_element(data, 0)
    if eid != _EBML_HEADER or end < 0:
        return None
    seg_id, seg_at, seg_payload, seg_end, seg_width = _ebml_element(data, end)
    if seg_id != _SEGMENT:
        return None
    level = []                          # the Segment's elements up to its first Cluster
    p = seg_payload
    while True:
        if p >= len(data) or len(level) >= _HEAD_ELEMENTS:
            return None
        el = _ebml_element(data, p)
        level.append(el)
        if el[0] == _CLUSTER:
            break
        if el[3] < 0 or el[3] > len(data):
            return None
        p = el[3]
    ids = [el[0] for el in level[:-1]]
    if _TRACKS not in ids:              # a second one is in neither list below
        return None
    t = ids.index(_TRACKS)
    if not set(ids[:t]) <= _BEFORE_TRACKS or _INFO not in ids[:t] \
            or not set(ids[t + 1:]) <= _AFTER_TRACKS:
        return None
    before = b"".join(_ebml_void(e - start) if eid == _SEEKHEAD else data[start:e]
                      for eid, start, _, e, _ in level[:t])
    _, tracks_at, tracks_payload, tracks_end, _ = level[t]
    children = _ebml_children(data, tracks_payload, tracks_end)
    for i, (cid, cstart, _, cend, _) in enumerate(children):
        if cid == _EBML_CRC32 and (i != 0 or cend - cstart != 6):
            return None                 # only the six-byte form, at Tracks' head
        if cid not in (_EBML_CRC32, _TRACK_ENTRY):
            return None
    hevc = []
    for cid, cstart, cpayload, cend, _ in children:
        if cid != _TRACK_ENTRY:
            continue
        fields = _ebml_children(data, cpayload, cend)
        by_id = {fid: data[fp:fe] for fid, _, fp, fe, _ in fields}
        private = by_id.get(_CODEC_PRIVATE)
        if (by_id.get(_CODEC_ID) or b"").rstrip(b"\x00") == b"V_MPEGH/ISO/HEVC" \
                and private is not None \
                and _hvcc_lacks_parameter_sets(private):
            hevc.append((cstart, cpayload, cend, [f[0] for f in fields], private))
    if len(hevc) != 1:
        return None
    entry_at, entry_payload, entry_end, entry_ids, private = hevc[0]
    if _EBML_CRC32 in entry_ids or _CONTENT_ENCODINGS in entry_ids \
            or entry_ids.count(_CODEC_PRIVATE) != 1:
        return None
    if private[21] & 3 != record[21] & 3:   # the samples' NAL length size
        return None
    entry = bytearray()
    for fid, fstart, _fp, fe, _ in _ebml_children(data, entry_payload, entry_end):
        entry += (_CODEC_PRIVATE.to_bytes(2, "big") + _ebml_size(len(record)) + record
                  if fid == _CODEC_PRIVATE else data[fstart:fe])
    entry = bytes([_TRACK_ENTRY]) + _ebml_size(len(entry)) + bytes(entry)
    body = bytearray()
    crc_at = None
    for cid, cstart, _, cend, _ in children:
        if cid == _EBML_CRC32 and not body:
            crc_at = len(body)
        body += entry if cstart == entry_at else data[cstart:cend]
    if crc_at is not None:          # the CRC-32 of the rest of Tracks, little-endian
        body[crc_at + 2:crc_at + 6] = zlib.crc32(bytes(body[crc_at + 6:])).to_bytes(4, "little")
    tracks = _TRACKS.to_bytes(4, "big") + _ebml_size(len(body)) + bytes(body)
    delta = len(tracks) - (tracks_end - tracks_at)
    if seg_end < 0:
        size = data[seg_payload - seg_width:seg_payload]
    else:
        try:
            size = _ebml_size(seg_end - seg_payload + delta, seg_width)
        except ValueError:          # an unknown size, as wide
            size = ((1 << (7 * seg_width + 1)) - 1).to_bytes(seg_width, "big")
    head.write_bytes(bytes(data[:seg_payload - seg_width]) + size + bytes(before) + tracks)
    return tracks_end


def _parameter_sets_in_band_only(path: Path, stream_index: int | None) -> bool:
    """Whether the HEVC stream's decoder configuration record, the hvcC its
    container carries, lacks a VPS, an SPS or a PPS. False when it has all
    three, when it is none (no record, or Annex B parameter sets, which the
    muxer reads itself) and when it can't be read."""
    record = _codec_private(path, stream_index)
    return record is not None and _hvcc_lacks_parameter_sets(record)


def _codec_private(path: Path, stream_index: int | None) -> bytes | None:
    """A stream's extradata (a Matroska CodecPrivate, an MP4 sample entry's
    record), as ffprobe dumps it; None without one, or when it can't be
    read. A failure of the machine's raises (_blame_machine)."""
    try:
        out = run_tool(
            ["ffprobe", "-v", "error", "-select_streams",
             str(stream_index) if stream_index is not None else "v:0",
             "-show_entries", "stream=extradata_size,extradata", "-show_data",
             "-print_format", "json", str(path)], reads=(path,),
            capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL, timeout=120)
        streams = json.loads(out.stdout).get("streams") or []
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as e:
        _blame_machine("a stream's decoder configuration can't be read", e)
        log.warning("packager.extradata_probe_failed", path=str(path), error=str(e)[:200])
        return None
    if len(streams) != 1 or not isinstance(streams[0], dict):
        return None
    size = streams[0].get("extradata_size")
    data = _dump_bytes(streams[0].get("extradata") or "")
    return data if isinstance(size, int) and size > 0 and len(data) == size else None


def _dump_bytes(dump: str) -> bytes:
    """The bytes of an ffprobe -show_data dump: lines of an offset, then up
    to 16 bytes in hex, two to a group, in the 41 columns after it, then
    their text. b"" for a dump it can't read."""
    out = bytearray()
    for line in dump.splitlines():
        if _DUMP_LINE.match(line):
            try:
                out += bytes.fromhex(line[10:51])
            except ValueError:
                return b""
    return bytes(out)


def _hvcc_lacks_parameter_sets(record: bytes) -> bool:
    """Whether an HEVCDecoderConfigurationRecord (ISO/IEC 14496-15) names
    no VPS, no SPS or no PPS of the base layer (nuh_layer_id 0), or ends
    before its arrays do: the record FFmpeg's MP4 muxer can't rebuild.
    False for what isn't one (none, or Annex B parameter sets)."""
    if len(record) < 23 or record[0] != 1:
        return False
    found: set[int] = set()
    pos = 23
    for _ in range(record[22]):              # numOfArrays
        if pos + 3 > len(record):
            return True
        nal_type = record[pos] & 0x3F
        count = int.from_bytes(record[pos + 1:pos + 3], "big")
        pos += 3
        for _ in range(count):
            if pos + 2 > len(record):
                return True
            length = int.from_bytes(record[pos:pos + 2], "big")
            pos += 2
            if pos + length > len(record):
                return True
            if length >= 2 and ((record[pos] & 1) << 5 | record[pos + 1] >> 3) == 0:
                found.add(nal_type)
            pos += length
    return not _HEVC_PARAMETER_SETS <= found


# The English name of every ISO 639-1 language, by its 639-1 code, its
# ISO 639-2/T code and, where it differs, its 639-2/B code; then 639-2
# codes media files carry that have no 639-1 code. Rendition NAMEs are
# these names.
_LANGUAGE_TABLE = """\
aa aar - Afar
ab abk - Abkhazian
ae ave - Avestan
af afr - Afrikaans
ak aka - Akan
am amh - Amharic
an arg - Aragonese
ar ara - Arabic
as asm - Assamese
av ava - Avaric
ay aym - Aymara
az aze - Azerbaijani
ba bak - Bashkir
be bel - Belarusian
bg bul - Bulgarian
bi bis - Bislama
bm bam - Bambara
bn ben - Bengali
bo bod tib Tibetan
br bre - Breton
bs bos - Bosnian
ca cat - Catalan
ce che - Chechen
ch cha - Chamorro
co cos - Corsican
cr cre - Cree
cs ces cze Czech
cu chu - Church Slavic
cv chv - Chuvash
cy cym wel Welsh
da dan - Danish
de deu ger German
dv div - Divehi
dz dzo - Dzongkha
ee ewe - Ewe
el ell gre Greek
en eng - English
eo epo - Esperanto
es spa - Spanish
et est - Estonian
eu eus baq Basque
fa fas per Persian
ff ful - Fula
fi fin - Finnish
fj fij - Fijian
fo fao - Faroese
fr fra fre French
fy fry - Western Frisian
ga gle - Irish
gd gla - Scottish Gaelic
gl glg - Galician
gn grn - Guarani
gu guj - Gujarati
gv glv - Manx
ha hau - Hausa
he heb - Hebrew
hi hin - Hindi
ho hmo - Hiri Motu
hr hrv - Croatian
ht hat - Haitian Creole
hu hun - Hungarian
hy hye arm Armenian
hz her - Herero
ia ina - Interlingua
id ind - Indonesian
ie ile - Interlingue
ig ibo - Igbo
ii iii - Sichuan Yi
ik ipk - Inupiaq
io ido - Ido
is isl ice Icelandic
it ita - Italian
iu iku - Inuktitut
ja jpn - Japanese
jv jav - Javanese
ka kat geo Georgian
kg kon - Kongo
ki kik - Kikuyu
kj kua - Kuanyama
kk kaz - Kazakh
kl kal - Kalaallisut
km khm - Khmer
kn kan - Kannada
ko kor - Korean
kr kau - Kanuri
ks kas - Kashmiri
ku kur - Kurdish
kv kom - Komi
kw cor - Cornish
ky kir - Kyrgyz
la lat - Latin
lb ltz - Luxembourgish
lg lug - Ganda
li lim - Limburgish
ln lin - Lingala
lo lao - Lao
lt lit - Lithuanian
lu lub - Luba-Katanga
lv lav - Latvian
mg mlg - Malagasy
mh mah - Marshallese
mi mri mao Maori
mk mkd mac Macedonian
ml mal - Malayalam
mn mon - Mongolian
mr mar - Marathi
ms msa may Malay
mt mlt - Maltese
my mya bur Burmese
na nau - Nauru
nb nob - Norwegian Bokmål
nd nde - North Ndebele
ne nep - Nepali
ng ndo - Ndonga
nl nld dut Dutch
nn nno - Norwegian Nynorsk
no nor - Norwegian
nr nbl - South Ndebele
nv nav - Navajo
ny nya - Nyanja
oc oci - Occitan
oj oji - Ojibwa
om orm - Oromo
or ori - Odia
os oss - Ossetic
pa pan - Punjabi
pi pli - Pali
pl pol - Polish
ps pus - Pashto
pt por - Portuguese
qu que - Quechua
rm roh - Romansh
rn run - Rundi
ro ron rum Romanian
ru rus - Russian
rw kin - Kinyarwanda
sa san - Sanskrit
sc srd - Sardinian
sd snd - Sindhi
se sme - Northern Sami
sg sag - Sango
si sin - Sinhala
sk slk slo Slovak
sl slv - Slovenian
sm smo - Samoan
sn sna - Shona
so som - Somali
sq sqi alb Albanian
sr srp - Serbian
ss ssw - Swati
st sot - Southern Sotho
su sun - Sundanese
sv swe - Swedish
sw swa - Swahili
ta tam - Tamil
te tel - Telugu
tg tgk - Tajik
th tha - Thai
ti tir - Tigrinya
tk tuk - Turkmen
tl tgl - Tagalog
tn tsn - Tswana
to ton - Tongan
tr tur - Turkish
ts tso - Tsonga
tt tat - Tatar
tw twi - Twi
ty tah - Tahitian
ug uig - Uyghur
uk ukr - Ukrainian
ur urd - Urdu
uz uzb - Uzbek
ve ven - Venda
vi vie - Vietnamese
vo vol - Volapük
wa wln - Walloon
wo wol - Wolof
xh xho - Xhosa
yi yid - Yiddish
yo yor - Yoruba
za zha - Zhuang
zh zho chi Chinese
zu zul - Zulu
- ast - Asturian
- fil - Filipino
- gsw - Swiss German
- haw - Hawaiian
- nds - Low German
- sco - Scots
- yue - Cantonese
- mul - Multiple languages
"""


def _parse_language_table(table: str) -> dict[str, str]:
    names: dict[str, str] = {}
    for row in table.splitlines():
        *codes, name = row.split(None, 3)
        names.update(dict.fromkeys((c for c in codes if c != "-"), name))
    return names


_LANGUAGE_NAMES = {
    **_parse_language_table(_LANGUAGE_TABLE),
    # The codes that name no language: no linguistic content (a film
    # without dialogue), undetermined (no tag, or one nobody checked) and
    # one without a code of its own (named as the clients name it).
    "zxx": "No dialogue",
    "und": "Unknown",
    "mis": "Other language",
}

# What a track's language is called in that language, where a source's
# title is likely to say it so ("Deutsch" on a German track).
_ENDONYMS = {
    "Arabic": "العربية", "Bulgarian": "Български", "Catalan": "Català",
    "Chinese": "中文", "Croatian": "Hrvatski", "Czech": "Čeština", "Danish": "Dansk",
    "Dutch": "Nederlands", "Estonian": "Eesti", "Finnish": "Suomi", "French": "Français",
    "German": "Deutsch", "Greek": "Ελληνικά", "Hebrew": "עברית", "Hindi": "हिन्दी",
    "Hungarian": "Magyar", "Icelandic": "Íslenska", "Indonesian": "Bahasa Indonesia",
    "Italian": "Italiano", "Japanese": "日本語", "Korean": "한국어", "Latvian": "Latviešu",
    "Lithuanian": "Lietuvių", "Norwegian": "Norsk", "Norwegian Bokmål": "Norsk bokmål",
    "Norwegian Nynorsk": "Norsk nynorsk", "Persian": "فارسی", "Polish": "Polski",
    "Portuguese": "Português", "Romanian": "Română", "Russian": "Русский",
    "Serbian": "Српски", "Slovak": "Slovenčina", "Slovenian": "Slovenščina",
    "Spanish": "Español", "Swedish": "Svenska", "Thai": "ไทย", "Turkish": "Türkçe",
    "Ukrainian": "Українська", "Vietnamese": "Tiếng Việt",
}


def _language_name(tag: str | None) -> str:
    """The English name of a track's language: 'eng' -> 'English', 'ger',
    'deu', 'de' and 'de-CH' -> 'German', 'zxx' -> 'No dialogue', 'und' or
    no tag -> 'Unknown'. A code it doesn't know is named by itself. The
    language alone: a NAME says its script and region too
    (_language_display_name)."""
    code = (tag or "").strip()
    primary = code.lower().replace("_", "-").split("-")[0] or "und"
    return _LANGUAGE_NAMES.get(primary) or code


def _parse_language_keys(table: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    for row in table.splitlines():
        one, t, b, _name = row.split(None, 3)
        keys.update(dict.fromkeys((c for c in (one, t, b) if c != "-"), one if one != "-" else t))
    return keys


# Each language by one key, from every code the table lists for it: its
# 639-1 code where it has one, else its 639-2/T code ('por', 'pt' -> 'pt';
# 'fil' -> 'fil'). The key regions.py lists a language's regions by.
_LANGUAGE_KEYS = _parse_language_keys(_LANGUAGE_TABLE)
_SUBTAGS = re.compile(r"[-_]")
_SCRIPT_SUBTAG = re.compile(r"^[A-Za-z]{4}$")
_REGION_SUBTAG = re.compile(r"^([A-Za-z]{2}|[0-9]{3})$")


def _subtags_of(code: str) -> tuple[str, str, str] | None:
    """The language key, script and region a code spells ('PT-BR' and
    'por_br' -> ('pt', '', 'BR'), 'zh-hant-tw' -> ('zh', 'Hant', 'TW'),
    'ES-419' -> ('es', '', '419'), 'eng' -> ('en', '', '')), each script and
    region one CLDR names (regions.py); what follows a singleton (an
    extension, a private use: 'en-US-x-custom') names nothing. None for a
    code with any other subtag ('de-1901', 'eng-sdh', 'pt-XY')."""
    primary, *rest = _SUBTAGS.split(code.strip())
    key = _LANGUAGE_KEYS.get(primary.lower(), primary.lower()) or "und"
    script = region = ""
    for sub in rest:
        if len(sub) == 1:
            break
        if not script and not region and _SCRIPT_SUBTAG.match(sub) \
                and sub.title() in regions.SCRIPT_NAMES:
            script = sub.title()
        elif not region and _REGION_SUBTAG.match(sub) and sub.upper() in regions.REGION_NAMES:
            region = sub.upper()
        else:
            return None
    return key, script, region


def _language_parts(tag: str | None) -> tuple[str, str, str]:
    """A track's language as its tag spells it: its key ('pt'; 'und' for
    none), and the script and the region the tag names ('pt-br' -> ('pt',
    '', 'BR')), '' where it names none or none _subtags_of reads."""
    code = (tag or "").strip()
    parts = _subtags_of(code) if code else None
    if parts is None:
        primary = _SUBTAGS.split(code)[0].lower() or "und"
        return _LANGUAGE_KEYS.get(primary, primary), "", ""
    return parts


def _language_display_name(tag: str | None, script: str = "", region: str = "") -> str:
    """The name a NAME gives a language: its English name, with its script
    and its region in brackets, as the clients' word list writes them
    ("Portuguese (Brazil)", "Chinese (Simplified)", "Chinese (Traditional,
    Taiwan)", "English (Guam)"; never "Brazilian Portuguese" or "pt-BR").
    No script or region for a code that names no one language or one the
    table doesn't know."""
    name = _language_name(tag)
    key = _language_parts(tag)[0]
    said = [regions.SCRIPT_NAMES[s] for s in (script,) if s]
    said += [regions.REGION_NAMES[r] for r in (region,) if r]
    if not said or key in _NO_LANGUAGE_CODES or key not in _LANGUAGE_NAMES:
        return name
    return f"{name} ({', '.join(said)})"


# What a source's title says of a track besides its language, by the rule
# the clients label tracks with (chino-web's lib/languages.ts, ported to
# the TV and mobile apps), so a NAME reads as their menus do. A title that
# names the source's audio format (a codec, a bit rate, a sample rate or
# depth: "AC3 5.1 @ 640 Kbps", "DTS-HD MA 5.1") says nothing of the track,
# which is AAC whatever the file had.
_FORMAT_WORDS = re.compile(
    r"(^|[^A-Za-z0-9])(dts(-hd)?|truehd|atmos|dolby|e?-?ac-?3|ddp?\+?|aac|flac|l?pcm|opus|mp3"
    r"|vorbis|lossless|master audio|\d+ ?k?hz|\d* ?[km]bps|kb/s|\d+[- ]?bit)(?![A-Za-z0-9])",
    re.IGNORECASE)
# A channel layout goes from a title that says more ("Commentary 5.1").
_LAYOUT_WORDS = re.compile(
    r"(^|[^A-Za-z0-9.])(mono|stereo|surround|[1-9]\.[0-2]|\d{1,2} ?ch(annels?)?)(?![A-Za-z0-9.])",
    re.IGNORECASE)
# A title that only numbers the track ("Track 2", "Audio Track 1", "#2").
_NUMBERED = re.compile(r"^(audio|sound|track|stream|[\s#])*\d*$", re.IGNORECASE)
_CODE_LIKE = re.compile(r"^[a-z]{2,3}([-_][a-z0-9]+)*$", re.IGNORECASE)
_EMPTY_BRACKETS = re.compile(r"\(\s*\)|\[\s*\]")
# The separators around a title's words: \u2013 and \u2014 are the en and em dash,
# \u00b7 the middle dot.
_EDGE_SEPARATORS = re.compile(r"^[\s\-\u2013\u2014:\u00b7,|/]+|[\s\-\u2013\u2014:\u00b7,|/]+$")
_LEADING_SEPARATORS = re.compile(r"^[\s\-\u2013\u2014:\u00b7,|]+")
_QUALIFIER_START = re.compile(r"^([\s\-\u2013\u2014:\u00b7,|(\[]|$)")
# The codes that name no one language to follow.
_NO_LANGUAGE_CODES = frozenset({"und", "zxx", "mul", "mis"})
# How long what a title adds to a NAME may be.
_TITLE_WORDS_MAX = 40


def _title_words(title: str | None, language: str | None) -> str:
    """What a track's source title says besides its language: "Commentary",
    "Director's commentary", "SDH", "Audio description", "Signs & Songs",
    "Forced" ("English (SDH)" on an English track: "SDH"); '' when it says
    nothing: no title, a format ("AC3 5.1 @ 640 Kbps", "DTS-HD MA", "AAC
    2.0"), a number ("Track 0", "#2"), the track's language by its name or
    code ("English", "Deutsch", "eng") or a code that names no language.
    A layout goes from it ("Commentary 5.1"); more than _TITLE_WORDS_MAX
    characters are cut at a word."""
    raw = (title or "").strip()
    if not raw or _FORMAT_WORDS.search(raw):
        return ""
    words = _LAYOUT_WORDS.sub(r"\1", raw)
    words = _EDGE_SEPARATORS.sub("", " ".join(_EMPTY_BRACKETS.sub("", words).split()))
    if not words or _NUMBERED.match(words) or _is_language_code(words, language):
        return ""
    if _lang_key(language) != "und":
        names = _names_of(_language_parts(language)[0]) or (_language_name(language),)
        for said in names:
            head, rest = words[:len(said)], words[len(said):]
            if said and head.casefold() == said.casefold() and _QUALIFIER_START.match(rest):
                words = _LEADING_SEPARATORS.sub("", rest).strip()
                if words[:1] + words[-1:] in ("()", "[]"):
                    words = words[1:-1].strip()
                break
    if not words or _NUMBERED.match(words):
        return ""
    if len(words) > _TITLE_WORDS_MAX:
        # At a word, unless that leaves less than half; with the ellipsis.
        room = _TITLE_WORDS_MAX - 1
        cut = words[:room + 1].rsplit(" ", 1)[0]
        if not room // 2 <= len(cut) <= room:
            cut = words[:room]
        words = _EDGE_SEPARATORS.sub("", cut) + "…"
    return words


def _is_language_code(title: str, language: str | None) -> bool:
    """A title that is only a language code: its track's own ('eng' or 'en'
    on an English track), with no script or region its tag doesn't name
    ('pt-BR' on 'pt-br', not on 'pt-pt'), or one that names no language
    ('und')."""
    if not _CODE_LIKE.match(title):
        return False
    key, script, region = _language_parts(title)
    if key in _NO_LANGUAGE_CODES:
        return True
    own, own_script, own_region = _language_parts(language)
    return (key == own and script in ("", own_script)
            and (not region or _same_region(region, own_region)))


def _same_region(a: str, b: str) -> bool:
    """Two region codes CLDR names alike ('GB' and 'UK')."""
    return bool(a and b) and regions.REGION_NAMES.get(a) == regions.REGION_NAMES.get(b)


# What a title may call a language's region other than by an English name
# (chino-web's REGION_WORDS): "Español Latino" is Spanish (Latin America).
_REGION_WORDS = {
    "es": {"latino": "419", "latinoamericano": "419", "latam": "419"},
    "fr": {"canadien": "CA", "quebecois": "CA", "quebec": "CA"},
    "pt": {"brasileiro": "BR", "europeu": "PT"},
}
# The words a Chinese track's title gives its script in (chino-web's
# CHINESE_SCRIPTS): the track is named by its script, "Chinese
# (Simplified)", as a track tagged with it is.
_CHINESE_SCRIPTS = {
    **dict.fromkeys(("简体中文", "簡體中文", "简体", "簡體", "简中", "簡中", "chs", "simplified"),
                    "Hans"),
    **dict.fromkeys(("繁體中文", "繁体中文", "繁體", "繁体", "繁中", "cht", "traditional"), "Hant"),
}
# A bracket in a title: round, square, or a Chinese or Japanese title's
# full-width round ones.
_BRACKETED = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|\uff08([^\uff08\uff09]*)\uff09")
_MASKED_BRACKET = re.compile("\x01(\\d+)\x02")
# Where a title's parts meet outside a bracket (chino-web's PART_SEPARATOR):
# "Chinese (Simplified) · 中文", "Portuguese - Brazil", "Commentary: eng".
_PART_SEPARATOR = re.compile(
    r"\s*[\u00b7|/\u2013\u2014]\s*|\s+-\s+|\s*:\s+|\s*,\s+")
# A region's code as a title gives it in brackets: two capitals, or the
# three digits of one of the world's regions ("419").
_BRACKETED_REGION = re.compile(r"^([A-Z]{2}|[0-9]{3})$")


# The combining accents a fold drops, as the clients' (and
# scripts/regions.mjs's) fold does: U+0300 to U+036F.
_ACCENTS = re.compile("[" + chr(0x300) + "-" + chr(0x36F) + "]")


def _folded(text: str) -> str:
    """Lower-cased, without its accents: "Québécois" is "quebecois", the
    form regions.py keys words by."""
    return _ACCENTS.sub("", unicodedata.normalize("NFD", text)).lower().strip()


def _names_of(key: str) -> tuple[str, ...]:
    """What the language `key` is called, the longest first: its English
    name, and its name in itself as a title is likely to say it
    (_ENDONYMS) and as CLDR gives it (regions.OWN_NAMES): ('Finnish',
    'Suomi') for 'fi', ('Bahasa Indonesia', 'Indonesian', 'Indonesia') for
    'id'. Nothing for a key the table doesn't know."""
    name = _LANGUAGE_NAMES.get(key)
    if not name:
        return ()
    names: dict[str, str] = {}
    for said in (name, _ENDONYMS.get(name, ""), *regions.OWN_NAMES.get(key, ())):
        if said:
            names.setdefault(_folded(said), said)
    return tuple(sorted(names.values(), key=len, reverse=True))


def _piece_says(piece: str, key: str, bracketed: bool) -> tuple[str, str] | None:
    """The script and the region a whole piece of a title - a part, or a
    bracket - names of the language `key`, each '' where it names none
    (("", "") for a piece that only names the language again: a code of
    it, "eng", "pt", or its name, "English", "Suomi", "中文"); None for a
    piece that names neither. As the clients read one (chino-web's
    pieceSays): a code of the language ("PT-BR", "zh-Hans", "es-419"); in
    brackets, a region's code that is one of the language's regions
    ("Português (BR)": regions.LANGUAGE_REGIONS; "English (BD)" names
    none); the language's name (_names_of), before any region, so
    "Suomi" on a Finnish track is the language, not Finland; words that
    name a region or a script (_words_say), alone or with the language's
    name ("Español Latino", "Chinese Simplified")."""
    own_regions = regions.LANGUAGE_REGIONS.get(key, frozenset())
    if bracketed and _BRACKETED_REGION.match(piece) and piece in own_regions:
        return "", piece
    if _CODE_LIKE.match(piece):
        said = _subtags_of(piece)
        if said is not None and said[0] == key:
            return said[1], said[2]
    folded = _folded(piece)
    names = [_folded(name) for name in _names_of(key)]
    if folded in names:
        return "", ""
    said = _words_say(folded, key)
    for own in names:
        if said is not None:
            break
        if folded.startswith(own + " "):
            said = _words_say(folded[len(own) + 1:], key)
        if said is None and folded.endswith(" " + own):
            said = _words_say(folded[:-len(own) - 1], key)
    return said


def _words_say(words: str, key: str) -> tuple[str, str] | None:
    """The script or the region folded words name for the language `key`:
    a region by a word the clients read as one ("latino"), by its name in
    the language itself ("brasil", "belgique", "estados unidos", "台灣") or
    by its English name ("brazil", "latin america", "uk", "us"), in that
    order, as chino-web's regionsOf; a regional form of the language by its
    name in the language or in English, or its adjective ("vlaams",
    "brazilian portuguese", "brazilian", "flemish"); a Chinese track's
    script ("简体中文", "simplified"). None for anything else."""
    if key == "zh" and words in _CHINESE_SCRIPTS:
        return _CHINESE_SCRIPTS[words], ""
    region = (_REGION_WORDS.get(key, {}).get(words)
              or regions.OWN_REGION_WORDS.get(key, {}).get(words)
              or regions.REGION_WORDS.get(words)
              or regions.DIALECTS.get(key, {}).get(words))
    return ("", region) if region else None


def _read_title(title: str, language: str | None) -> tuple[str, str, str]:
    """What a track's source title says of its language's script and
    region, and the title without it, by the rule the clients read a title
    with (chino-web's lib/languages.ts readParts), so a NAME reads as their
    menus do. Each part of the title and each bracket in it that names the
    track's language's script or region (_piece_says: "PT-BR", "zh-Hans",
    "ES-419", "Português (BR)", "Portuguese (Brazil)") goes from the title,
    its script and region taken, where they agree with the track's tag and
    with what the title named before; one that names another stays as it
    is ("PT-BR" on a 'pt-pt' track). A part or a bracket that only names
    the language again, by a code or a name, goes too ("Svenska (SV)",
    "Commentary (eng)", "Chinese (Simplified) · 中文", "Suomi"). A
    track of no known language reads nothing. Returns (title, script,
    region): the title as it was where nothing was read."""
    key, own_script, own_region = _language_parts(language)
    if not title or key in _NO_LANGUAGE_CODES:
        return title, "", ""
    found = {"script": "", "region": ""}

    def takes(script: str, region: str) -> bool:
        if script and any(s and s != script for s in (own_script, found["script"])):
            return False
        if region and any(r and not _same_region(r, region) for r in (own_region, found["region"])):
            return False
        found["script"] = found["script"] or script
        found["region"] = found["region"] or region
        return True

    brackets: list[str] = []

    def mask(m: re.Match[str]) -> str:
        brackets.append(next(g for g in m.groups() if g is not None))
        return f"\x01{len(brackets) - 1}\x02"

    changed = False
    kept_parts: list[str] = []
    for part in _PART_SEPARATOR.split(_BRACKETED.sub(mask, title)):
        inner = [brackets[int(i)] for i in _MASKED_BRACKET.findall(part)]
        main = _MASKED_BRACKET.sub(" ", part)
        kept: list[str] = []
        for text, bracketed in [(main, False), *((b, True) for b in inner)]:
            piece = " ".join(text.split())
            if not piece:
                continue
            said = _piece_says(piece, key, bracketed)
            if said is not None and takes(*said):
                changed = True
            else:
                kept.append(piece)
        if kept:
            kept_parts.append(" ".join([kept[0], *(f"({k})" for k in kept[1:])]))
    if not changed:
        return title, "", ""
    return " · ".join(kept_parts), found["script"], found["region"]


def _track_display_name(language: str | None, title: str | None, *, layout: str = "") -> str:
    """A rendition's NAME: the name of its language, with the script and
    the region its tag or its source title names in brackets ("Portuguese
    (Brazil)" for a 'pt-br' track and for a 'por' one titled "PT-BR" or
    "Português (BR)"), its layout (" 5.1"), then what its source title
    says besides ("English · Commentary"). A track of no known language is
    called what its title says, else "Unknown"; one without dialogue "No
    dialogue"."""
    rest, script, region = _read_title((title or "").strip(), language)
    words = _title_words(rest, language)
    if _lang_key(language) == "und" and words:
        return words + layout
    _, own_script, own_region = _language_parts(language)
    name = _language_display_name(language, own_script or script, own_region or region)
    return f"{name}{layout} · {words}" if words else name + layout


def _audio_display_name(meta: dict[str, Any], *, surround: bool = False) -> str:
    """The NAME of an audio rendition: the name of its language ("English",
    "No dialogue", "Unknown"), " 5.1" in the 5.1 group, then what the
    source's title says besides ("English · Commentary"). Not a title that
    only names a format ("AC3 5.1 @ 640 Kbps"): the track is AAC stereo
    whatever the file had. One its record makes a commentary or an audio
    description — by its stream's disposition alone (commentary,
    visualImpaired), or by a title its name leaves out ("fr-commentaire",
    read as a language's code) — is named as a title that says so is
    ("English · Commentary", "English · Audio description"), unless its name
    says it already: the NAME says what package.json does. A second track
    that reads the same is told apart by hls.unique_names."""
    name = _track_display_name(meta.get("language"), meta.get("title"),
                               layout=f" {SURROUND_LAYOUT}" if surround else "")
    purpose = rec.audio_rendition(meta, 0)["purpose"]
    if purpose == "commentary" and not _COMMENTARY_WORDS.search(name):
        name = f"{name} · Commentary"
    elif purpose == "description" and not _DESCRIPTION_WORDS.search(name):
        name = f"{name} · Audio description"
    return name


def _audio_meta_from_stream(
    idx: int, stream: dict[str, Any], transcoded: bool = False
) -> dict[str, Any]:
    """An audio rendition's manifest entry, and what its stream's disposition
    says it is for, as the record logic reads an original's stream
    (libv2_records' audio_purpose): a commentary (`commentary`), for the
    blind and visually impaired (`visualImpaired`); its record makes it so."""
    tags = stream.get("tags") or {}
    disp = stream.get("disposition") or {}
    return {
        "idx": idx,
        "codec": STEREO_CODEC if transcoded else stream.get("codec_name", STEREO_CODEC),
        "language": _track_language(stream),
        "title": tags.get("title") or "",
        **_audio_marks(stream),
        # Output channels: always 2 after the stereo downmix in
        # _prepare_source. Falls back to the source channel count only
        # for the (currently unreachable) passthrough path.
        "channels": 2 if transcoded else (stream.get("channels") or 2),
        "default": bool(disp.get("default")),
    }


@dataclass(frozen=True)
class _Sidecar:
    """How one embedded subtitle stream becomes a sidecar file: its name
    in subs/, the manifest's `format` for it, ffmpeg's output options for
    it, and whether it is written in the one pass over the source with the
    others (_extract_subtitles); for a styled stream, the name in subs/ of
    its styled original, written beside it, and ffmpeg's output options for
    that (_STYLED_OPTIONS, _SSA_STYLED_OPTIONS)."""
    index: int             # among the source's subtitle streams
    name: str
    format: str
    options: tuple[str, ...]
    one_pass: bool
    styled: str | None = None
    styled_options: tuple[str, ...] = ()


# A styled subtitle stream's original: the ASS script the stream carries,
# stream-copied into ffmpeg's ASS muxer — its header (the script info and
# the styles) and every event's text as the stream holds them, override
# tags and all, each line ended as the muxer ends it (LF). Nothing is
# encoded: libass draws the file as it would have drawn the stream. A
# Matroska SSA track is an ASS stream to ffmpeg (its header says SSA), so
# it is copied alike.
_STYLED_OPTIONS = ("-c:s", "copy", "-f", "ass")
# A stream ffprobe calls SSA (codec ssa: a NUT file's, never a Matroska
# track) is no ASS stream to ffmpeg's ASS muxer, which copies that alone:
# its events are written by ffmpeg's ASS encoder, from what its decoder
# reads of them. An ffmpeg that reads no such stream — 8.1 has no decoder
# for it — writes neither its WebVTT copy nor this, and the track is not
# packaged, which its record's essence says and the deletion gate names.
_SSA_STYLED_OPTIONS = ("-c:s", "ass", "-f", "ass")
STYLED_FORMAT = "ass"
# Every subtitle output's: its times as they are, also one before 0 (an
# event before the first video frame). By default ffmpeg's WebVTT and PGS
# writers moved such a track by its first event's time, every event as late;
# its ASS writer writes such a time as it is (0:00:00.-42). Those events are
# taken out or kept from 0 once written (_clip_before_zero).
_SUBTITLE_TIMES = ("-avoid_negative_ts", "disabled")
# How long a run of ffmpeg over the whole source for its subtitles may take,
# a generous bound: _SUBS_TIMEOUT seconds and _SUBS_TIMEOUT_PER_SECOND for
# every second of the source (a run reads it once), never more than
# _SUBS_TIMEOUT_MAX — a probe may say a duration of months. One that runs
# over is killed: a storage that stalls fails the title (the one pass) or
# costs the track it was for (one run of its own), logged, never holds the
# packager.
_SUBS_TIMEOUT = 600.0
_SUBS_TIMEOUT_PER_SECOND = 1.0
_SUBS_TIMEOUT_MAX = 6 * 3600.0


# Subtitle codecs that are bitmaps but not PGS: WebVTT can't be made of
# them (XSUB, and DVB teletext, which libzvbi decodes to bitmaps by
# default), and FFmpeg has no muxer for a VobSub .idx/.sub pair or a .dvb
# file. Their extraction fails while ffmpeg sets its outputs up, before
# it reads the source, so each keeps its own attempt, outside the pass
# with the others, which it would otherwise fail. VobSub is mkvextract's
# instead (_extract_vobsubs).
_SETUP_FAILS = frozenset({"dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"})


def _sidecar(index: int, codec: str) -> _Sidecar:
    if codec == "hdmv_pgs_subtitle":
        # PGS — stream-copy to a raw .sup file. The PGS bitstream IS the
        # .sup container (sequence of PCS/WDS/PDS/ODS/END segments);
        # ffmpeg -c:s copy preserves every byte. Clients that ship a PGS
        # renderer (Media3's PgsDecoder on Android, a libpgs-based canvas
        # overlay on web, a Swift PGS layer on iOS) can decode + composite
        # the bitmaps frame-accurate.
        return _Sidecar(index, f"{index}.sup", "pgs", ("-c:s", "copy", "-f", "sup"), True)
    if codec == "dvd_subtitle":
        # VobSub — a .sub + .idx pair (.idx is the palette + index, .sub
        # the bitmap stream). FFmpeg has no muxer for it: mkvextract
        # writes the pair, for every VobSub track of a Matroska source in
        # one read of it (_extract_vobsubs).
        return _Sidecar(index, f"{index}.idx", "vobsub", (), False)
    if codec == "dvb_subtitle":
        # DVB bitmap subs — rare outside broadcast recordings: a raw .dvb
        # file, for the same renderer-on-the-client story as PGS.
        return _Sidecar(index, f"{index}.dvb", "dvb", ("-c:s", "copy"), False)
    if codec in ("ass", "ssa"):
        # ASS/SSA — its WebVTT copy, which every client shows, and beside it
        # the script (N.ass), for a client that draws styles: an ASS stream's
        # as it is, an SSA stream's as ffmpeg's ASS encoder writes it.
        return _Sidecar(index, f"{index}.vtt", "webvtt", ("-c:s", "webvtt"), True,
                        styled=f"{index}.ass",
                        styled_options=_STYLED_OPTIONS if codec == "ass" else _SSA_STYLED_OPTIONS)
    return _Sidecar(index, f"{index}.vtt", "webvtt", ("-c:s", "webvtt"),
                    codec not in _SETUP_FAILS)


def _hearing_impaired(stream: dict[str, Any]) -> bool:
    """Whether a subtitle stream's disposition says it is for the deaf and
    hard of hearing: hearing_impaired, or captions (an MP4's captions), as
    the record logic reads an original's stream (libv2_records'
    subtitle_purpose: sdh by its disposition)."""
    disp = stream.get("disposition") or {}
    return bool(disp.get("hearing_impaired") or disp.get("captions"))


def _commentary(stream: dict[str, Any]) -> bool:
    """Whether a stream's disposition says it is a commentary (comment), as
    the record logic reads an original's stream (commentary by its
    disposition)."""
    return bool((stream.get("disposition") or {}).get("comment"))


def _visual_impaired(stream: dict[str, Any]) -> bool:
    """Whether an audio stream's disposition says it is for the blind and
    visually impaired: visual_impaired, or descriptions (an audio
    description), as the record logic reads an original's stream
    (libv2_records' audio_purpose: description by its disposition)."""
    disp = stream.get("disposition") or {}
    return bool(disp.get("visual_impaired") or disp.get("descriptions"))


def _audio_marks(stream: dict[str, Any]) -> dict[str, bool]:
    """The marks an audio rendition's manifest entry carries of what its
    stream's disposition says (commentary, visualImpaired): none for most."""
    return {**({"commentary": True} if _commentary(stream) else {}),
            **({"visualImpaired": True} if _visual_impaired(stream) else {})}


def _extract_subtitles(
    src: Path, probe: _Probe, subs_dir: Path,
    *,
    visible_indices: set[int] | None = None,
    timeline: str = "normalize",
    ts_offset: float = 0.0,
    left_out: list[str] | None = None,
    hidden_start: bool = False,
) -> list[dict[str, Any]]:
    """Extract every embedded subtitle stream as a sidecar file in
    `subs_dir/`. Text codecs (subrip, ass, mov_text, etc) get
    transcoded to WebVTT — that's what HLS clients consume natively.
    A styled stream (ASS/SSA) keeps its script as it is too, N.ass beside
    its WebVTT copy N.vtt (_STYLED_OPTIONS), for a client that draws its
    styles; the entry stays the WebVTT one, and says so in `styled`.
    Image codecs (PGS / VobSub / DVB) are stream-copied to their
    native container (.sup for PGS, .sub+.idx for VobSub, .dvb for
    DVB) so a client with an image-subtitle renderer can overlay
    them frame-accurate; clients without one can ignore the
    `format` hint and fall back to the WebVTT tracks for the same
    language. HLS can't carry the image formats; they stay sidecar-only.

    Every ffmpeg run writes its sidecars and scripts on the package's
    origin (_origin, by `timeline` and `ts_offset`), as the transmux writes
    the video and the audio: a cue at its frame's time.

    The PGS and text tracks are written in one ffmpeg run, one output
    each and one more for each styled original: the source is read once,
    not once per track — a title with dozens of tracks on slow storage
    took one full read of the file each.
    When that run fails, each track is extracted alone, as before, so a
    track ffmpeg can't extract costs that track only, and then the styled
    original of each that was, so a script ffmpeg can't copy costs that
    original only: its track keeps the WebVTT copy. A track of a codec
    that fails while ffmpeg sets its outputs up keeps an attempt of its
    own (_SETUP_FAILS): DVB tracks so are never extracted, as ffmpeg can't
    write them. VobSub tracks are mkvextract's, all of them in one more
    read of the source (_extract_vobsubs), a Matroska one only. A storage
    that fails a run is waited for (_blame), never a track left out; a
    track ffmpeg can't extract was tried twice, in the pass and alone, or
    alone twice.

    `left_out` given gets the name of every track the package lacks, its
    entry's id, and of every styled original, subN.ass.

    Returns the list of subtitle entries for the manifest. Each
    entry carries `format` so the catalog (and downstream clients)
    can distinguish what's on disk, `hearingImpaired` when its
    stream's disposition says it is for the deaf and hard of hearing
    (_hearing_impaired) and `commentary` when it says it is a commentary
    (_commentary): its NAME says so, and its record makes it sdh or a
    commentary; and `styled`, {path, format}, when its styled original is
    beside it.

    Every track is extracted regardless of the language whitelist
    (we don't lose data). `visible_indices` controls only the
    `visible` flag on each manifest entry — the client uses that
    to decide which to surface in the picker menu. None means every
    extracted track is visible. No entry is `default` here; package_item
    marks the one there may be (_pick_default_subtitle): the source's
    default flag doesn't count."""
    if not probe.subtitles:
        return []
    subs_dir.mkdir(exist_ok=True)
    codecs = [s.get("codec_name", "") for s in probe.subtitles]
    sidecars = [_sidecar(i, codec) for i, codec in enumerate(codecs)]
    timeout = min(_SUBS_TIMEOUT + _SUBS_TIMEOUT_PER_SECOND * max(probe.duration_ms, 0) / 1000,
                  _SUBS_TIMEOUT_MAX)
    def origin(*cs: _Sidecar) -> _Origin:
        # A run's origin, by the streams it reads. A cut MP4 (hidden_start):
        # ffmpeg reads the captions of one as if the cut fell where the caption
        # over it ends, every later one that much early. With the edit list a
        # plain shift and the timestamps kept, each is at the time a player
        # presents it.
        if hidden_start:
            return _Origin(copyts=True, offset=_raw_shift(timeline, ts_offset, probe),
                           shifted=True)
        return _origin(timeline, ts_offset, probe, [probe.subtitles[c.index] for c in cs])

    together = [c for c in sidecars if c.one_pass]
    outputs = sum(2 if c.styled else 1 for c in together)
    written = (_extract_together(src, subs_dir, together, timeout, origin(*together))
               if outputs > 1 else None)
    styled = {c.index for c in together if c.styled} if written is not None else set()
    if written is None:
        def alone(c: _Sidecar) -> bool:
            return _extract_alone(src, subs_dir, c, codecs[c.index], timeout, origin(c))

        # Where there was no pass, a track's first run is its own: one more.
        written = {c.index for c in together if alone(c) or (outputs <= 1 and alone(c))}
        styled = {c.index for c in together if c.styled and c.index in written
                  and _extract_styled(src, subs_dir, c, timeout, origin(c))}
    written |= _extract_vobsubs(src, subs_dir, [c for c in sidecars if c.format == "vobsub"],
                                probe.subtitles)
    written |= {c.index for c in sidecars
                if not c.one_pass and c.format != "vobsub"
                and _extract_alone(src, subs_dir, c, codecs[c.index], timeout, origin(c))}
    for c in [c for c in together if c.index in styled]:
        # ffmpeg's ASS muxer writes the script's header whatever events it
        # has: an empty file is a script it didn't write
        path = subs_dir / str(c.styled)
        if c.index not in written or not path.is_file() or path.stat().st_size == 0:
            log.warning("packager.subs.styled_failed", idx=c.index, error="no script written")
            path.unlink(missing_ok=True)
            styled.discard(c.index)
    # Every cue's text is within its cue (_join_cue_text), before cues are
    # taken out below. No event before the package's 0 (_clip_before_zero);
    # the VobSub pair, on the source's own clock, moved onto it
    # (_shift_vobsub).
    for c in sidecars:
        if c.index in written and c.format == "webvtt":
            if codecs[c.index] in _HARD_SPACE_CODECS:
                _hard_spaces(subs_dir / c.name, c.index)
            _join_cue_text(subs_dir / c.name, c.index)
        if c.index in written and c.format in ("webvtt", "pgs"):
            _clip_before_zero(subs_dir / c.name, c.format, c.index)
        if c.index in written and c.format == "vobsub":
            _shift_vobsub(subs_dir / c.name, _raw_shift(timeline, ts_offset, probe), c.index)
        if c.index in styled:
            _clip_before_zero(subs_dir / str(c.styled), STYLED_FORMAT, c.index)
    if left_out is not None:
        left_out.extend(f"sub{c.index}" for c in sidecars if c.index not in written)
        left_out.extend(f"sub{c.index}.ass" for c in sidecars
                        if c.styled and c.index in written and c.index not in styled)
    out: list[dict[str, Any]] = []
    for c, s in zip(sidecars, probe.subtitles, strict=True):
        if c.index not in written:
            continue
        if c.format == "pgs":
            log.info("packager.subs.pgs_sidecar", idx=c.index,
                     bytes=(subs_dir / c.name).stat().st_size)
        elif c.format == "vobsub":
            log.info("packager.subs.vobsub_sidecar", idx=c.index)
        elif c.format == "dvb":
            log.info("packager.subs.dvb_sidecar", idx=c.index)
        if c.index in styled:
            log.info("packager.subs.styled_original", idx=c.index,
                     bytes=(subs_dir / str(c.styled)).stat().st_size)
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        out.append({
            "id": f"sub{c.index}",
            "language": _track_language(s),
            "title": tags.get("title") or "",
            "default": False,
            "forced": bool(disp.get("forced")),
            **({"hearingImpaired": True} if _hearing_impaired(s) else {}),
            **({"commentary": True} if _commentary(s) else {}),
            # Client-side visibility hint. None means show every entry
            # (no whitelist configured); a set narrows to the source
            # indices the language filter accepted. We still write the
            # file for invisible tracks so a power-user feature can opt
            # back in without re-packaging.
            "visible": visible_indices is None or c.index in visible_indices,
            "path": f"subs/{c.name}",
            "format": c.format,
            **({"styled": {"path": f"subs/{c.styled}", "format": STYLED_FORMAT}}
               if c.index in styled else {}),
        })
    return out


def _extract_together(src: Path, subs_dir: Path, sidecars: list[_Sidecar],
                      timeout: float, origin: _Origin) -> set[int] | None:
    """Write every one of the sidecars in one ffmpeg run over the source,
    an output each, and the styled original of each that has one beside
    it, every one on the package's `origin`. Returns the indices it wrote
    — all of them, styled originals and all — or None when the run failed,
    with what it wrote removed. A run that takes longer than `timeout`
    seconds is killed, and the title fails (PackageError): a storage that
    stalls would stall every run of its own after it as well."""
    args = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
            *origin.input_args, "-i", str(src)]
    names = []
    for c in sidecars:
        args += ["-map", f"0:s:{c.index}", *c.options, *origin.output_args, *_SUBTITLE_TIMES,
                 str(subs_dir / c.name)]
        names.append(c.name)
        if c.styled:
            args += ["-map", f"0:s:{c.index}", *c.styled_options, *origin.output_args,
                     *_SUBTITLE_TIMES, str(subs_dir / c.styled)]
            names.append(c.styled)
    t0 = time.monotonic()
    try:
        result = run_tool(args, reads=(src,), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        for name in names:
            (subs_dir / name).unlink(missing_ok=True)
        log.warning("packager.subs.one_pass_timeout", tracks=len(sidecars),
                    timeout_s=round(timeout))
        raise PackageError(f"the subtitles' extraction ran over {round(timeout)} s: killed",
                           reasons.TIMED_OUT) from e
    except OSError as e:
        result = subprocess.CompletedProcess(args, -1, "", str(e))
    stderr = (result.stderr or "").strip()
    if result.returncode == 0 and all((subs_dir / name).is_file() for name in names):
        log.info("packager.subs.one_pass", tracks=len(sidecars),
                 elapsed_s=round(time.monotonic() - t0, 1), warnings=stderr[-300:] or None)
        return {c.index for c in sidecars}
    log.warning("packager.subs.one_pass_failed", tracks=len(sidecars), code=result.returncode,
                error=stderr[-500:] or None)
    for name in names:
        (subs_dir / name).unlink(missing_ok=True)
    _blame("the subtitles can't be extracted", stderr, src)
    return None


def _extract_vobsubs(src: Path, subs_dir: Path, cs: list[_Sidecar],
                     streams: list[dict[str, Any]]) -> set[int]:
    """Write each VobSub sidecar in `cs` as the .idx + .sub pair its name
    says, in one mkvextract run: the source is read once for all of them.
    FFmpeg has no VobSub muxer, and only a Matroska source holds tracks
    mkvextract takes. A sidecar's track is the one mkvmerge -J gives the
    id of its stream's index (`streams`, the probe's subtitle streams):
    both count a Matroska file's tracks in their order, and mkvmerge
    leaves out one it can't read without counting the rest again. A track
    it doesn't list, one no VobSub to it, or one of another language than
    ffprobe says, is not extracted. Returns the indices written; a track
    not written is logged as an ffmpeg extraction that fails is, and costs
    that track only."""
    if not cs:
        return set()

    def failed(c: _Sidecar, error: str) -> None:
        log.warning("packager.subs.failed", idx=c.index, codec="dvd_subtitle", error=error[:500])

    if not (shutil.which("mkvmerge") and shutil.which("mkvextract")):
        for c in cs:
            failed(c, "mkvextract is not installed")
        return set()
    try:
        ident = json.loads(run_tool(["mkvmerge", "-J", str(src)], reads=(src,), check=True,
                                    capture_output=True, text=True).stdout)
    except (subprocess.CalledProcessError, ValueError) as e:
        said = f"{getattr(e, 'stdout', '') or ''}{getattr(e, 'stderr', '') or ''}"
        _blame_machine("the VobSub tracks can't be read", e)
        _blame("the VobSub tracks can't be read", said, src)
        for c in cs:
            failed(c, f"mkvmerge -J: {e}")
        return set()
    container = ident.get("container") or {}
    if not container.get("recognized") or container.get("type") not in ("Matroska", "WebM"):
        for c in cs:
            failed(c, "VobSub is extracted from a Matroska source only, "
                      f"not {container.get('type')}")
        return set()
    tracks = {t["id"]: t for t in ident.get("tracks") or [] if isinstance(t.get("id"), int)}
    attempted: list[tuple[_Sidecar, list[Path]]] = []
    specs: list[str] = []
    for c in cs:
        stream = streams[c.index].get("index")
        t = tracks.get(stream) if isinstance(stream, int) else None
        props = (t or {}).get("properties") or {}
        language = ((streams[c.index].get("tags") or {}).get("language") or "").lower()
        if t is None:
            failed(c, f"mkvmerge lists no track {stream}")
            continue
        if props.get("codec_id") != "S_VOBSUB":
            codec = props.get("codec_id") or t.get("codec")
            failed(c, f"track {stream} is {codec} to mkvmerge, no VobSub")
            continue
        if language and props.get("language") and props["language"].lower() != language:
            failed(c, f"track {stream} is {props['language']} to mkvmerge, {language} to ffprobe")
            continue
        idx = subs_dir / c.name
        attempted.append((c, [idx, idx.with_suffix(".sub")]))
        specs.append(f"{stream}:{idx.with_suffix('.sub').name}")
    if not specs:
        return set()
    # Run in the folder, with bare names: mkvextract makes what is missing of
    # an output's path, the whole way down.
    # Exit code 1 is mkvextract's warning: what it wrote is checked below.
    run = run_tool(["mkvextract", str(src), "tracks", *specs], reads=(src,), cwd=str(subs_dir),
                   capture_output=True, text=True)
    # On a full disk it may end 0 with its files cut off, or abort: asked
    # however it ends, and before anything of it is removed.
    _blame_machine("the VobSub tracks can't be taken out", run, subs_dir)
    out: set[int] = set()
    for c, pair in attempted:
        # 1 is a warning; a run that ended otherwise gives no pair.
        if run.returncode in (0, 1) and all(p.is_file() and p.stat().st_size > 0 for p in pair):
            out.add(c.index)
            continue
        failed(c, f"mkvextract exited {run.returncode}: {(run.stdout + run.stderr).strip()[-300:]}")
        for p in pair:
            p.unlink(missing_ok=True)
        _blame("the VobSub tracks can't be taken out", run.stdout + run.stderr, src)
    return out


def _extract_alone(src: Path, subs_dir: Path, c: _Sidecar, codec: str, timeout: float,
                   origin: _Origin) -> bool:
    """Write one sidecar in a run of its own, as every one was once, on
    the package's `origin`. False, logged, when ffmpeg fails or takes
    longer than `timeout` seconds (killed); a storage that fails it is
    waited for (_blame)."""
    target = subs_dir / c.name
    try:
        run_tool(
            ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
             *origin.input_args, "-i", str(src), "-map", f"0:s:{c.index}", *c.options,
             *origin.output_args, *_SUBTITLE_TIMES, str(target)],
            reads=(src,), check=True, stdin=subprocess.DEVNULL, timeout=timeout,
            capture_output=True, text=True, errors="replace",
        )
    except subprocess.CalledProcessError as e:
        said = (e.stderr or "").strip()
        log.warning("packager.subs.failed", idx=c.index, codec=codec, error=str(e),
                    stderr=said[-500:] or None)
        target.unlink(missing_ok=True)
        _blame_machine("a subtitle track can't be extracted", e, target)
        _blame("a subtitle track can't be extracted", said, src)
        return False
    except subprocess.TimeoutExpired:
        log.warning("packager.subs.failed", idx=c.index, codec=codec,
                    error=f"ran over {round(timeout)} s: killed")
        target.unlink(missing_ok=True)
        _blame("a subtitle track can't be extracted", "", src)
        return False
    return True


def _extract_styled(src: Path, subs_dir: Path, c: _Sidecar, timeout: float,
                    origin: _Origin) -> bool:
    """Write a sidecar's styled original in a run of its own, on the
    package's `origin`. False, logged, when ffmpeg fails or takes longer
    than `timeout` seconds (killed): the track keeps its WebVTT copy
    alone."""
    target = subs_dir / str(c.styled)
    try:
        run_tool(
            ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
             *origin.input_args, "-i", str(src), "-map", f"0:s:{c.index}", *c.styled_options,
             *origin.output_args, *_SUBTITLE_TIMES, str(target)],
            reads=(src,), check=True, stdin=subprocess.DEVNULL, timeout=timeout,
            capture_output=True, text=True, errors="replace",
        )
    except subprocess.CalledProcessError as e:
        said = (e.stderr or "").strip()
        log.warning("packager.subs.styled_failed", idx=c.index, error=str(e),
                    stderr=said[-500:] or None)
        target.unlink(missing_ok=True)
        _blame_machine("a subtitle script can't be copied", e, target)
        _blame("a subtitle script can't be copied", said, src)
        return False
    except subprocess.TimeoutExpired:
        log.warning("packager.subs.styled_failed", idx=c.index,
                    error=f"ran over {round(timeout)} s: killed")
        target.unlink(missing_ok=True)
        _blame("a subtitle script can't be copied", "", src)
        return False
    return True


# The text tracks whose hard space is one by their format: an ASS or SSA
# script writes it \h, and ffmpeg's WebVTT reader makes \h of &nbsp;. Its
# WebVTT writer writes the two characters as they are. A \h a WebVTT text has
# itself comes out with a U+2060 after the backslash, which its reader puts
# there, so it is not one of them. In any other track (SRT, mov_text) the two
# characters are the text's own.
_HARD_SPACE_CODECS = frozenset({"ass", "ssa", "webvtt"})
_NO_BREAK_SPACE = "\u00a0"


def _hard_spaces(path: Path, idx: int) -> None:
    """Make every \\h in a WebVTT file ffmpeg wrote a no-break space, U+00A0.
    A file without one is left as ffmpeg wrote it."""
    data = path.read_bytes()
    spaces = data.count(rb"\h")
    if not spaces:
        return
    _write_atomic(path, data.replace(rb"\h", _NO_BREAK_SPACE.encode()))
    log.info("packager.subs.hard_spaces", idx=idx, spaces=spaces)


# A timing line as ffmpeg's WebVTT writer writes one, a time before 0 with a
# minus in it (00:00.-420).
_VTT_TIMING = re.compile(rb"[0-9:.-]+ --> [0-9:.-]+(?: .*)?")


def _join_cue_text(path: Path, idx: int) -> None:
    """Keep every line of a cue's text within its cue, in a WebVTT file
    ffmpeg wrote. Its writer writes a subtitle's text as it is, so a break at
    its start, or two in a row, is an empty line, which ends a WebVTT cue:
    what follows belongs to none, is shown nowhere, and shaka-packager refuses
    the whole file. An empty line that more of the same cue's text follows is
    taken out. Such a file holds cues alone, so a cue's text goes to the next
    timing line: the empty lines before that one stay. A file without an
    empty line within a cue is left as ffmpeg wrote it."""
    lines: list[bytes] = []
    empty: list[bytes] = []      # the empty lines since the last one with anything
    in_cue, joined = False, 0
    # bytes' line ends are WebVTT's: \n, \r\n and \r (a text may hold one).
    for line in path.read_bytes().splitlines(keepends=True):
        text = line.rstrip(b"\r\n")
        if not text:
            empty.append(line)
            continue
        timing = _VTT_TIMING.fullmatch(text) is not None
        if in_cue and not timing:
            joined += len(empty)
        else:
            lines += empty
        in_cue = in_cue or timing
        empty = []
        lines.append(line)
    if not joined:
        return
    _write_atomic(path, b"".join(lines + empty))
    log.info("packager.subs.cue_text_joined", idx=idx, empty_lines=joined)


def _clip_before_zero(path: Path, fmt: str, idx: int) -> None:
    """Keep a sidecar or a styled script ffmpeg wrote (`fmt`: webvtt, pgs,
    ass) free of times before the package's 0, which an event before the
    first video frame has (_SUBTITLE_TIMES): one that ends at 0 or before is
    taken out, one that ends after it starts at 0 and keeps its end. A file
    without such an event is left as ffmpeg wrote it; one that can't be
    read as its format is left as it is, logged."""
    clip = {"webvtt": _clip_webvtt, "pgs": _clip_pgs, STYLED_FORMAT: _clip_ass}[fmt]
    try:
        clipped = clip(path.read_bytes())
    except (OSError, ValueError) as e:
        log.warning("packager.subs.before_zero_failed", idx=idx, format=fmt, error=str(e)[:200])
        return
    if clipped is None:
        return
    data, dropped, from_zero = clipped
    _write_atomic(path, data)
    log.info("packager.subs.before_zero", idx=idx, format=fmt, dropped=dropped,
             from_zero=from_zero)


def _at_zero(time: bytes) -> bool:
    """Whether a WebVTT or ASS time is 0 (00:00.000, 0:00:00.00)."""
    return not time.strip(b"0:.")


def _clip_webvtt(data: bytes) -> tuple[bytes, int, int] | None:
    """A WebVTT file's cues before 0 taken out or kept from 0 (_clip_before_
    zero), and how many of each; None where none is. ffmpeg's writer writes
    a time before 0 with a minus in it (00:00.-420), a cue as a block of its
    own (its identifier, its timing and settings, its text); the settings may
    have a minus of their own (line:-1)."""
    body = data[:-1] if data.endswith(b"\n") else data
    blocks, dropped, from_zero = [], 0, 0
    for block in body.split(b"\n\n"):
        lines = block.split(b"\n")
        k = next((n for n, line in enumerate(lines) if b" --> " in line), None)
        start, _, rest = lines[k].partition(b" --> ") if k is not None else (b"", b"", b"")
        if k is None or b"-" not in start:
            blocks.append(block)
            continue
        end = rest.split(b" ", 1)[0]
        if b"-" in end or _at_zero(end):
            dropped += 1
            continue
        lines[k] = b"00:00.000 --> " + rest
        from_zero += 1
        blocks.append(b"\n".join(lines))
    if not (dropped or from_zero):
        return None
    return b"\n\n".join(blocks) + data[len(body):], dropped, from_zero


def _clip_ass(data: bytes) -> tuple[bytes, int, int] | None:
    """An ASS script's events before 0 taken out or kept from 0, as
    _clip_webvtt; None where none is. ffmpeg's ASS writer writes a time
    before 0 with a minus in it (0:00:00.-42): an event's line is
    `Dialogue: layer,start,end,…`."""
    lines, dropped, from_zero = [], 0, 0
    for line in data.splitlines(keepends=True):
        fields = line.split(b",", 3) if line.startswith(b"Dialogue:") else []
        if len(fields) < 4 or b"-" not in fields[1]:
            lines.append(line)
            continue
        if b"-" in fields[2] or _at_zero(fields[2].strip()):
            dropped += 1
            continue
        lines.append(b",".join([fields[0], b"0:00:00.00", *fields[2:]]))
        from_zero += 1
    if not (dropped or from_zero):
        return None
    return b"".join(lines), dropped, from_zero


# A PGS display set: its segments (PTS, DTS in 90 kHz ticks, as signed 32-bit
# times: ffmpeg's writer writes one before 0 as it wraps; type; payload), from
# its presentation composition (PCS, 0x16) to its end (0x80).
_PGS_PCS, _PGS_END = 0x16, 0x80
# A composition state a decoder can start at: an epoch start, an acquisition
# point (the PCS's eighth byte). A normal one may use objects defined before.
_PGS_STARTS = frozenset({0x80, 0x40})


def _clip_pgs(data: bytes) -> tuple[bytes, int, int] | None:
    """A PGS stream's (.sup) display sets before 0, as _clip_webvtt: each
    shows from its time until the next one's. Where the last before 0 shows
    nothing and the next can be decoded from (_PGS_STARTS), all of them are
    taken out; else those before the last one a decoder can start at, and
    that one and the rest before 0 are at 0, in their order, so that what
    shows at 0 is what showed there. The counts are display sets'; None
    where none is before 0, the stream read no further than its first."""
    sets: list[list[tuple[int, int, int, bytes]]] = []
    current: list[tuple[int, int, int, bytes]] = []
    i = 0
    while i < len(data):
        if data[i:i + 2] != b"PG" or i + 13 > len(data):
            raise ValueError(f"no PGS segment at byte {i}")
        pts, dts, kind, size = struct.unpack_from(">IIBH", data, i + 2)
        if (kind == _PGS_PCS or not current) and _signed(pts) >= 0:
            break  # the first display set at 0 or after it: the rest as it is
        if i + 13 + size > len(data):
            raise ValueError(f"a PGS segment past the end at byte {i}")
        if kind == _PGS_PCS and current:  # a display set without its end
            sets.append(current)
            current = []
        current.append((_signed(pts), _signed(dts), kind, data[i + 13:i + 13 + size]))
        i += 13 + size
        if kind == _PGS_END:
            sets.append(current)
            current = []
    if current:
        sets.append(current)
    rest, dts_moved = _pgs_dts_from_zero(data, i)
    if not sets:
        return (data[:i] + rest, 0, 0) if dts_moved else None

    def state(s: list[tuple[int, int, int, bytes]]) -> int | None:
        return s[0][3][7] if s[0][2] == _PGS_PCS and len(s[0][3]) > 10 else None

    last = sets[-1]
    shows_nothing = last[0][2] == _PGS_PCS and len(last[0][3]) > 10 and last[0][3][10] == 0
    # The next display set's state: its PCS's eighth byte, after the 13 of its
    # segment's header.
    after = data[i + 20] if i + 21 <= len(data) and data[i + 10] == _PGS_PCS else None
    if shows_nothing and (i >= len(data) or after in _PGS_STARTS):
        keep = len(sets)
    else:
        keep = max((k for k, s in enumerate(sets) if state(s) in _PGS_STARTS), default=0)
    kept = b"".join(b"PG" + struct.pack(">IIBH", max(pts, 0), max(min(dts, pts), 0), kind,
                                        len(payload)) + payload
                    for s in sets[keep:] for pts, dts, kind, payload in s)
    return kept + rest, keep, len(sets) - keep


def _pgs_dts_from_zero(data: bytes, i: int) -> tuple[bytes, bool]:
    """The PGS stream from byte `i` on, a display set at 0 or after it, its
    segments' decode times (DTS) before 0 at 0 (at most their PTS): one
    shortly after 0 may decode before it, which ffmpeg's writer wraps; and
    whether any was. Read no further than the first segment that decodes at
    0 or after it."""
    head, j = bytearray(), i
    while j + 13 <= len(data) and data[j:j + 2] == b"PG":
        pts, dts, kind, size = struct.unpack_from(">IIBH", data, j + 2)
        if _signed(dts) >= 0:
            break
        # Its PTS is 0 or after it: its DTS at 0 is at most it.
        head += b"PG" + struct.pack(">IIBH", pts, 0, kind, size) + data[j + 13:j + 13 + size]
        j += 13 + size
    return (bytes(head) + data[j:], True) if j > i else (data[i:], False)


def _signed(ticks: int) -> int:
    """A PGS segment's 32-bit time read as signed."""
    return ticks - (1 << 32) if ticks >= 1 << 31 else ticks


# A VobSub .idx entry: `timestamp: HH:MM:SS:mmm, filepos: <hex>` (the subpicture
# at that byte of the .sub).
_IDX_ENTRY = re.compile(rb"^timestamp: (\d+):(\d\d):(\d\d):(\d{3}), filepos: ([0-9A-Fa-f]+)")
# A subpicture's display commands and the bytes of parameters each has: forced
# start, start, stop, colours, contrast, area, its pixel data's offsets.
_SPU_PARAMETERS = {0x00: 0, 0x01: 0, 0x02: 0, 0x03: 2, 0x04: 2, 0x05: 6, 0x06: 4}


def _shift_vobsub(idx: Path, seconds: float, index: int) -> None:
    """Move a VobSub pair onto the package's origin: every .idx entry's time
    by `seconds` (mkvextract writes the source's own clock: _raw_shift), as
    the other sidecars are; one that then is over at 0 or before (at its
    subpicture's stop, or at the next entry) is taken out, one across 0
    starts at 0 and keeps its end (its subpicture's control times, in the
    .sub, that much earlier: _spu_dates). A pair nothing moves is left as
    mkvextract wrote it; one whose subpicture can't be read loses that
    entry, logged."""
    shift = round(seconds * 1000)
    try:
        lines = idx.read_bytes().splitlines(keepends=True)
        entries = [(n, m) for n, line in enumerate(lines) if (m := _IDX_ENTRY.match(line))]
        times = [((int(m[1]) * 60 + int(m[2])) * 60 + int(m[3])) * 1000 + int(m[4]) + shift
                 for _, m in entries]
        if not shift and min(times, default=0) >= 0:
            return
        sub = bytearray(idx.with_suffix(".sub").read_bytes())
    except OSError as e:
        log.warning("packager.subs.vobsub_shift_failed", idx=index, error=str(e)[:200])
        return
    dropped = from_zero = 0
    for k, ((n, m), ms) in enumerate(zip(entries, times, strict=True)):
        line = lines[n]
        if ms < 0:
            dates = _spu_dates(sub, int(m[5], 16))
            later = times[k + 1] if k + 1 < len(times) else None
            stop = ms + dates[1] if dates is not None and dates[1] is not None else None
            ends = min((t for t in (stop, later) if t is not None), default=None)
            if dates is None or (ends is not None and ends <= 0):
                if dates is None:
                    log.warning("packager.subs.vobsub_entry_dropped", idx=index, ms=ms,
                                error="its subpicture can't be read")
                lines[n] = b""
                dropped += 1
                continue
            ticks = round(-ms * 90 / 1024)  # its control times are 1024/90000 s
            for at in dates[0]:
                date = int.from_bytes(sub[at:at + 2], "big")
                sub[at:at + 2] = max(0, date - ticks).to_bytes(2, "big")
            ms, from_zero = 0, from_zero + 1
        h, rest = divmod(ms, 3_600_000)
        lines[n] = (f"timestamp: {h:02d}:{rest // 60_000:02d}:{rest // 1000 % 60:02d}:"
                    f"{rest % 1000:03d}").encode() + line[m.end(4):]
    _write_atomic(idx, b"".join(lines))
    if from_zero:
        _write_atomic(idx.with_suffix(".sub"), bytes(sub))
    log.info("packager.subs.vobsub_moved", idx=index, ms=shift, dropped=dropped,
             from_zero=from_zero)


def _spu_dates(sub: bytearray, pos: int) -> tuple[list[int], int | None] | None:
    """Where in the .sub the control times of the subpicture at byte `pos`
    are (each control sequence's 2-byte date, in 1024/90000 s after its
    entry's time), and its stop's date in milliseconds (None where it has
    none); None where it can't be read: MPEG-2 packs (an MPEG-1 one, which
    mkvextract doesn't write, is none), private stream 1 packets holding the
    subpicture, its size first, its control sequences where it says."""
    try:
        chunks: list[tuple[int, int]] = []  # (byte in the .sub, length) of its data
        size, got, i = None, 0, pos
        while size is None or got < size:
            if sub[i:i + 4] == b"\x00\x00\x01\xba":
                if sub[i + 4] & 0xC0 != 0x40:
                    return None
                i += 14 + (sub[i + 13] & 7)
                continue
            if sub[i:i + 3] != b"\x00\x00\x01":
                return None
            body, end = i + 6, i + 6 + int.from_bytes(sub[i + 4:i + 6], "big")
            if sub[i + 3] == 0xBD:
                if sub[body] & 0xC0 != 0x80:
                    return None
                start = body + 3 + sub[body + 2] + 1  # past its header and substream id
                if size is None:
                    size = int.from_bytes(sub[start:start + 2], "big")
                chunks.append((start, end - start))
                got += end - start
            i = end
        where = [p for start, length in chunks for p in range(start, start + length)][:size]

        def word(off: int) -> int:
            return (sub[where[off]] << 8) | sub[where[off + 1]]

        dates, stop, off, seen = [], None, word(2), set()
        while off not in seen:
            seen.add(off)
            if where[off + 1] != where[off] + 1:
                return None  # a date across two packets
            dates.append(where[off])
            following, k = word(off + 2), off + 4
            while sub[where[k]] != 0xFF:
                cmd = sub[where[k]]
                if cmd == 0x02:
                    stop = round(word(off) * 1024 / 90)
                if cmd == 0x07:  # its parameters' size follows it
                    k += 1 + word(k + 1)
                elif cmd in _SPU_PARAMETERS:
                    k += 1 + _SPU_PARAMETERS[cmd]
                else:
                    return None
            if following == off:
                break
            off = following
        return dates, stop
    except IndexError:
        return None


# The subtitle files next to a source the packager takes, by extension;
# ffmpeg then reads each by its content. A file is read whole, so one far
# larger than any subtitle file (a video by a wrong name) is refused.
_SUBTITLE_FILE_SUFFIXES = frozenset({".srt", ".vtt", ".ass", ".ssa"})
_SUBTITLE_FILE_MAX_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class _SubtitleFile:
    """A subtitle file next to the source (the item record's subtitleFiles)."""
    path: Path
    language: str  # an ISO 639-2 code, und when the record names none
    label: str     # the catalog's label: the manifest entry's `title`
    forced: bool
    # The catalog's id of the file (the record's `id`), None when it names
    # none: the library v2 handover maps it to the file's rendition.
    asset_id: str | None = None
    # What the run's one look got (_looked_at): the file's bytes, else why
    # none; `gone` where it is not there.
    data: bytes | None = None
    unread: str | None = None
    gone: bool = False
    # The title's original: whether a storage that will not give this file
    # gives that one (_unreadable).
    original: Path | None = field(default=None, compare=False)


# How long after its first look a file the packager may not read, or that
# can't be read for a reason no wait mends, is looked at the second time.
_SECOND_LOOK_SECONDS = 30.0
_pause = time.sleep
# How often a subtitle file that can't be read is looked at while its original
# can be, one wait apart (30 s), before the title fails for it: 10 minutes.
# With the original unreadable too it is the storage, waited for without end.
_ALONE_LOOKS = 20
_alone: dict[Path, int] = {}              # those looks, by the file

# What a look says where a file is not there, where it is no file that can be
# read, where the packager may not read it, and where it can't be read for a
# reason no wait mends: a file system that will not give this file.
_NOT_THERE = frozenset({errno.ENOENT, errno.ENOTDIR})
_NO_FILE = frozenset({errno.EISDIR, errno.ELOOP, errno.ENAMETOOLONG})
_DENIED = frozenset({errno.EACCES, errno.EPERM})
_NO_WAIT_MENDS = frozenset({errno.EINVAL, errno.EILSEQ, errno.EOVERFLOW, errno.EFBIG,
                            errno.EBADMSG, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


def _read_subtitle(f: _SubtitleFile) -> _SubtitleFile:
    size = f.path.stat().st_size
    if size > _SUBTITLE_FILE_MAX_BYTES:
        return replace(f, unread=f"{size} bytes: no subtitle file is that large")
    return replace(f, data=f.path.read_bytes())


def _looked_twice(look: Callable[[], T]) -> T:
    """What `look` gives. One the packager may not read, or that fails for a
    reason no wait mends, is looked at the second time _SECOND_LOOK_SECONDS
    later: what refuses may be changing. What fails then fails."""
    try:
        return look()
    except OSError as e:
        if e.errno not in _DENIED | _NO_WAIT_MENDS:
            raise
    _pause(_SECOND_LOOK_SECONDS)
    return look()


def _looked_at(f: _SubtitleFile, *, again: bool = False) -> _SubtitleFile:
    """A subtitle file with its bytes: a run looks once, and the package and
    the source record are made of what that look read. One that is no file to
    read (a folder, too large) says why (`unread`). One that is not there is
    asked for a second time (`again`), and then is `gone`: the run goes on
    without it and names it. One the packager may not read, or that can't be
    read for a reason no wait mends, asked twice, fails the run. Any other
    answer says nothing about the file: NotReady, and the run waits for it —
    but not for ever for one file the storage gives the original of
    (_unreadable)."""
    if f.data is not None or f.unread is not None:
        return f
    try:
        look = _read_subtitle(f)
    except OSError as e:
        if e.errno in _NO_FILE:
            return replace(f, unread=e.strerror)
        if e.errno not in _NOT_THERE | _DENIED | _NO_WAIT_MENDS:
            raise _one_file(f, e) from e
        if not again:
            if e.errno not in _NOT_THERE:
                _pause(_SECOND_LOOK_SECONDS)     # what refuses may be changing
            return _looked_at(f, again=True)
        if e.errno not in _NOT_THERE:
            raise PackageError(f"a subtitle file can't be read: {e.strerror}: {f.path}",
                               reasons.FILE_UNREADABLE) from e
        missed("a subtitle file is not there", str(e), f.path)
        log.warning("packager.subtitle_file.not_found", path=str(f.path))
        return replace(f, unread=e.strerror, gone=True)
    _alone.pop(f.path, None)
    return look


def _one_file(f: _SubtitleFile, error: OSError, what: str = "a subtitle file",
              beside: str = "the original") -> NotReady:
    """The wait for a file the storage fails on. PackageError once it has been
    looked at _ALONE_LOOKS times while the file beside it (`original`) could
    be read."""
    if _alone.pop(f.path, 0) >= _ALONE_LOOKS:
        raise PackageError(f"{what} can't be read for 10 minutes while {beside} can: "
                           f"{error.strerror}: {f.path}", reasons.FILE_UNREADABLE) from error
    return _unreadable(f, error, what)


def _unreadable(f: _SubtitleFile, error: OSError, what: str) -> NotReady:
    """The wait for a file that can't be read: for as long as it can't, and
    `moment`, so that one that reads in every wait and fails every run fails
    its title in the end. One that can't be read _ALONE_LOOKS times while the
    file beside it can is that file's trouble and no storage's: the wait ends,
    and the run's next look fails the title, which names it."""
    reason = f"{what} can't be read: {error.strerror or type(error).__name__}: {f.path}"

    def still() -> str | None:
        try:
            _read_subtitle(f)
        except OSError as e:
            # Not there, kept from it, or nothing to wait for: the next run's
            # look says what becomes of the title.
            ends = _NOT_THERE | _NO_FILE | _DENIED | _NO_WAIT_MENDS
            if e.errno in ends:
                return None
            if f.original is None or not _reads(f.original):
                _alone.pop(f.path, None)
                return reason
            _alone[f.path] = _alone.get(f.path, 0) + 1
            return reason if _alone[f.path] < _ALONE_LOOKS else None
        _alone.pop(f.path, None)
        return None

    return NotReady(reason, still, moment=True)


def _reads(path: Path) -> bool:
    """Whether the storage gives a byte of the file at `path`."""
    try:
        with open(path, "rb") as f:
            f.read(1)
    except OSError:
        return False
    return True


def _subtitle_files(
    entries: list[Any] | None, source: Path, folders: tuple[Path, ...] = (),
    outside: list[str] | None = None,
) -> list[_SubtitleFile]:
    """The item record's subtitleFiles the packager takes: an absolute
    `path` to a .srt, .vtt, .ass or .ssa file in the source's folder or
    below it — or in one of `folders` (a library v2 run's: the source
    record's, which keeps a copy of each file that came with the
    original); its `language` when that is a code (_language_code), else
    und; its `label`; `forced` only when true. Any other entry is
    ignored, logged; `outside` given gets the file name of each that names
    a file: the package lacks it."""
    roots = [Path(os.path.normpath(f)) for f in (source.parent, *folders)]
    out: list[_SubtitleFile] = []
    for entry in entries or []:
        raw = entry.get("path") if isinstance(entry, dict) else None
        path = Path(os.path.normpath(raw)) if isinstance(raw, str) and raw.strip() else None
        if (path is None or not path.is_absolute()
                or not any(path.is_relative_to(root) for root in roots)
                or path.suffix.lower() not in _SUBTITLE_FILE_SUFFIXES):
            log.warning("packager.subtitle_file.ignored", entry=str(entry)[:300])
            if outside is not None and path is not None:
                outside.append(path.name)
            continue
        label = entry.get("label")
        asset_id = entry.get("id")
        out.append(_SubtitleFile(
            path=path,
            language=_language_code(entry.get("language")) or "und",
            label=label.strip() if isinstance(label, str) else "",
            forced=entry.get("forced") is True,
            asset_id=asset_id if isinstance(asset_id, str) and asset_id else None,
            original=source,
        ))
    return out


def _convert_subtitle_files(
    files: list[_SubtitleFile], subs_dir: Path, tmpdir: Path,
    *,
    first: int,
    visible_indices: set[int] | None = None,
    shift: float = 0.0,
    left_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Convert each subtitle file next to the source to WebVTT at
    subs_dir/N.vtt, N counting on from the source's own subtitle tracks
    (`first` of them), and return their manifest entries: those of an
    embedded WebVTT track, with the catalog's label for `title`, and
    `external`. They are segmented into HLS renditions like the embedded
    ones. A file that is an ASS or SSA script keeps it beside its WebVTT
    copy too, subs_dir/N.ass (_styled_file), and says so in `styled`, as
    a styled stream does. A file that is not there, or is no subtitle file
    (_looked_at; one ffmpeg can't convert, tried twice), is left out, logged,
    and `left_out` given gets the name of one that is there; the package
    goes on without it. What can't be written here fails the run, and a
    storage that fails a conversion is waited for (_blame). Its times
    move by `shift`
    seconds onto the package's origin (_file_shift), the WebVTT copy's and
    the script's alike, and an event then over at 0 or before is taken
    out, one across 0 starts at 0 (_clip_before_zero, _shift_ass); a file
    nothing moves is converted, and its script kept, as it always was."""
    if files:
        subs_dir.mkdir(exist_ok=True)
    out: list[dict[str, Any]] = []
    for k, f in enumerate(files):
        n = first + k
        target = subs_dir / f"{n}.vtt"
        styled = subs_dir / f"{n}.ass"
        f = _looked_at(f)
        if f.gone:
            continue
        for last in (False, True):
            try:
                raw = _convert_subtitle_file(f, target,
                                             tmpdir / f"subtitle-file-{n}{f.path.suffix.lower()}",
                                             shift)
                text = _subtitle_text(raw, f.language)
                if _is_script(text) or _is_webvtt(text):
                    _hard_spaces(target, n)
                _join_cue_text(target, n)
                if _moves(shift):
                    _clip_before_zero(target, "webvtt", n)
                kept = _styled_file(raw, f.language, styled, shift)
                break
            except PackageError as e:
                target.unlink(missing_ok=True)
                styled.unlink(missing_ok=True)
                _blame_machine("a subtitle file can't be converted", e, target)
                _blame("a subtitle file can't be converted", str(e), f.path)
                if last:
                    log.warning("packager.subs.file_failed", idx=n, path=str(f.path),
                                error=str(e)[:300])
        else:
            if left_out is not None:
                left_out.append(f.path.name)
            continue
        log.info("packager.subs.file", idx=n, path=str(f.path), language=f.language,
                 styled=kept or None)
        out.append({
            "id": f"sub{n}",
            "language": f.language,
            "title": f.label,
            "default": False,
            "forced": f.forced,
            "visible": visible_indices is None or n in visible_indices,
            "path": f"subs/{n}.vtt",
            "format": "webvtt",
            "external": True,
            **({"styled": {"path": f"subs/{n}.ass", "format": STYLED_FORMAT}} if kept else {}),
        })
    return out


def _convert_subtitle_file(f: _SubtitleFile, target: Path, utf8: Path,
                           shift: float = 0.0) -> bytes:
    """One subtitle file as WebVTT at target: its text decoded
    (_subtitle_text) and written to `utf8` as UTF-8, then through ffmpeg's
    WebVTT encoder, as the source's own text tracks are, every time moved
    by `shift` seconds (a time then before 0 as it is: _SUBTITLE_TIMES).
    ffmpeg reads SRT, ASS/SSA and WebVTT by their content, and fails on a
    file that is none of them. What ffmpeg reads of an SRT text is what
    _as_ffmpeg_reads makes of it. Returns the file's bytes, as the run's look
    read them (_looked_at). Raises OSError or PackageError."""
    f = _looked_at(f)
    if f.data is None:
        raise PackageError(f.unread or "not read",
                           reasons.FILE_MISSING if f.gone else reasons.FILE_UNREADABLE)
    raw = f.data
    utf8.write_text(_as_ffmpeg_reads(_subtitle_text(raw, f.language)), encoding="utf-8")
    _run_ffmpeg_capturing(f"subtitle file {f.path.name}", [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(utf8), "-map", "0:s:0", "-c:s", "webvtt", "-f", "webvtt",
        *([*_ts_offset(shift), *_SUBTITLE_TIMES] if _moves(shift) else []), str(target),
    ])
    return raw


def _is_script(text: str) -> bool:
    """Whether a subtitle file's text is an ASS or SSA script: past the line
    breaks before it, it begins with [Script Info], as ffmpeg's ASS reader
    tells one by its content (an SRT file under any name is none)."""
    return text.lstrip("\n").startswith("[Script Info]")


def _is_webvtt(text: str) -> bool:
    return text.startswith("WEBVTT")


# An SRT file's timing line.
_SRT_TIMING = re.compile(r"\s*-?\d+:\d+:\d+[,.]\d+\s*-->")


def _as_ffmpeg_reads(text: str) -> str:
    """A subtitle file's text (\\n line ends) as the conversion reads it. A
    script or a WebVTT text is read as it is. In any other, SRT, a line of
    spaces alone that more of the same subtitle's text follows is empty:
    ffmpeg's decoder ends a subtitle's text at such a line, and what follows
    is lost, while its reader leaves an empty one out. A line with a tab ends
    nothing. One that the next subtitle or the file's end follows stays: what
    ffmpeg writes then is what it always wrote."""
    if _is_script(text) or _is_webvtt(text):
        return text
    lines = text.split("\n")
    first = second = ""     # the next two lines with anything on them
    for i in reversed(range(len(lines))):
        line = lines[i]
        if line.strip():
            first, second = line, first
        elif (line and not line.strip(" ") and first and not _SRT_TIMING.match(first)
              # A number before a timing line is the next subtitle's.
              and not (first.strip().isdigit() and _SRT_TIMING.match(second))):
            lines[i] = ""
    return "\n".join(lines)


def _styled_file(raw: bytes, language: str, target: Path, shift: float = 0.0) -> bool:
    """Keep a subtitle file that is an ASS or SSA script at target, as it
    is: one whose text, past the line breaks before it, begins with
    [Script Info], as ffmpeg's ASS reader tells one by its content (an SRT
    file under any name is none). A file in UTF-8, byte order mark and
    all, is kept byte for byte; one in another encoding (UTF-16, a legacy
    code page: _subtitle_text) as its text in UTF-8, which every player
    reads, the same characters and line ends. One whose times `shift`
    moves (_convert_subtitle_files) is kept as its text in UTF-8 with its
    events' times moved (_shift_ass), its byte order mark as it was. False,
    and nothing written, for a file that is no script. Raises OSError."""
    if not _is_script(_subtitle_text(raw, language)):
        return False
    if _moves(shift, 100):
        text = _shift_ass(_subtitle_text(raw, language, keep_line_ends=True), shift)
        data = (codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b"") + text.encode("utf-8")
    else:
        try:
            raw.decode("utf-8")
            data = raw
        except UnicodeDecodeError:
            data = _subtitle_text(raw, language, keep_line_ends=True).encode("utf-8")
    target.write_bytes(data)
    return True


def _moves(seconds: float, per_second: int = 1000) -> bool:
    """Whether `seconds` moves a time at all, to its format's precision
    (WebVTT's milliseconds; per_second=100: ASS's centiseconds)."""
    return round(seconds * per_second) != 0


# An ASS event's time, H:MM:SS.cc (some writers put a colon before the
# hundredths, or three digits).
_ASS_TIME = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})\s*$")
# The fields of an event where its [Events] section names none (ASS's; SSA's
# Marked stands where Layer does).
_ASS_FIELDS = ("layer", "start", "end", "style", "name", "marginl", "marginr", "marginv",
               "effect", "text")


def _shift_ass(text: str, seconds: float) -> str:
    """An ASS or SSA script's events (Dialogue, Comment) moved by `seconds`,
    by the fields its [Events] Format line names: one then over at 0 or
    before taken out, one across 0 starting at 0 (_clip_before_zero's rule);
    every other line as it is. An event whose times can't be read is left as
    it is."""
    shift, out, fields, events = round(seconds * 100), [], list(_ASS_FIELDS), False
    for line in text.splitlines(keepends=True):
        head, colon, body = line.partition(":")
        key = head.strip().lower()
        if line.strip().startswith("["):
            events = line.strip().lower() == "[events]"
        elif events and colon and key == "format":
            fields = [name.strip().lower() for name in body.split(",")]
        elif (events and colon and key in ("dialogue", "comment")
              and {"start", "end"} <= set(fields)):
            # The text, the last field, keeps its commas and its line end.
            parts = body.split(",", len(fields) - 1)
            s, e = fields.index("start"), fields.index("end")
            times = [_ASS_TIME.match(parts[i]) if i < len(parts) else None for i in (s, e)]
            if all(times):
                start, end = (((int(m[1]) * 60 + int(m[2])) * 60 + int(m[3])) * 100
                              + int(m[4].ljust(2, "0")[:2]) + shift for m in times if m)
                if end <= 0:
                    continue
                for i, cs in ((s, max(start, 0)), (e, end)):
                    parts[i] = (f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}."
                                f"{cs % 100:02d}")
                line = head + colon + ",".join(parts)
        out.append(line)
    return "".join(out)


# The legacy code page a subtitle file that isn't UTF-8 is most likely in,
# by its language; Windows-1252 (Western European) for the others.
_LEGACY_ENCODINGS = {
    **dict.fromkeys(("bos", "ces", "cze", "hrv", "hun", "pol", "ron", "rum", "slk", "slo",
                     "slv"), "cp1250"),
    **dict.fromkeys(("bel", "bul", "mac", "mkd", "rus", "srp", "ukr"), "cp1251"),
    **dict.fromkeys(("ell", "gre"), "cp1253"),
    "tur": "cp1254",
    "heb": "cp1255",
    **dict.fromkeys(("ara", "fas", "per", "urd"), "cp1256"),
    **dict.fromkeys(("est", "lav", "lit"), "cp1257"),
    "vie": "cp1258",
    "tha": "cp874",
    "jpn": "cp932",
    "kor": "cp949",
    **dict.fromkeys(("chi", "zho"), "gb18030"),
}

_BOMS = (
    # UTF-32 first: its little-endian mark starts with UTF-16's.
    (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
)


def _subtitle_text(raw: bytes, language: str = "und", *, keep_line_ends: bool = False) -> str:
    """A subtitle file's text, decoded by its byte order mark (UTF-8,
    UTF-16, UTF-32), else as UTF-8, else in the legacy code page of its
    language (_LEGACY_ENCODINGS), else as Windows-1252, else as Latin-1,
    which reads any bytes. Without the mark, with \\n line ends — or the
    file's own, with keep_line_ends."""
    for bom, codec in _BOMS:
        if raw.startswith(bom):
            text = raw.decode(codec, errors="replace")
            break
    else:
        for codec in ("utf-8", _LEGACY_ENCODINGS.get(language, "cp1252"), "cp1252"):
            try:
                text = raw.decode(codec)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("latin-1")
    text = text.lstrip("﻿")
    return text if keep_line_ends else text.replace("\r\n", "\n").replace("\r", "\n")


# Where a package keeps the fonts its original carried: in subs/, beside
# the subtitles that are drawn with them (fonts/<n>.<format> there).
FONTS_DIR = "fonts"
# How long the probe of the original's attachments and the run that takes
# its fonts out may take, in seconds: each reads its header alone, which a
# storage that stalls can hold up for good. One that runs over is killed and
# run once more; where that fails too and the original reads, the package
# goes on without the fonts, and says so (LACKS): its record's essence says
# it lacks them (fonts), and the deletion gate names them.
_FONT_PROBE_TIMEOUT = 120.0
_FONT_DUMP_TIMEOUT = 300.0


def _attachment_name(stream: dict[str, Any]) -> str:
    """An attachment as a done step's details name it: its file name, else
    its stream."""
    name = str((stream.get("tags") or {}).get("filename") or "").strip()
    return " ".join(name.split()) or f"stream{stream['index']}"


def _head_again(what: str, original: Path, index: int, tmpdir: Path | None) -> bytes | None:
    """The first bytes of an attachment that attachment_heads got none of,
    which does not say why: taken out once more (_dump_attachments), into a
    folder below `tmpdir`, by a run that does. b"" where the file does not
    give them, None where not in its time; a failure of the machine's raises
    (_blame_machine), and so does a storage that fails the run (_blame)."""
    with tempfile.TemporaryDirectory(dir=tmpdir) as folder:
        path = Path(folder) / "head"
        result = _dump_attachments(str(original), {index: path})
        if result.returncode != -1:         # -1: over its time
            _blame_machine(what, result, Path(folder))
        if result.returncode != 0:
            _blame(what, result.stderr or "", original)
        if not path.is_file():
            return None if result.returncode == -1 else b""
        with path.open("rb") as f:
            return f.read(rec.HEAD_BYTES)


def _heads_again(what: str, original: Path, streams: list[dict[str, Any]],
                 heads: dict[int, bytes], tmpdir: Path | None = None,
                 ) -> list[tuple[dict[str, Any], bool]]:
    """Read once more (_head_again) the first bytes of each attachment of
    `streams` that needs them to tell its role and that `heads`, what
    attachment_heads got, has none of; they are put into `heads`. Returns
    the attachments still without, each with whether its read ran over its
    time."""
    without = []
    for s in streams:
        tags = s.get("tags") or {}
        if (s["index"] not in heads and s.get("extradata_size") != 0
                and rec.attachment_role(tags.get("mimetype"), tags.get("filename")) == "other"):
            _blame(what, "", original)
            if head := _head_again(what, original, s["index"], tmpdir):
                heads[s["index"]] = head
            else:
                without.append((s, head is None))
    return without


def _font_attachments(original: Path, left_out: list[str] | None = None,
                      tmpdir: Path | None = None) -> list[dict[str, Any]]:
    """The font attachments of the original, as its source record reads
    them: each attachment stream the record logic calls a font
    (libv2_records.attachment_role: a MIME type in any of the words a
    font's carries, a font's file name, or, where neither says so and it
    is no picture, its first bytes, a font's signature, read as
    attachment_heads reads them for the record), in the order of its
    streams. A storage that fails a look is waited for; where a look fails
    twice for the file's sake, in time or not (_FONT_PROBE_TIMEOUT,
    libv2_records.HEAD_TIMEOUT), [] is returned and `left_out` given gets
    "unread": the package then carries none of its fonts, which its
    record's essence says. It gets the name of an attachment whose first
    bytes it needs and can't have, too (_head_again, which a failure of the
    machine's raises out of)."""
    left_out = [] if left_out is None else left_out

    def probe() -> list[dict[str, Any]]:
        out = run_tool(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
             "-select_streams", "t", str(original)],
            reads=(original,), capture_output=True, check=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, timeout=_FONT_PROBE_TIMEOUT,
        )
        return json.loads(out.stdout).get("streams") or []

    what = "the original's attachments can't be read"
    try:
        attachments = [s for s in _by_tool(what, original, probe)
                       if s.get("codec_type") == "attachment" and isinstance(s.get("index"), int)]
        heads = _by_tool(what, original, lambda: rec.attachment_heads(
            str(original), {"streams": attachments})) if attachments else {}
    except _ToolFailed as e:
        if isinstance(e.__cause__, Exception):
            _blame_machine(what, e.__cause__)
        log.warning("packager.fonts.probe_failed", path=str(original), error=e.why)
        left_out.append("unread")
        return []
    left_out += [_attachment_name(s) for s, _ in
                 _heads_again(what, original, attachments, heads, tmpdir)]
    return [s for s in attachments if rec.norm_stream(s, heads.get(s["index"]))["role"] == "font"]


def _extract_fonts(original: Path, subs_dir: Path, tmpdir: Path,
                   left_out: list[str] | None = None) -> list[dict[str, Any]]:
    """Take every font attachment of the original (_font_attachments) into
    the package, its bytes as they are: subs/fonts/<n>.<format>, n from 0
    in the order of the original's streams, format what the bytes are
    (fonts.font_format; bin for bytes that are no font the format knows).
    Returns the manifest's `fonts`: each file's path, its format (None for
    bin), the names a script asks for it by (fonts.font_names) and the
    original's stream it was taken from (sourceStreamIndex).

    A font told by its first bytes alone is taken as any other. One ffmpeg
    run takes them all (_dump_attachments). A font is taken only when
    ffmpeg wrote all of it — as many bytes as ffprobe says the attachment
    holds — and an attachment of no bytes not at all; one not written whole
    is tried once more, and a storage that fails the run is waited for
    (_blame). What is left out is logged, `left_out` given gets its name,
    and the package then lacks a font its original carried, which its
    record's essence says (fonts) and the deletion gate names. The original
    is read, never changed: the fonts a transcoder's encode of it (v0) left
    out are its own."""
    left_out = [] if left_out is None else left_out
    want = []
    for s in _font_attachments(original, left_out, tmpdir):
        if s.get("extradata_size") == 0:
            log.warning("packager.fonts.failed", index=s["index"],
                        error="the attachment holds no bytes")
            left_out.append(_attachment_name(s))
        else:
            want.append(s)
    if not want:
        return []
    dumps = {s["index"]: tmpdir / f"font-{s['index']}" for s in want}
    code = 0

    def got(s: dict[str, Any]) -> int:
        path = dumps[s["index"]]
        return path.stat().st_size if path.is_file() else 0

    def whole(s: dict[str, Any]) -> bool:
        size = s.get("extradata_size")
        return got(s) > 0 and (got(s) == size if isinstance(size, int) else code == 0)

    short = want
    for last in (False, True):
        for s in short:
            dumps[s["index"]].unlink(missing_ok=True)
        result = _dump_attachments(str(original), {s["index"]: dumps[s["index"]] for s in short})
        code = result.returncode
        if code != 0:
            log.warning("packager.fonts.dump_failed" if last else "packager.fonts.dump_retry",
                        code=code, error=(result.stderr or "").strip()[-500:] or None)
        short = [s for s in short if not whole(s)]
        if not short:
            break
        if code != -1:          # -1: over its time (_dump_attachments)
            _blame_machine("the original's fonts can't be taken out", result, tmpdir)
        _blame("the original's fonts can't be taken out", result.stderr or "", original)
    out: list[dict[str, Any]] = []
    for s in want:
        path, size = dumps[s["index"]], s.get("extradata_size")
        if s in short:
            log.warning("packager.fonts.failed", index=s["index"],
                        error=f"{got(s)} bytes written of {size if isinstance(size, int) else '?'}")
            left_out.append(_attachment_name(s))
            continue
        data = path.read_bytes()
        fmt = font_format(data)
        rel = f"{FONTS_DIR}/{len(out)}.{fmt or 'bin'}"
        subs_dir.mkdir(exist_ok=True)       # a source with fonts and no subtitle
        (subs_dir / FONTS_DIR).mkdir(exist_ok=True)
        (subs_dir / rel).write_bytes(data)
        names = font_names(data)
        log.info("packager.fonts.font", index=s["index"], path=f"subs/{rel}", format=fmt,
                 bytes=len(data), names=names[:4] or None)
        out.append({"path": f"subs/{rel}", "format": fmt, "names": names,
                    "sourceStreamIndex": s["index"]})
    return out


def _dump_attachments(source: str, dumps: dict[int, Path]) -> subprocess.CompletedProcess[str]:
    """Write each attachment of the file at `source` (a path, or any input
    ffmpeg opens) of the stream indices `dumps` names to its path there, in
    one ffmpeg run that reads the file's header and little more: ffmpeg
    writes the attachments as it opens the file (-dump_attachment), and its
    output — the first video stream, else the first audio stream, copied
    for no time to the null muxer — ends at that stream's first packet. An
    attachment mapped instead gives no packet, and the run would read the
    whole file for it. A run that takes longer than _FONT_DUMP_TIMEOUT
    seconds is killed: what it wrote by then is what ffmpeg wrote."""
    args = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
    for index, path in dumps.items():
        args += [f"-dump_attachment:{index}", str(path)]
    args += ["-i", source, "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-t", "0",
             "-f", "null", "-"]
    try:
        return run_tool(args, reads=(Path(source),), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                        timeout=_FONT_DUMP_TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args, -1, "", f"ran over {round(_FONT_DUMP_TIMEOUT)} s: killed")


def _generate_trickplay(src: Path, probe: _Probe, out_dir: Path) -> dict[str, Any] | None:
    """Build scrub-preview sprite sheets + WebVTT for the source.

    Strategy: one ffmpeg invocation samples the source at
    fps=1/INTERVAL, scales each frame, and tiles GRID_COLS x GRID_ROWS
    of them per output JPG. That gives ffmpeg the freedom to do
    everything in a single decode pass — much faster than
    image-per-frame extraction. After ffmpeg writes the sprites we
    walk the disk to learn how many frames actually came out (the
    last sprite is usually partial) and emit a VTT mapping each
    timestamp range to its sprite + xywh fragment.

    Returns the manifest's trickplay block, or None when the source
    is too short to produce even one thumbnail (skip the section
    rather than write an empty VTT)."""
    if probe.duration_ms < TRICKPLAY_INTERVAL_SEC * 1000:
        log.info("packager.trickplay.skip_short", duration_ms=probe.duration_ms)
        return None

    out_dir.mkdir(exist_ok=True)
    sprite_template = out_dir / "sprite-%04d.jpg"
    # ffmpeg filter: sample 1 frame per interval, scale to fit a 320x180
    # box (preserving aspect ratio), pad to exact 320x180, then tile
    # 10x10 frames per output JPG.
    vf = (
        f"fps=1/{TRICKPLAY_INTERVAL_SEC},"
        f"scale={TRICKPLAY_THUMB_WIDTH}:{TRICKPLAY_THUMB_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={TRICKPLAY_THUMB_WIDTH}:{TRICKPLAY_THUMB_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
        f"tile={TRICKPLAY_GRID_COLS}x{TRICKPLAY_GRID_ROWS}"
    )
    args = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
        # -skip_frame nokey makes the HEVC decoder discard non-keyframe
        # samples instead of fully decoding them. We only need 1 frame
        # every 10 s and HEVC GOPs are typically <= 10 s long, so
        # keyframe-only decode is effectively free. Without this the
        # decoder was burning ~10 min per movie decoding everything just
        # to throw 99% away. -an / -sn drop audio + subtitles entirely.
        "-skip_frame", "nokey",
        "-an", "-sn",
        "-i", str(src),
        "-vf", vf,
        # qscale ~5 is a sweet spot for thumbnail JPGs: indistinguishable
        # from higher quality at 320 px but ~50 KB per cell.
        "-qscale:v", "5",
        # ffmpeg's numbered-output writer defaults to start at 1 (so
        # we'd get sprite-0001.jpg first). Forcing 0 keeps the file
        # names aligned with the cue indices the VTT generates below,
        # which use 0-based math (sprite_idx = i // cells_per_sprite).
        "-start_number", "0",
        str(sprite_template),
    ]
    t0 = time.monotonic()
    try:
        run_tool(args, reads=(src,), check=True, stdin=subprocess.DEVNULL, capture_output=True,
                 text=True, errors="replace")
    except subprocess.CalledProcessError as e:
        _blame_machine("the scrub pictures can't be made", e, out_dir)
        _blame_storage("the scrub pictures can't be made", e, src)
        log.warning("packager.trickplay.failed", error=str(e),
                    stderr=(e.stderr or "").strip()[-500:] or None)
        # Trickplay is a nice-to-have, not a blocker. Drop the section
        # and continue rather than failing the whole package.
        return None
    elapsed = round(time.monotonic() - t0, 1)

    sprites = sorted(out_dir.glob("sprite-*.jpg"))
    if not sprites:
        _blame_storage("the scrub pictures are not there", "", src)
        log.warning("packager.trickplay.no_output")
        return None

    # Total thumbnails actually produced. The last sprite may be a
    # partial tile, so we count by inspecting its dimensions instead
    # of assuming the full grid is filled.
    cells_per_sprite = TRICKPLAY_GRID_COLS * TRICKPLAY_GRID_ROWS
    # Conservatively assume every sprite is full except the last;
    # cap by total expected thumbs from the source duration.
    expected_thumbs = probe.duration_ms // (TRICKPLAY_INTERVAL_SEC * 1000)
    total_thumbs = min(expected_thumbs, len(sprites) * cells_per_sprite)

    # Write the WebVTT cue file. Each cue spans INTERVAL_SEC and points
    # at one cell of one sprite via the WebVTT xywh fragment.
    vtt_lines = ["WEBVTT", ""]
    for i in range(total_thumbs):
        sprite_idx = i // cells_per_sprite
        cell = i % cells_per_sprite
        row = cell // TRICKPLAY_GRID_COLS
        col = cell % TRICKPLAY_GRID_COLS
        x = col * TRICKPLAY_THUMB_WIDTH
        y = row * TRICKPLAY_THUMB_HEIGHT
        start_ms = i * TRICKPLAY_INTERVAL_SEC * 1000
        end_ms = min((i + 1) * TRICKPLAY_INTERVAL_SEC * 1000, probe.duration_ms)
        vtt_lines.append(f"{_ms_to_vtt(start_ms)} --> {_ms_to_vtt(end_ms)}")
        vtt_lines.append(
            f"sprite-{sprite_idx:04d}.jpg"
            f"#xywh={x},{y},{TRICKPLAY_THUMB_WIDTH},{TRICKPLAY_THUMB_HEIGHT}"
        )
        vtt_lines.append("")
    vtt_path = out_dir / "thumbnails.vtt"
    _write_atomic(vtt_path, ("\n".join(vtt_lines)).encode())

    log.info(
        "packager.trickplay.done",
        elapsed_s=elapsed,
        sprites=len(sprites),
        thumbs=total_thumbs,
    )
    return {
        "vttPath": "trickplay/thumbnails.vtt",
        "spritePattern": "trickplay/sprite-%04d.jpg",
        "intervalSec": TRICKPLAY_INTERVAL_SEC,
        "thumbWidth": TRICKPLAY_THUMB_WIDTH,
        "thumbHeight": TRICKPLAY_THUMB_HEIGHT,
        "gridCols": TRICKPLAY_GRID_COLS,
        "gridRows": TRICKPLAY_GRID_ROWS,
    }


def _ms_to_vtt(ms: int) -> str:
    """Format milliseconds as a WebVTT cue timestamp HH:MM:SS.mmm."""
    s, mmm = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{mmm:03d}"


def _descriptor_value(value: str) -> str:
    """shaka-packager uses ',' and '=' as stream-descriptor field
    separators with no escape mechanism."""
    return value.replace(",", ";").replace("=", "-")


_LANG_TAG = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})*$")

# shaka writes every WebVTT segment with X-TIMESTAMP-MAP=LOCAL:00:00:00.000,
# MPEGTS:<--transport_stream_timestamp_offset_ms x 90>: by default 9000, the
# 100 ms it shifts MPEG-TS output by to keep timestamps positive. Our media
# are fMP4, which it doesn't shift, so the map put every cue 100 ms after its
# frame in players that honour it (hls.js). With 0 shaka writes no map, which
# HLS (RFC 8216 3.5) reads as cue time 0 = media time 0: the sidecar's cue
# times are the media's, as both come from the same input timeline.
_TEXT_TIMING = ["--transport_stream_timestamp_offset_ms", "0"]

# Keep this off. On the transcoder's contract timeline a video can be
# presented later than its first decode, which lands at the remux's 0: a
# reorder delay (83 ms at 23.976 fps for a two-frame delay), a composition
# offset, an open-GOP cut at a CRA. ffmpeg's remux then writes an empty edit of
# that delay and an edit from media_time = that delay. Where the empty edit
# converts back exactly (whatever the container: Matroska, MP4 or a transport
# stream), shaka-packager adds the two, finds 0, takes it for "an EditList is
# probably missing" (its warning) and, with this flag at its default (true),
# moves the video that much earlier: the picture played that much before the
# sound. Off, shaka keeps the edit list's timing, and every rendition is where
# the remux put it. Packaged as is, the origin puts the first frame at 0 and
# the remux has no empty edit; the flag makes no difference there.
# With the flag off shaka also no longer "repairs" an MP4 that really lacks
# its edit list (a composition offset and no edit): its package then plays as
# the file itself plays, on both paths. A repair of such files belongs in the
# probe or origin step, for both paths, not in this flag: don't turn it on to
# silence the warning. Every run takes it (the text runs read no MP4: no effect).
_COMPOSITION_OFFSET = ["--mp4_reset_initial_composition_offset_to_zero=false"]


def _shaka_command(
    descriptors: list[str], segment_seconds: int, master: str,
) -> list[str]:
    return [
        "packager", *descriptors,
        "--segment_duration", str(segment_seconds),
        "--hls_master_playlist_output", master,
        "--hls_playlist_type", "VOD",
        *_COMPOSITION_OFFSET,
    ]


# shaka-packager's words for a track whose first sample is presented before 0
# and later than it is decoded (_hidden_start).
_REFUSED_START = "Unsupported negative pts"


def _run_shaka(cmd: list[str], cwd: Path, label: str) -> None:
    log.info("packager.shaka.start", label=label, cmd=cmd, cwd=str(cwd))
    t0 = time.monotonic()
    result = run_tool(cmd, cwd=str(cwd), capture_output=True, text=True,
                      stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        said = (f"shaka-packager ({label}) exited {result.returncode}: "
                f"{result.stderr.strip()[-500:]}")
        if _REFUSED_START in result.stderr:
            said = ("the picture begins before the film's start in a way that can't be "
                    f"packaged: check or replace the original ({said})")
        inputs = [cwd / d.split(",", 1)[0][3:] for d in cmd if d.startswith("in=")]
        failed = PackageError(said, _exit_code(inputs))
        failed.cmd, failed.returncode = cmd, result.returncode       # _blame_machine
        raise failed
    log.info("packager.shaka.done", label=label, elapsed_s=round(time.monotonic() - t0, 1))


def _frame_rate(stream: dict[str, Any]) -> tuple[str, float | None]:
    """ffprobe's fraction string and its value ('24000/1001', 23.976)."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        rate = stream.get(key) or ""
        num, _, den = rate.partition("/")
        try:
            value = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if value > 0:
            return rate, value
    return "", None


def _video_range(stream: dict[str, Any]) -> str:
    transfer = (stream.get("color_transfer") or "").lower()
    return {"smpte2084": "PQ", "arib-std-b67": "HLG"}.get(transfer, "SDR")


def _carries_hdr10(stream: dict[str, Any]) -> bool:
    """Whether a rung's init segment takes HDR10 static metadata: an HEVC
    stream in PQ. Not an SDR one (a tone-mapped rung), not an HLG one."""
    return stream.get("codec_name") == "hevc" and _video_range(stream) == "PQ"


def _hdr10_metadata(inputs: PackageInputs, probe: _Probe, original: Path,
                    videos: list[_StagedVideo]) -> hdr10.StaticMetadata | None:
    """The HDR10 static metadata the PQ rungs' init segments get (hdr10.py):
    the original's (`original`, the item's source), from its stream side
    data, else its first frames', whatever a rung's own bitstream carries —
    an encoded rung's, a copy the transcoder remuxed. v0 that is the
    original is read as probed. None when no rung is HEVC in PQ, or the
    original has none.

    A look that fails is not "none": a storage that fails it is waited for,
    and a file that fails it twice fails the run (_by_tool). v0's own stands
    in only where the original isn't there, or holds no video; where it then
    lacks one of the two kinds, or both, what the original had of it isn't
    known (partial, with nothing to write where it lacks both)."""
    if not any(_carries_hdr10(v.probe.video) for v in videos):
        return None
    what = "the original's HDR10 metadata can't be read"
    own = original == inputs.primary.path
    if not own and _is_there(what, original):
        source = _by_tool(what, original, lambda: _ffprobe(original))
        if source.video:
            return _by_tool(what, original, lambda: hdr10.of_original(
                original, source.video, source.video_index))
    path = inputs.primary.path
    found = _by_tool(what, path, lambda: hdr10.of_original(path, probe.video, probe.video_index))
    if not own and (found is None or found.mastering is None or found.light_level is None):
        return replace(found or hdr10.StaticMetadata(found_in="frames"), partial=True)
    return found


def _is_there(what: str, path: Path) -> bool:
    """Whether a file is there; a storage that can't say is waited for."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        _blame(what, e.strerror or "", path)
        raise
    return True


# What a rendition may lack of its source: the last frames and samples, which
# end within a second of each other in a healthy file, and on a long one the
# drift of its clocks.
_SHORT_SECONDS = 1.0
_SHORT_SHARE = 0.0002
_MPEG_CONTAINERS = ("mpegts", "mpeg")
# The longest gap ffmpeg leaves in the times of an MPEG stream: past it, it
# takes them for a new clock and closes the gap (-dts_delta_threshold).
_CLOSED_SECONDS = 10.0
# A fall this long in an MPEG stream's decode times is a new clock, short as it
# may be: what a joint or a rough clock shifts stays under it.
_FALLEN_SECONDS = 1.0
# How far apart picture and sound of one moment may lie in such a stream.
_BESIDE_SECONDS = 2.0
# How long one read of an original for what comes after a rendition may take.
_DECODE_SECONDS = 3600


def _may_lack(seconds: float) -> float:
    return max(_SHORT_SECONDS, _SHORT_SHARE * seconds)


def _zero_of(timeline: str, ts_offset: float, probe: _Probe) -> float:
    """The time of an input that its package has at 0 (_origin): what is
    before it is not in the package."""
    if timeline == "normalize":
        return _start_time(probe.video) or 0.0
    return -ts_offset if timeline == "offset" else 0.0


def _own_seconds(stream: dict[str, Any]) -> float | None:
    """How long a stream says it lasts itself: its duration, else its
    DURATION tag (Matroska); None where neither says."""
    own = _seconds(stream.get("duration"))
    if own is not None:
        return own
    tagged = [s for k, v in (stream.get("tags") or {}).items()
              if k.upper().startswith("DURATION") and (s := _seconds(v)) is not None]
    return max(tagged) if tagged else None


def _said_seconds(probe: _Probe, stream: dict[str, Any]) -> float | None:
    """How long a stream is said to last: what it says itself, else the
    file's length; None where nothing says."""
    own = _own_seconds(stream)
    return own if own is not None else probe.duration_ms / 1000 or None


# What a container's reader says of a file that lacks bytes, or holds others
# than its own.
_DAMAGE_WORDS = ("file ended prematurely", "partial file",
                 "invalid as first byte of an ebml number")


def _says_damaged(stderr: object) -> str:
    """Which of the reader's words for a damaged file are among what a tool
    said; "" for none. Lines that repeat what a file says of itself don't
    count."""
    said = [line.lower() for line in str(stderr or "").splitlines()
            if not line.startswith((" ", "\t"))]
    return next((words for words in _DAMAGE_WORDS if any(words in line for line in said)), "")


def _source_packets(
    path: Path, zero: float, of: Callable[[Iterable[str], float], T],
) -> T:
    """What `of` makes of ffprobe's listing of a file's packets, from `zero`
    on: what no header tells. A long film has millions of packets: they are
    read from a file, never held at once. A read that runs out of its time is
    not made again (_in_time)."""
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as listing:
        def read() -> None:
            listing.seek(0)
            listing.truncate()
            done = run_tool(
                ["ffprobe", "-v", "error", "-show_entries",
                 "packet=stream_index,pts_time,dts_time,duration_time,flags,codec_type", "-of",
                 "compact=p=0", str(path)], reads=(path,), stdout=listing,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                check=True, stdin=subprocess.DEVNULL, timeout=3600)
            if why := _says_damaged(done.stderr):
                listing.seek(0, os.SEEK_END)
                listing.write(f"damaged={why}\n")

        _by_tool("the source's packets can't be read", path,
                 _in_time("the source's packets can't be listed", path, read))
        listing.seek(0)
        return of(listing, zero)


@dataclass
class _Listed:
    """A file's packets: where each stream ends, in seconds of its package
    (_reach), and, in the file's own times, where each starts and ends and
    between which all of them lie."""
    reach: dict[int, float] = field(default_factory=dict)
    starts: dict[int, float] = field(default_factory=dict)
    ends: dict[int, float] = field(default_factory=dict)    # where its latest packet ends
    first: float = 0.0      # the earliest packet that is shown, where before 0
    end: float = 0.0        # where the last packet of all ends
    damaged: str = ""       # what the reader said of a file that is not whole


# Containers that say how long a stream lasts. An MPEG stream's lengths are
# guessed from the packets that are there, and an ASF's are the file's.
_STATING = ("matroska", "mov", "avi")


def _stated_end(probe: _Probe, stream: dict[str, Any]) -> float | None:
    """Where the source says a stream ends, on the source's own times: what a
    Matroska file's DURATION tag says, else the stream's start and duration.
    A tag with a language (DURATION-eng) is often another file's, copied
    along: it counts only where there is no other, and nothing ends after its
    file does. None where the source says nothing of the stream."""
    if probe.container.split(",", 1)[0] not in _STATING:
        return None
    tags = {k.upper(): v for k, v in (stream.get("tags") or {}).items()}
    end = _seconds(tags.get("DURATION"))
    if end is None:
        if (own := _seconds(stream.get("duration"))) is not None:
            end = (_start_time(stream) or 0.0) + own
        else:
            end = _own_seconds(stream)
    whole = probe.duration_ms / 1000
    return min(end, whole) if end is not None and whole > 0 else end


def _says_all_is_there(path: Path) -> bool:
    """Whether a Matroska file says how long it is and is that long
    (cutoff.whole_segment): NotReady where the storage fails the look."""
    try:
        return cutoff.whole_segment(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        _blame("the source can't be read", e.strerror or "", path)
        raise


def _stops_short(
    probe: _Probe, stream: dict[str, Any], kind: str, listed: _Listed, of: str, path: Path,
) -> str | None:
    """Why the stream of a file is not all there by the file's own word: its
    packets end before the end it states, or, where the reader says the file is
    damaged and it states none, before the file does. None where neither is
    so: a stream that states a shorter length, or one that states none of a
    file that is whole, ends where its packets do. `of` names the file at
    `path`.

    A Matroska file that says how long it is, holds all of that and is read
    without complaint is believed over its tags: a tool that cuts a film may
    copy the DURATION tags of the whole one along."""
    index = stream.get("index")
    end = listed.ends.get(index)
    if end is None:
        return None
    named = f"{of}'s {kind} stream {index}"
    if kind == "sound":
        named += f" ({_heard(_track_language(stream))})"
    stated = _stated_end(probe, stream)
    if stated is not None:
        if end >= stated - _may_lack(stated):
            return None
        if not listed.damaged and _says_all_is_there(path):
            return None
        return f"{named} states {stated:.1f} s and ends at {end:.1f} s"
    whole = probe.duration_ms / 1000
    if listed.damaged and whole > 0 and end < whole - _may_lack(whole):
        return (f"{named} ends at {end:.1f} s of {whole:.1f} s and the file is damaged "
                f"({listed.damaged})")
    return None


def _listed(lines: Iterable[str], zero: float, *, recording: bool) -> _Listed:
    out = _Listed()
    out.reach = _reach(lines, zero, recording=recording, listed=out)
    return out


def _as_packaged(
    videos: list[_StagedVideo], audio: list[dict[str, Any]], ts_offset: float,
) -> list[tuple[str, _Probe, dict[str, Any], Path, float]]:
    """Each rendition with the stream it is made of, for _check_lengths: a
    video rung's of its own file, an audio rendition's of the primary's."""
    primary = videos[0]
    zero = _zero_of(primary.rung.timeline, ts_offset, primary.probe)
    return [
        *((v.rung.id, v.probe, v.probe.video, v.rung.path,
           _zero_of(v.rung.timeline, ts_offset, v.probe)) for v in videos),
        *((m["id"], primary.probe, primary.probe.audio[m["idx"]], primary.rung.path, zero)
          for m in audio),
    ]


def _check_lengths(
    hls_dir: Path, renditions: list[tuple[str, _Probe, dict[str, Any], Path, float]],
    original: Path, remedy: str,
) -> None:
    """A package is not done with less than its source holds, whatever the
    tools said: a read that stops early can end a run well. `renditions`:
    each one's dir, the probe of its file, its stream there, the file, and
    the file's time the package has at 0 (_zero_of). A playlist as long as
    its stream is said to be needs no look. One that is shorter is held
    against the file's packets: the file has to be as long as it says, and
    the rendition has to end where its stream's packets do (_reach, as
    _check_against_original has it) and be as long as they are apart. Else
    PackageError, with `remedy` for a rendition of a file other than the
    `original`, or NotReady where the storage fails the file."""
    looked: dict[tuple[Path, float], _Listed] = {}
    for name, probe, stream, path, zero in renditions:
        playlist = hls_dir / name / "playlist.m3u8"
        got = hls.playlist_stats(playlist).duration
        said = _said_seconds(probe, stream)
        if said is None:
            continue
        expected = said - max(0.0, zero - (_seconds(stream.get("start_time")) or 0.0))
        if got >= expected - _may_lack(said):
            continue
        mend = remedy if path != original else (
            "check or replace the original, then "
            + (remedy if remedy == PACKAGE_EXTRA else "package it again"))
        recording = probe.container in _MPEG_CONTAINERS
        if (path, zero) not in looked:
            try:
                looked[path, zero] = _source_packets(
                    path, zero, partial(_listed, recording=recording))
            except _ToolFailed as e:
                raise PackageError(f"{e}: {mend}", e.reason_code) from e
        listed = looked[path, zero]
        whole = probe.duration_ms / 1000
        # An MPEG stream's length counts from its first time, which a
        # recording has hours on; a header's counts from 0, or from a packet
        # before it (a Matroska copy of what an edit list hid).
        counted = (probe.start_time or 0.0) if recording else listed.first
        index = stream["index"]
        reach = listed.reach.get(index, 0.0)
        # A stream that starts late is shorter than where it ends.
        length = reach - max(0.0, listed.starts.get(index, zero) - zero)
        log.info("packager.lengths.looked", rendition=name, seconds=round(got, 3),
                 said=round(expected, 3), reaches=round(reach, 3),
                 ends=round(listed.end - counted, 3), of=round(whole, 3))
        # Each stream by itself: a held picture, stored early, makes the file
        # look whole while another stream has lost its end.
        kind = "sound" if stream is not probe.video else "picture"
        holder = "the original" if path == original else "its file"
        if (why := _stops_short(probe, stream, kind, listed, holder, path)) is not None:
            _blame("the package is shorter than its source", "", path)
            raise PackageError(f"the package is shorter than its source: {name} holds "
                               f"{got:.1f} s of {expected:.1f} s ({why}): {mend}",
                               reasons.NOT_WHOLE)
        if listed.end - counted >= whole - _may_lack(whole):
            expected = reach
            if (got >= length - _may_lack(length)
                    and (got >= reach - _may_lack(reach)
                         or _packaged_reach(playlist, got) >= reach - _may_lack(reach))):
                continue
        _blame("the package is shorter than its source", "", path)
        raise PackageError(f"the package is shorter than its source: {name} holds {got:.1f} s "
                           f"of {expected:.1f} s: {mend}", reasons.NOT_WHOLE)


def _check_not_longer(playlist: Path, probe: _Probe, zero: float) -> None:
    """A copy whose times were written again (_squeeze) is not done where it
    is longer than its source: a filter that counts them otherwise than meant
    stretches it, every tool ends well, and _check_lengths sees only a package
    that is short. A length of 0 says nothing. PackageError."""
    said = _own_seconds(probe.video) or probe.duration_ms / 1000
    if not said:
        return
    expected = said - max(0.0, zero - (_seconds(probe.video.get("start_time")) or 0.0))
    got = hls.playlist_stats(playlist).duration
    if got > expected + _may_lack(said):
        raise PackageError(
            f"the package is longer than its source: {playlist.parent.name} holds {got:.1f} s, "
            f"the file states {expected:.1f} s: check or replace the original, or convert it",
            reasons.NOT_WHOLE)


def _check_whole(original: Path, files: list[Path], remedy: str) -> None:
    """No package is done of a file that ends before its container says it
    does, however long its streams seem (cutoff.py): PackageError, or
    NotReady where the storage fails it. A file that is not there can't be
    held to anything."""
    for path in dict.fromkeys([original, *files]):
        try:
            lacks = cutoff.missing_bytes(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            _blame("the source can't be read", e.strerror or "", path)
            raise
        if not lacks:
            continue
        of, mend = ((f"a file made of the original ({path.name})", remedy)
                    if path != original else ("the original", (
                        "check or replace the original, then "
                        + (remedy if remedy == PACKAGE_EXTRA else "package it again"))))
        _blame("the source is cut off", "", path)
        raise PackageError(f"the source is cut off: {of} ends {lacks} bytes before its "
                           f"container says it does: {mend}", reasons.FILE_UNREADABLE)


def _reach(
    lines: Iterable[str], zero: float, *, recording: bool = False, handed_over: bool = False,
    listed: _Listed | None = None,
) -> dict[int, float]:
    """Where each stream of a file ends, in seconds of its package, by stream
    index, of ffprobe's listing: the start of its latest packet, counted from
    `zero`. A hole before it counts, as a rendition keeps it.

    A `recording` (MPEG) is read in the order of the file, in parts. A new one
    begins where a stream's decode time falls back by more than
    _FALLEN_SECONDS (the clock starts over, as in recordings joined to one
    file, and all of each part is encoded) or jumps on by more than
    _CLOSED_SECONDS (ffmpeg closes that gap). The first counts from `zero`,
    every other by its own length.

    Where the clock was moved on before a picture was coded, the last picture
    decoded in the old clock is shown in the new one: by its time it would
    make the old part as long as the jump. Where what is held to the file was
    `handed_over` (made of it by the transcoder), that time doesn't count if a
    sound's clock jumps on by as much at the same place. With no sound that
    says so, the jump may be a hole in the picture, and it counts. That goes
    for a stream copy as well: one that closes the jump still shows that one
    picture as late as the file does, and held to that time a whole copy would
    be taken to lack the jump. A file packaged as it is shows the picture
    there, and is held to it.

    A stream counts from its first key packet; a packet marked to be discarded
    or as corrupt doesn't count. `listed` is told where each stream starts and
    ends, between which times the file's packets lie, and what the listing says
    of a damaged file (_source_packets)."""
    parts: dict[int, list[list[float]]] = {}    # [earliest start, latest, latest of one clock]
    clock: dict[int, float] = {}                # the decode time before
    keyed: set[int] = set()
    heard: list[tuple[float, float]] = []       # where a sound's clock jumped on, by how much
    ahead: list[tuple[list[float], float, float]] = []  # a part, such a picture's two times apart
    for line in lines:
        said = dict(part.split("=", 1) for part in line.strip().split("|") if "=" in part)
        if listed is not None and "damaged" in said:
            listed.damaged = said["damaged"]
        start, decoded = _seconds(said.get("pts_time")), _seconds(said.get("dts_time"))
        if start is None:                       # AVI gives many packets no pts
            start = decoded
        if start is None or not said.get("stream_index", "").isdigit():
            continue
        index, flags = int(said["stream_index"]), said.get("flags", "K")
        if listed is not None:
            ends = start + (_seconds(said.get("duration_time")) or 0.0)
            listed.end = max(listed.end, ends)
            listed.ends[index] = max(listed.ends.get(index, ends), ends)
            if "D" not in flags:
                listed.first = min(listed.first, start)
        if "K" in flags:
            keyed.add(index)
        if index not in keyed or "D" in flags or "C" in flags:
            continue                            # a decode need not keep it
        spans = parts.setdefault(index, [])
        new, at = not spans, start
        if recording:
            # Decode times only rise in one clock; a picture's own do not.
            at = start if decoded is None else decoded
            step = 0.0 if new else at - clock[index]
            new = new or not -_FALLEN_SECONDS <= step <= _CLOSED_SECONDS
            if step > _CLOSED_SECONDS and said.get("codec_type") == "audio":
                heard.append((clock[index], step))
            clock[index] = at
        if new:
            spans.append([start, start, start])
        span = spans[-1]
        span[0], span[1] = min(span[0], start), max(span[1], start)
        if handed_over and recording and start - at > _CLOSED_SECONDS:
            ahead.append((span, at, start - at))
        else:
            span[2] = max(span[2], start)

    for span, at, jump in ahead:
        if any(abs(step - jump) <= _FALLEN_SECONDS and abs(before - at) <= _BESIDE_SECONDS
               for before, step in heard):
            span[1] = span[2]

    def length(spans: list[list[float]]) -> float:
        (first, last, _), *later = spans
        # What leads the first part is no gap ffmpeg closes.
        led = last - zero if last > zero else last - first if recording else 0.0
        return led + sum(b - a for a, b, _ in later)

    if listed is not None:
        listed.starts = {index: spans[0][0] for index, spans in parts.items()}
    return {index: length(spans) for index, spans in parts.items()}


def _packaged_reach(playlist: Path, seconds: float) -> float:
    """The time of the latest packet of a package's rendition, read off its
    init section and last segments, joined; `seconds` where none is listed.
    A rendition that starts late ends later than its playlist adds up to.
    Not through the playlist: a seek in one fails in some ffmpeg versions."""
    def read() -> float:
        init, *segments = hls.playlist_uris(playlist.read_text())
        parts = [playlist.parent / name for name in (init, *segments[-5:])]
        if not all(part.is_file() for part in parts):
            return seconds              # such a package is not swapped in
        listed = run_tool(
            ["ffprobe", "-v", "error", "-show_entries", "packet=pts_time,dts_time",
             "-of", "compact=p=0", "concat:" + "|".join(map(str, parts))],
            reads=(playlist,), capture_output=True,
            text=True, errors="replace", check=True, stdin=subprocess.DEVNULL, timeout=3600)
        times = [t for line in listed.stdout.splitlines() for part in line.split("|")
                 if (t := _seconds(part.partition("=")[2])) is not None]
        return max(times, default=seconds)

    what = "the package's own rendition can't be read"
    return _by_tool(what, playlist, _in_time(what, playlist, read))


def _retime(playlist: Path, ticked: bool = False) -> bool:
    """fragments.retime of a video rendition's playlist; a storage that fails
    its segments is waited for. A `ticked` rendition has pictures that last a
    tick (_squeeze): no picture's length is taken from them."""
    try:
        return fragments.retime(playlist, ticks=0.001 if ticked else 0.0)
    except OSError as e:
        _blame("the package's own rendition can't be read", e.strerror or "", playlist)
        raise


def _decodes_from(
    original: Path, index: int, kind: str, seconds: float, *, recording: bool,
) -> bool:
    """Whether ffmpeg gets a picture (`kind` "v") or sound ("a") out of
    stream `index` of the original at `seconds` or after, decoding to its end
    until it has one; no error rate of what it can't decode fails the read.
    A `recording` is decoded from its start, as the transcoder reads it: a
    seek in it may land in another clock."""
    seek = ["-ss", f"{max(0.0, seconds):.3f}"]
    read = run_tool(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-max_error_rate", "1",
         *([] if recording else seek), "-i", str(original), *(seek if recording else []),
         "-map", f"0:{index}", f"-frames:{kind}", "1", "-f", "framecrc", "-"],
        reads=(original,), capture_output=True, text=True, errors="replace", check=True,
        stdin=subprocess.DEVNULL, timeout=_DECODE_SECONDS)
    return any(line and not line.startswith("#") for line in read.stdout.splitlines())


def _heard(language: str) -> str:
    """A sound track's language as a message names it."""
    name = _language_name(language)
    return "untagged" if name == "Unknown" else name


def _named_seconds(source: object) -> float | None:
    """The length renditions.json's `source` block gives the original
    (durationMs), in seconds; None where it gives none that can be one."""
    ms = source.get("durationMs") if isinstance(source, dict) else None
    if isinstance(ms, bool) or not isinstance(ms, int | float) or not 0 < ms < math.inf:
        return None
    return ms / 1000


def _check_against_original(
    hls_dir: Path, videos: list[_StagedVideo], audio: list[dict[str, Any]],
    inputs: PackageInputs, original: Path, remedy: str,
) -> list[tuple[str, dict[str, Any]]]:
    """What the transcoder made is not done with less than it was made from.
    _check_lengths holds each rendition against its own file, and a file that
    arrives short is as long as it says. So v0 and the sound it carries, where
    v0 is a file of its own, are held against the original, and every lower
    rung against v0 itself. A rendition that seems short is held against where
    the original's packets end (_reach), and where it ends before that, the
    original is decoded from there on: what comes out is missing from the
    package (PackageError with `remedy`, what gets the renditions made
    again). Where nothing comes out it is the file: those renditions are
    returned, each as the done step names it and as a loss of the record.
    NotReady where the storage fails the original, or a read of it runs out of
    its time."""
    top = videos[0]
    own = top.rung.path != original             # v0 is not the original itself
    labels = {v.rung.id: f"{v.rung.id} ({v.probe.video.get('height')}p)" for v in videos}
    if own:
        for m in audio:
            labels[m["id"]] = (f"{m['id']} ({_heard(m['language'])}"
                               f"{' 5.1' if 'mode' in m else ''} sound)")
    got = {name: hls.playlist_stats(hls_dir / name / "playlist.m3u8").duration for name in labels}
    best = got[top.rung.id]
    rungs = [v.rung.id for v in videos[1:]]
    lost: list[tuple[str, dict[str, Any]]] = []

    def unchecked(why: str, **more: object) -> None:
        log.warning("packager.lengths.unchecked", reason=why, **more)

    @cache
    def end_of(name: str) -> float:
        """Where the package's rendition ends."""
        return max(got[name], _packaged_reach(hls_dir / name / "playlist.m3u8", got[name]))

    def refuse(name: str, of: str, why: str = "", holds: float | None = None) -> None:
        _blame("the package is shorter than its source", "", original)
        raise PackageError(f"the package is shorter than its source: {labels[name]} holds "
                           f"{end_of(name) if holds is None else holds:.1f} s of {of}{why}: "
                           f"{remedy}", reasons.NOT_WHOLE)

    def timed(what: str, run: Callable[[], T]) -> T:
        return _by_tool(what, original, _in_time(what, original, run))

    # By what each holds, not by its playlist's sum, which may say less.
    lower = [n for n in rungs if end_of(n) < end_of(top.rung.id) - _may_lack(best)]
    summed = [n for n in rungs if got[n] < best - _may_lack(best)]
    # All qualities of a title end together: a v0 that was made as a file of
    # its own ends where the longest does.
    longest = max((end_of(n) for n in rungs), default=0.0)
    behind = own and bool(rungs) and end_of(top.rung.id) < longest - _may_lack(longest)
    probe = None
    if own or lower or summed or behind:
        try:
            probe = timed("the original can't be probed", lambda: _ffprobe(original))
        except _ToolFailed as e:
            unchecked(str(e)[:300], v0=round(best, 3))
    if probe is None:
        if behind:
            refuse(top.rung.id, f"{longest:.1f} s")
        for name in rungs:                      # nothing shows that it is the file
            if name in lower:
                refuse(name, f"{end_of(top.rung.id):.1f} s")
            if name in summed:
                refuse(name, f"{best:.1f} s", holds=got[name])
        return lost
    # The original's sound v0 is to carry: not what its handoff leaves out.
    sound = [s for s in probe.audio if s.get("index") not in inputs.sound_left_out]
    if own and sound and not top.probe.audio:
        had = ", ".join(_heard(_track_language(s)) for s in probe.audio)
        raise PackageError(f"the package has no sound and its source has ({had}): {remedy}",
                           reasons.NOT_WHOLE)

    zero = _zero_of("normalize" if top.rung.timeline == "normalize" else "offset",
                    inputs.timestamp_offset, probe)
    whole = _named_seconds(inputs.contract.get("source")) or probe.duration_ms / 1000 or None
    recording = probe.container in _MPEG_CONTAINERS

    listing = _Listed()                         # what else reaches() is told

    @cache
    def reaches() -> dict[int, float]:
        try:
            return _source_packets(original, zero, partial(
                _reach, recording=recording, handed_over=True, listed=listing))
        except _ToolFailed as e:
            unchecked(str(e)[:300])             # the decode alone tells
            return {}

    nothing: dict[tuple[int, str], float] = {}  # from where a stream's decode gave nothing

    def decodes(index: int, kind: str, at: float) -> tuple[bool, str]:
        """Whether something of the original comes at `at` of the package's
        timeline or after, or may: a read that fails says nothing of that. A
        stream that gave nothing from about there on is not decoded again."""
        if at > nothing.get((index, kind), math.inf) - 0.1:
            return False, ""
        try:
            found = timed("the original can't be read where a rendition ends", lambda: (
                _decodes_from(original, index, kind, at + zero - (probe.start_time or 0.0),
                              recording=recording)))
        except _ToolFailed as e:
            return True, f" (and the original can't be read there: {e.why[-200:]})"
        if not found:
            nothing[index, kind] = at
        return found, ""

    def hold(name: str, index: int, kind: str, of: float | None) -> None:
        """Refuse the rendition `name`, which ends before `of`, where the
        original has something after its end; else it is the file's end."""
        end = end_of(name)
        found, why = decodes(index, kind, round(end + _may_lack(of or end), 3))
        if found:
            refuse(name, "more" if of is None else f"{of:.1f} s", why)
        if of is not None and end < of - _may_lack(of):
            _blame("the original can't be read where a rendition ends", "", original)
            log.warning("packager.lengths.unreadable_end", rendition=name,
                        seconds=round(got[name], 3), of=round(of, 3))
            lost.append((f"{name}:{end:.1f}/{of:.1f}s", {
                "kind": "other", "sourceStreamIndex": index,
                "detail": f"the end of the original can't be decoded: {labels[name]} holds "
                          f"{end:.1f} s of {of:.1f} s"}))

    def against_original(name: str, stream: dict[str, Any], kind: str) -> None:
        said = _own_seconds(stream) or whole
        if said is not None and not recording:
            before = max(0.0, zero - (_seconds(stream.get("start_time")) or 0.0))
            # An MP4 says of pictures held for long less than they are shown:
            # one whose file goes on after the rendition's end is listed.
            understated = (kind == "v" and probe.container.startswith("mov")
                           and whole is not None
                           and got[name] < whole - before - _may_lack(whole))
            if got[name] >= said - before - _may_lack(said) and not understated:
                return
        want = reaches().get(stream["index"])
        if (why := _stops_short(probe, stream, "picture" if kind == "v" else "sound",
                                listing, "the original", original)) is not None:
            # Another encode gives the same: the original itself lacks it.
            _blame("the package is shorter than its source", "", original)
            raise PackageError(f"the package is shorter than its source: {labels[name]} holds "
                               f"{end_of(name):.1f} s ({why}): check or replace the original, "
                               f"then {remedy}", reasons.NOT_WHOLE)
        if want is not None and (got[name] >= want - _may_lack(want)
                                 or end_of(name) >= want - _may_lack(want)):
            log.info("packager.lengths.original", rendition=name, seconds=round(got[name], 3),
                     reaches=round(want, 3), said=None if said is None else round(said, 3))
            return
        hold(name, stream["index"], kind, said if want is None else want)

    if own:
        against_original(top.rung.id, probe.video, "v")
        if len(sound) != len(top.probe.audio):
            unchecked("v0 has another number of sound tracks than the original",
                      v0=len(top.probe.audio), original=len(sound))
        else:
            for m in audio:
                against_original(m["id"], sound[m["idx"]], "a")
    if behind and not any(entry.startswith(f"{top.rung.id}:") for entry, _ in lost):
        hold(top.rung.id, probe.video["index"], "v", longest)
    for name in lower:
        hold(name, probe.video["index"], "v", end_of(top.rung.id))
    return lost


def _write_hdr10(videos: list[_StagedVideo], hls_dir: Path,
                 metadata: hdr10.StaticMetadata | None) -> set[str]:
    """Write `metadata` into the init segment of every HEVC rung in PQ
    (hdr10.py), and return those rungs; none without metadata. All or
    nothing: a rung whose init segment can't take the boxes fails the run
    (PackageError), so that a package never says its rungs carry the
    metadata while one of them lacks it."""
    if metadata is None or not metadata.boxes():
        return set()
    rungs = [v.rung.id for v in videos if _carries_hdr10(v.probe.video)]
    failed = [rid for rid in rungs if not hdr10.write_into(hls_dir / rid / "init.mp4", metadata)]
    log.info("packager.hdr10.boxes", rungs=rungs or None, failed=failed or None,
             found_in=metadata.found_in, mastering=metadata.mastering is not None,
             light_level=metadata.light_level is not None)
    if failed:
        raise PackageError(f"the init segment of {', '.join(failed)} can't take the original's "
                           "HDR10 static metadata (packager.hdr10.not_written)")
    # Metadata that isn't known to be whole is never said to be carried.
    return set() if metadata.partial else set(rungs)


def _run_shaka_packager(
    primary: Path,
    videos: list[_StagedVideo],
    audio_meta: list[dict[str, Any]],
    surround_meta: list[dict[str, Any]],
    out_root: Path,
    *,
    segment_seconds: int = SEGMENT_SECONDS,
    hls_subtitles: bool = False,
    subtitle_meta: list[dict[str, Any]] | None = None,
    hdr10_metadata: hdr10.StaticMetadata | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Package every video rung + audio rendition in one shaka run (media
    playlists + one I-frame playlist per rung), the WebVTT subtitles in
    one isolated run each, then assemble hls/master.m3u8. Returns the
    manifest entries for video, stereo audio and surround audio; the
    subtitle entries gain an `hls` dir when their rendition was written.

    With `hdr10_metadata`, the init segment of every HEVC rung in PQ gets
    its mdcv and clli boxes, which shaka leaves out (hdr10.py), and its
    manifest entry says so (`hdr10Metadata`), all of them or the run fails
    (_write_hdr10); every other init segment is shaka's as it wrote it.

    shaka-packager selects streams by absolute MP4 stream index when
    given a number, or by type ("video"/"audio"/"text") to pick the first
    stream of that type. Each rung MP4 has exactly one video stream; the
    primary MP4 has video at index 0, stereo tracks at 1..N and the
    surround tracks after them."""
    hls_dir = out_root / "hls"
    hls_dir.mkdir(exist_ok=True)

    descriptors = [
        ",".join([
            f"in={v.mp4}",
            "stream=video",
            f"init_segment=hls/{v.rung.id}/init.mp4",
            f"segment_template=hls/{v.rung.id}/seg-$Number%05d$.m4s",
            f"playlist_name=hls/{v.rung.id}/playlist.m3u8",
            f"iframe_playlist_name=hls/{v.rung.id}/iframes.m3u8",
        ])
        for v in videos
    ]
    audio_entries = [(AUDIO_GROUP, m) for m in audio_meta] + [
        (SURROUND_GROUP, m) for m in surround_meta
    ]
    for n, (group, meta) in enumerate(audio_entries):
        # Named by its language first.
        name = _audio_display_name(meta, surround=group == SURROUND_GROUP)
        meta["_name"] = name
        # A lifted stereo rendition is in an MP4 of its own (_lift_stereo).
        own = meta.pop("_input", None)
        descriptors.append(",".join([
            f"in={own or primary}",
            f"stream={'audio' if own else n + 1}",
            f"init_segment=hls/a{n}/init.mp4",
            f"segment_template=hls/a{n}/seg-$Number%05d$.m4s",
            f"playlist_name=hls/a{n}/playlist.m3u8",
            f"hls_group_id={group}",
            f"hls_name={_descriptor_value(name)}",
        ]))
    scratch = "hls/.shaka-master.m3u8"
    _run_shaka(_shaka_command(descriptors, segment_seconds, scratch), out_root, "media")
    shaka = hls.read_shaka_master(out_root / scratch)
    (out_root / scratch).unlink(missing_ok=True)

    # ---- the HDR10 static metadata shaka leaves out of the PQ rungs' init
    with_hdr10 = _write_hdr10(videos, hls_dir, hdr10_metadata)

    # ---- video
    video_meta: list[dict[str, Any]] = []
    variants: list[hls.VideoVariant] = []
    for v in videos:
        uri = f"{v.rung.id}/playlist.m3u8"
        # shaka's durations are decode times: written again where those
        # are not when the pictures show (fragments.py).
        if _retime(hls_dir / uri, v.ticked):
            log.info("packager.playlist.retimed", rendition=v.rung.id,
                     seconds=round(hls.playlist_stats(hls_dir / uri).duration, 3))
        stats = hls.playlist_stats(hls_dir / v.rung.id / "playlist.m3u8")
        attrs = shaka.video.get(uri, {})
        codecs = [c for c in attrs.get("CODECS", "").split(",") if c]
        codec = codecs[0] if codecs else _codec_string_for_video(v.probe.video)
        width = int(v.probe.video.get("width") or 0)
        height = int(v.probe.video.get("height") or 0)
        if "RESOLUTION" in attrs:
            w, _, h = attrs["RESOLUTION"].partition("x")
            width, height = int(w), int(h)
        rate, fps = _frame_rate(v.probe.video)
        if fps is None and attrs.get("FRAME-RATE"):
            fps = float(attrs["FRAME-RATE"])
        video_range = _video_range(v.probe.video)
        variants.append(hls.VideoVariant(
            uri=uri, codec=codec, width=width, height=height, frame_rate=fps,
            video_range=video_range, stats=stats,
        ))
        # An encoder nothing names stays out of the record, never "copy".
        made_by = {"encoder": v.rung.encoder} if v.rung.encoder else {}
        video_meta.append({
            "id": v.rung.id,
            "dir": f"hls/{v.rung.id}",
            "codec": codec,
            "width": width,
            "height": height,
            "bitrateBps": stats.avg_bps,
            "peakBitrateBps": stats.peak_bps,
            "hdr": video_range != "SDR",
            "videoRange": video_range,
            # Its init segment carries the original's HDR10 static
            # metadata (mdcv, clli), as nothing else says.
            **({"hdr10Metadata": True} if v.rung.id in with_hdr10 else {}),
            "frameRate": rate,
            "segments": stats.segments,
            "targetDuration": stats.target_duration or segment_seconds,
            "label": v.rung.label,
            **made_by,
        })

    # ---- audio (exactly one DEFAULT per group; AUTOSELECT and the
    # CHARACTERISTICS of an audio description: _finish_group)
    groups: dict[str, list[hls.AudioRendition]] = {}
    out_audio: dict[str, list[dict[str, Any]]] = {AUDIO_GROUP: [], SURROUND_GROUP: []}
    for n, (group, meta) in enumerate(audio_entries):
        uri = f"a{n}/playlist.m3u8"
        stats = hls.playlist_stats(hls_dir / f"a{n}" / "playlist.m3u8")
        media = shaka.media.get(uri, {})
        codec_list = shaka.group_codecs.get(group) or []
        codec = codec_list[0] if codec_list else (
            "mp4a.40.2" if group == AUDIO_GROUP else meta["codec"])
        groups.setdefault(group, []).append(hls.AudioRendition(
            uri=uri, group=group, language=media.get("LANGUAGE", ""),
            name=meta.pop("_name"), default=bool(meta["default"]),
            autoselect=False, channels=media.get("CHANNELS", str(meta["channels"])),
            codec=codec, stats=stats,
            characteristics=_audio_characteristics(meta),
        ))
        out_audio[group].append({
            **meta,
            "id": f"a{n}",
            "dir": f"hls/a{n}",
            "codec": codec,
            "bitrateBps": stats.avg_bps,
            "segments": stats.segments,
            "group": group,
            # Client visibility hint propagated from _prepare_source.
            "visible": meta.get("visible", True),
        })
    for group, renditions in groups.items():
        finished = _finish_group(renditions, out_audio[group])
        # The master lists a language's main audio first (_main_first);
        # the manifest keeps the source's order.
        groups[group] = _main_first(
            finished, [_lang_key(r.language or m.get("language")) for r, m in
                       zip(finished, out_audio[group], strict=True)],
            [rec.audio_rendition(m, 0)["purpose"] == "main" for m in out_audio[group]])

    # ---- subtitles: WebVTT -> HLS renditions, one isolated shaka run
    # each so a cue file shaka rejects costs that track, not the package.
    subtitle_renditions = _package_text_tracks(subtitle_meta or [], out_root, segment_seconds)

    master = hls.build_master(
        variants,
        groups,
        subtitle_renditions if hls_subtitles else None,
        shaka.iframes,
        subtitle_group=SUBTITLE_GROUP,
        header_comment=(
            f"## Media playlists by {_packager_version()}; master assembled by the "
            "zaentrum packager"
        ),
    )
    _write_atomic(hls_dir / "master.m3u8", master.encode())
    return video_meta, out_audio[AUDIO_GROUP], out_audio[SURROUND_GROUP]


def _audio_characteristics(meta: dict[str, Any]) -> str:
    """The CHARACTERISTICS of an audio rendition (RFC 8216 4.3.4.1): an
    audio description says it describes the video, as its record says what
    it is for (audio_rendition's purpose: by its stream's disposition or by
    its title); '' for any other."""
    return hls.DESCRIBES_VIDEO if rec.audio_rendition(meta, 0)["purpose"] == "description" else ""


def _finish_group(
    renditions: list[hls.AudioRendition], metas: list[dict[str, Any]],
) -> list[hls.AudioRendition]:
    """Unique NAMEs, and AUTOSELECT, as the record logic reads each
    rendition (audio_rendition's purpose): on the first visible one of each
    language that is the main audio (plus the default); on every visible
    audio description, whose CHARACTERISTICS say it describes the video, so
    that a player picks it where its viewer asks for one (Apple's HLS
    authoring specification); never on a commentary, which a player should
    not pick by itself. Neither takes the first one's place."""
    names = hls.unique_names([r.name for r in renditions])
    seen: set[str] = set()
    out: list[hls.AudioRendition] = []
    for r, name, meta in zip(renditions, names, metas, strict=True):
        key = _lang_key(r.language or meta.get("language"))
        visible = bool(meta.get("visible", True))
        purpose = rec.audio_rendition(meta, 0)["purpose"]
        if purpose == "description":
            autoselect = visible
        elif purpose == "commentary":
            autoselect = False
        else:
            autoselect = visible and key not in seen
            if autoselect:
                seen.add(key)
        meta["name"] = name
        out.append(hls.AudioRendition(**{**r.__dict__, "name": name, "autoselect": autoselect}))
    return out


def _package_text_tracks(
    subtitle_meta: list[dict[str, Any]], out_root: Path, segment_seconds: int,
) -> list[hls.SubtitleRendition]:
    """Segment every visible WebVTT sidecar into an HLS subtitle
    rendition at hls/sN/ (N = the sidecar's source index). Marks the
    manifest entry with `hls`. PGS / VobSub / DVB stay sidecar-only. Their
    NAMEs, AUTOSELECT and order in the master: _finish_subtitles."""
    renditions: list[hls.SubtitleRendition] = []
    purposes: list[str] = []
    keys: list[str] = []
    for entry in subtitle_meta:
        if entry.get("format") != "webvtt" or not entry.get("visible", True):
            continue
        rid = f"s{entry['id'].removeprefix('sub')}"
        lang = (entry.get("language") or "und").lower()
        name = _subtitle_display_name(entry)
        fields = [
            f"in={entry['path']}",
            "stream=text",
            f"segment_template=hls/{rid}/seg-$Number%05d$.vtt",
            f"playlist_name=hls/{rid}/playlist.m3u8",
            f"hls_group_id={SUBTITLE_GROUP}",
            f"hls_name={_descriptor_value(name)}",
        ]
        if _LANG_TAG.match(lang) and lang != "und":
            fields.append(f"language={lang}")
        if entry.get("forced"):
            fields.append("forced_subtitle=1")
        scratch = f"hls/{rid}/.shaka-master.m3u8"
        try:
            _run_shaka(_shaka_command([",".join(fields)], segment_seconds, scratch)
                       + _TEXT_TIMING, out_root, f"text {rid}")
            media = hls.read_shaka_master(out_root / scratch).media.get(
                f"{rid}/playlist.m3u8", {})
            stats = hls.playlist_stats(out_root / "hls" / rid / "playlist.m3u8")
        except (PackageError, OSError, ValueError) as e:
            _blame_machine(f"the subtitle rendition {rid} can't be made", e, out_root)
            _blame_storage(f"the subtitle rendition {rid} can't be made", e,
                           out_root / entry["path"])
            log.warning("packager.subs.hls_failed", rendition=rid, error=str(e)[:300])
            shutil.rmtree(out_root / "hls" / rid, ignore_errors=True)
            entry["_no_rendition"] = True       # the step's details say it
            continue
        (out_root / scratch).unlink(missing_ok=True)
        if stats.segments == 0:
            shutil.rmtree(out_root / "hls" / rid, ignore_errors=True)
            continue
        purpose = _subtitle_purpose(entry)
        entry["hls"] = f"hls/{rid}"
        renditions.append(hls.SubtitleRendition(
            uri=f"{rid}/playlist.m3u8",
            language=media.get("LANGUAGE", _lang_key(lang) if lang != "und" else ""),
            name=name, forced=bool(entry.get("forced")), autoselect=False, stats=stats,
            # One for the deaf and hard of hearing says what it is for, as
            # its record does (sdh).
            characteristics=hls.SDH_CHARACTERISTICS if purpose == "sdh" else "",
        ))
        purposes.append(purpose)
        keys.append(_lang_key(lang))
    return _finish_subtitles(renditions, purposes, keys)


def _finish_subtitles(
    renditions: list[hls.SubtitleRendition], purposes: list[str], languages: list[str],
) -> list[hls.SubtitleRendition]:
    """Unique NAMEs, AUTOSELECT and the master's order of the subtitle
    renditions, as the record logic reads each track (`purposes`:
    _subtitle_purpose), `languages` their keys. AUTOSELECT on a forced one,
    and on the first of each language that is for the dialogue; on every one
    for the deaf and hard of hearing, whose CHARACTERISTICS say so, so that a
    player picks it where its viewer asks for one (Apple's HLS authoring
    specification); never on a commentary. Neither takes the first one's
    place. In each language the dialogue comes first (_main_first)."""
    names = hls.unique_names([r.name for r in renditions])
    seen: set[tuple[str, bool]] = set()
    out: list[hls.SubtitleRendition] = []
    for r, name, purpose, language in zip(renditions, names, purposes, languages, strict=True):
        if purpose == "sdh":
            autoselect = True
        elif purpose == "commentary":
            autoselect = False
        else:
            key = (language, r.forced)
            autoselect = r.forced or key not in seen
            seen.add(key)
        out.append(hls.SubtitleRendition(**{**r.__dict__, "name": name, "autoselect": autoselect}))
    return _main_first(out, languages, [p == "dialogue" for p in purposes])


def _main_first(items: list[T], languages: list[str], mains: list[bool]) -> list[T]:
    """`items` in the master's order: each language keeps the places its
    items have, and within them its main ones (`mains`) come first, every
    kind in the order it had. Apple's HLS authoring specification lists a
    language's main rendition first, and a player that takes the first track
    in its viewer's language takes the main one, not an audio description, a
    commentary or subtitles for the deaf and hard of hearing before it."""
    out = list(items)
    for language in dict.fromkeys(languages):
        places = [i for i, key in enumerate(languages) if key == language]
        for place, i in zip(places, sorted(places, key=lambda i: not mains[i]), strict=True):
            out[place] = items[i]
    return out


# The words a title says a subtitle is for the deaf and hard of hearing
# with, as the record logic reads a title (libv2_records'
# subtitle_purpose): "SDH", "CC", "Hearing impaired", "Closed captions".
_SDH_WORDS = re.compile(r"\bsdh\b|\bcc\b|hearing|closed caption", re.IGNORECASE)
# ... a commentary (subtitle_purpose, audio_purpose), and an audio
# description (audio_purpose).
_COMMENTARY_WORDS = re.compile(
    r"commentary|kommentar|commentaire|comentario|commento|commentaar", re.IGNORECASE)
_DESCRIPTION_WORDS = re.compile(
    r"audio description|descriptive (video|audio)|audiodeskription|audiodescription",
    re.IGNORECASE)


def _subtitle_display_name(entry: dict[str, Any]) -> str:
    """The NAME of a subtitle rendition: the name of its language, then
    what its title says besides ("English · SDH"), "(forced)" for a forced
    track whose name doesn't say so ("English (forced)"; "English · Forced"
    when its title did), and " · SDH" for one its record makes sdh whose
    name doesn't say so — its stream's disposition said it is for the deaf
    and hard of hearing (hearingImpaired): "English · SDH", as a title that
    says so is named; " · Commentary" for one its record makes a commentary
    whose name doesn't say so — by its stream's disposition alone
    (commentary), or by a title its name leaves out ("fr-commentaire", read
    as a language's code). A second track that reads the same is told apart
    by hls.unique_names."""
    name = _track_display_name(entry.get("language"), entry.get("title"))
    if entry.get("forced") and "forced" not in name.casefold():
        name = f"{name} (forced)"
    record = rec.subtitle_rendition(entry, 0)
    if record["purpose"] == "sdh" and not _SDH_WORDS.search(name):
        name = f"{name} · SDH"
    elif record["purpose"] == "commentary" and not _COMMENTARY_WORDS.search(name):
        name = f"{name} · Commentary"
    return name


def _subtitle_purpose(entry: dict[str, Any]) -> str:
    """What a subtitle track is for, as its record says (package.json's
    purpose: "sdh", "forced", "commentary", "dialogue", …): the record
    logic's reading of its manifest entry, its forced flag first, then its
    hearingImpaired and commentary marks, then its title. A forced track is
    forced, whatever else it is."""
    return rec.subtitle_rendition(entry, 0)["purpose"]


def _codec_string_for_video(stream: dict[str, Any]) -> str:
    """Fallback codec string when shaka's master didn't carry one; the
    real one (read from the bitstream by shaka) is preferred."""
    codec = stream.get("codec_name", "")
    if codec == "h264":
        return "avc1.640028"
    if codec == "hevc":
        return "hev1.1.6.L120.B0"
    return codec


def _is_hdr(stream: dict[str, Any]) -> bool:
    transfer = (stream.get("color_transfer") or "").lower()
    return transfer in ("smpte2084", "arib-std-b67")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _write_atomic(path: Path, content: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)


def _packager_version() -> str:
    try:
        out = subprocess.run(
            ["packager", "--version"],
            capture_output=True,
            text=True,
            check=True,
            stdin=subprocess.DEVNULL,
        )
        return out.stdout.strip().splitlines()[0] if out.stdout else "shaka-packager"
    except Exception:
        return "shaka-packager"


# ---------------------------------------------------------------------------
# Package-state inspector (used by the GET status endpoint).
# ---------------------------------------------------------------------------

def package_status(item_id: str) -> dict[str, Any]:
    """Report the current packaging state of one item. Filesystem-only;
    cheap to call frequently. Possible states:
      - "absent": no output directory exists yet
      - "complete": .complete sentinel present (manifest.json is canonical),
        also while a run builds its replacement
      - "packaging": a run's .next/.packaging sentinel present
      - "failed": .failed sentinel present

    Probes all category dirs (movies/shows/music/extras/other) so the
    caller doesn't have to know item.type. Cheap — at most 5 stat calls.
    """
    out_root = _find_existing_root(item_id)
    if out_root is None:
        return {"state": "absent", "item_id": item_id}
    if not out_root.exists():
        return {"state": "absent", "item_id": item_id}
    if (out_root / ".complete").exists():
        try:
            manifest = json.loads((out_root / "manifest.json").read_text())
        except Exception:
            manifest = None
        return {
            "state": "complete",
            "item_id": item_id,
            "completedAt": (out_root / ".complete").read_text().strip(),
            "manifest": manifest,
        }
    if (out_root / STAGING_DIR / SENTINEL).exists():
        try:
            info = json.loads((out_root / STAGING_DIR / SENTINEL).read_text())
        except Exception:
            info = {}
        return {"state": "packaging", "item_id": item_id, **info}
    if (out_root / ".failed").exists():
        try:
            info = json.loads((out_root / ".failed").read_text())
        except Exception:
            info = {}
        return {"state": "failed", "item_id": item_id, **info}
    return {"state": "unknown", "item_id": item_id}
