"""Built-in coding harness connectors split behind the ``brains.plugins.harness`` boundary.

Each Tier-1 harness (Copilot CLI, Claude Code, OpenAI Codex CLI, OpenCode) is
represented as a :class:`ToolAdapter` and exposed through an entry point in
``brains.plugins.harness``. Third-party packages can override or add harness
adapters via ``pyproject.toml`` entry points without modifying Brains core.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brains.mcp.transport import MCP_MODE_SSE


def _copilot_entry(ctx: Any) -> dict[str, Any]:
    if ctx.transport == "stdio":
        return {
            "command": ctx.python,
            "args": ctx.stdio_args(),
            "env": ctx.stdio_env(),
        }
    remote_type = "sse" if ctx.transport == MCP_MODE_SSE else "http"
    return {"type": remote_type, "url": ctx.url, "headers": ctx.auth_headers()}


def _claude_entry(ctx: Any) -> dict[str, Any]:
    if ctx.transport == "stdio":
        return {
            "type": "stdio",
            "command": ctx.python,
            "args": ctx.stdio_args(),
            "env": ctx.stdio_env(),
        }
    remote_type = "sse" if ctx.transport == MCP_MODE_SSE else "http"
    return {"type": remote_type, "url": ctx.url, "headers": ctx.auth_headers()}


def _opencode_entry(ctx: Any) -> dict[str, Any]:
    if ctx.transport == "stdio":
        return {
            "type": "local",
            "command": [ctx.python, *ctx.stdio_args()],
            "environment": ctx.stdio_env(),
            "enabled": True,
        }
    return {
        "type": "remote",
        "url": ctx.url,
        "headers": ctx.auth_headers(),
        "oauth": False,
        "enabled": True,
    }


def _codex_block(ctx: Any) -> str:
    if ctx.transport == "stdio":
        args = ", ".join(json.dumps(a) for a in ctx.stdio_args())
        lines = [
            "[mcp_servers.brains]",
            f"command = {json.dumps(ctx.python)}",
            f"args = [{args}]",
            "",
            "[mcp_servers.brains.env]",
            f"BRAINS_DB_URL = {json.dumps(ctx.db_url)}",
        ]
        return "\n".join(lines)
    lines = [
        "[mcp_servers.brains]",
        f"url = {json.dumps(ctx.url)}",
    ]
    if ctx.bearer_token_env_var:
        lines.append(f"bearer_token_env_var = {json.dumps(ctx.bearer_token_env_var)}")
    return "\n".join(lines)


@dataclass
class ToolAdapter:
    name: str
    display: str
    mcp_format: str  # "json" | "toml"
    _mcp_path: Callable[[Path], Path]
    _instr_path: Callable[[Path], Path]
    _detect: Callable[[Path], bool]
    _json_entry: Callable[[Any], dict[str, Any]] | None = None
    _toml_block: Callable[[Any], str] | None = None
    json_servers_key: str = "mcpServers"
    supports_sse: bool = True
    sse_experimental: bool = False
    wakeup_mode: str | None = None

    def mcp_path(self, home: Path) -> Path:
        return self._mcp_path(home)

    def instr_path(self, home: Path) -> Path:
        return self._instr_path(home)

    def detect(self, home: Path) -> bool:
        return self._detect(home)


BUILTIN_HARNESS_ADAPTERS: dict[str, ToolAdapter] = {
    "copilot-cli": ToolAdapter(
        name="copilot-cli",
        display="GitHub Copilot CLI",
        mcp_format="json",
        _mcp_path=lambda h: h / ".copilot" / "mcp-config.json",
        _instr_path=lambda h: h / ".copilot" / "copilot-instructions.md",
        _detect=lambda h: (h / ".copilot").is_dir(),
        _json_entry=_copilot_entry,
        wakeup_mode=None,
    ),
    "claude-code": ToolAdapter(
        name="claude-code",
        display="Claude Code",
        mcp_format="json",
        _mcp_path=lambda h: h / ".claude.json",
        _instr_path=lambda h: h / ".claude" / "CLAUDE.md",
        _detect=lambda h: (h / ".claude").is_dir() or (h / ".claude.json").exists(),
        _json_entry=_claude_entry,
        wakeup_mode="turn_boundary",
    ),
    "codex": ToolAdapter(
        name="codex",
        display="OpenAI Codex CLI",
        mcp_format="toml",
        _mcp_path=lambda h: h / ".codex" / "config.toml",
        _instr_path=lambda h: h / ".codex" / "AGENTS.md",
        _detect=lambda h: (h / ".codex").is_dir(),
        _toml_block=_codex_block,
        supports_sse=False,
    ),
    "opencode": ToolAdapter(
        name="opencode",
        display="OpenCode",
        mcp_format="json",
        _mcp_path=lambda h: h / ".config" / "opencode" / "opencode.json",
        _instr_path=lambda h: h / ".config" / "opencode" / "AGENTS.md",
        _detect=lambda h: (h / ".config" / "opencode").is_dir(),
        _json_entry=_opencode_entry,
        json_servers_key="mcp",
    ),
}
