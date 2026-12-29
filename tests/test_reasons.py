"""Why a run ended: every place that reports the end of a step, made to happen,
with its status and its reasonCode; the report functions, which can't be called
for an end without one; and the codes, held against the schema's list."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from test_library_flow import (
    SOURCE_BLOCK,
    Binaries,
    Catalog,
    ExtraShare,
    Share,
    binaries,  # noqa: F401
    run,
    run_extra,
    share,  # noqa: F401
)
from test_library_modes import go, record

from packager import names, reasons, renditions, worker
from packager import packager as pk
from packager.katalog import (
    ClaimedItem,
    Handover,
    KatalogClient,
    Refused,
)

ID = "f001aeff-9c18-4183-b51b-51403af2515e"


def _ended(catalog: Catalog) -> tuple[str, object]:
    status, said = catalog.written[-1]
    return status, said.get("reason_code")


# ------------------------------------------------------------- the items' runs

def _handoff(share: Share, **v0: object) -> None:
    share.inbox.mkdir(parents=True)
    (share.inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "segmentSeconds": 6, "source": SOURCE_BLOCK,
        "video": [{"id": "v0", "label": "source", "file": None, "mode": "copy", **v0}]}))


def done(b: Binaries, share: Share) -> Catalog:
    catalog = Catalog()
    run(share.record(), catalog)
    return catalog


def done_into_the_package_store(b: Binaries, share: Share) -> Catalog:
    b.mp.setattr(pk, "PACKAGES_ROOT", share.lib / "packages")
    catalog = Catalog()
    catalog.packaging_complete = (  # type: ignore[assignment]
        lambda *_a: Handover(True, 200, {}, None))
    body = share.record()
    del body["library"]
    run(body, catalog)
    return catalog


def taken_in(b: Binaries, share: Share) -> Catalog:
    catalog = Catalog()
    go(record(share, "takein"), catalog)
    return catalog


def takein_without_its_file(b: Binaries, share: Share) -> Catalog:
    body = record(share, "takein")
    share.original.unlink()
    catalog = Catalog()
    go(body, catalog)
    return catalog


def blocked(b: Binaries, share: Share) -> Catalog:
    body = share.record()
    body["library"] = {"contract": 1, "blocked": "no"}
    catalog = Catalog()
    run(body, catalog)
    return catalog


def a_name_that_is_none(b: Binaries, share: Share) -> Catalog:
    item = ClaimedItem.from_json(share.record())
    item.fault = names.NameFault(names.MALFORMED)
    catalog = Catalog()
    worker._process_one(item, catalog, pk.PackageOptions())  # type: ignore[arg-type]
    return catalog


def refused_handover(b: Binaries, share: Share) -> Catalog:
    catalog = Catalog(status=422)
    run(share.record(), catalog)
    return catalog


def handoff_gone(b: Binaries, share: Share) -> Catalog:
    catalog = Catalog(steps={"transcode": "done"})
    run(share.record(), catalog)
    return catalog


def source_missing(b: Binaries, share: Share) -> Catalog:
    body = share.record()
    share.original.unlink()
    catalog = Catalog()
    run(body, catalog)
    return catalog


def handoff_without_its_best_rendition(b: Binaries, share: Share) -> Catalog:
    _handoff(share, file="v0.mkv", mode="encode")
    catalog = Catalog()
    run(share.record(), catalog)
    return catalog


def handoff_that_is_none(b: Binaries, share: Share) -> Catalog:
    share.inbox.mkdir(parents=True)
    (share.inbox / "renditions.json").write_text("{")
    catalog = Catalog()
    run(share.record(), catalog)
    return catalog


def version_folder_not_whole(b: Binaries, share: Share) -> Catalog:
    share.version_dir.mkdir(parents=True)
    catalog = Catalog()
    run(share.record(), catalog)
    return catalog


def _raising(error: BaseException) -> Callable[[Binaries, Share], Catalog]:
    def scenario(b: Binaries, share: Share) -> Catalog:
        def hook(_out: Path) -> None:
            raise error

        b.hooks.append(hook)
        catalog = Catalog()
        run(share.record(), catalog)
        return catalog

    return scenario


def _with_the_tool(result: int | BaseException, *, gone: bool = False) -> Callable:
    """The run meets an ffmpeg that ends with `result`."""
    def scenario(b: Binaries, share: Share) -> Catalog:
        def tool(args: list[str], **_kw: object) -> subprocess.CompletedProcess:
            if isinstance(result, BaseException):
                raise result
            return subprocess.CompletedProcess(args, result, "", "broke")

        def hook(_out: Path) -> None:
            b.mp.setattr(pk, "run_tool", tool)
            source = str(share.original) + (".gone" if gone else "")
            REAL_FFMPEG("remux", ["ffmpeg", "-i", source, "out"], timeout=5)

        b.hooks.append(hook)
        catalog = Catalog()
        run(share.record(), catalog)
        return catalog

    return scenario


REAL_FFMPEG = pk._run_ffmpeg_capturing

ITEMS = {
    "packaged": (done, "done", "complete"),
    "packaged into the package store": (done_into_the_package_store, "done", "complete"),
    "taken in": (taken_in, "done", "complete"),
    "take-in without its file": (takein_without_its_file, "failed", "file-missing"),
    "a blocked record": (blocked, "failed", "other"),
    "a name that is none": (a_name_that_is_none, "failed", "other"),
    "a refused handover": (refused_handover, "failed", "other"),
    "the handoff is gone": (handoff_gone, "failed", "other"),
    "the source is not there": (source_missing, "failed", "file-missing"),
    "no best rendition": (handoff_without_its_best_rendition, "failed", "not-whole"),
    "a handoff that is none": (handoff_that_is_none, "failed", "other"),
    "a version folder not whole": (version_folder_not_whole, "failed", "not-whole"),
    "ffmpeg ends with a fault": (_with_the_tool(1), "failed", "encode-failed"),
    "ffmpeg loses its input": (_with_the_tool(1, gone=True), "failed", "file-missing"),
    "ffmpeg runs over its time": (
        _with_the_tool(subprocess.TimeoutExpired("ffmpeg", 5)), "failed", "timed-out"),
    "a source cut off": (
        _raising(pk.PackageError("cut off", reasons.FILE_UNREADABLE)), "failed",
        "file-unreadable"),
    "anything else": (_raising(RuntimeError("no such thing")), "failed", "other"),
}


@pytest.fixture
def stand_ins(binaries: Binaries, monkeypatch: pytest.MonkeyPatch) -> Binaries:
    binaries.mp = monkeypatch  # type: ignore[attr-defined]
    return binaries


@pytest.mark.parametrize(("scenario", "status", "code"), ITEMS.values(), ids=ITEMS)
def test_an_items_run_says_why_it_ended(
    scenario: Callable, status: str, code: str, stand_ins: Binaries, share: Share,
) -> None:
    catalog = scenario(stand_ins, share)
    assert _ended(catalog) == (status, code)
    # And the report that says the run has begun names none.
    assert all("reason_code" not in kw for st, kw in catalog.written if st == "in_progress")


# ------------------------------------------------------------ the extras' runs

def _extra(change: str) -> Callable[[Share], Catalog]:
    def scenario(share: Share) -> Catalog:
        x = ExtraShare(share)
        body = x.record()
        catalog = Catalog(status=422 if change == "refused" else 200)
        if change == "blocked":
            body["library"] = {"contract": 1, "blocked": "no"}
        elif change == "no path":
            body["path"] = None
        elif change == "gone":
            x.file.unlink()
        elif change == "handoff":
            x.inbox.mkdir(parents=True)
            (x.inbox / "renditions.json").write_text("{")
        run_extra(body, catalog)
        return catalog

    return scenario


EXTRAS = {
    "packaged": ("", "done", "complete"),
    "a blocked record": ("blocked", "failed", "other"),
    "no path": ("no path", "failed", "other"),
    "the file is not there": ("gone", "failed", "file-missing"),
    "a handoff that is none": ("handoff", "failed", "other"),
    "a refused handover": ("refused", "failed", "other"),
}


@pytest.mark.parametrize(("change", "status", "code"), EXTRAS.values(), ids=EXTRAS)
def test_an_extras_run_says_why_it_ended(
    change: str, status: str, code: str, binaries: Binaries, share: Share,
) -> None:
    assert _ended(_extra(change)(share)) == (status, code)


# ------------------------------------------------- the message's own two ends

class _Consumer:
    def commit(self, message: object = None) -> None:
        pass

    def seek(self, _to: object) -> None:
        pass


class _Message:
    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return 0

    def value(self) -> bytes:
        return b"{}"

    def topic(self) -> str:
        return "t"


@pytest.mark.parametrize("error", [Refused("no"), RuntimeError("bug")], ids=["refused", "bug"])
def test_a_message_that_fails_its_step_says_other(error: Exception) -> None:
    messages = worker.Messages(_Consumer(), None, "packager")  # type: ignore[arg-type]
    said: list[str] = []

    def work() -> None:
        raise error

    messages.handle(_Message(), work, lambda _reason, *, reason_code: said.append(reason_code))
    assert said == ["other"]


def test_a_read_given_up_on_for_its_time_is_timed_out() -> None:
    slow = worker.NotReady("slow read", slow=True)
    assert worker._given_up_code(slow) == "timed-out"
    assert worker._given_up_code(worker.NotReady("no room")) == "other"


# ------------------------------------------------------ what is said where

@pytest.mark.parametrize(("name", "there", "code"), [
    ("clip.mkv", True, "file-unreadable"),
    ("clip.iso", True, "disc-image"),
    ("clip.img", True, "disc-image"),
    ("clip.mkv", False, "file-missing"),
])
def test_what_ffprobe_refuses(
    name: str, there: bool, code: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / name
    if there:
        path.write_bytes(b"x")

    def tool(args: list[str], **_kw: object) -> None:
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(pk, "run_tool", tool)
    with pytest.raises(subprocess.CalledProcessError) as refused:
        pk._ffprobe(path)
    assert worker._run_code(refused.value, str(path)) == code


def test_a_source_that_is_not_there_for_the_packaging(tmp_path: Path) -> None:
    with pytest.raises(pk.PackageError) as raised:
        pk.package_item(ID, str(tmp_path / "clip.mkv"), item_type="movie")
    assert raised.value.reason_code == "file-missing"


@pytest.mark.parametrize(("source", "rung", "code"), [
    # The handoff names what it was made from, which is gone.
    ({"sizeBytes": 1}, {"file": "v0.mp4"}, "file-missing"),
    # v0 is the title's own file, which is gone.
    (None, {"file": None}, "file-missing"),
    # v0 is a file of its own that the run did not leave.
    (None, {"file": "v0.mp4"}, "not-whole"),
], ids=["made-from-gone", "the-title-gone", "a-rendition-gone"])
def test_a_file_that_is_not_there_for_the_handoff(tmp_path: Path, source, rung, code) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "renditions.json").write_text(json.dumps(
        {"version": max(renditions.SUPPORTED_VERSIONS), "source": source, "video": [rung]}))
    with pytest.raises(renditions.ContractError) as raised:
        renditions.resolve_inputs(inbox, str(tmp_path / "clip.mkv"))
    assert raised.value.reason_code == code


# ------------------------------------------------------------------- the reports

def _client(seen: list[dict]) -> KatalogClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = KatalogClient("http://catalog.test", "http://catalog.test/token", "w", "s")
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    return client


REPORTS = {
    "item": lambda **kw: _client([]).upsert_step(ID, **kw),
    "take-in": lambda **kw: _client([]).upsert_step(ID, step="takein", **kw),
    "extra": lambda **kw: _client([]).upsert_extra_step(ID, **kw),
}


@pytest.mark.parametrize("report", REPORTS.values(), ids=REPORTS)
@pytest.mark.parametrize("status", sorted(reasons.BY_STATUS))
def test_an_end_cannot_be_reported_without_its_code(report: Callable, status: str) -> None:
    with pytest.raises(TypeError):
        report(status=status)


@pytest.mark.parametrize("report", REPORTS.values(), ids=REPORTS)
@pytest.mark.parametrize("status", ["in_progress", "pending"])
def test_what_waits_names_no_code(report: Callable, status: str) -> None:
    with pytest.raises(TypeError):
        report(status=status, reason_code="other")


def test_the_functions_of_a_run_that_fails_cannot_go_without_a_code() -> None:
    client = _client([])
    with pytest.raises(TypeError):
        worker._run_failed(ID, client, "broke")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        worker._fail_item(ID, client, "package", "broke")  # type: ignore[call-arg]


def test_a_report_carries_its_code() -> None:
    seen: list[dict] = []
    client = _client(seen)
    client.upsert_step(ID, "failed", error="e", reason_code="not-whole")
    client.upsert_step(ID, "in_progress")
    client.upsert_extra_step(ID, "done", reason_code="complete")
    assert seen == [{"status": "failed", "reasonCode": "not-whole", "error": "e"},
                    {"status": "in_progress"}, {"status": "done", "reasonCode": "complete"}]


def test_the_codes_are_those_of_the_schema() -> None:
    schema = json.loads((Path(__file__).parent / "fixtures" / "reason-codes.json").read_text())
    constants = {v for k, v in vars(reasons).items() if k.isupper() and isinstance(v, str)}
    assert constants <= set(schema["reason"])
    assert reasons.BY_STATUS.keys() == {"done", "failed"}
    for status, codes in reasons.BY_STATUS.items():
        assert codes <= set(schema[status]), status
