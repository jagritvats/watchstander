from __future__ import annotations

import dataclasses
import os
from typing import TYPE_CHECKING

from .base import Tool, ToolBox
from .kafka import KafkaAdmin
from .kube import Kube
from .signals import Signals

if TYPE_CHECKING:
    from ..scope import Scope


def read_tools(
    signals: Signals | None = None,
    kube: Kube | None = None,
    knowledge: str | None = None,
    kafka: KafkaAdmin | None = None,
    namespace: str | None = None,
    scope: Scope | None = None,
) -> list[Tool]:
    """Every read-only tool. None of them can reach a fault panel or a secret.

    knowledge: directories of runbooks and past incidents, joined with os.pathsep.
    namespace: the namespace the default Kubernetes and Kafka tools read (default "shop").
    scope: when given, its namespace, readable kinds, Kafka switch and knowledge dirs are the
    defaults (explicit arguments still win).
    """
    if scope is not None:
        namespace = namespace or scope.namespace
        if knowledge is None:
            knowledge = os.pathsep.join(scope.read.knowledge)
    ns = {"namespace": namespace} if namespace else {}
    nss = (
        {"namespaces": scope.all_namespaces}
        if scope is not None and len(scope.all_namespaces) > 1
        else {}
    )
    kinds = {"kinds": scope.read.kinds} if scope is not None else {}
    enforce_ns = scope is not None and scope.read.enforce_namespace_queries
    if signals is not None:
        sig = (
            dataclasses.replace(signals, allowed_namespaces=scope.all_namespaces)
            if enforce_ns
            else signals
        )
    else:
        sig = Signals(allowed_namespaces=scope.all_namespaces if enforce_ns else None)
    tools = [*sig.tools(), *(kube or Kube(**ns, **nss, **kinds)).tools()]
    # The Kafka tools need `kubectl exec` into the broker. The in-cluster agent's RBAC grants no
    # exec (it would allow any command in the broker), so its image turns them off; consumer lag
    # and offsets still reach it through Prometheus (Strimzi's kafka-exporter).
    kafka_on = scope.read.kafka if scope is not None else None
    if kafka_on is None:
        kafka_on = os.environ.get("WATCHSTANDER_KAFKA_TOOLS", "1") != "0"
    if kafka is not None or kafka_on:
        tools += (kafka or KafkaAdmin(**ns)).tools()
    if knowledge:
        from .knowledge import Knowledge

        tools += Knowledge.load(*[d for d in knowledge.split(os.pathsep) if d]).tools()
    return tools


__all__ = ["KafkaAdmin", "Kube", "Signals", "Tool", "ToolBox", "read_tools"]
