"""Real ffmpeg + shaka-packager runs into the library v2 tree (skipped
unless both are on PATH, and libx265 is there to make the HEVC clip).

A generated HEVC clip — two audio tracks, one of them 5.1, two subtitle
tracks, one forced, two chapters — with a subtitle file and an .nfo
beside it goes through the worker as a v2 worker record hands it over:
its source folder and its version folder land in the title's record,
whole (the chain, every file's digest), and the catalog gets the v2
handover. An extra of the title, with the transcoder's handoff on an
HEVC ladder, lands in the title's extras/. A clip whose second English
subtitle track is flagged for the hard of hearing, with no title, is
packaged with that track sdh, as its source's stream is; one whose second
English audio track and subtitle track are flagged a commentary and whose
German audio track is flagged for the visually impaired, with no title,
with them a commentary and an audio description; and one whose German
audio description and English SDH subtitles come first in the file has
its German main track the default, with the German 5.1, and each
language's main track first in the master. When a checkout of the
schemas repository is beside this one (or ZAENTRUM_SCHEMAS names one)
whose schemas have the platform's additive fields, and a Python with
jsonschema runs its validator (this one, or LIBRARY_V2_PYTHON), the
tree is validated with --check-checksums."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from packager import extras, hls, library, worker
from packager import libv2_records as rec
from packager import packager as pk
from packager.katalog import ClaimedExtra, ClaimedItem, Handover


def _has_x265() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True,
                         stdin=subprocess.DEVNULL).stdout
    return "libx265" in out


pytestmark = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager")) or not _has_x265(),
    reason="needs ffmpeg/ffprobe with libx265 and shaka-packager on PATH",
)

ITEM = "c0ffee00-0000-4000-8000-0000000000a2"
SOURCE = "5011ce00-0000-4000-8000-0000000000a2"
VERSION = "7e510000-0000-4000-8000-0000000000a2"
EXTRA = "e8740000-0000-4000-8000-0000000000a2"
ASSET = "5ab70000-0000-4000-8000-0000000000a2"


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True)


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    """The original, in its arrival folder, with its subtitle file and its
    .nfo beside it."""
    d = tmp_path_factory.mktemp("clip")
    for name, body in {
        "en.srt": "1\n00:00:01,000 --> 00:00:03,000\nHello.\n",
        "forced.srt": "1\n00:00:02,000 --> 00:00:04,000\n[foreign words]\n",
    }.items():
        (d / name).write_text(body)
    (d / "chapters.txt").write_text(
        ";FFMETADATA1\ntitle=Clip\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=6000\ntitle=One\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=6000\nEND=12000\ntitle=Two\n")
    folder = d / "incoming" / "Clip (2024)"
    folder.mkdir(parents=True)
    src = folder / "Clip (2024).mkv"
    _ff("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=12",
        "-i", str(d / "en.srt"), "-i", str(d / "forced.srt"), "-i", str(d / "chapters.txt"),
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3", "-map", "4",
        "-map_metadata", "5", "-map_chapters", "5",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=48",
        "-c:a:0", "aac", "-ac:a:0", "6", "-c:a:1", "ac3", "-ac:a:1", "2", "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ger",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng",
        "-metadata:s:s:1", "title=Forced", "-disposition:s:1", "forced", str(src))
    (folder / "Clip (2024).de.srt").write_text("1\n00:00:05,000 --> 00:00:07,000\nHallo.\n")
    (folder / "Clip (2024).nfo").write_text("<movie><title>Clip</title></movie>\n")
    return src


class Catalog:
    def __init__(self) -> None:
        self.written: list[tuple[str, dict]] = []
        self.handovers: list[dict] = []

    def settings(self) -> dict:
        return {"packager.language_whitelist": "en,de"}

    def get_steps(self, _id: str) -> dict:
        return {"transcode": "not_applicable"}

    def upsert_step(self, _id: str, status: str, **kw: object) -> bool:
        self.written.append((status, kw))
        return True

    upsert_extra_step = upsert_step

    def title_gone(self, _id: str, **_kw: object) -> bool:
        return False

    def extra_gone(self, _id: str) -> bool:
        return False

    def packaging_complete_v2(self, _id: str, payload: dict) -> Handover:
        self.handovers.append(payload)
        return Handover(True, 200, {"current": True}, None)

    extra_packaging_complete_v2 = packaging_complete_v2


def _share(tmp_path: Path, clip: Path) -> tuple[Path, Path, Path]:
    """A library root and, apart from it, a work tree (the validator from
    before the platform's changes takes no dot-entry at the root); the
    original copied into the work tree's arrivals."""
    lib, work = tmp_path / "library", tmp_path / "work"
    arrival = work / "incoming" / clip.parent.name
    shutil.copytree(clip.parent, arrival)
    return lib, work, arrival / clip.name


def _record(lib: Path, work: Path, original: Path) -> dict:
    item_dir = lib / "movies" / ITEM[:2] / ITEM
    return {
        "id": ITEM, "type": "movie", "title": "Clip", "year": 2024, "durationMs": 12_000,
        "path": str(original), "movieTmdbId": None,
        "subtitleFiles": [{"id": ASSET, "path": str(original.parent / "Clip (2024).de.srt"),
                           "language": "ger", "label": "Deutsch"}],
        "library": {
            "contract": 1, "root": str(lib), "itemDir": str(item_dir), "blocked": None,
            "source": {"sourceId": SOURCE, "recorded": False,
                       "recordDir": str(item_dir / "sources" / SOURCE),
                       "libraryPath": f"{original.parent.name}/{original.name}",
                       "sizeBytes": original.stat().st_size, "qh1": rec.qh1(str(original))},
            "inboxDir": str(work / "inbox" / ITEM),
            "build": {"versionId": VERSION, "stagingDir": str(work / "staging" / VERSION),
                      "versionDir": str(item_dir / "versions" / VERSION),
                      "createdBy": "katalog-manager", "chapters": None, "chaptersFrom": None,
                      "segments": [{"kind": "credits", "startMs": 10_000, "endMs": 12_000,
                                    "detector": "chapter", "confidence": 0.8, "label": None}]},
            "current": None,
        },
    }


def _catalogs_part(item_dir: Path, item_type: str = "movie", title: str = "Clip") -> None:
    """What katalog-manager writes in the item folder: item.json with its
    checksums, metadata.json."""
    item_id = item_dir.name
    body = rec.json_bytes({"schema": "zaentrum.library.item/2", "itemId": item_id,
                           "type": item_type, "title": title, "externalIds": {},
                           "createdAt": "2026-10-06T08:00:00Z"})
    (item_dir / "item.json").write_bytes(body)
    sums, _ = rec.checksums([rec.record_entry("item.json", body)])
    (item_dir / "checksums.sha256").write_bytes(sums)
    (item_dir / "metadata.json").write_bytes(rec.json_bytes({
        "schema": "zaentrum.library.metadata/2", "itemId": item_id, "type": item_type,
        "asOf": "2026-10-06T08:00:00Z", "projectedBy": "katalog-manager",
        "titles": {"primary": title}, "images": []}))


def _validator(extras: bool, hdr10: bool = False) -> list[str] | None:
    """The validator and the Python to run it with, when there is a schemas
    checkout whose package schema has the platform's additive fields (S1)
    — and, for a tree with an extra, whose extra schema has packagedFrom
    (S2); for one whose renditions say their init segments carry HDR10
    static metadata, whose video rendition has hdr10Metadata (S3) — and a
    Python with jsonschema and referencing."""
    root = Path(os.environ.get("ZAENTRUM_SCHEMAS")
                or Path(__file__).resolve().parents[2] / "schemas")
    tool = root / "tools" / "validate-library-v2.py"
    schemas = root / "library" / "v2"
    if not tool.is_file():
        return None
    try:
        package = json.loads((schemas / "package.schema.json").read_text())
        extra = json.loads((schemas / "extra.schema.json").read_text())
    except (OSError, ValueError):
        return None
    video = ((package.get("$defs") or {}).get("videoRendition") or {}).get("properties") or {}
    if "audioSurround" not in package["properties"]["renditions"]["properties"] \
            or (extras and "packagedFrom" not in extra["properties"]) \
            or (hdr10 and "hdr10Metadata" not in video):
        return None
    python = os.environ.get("LIBRARY_V2_PYTHON") or sys.executable
    ok = subprocess.run([python, "-c", "import jsonschema, referencing"], capture_output=True)
    if ok.returncode != 0:
        return None
    return [python, str(tool), "--schemas", str(schemas)]


def _cannot_validate(why: str) -> None:
    """Skip a validation there is no validator for; on CI (`CI` set), where
    build.yml checks the schemas repository out for it, fail."""
    if os.environ.get("CI"):
        pytest.fail(f"CI: {why} (build.yml's schemas checkout, ZAENTRUM_SCHEMAS)")
    pytest.skip(why)


def _validate(lib: Path, *, extras: bool = False, hdr10: bool = False) -> None:
    cmd = _validator(extras, hdr10)
    if cmd is None:
        _cannot_validate("no schemas checkout with the platform's fields, or no Python with "
                         "jsonschema, to validate with")
    out = subprocess.run([*cmd, "--check-checksums", str(lib)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert out.stdout.rstrip().endswith("OK"), out.stdout


@pytest.fixture(scope="module")
def packaged(tmp_path_factory, clip: Path):
    """One v2 run of the clip, through the worker."""
    tmp = tmp_path_factory.mktemp("v2")
    lib, work, original = _share(tmp, clip)
    catalog = Catalog()
    record = _record(lib, work, original)
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="eac3", hls_subtitles=True,
                                          preferred_languages=("en",)))
    return lib, work, original, record, catalog


def test_a_v2_run_puts_the_source_and_the_version_into_the_record(packaged) -> None:
    lib, work, original, record, catalog = packaged
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    item_dir = Path(record["library"]["itemDir"])
    vdir = Path(record["library"]["build"]["versionDir"])
    sdir = Path(record["library"]["source"]["recordDir"])
    assert sorted(p.name for p in item_dir.iterdir()) == ["sources", "versions"]
    assert sorted(p.name for p in vdir.iterdir()) == [
        ".complete", "checksums.sha256", "hls", "package.json", "subs", "trickplay",
        "version.json"]
    # The subtitle file's copy, named as the library names it; nothing of the .nfo.
    assert sorted(p.name for p in sdir.iterdir()) == [
        "checksums.sha256", "ffprobe.json", "source.json", "subtitle-1.de.srt"]
    # The chain holds, every file's digest included; the package plays.
    assert rec.chain_problems(str(vdir), "version.json", rec.PACKAGE_DIRS, full=True) == []
    package = json.loads((vdir / "package.json").read_text())
    pk._verify_staged(vdir, package)
    # Nothing of the run is left: no staging, no inbox, no legacy files.
    assert not (work / "staging" / VERSION).exists()
    assert not [p for p in lib.rglob("*") if p.name in (pk.MANIFEST_FILE, ".failed", ".next")]

    source = json.loads((sdir / "source.json").read_text())
    assert [s["type"] for s in source["streams"]] == [
        "video", "audio", "audio", "subtitle", "subtitle"]
    assert source["streams"][0]["codec"] == "hevc"
    assert source["essence"]["chapters"] is True and source["essence"]["surround"] is True
    assert [(Path(x["file"]).name, x["language"]) for x in source["sidecars"]] == [
        ("subtitle-1.de.srt", "de")]
    assert source["file"]["name"] == "original.mkv" and "origin" not in source
    probe = json.loads((sdir / "ffprobe.json").read_text())
    assert probe["format"]["filename"] == "original.mkv"
    assert "title" not in {k.lower() for k in probe["format"].get("tags") or {}}

    version = json.loads((vdir / "version.json").read_text())
    # The catalog has no chapters: the original's own are kept.
    assert [(c["startMs"], c["endMs"], c["title"]) for c in version["chapters"]] == [
        (0, 6000, "One"), (6000, 12000, "Two")]
    assert version["chaptersFrom"] == "original-file"
    assert version["sourceIds"] == [SOURCE] and version["originalFiles"] == []

    assert package["role"] == "canonical"
    assert [v["codec"][:4] for v in package["renditions"]["video"]] == ["hvc1"]
    assert [(a["id"], a["language"], a["sourceStreamIndex"]) for a in
            package["renditions"]["audio"]] == [("a0", "eng", 1), ("a1", "ger", 2)]
    assert [(a["id"], a["channels"]) for a in package["renditions"]["audioSurround"]] == [
        ("a2", 6)]
    subs = package["subtitles"]
    assert [(s["id"], s.get("sourceStreamIndex"), s.get("fromSidecar"), s["default"]) for s in
            subs] == [("sub0", 3, None, False), ("sub1", 4, None, False),
                      ("sub2", None, f"sources/{SOURCE}/subtitle-1.de.srt", False)]
    assert subs[1]["forced"] is True and subs[1]["purpose"] == "forced"

    [payload] = catalog.handovers
    assert payload["layout"] == "v2" and payload["versionDir"] == str(vdir)
    assert payload["complete"] == (vdir / ".complete").read_text().strip()
    assert payload["package"] == package
    assert payload["sidecars"] == [{"subtitleAssetId": ASSET, "rendition": "sub2",
                                    "path": "subs/2.vtt"}]
    assert payload["source"]["codec"] == "hevc"


def test_the_tree_validates(packaged) -> None:
    lib, _work, _original, record, _catalog = packaged
    _catalogs_part(Path(record["library"]["itemDir"]))
    _validate(lib)


def test_a_subtitle_for_the_hard_of_hearing_by_its_disposition_alone(tmp_path: Path) -> None:
    # The original's second English track is flagged for the hard of
    # hearing, with no title: the package's subtitle made from it is sdh by
    # that disposition, as the source's stream is, and is named and marked
    # as one in the master, so deleting the original costs none of it.
    d = tmp_path / "clip"
    folder = d / "incoming" / "Clip (2024)"
    folder.mkdir(parents=True)
    (d / "en.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello.\n")
    (d / "sdh.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n[door creaks] Hello.\n")
    src = folder / "Clip (2024).mkv"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
        "-i", str(d / "en.srt"), "-i", str(d / "sdh.srt"),
        "-map", "0:v", "-map", "1:a", "-map", "2", "-map", "3",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=48",
        "-c:a", "aac", "-ac", "2", "-c:s", "srt", "-metadata:s:a:0", "language=eng",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng",
        "-disposition:s:0", "0", "-disposition:s:1", "hearing_impaired", str(src))
    (folder / "Clip (2024).de.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHallo.\n")
    lib, work, original = _share(tmp_path / "run", src)
    record = _record(lib, work, original)
    catalog = Catalog()
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="off", hls_subtitles=True))
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    vdir = Path(record["library"]["build"]["versionDir"])
    source = json.loads((Path(record["library"]["source"]["recordDir"]) / "source.json")
                        .read_text())
    package = json.loads((vdir / "package.json").read_text())
    assert [(s["index"], s["purpose"], s["purposeFrom"]) for s in source["streams"]
            if s["type"] == "subtitle"] == [(2, "dialogue", "assumed"), (3, "sdh", "disposition")]
    assert [(s["id"], s.get("sourceStreamIndex"), s["purpose"], s["purposeFrom"])
            for s in package["subtitles"]] == [
        ("sub0", 2, "dialogue", "assumed"), ("sub1", 3, "sdh", "disposition"),
        ("sub2", None, "dialogue", "assumed")]
    assert package["essence"]["sdhSubtitleLanguages"] == ["en"]
    assert source["essence"]["sdhSubtitleLanguages"] == ["en"]
    assert rec.deletion_gate([source["essence"]], package["essence"]) == []
    media = [hls.parse_attributes(line.split(":", 1)[1])
             for line in (vdir / "hls" / "master.m3u8").read_text().splitlines()
             if line.startswith("#EXT-X-MEDIA:TYPE=SUBTITLES")]
    assert [(m["NAME"], m.get("CHARACTERISTICS")) for m in media] == [
        ("English", None), ("English · SDH", hls.SDH_CHARACTERISTICS), ("German", None)]
    # A player may pick it by itself where its viewer asks for subtitles for
    # the deaf and hard of hearing: it doesn't take the English one's place.
    assert [m.get("AUTOSELECT") for m in media] == ["YES", "YES", "YES"]
    _catalogs_part(Path(record["library"]["itemDir"]))
    _validate(lib)


def test_a_commentary_and_an_audio_description_by_their_disposition_alone(
    tmp_path: Path,
) -> None:
    # The original's second English audio track and second English subtitle
    # track are flagged a commentary, its German audio track for the
    # visually impaired, none with a title that says so: the package's
    # renditions made from them are a commentary and an audio description by
    # those dispositions, as the source's streams are, and are named so in
    # the master, so deleting the original costs none of them.
    d = tmp_path / "clip"
    folder = d / "incoming" / "Clip (2024)"
    folder.mkdir(parents=True)
    (d / "en.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello.\n")
    (d / "comment.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nWe shot it in one take.\n")
    src = folder / "Clip (2024).mkv"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
        *[a for f in (440, 550, 660) for a in (
            "-f", "lavfi", "-i", f"sine=frequency={f}:sample_rate=48000:duration=4")],
        "-i", str(d / "en.srt"), "-i", str(d / "comment.srt"),
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a", "-map", "4", "-map", "5",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=48",
        "-c:a", "aac", "-ac", "2", "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=eng",
        "-metadata:s:a:2", "language=ger", "-metadata:s:s:0", "language=eng",
        "-metadata:s:s:1", "language=eng", "-disposition:a:0", "default",
        "-disposition:a:1", "comment", "-disposition:a:2", "visual_impaired",
        "-disposition:s:0", "0", "-disposition:s:1", "comment", str(src))
    (folder / "Clip (2024).de.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHallo.\n")
    lib, work, original = _share(tmp_path / "run", src)
    record = _record(lib, work, original)
    catalog = Catalog()
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="off", hls_subtitles=True,
                                          stereo_loudness=None))
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    vdir = Path(record["library"]["build"]["versionDir"])
    source = json.loads((Path(record["library"]["source"]["recordDir"]) / "source.json")
                        .read_text())
    package = json.loads((vdir / "package.json").read_text())
    assert [(s["index"], s["purpose"], s["purposeFrom"]) for s in source["streams"]
            if s["type"] in ("audio", "subtitle")] == [
        (1, "main", "assumed"), (2, "commentary", "disposition"),
        (3, "description", "disposition"), (4, "dialogue", "assumed"),
        (5, "commentary", "disposition")]
    assert [(a["id"], a["sourceStreamIndex"], a["purpose"], a["purposeFrom"], a["default"])
            for a in package["renditions"]["audio"]] == [
        ("a0", 1, "main", "assumed", True), ("a1", 2, "commentary", "disposition", False),
        ("a2", 3, "description", "disposition", False)]
    assert [(s["id"], s.get("sourceStreamIndex"), s["purpose"], s["purposeFrom"])
            for s in package["subtitles"]] == [
        ("sub0", 4, "dialogue", "assumed"), ("sub1", 5, "commentary", "disposition"),
        ("sub2", None, "dialogue", "assumed")]
    counts = ("commentaryTracks", "commentarySubtitles", "audioDescriptionTracks")
    assert {k: package["essence"][k] for k in counts} == {k: source["essence"][k] for k in counts} \
        == dict.fromkeys(counts, 1)
    assert rec.deletion_gate([source["essence"]], package["essence"]) == []
    media = [hls.parse_attributes(line.split(":", 1)[1])
             for line in (vdir / "hls" / "master.m3u8").read_text().splitlines()
             if line.startswith("#EXT-X-MEDIA:")]
    assert [(m["TYPE"], m["NAME"]) for m in media] == [
        ("AUDIO", "English"), ("AUDIO", "English · Commentary"),
        ("AUDIO", "German · Audio description"), ("SUBTITLES", "English"),
        ("SUBTITLES", "English · Commentary"), ("SUBTITLES", "German")]
    # The audio description says it describes the video, and a player may
    # pick it by itself where its viewer asks for one; a commentary no player
    # picks by itself.
    assert [(m.get("AUTOSELECT"), m.get("CHARACTERISTICS")) for m in media] == [
        ("YES", None), (None, None), ("YES", hls.DESCRIBES_VIDEO), ("YES", None), (None, None),
        ("YES", None)]
    _catalogs_part(Path(record["library"]["itemDir"]))
    _validate(lib)


def test_the_main_track_is_the_default_and_comes_first_in_its_language(tmp_path: Path) -> None:
    # German preferred, and the original has its German audio description
    # first — both 5.1 — an English main track flagged default, an English
    # commentary, and its English subtitles for the hard of hearing before
    # the dialogue's. The German main track is the default and has the
    # German 5.1, and in the master each language lists its main track first,
    # so a player that takes the first one of the viewer's language takes it;
    # package.json keeps the original's order.
    d = tmp_path / "clip"
    folder = d / "incoming" / "Clip (2024)"
    folder.mkdir(parents=True)
    (d / "sdh.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n[door creaks] Hello.\n")
    (d / "en.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello.\n")
    src = folder / "Clip (2024).mkv"
    tones = "|".join(f"0.1*sin(2*PI*{110 * (k + 1)}*t)" for k in range(6))
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
        *[a for _ in range(2) for a in (
            "-f", "lavfi", "-i", f"aevalsrc=exprs={tones}:channel_layout=5.1:sample_rate=48000:"
            "duration=4")],
        *[a for f in (550, 660) for a in (
            "-f", "lavfi", "-i", f"sine=frequency={f}:sample_rate=48000:duration=4")],
        "-i", str(d / "sdh.srt"), "-i", str(d / "en.srt"),
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a", "-map", "4:a", "-map", "5",
        "-map", "6", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "log-level=error:keyint=48", "-c:a:0", "ac3", "-c:a:1", "ac3", "-c:a:2", "aac",
        "-c:a:3", "aac", "-ac:a:2", "2", "-ac:a:3", "2", "-c:s", "srt",
        *[a for i, lang in enumerate(("ger", "ger", "eng", "eng")) for a in (
            f"-metadata:s:a:{i}", f"language={lang}")],
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng",
        "-disposition:a:0", "visual_impaired", "-disposition:a:1", "0",
        "-disposition:a:2", "default", "-disposition:a:3", "comment",
        "-disposition:s:0", "hearing_impaired", "-disposition:s:1", "0", str(src))
    lib, work, original = _share(tmp_path / "run", src)
    record = {**_record(lib, work, original), "subtitleFiles": []}
    catalog = Catalog()
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="eac3", hls_subtitles=True,
                                          stereo_loudness=None, preferred_languages=("de",)))
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    vdir = Path(record["library"]["build"]["versionDir"])
    source = json.loads((Path(record["library"]["source"]["recordDir"]) / "source.json")
                        .read_text())
    package = json.loads((vdir / "package.json").read_text())
    assert [(a["sourceStreamIndex"], a["purpose"], a["default"])
            for a in package["renditions"]["audio"]] == [
        (1, "description", False), (2, "main", True), (3, "main", False),
        (4, "commentary", False)]
    surround = package["renditions"]["audioSurround"]
    assert [(a["sourceStreamIndex"], a["default"]) for a in surround] == [(2, True)]
    assert [(s["sourceStreamIndex"], s["purpose"]) for s in package["subtitles"]] == [
        (5, "sdh"), (6, "dialogue")]
    assert rec.deletion_gate([source["essence"]], package["essence"]) == []
    media = [hls.parse_attributes(line.split(":", 1)[1])
             for line in (vdir / "hls" / "master.m3u8").read_text().splitlines()
             if line.startswith("#EXT-X-MEDIA:")]
    assert [(m["GROUP-ID"], m["NAME"], m["DEFAULT"], m.get("AUTOSELECT"),
             m.get("CHARACTERISTICS")) for m in media] == [
        ("audio", "German", "YES", "YES", None),
        ("audio", "German · Audio description", "NO", "YES", hls.DESCRIBES_VIDEO),
        ("audio", "English", "NO", "YES", None),
        ("audio", "English · Commentary", "NO", None, None),
        ("audio-surround", "German 5.1", "YES", "YES", None),
        ("subs", "English", "NO", "YES", None),
        ("subs", "English · SDH", "NO", "YES", hls.SDH_CHARACTERISTICS)]
    _catalogs_part(Path(record["library"]["itemDir"]))
    _validate(lib)


def test_an_extra_on_an_hevc_ladder_lands_in_its_titles_extras(
    tmp_path: Path, clip: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, work = tmp_path / "library", tmp_path / "work"
    title_dir = lib / "movies" / ITEM[:2] / ITEM
    trailer = work / "extras" / "clip" / "trailer.mkv"
    trailer.parent.mkdir(parents=True)
    _ff("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=8",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=48",
        "-c:a", "aac", "-ac", "2", str(trailer))
    inbox = work / "inbox" / f"extra-{EXTRA}"
    inbox.mkdir(parents=True)
    _ff("-i", str(trailer), "-vf", "scale=426:240,setsar=1,format=yuv420p",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "log-level=error:keyint=48:min-keyint=48:scenecut=0", "-an", "-sn", "-dn",
        "-f", "matroska", str(inbox / "v1.mkv"))
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": EXTRA, "segmentSeconds": 6, "keyframes": "source",
        "timestampOffset": 0.0,
        "video": [{"id": "v0", "label": "source", "file": None, "mode": "copy", "encoder": "copy"},
                  {"id": "v1", "label": "240p", "file": "v1.mkv", "mode": "encode",
                   "encoder": "libx265"}]}))
    monkeypatch.setattr(extras, "_INBOX_ROOT", tmp_path / "packages" / "_inbox")
    record = {
        "id": EXTRA, "type": "extra", "parentId": ITEM, "parentType": "movie",
        "parentTitle": "Clip", "kind": "trailer", "title": "Trailer", "language": "zxx",
        "seasonNumber": None, "path": str(trailer), "state": "transcoded", "removedAt": None,
        "library": {
            "contract": 1, "itemDir": str(title_dir), "inboxDir": str(inbox),
            "stagingDir": str(work / "staging" / f"extra-{EXTRA}"),
            "extraDir": str(title_dir / "extras" / EXTRA), "recorded": False,
            "record": {"kind": "trailer", "title": "Trailer", "localizedTitles": {},
                       "language": "zxx", "seasonNumber": None, "origin": None,
                       "createdAt": "2026-10-06T08:00:00Z", "createdBy": "katalog-manager/api"},
            "original": {"name": "trailer.mkv", "sizeBytes": trailer.stat().st_size,
                         "qh1": rec.qh1(str(trailer))},
        },
    }
    catalog = Catalog()
    extras._process_extra(ClaimedExtra.from_json(EXTRA, record), {"extraId": EXTRA},
                          catalog, pk.PackageOptions(surround_codec="off"))  # type: ignore[arg-type]
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    xdir = title_dir / "extras" / EXTRA
    assert sorted(p.name for p in xdir.iterdir()) == [
        ".complete", "checksums.sha256", "extra.json", "hls", "package.json"]
    assert rec.chain_problems(str(xdir), "extra.json", rec.EXTRA_DIRS, full=True) == []
    package = json.loads((xdir / "package.json").read_text())
    assert [(v["id"], v["height"], v["codec"][:4]) for v in package["renditions"]["video"]] == [
        ("v0", 360, "hvc1"), ("v1", 240, "hvc1")]
    doc = json.loads((xdir / "extra.json").read_text())
    assert doc["language"] == "zxx" and doc["originalFiles"] == []
    assert doc["packagedFrom"][0]["fixity"] == {"qh1": rec.qh1(str(trailer))}
    assert not inbox.exists() and not (work / "staging" / f"extra-{EXTRA}").exists()
    assert catalog.handovers[0]["extraDir"] == str(xdir)

    _catalogs_part(title_dir)
    _validate(lib, extras=True)


def test_a_v2_run_that_meets_its_version_in_place_reports_it_again(
    tmp_path: Path, clip: Path,
) -> None:
    # The run renamed its version into place and died before the catalog
    # took it: the retry finds the version whole and hands it over as it is.
    lib, work, original = _share(tmp_path, clip)
    record = _record(lib, work, original)
    first = Catalog()
    worker._process_one(ClaimedItem.from_json(record), first,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="off"))
    vdir = Path(record["library"]["build"]["versionDir"])
    before = {p: p.stat().st_mtime_ns for p in vdir.rglob("*")}
    again = Catalog()
    worker._process_one(ClaimedItem.from_json(record), again,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="off"))
    assert [s for s, _ in again.written] == ["in_progress", "done"]
    assert again.handovers == first.handovers
    assert {p: p.stat().st_mtime_ns for p in vdir.rglob("*")} == before
    assert library.verify_chain(vdir, "version.json") is None
