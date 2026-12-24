"""Sound the transcoder left out of v0 (renditions.json's soundLeftOut): a
track of a cut file that ended before the cut. The kept tracks keep their own
language, marks, channels and source stream; a package without sound is made
only where the handoff names every sound track; the record says which streams
it has none of, and none of its renditions names one, which is what keeps the
original."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_library_real import (
    Catalog,
    _catalogs_part,
    _has_x265,
    _record,
    _share,
    _validate,
)
from test_package_real import (
    EXTRA,
    ITEM,
    _ExtrasCatalog,
    _ffmpeg_major,
    _master,
    _package,
    _package_extra,
)
from test_short_rendition import _probe, _Run, _stream, run

from packager import extras, worker
from packager import libv2_records as rec
from packager import packager as pk
from packager.katalog import ClaimedExtra, ClaimedItem
from packager.renditions import ContractError, resolve_inputs

__all__ = ["run"]          # test_short_rendition's fixture, used by name

REAL = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager"))
    or _ffmpeg_major() < 7 or not _has_x265(),
    reason="needs ffmpeg/ffprobe >= 7 with libx265 and shaka-packager on PATH",
)


# ------------------------------------------------------ reading the handoff

def _handoff(tmp_path: Path, **more: object) -> tuple[Path, Path]:
    inbox, original = tmp_path / "inbox", tmp_path / "film.mp4"
    inbox.mkdir()
    original.write_bytes(b"x")
    (inbox / "prepared.mkv").write_bytes(b"x")
    (inbox / "renditions.json").write_text(json.dumps(
        {"version": 1, "video": [{"id": "v0", "file": "prepared.mkv"}], **more}))
    return inbox, original


@pytest.mark.parametrize(("said", "read"), [
    ({}, ()), ({"soundLeftOut": []}, ()), ({"soundLeftOut": [3, 1, 3]}, (1, 3)),
], ids=["not said", "none", "some"])
def test_the_handoff_names_what_it_leaves_out(tmp_path: Path, said: dict, read: tuple) -> None:
    inbox, original = _handoff(tmp_path, **said)
    assert resolve_inputs(inbox, str(original)).sound_left_out == read


@pytest.mark.parametrize("said", [None, 1, "1", {"1": True}, [1.0], ["1"], [True], [1, None],
                                  [[1]]])
def test_anything_but_a_list_of_whole_numbers_is_refused(tmp_path: Path, said: object) -> None:
    inbox, original = _handoff(tmp_path, soundLeftOut=said)
    with pytest.raises(ContractError, match=r"soundLeftOut is not a list of stream numbers "
                                            r"\(.*\): re-encode it"):
        resolve_inputs(inbox, str(original))


# ------------------------------------------------------- against the original

def _sounds(*codecs: str) -> pk._Probe:
    """An original: its picture at stream 0, a sound track per codec, then a
    subtitle."""
    return _probe(sound=[{**_stream(i + 1, language=("eng", "ger", "fre")[i]), "codec_name": c}
                         for i, c in enumerate(codecs)])


def _v0(*codecs: str) -> pk._Probe:
    return _probe(sound=[{**_stream(i + 1), "codec_name": c} for i, c in enumerate(codecs)])


def _check(packaged: pk._Probe, original: pk._Probe | None, *left_out: int) -> None:
    pk._check_left_out(packaged, original, left_out, "re-encode it")


def test_v0_carries_the_others() -> None:
    _check(_v0("aac"), _sounds("aac", "aac"), 1)
    _check(_v0("aac"), _sounds("aac", "aac"), 2)
    _check(_v0("ac3"), _sounds("aac", "ac3"), 1)
    _check(_v0(), _sounds("aac", "aac"), 1, 2)          # every track: no sound


@pytest.mark.parametrize("index", [0, 3, 9, -1], ids=["picture", "subtitle", "none", "below"])
def test_a_stream_that_is_no_sound_of_the_original_is_refused(index: int) -> None:
    with pytest.raises(pk.PackageError, match=rf"soundLeftOut names stream {index}, no sound "
                                              r"track of the original: re-encode it"):
        _check(_v0("aac"), _sounds("aac", "aac"), 1, index)


@pytest.mark.parametrize(("v0", "left_out"), [
    (("aac", "aac"), (1,)),                     # it carries what it says it left out
    (("aac",), (1, 2)),                         # it says it left out what it carries
    (("aac",), (1,)),                           # one more is gone, unsaid
    (("ac3", "aac"), (1,)),                     # the others, in another order
], ids=["all carried", "carried and named", "one unsaid", "out of order"])
def test_v0_s_sound_has_to_be_the_others(v0: tuple, left_out: tuple) -> None:
    original = _sounds("aac", "aac", "ac3")
    if v0 == ("aac",) and left_out == (1, 2):
        original = _sounds("aac", "aac")
    with pytest.raises(pk.PackageError, match=r"v0's sound tracks are not the original's "
                                              r"without those the handoff leaves out"):
        _check(_v0(*v0), original, *left_out)


@pytest.mark.parametrize(("carried", "kept", "named", "codec", "refused"), [
    (2, 6, 2, "aac", True),       # the count of the named track, not of the kept
    (6, 2, 6, "aac", True),
    (6, 6, 6, "aac", False),
    (6, 2, 2, "aac", False),      # another layout than the cut file's start
    (6, 2, 6, "ac3", False),      # the named track with that count is no AAC
    (None, 6, 2, "aac", False), (2, None, 2, "aac", False), (2, 0, 2, "aac", False),
    (6, 2, None, "aac", False),
], ids=["fewer", "more", "alike", "no named track has it", "of another codec",
        "v0 says none", "the original says none", "a count of 0", "the named says none"])
def test_another_channel_count_that_is_a_named_track_s_is_refused(
        carried: int | None, kept: int | None, named: int | None, codec: str,
        refused: bool) -> None:
    original, v0 = _sounds(codec, "aac"), _v0("aac")
    original.audio[0]["channels"], original.audio[1]["channels"] = named, kept
    v0.audio[0]["channels"] = carried
    if not refused:
        _check(v0, original, 1)
        return
    with pytest.raises(pk.PackageError, match=r"v0's sound tracks are not the original's "
                                              r"without those the handoff leaves out"):
        _check(v0, original, 1)


def test_no_sound_with_a_track_unnamed_is_the_refusal_of_old() -> None:
    with pytest.raises(pk.PackageError, match=r"the package has no sound and its source has "
                                              r"\(English, German\): re-encode it"):
        _check(_v0(), _sounds("aac", "aac"), 1)


def test_without_an_original_to_hold_it_against_it_is_refused() -> None:
    with pytest.raises(pk.PackageError, match=r"v0 is no encode of an original that is there"):
        _check(_v0("aac"), None, 1)


def test_the_tracks_left_out_are_passed_over_in_matching() -> None:
    original = _sounds("aac", "aac", "aac").audio
    kept = _v0("aac").audio
    assert pk._source_ordinals(kept, original, (1,)) == [1]
    assert pk._source_ordinals(kept, original, (1, 2)) == [2]
    assert pk._source_ordinals(_v0("aac", "aac").audio, original, (2,)) == [0, 2]
    assert pk._source_ordinals(kept, original) == [0]


def test_the_kept_sound_is_held_against_its_own_track(run: _Run) -> None:
    probe = _probe(video=30, sound=[_stream(1, 2), _stream(2, 30)])
    run.holds(s0=30.0, s1=2.0, s2=30.0)
    assert run.check(probe, left_out=(1,), v0=30.0, a0=30.0) == []
    with pytest.raises(pk.PackageError, match=r"a0 \(English sound\) holds 2\.0 s of 30\.0 s"):
        run.again().check(probe, left_out=(1,), v0=30.0, a0=2.0)
    assert [index for index, _kind, _at in (d[:3] for d in run.decoded)] == [2]


def test_a_package_without_sound_is_held_to_the_picture_alone(run: _Run) -> None:
    probe = _probe(video=30, sound=[_stream(1, language="eng"), _stream(2, language="ger")])
    assert run.check(probe, sound=0, left_out=(1, 2), v0=30.0) == []
    with pytest.raises(pk.PackageError, match=r"the package has no sound"):
        run.again().check(probe, sound=0, left_out=(1,), v0=30.0)


# ------------------------------------------------------------ packaged for real

def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, stdin=subprocess.DEVNULL)


def _original(path: Path, *, first: str = "eng", second: str = "ger", channels: int = 6,
              described: bool = True) -> Path:
    """HEVC and two AAC tracks: the first, stream 1, an audio description in
    stereo (not `described`: a plain track); the second, stream 2, the main
    mix."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=6",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=48",
        "-c:a", "aac", "-ac:a:0", "2", "-ac:a:1", str(channels),
        "-metadata:s:a:0", f"language={first}",
        "-metadata:s:a:0", f"title={'Described' if described else 'Second mix'}",
        "-metadata:s:a:1", f"language={second}", "-metadata:s:a:1", "title=Main mix",
        "-disposition:a:0", "visual_impaired" if described else "0",
        "-disposition:a:1", "default", str(path))
    return path


def _encode(original: Path, inbox: Path, *without: int, **more: object) -> Path:
    """The handoff: v0 the original's streams but `without`, and what `more`
    says in renditions.json."""
    inbox.mkdir(parents=True, exist_ok=True)
    _ff("-i", str(original), "-map", "0",
        *(a for i in without for a in ("-map", f"-0:{i}")),
        "-c", "copy", str(inbox / "prepared.mkv"))
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "segmentSeconds": 6,
        "source": {"sizeBytes": original.stat().st_size, "qh1": rec.qh1(str(original))},
        "video": [{"id": "v0", "file": "prepared.mkv", "encoder": "libx265"}], **more}))
    return inbox


def _audio(manifest: dict, key: str = "audio") -> list[tuple]:
    return [(a["idx"], a.get("ordinal"), a["language"], a["title"],
             a.get("visualImpaired", False)) for a in manifest["renditions"][key]]


LANGUAGES = [{"kind": "audio", "ordinal": 0, "language": "fre"},
             {"kind": "audio", "ordinal": 1, "language": "spa"}]


@REAL
@pytest.mark.parametrize(("item", "language"), [({"track_languages": LANGUAGES}, "spa"),
                                                ({}, "ger")], ids=["the catalog's", "its tag"])
def test_a_kept_track_has_its_own_language_and_marks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, item: dict, language: str) -> None:
    src = _original(tmp_path / "film.mkv")
    inbox = _encode(src, tmp_path / "inbox", 1, soundLeftOut=[1])
    manifest, root = _package(tmp_path, monkeypatch, src, inbox, item=item,
                              surround_codec="eac3")
    assert _audio(manifest) == [(0, 1, language, "Main mix", False)]
    assert _audio(manifest, "audioSurround") == [(0, 1, language, "Main mix", False)]
    heard = [attrs["LANGUAGE"] for tag, attrs, _ in _master(root)
             if tag == "#EXT-X-MEDIA" and attrs["TYPE"] == "AUDIO"]
    assert heard == [pk._lang_key(language)] * 2


@REAL
def test_without_the_key_a_package_is_as_it_was(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _original(tmp_path / "film.mkv")
    inbox = _encode(src, tmp_path / "inbox")
    manifest, _root = _package(tmp_path, monkeypatch, src, inbox,
                               item={"track_languages": LANGUAGES}, surround_codec="off")
    assert _audio(manifest) == [(0, None, "fre", "Described", True),
                                (1, None, "spa", "Main mix", False)]


@REAL
@pytest.mark.parametrize(("without", "said", "why"), [
    ((1, 2), None, r"the package has no sound and its source has \(English, German\)"),
    ((1, 2), [1], r"the package has no sound and its source has \(English, German\)"),
    ((1, 2), [], r"the package has no sound and its source has \(English, German\)"),
    ((1, 2), [1, 2, 3], r"soundLeftOut names stream 3, no sound track of the original"),
    ((1, 2), "all", r"soundLeftOut is not a list of stream numbers"),
    ((), [1], r"v0's sound tracks are not the original's without those"),
    ((2,), [1], r"v0's sound tracks are not the original's without those"),  # 2 channels, not 6
], ids=["not said", "one of two", "none named", "no such stream", "no list", "still there",
        "the other is gone"])
def test_a_package_does_not_lose_sound_unsaid(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, without: tuple, said: object,
        why: str) -> None:
    src = _original(tmp_path / "film.mkv")
    more = {} if said is None else {"soundLeftOut": said}
    inbox = _encode(src, tmp_path / "inbox", *without, **more)
    with pytest.raises((pk.PackageError, ContractError), match=why):
        _package(tmp_path, monkeypatch, src, inbox)
    assert not (tmp_path / "packages" / "movies" / ITEM[:2] / ITEM / "manifest.json").exists()


@REAL
@pytest.mark.parametrize(("without", "said", "status", "tail"), [
    ((1,), [1], "done", " sound_left_out=stream1"),
    ((), [1], "failed", "the handoff leaves out (2 against 1): package the extra again "
                        "(packageExtra)"),
    ((), "all", "failed", 'soundLeftOut is not a list of stream numbers ("all"): package the '
                          "extra again (packageExtra)"),
], ids=["left out", "still there", "no list"])
def test_an_extra_s_handoff_is_held_like_a_title_s(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, without: tuple, said: object,
        status: str, tail: str) -> None:
    src = _original(tmp_path / "film.mkv")
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "packages")
    work = tmp_path / "packages" / "_inbox"
    _encode(src, work / f"extra-{EXTRA}", *without, soundLeftOut=said)
    monkeypatch.setattr(extras, "_INBOX_ROOT", work)
    catalog = _ExtrasCatalog(ClaimedExtra(id=EXTRA, parent_id=ITEM, kind="trailer",
                                          title="Trailer", path=str(src), state="transcoded"))
    _package_extra(catalog)
    got, more = catalog.steps[-1]
    assert got == status, catalog.steps
    assert str(more.get("details") or more.get("error")).endswith(tail), more


@REAL
def test_a_subtitle_has_the_catalog_s_language_when_sound_is_left_out(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog counts the original's subtitle tracks; v0 lacks the first
    of them here, and a sound track."""
    sound = _original(tmp_path / "sound.mkv")
    text = tmp_path / "text.srt"
    text.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello.\n")
    src = tmp_path / "film.mkv"
    _ff("-i", str(sound), "-i", str(text), "-i", str(text), "-map", "0", "-map", "1",
        "-map", "2", "-c", "copy", "-c:s:0", "ass", "-c:s:1", "srt",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=ger", str(src))
    inbox = _encode(src, tmp_path / "inbox", 1, 3, soundLeftOut=[1])
    manifest, _root = _package(
        tmp_path, monkeypatch, src, inbox, surround_codec="off",
        item={"track_languages": [{"kind": "subtitle", "ordinal": 1, "language": "fre"}]})
    assert [s["language"] for s in manifest["subtitles"]] == ["fre"]


def _library_run(tmp_path: Path, src: Path, without: tuple, left_out: list,
                 languages: list | None = None) -> tuple[dict, dict, Path]:
    """One v2 run of `src` through the worker, of a handoff whose v0 lacks
    `without`: the source record, the package record, the record itself."""
    lib, work, original = _share(tmp_path / "run", src)
    (original.parent / "Clip (2024).de.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHallo.\n")
    record = _record(lib, work, original)
    record["durationMs"] = 6_000
    record["library"]["build"]["segments"] = []
    if languages:
        record["trackLanguages"] = languages
    _encode(original, Path(record["library"]["inboxDir"]), *without, soundLeftOut=left_out)
    catalog = Catalog()
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="eac3", hls_subtitles=True))
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    named = ",".join(f"stream{i}" for i in left_out)
    assert catalog.written[-1][1]["details"].endswith(f" sound_left_out={named}")
    vdir = Path(record["library"]["build"]["versionDir"])
    source = json.loads((Path(record["library"]["source"]["recordDir"]) / "source.json")
                        .read_text())
    _catalogs_part(Path(record["library"]["itemDir"]))
    _validate(lib)
    return source, json.loads((vdir / "package.json").read_text()), vdir


def _streams_of(package: dict) -> list[tuple]:
    ren = package["renditions"]
    return [(a["language"], a["title"], a["purpose"], a["sourceStreamIndex"],
             a["sourceChannels"])
            for a in [*ren["audio"], *ren.get("audioSurround", [])]]


def _tracks_lost(vdir: Path) -> set[str]:
    """The sound tracks the whole deletion gate names as lost by deleting the
    original of one run's version."""
    [source] = (vdir.parent.parent / "sources").iterdir()
    package = json.loads((vdir / "package.json").read_text())
    standing = rec.package_standing(
        package, (vdir / ".complete").read_text(), rec.sha_file(str(vdir / "package.json")),
        rec.sha_file(str(vdir / "checksums.sha256")))
    gate = rec.version_gate(
        json.loads((vdir / "version.json").read_text()),
        [json.loads((source / "source.json").read_text())], package, standing, [package],
        [json.loads((source / "ffprobe.json").read_text())])
    return {key for key in gate if key.startswith("audioTrack:")}


@REAL
def test_the_record_names_the_kept_track_s_own_stream(tmp_path: Path) -> None:
    src = _original(tmp_path / "clip" / "incoming" / "Clip (2024)" / "Clip (2024).mkv")
    source, package, vdir = _library_run(tmp_path, src, (1,), [1], LANGUAGES)
    assert "audioTrack:1" in _tracks_lost(vdir)
    assert _streams_of(package) == [("spa", "Main mix", "main", 2, 6)] * 2
    assert package["fidelity"]["droppedSourceStreams"] == [1]
    assert package["fidelity"]["lossless"] is False
    assert [loss["detail"] for loss in package["fidelity"]["losses"]
            if loss["kind"] == "audio-dropped"] == ["1 of 2 audio track(s) not packaged"]
    # The source's own word of the track that is gone, English, is none of
    # the package's.
    assert "en" in source["essence"]["audioLanguages"]
    assert "en" not in package["essence"]["audioLanguages"]


@REAL
def test_a_track_left_out_beside_one_like_it_has_no_rendition(tmp_path: Path) -> None:
    """Of one language and as many channels as the track that is kept, so that
    the two records' essences tell nothing apart: what keeps the original is
    that no rendition is of the left-out stream."""
    src = _original(tmp_path / "clip" / "incoming" / "Clip (2024)" / "Clip (2024).mkv",
                    first="ger", second="ger", channels=2, described=False)
    source, package, vdir = _library_run(tmp_path, src, (1,), [1])
    for key in ("audioLanguages", "maxAudioChannels"):
        assert package["essence"][key] == source["essence"][key], key
    assert _tracks_lost(vdir) == {"audioTrack:1"}
    assert {a[3] for a in _streams_of(package)} == {2}
    assert package["fidelity"]["droppedSourceStreams"] == [1]


@REAL
def test_a_package_without_sound_of_a_title_left_without(tmp_path: Path) -> None:
    src = _original(tmp_path / "clip" / "incoming" / "Clip (2024)" / "Clip (2024).mkv")
    source, package, vdir = _library_run(tmp_path, src, (1, 2), [1, 2])
    assert package["renditions"]["audio"] == []
    assert "audioSurround" not in package["renditions"]
    assert package["hls"]["audioGroups"] == []
    assert "TYPE=AUDIO" not in (vdir / "hls" / "master.m3u8").read_text()
    assert package["durationMs"] == pytest.approx(6000, abs=100)
    assert package["fidelity"]["droppedSourceStreams"] == [1, 2]
    assert [loss["detail"] for loss in package["fidelity"]["losses"]
            if loss["kind"] == "audio-dropped"] == ["2 of 2 audio track(s) not packaged"]
    assert {"de", "en"} <= set(source["essence"]["audioLanguages"])
    assert source["essence"]["maxAudioChannels"] == 6
    assert not package["essence"].get("audioLanguages")
    assert not package["essence"].get("maxAudioChannels")
    assert _tracks_lost(vdir) == {"audioTrack:1", "audioTrack:2"}
