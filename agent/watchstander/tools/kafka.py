"""Read-only Kafka admin tools, run via kubectl exec on the broker pod.

Commands run with an argument list (no shell). Only inspection subcommands exist
(--list, --describe, kafka-get-offsets.sh), and topic/group names are validated so a model
cannot smuggle in mutation flags such as --delete, --alter, --create, or --reset-offsets.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .base import Tool
from .kube import Runner, _default_context, _run, kubectl_base, name_ok

_KAFKA_NAME = re.compile(r"^[A-Za-z0-9._-]{1,249}$")


def kafka_name_ok(name: str) -> str:
    if (
        not isinstance(name, str)
        or name.startswith("-")
        or name in {".", ".."}
        or not _KAFKA_NAME.match(name)
    ):
        raise ValueError(f"not a valid Kafka name: {name!r}")
    return name


def _parse_offsets(raw: str) -> dict[int, int]:
    offsets: dict[int, int] = {}
    for line in raw.splitlines():
        parts = line.strip().rsplit(":", 2)
        if len(parts) != 3:
            continue
        try:
            offsets[int(parts[1])] = int(parts[2])
        except ValueError:
            continue
    return offsets


@dataclass
class KafkaAdmin:
    context: str = field(default_factory=_default_context)
    namespace: str = "shop"
    broker_pod: str = field(
        default_factory=lambda: os.environ.get("WATCHSTANDER_KAFKA_POD", "events-dual-0")
    )
    bootstrap: str = field(
        default_factory=lambda: os.environ.get(
            "WATCHSTANDER_KAFKA_BOOTSTRAP", "events-kafka-bootstrap:9092"
        )
    )
    run: Runner = field(default=_run)

    def _kafka(self, script: str, *args: str) -> str:
        cmd = [
            *kubectl_base(self.context, self.namespace),
            "exec",
            name_ok(self.broker_pod),
            "--",
            script,
            "--bootstrap-server",
            self.bootstrap,
            *args,
        ]
        rc, out, err = self.run(cmd)
        if rc != 0:
            raise RuntimeError(err.strip() or f"kafka tool exited {rc}")
        return out.strip() or "(no output)"

    def topics(self, topic: str | None = None) -> str:
        if topic is not None:
            return self._kafka("bin/kafka-topics.sh", "--describe", "--topic", kafka_name_ok(topic))
        return self._kafka("bin/kafka-topics.sh", "--list")

    def consumer_groups(self, group: str | None = None) -> str:
        if group is not None:
            return self._kafka(
                "bin/kafka-consumer-groups.sh", "--describe", "--group", kafka_name_ok(group)
            )
        return self._kafka("bin/kafka-consumer-groups.sh", "--list")

    def topic_offsets(self, topic: str) -> str:
        valid = kafka_name_ok(topic)
        earliest_raw = self._kafka("bin/kafka-get-offsets.sh", "--topic", valid, "--time", "-2")
        latest_raw = self._kafka("bin/kafka-get-offsets.sh", "--topic", valid, "--time", "-1")
        earliest = _parse_offsets(earliest_raw)
        latest = _parse_offsets(latest_raw)
        partitions = sorted(set(earliest) | set(latest))
        if not partitions:
            return f"topic {valid}: no partitions ({latest_raw})"
        lines = []
        total = 0
        for p in partitions:
            lo = earliest.get(p, 0)
            hi = latest.get(p, lo)
            count = max(0, hi - lo)
            total += count
            lines.append(f"{valid}:{p} earliest={lo} latest={hi} messages={count}")
        lines.append(f"total: {total} messages across {len(partitions)} partition(s)")
        return "\n".join(lines)

    def tools(self) -> list[Tool]:
        s = {"type": "string"}
        return [
            Tool(
                "kafka_topics",
                "List Kafka topics, or describe one topic's partitions, replicas, and config.",
                {"topic": s},
                (),
                self.topics,
            ),
            Tool(
                "kafka_consumer_groups",
                "List Kafka consumer groups, or describe one group's lag and partition "
                "assignments.",
                {"group": s},
                (),
                self.consumer_groups,
            ),
            Tool(
                "kafka_topic_offsets",
                "Earliest and latest partition offsets and message counts for a Kafka topic "
                "(useful for checking dead-letter topics like orders.placed-dlt).",
                {"topic": s},
                ("topic",),
                self.topic_offsets,
            ),
        ]
