import os

from .base import Tool, ToolBox
from .kafka import KafkaAdmin
from .kube import Kube
from .signals import Signals


def read_tools(
    signals: Signals | None = None,
    kube: Kube | None = None,
    knowledge: str | None = None,
    kafka: KafkaAdmin | None = None,
    namespace: str | None = None,
) -> list[Tool]:
    """Every read-only tool. None of them can reach a fault panel or a secret.

    knowledge: directories of runbooks and past incidents, joined with os.pathsep.
    namespace: the namespace the default Kubernetes and Kafka tools read (default "shop").
    """
    ns = {"namespace": namespace} if namespace else {}
    tools = [*(signals or Signals()).tools(), *(kube or Kube(**ns)).tools()]
    # The Kafka tools need `kubectl exec` into the broker. The in-cluster agent's RBAC grants no
    # exec (it would allow any command in the broker), so its image turns them off; consumer lag
    # and offsets still reach it through Prometheus (Strimzi's kafka-exporter).
    if kafka is not None or os.environ.get("WATCHSTANDER_KAFKA_TOOLS", "1") != "0":
        tools += (kafka or KafkaAdmin(**ns)).tools()
    if knowledge:
        from .knowledge import Knowledge

        tools += Knowledge.load(*[d for d in knowledge.split(os.pathsep) if d]).tools()
    return tools


__all__ = ["KafkaAdmin", "Kube", "Signals", "Tool", "ToolBox", "read_tools"]
