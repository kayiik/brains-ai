"""Entry-point plugin contracts for Brains v2 (M3 / #17).

Brains keeps a small, stable control-plane core and loads variable edges
through standard ``importlib.metadata`` entry points:

* ``brains.plugins.harness`` — coding CLI/IDE connectors (wiring & detection)
* ``brains.plugins.channel`` — outbound/inbound operator notification channels
* ``brains.plugins.retrieval`` — knowledge & code retrieval backends
* ``brains.plugins.launcher`` — session/agent launchers (ACP-first)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

GROUP_HARNESS = "brains.plugins.harness"
GROUP_CHANNEL = "brains.plugins.channel"
GROUP_RETRIEVAL = "brains.plugins.retrieval"
GROUP_LAUNCHER = "brains.plugins.launcher"

PLUGIN_GROUPS: dict[str, str] = {
    "harness": GROUP_HARNESS,
    "channel": GROUP_CHANNEL,
    "retrieval": GROUP_RETRIEVAL,
    "launcher": GROUP_LAUNCHER,
}


@runtime_checkable
class HarnessPlugin(Protocol):
    """Supplies a ``ToolAdapter`` for wiring/detecting an external coding harness."""

    name: str
    display: str

    def build_adapter(self) -> Any: ...


@runtime_checkable
class ChannelPlugin(Protocol):
    """Delivers governed ask notifications or receives answers via an external channel."""

    name: str
    display: str

    def deliver(self, event: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class RetrievalPlugin(Protocol):
    """Provides bounded search over recorded knowledge or repository sources."""

    name: str
    display: str

    def search(
        self, query: str, *, workspace_path: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class LauncherPlugin(Protocol):
    """Starts and bridges a coding agent session (e.g. generic ACP)."""

    name: str
    display: str

    def launch(self, spec: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class PluginDescriptor:
    """Resolved plugin entry along with provenance metadata."""

    kind: str
    name: str
    source: str  # "override" | "entrypoint" | "builtin"
    distribution: str | None
    entry_point: str | None
    plugin: Any

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "display": getattr(self.plugin, "display", self.name),
            "source": self.source,
            "distribution": self.distribution,
            "entry_point": self.entry_point,
        }
