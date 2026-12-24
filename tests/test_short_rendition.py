"""A rendition the transcoder hands over short is not done: v0 and the sound it
carries are held against the original, every lower rung against v0, and a
healthy film whose lengths differ is packaged all the same."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_half_a_film import _lists, _playlists, _stream
from test_library_modes_real import NAME, NEXT_VERSION, VERSION, Tree, _go, _has_x265, clip
from test_library_real import Catalog
from test_package_real import ITEM, _ffmpeg_major, _package

from packager import packager as pk
from packager.machine import NotReady
from packager.renditions import PackageInputs, VideoInput, resolve_inputs

__all__ = ["clip"]          # the module's fixture, used by name

REAL = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager"))
    or _ffmpeg_major() < 7,
    reason="needs ffmpeg/ffprobe >= 7 and shaka-packager on PATH",
)


# ------------------------------------------------- what the packets cover

def _cover(*packets: tuple, zero: float = 0.0, recording: bool = False) -> dict[int, float]:
    lines = [f"stream_index={i}|pts_time={t}|duration_time={d}|flags={f[0] if f else 'K_'}\n"
             for i, t, d, *f in packets]
    return pk._covered(lines, zero, recording=recording)


def _second(index: int, *times: float) -> list[tuple]:
    return [(index, t, 1.0) for t in times]


def test_a_stream_covers_from_its_first_packet_to_the_start_of_its_last() -> None:
    """The last picture's own length is not counted: an encode need not keep
    a picture that is held at the end."""
    assert _cover((0, 0.0, 1.0), (0, 1.0, 1.0), (0, 2.0, 10.0)) == {0: 2.0}


def test_a_hole_counts_for_nothing() -> None:
    assert _cover(*_second(0, 0, 1, 2, 10, 11, 12)) == {0: 4.0}


def test_pictures_out_of_their_order_are_one_part() -> None:
    assert _cover(*_second(0, 0, 4, 2, 1, 3, 5)) == {0: 5.0}
    assert _cover(*_second(0, 0, 3, 4, 2, 1)) == {0: 4.0}           # parts that grow into one


def test_a_clock_that_begins_again_counts_each_time_once() -> None:
    """Two recordings behind each other: hours apart the parts add up, over the
    same times they count once. Never more than a decode holds."""
    later_first = _second(0, 3600, 3601, 3602, 0, 1, 2)
    assert _cover(*later_first) == {0: 4.0}
    assert _cover(*_second(0, 0, 1, 2, 3, 0, 1, 2, 3)) == {0: 3.0}


def test_what_lies_before_the_zero_is_out_but_for_a_clock_that_began_again() -> None:
    assert _cover(*_second(0, 0, 1, 2, 3, 4), zero=2.0) == {0: 2.0}
    assert _cover(*_second(0, 3600, 3601, 3602, 0, 1, 2), zero=3600.0) == {0: 2.0}
    assert _cover(*_second(0, 3600, 3601, 3602, 0, 1, 2), zero=3600.0,
                  recording=True) == {0: 4.0}


def test_a_stream_is_covered_from_its_first_key_packet() -> None:
    packets = [(0, t, 1.0, f) for t, f in [(0, "__"), (1, "__"), (2, "K__"), (3, "__")]]
    assert _cover(*packets) == {0: 1.0}


@pytest.mark.parametrize("flags", ["_D_", "__C"], ids=["to-discard", "corrupt"])
def test_a_packet_a_decode_need_not_keep_counts_for_nothing(flags: str) -> None:
    """What an edit list cuts off the end, and what arrived damaged."""
    packets = [(0, t, 1.0, f) for t, f in [(0, "K__"), (1, "___"), (2, flags), (3, flags)]]
    assert _cover(*packets) == {0: 1.0}


def test_a_packet_without_a_time_to_show_it_at_counts_by_the_one_to_decode_it_at() -> None:
    lines = [f"stream_index=0|pts_time=N/A|dts_time={t}.000000|duration_time=1.000000\n"
             for t in range(4)]
    assert pk._covered([*lines, "stream_index=N/A\n", "\n"], 0.0) == {0: 3.0}


def test_the_listing_asks_for_both_times(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def run(args, **kwargs):
        asked.extend(args)
        return subprocess.CompletedProcess(args, 0, None, "")

    monkeypatch.setattr(subprocess, "run", run)
    pk._source_packets(tmp_path / "film.avi", 0.0, pk._covered)
    assert "packet=stream_index,pts_time,dts_time,duration_time,flags" in asked


# ------------------------------------------------- against the original

def _probe(*, video: object = None, sound: list | None = None, whole: float = 30.0,
           container: str = "matroska,webm", start: float = 0.0) -> pk._Probe:
    return pk._Probe(container=container, duration_ms=int(whole * 1000),
                     video=_stream(0, video, start=f"{start:.6f}"),
                     audio=sound if sound is not None else [_stream(1, start=f"{start:.6f}")],
                     subtitles=[], video_index=0, start_time=start)


class _Run:
    """One run's check: the original's probe and packets, the playlists."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hls, self.original = tmp_path / "hls", tmp_path / "film.mkv"
        self.prepared = tmp_path / "prepared.mkv"
        self.original.write_bytes(b"x")
        self.mp = monkeypatch
        self.zeros: list[float] = []          # one for each read of the original's packets

    def holds(self, **covered: float) -> None:
        """The original's packets cover so many seconds of stream s<n>."""
        def packets(path: Path, zero: float, of=None):
            assert path == self.original
            self.zeros.append(zero)
            return {int(name[1:]): seconds for name, seconds in covered.items()}

        self.mp.setattr(pk, "_source_packets", packets)

    def check(self, probe: pk._Probe, *, said: object = None, own: bool = True,
              timeline: str = "keep", offset: float = 0.0, sound: int = 1,
              remedy: str = "re-encode it", **playlists: float) -> None:
        def probed(path: Path) -> pk._Probe:
            if not path.exists():
                raise subprocess.CalledProcessError(1, "ffprobe", stderr="No such file")
            return probe

        self.mp.setattr(pk, "_ffprobe", probed)
        _playlists(self.hls, **playlists)
        top = SimpleNamespace(
            rung=SimpleNamespace(id="v0", path=self.prepared if own else self.original,
                                 timeline=timeline),
            probe=SimpleNamespace(audio=[{}] * sound))
        videos = [top, *(SimpleNamespace(rung=SimpleNamespace(id=name, path=self.prepared))
                         for name in playlists if name.startswith("v") and name != "v0")]
        audio = [{"id": name, "idx": int(name[1:])} for name in playlists if name[0] in "as"]
        contract = {"source": {"durationMs": said}} if said is not None else {}
        inputs = PackageInputs(video=[VideoInput("v0", top.rung.path)], kind="contract",
                               timestamp_offset=offset, contract=contract)
        pk._check_against_original(self.hls, videos, audio, inputs, self.original, remedy)


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(tmp_path, monkeypatch)


def test_a_best_rendition_shorter_than_the_original_is_refused(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    with pytest.raises(pk.PackageError) as refused:
        run.check(_probe(), v0=15.0, a0=30.0)
    assert str(refused.value) == ("the package is shorter than its source: v0 holds 15.0 s of "
                                  "30.0 s: re-encode it")


def test_sound_shorter_than_the_original_is_refused(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0, s2=30.0)
    probe = _probe(sound=[_stream(1, 30), _stream(2, 30)])
    with pytest.raises(pk.PackageError, match="a1 holds 15.0 s of 30.0 s: package the extra"):
        run.check(probe, sound=2, remedy="package the extra again (packageExtra)",
                  v0=30.0, a0=30.0, a1=15.0)


def test_a_surround_companion_is_held_against_its_track(run: _Run) -> None:
    run.holds(s0=30.0, s1=10.0, s2=30.0)
    probe = _probe(sound=[_stream(1), _stream(2)])
    with pytest.raises(pk.PackageError, match="s1 holds 10.0 s of 30.0 s"):
        run.check(probe, sound=2, v0=30.0, a0=10.0, s1=10.0)


@pytest.mark.parametrize(("probe", "said", "playlists"), [
    (_probe(video=30), 40.0, {"v0": 29.2, "a0": 40.0}),           # the picture's own length
    (_probe(), 30.0, {"v0": 29.2, "a0": 29.9}),                   # renditions.json's
    (_probe(), None, {"v0": 29.2, "a0": 29.9}),                   # the file's
    (_probe(video=30, start=5.0), None, {"v0": 25.0, "a0": 25.0}),     # late: before the zero
    (_probe(whole=45), 30.0, {"v0": 30.0, "a0": 30.0}),           # renditions.json before the probe
], ids=["picture", "said", "probed", "late", "said-first"])
def test_renditions_as_long_as_the_original_says_cost_no_read(
    run: _Run, probe: pk._Probe, said: float | None, playlists: dict[str, float],
) -> None:
    run.holds()
    offset = -5.0 if probe.start_time else 0.0
    if probe.start_time:                                          # the package's 0 is 10 s in
        offset = -10.0
    run.check(probe, said=None if said is None else int(said * 1000), offset=offset, **playlists)
    assert run.zeros == []


@pytest.mark.parametrize("probe", [
    _probe(),                                            # the length is the sound's
    _probe(video=45),                                    # a header that names too long a length
    _probe(whole=0),                                     # or none
], ids=["sounds-length", "wrong-length", "no-length"])
def test_a_healthy_film_that_says_a_longer_length_is_packaged(run: _Run, probe: pk._Probe) -> None:
    run.holds(s0=20.0, s1=45.0)
    run.check(probe, said=45_000 if probe.duration_ms else None, v0=20.0, a0=45.0)
    assert len(run.zeros) == 1                           # read once, for picture and sound


def test_a_recording_is_read_whatever_length_it_names(run: _Run) -> None:
    """Its length counts from its first time to its last: a clock that began
    again makes it short."""
    run.holds(s0=40.0, s1=40.0)
    with pytest.raises(pk.PackageError, match="v0 holds 30.0 s of 40.0 s"):
        run.check(_probe(video=20, whole=20, container="mpegts"), said=20_000, v0=30.0, a0=40.0)


@pytest.mark.parametrize("said", [0, -1, True, "30000", float("nan"), float("inf"), None])
def test_a_length_renditions_json_can_t_mean_is_the_probe_s(run: _Run, said: object) -> None:
    run.holds(s0=30.0, s1=30.0)
    assert pk._named_seconds({"durationMs": said}) is None
    with pytest.raises(pk.PackageError, match="v0 holds 15.0 s"):
        run.check(_probe(whole=30), said=said, v0=15.0, a0=30.0)


@pytest.mark.parametrize(("timeline", "offset", "zero"), [
    ("keep", 0.0, 0.0), ("keep", -1.4, 1.4), ("offset", -1.4, 1.4), ("normalize", -1.4, 3.0),
], ids=["kept", "shifted", "original", "older-transcoder"])
def test_the_original_counts_from_the_package_s_zero(
    run: _Run, timeline: str, offset: float, zero: float,
) -> None:
    """With renditions.json, where it puts the original; without, from the
    original's first picture."""
    run.holds(s0=20.0, s1=20.0)
    run.check(_probe(start=3.0), timeline=timeline, offset=offset, v0=20.0, a0=20.0)
    assert run.zeros == [pytest.approx(zero)]


def test_a_long_film_may_lack_more(run: _Run) -> None:
    run.holds(s0=36000.0, s1=36000.0)
    run.check(_probe(video=36000, whole=36000), v0=35993.0, a0=36000.0)
    shutil.rmtree(run.hls)
    with pytest.raises(pk.PackageError, match="v0 holds"):
        run.check(_probe(video=36000, whole=36000), v0=35992.0, a0=36000.0)


def test_a_film_whose_packets_tell_no_length_is_packaged(run: _Run) -> None:
    run.holds(s0=0.0)
    run.check(_probe(), v0=15.0, a0=15.0)


def test_another_number_of_sound_tracks_is_not_compared(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    run.check(_probe(video=30), sound=2, v0=30.0, a0=5.0, a1=5.0)
    assert run.zeros == []


def test_the_original_as_v0_is_not_held_against_itself(run: _Run) -> None:
    """_check_lengths has it: v0 is its own file."""
    run.mp.setattr(pk, "_is_there", lambda *a: pytest.fail("the original is not looked at"))
    run.check(_probe(), own=False, v0=15.0, v1=15.0, a0=15.0)


def test_a_lower_rung_shorter_than_v0_is_refused(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    with pytest.raises(pk.PackageError, match="v1 holds 15.0 s of 30.0 s: re-encode it"):
        run.check(_probe(video=30), v0=30.0, v1=15.0, a0=30.0)


@pytest.mark.parametrize("own", [True, False], ids=["encoded", "copy"])
def test_a_lower_rung_that_holds_the_original_s_picture_is_packaged(run: _Run, own: bool) -> None:
    """A copy can hold more than a decode of it: what a cut left before its
    first picture."""
    run.holds(s0=28.0, s1=30.0)
    run.check(_probe(video=30), own=own, v0=30.0, v1=28.0, a0=30.0)


def test_a_lower_rung_nothing_can_tell_of_is_refused_only_beside_an_encode(run: _Run) -> None:
    run.holds()
    run.check(_probe(video=30), own=False, v0=30.0, v1=15.0)
    shutil.rmtree(run.hls)
    with pytest.raises(pk.PackageError, match="v1 holds 15.0 s of 30.0 s"):
        run.check(_probe(video=30), v0=30.0, v1=15.0, a0=30.0)


def test_without_the_original_only_a_lower_rung_can_be_told(run: _Run) -> None:
    run.original.unlink()
    run.check(_probe(), said=30_000, v0=15.0, a0=15.0)
    shutil.rmtree(run.hls)
    with pytest.raises(pk.PackageError, match="v1 holds 15.0 s of 30.0 s"):
        run.check(_probe(), said=30_000, v0=30.0, v1=15.0, a0=30.0)


def test_an_original_that_can_t_be_probed_is_not_compared(run: _Run) -> None:
    tries: list[Path] = []

    def fails(path: Path):
        tries.append(path)
        raise subprocess.CalledProcessError(1, "ffprobe", stderr="Invalid data")

    probe = _probe()
    run.holds()
    _playlists(run.hls, v0=15.0)
    run.mp.setattr(pk, "_ffprobe", fails)
    videos = [SimpleNamespace(rung=SimpleNamespace(id="v0", path=run.prepared, timeline="keep"),
                              probe=probe)]
    pk._check_against_original(run.hls, videos, [], PackageInputs(video=[], kind="prepared"),
                               run.original, "re-encode it")
    assert tries == [run.original] * 2 and run.zeros == []


def test_packets_that_can_t_be_listed_are_not_compared(run: _Run) -> None:
    def fails(path: Path, zero: float, of=None):
        raise pk._ToolFailed("the source's packets can't be read", "Invalid data")

    run.mp.setattr(pk, "_source_packets", fails)
    run.check(_probe(), v0=15.0, a0=15.0)


def test_a_short_rendition_of_an_original_the_storage_fails_is_waited_for(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    run.mp.setattr(pk, "storage_fails", lambda path: f"Input/output error: {path}")
    with pytest.raises(NotReady, match="shorter than its source"):
        run.check(_probe(video=30), v0=15.0, a0=30.0)


def test_the_listing_of_a_healthy_film_is_read_in_the_packager_s_own_run(
    run: _Run,
) -> None:
    """The real reader: ffprobe's listing into a file, covered from the zero."""
    _lists(run.mp, "".join(f"stream_index={i}|pts_time={t}|duration_time=1.0|flags=K_\n"
                           for i, last in ((0, 20), (1, 45)) for t in range(last)))
    run.check(_probe(whole=45), v0=20.0, a0=45.0)
    shutil.rmtree(run.hls)
    with pytest.raises(pk.PackageError, match="v0 holds 15.0 s of 19.0 s"):
        run.check(_probe(whole=45), v0=15.0, a0=45.0)


# ------------------------------------------------- the whole run

def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True)


def _source(path: Path, picture: int = 30, sound: int = 30) -> None:
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={picture}",
        "-f", "lavfi", "-i", f"sine=duration={sound}:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac", str(path))


def _handoff(tmp_path: Path, src: Path, *, contract: bool = True, top: int | None = None,
             lower: int | None = None, said: bool = True) -> Path:
    """What a transcoder hands over of `src`: v0 and a lower rung, each cut
    after so many seconds (None: whole)."""
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    common = ["-c:v", "libx264", "-preset", "ultrafast", "-enc_time_base:v", "demux",
              "-force_key_frames", "expr:gte(t,n_forced*6)", "-f", "matroska"]
    _ff("-i", str(src), *([] if top is None else ["-t", str(top)]), "-map", "0:v", "-map", "0:a",
        *common, "-c:a", "copy", str(inbox / "prepared.mkv"))
    if not contract:
        return inbox
    _ff("-i", str(src), *([] if lower is None else ["-t", str(lower)]), "-map", "0:v", "-vf",
        "scale=160:90", "-an", *common, str(inbox / "v1.mkv"))
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": ITEM, "segmentSeconds": 6, "timestampOffset": 0.0,
        "source": {"durationMs": 30_000} if said else {},
        "video": [{"id": "v0", "file": "prepared.mkv", "encoder": "libx264"},
                  {"id": "v1", "file": "v1.mkv", "encoder": "libx264"}],
    }))
    return inbox


@REAL
@pytest.mark.parametrize(("how", "names"), [
    ({"contract": False, "top": 15}, "v0"),
    ({"top": 15, "lower": 15}, "v0"),
    ({"top": 15, "lower": 15, "said": False}, "v0"),
    ({"lower": 15}, "v1"),
], ids=["no-contract", "both-rungs", "older-transcoder", "lower-rung"])
def test_a_handoff_cut_short_is_not_packaged(
    how: dict, names: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src)
    inbox = _handoff(tmp_path, src, **how)
    with pytest.raises(pk.PackageError, match=rf"{names} holds 1\d\.\d s of (29\.9|30\.0) s"):
        _package(tmp_path, monkeypatch, src, inbox)
    item = tmp_path / "packages" / "movies" / ITEM[:2] / ITEM
    assert not (item / ".complete").exists() and (item / ".failed").exists()


@REAL
@pytest.mark.parametrize(("picture", "sound"), [(30, 40), (30, 12)],
                         ids=["sound-longer", "sound-shorter"])
def test_a_whole_handoff_of_a_film_whose_lengths_differ_is_packaged(
    picture: int, sound: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src, picture, sound)
    manifest, root = _package(tmp_path, monkeypatch, src, _handoff(tmp_path, src))
    assert (root / ".complete").exists() and len(manifest["renditions"]["video"]) == 2


@REAL
def test_a_whole_handoff_without_a_contract_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src, 30, 40)
    _package(tmp_path, monkeypatch, src, _handoff(tmp_path, src, contract=False))


@REAL
def test_an_extra_s_short_handoff_names_what_packages_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src)
    inbox = _handoff(tmp_path, src, top=15, lower=15)
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "packages")
    (tmp_path / "packages").mkdir()
    with pytest.raises(pk.PackageError, match=r"v0 holds .*: package the extra again"):
        pk.package_item(ITEM, str(src), "extra", inputs=resolve_inputs(inbox, str(src)),
                        trickplay=False)


@REAL
@pytest.mark.skipif(not _has_x265(), reason="needs libx265")
@pytest.mark.parametrize("mode", ["add", "repackage"])
def test_a_library_run_of_a_short_handoff_leaves_the_record_as_it_was(
    mode: str, tmp_path: Path, clip: Path,
) -> None:
    """An add, and a further version: the step fails, nothing goes into the
    title's record and the handoff stays."""
    t = Tree(tmp_path, clip)
    first = t.version_dir()
    _go(t.record("takein" if mode == "add" else "establish"), Catalog())
    version = VERSION if mode == "add" else NEXT_VERSION
    body = t.record(mode, version=version, path=first / NAME, copies=True)
    inbox = Path(body["library"]["inboxDir"])
    inbox.mkdir(parents=True)
    _ff("-i", str(first / NAME), "-t", "6", "-map", "0:v", "-map", "0:a", "-c:v", "libx265",
        "-preset", "ultrafast", "-x265-params", "log-level=error", "-c:a", "copy",
        "-f", "matroska", str(inbox / "prepared.mkv"))
    before = sorted(p.relative_to(t.item_dir) for p in t.item_dir.rglob("*"))
    catalog = Catalog()
    _go(body, catalog)
    assert [s for s, _ in catalog.written] == ["in_progress", "failed"], catalog.written
    assert "v0 holds 6.0 s of 12.0 s: re-encode it" in catalog.written[-1][1]["error"]
    assert sorted(p.relative_to(t.item_dir) for p in t.item_dir.rglob("*")) == before
    assert (inbox / "prepared.mkv").exists() and catalog.handovers == []
    assert not (t.work / "staging" / version).exists()
