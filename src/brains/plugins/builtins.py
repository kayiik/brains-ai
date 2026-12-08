"""Built-in plugins shipped with the ``brains-ai`` distribution.

Each built-in plugin implements one of the four entry-point contracts and is
also declared in ``pyproject.toml`` under ``[project.entry-points.*]``. Any
installed third-party distribution declaring the same ``(kind, name)`` entry
point replaces the built-in plugin automatically without core code changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from brains.wire.adapters import BUILTIN_HARNESS_ADAPTERS, ToolAdapter


@dataclass(frozen=True)
class BuiltinHarnessPlugin:
    name: str
    display: str
    _adapter: ToolAdapter

    def build_adapter(self) -> ToolAdapter:
        return self._adapter


def copilot_cli_harness_plugin() -> BuiltinHarnessPlugin:
    adapter = BUILTIN_HARNESS_ADAPTERS["copilot-cli"]
    return BuiltinHarnessPlugin(name=adapter.name, display=adapter.display, _adapter=adapter)


def claude_code_harness_plugin() -> BuiltinHarnessPlugin:
    adapter = BUILTIN_HARNESS_ADAPTERS["claude-code"]
    return BuiltinHarnessPlugin(name=adapter.name, display=adapter.display, _adapter=adapter)


def codex_harness_plugin() -> BuiltinHarnessPlugin:
    adapter = BUILTIN_HARNESS_ADAPTERS["codex"]
    return BuiltinHarnessPlugin(name=adapter.name, display=adapter.display, _adapter=adapter)


def opencode_harness_plugin() -> BuiltinHarnessPlugin:
    adapter = BUILTIN_HARNESS_ADAPTERS["opencode"]
    return BuiltinHarnessPlugin(name=adapter.name, display=adapter.display, _adapter=adapter)


class EmailChannelPlugin:
    name = "email"
    display = "Owner SMTP courtesy email"

    def deliver(self, event: dict[str, Any]) -> dict[str, Any]:
        from brains.control.mailer import notify_ask

        code = str(event.get("code") or "")
        title = str(event.get("title") or "")
        if not code or not title:
            return {"status": "disabled", "attempted": False, "sent": False}
        return notify_ask(code, title)


class SqliteFtsRetrievalPlugin:
    name = "sqlite-fts"
    display = "SQLite FTS5 knowledge retrieval"

    def search(
        self, query: str, *, workspace_path: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        from brains.control.knowledge import search_knowledge

        return list(search_knowledge(query, workspace_path=workspace_path, limit=limit))


class AcpLauncherPlugin:
    name = "acp"
    display = "Generic Agent Client Protocol (ACP) launcher"

    def launch(self, spec: dict[str, Any]) -> dict[str, Any]:
        from brains.launcher.acp import launch_acp_session

        return launch_acp_session(spec)


def email_channel_plugin() -> EmailChannelPlugin:
    return EmailChannelPlugin()


def sqlite_fts_retrieval_plugin() -> SqliteFtsRetrievalPlugin:
    return SqliteFtsRetrievalPlugin()


def acp_launcher_plugin() -> AcpLauncherPlugin:
    return AcpLauncherPlugin()


def builtin_plugins_for(kind: str) -> dict[str, Any]:
    """Return fallback built-in plugin instances when package metadata is unavailable."""
    if kind == "harness":
        return {
            "copilot-cli": copilot_cli_harness_plugin(),
            "claude-code": claude_code_harness_plugin(),
            "codex": codex_harness_plugin(),
            "opencode": opencode_harness_plugin(),
        }
    if kind == "channel":
        return {"email": email_channel_plugin()}
    if kind == "retrieval":
        return {"sqlite-fts": sqlite_fts_retrieval_plugin()}
    if kind == "launcher":
        return {"acp": acp_launcher_plugin()}
    raise ValueError(f"unknown plugin kind: {kind}")
