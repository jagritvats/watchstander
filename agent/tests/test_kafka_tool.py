import pytest
from watchstander.ledger import Ledger
from watchstander.mcp_server import build_server
from watchstander.tools import KafkaAdmin, read_tools
from watchstander.tools.kube import Kube
from watchstander.tools.signals import Signals

MUTATION_FLAGS = frozenset({"--delete", "--alter", "--create", "--reset-offsets"})
BAD_NAMES = ("--delete", "--reset-offsets", "-x", "a b", "../x", "", "foo;rm", ".", "..")


class FakeKafkaRunner:
    def __init__(self, outputs: dict[str, str], rc: int = 0, err: str = ""):
        self.outputs = outputs
        self.rc = rc
        self.err = err
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if self.rc != 0:
            return self.rc, "", self.err
        # Match on everything after "--": script --bootstrap-server host:port ...
        sep = args.index("--")
        key = " ".join(args[sep + 1 :])
        for prefix, out in self.outputs.items():
            if key == prefix or key.startswith(prefix):
                return 0, out, ""
        return 1, "", f"unexpected kafka command: {key}"


def test_kafka_topics_list_and_describe():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-topics.sh --bootstrap-server events-kafka-bootstrap:9092 --list": (
                "orders.placed\norders.placed-dlt\n"
            ),
            "bin/kafka-topics.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--describe --topic orders.placed": (
                "Topic: orders.placed\tPartitionCount: 3\tReplicationFactor: 1"
            ),
        }
    )
    ka = KafkaAdmin(run=fake)
    assert ka.topics() == "orders.placed\norders.placed-dlt"
    assert fake.calls[0] == [
        "kubectl",
        "--context",
        "k3d-watchstander",
        "-n",
        "shop",
        "exec",
        "events-dual-0",
        "--",
        "bin/kafka-topics.sh",
        "--bootstrap-server",
        "events-kafka-bootstrap:9092",
        "--list",
    ]
    described = ka.topics("orders.placed")
    assert "PartitionCount: 3" in described
    assert fake.calls[1][-3:] == ["--describe", "--topic", "orders.placed"]


def test_kafka_consumer_groups_list_and_describe():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-consumer-groups.sh --bootstrap-server events-kafka-bootstrap:9092 --list": (
                "settlement-worker\n"
            ),
            "bin/kafka-consumer-groups.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--describe --group settlement-worker": (
                "GROUP             TOPIC         PARTITION  CURRENT-OFFSET  LOG-END-OFFSET  LAG\n"
                "settlement-worker orders.placed 0          10              42              32"
            ),
        }
    )
    ka = KafkaAdmin(run=fake)
    assert ka.consumer_groups() == "settlement-worker"
    assert fake.calls[0][-1] == "--list"
    out = ka.consumer_groups("settlement-worker")
    assert "LAG" in out and "32" in out
    assert fake.calls[1][-3:] == ["--describe", "--group", "settlement-worker"]


def test_kafka_topic_offsets_formats_earliest_latest_and_total():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -2": (
                "orders.placed-dlt:0:0\norders.placed-dlt:1:2\norders.placed-dlt:2:0\n"
            ),
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -1": (
                "orders.placed-dlt:0:12\norders.placed-dlt:1:5\norders.placed-dlt:2:0\n"
            ),
        }
    )
    ka = KafkaAdmin(run=fake)
    out = ka.topic_offsets("orders.placed-dlt")
    assert out.splitlines() == [
        "orders.placed-dlt:0 earliest=0 latest=12 messages=12",
        "orders.placed-dlt:1 earliest=2 latest=5 messages=3",
        "orders.placed-dlt:2 earliest=0 latest=0 messages=0",
        "total: 15 messages across 3 partition(s)",
    ]
    assert len(fake.calls) == 2


def test_kafka_topic_offsets_handles_empty_output():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -2": "",
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -1": "",
        }
    )
    out = KafkaAdmin(run=fake).topic_offsets("orders.placed-dlt")
    assert "no partitions" in out


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_kafka_rejects_flag_smuggling_and_injection(bad: str):
    fake = FakeKafkaRunner({})
    ka = KafkaAdmin(run=fake)
    with pytest.raises(ValueError):
        ka.topics(bad)
    with pytest.raises(ValueError):
        ka.consumer_groups(bad)
    with pytest.raises(ValueError):
        ka.topic_offsets(bad)
    assert fake.calls == []


def test_kafka_rejects_invalid_broker_pod():
    fake = FakeKafkaRunner({})
    ka = KafkaAdmin(broker_pod="--all-namespaces", run=fake)
    with pytest.raises(ValueError):
        ka.topics()
    assert fake.calls == []


def test_kafka_nonzero_exit_raises_runtime_error():
    ka = KafkaAdmin(run=FakeKafkaRunner({}, rc=1, err="Error: topic not found\n"))
    with pytest.raises(RuntimeError, match="Error: topic not found"):
        ka.topics("missing.topic")

    ka_quiet = KafkaAdmin(run=FakeKafkaRunner({}, rc=2, err=""))
    with pytest.raises(RuntimeError, match="kafka tool exited 2"):
        ka_quiet.topics()


def test_no_mutation_flags_ever_emitted():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-topics.sh": "orders.placed",
            "bin/kafka-consumer-groups.sh": "settlement-worker",
            "bin/kafka-get-offsets.sh": "orders.placed:0:1",
        }
    )
    ka = KafkaAdmin(run=fake)
    ka.topics()
    ka.topics("orders.placed")
    ka.consumer_groups()
    ka.consumer_groups("settlement-worker")
    ka.topic_offsets("orders.placed")
    assert len(fake.calls) == 6
    for cmd in fake.calls:
        assert not (MUTATION_FLAGS & set(cmd)), f"mutation flag in {cmd}"


def test_read_tools_includes_kafka_tools_and_obeys_naming_invariants():
    tools = read_tools(
        Signals(),
        Kube(run=lambda a: (0, "", "")),
        kafka=KafkaAdmin(run=lambda a: (0, "", "")),
    )
    names = {t.name for t in tools}
    assert {"kafka_topics", "kafka_consumer_groups", "kafka_topic_offsets"} <= names
    assert not any("fault" in n or "exec" in n or "shell" in n for n in names)


async def test_kafka_tools_over_mcp_are_read_only_and_record_evidence():
    fake = FakeKafkaRunner(
        {
            "bin/kafka-topics.sh --bootstrap-server events-kafka-bootstrap:9092 --list": (
                "orders.placed\norders.placed-dlt"
            ),
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -2": "orders.placed-dlt:0:0",
            "bin/kafka-get-offsets.sh --bootstrap-server events-kafka-bootstrap:9092 "
            "--topic orders.placed-dlt --time -1": "orders.placed-dlt:0:4",
        }
    )
    ledger = Ledger()
    tools = read_tools(
        Signals(),
        Kube(run=lambda a: (0, "", "")),
        kafka=KafkaAdmin(run=fake),
    )
    server = build_server(tools, ledger)
    listed = {t.name: t for t in await server.list_tools()}
    for name in ("kafka_topics", "kafka_consumer_groups", "kafka_topic_offsets"):
        assert name in listed
        assert listed[name].annotations.read_only_hint is True
    assert listed["kafka_topic_offsets"].input_schema["required"] == ["topic"]

    res = await server.call_tool("kafka_topic_offsets", {"topic": "orders.placed-dlt"})
    content = res[0] if isinstance(res, tuple) else res
    if hasattr(content, "content"):
        content = content.content
    text = "".join(getattr(c, "text", "") for c in content)
    assert text.startswith("[E1] <observation")
    assert "\norders.placed-dlt:0 earliest=0 latest=4 messages=4" in text
    assert ledger.entries["E1"].tool == "kafka_topic_offsets"


def test_kafka_tools_can_be_turned_off_for_the_in_cluster_agent(monkeypatch):
    from watchstander.tools import read_tools

    names = lambda: {t.name for t in read_tools()}  # noqa: E731
    monkeypatch.delenv("WATCHSTANDER_KAFKA_TOOLS", raising=False)
    assert "kafka_topics" in names()
    monkeypatch.setenv("WATCHSTANDER_KAFKA_TOOLS", "0")
    assert not any(n.startswith("kafka_") for n in names())
    assert "prom_query" in names()
