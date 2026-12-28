"""Entry point. One process runs:
  - the worker loop (thread)
  - the extras loop (a second thread: trailers and other bonus material,
    extras.py)
  - at startup, a sweep of what runs that ended uncleanly left in the
    package store's item folders and in the library v2 work tree's
    staging folder (thread)
  - the report of the rules it runs with to the catalog, at start and
    every ten minutes (thread, rules.py)
  - a tiny FastAPI server for /healthz and /readyz, so kubelet probes work.

Same shape as katalog-analyzer's main — intentionally — so anyone
reading both can map them onto each other line-for-line."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

import structlog
import uvicorn
from fastapi import FastAPI

from . import apart, mounts, packager, storage
from .config import Config
from .extras import run_extras_worker
from .katalog import KatalogClient
from .library import sweep_staging
from .packager import sweep_leftovers
from .rules import RulesReporter, image_version, rules_payload
from .worker import run_worker

# Pods run with a random non-root UID in GID 0. Without this, mkdir creates
# 0750 shards and a packager pod running under a different UID can't write
# into directories created by another. 0002 → group rwx so peers can share.
os.umask(0o002)


def _configure_logging() -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=logging.INFO)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            mounts.log_names,       # a name where the record had a name
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )


def _sweep(grace_seconds: float, work_root: str) -> None:
    """The startup sweep: what runs that ended uncleanly left in the
    package store's item folders (sweep_leftovers, a walk of every one of
    them) and in the library v2 work tree's staging folder (sweep_staging,
    that folder only; the library itself is never walked). Either finds
    nothing where its tree isn't there. On its own thread; the worker
    doesn't wait for it. Neither tree is made here: with the share gone it
    would be made in the bare mount point, and pass for the share.

    With several storages each connected one is swept by itself, only after
    its mark was read (_sweep_storages)."""
    volumes = storage.volumes()
    if volumes and _sweep_storages(grace_seconds, work_root, volumes):
        return
    _sweep_folders(grace_seconds, work_root)


def _sweep_folders(grace_seconds: float, work_root: str,
                   of: storage.Storage | None = None) -> None:
    """The sweep of the folders of one storage (`of`), or of the only one."""
    for sweep, args in ((sweep_leftovers, (grace_seconds,)), (sweep_staging, (Path(work_root),))):
        if of is not None and sweep is sweep_leftovers and not of.holds(packager.PACKAGES_ROOT):
            continue        # the package store is on the first storage alone
        try:
            sweep(*args)
        except Exception:
            structlog.get_logger("packager.main").exception("packager.sweep.failed",
                                                            sweep=sweep.__name__)


def _sweep_storages(grace_seconds: float, work_root: str,
                    volumes: dict[str, tuple[object, str | None]]) -> bool:
    """With further volumes that bear a mark, or do not answer: sweep each
    storage of this platform in a process of its own (apart.sweep), its
    mark read first, and none that is not there. False where the volumes turn
    out to be no storages, and the only one is swept as always.

    Which platform's they are is what the first storage's mark says: without
    it no further volume is touched."""
    log = structlog.get_logger("packager.main")
    first_root = str(packager.PACKAGES_ROOT.parent)
    marked = {name: doc for name, (doc, why) in volumes.items()
              if why is None and isinstance(doc, dict)}
    doc, why = storage.look(first_root)
    if why == "" and not marked:
        return False
    try:
        if why is not None or not isinstance(doc, dict):
            raise ValueError(why or "its mark is not there")
        first = storage.parse({"id": doc.get("storage"), "name": doc.get("name"),
                               "platform": doc.get("platform"), "root": first_root})
    except ValueError as e:
        log.warning("packager.sweep.storages_unknown", why=str(e)[:200])
        return True
    sweeps = [(first, work_root)]
    for name, mark in marked.items():
        root = str(storage.place(name))
        if mark.get("platform") != first.platform or mark.get("name") != name:
            log.warning("packager.sweep.not_a_storage_of_this_platform", volume=name)
            continue
        try:
            of = storage.parse({"id": mark.get("storage"), "name": name,
                                "platform": first.platform, "root": root})
        except ValueError:
            continue
        sweeps.append((of, str(Path(root) / ".work")))
    threads = [threading.Thread(target=apart.sweep, args=(of, grace_seconds, work), daemon=True,
                                name=f"packager-sweep-{of.name}")
               for of, work in sweeps]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return True


def main() -> int:
    _configure_logging()
    log = structlog.get_logger("packager.main")
    try:
        mounts.table()
    except ValueError as e:       # no name would be opened as it was meant
        log.error("packager.mount_table_refused", error=str(e))
        return 1
    cfg = Config.from_env()
    log.info(
        "packager.start",
        katalog=cfg.katalog_api_url,
        brokers=cfg.kafka_brokers,
        group_id=cfg.kafka_group_id,
        consume_topic=cfg.consume_topic,
        extras_group_id=cfg.extras_group_id,
        extras_consume_topic=cfg.extras_consume_topic,
        segment_seconds=cfg.segment_seconds,
        surround_audio=cfg.surround_audio,
        surround_bitrate=cfg.surround_bitrate,
        hls_subtitles=cfg.hls_subtitles,
        preferred_languages=cfg.preferred_languages or None,
        old_package_grace_seconds=cfg.old_package_grace_seconds,
        work_root=cfg.work_root,
    )

    def katalog_client() -> KatalogClient:
        return KatalogClient(
            base_url=cfg.katalog_api_url,
            token_url=cfg.oidc_token_url,
            client_id=cfg.oidc_client_id,
            client_secret=cfg.oidc_client_secret,
        )

    # One client per loop: a client keeps one token and one connection
    # pool, and was written for one thread.
    client = katalog_client()
    extras_client = katalog_client()
    rules_client = katalog_client()

    stop = threading.Event()

    def _handle_sigterm(signum: int, _frame: object) -> None:
        log.info("packager.signal", signum=signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    threading.Thread(target=_sweep, args=(cfg.old_package_grace_seconds, cfg.work_root),
                     daemon=True, name="packager-sweep").start()

    worker_thread = threading.Thread(
        target=run_worker,
        kwargs={
            "client": client,
            "brokers": cfg.kafka_brokers,
            "group_id": cfg.kafka_group_id,
            "consume_topic": cfg.consume_topic,
            "security_protocol": cfg.kafka_security_protocol,
            "error_sleep": cfg.error_sleep_seconds,
            "stop": stop,
            "options": cfg.package_options(),
        },
        daemon=True,
        name="packager-worker",
    )
    worker_thread.start()

    # The extras' consumer, on its own thread and in its own group, so a
    # long film's run never holds a trailer up: at most one item run and
    # one extra run at a time per pod.
    extras_thread = threading.Thread(
        target=run_extras_worker,
        kwargs={
            "client": extras_client,
            "brokers": cfg.kafka_brokers,
            "group_id": cfg.extras_group_id,
            "consume_topic": cfg.extras_consume_topic,
            "security_protocol": cfg.kafka_security_protocol,
            "error_sleep": cfg.error_sleep_seconds,
            "stop": stop,
            "options": cfg.package_options(),
        },
        daemon=True,
        name="packager-extras",
    )
    extras_thread.start()

    # The rules this packager runs with, which the catalog holds its
    # library against: reported now and every ten minutes. A catalog that
    # takes no report, or one that fails, never stops the worker.
    reporter = RulesReporter(rules_client, rules_payload(cfg.package_options(), image_version()))
    threading.Thread(target=reporter.run, kwargs={"stop": stop}, daemon=True,
                     name="packager-rules").start()

    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz")
    def readyz() -> dict:
        return {"ok": worker_thread.is_alive() and extras_thread.is_alive(),
                "extras": extras_thread.is_alive()}

    uvicorn.run(app, host="0.0.0.0", port=8080, log_config=None)
    stop.set()
    # The clients stay open while the consumers end: a result on its way to
    # the catalog still gets there.
    worker_thread.join(timeout=10)
    extras_thread.join(timeout=10)
    client.close()
    extras_client.close()
    rules_client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
