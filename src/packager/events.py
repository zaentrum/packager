"""Kafka wiring for the packager event consumer.

The packager is the TERMINAL stage of the catalog pipeline. It CONSUMES
`stube.catalog.item.transcoded` and produces nothing, so this module
only builds a consumer — no producer.

Shared contract (must match the analyzer + transcoder workers and the
Go hub exactly):

  * Broker list from KAFKA_BROKERS (comma-separated bootstrap servers).
  * security.protocol defaults to PLAINTEXT (the bundled demo broker has
    no TLS); overridable via KAFKA_SECURITY_PROTOCOL.
  * Consumer: group.id per worker, enable.auto.commit=false,
    auto.offset.reset=earliest. The offset is committed by the caller
    ONLY after the item is fully processed, so a crash mid-work
    reprocesses the message (idempotent by the katalog (item_id, step)
    unique index + the pre-work step-status guard). The work runs on the
    poll thread, so max.poll.interval.ms outlasts the longest run.

  * Envelope (JSON value):
        {"eventId": <uuid4 hex>, "itemId": <str>, "type": <str>,
         "step": <str>, "status": <str>, "occurredAt": <RFC3339>,
         "source": <str>}
    Consumers REQUIRE only `itemId`; every other field is tolerated /
    ignored so the schema can grow without a lock-step deploy. A takein
    job (library v2) comes on the same topic with `"step": "takein"`
    (is_takein); any other event is a package job.

  * The extras of a title (extras.py) have a chain of their own, on
    `<prefix>catalog.extra.transcoded`, keyed by extraId. Their envelope
    carries `extraId`, `parentId` (the title) and `kind` in place of
    `itemId`, and `"type": "extra"`; the extras consumer REQUIRES only
    `extraId`. No `itemId`, on purpose: the item loop skips an extras
    event that reaches its topic.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import structlog
from confluent_kafka import Consumer, KafkaException, TopicPartition

log = structlog.get_logger(__name__)

# How long the worker may go between two polls before the broker takes
# its partitions away and gives them — and the item in hand, whose offset
# is not committed yet — to another replica, which would package the same
# item a second time into the same directory (wiping the first run's
# output as it starts). Packaging runs on the poll thread, one item at a
# time, as in the analyzer; a long film with many audio and subtitle
# tracks takes well over librdkafka's default of 5 minutes, and on slow
# storage hours. So the worker holds its partition for as long as
# librdkafka allows (24 h); the catalog's reaper, not Kafka, decides when
# a silent run is dead. The price: a rebalance (a replica joining or
# leaving) waits until every busy replica has finished its item.
MAX_POLL_INTERVAL_MS = 24 * 60 * 60 * 1000

# An extra's id as the catalog names it: a lower-case RFC 4122 UUID. It
# names folders (`_inbox/extra-<id>/`, `extras/<aa>/<id>/`) and URL paths,
# so an event with anything else is malformed.
_EXTRA_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _security_conf(security_protocol: str) -> dict[str, str]:
    """Kafka security settings. When KAFKA_CERT_DIR points at a mounted
    mTLS secret (user.crt/user.key + the CLUSTER CA's ca.crt — the shared
    Strimzi profile), it wins over `security_protocol`: a mounted cert dir
    IS the operator's way of saying "this broker speaks mTLS"."""
    cert_dir = os.environ.get("KAFKA_CERT_DIR", "").strip()
    if cert_dir and os.path.isdir(cert_dir):
        return {
            "security.protocol": "SSL",
            "ssl.ca.location": os.path.join(cert_dir, "ca.crt"),
            "ssl.certificate.location": os.path.join(cert_dir, "user.crt"),
            "ssl.key.location": os.path.join(cert_dir, "user.key"),
        }
    return {"security.protocol": security_protocol}


def build_consumer(
    *,
    brokers: str,
    group_id: str,
    security_protocol: str = "PLAINTEXT",
) -> Consumer:
    """Construct a manual-commit consumer. The caller subscribes and
    drives the poll loop; offsets are committed explicitly only after an
    item is fully processed, and the partition is held through the
    longest packaging run (MAX_POLL_INTERVAL_MS)."""
    return Consumer(
        {
            "bootstrap.servers": brokers,
            "group.id": group_id,
            **_security_conf(security_protocol),
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
            "max.poll.interval.ms": MAX_POLL_INTERVAL_MS,
        }
    )


def rewind(consumer: Consumer, message: Any) -> None:
    """Have the next poll hand `message` out again. Leaving it uncommitted
    is not enough: the consumer's position is past it, and the next
    message's commit would take it along."""
    try:
        consumer.seek(TopicPartition(message.topic(), message.partition(), message.offset()))
    except KafkaException as e:
        # The partition is no longer this consumer's: whoever has it now
        # starts at the committed offset, before this message.
        log.warning("packager.consume.rewind_failed", partition=message.partition(),
                    offset=message.offset(), reason=e.args[0].name())


def parse_envelope(raw_value: bytes | str | None) -> dict[str, Any]:
    """The decoded envelope, or {} when it isn't a JSON object (the
    caller has already skipped a message without an itemId)."""
    try:
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("utf-8")
        envelope = json.loads(raw_value) if raw_value is not None else None
    except (ValueError, UnicodeDecodeError):
        return {}
    return envelope if isinstance(envelope, dict) else {}


def is_takein(envelope: dict[str, Any]) -> bool:
    """True for a takein job (library v2): the catalog sends it on the
    `transcoded` topic too, with "step": "takein", for a title whose
    original goes into its version folder with no package — its transcode
    refused, its transcode or package out of attempts, an admin's word.
    It has no transcode, so no handoff."""
    return envelope.get("step") == "takein"


def is_retry(envelope: dict[str, Any]) -> bool:
    """True for an event the catalog sent again to retry a failed or
    silent step (status "retry", source "retry"). Its step may have
    finished since it was sent — a run the catalog's reaper took for dead
    that reported done after all — and then there is nothing to do."""
    return envelope.get("status") == "retry" or envelope.get("source") == "retry"


def parse_item_id(raw_value: bytes | str | None) -> str | None:
    """Parse an event envelope and return its itemId, or None when the
    message is malformed / missing itemId. The caller logs a warning and
    commits+skips a None so a poison message can't wedge the partition."""
    if raw_value is None:
        return None
    try:
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("utf-8")
        envelope: dict[str, Any] = json.loads(raw_value)
    except (ValueError, UnicodeDecodeError) as e:
        log.warning("event.parse_failed", error=str(e)[:200])
        return None
    if not isinstance(envelope, dict):
        log.warning("event.not_object", value=str(raw_value)[:200])
        return None
    item_id = envelope.get("itemId")
    if not item_id or not isinstance(item_id, str):
        log.warning("event.missing_item_id", envelope=str(envelope)[:200])
        return None
    return item_id


def parse_extra_id(raw_value: bytes | str | None) -> str | None:
    """The extraId of an extras event (`catalog.extra.transcoded`), or None
    when the message is malformed: not a JSON object, no extraId, or one
    that is not a lower-case UUID. The caller logs, commits and skips a
    None, as the item loop does an event without an itemId."""
    extra_id = parse_envelope(raw_value).get("extraId")
    if not isinstance(extra_id, str) or not _EXTRA_ID.fullmatch(extra_id):
        return None
    return extra_id
