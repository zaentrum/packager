"""A rendition the transcoder hands over short is not done: v0 and the sound it
carries are held against the original, every lower rung against v0. Where the
original itself gives nothing after a rendition's end, the package is done and
says what is not in it; a healthy film whose lengths differ is packaged all the
same."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs
from test_half_a_film import _lists, _playlists, _stream
from test_library_modes_real import NAME, NEXT_VERSION, VERSION, Tree, _go, _has_x265, clip
from test_library_real import Catalog
from test_package_real import ITEM, _ffmpeg_major, _package

from packager import packager as pk
from packager import worker
from packager.machine import NotReady
from packager.renditions import PackageInputs, VideoInput, resolve_inputs

__all__ = ["clip"]          # the module's fixture, used by name

REAL = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager"))
    or _ffmpeg_major() < 7,
    reason="needs ffmpeg/ffprobe >= 7 and shaka-packager on PATH",
)


# ------------------------------------------------- where the packets end

def _ends(*packets: tuple, zero: float = 0.0, recording: bool = False) -> dict[int, float]:
    lines = [f"stream_index={i}|pts_time={t}|flags={f[0] if f else 'K_'}\n"
             for i, t, *f in packets]
    return pk._reach(lines, zero, recording=recording)


def _at(*times: float, index: int = 0) -> list[tuple]:
    return [(index, t) for t in times]


def test_a_stream_ends_at_the_start_of_its_last_packet() -> None:
    """The last picture's own length is not counted: an encode need not keep
    a picture that is held at the end."""
    assert _ends(*_at(0, 1, 2), *_at(0, 7, index=1)) == {0: 2.0, 1: 7.0}


def test_a_hole_before_the_end_counts() -> None:
    """A rendition keeps it, so it has to reach past it."""
    assert _ends(*_at(0, 1, 2, 10, 40, 41)) == {0: 41.0}


@pytest.mark.parametrize("recording", [False, True], ids=["file", "recording"])
def test_pictures_out_of_their_order_are_one_part(recording: bool) -> None:
    """A recording's parts are told by the times to decode at, which only
    rise; by their own where there are none, over the little they reorder."""
    lines = [f"stream_index=0|pts_time={shown}|dts_time={at}|flags=K_\n"
             for at, shown in enumerate((0, 4, 2, 1, 3, 5))]
    assert pk._reach(lines, 0.0, recording=recording) == {0: 5.0}
    assert _ends(*_at(0, 0.16, 0.08, 0.04, 0.12, 0.2), recording=recording) == {0: 0.2}


def test_a_recording_loses_only_the_gaps_ffmpeg_closes() -> None:
    """Gaps of 5 and of 10 s stay in what ffmpeg makes of it, one of 12 s it
    takes for a new clock."""
    packets = _at(0, 5, 15, 27, 28)
    assert _ends(*packets, recording=True) == {0: 16.0}
    assert _ends(*packets) == {0: 28.0}                        # any other file keeps them all


def test_a_recording_whose_clock_began_again_counts_both_parts() -> None:
    packets = _at(3600, 3601, 3602, 0, 1, 2)
    assert _ends(*packets, zero=3600.0, recording=True) == {0: 4.0}
    assert _ends(*packets, zero=3600.0) == {0: 2.0}


@pytest.mark.parametrize("fall", [2, 8, 10, 15])
def test_a_clock_that_falls_back_begins_a_part_however_little(fall: int) -> None:
    """Recordings joined to one file: all of each is encoded, also where their
    times run over one another, or are the same."""
    packets = _at(*range(100, 111), *range(110 - fall, 121 - fall), *range(120 - fall, 131 - fall))
    assert _ends(*packets, zero=100.0, recording=True) == {0: 30.0}


def test_a_later_part_counts_whole_though_it_starts_before_the_zero() -> None:
    packets = _at(*range(5000, 5011), *range(4990, 5021))
    assert _ends(*packets, zero=5000.0, recording=True) == {0: 40.0}


def test_times_that_shift_a_little_back_are_one_part() -> None:
    packets = _at(0, 1, 2, 1.5, 2.5, 3.5)
    assert _ends(*packets, recording=True) == {0: 3.5}


@pytest.mark.parametrize("recording", [False, True], ids=["file", "recording"])
def test_the_end_is_counted_from_the_package_s_zero(recording: bool) -> None:
    """What starts after the zero starts there in the package too."""
    assert _ends(*_at(0, 1, 2, 3, 4), zero=2.0, recording=recording) == {0: 2.0}
    assert _ends(*_at(5, 6, 7), recording=recording) == {0: 7.0}


def test_a_stream_counts_from_its_first_key_packet() -> None:
    assert _ends((0, 0, "__"), (0, 1, "__"), (1, 0, "K_"), (1, 1, "__")) == {1: 1.0}


@pytest.mark.parametrize("flags", ["_D_", "__C"], ids=["to-discard", "corrupt"])
def test_a_packet_a_decode_need_not_keep_counts_for_nothing(flags: str) -> None:
    """What an edit list cuts off the end, and what arrived damaged."""
    assert _ends((0, 0, "K__"), (0, 1, "___"), (0, 2, flags), (0, 3, flags)) == {0: 1.0}


def test_a_packet_without_a_time_to_show_it_at_counts_by_the_one_to_decode_it_at() -> None:
    lines = [f"stream_index=0|pts_time=N/A|dts_time={t}.000000\n" for t in range(4)]
    assert pk._reach([*lines, "stream_index=N/A\n", "\n"], 0.0) == {0: 3.0}


def test_the_listing_asks_for_both_times(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def run(args, **kwargs):
        asked.extend(args)
        return subprocess.CompletedProcess(args, 0, None, "")

    monkeypatch.setattr(subprocess, "run", run)
    pk._source_packets(tmp_path / "film.avi", 0.0, pk._reach)
    assert "packet=stream_index,pts_time,dts_time,duration_time,flags,codec_type" in asked


# ------------------------------------------------- the two reads of a tail

def _says(monkeypatch: pytest.MonkeyPatch, stdout: str) -> list[list[str]]:
    asked: list[list[str]] = []

    def run(args, **kwargs):
        asked.append([str(a) for a in args])
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    return asked


def test_where_a_package_s_rendition_ends_is_read_off_its_last_packets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    playlist = tmp_path / "playlist.m3u8"
    playlist.write_text('#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n'
                        + "".join(f"#EXTINF:6.000,\nseg-{n}.m4s\n" for n in range(1, 8))
                        + "#EXT-X-ENDLIST\n")
    for name in ("init.mp4", *(f"seg-{n}.m4s" for n in range(1, 8))):
        (tmp_path / name).touch()
    asked = _says(monkeypatch, "pts_time=38.96|dts_time=38.88\npts_time=39.00|dts_time=38.92\n\n")
    assert pk._packaged_reach(playlist, 33.1) == 39.0
    # The init section and the last segments, joined: no seek, no whole read.
    assert asked[0][-1] == "concat:" + "|".join(
        str(tmp_path / name) for name in ("init.mp4", *(f"seg-{n}.m4s" for n in range(3, 8))))
    _says(monkeypatch, "")
    assert pk._packaged_reach(playlist, 33.1) == 33.1
    # A listed segment that is gone: the swap refuses that package by name.
    (tmp_path / "seg-5.m4s").unlink()
    asked = _says(monkeypatch, "pts_time=39.00|dts_time=38.92\n")
    assert pk._packaged_reach(playlist, 33.1) == 33.1 and not asked


@pytest.mark.parametrize("recording", [False, True], ids=["file", "recording"])
def test_the_decode_of_a_tail(
    recording: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One frame is enough; a recording is read from its start, as a seek in
    it may land in another clock."""
    asked = _says(monkeypatch, "#tb 0: 1/25\n0, 1, 1, 1, 115200, 0x0\n")
    assert pk._decodes_from(tmp_path / "f.mkv", 2, "a", 39.0, recording=recording)
    args = asked[0]
    assert (args.index("-ss") > args.index("-i")) is recording
    assert args[args.index("-ss") + 1] == "39.000"
    assert args[args.index("-map") + 1] == "0:2" and "-frames:a" in args
    assert args[args.index("-max_error_rate") + 1] == "1"      # what can't be decoded is no failure
    _says(monkeypatch, "#tb 0: 1/25\n")
    assert not pk._decodes_from(tmp_path / "f.mkv", 0, "v", 39.0, recording=recording)


# ------------------------------------------------- against the original

def _probe(*, video: object = None, sound: list | None = None, whole: float = 30.0,
           container: str = "matroska,webm", start: float = 0.0) -> pk._Probe:
    return pk._Probe(container=container, duration_ms=int(whole * 1000),
                     video=_stream(0, video, start=f"{start:.6f}"),
                     audio=sound if sound is not None else [_stream(1, start=f"{start:.6f}")],
                     subtitles=[], video_index=0, start_time=start)


class _Run:
    """One run's check: the original's probe, packets and decode, and the
    package's playlists and packets."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hls, self.original = tmp_path / "hls", tmp_path / "film.mkv"
        self.prepared = tmp_path / "prepared.mkv"
        self.original.write_bytes(b"x")
        self.mp = monkeypatch
        self.zeros: list[float] = []          # one for each read of the original's packets
        self.decoded: list[tuple] = []        # one for each decode of a tail
        self.reach: dict[int, float] = {}
        self.decodable: dict[int, float] = {}
        self.ends: dict[str, float] = {}      # a rendition's last packet, past its playlist

    def holds(self, **ends: float) -> None:
        """The original's packets of stream s<n> end so many seconds in, and
        they all decode."""
        self.reach = {int(name[1:]): seconds for name, seconds in ends.items()}
        self.decodable = dict(self.reach)

    def check(self, probe: pk._Probe, *, said: object = None, own: bool = True,
              timeline: str = "keep", offset: float = 0.0, sound: int = 1,
              remedy: str = "re-encode it", left_out: tuple[int, ...] = (),
              **playlists: float) -> list:
        def probed(path: Path) -> pk._Probe:
            return probe

        def packets(path: Path, zero: float, of=None):
            assert path == self.original
            self.zeros.append(zero)
            return dict(self.reach)

        def decodes(path: Path, index: int, kind: str, seconds: float, *, recording: bool):
            assert path == self.original
            self.decoded.append((index, kind, round(seconds, 2), recording))
            return seconds < self.decodable.get(index, 0.0)

        for name, fake in (("_ffprobe", probed), ("_source_packets", packets),
                           ("_decodes_from", decodes)):
            if not hasattr(getattr(pk, name), "faked_by_the_test"):
                self.mp.setattr(pk, name, fake)
        self.mp.setattr(pk, "_packaged_reach",
                        lambda playlist, seconds: self.ends.get(playlist.parent.name, seconds))
        _playlists(self.hls, **playlists)

        def staged(name: str, path: Path, tracks: int) -> SimpleNamespace:
            return SimpleNamespace(
                rung=SimpleNamespace(id=name, path=path, timeline=timeline),
                probe=SimpleNamespace(video={"height": 180 if name == "v0" else 90},
                                      audio=[{}] * tracks))

        top = staged("v0", self.prepared if own else self.original, sound)
        videos = [top, *(staged(name, self.prepared, 0)
                         for name in playlists if name.startswith("v") and name != "v0")]
        audio = [{"id": name, "idx": int(name[1:]), "language": "ger" if name[1:] == "1" else "eng",
                  **({"mode": "copy"} if name[0] == "s" else {})}
                 for name in playlists if name[0] in "as"]
        contract = {"source": {"durationMs": said}} if said is not None else {}
        inputs = PackageInputs(video=[VideoInput("v0", top.rung.path)], kind="contract",
                               timestamp_offset=offset, contract=contract,
                               sound_left_out=left_out)
        return pk._check_against_original(self.hls, videos, audio, inputs, self.original, remedy)

    def fake(self, name: str, replacement) -> None:
        """Replace one of the reads before check() does."""
        replacement.faked_by_the_test = True
        self.mp.setattr(pk, name, replacement)

    def again(self) -> _Run:
        shutil.rmtree(self.hls)
        return self


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(tmp_path, monkeypatch)


def test_a_best_rendition_shorter_than_the_original_is_refused(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    with pytest.raises(pk.PackageError) as refused:
        run.check(_probe(), v0=15.0, a0=30.0)
    assert str(refused.value) == ("the package is shorter than its source: v0 (180p) holds 15.0 s "
                                  "of 30.0 s: re-encode it")
    assert refused.value.reason_code == "not-whole"
    assert run.decoded == [(0, "v", 16.0, False)]          # from where it ends


@pytest.mark.parametrize("short", [28.9, 28.0])
def test_more_than_a_second_short_is_refused(run: _Run, short: float) -> None:
    run.holds(s0=30.0, s1=30.0)
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 2"):
        run.check(_probe(video=30), v0=short, a0=30.0)


def test_sound_shorter_than_the_original_is_refused(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0, s2=30.0)
    probe = _probe(sound=[_stream(1, 30), _stream(2, 30)])
    with pytest.raises(pk.PackageError,
                       match=r"a1 \(German sound\) holds 15.0 s of 30.0 s: package the extra"):
        run.check(probe, sound=2, remedy="package the extra again (packageExtra)",
                  v0=30.0, a0=30.0, a1=15.0)


def test_a_surround_companion_is_held_against_its_track(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0, s2=30.0)
    probe = _probe(sound=[_stream(1, 30), _stream(2, 30)])
    with pytest.raises(pk.PackageError, match=r"s1 \(German 5.1 sound\) holds 10.0 s of 30.0 s"):
        run.check(probe, sound=2, v0=30.0, a0=30.0, a1=30.0, s1=10.0)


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
    offset = -10.0 if probe.start_time else 0.0                   # the package's 0 is 10 s in
    assert run.check(probe, said=None if said is None else int(said * 1000), offset=offset,
                     **playlists) == []
    assert run.zeros == [] and run.decoded == []


@pytest.mark.parametrize("probe", [
    _probe(),                                            # the length is the sound's
    _probe(video=45),                                    # a header that names too long a length
    _probe(whole=0),                                     # or none
], ids=["sounds-length", "wrong-length", "no-length"])
def test_a_healthy_film_that_says_a_longer_length_is_packaged(run: _Run, probe: pk._Probe) -> None:
    run.holds(s0=20.0, s1=45.0)
    assert run.check(probe, said=45_000 if probe.duration_ms else None, v0=20.0, a0=45.0) == []
    assert len(run.zeros) == 1 and run.decoded == []     # one listing for picture and sound


def test_a_hole_in_the_original_excuses_no_missing_end(run: _Run) -> None:
    """A drop-out every few seconds, and a handoff that stops at 65 of 90."""
    run.holds(s0=89.0, s1=89.0)
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 65.0 s of 89.0 s"):
        run.check(_probe(video=90, whole=90), v0=65.0, a0=65.0)


def test_a_playlist_that_says_less_than_its_segments_hold_is_read(run: _Run) -> None:
    run.holds(s0=39.0, s1=40.0)
    run.ends = {"v0": 39.0}
    assert run.check(_probe(video=40, whole=40), v0=33.1, a0=40.0) == []
    assert run.decoded == []


def test_an_end_that_can_t_be_decoded_is_the_file_s(run: _Run) -> None:
    """The last packets are there and nothing comes out of them: another
    encode would give the same. The package is done and says what it lacks."""
    run.holds(s0=40.0, s1=40.0)
    run.decodable = {0: 38.0, 1: 38.0}
    probe = _probe(video=40, sound=[_stream(1, 40)], whole=40)
    lost = run.check(probe, v0=38.0, a0=38.0)
    assert [name for name, _ in lost] == ["v0:38.0/40.0s", "a0:38.0/40.0s"]
    assert lost[0][1] == {"kind": "other", "sourceStreamIndex": 0, "detail":
                          "the end of the original can't be decoded: v0 (180p) holds 38.0 s of "
                          "40.0 s"}
    assert lost[1][1]["sourceStreamIndex"] == 1
    assert run.decoded == [(0, "v", 39.0, False), (1, "a", 39.0, False)]


@pytest.mark.parametrize(("container", "start", "timeline", "offset", "at"), [
    ("matroska,webm", 0.0, "keep", -1.4, 16.0 + 1.4),
    ("matroska,webm", 1.0, "normalize", 0.0, 16.0 + 2.0),
    ("mpegts", 3600.0, "offset", -3600.0, 16.0),
    ("mpeg", 3600.0, "offset", -3600.0, 16.0),
], ids=["shifted", "older-transcoder", "ts", "mpg"])
def test_the_tail_is_decoded_from_where_the_rendition_ends(
    run: _Run, container: str, start: float, timeline: str, offset: float, at: float,
) -> None:
    """In the original's own time: the package's 0 may lie after its start."""
    run.holds(s0=30.0, s1=30.0)
    probe = _probe(video=30, container=container, start=start)
    if timeline == "normalize":
        probe.video["start_time"] = f"{start + 2.0:.6f}"
    with pytest.raises(pk.PackageError, match="v0"):
        run.check(probe, timeline=timeline, offset=offset, v0=15.0, a0=30.0)
    assert run.decoded == [(0, "v", pytest.approx(at), container.startswith("mpeg"))]


@pytest.mark.parametrize(("container", "recording"), [
    ("mpegts", True), ("mpeg", True), ("matroska,webm", False),
], ids=["ts", "mpg", "mkv"])
def test_a_recording_is_read_whatever_length_it_names(
    run: _Run, container: str, recording: bool,
) -> None:
    """Its length counts from its first time to its last: a clock that began
    again makes it short."""
    asked: list[bool] = []

    def packets(path: Path, zero: float, of=None):
        asked.append(of.keywords["recording"])
        return {0: 40.0, 1: 40.0}

    run.fake("_source_packets", packets)
    run.decodable = {0: 40.0}
    probe = _probe(video=20, whole=20, container=container)
    if recording:
        with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 30.0 s of 40.0 s"):
            run.check(probe, said=20_000, v0=30.0, a0=40.0)
    else:
        run.check(probe, said=20_000, v0=30.0, a0=40.0)
    assert asked == ([True] if recording else [])


@pytest.mark.parametrize("said", [0, -1, True, "30000", float("nan"), float("inf"), None])
def test_a_length_renditions_json_can_t_mean_is_the_probe_s(run: _Run, said: object) -> None:
    run.holds(s0=30.0, s1=30.0)
    assert pk._named_seconds({"durationMs": said}) is None
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 15.0 s"):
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
    probe = _probe(video=36000, whole=36000)
    run.check(probe, v0=35993.0, a0=36000.0)
    with pytest.raises(pk.PackageError, match="v0"):
        run.again().check(probe, v0=35992.0, a0=36000.0)


@pytest.mark.parametrize("why", [
    "its packets tell no length", "they can't be listed",
])
def test_where_the_packets_tell_nothing_the_decode_does(run: _Run, why: str) -> None:
    def fails(path: Path, zero: float, of=None):
        if why == "its packets tell no length":
            return {}
        raise pk._ToolFailed("the source's packets can't be read", "Invalid data")

    run.fake("_source_packets", fails)
    probe = _probe(video=30)
    run.decodable = {0: 30.0}
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 15.0 s of 30.0 s"):
        run.check(probe, v0=15.0, a0=30.0)
    run.decodable = {}
    assert [n for n, _ in run.again().check(probe, v0=15.0, a0=30.0)] == ["v0:15.0/30.0s"]


def test_nothing_says_how_long_and_something_comes_after(run: _Run) -> None:
    run.holds()
    run.decodable = {0: 30.0}
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 15.0 s of more"):
        run.check(_probe(whole=0, sound=[]), sound=0, v0=15.0)
    run.decodable = {}
    assert run.again().check(_probe(whole=0, sound=[]), sound=0, v0=15.0) == []


def _too_slow(run: _Run, read: str) -> list[int]:
    """`read` runs out of its time whenever it is made; counts the tries."""
    tries: list[int] = []

    def slow(*args, **kwargs):
        tries.append(1)
        raise subprocess.TimeoutExpired(["ffprobe"], 3600)

    run.holds(s0=30.0, s1=30.0)
    if read == "listing":           # the real reader, its ffprobe out of time
        real = pk._source_packets
        run.fake("_source_packets", lambda path, zero, of=None: real(path, zero, of))
        run.mp.setattr(pk, "run_tool", slow)
    else:
        run.fake(read, slow)
    return tries


@pytest.mark.parametrize("read", ["listing", "_decodes_from", "_ffprobe"],
                         ids=["listing", "decode", "probe"])
def test_a_read_that_runs_out_of_its_time_is_made_once_in_a_run(run: _Run, read: str) -> None:
    tries = _too_slow(run, read)
    with pytest.raises(NotReady, match="check the original and its storage") as waited:
        run.check(_probe(video=30), v0=15.0, a0=30.0)
    assert waited.value.slow and not waited.value.limited and len(tries) == 1


def test_the_package_s_own_read_that_runs_out_of_its_time_is_made_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tries: list[int] = []

    def slow(args, **kwargs):
        tries.append(1)
        raise subprocess.TimeoutExpired(args, 3600)

    playlist = tmp_path / "playlist.m3u8"
    playlist.write_text('#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6.0,\nseg-1.m4s\n')
    (tmp_path / "init.mp4").touch()
    (tmp_path / "seg-1.m4s").touch()
    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(NotReady, match="own rendition") as waited:
        pk._packaged_reach(playlist, 6.0)
    assert waited.value.slow and len(tries) == 1


def test_a_title_is_run_three_times_for_a_read_out_of_time_and_then_fails(run: _Run) -> None:
    """Every such run is hours: two waits, and then the step says what to do."""
    tries = _too_slow(run, "_decodes_from")
    consumer = SimpleNamespace(commit=lambda **kwargs: None, seek=lambda *args: None)
    stop = SimpleNamespace(wait=lambda *args: False, is_set=lambda: False)
    messages = worker.Messages(consumer, stop, "packager")
    msg = SimpleNamespace(partition=lambda: 0, offset=lambda: 1, value=lambda: b"x",
                          topic=lambda: "t")
    runs: list[int] = []
    failed: list[str] = []

    def work() -> None:
        runs.append(1)
        run.again() if len(runs) > 1 else None
        run.check(_probe(video=30), v0=15.0, a0=30.0)

    while not failed and len(runs) < 20:
        messages.handle(msg, work, lambda reason, *, reason_code: failed.append(reason))
    assert len(runs) == 3 and len(tries) == 3
    assert "check the original and its storage" in failed[0]


def test_a_storage_that_is_away_is_waited_for_without_a_count(run: _Run) -> None:
    """A read out of its time where the original can't be read either."""
    _too_slow(run, "_decodes_from")
    run.mp.setattr(pk, "storage_fails", lambda path: f"Input/output error: {path}")
    with pytest.raises(NotReady, match="Input/output error") as waited:
        run.check(_probe(video=30), v0=15.0, a0=30.0)
    assert not waited.value.slow and waited.value.still()


def test_a_decode_that_fails_on_the_file_refuses_and_says_so(run: _Run) -> None:
    def fails(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg", stderr="Invalid data found")

    run.holds(s0=30.0, s1=30.0)
    run.fake("_decodes_from", fails)
    with pytest.raises(pk.PackageError, match=r"v0 .*30.0 s \(and the original can't be read "
                                              r"there: .*Invalid data found\): re-encode it"):
        run.check(_probe(video=30), v0=15.0, a0=30.0)


def test_a_decode_the_storage_fails_is_waited_for(run: _Run) -> None:
    def fails(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg", stderr="Input/output error")

    run.holds(s0=30.0, s1=30.0)
    run.fake("_decodes_from", fails)
    with pytest.raises(NotReady, match="Input/output error"):
        run.check(_probe(video=30), v0=15.0, a0=30.0)


@pytest.mark.parametrize(("tracks", "original"), [(2, 1), (1, 2)], ids=["more", "fewer"])
def test_another_number_of_sound_tracks_is_not_compared(
    run: _Run, tracks: int, original: int,
) -> None:
    run.holds(s0=30.0, s1=30.0, s2=30.0)
    probe = _probe(video=30, sound=[_stream(i + 1) for i in range(original)])
    with capture_logs() as logs:
        assert run.check(probe, sound=tracks, v0=30.0,
                         **{f"a{i}": 5.0 for i in range(tracks)}) == []
    assert run.zeros == []
    assert any("another number of sound tracks" in e.get("reason", "") for e in logs)


@pytest.mark.parametrize(("tags", "named"), [
    (("eng", "ger"), "English, German"), (("und", None), "untagged, untagged"),
], ids=["tagged", "untagged"])
def test_a_handoff_without_the_original_s_sound_is_refused(
    run: _Run, tags: tuple, named: str,
) -> None:
    probe = _probe(video=30, sound=[_stream(i + 1, language=t) if t else _stream(i + 1)
                                    for i, t in enumerate(tags)])
    with pytest.raises(pk.PackageError, match=r"the package has no sound and its source has "
                                              rf"\({named}\): re-encode it"):
        run.check(probe, sound=0, v0=30.0)


def test_the_original_as_v0_is_not_held_against_itself(run: _Run) -> None:
    """_check_lengths has it: v0 is its own file."""
    run.fake("_ffprobe", lambda path: pytest.fail("the original is not looked at"))
    assert run.check(_probe(), own=False, v0=15.0, v1=15.0, a0=15.0) == []


@pytest.mark.parametrize("own", [True, False], ids=["encoded", "copy"])
def test_a_lower_rung_shorter_than_v0_is_refused(run: _Run, own: bool) -> None:
    run.holds(s0=30.0, s1=30.0)
    with pytest.raises(pk.PackageError,
                       match=r"v1 \(90p\) holds 28.0 s of 30.0 s: re-encode it"):
        run.check(_probe(video=30), own=own, v0=30.0, v1=28.0, a0=30.0)


def test_every_lower_rung_is_held(run: _Run) -> None:
    """v1 ends where nothing more can be decoded; v2 is short."""
    run.holds(s0=30.0, s1=30.0)
    run.decodable = {0: 28.0}
    with pytest.raises(pk.PackageError, match=r"v2 \(90p\) holds 15.0 s of 30.0 s"):
        run.check(_probe(video=30), own=False, v0=30.0, v1=28.0, v2=15.0)


def test_a_lower_rung_is_held_against_where_v0_s_packets_end(run: _Run) -> None:
    """A variable frame rate: v0's playlist says less than its segments hold,
    and a lower rung as long as that sum lacks the rest."""
    run.holds(s0=39.0, s1=40.0)
    run.ends = {"v0": 39.0}
    probe = _probe(video=40, whole=40)
    with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 33.0 s of 39.0 s"):
        run.check(probe, v0=33.0, v1=33.0, a0=40.0)
    # A lower rung whose playlist alone says less is not looked at further.
    run.ends = {"v0": 39.0, "v1": 39.0}
    assert run.again().check(probe, v0=33.0, v1=20.0, a0=40.0) == []


def test_a_stream_is_decoded_once_for_the_rungs_that_end_together(run: _Run) -> None:
    """A recording is decoded from its start: once is enough where nothing
    comes out."""
    run.holds(s0=30.0, s1=30.0)
    run.decodable = {0: 15.0, 1: 20.0}
    probe = _probe(video=30, container="mpegts")
    lost = run.check(probe, v0=20.0, v1=14.5, v2=14.45, a0=20.0)
    assert [name.split(":")[0] for name, _ in lost] == ["v0", "a0", "v1", "v2"]
    # v1 ends clearly before v0 and is looked at from there; v2 ends with v1.
    assert [(index, at) for index, _, at, _ in run.decoded] == [(0, 21.0), (1, 21.0), (0, 15.5)]


def test_a_lower_rung_is_held_against_v0_and_nothing_longer(run: _Run) -> None:
    run.holds(s0=30.0, s1=40.0)
    probe = _probe(video=30, whole=40)
    assert run.check(probe, v0=30.0, v1=30.0, a0=40.0) == []
    assert run.decoded == [] and run.zeros == []
    with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 15.0 s of 30.0 s"):
        run.again().check(probe, v0=30.0, v1=15.0, a0=40.0)


def test_a_lower_rung_is_not_excused_by_what_the_original_covers(run: _Run) -> None:
    """The original's packets may end before v0 does: v0 is what counts."""
    run.holds(s0=28.0, s1=30.0)
    run.decodable = {0: 30.0}
    with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 28.0 s of 30.0 s"):
        run.check(_probe(video=30), v0=30.0, v1=28.0, a0=30.0)


def test_a_lower_rung_that_ends_where_nothing_more_can_be_decoded_is_the_file_s(
    run: _Run,
) -> None:
    """A copy as v0 keeps packets an encode can make nothing of."""
    run.holds(s0=30.0, s1=30.0)
    run.decodable = {0: 28.0}
    lost = run.check(_probe(video=30), own=False, v0=30.0, v1=28.0)
    assert [name for name, _ in lost] == ["v1:28.0/30.0s"]


def test_without_a_probe_of_the_original_a_short_lower_rung_is_refused(run: _Run) -> None:
    def fails(path: Path):
        tries.append(path)
        raise subprocess.CalledProcessError(1, "ffprobe", stderr="Invalid data")

    tries: list[Path] = []
    run.fake("_ffprobe", fails)
    assert run.check(_probe(), v0=15.0, a0=15.0) == []          # nothing to hold v0 against
    assert tries == [run.original] * 2
    for own in (True, False):
        with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 15.0 s of 30.0 s"):
            run.again().check(_probe(), own=own, v0=30.0, v1=15.0, a0=30.0)
    # By its playlist's sum too, as nothing can be decoded.
    run.ends = {"v1": 30.0}
    with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 28.0 s of 30.0 s"):
        run.again().check(_probe(), own=False, v0=30.0, v1=28.0)
    # And by where its packets end, where the sums are alike.
    run.ends = {"v0": 39.0}
    with pytest.raises(pk.PackageError, match=r"v1 \(90p\) holds 33.0 s of 39.0 s"):
        run.again().check(_probe(), own=False, v0=33.0, v1=33.0)
    # v0 is the measure, not the longest rung.
    run.ends = {}
    assert run.again().check(_probe(), own=False, v0=30.0, v1=40.0, v2=30.0) == []


def test_a_short_rendition_of_an_original_the_storage_fails_is_waited_for(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    run.mp.setattr(pk, "storage_fails", lambda path: f"Input/output error: {path}")
    with pytest.raises(NotReady, match="shorter than its source"):
        run.check(_probe(video=30), v0=15.0, a0=30.0)


def test_nothing_is_the_file_s_end_while_the_storage_fails(run: _Run) -> None:
    run.holds(s0=30.0, s1=30.0)
    run.decodable = {}
    run.mp.setattr(pk, "storage_fails", lambda path: f"Input/output error: {path}")
    with pytest.raises(NotReady, match="can't be read where a rendition ends"):
        run.check(_probe(video=30), v0=15.0, a0=30.0)


def test_the_listing_of_a_film_is_read_in_the_packager_s_own_run(run: _Run) -> None:
    """The real reader: ffprobe's listing into a file, its ends from the zero."""
    real = pk._source_packets
    _lists(run.mp, "".join(f"stream_index={i}|pts_time={t}|duration_time=1.0|flags=K_\n"
                           for i, last in ((0, 20), (1, 45)) for t in range(last)))
    run.fake("_source_packets", lambda path, zero, of=None: real(path, zero, of))
    assert run.check(_probe(whole=45), v0=20.0, a0=45.0) == []
    run.decodable = {0: 19.0}
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 15.0 s of 19.0 s"):
        run.again().check(_probe(whole=45), v0=15.0, a0=45.0)


# ------------------------------------------------- the whole run

def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True)


def _source(path: Path, picture: int = 30, sound: int = 30, *, holes: bool = False) -> None:
    """A film; with `holes`, a second of picture and sound missing every three."""
    drop = ["-vf", "select='gte(mod(t,3),1)'", "-af", "aselect='gte(mod(t,3),1)'",
            "-fps_mode", "passthrough"] if holes else []
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={picture}",
        "-f", "lavfi", "-i", f"sine=duration={sound}:sample_rate=48000", *drop,
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac", str(path))


def _spoil(src: Path, start: float) -> None:
    """Make every picture from `start` s on impossible to decode, its packet
    left where it is: its length in an MP4 that no sample has."""
    listed = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                             "packet=pts_time,pos", "-of", "json", str(src)],
                            check=True, stdout=subprocess.PIPE).stdout
    data = bytearray(src.read_bytes())
    for packet in json.loads(listed)["packets"]:
        if float(packet["pts_time"]) >= start:
            data[int(packet["pos"]):int(packet["pos"]) + 4] = b"\xff\xff\xff\xff"
    src.write_bytes(bytes(data))


def _handoff(tmp_path: Path, src: Path, *, contract: bool = True, top: int | None = None,
             lower: int | None = None, said: bool = True) -> Path:
    """What a transcoder hands over of `src`: v0 and a lower rung, each cut
    after so many seconds (None: whole)."""
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    common = ["-c:v", "libx264", "-preset", "ultrafast", "-enc_time_base:v", "demux",
              "-force_key_frames", "expr:gte(t,n_forced*6)", "-f", "matroska"]
    _ff("-i", str(src), *([] if top is None else ["-t", str(top)]), "-map", "0:v", "-map", "0:a?",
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


def _refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, src: Path, inbox: Path,
             match: str) -> None:
    with pytest.raises(pk.PackageError, match=match):
        _package(tmp_path, monkeypatch, src, inbox)
    item = tmp_path / "packages" / "movies" / ITEM[:2] / ITEM
    assert not (item / ".complete").exists() and (item / ".failed").exists()


@REAL
@pytest.mark.parametrize(("how", "names"), [
    ({"contract": False, "top": 15}, r"v0 \(180p\)"),
    ({"top": 15, "lower": 15}, r"v0 \(180p\)"),
    ({"top": 15, "lower": 15, "said": False}, r"v0 \(180p\)"),
    ({"lower": 15}, r"v1 \(90p\)"),
], ids=["no-contract", "both-rungs", "older-transcoder", "lower-rung"])
def test_a_handoff_cut_short_is_not_packaged(
    how: dict, names: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src)
    _refused(tmp_path, monkeypatch, src, _handoff(tmp_path, src, **how),
             rf"{names} holds 1\d\.\d s of (29\.9|30\.0) s")


@REAL
@pytest.mark.parametrize("ext", ["ts", "vob"])
@pytest.mark.parametrize("cut", [None, 35, 58], ids=["whole", "cut-at-35", "cut-at-58"])
def test_two_recordings_joined_to_one_file(
    ext: str, cut: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Byte for byte, so the clock starts over halfway: all 60 s are the film."""
    part = tmp_path / f"part.{ext}"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=30",
        "-f", "lavfi", "-i", "sine=duration=30:sample_rate=48000",
        "-c:v", "mpeg2video", "-q:v", "3", "-c:a", "mp2", str(part))
    src = tmp_path / f"film.{ext}"
    src.write_bytes(part.read_bytes() * 2)
    inbox = _handoff(tmp_path, src, contract=False, top=cut)
    if cut is None:
        _package(tmp_path, monkeypatch, src, inbox)
    else:
        _refused(tmp_path, monkeypatch, src, inbox,
                 rf"v0 \(180p\) holds {cut}\.\d s of (59|60)\.\d s")


@REAL
@pytest.mark.parametrize("ext", ["mkv", "ts"])
@pytest.mark.parametrize("cut", [None, 20], ids=["whole", "cut-at-20"])
def test_a_film_with_holes(
    ext: str, cut: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whole, it is packaged; cut, the holes before the cut excuse nothing."""
    src = tmp_path / f"film.{ext}"
    _source(src, holes=True)
    inbox = _handoff(tmp_path, src, contract=False, top=cut)
    if cut is None:
        _package(tmp_path, monkeypatch, src, inbox)
    else:
        _refused(tmp_path, monkeypatch, src, inbox, r"v0 \(180p\) holds (19|20)\.\d s of 29\.\d s")


@REAL
def test_a_film_whose_end_can_t_be_decoded_is_packaged_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mp4"
    _source(src)
    _spoil(src, 26.0)
    inbox = _handoff(tmp_path, src)                          # as much as any encode gets
    with capture_logs() as logs:
        _, root = _package(tmp_path, monkeypatch, src, inbox)
    assert (root / ".complete").exists()
    unread = [e["rendition"] for e in logs if e["event"] == "packager.lengths.unreadable_end"]
    assert unread == ["v0"]


@REAL
def test_a_handoff_without_the_sound_is_not_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    _source(src)
    inbox = _handoff(tmp_path, src, contract=False)
    _ff("-i", str(src), "-map", "0:v", "-c", "copy", "-f", "matroska", str(inbox / "prepared.mkv"))
    _refused(tmp_path, monkeypatch, src, inbox, "the package has no sound and its source has")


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
    # The last segments alone give the latest packet's time in the package.
    for name, seconds in (("v0", picture), ("a0", sound)):
        last = pk._packaged_reach(root / "hls" / name / "playlist.m3u8", 0.0)
        assert last == pytest.approx(seconds, abs=0.2), name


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
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds .*: package the extra again"):
        pk.package_item(ITEM, str(src), "extra", inputs=resolve_inputs(inbox, str(src)),
                        trickplay=False)


def _library_run(mode: str, tmp_path: Path, clip: Path) -> tuple:
    """A run of `mode` over a handoff that stops at 6 s of 12."""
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
    return t, version, inbox, before, catalog


@REAL
@pytest.mark.skipif(not _has_x265(), reason="needs libx265")
@pytest.mark.parametrize("mode", ["add", "repackage"])
def test_a_library_run_of_a_short_handoff_leaves_the_record_as_it_was(
    mode: str, tmp_path: Path, clip: Path,
) -> None:
    """An add, and a further version: the step fails, nothing goes into the
    title's record and the handoff stays."""
    t, version, inbox, before, catalog = _library_run(mode, tmp_path, clip)
    assert [s for s, _ in catalog.written] == ["in_progress", "failed"], catalog.written
    assert "v0 (360p) holds 6.0 s of 12.0 s: re-encode it" in catalog.written[-1][1]["error"]
    assert sorted(p.relative_to(t.item_dir) for p in t.item_dir.rglob("*")) == before
    assert (inbox / "prepared.mkv").exists() and catalog.handovers == []
    assert not (t.work / "staging" / version).exists()


@REAL
@pytest.mark.skipif(not _has_x265(), reason="needs libx265")
def test_the_record_of_a_package_names_the_end_it_lacks(
    tmp_path: Path, clip: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where nothing decodes past a rendition's end, the version's package.json
    lists it among what the package lost, and so do the step's details."""
    monkeypatch.setattr(pk, "_decodes_from", lambda *a, **k: False)
    t, version, _, _, catalog = _library_run("add", tmp_path, clip)
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    details = catalog.written[-1][1]["details"]
    assert " end_missing=v0:6.0/12.0s,a0:6.0/12.0s,a1:6.0/12.0s" in details
    record = json.loads((t.version_dir(version) / "package.json").read_text())
    assert record["fidelity"]["lossless"] is False
    ends = [x for x in record["fidelity"]["losses"] if "can't be decoded" in x["detail"]]
    assert [x["sourceStreamIndex"] for x in ends] == [0, 1, 2]
    assert ends[1]["detail"].endswith("a0 (English sound) holds 6.0 s of 12.0 s")
