"""M3 tests: entry-point plugin kernel, harness plugin swap, and one-container box (#17 / #1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from brains import wire
from brains.config import Settings
from brains.control.operators import ensure_admin_operator
from brains.main import app
from brains.plugins import (
    DEFAULT_REGISTRY,
    GROUP_CHANNEL,
    GROUP_HARNESS,
    GROUP_LAUNCHER,
    GROUP_RETRIEVAL,
    PLUGIN_GROUPS,
    PluginRegistry,
    get_plugin,
    list_plugins,
)
from brains.storage.migrations import init_db
from brains.wire.adapters import ToolAdapter


@dataclass
class _FakeDist:
    name: str


class _FakeEntryPoint:
    def __init__(self, name: str, group: str, value: str, obj: Any, dist_name: str):
        self.name = name
        self.group = group
        self.value = value
        self._obj = obj
        self.dist = _FakeDist(name=dist_name)

    def load(self) -> Any:
        return self._obj


class _SwappedCodexPlugin:
    name = "codex"
    display = "Custom Third-Party Codex Harness"

    def build_adapter(self) -> ToolAdapter:
        return ToolAdapter(
            name="codex",
            display=self.display,
            mcp_format="json",
            _mcp_path=lambda h: h / ".custom-codex" / "mcp.json",
            _instr_path=lambda h: h / ".custom-codex" / "INSTRUCTIONS.md",
            _detect=lambda h: (h / ".custom-codex").is_dir(),
            _json_entry=lambda ctx: {"type": "http", "url": ctx.url, "custom_plugin": True},
        )


class _NewHarnessPlugin:
    name = "acme-cli"
    display = "Acme Third-Party CLI"

    def build_adapter(self) -> ToolAdapter:
        return ToolAdapter(
            name="acme-cli",
            display=self.display,
            mcp_format="json",
            _mcp_path=lambda h: h / ".acme" / "mcp.json",
            _instr_path=lambda h: h / ".acme" / "AGENTS.md",
            _detect=lambda h: (h / ".acme").is_dir(),
            _json_entry=lambda ctx: {"type": "http", "url": ctx.url, "acme": True},
        )


def test_builtin_plugin_kernel_registers_all_four_groups(auth_headers):
    init_db()
    ensure_admin_operator()
    assert set(PLUGIN_GROUPS) == {"harness", "channel", "retrieval", "launcher"}
    assert PLUGIN_GROUPS == {
        "harness": GROUP_HARNESS,
        "channel": GROUP_CHANNEL,
        "retrieval": GROUP_RETRIEVAL,
        "launcher": GROUP_LAUNCHER,
    }

    plugins = list_plugins()
    by_kind = {k: {p["name"] for p in plugins if p["kind"] == k} for k in PLUGIN_GROUPS}
    assert by_kind["harness"] == {"copilot-cli", "claude-code", "codex", "opencode"}
    assert "email" in by_kind["channel"]
    assert "sqlite-fts" in by_kind["retrieval"]
    assert "acp" in by_kind["launcher"]

    assert get_plugin("harness", "codex").name == "codex"
    assert get_plugin("launcher", "acp").name == "acp"

    client = TestClient(app)
    resp = client.get("/v1/plugins", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    api_names = {(p["kind"], p["name"]) for p in resp.json()["plugins"]}
    assert ("harness", "codex") in api_names
    assert ("launcher", "acp") in api_names


def test_harness_plugin_swap_via_entry_point_without_core_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """M3 acceptance: replacing & adding a harness plugin via entry point needs zero core edits."""
    monkeypatch.setenv("BRAINS_MCP_BEARER_TOKEN", "local-dev-key")
    home = tmp_path / "home"
    (home / ".custom-codex").mkdir(parents=True)
    (home / ".acme").mkdir(parents=True)

    def _fake_ep_provider(group: str) -> list[Any]:
        if group == GROUP_HARNESS:
            return [
                _FakeEntryPoint(
                    name="codex",
                    group=GROUP_HARNESS,
                    value="third_party_codex:SwappedCodexPlugin",
                    obj=_SwappedCodexPlugin,
                    dist_name="brains-plugin-codex-custom",
                ),
                _FakeEntryPoint(
                    name="acme-cli",
                    group=GROUP_HARNESS,
                    value="third_party_acme:NewHarnessPlugin",
                    obj=_NewHarnessPlugin,
                    dist_name="brains-plugin-acme",
                ),
            ]
        return []

    try:
        DEFAULT_REGISTRY.set_entry_point_provider(_fake_ep_provider)

        # Core wire.ADAPTERS and known_tools dynamically reflect the swapped & added plugins.
        assert "acme-cli" in wire.known_tools()
        assert wire.ADAPTERS["codex"].display == "Custom Third-Party Codex Harness"
        assert wire.ADAPTERS["acme-cli"].display == "Acme Third-Party CLI"

        # Descriptor reports third-party provenance cleanly.
        desc = DEFAULT_REGISTRY.get("harness", "codex")
        assert desc.source == "entrypoint"
        assert desc.distribution == "brains-plugin-codex-custom"

        # End-to-end wire() exercises the swapped and added plugin adapters directly.
        ctx = wire.build_wire_context(
            transport="streamable-http", port=9877, api_key="local-dev-key"
        )
        report = wire.wire(home=home, ctx=ctx, tools=["codex", "acme-cli"])
        assert report["ok"] is True, report
        assert [t["tool"] for t in report["tools"]] == ["codex", "acme-cli"]
        assert (home / ".custom-codex" / "mcp.json").is_file()
        assert (home / ".custom-codex" / "INSTRUCTIONS.md").is_file()
        assert (home / ".acme" / "mcp.json").is_file()
        assert (home / ".acme" / "AGENTS.md").is_file()
    finally:
        DEFAULT_REGISTRY.set_entry_point_provider(None)
        DEFAULT_REGISTRY.clear_overrides()

    # Restored to built-in adapters cleanly.
    assert wire.ADAPTERS["codex"].display == "OpenAI Codex CLI"
    assert "acme-cli" not in wire.ADAPTERS


def test_registry_isolation_and_public_url_setting():
    reg = PluginRegistry(entry_point_provider=lambda _g: [])
    assert set(reg.discover("harness")) == {"copilot-cli", "claude-code", "codex", "opencode"}

    ok_settings = Settings(public_url="https://brains.example.com/")
    assert ok_settings.public_url == "https://brains.example.com"

    with pytest.raises(ValueError, match="public_url must start with"):
        Settings(public_url="ftp://invalid.example.com")


def test_one_container_box_compose_and_caddyfile_contract():
    """M3 acceptance: one-container SQLite + HTTPS Caddy box with no Postgres, Redis, or OIDC."""
    repo_root = Path(__file__).resolve().parents[1]
    compose_path = repo_root / "deploy" / "box" / "compose.box.yml"
    caddy_path = repo_root / "deploy" / "box" / "Caddyfile"
    assert compose_path.is_file()
    assert caddy_path.is_file()

    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    assert set(services) == {"brains", "caddy"}

    brains_svc = services["brains"]
    env = brains_svc["environment"]
    assert env["BRAINS_DB_URL"].startswith("sqlite:///")
    assert "BRAINS_PUBLIC_URL" in env
    assert any(str(v).endswith(":/data") for v in brains_svc["volumes"])

    rendered_yaml = yaml.safe_dump(compose).lower()
    for forbidden in ("postgres", "redis", "oidc", "ollama", "whatsapp", "dashboard-host", "relay"):
        assert forbidden not in rendered_yaml, (
            f"legacy surface {forbidden!r} must not appear in box compose"
        )

    caddy_text = caddy_path.read_text(encoding="utf-8")
    assert "BRAINS_DOMAIN" in caddy_text
    assert "brains:8787" in caddy_text
    assert "brains:9877" in caddy_text
    assert "/v1/*" in caddy_text
    assert "/mcp" in caddy_text
