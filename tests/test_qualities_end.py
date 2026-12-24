"""All qualities of a title end together, and a picture held for long is missed
where a quality lacks it, though an MP4 itself says its pictures are shorter
than they are shown."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_half_a_film import REAL, _stream
from test_healthy_lengths import HELD, _ff, _film, _handoff
from test_package_real import _package
from test_short_rendition import _probe, _Run

from packager import packager as pk

MP4 = "mov,mp4,m4a,3gp,3g2,mj2"


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(tmp_path, monkeypatch)


def _original_lists(run: _Run, *ends: tuple[int, float]) -> None:
    """The original's packets: for each stream one at 0 and a last that ends at
    `end`, all of which decodes."""
    lines = [f"stream_index={i}|pts_time={at}|duration_time=0.0|flags=K_\n"
             for i, end in ends for at in (0.0, end)]

    def packets(_path: Path, zero: float, of=None):
        run.zeros.append(zero)
        return of(lines, zero)

    run.fake("_source_packets", packets)
    run.decodable = dict(ends)


@pytest.mark.parametrize(("container", "listed"), [(MP4, True), ("matroska,webm", False)],
                         ids=["mp4", "mkv"])
def test_an_mp4_s_pictures_are_listed_where_its_file_goes_on(
    container: str, listed: bool, run: _Run,
) -> None:
    """It says 10 s of pictures where the last is shown at 20: only its
    packets tell that v0 lacks it."""
    _original_lists(run, (0, 19.0), (1, 30.0))
    probe = _probe(video=10, sound=[_stream(1, 30)], whole=30, container=container)
    if not listed:
        run.check(probe, v0=10.0, a0=30.0)
    else:
        with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 10\.0 s of 19\.0 s"):
            run.check(probe, v0=10.0, a0=30.0)
    assert bool(run.zeros) is listed


def test_an_mp4_whose_pictures_end_with_its_file_is_not_listed(run: _Run) -> None:
    _original_lists(run)
    probe = _probe(video=30, sound=[_stream(1, 30)], whole=30, container=MP4)
    run.check(probe, v0=30.0, a0=30.0)
    assert not run.zeros


def test_v0_ends_where_the_longest_quality_does(run: _Run) -> None:
    """Both say they are whole by the original, whose length for its pictures is
    short; the lower rung holds what v0 lacks."""
    run.holds(s0=10.0, s1=30.0)
    run.decodable = {0: 30.0, 1: 30.0}
    probe = _probe(video=10, sound=[_stream(1, 30)], whole=30)
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 10\.0 s of 20\.0 s: "
                                              r"re-encode it$"):
        run.check(probe, v0=10.0, v1=20.0, a0=30.0)
    # Within what any rendition may lack of another.
    run.again().check(probe, v0=10.0, v1=11.0, a0=30.0)


def test_v0_behind_a_quality_with_nothing_after_it_in_the_original_says_so(run: _Run) -> None:
    run.holds(s0=10.0, s1=30.0)
    run.decodable = {}
    probe = _probe(video=10, sound=[_stream(1, 30)], whole=30)
    lost = run.check(probe, v0=10.0, v1=20.0, a0=30.0)
    assert [entry for entry, _ in lost] == ["v0:10.0/20.0s"]


def test_v0_behind_a_quality_is_named_once(run: _Run) -> None:
    """One that the original's own check already counts as lacking its end."""
    run.holds(s0=25.0, s1=30.0)
    run.decodable = {}
    lost = run.check(_probe(video=25, sound=[_stream(1, 30)]), v0=10.0, v1=20.0, a0=30.0)
    assert [entry.split(":")[0] for entry, _ in lost] == ["v0"]


def test_v0_behind_a_quality_of_an_original_that_can_t_be_probed(run: _Run) -> None:
    def fails(_path: Path):
        raise pk._ToolFailed("the original can't be probed", "Invalid data")

    run.fake("_ffprobe", fails)
    with pytest.raises(pk.PackageError, match=r"v0 \(180p\) holds 10\.0 s of 20\.0 s"):
        run.check(_probe(), v0=10.0, v1=20.0, a0=30.0)


# ------------------------------------------------------------ real files

# a handoff whose picture keeps its times: what `select` leaves out is missing
ENCODE = ["-c:v", "libx264", "-preset", "ultrafast", "-bf", "3", "-fps_mode", "passthrough",
          "-enc_time_base:v", "demux", "-force_key_frames", "expr:gte(t,n_forced*6)"]


@REAL
@pytest.mark.parametrize("lacks", ["v0", "v1", "both"])
@pytest.mark.parametrize("ext", ["mp4", "mkv"])
def test_a_held_picture_missing_from_a_quality_is_refused(
    ext: str, lacks: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten seconds of pictures, then one at 20 s: a quality that ends at 10 s
    lacks it."""
    src = _film(tmp_path / f"f.{ext}", 20, 30, HELD)
    inbox = _handoff(tmp_path, src)
    if lacks != "v1":
        _ff("-i", src, "-map", "0:v", "-map", "0:a", "-vf", "select='lt(t,10)'", *ENCODE,
            "-c:a", "copy", "-f", "matroska", inbox / "prepared.mkv")
    low = "scale=160:90" if lacks == "v0" else "select='lt(t,10)',scale=160:90"
    _ff("-i", src, "-map", "0:v", "-vf", low, *ENCODE, "-an", "-f", "matroska", inbox / "v1.mkv")
    named = "v1" if lacks == "v1" else "v0"
    with pytest.raises(pk.PackageError, match=rf"{named} \(\d+p\) holds 10\.0 s of \d+\.\d s"):
        _package(tmp_path, monkeypatch, src, inbox)
