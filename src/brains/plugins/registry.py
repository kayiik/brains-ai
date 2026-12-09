"""Entry-point plugin registry for Brains v2.

Resolution precedence for a given ``(kind, name)``:
1. Explicit runtime override registered via :meth:`PluginRegistry.register_override`
2. Third-party ``importlib.metadata`` entry point (distribution != ``brains-ai``)
3. Built-in ``importlib.metadata`` entry point (distribution == ``brains-ai``)
4. Fallback built-in factory (covers source checkouts without rebuilt dist-info)

This lets any third-party package replace a built-in harness, channel,
retrieval, or launcher plugin simply by installing a package that declares an
entry point in the corresponding ``brains.plugins.<kind>`` group, with zero
changes to Brains core.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import metadata as importlib_metadata
from typing import Any

from brains.plugins.builtins import builtin_plugins_for
from brains.plugins.contracts import PLUGIN_GROUPS, PluginDescriptor

CORE_DIST_NAMES = frozenset({"brains-ai", "brains_ai"})


def _instantiate(loaded: Any) -> Any:
    """Entry points may export either a class, zero-arg factory, or ready plugin instance."""
    if isinstance(loaded, type):
        return loaded()
    if (
        callable(loaded)
        and not hasattr(loaded, "build_adapter")
        and not hasattr(loaded, "deliver")
        and not hasattr(loaded, "search")
        and not hasattr(loaded, "launch")
    ):
        return loaded()
    return loaded


def _ep_dist_name(ep: Any) -> str | None:
    dist = getattr(ep, "dist", None)
    if dist is None:
        return None
    name = getattr(dist, "name", None)
    if isinstance(name, str) and name:
        return name
    meta = getattr(dist, "metadata", None)
    if meta is not None:
        val = meta.get("Name")
        if isinstance(val, str) and val:
            return val
    return None


def _default_entry_point_provider(group: str) -> list[Any]:
    return list(importlib_metadata.entry_points(group=group))


class PluginRegistry:
    """Discovers and resolves Brains plugins across all four entry-point groups."""

    def __init__(
        self,
        *,
        entry_point_provider: Callable[[str], list[Any]] | None = None,
    ) -> None:
        self._ep_provider = entry_point_provider or _default_entry_point_provider
        self._overrides: dict[tuple[str, str], PluginDescriptor] = {}

    def register_override(self, kind: str, name: str, plugin: Any) -> PluginDescriptor:
        if kind not in PLUGIN_GROUPS:
            raise ValueError(f"unknown plugin kind: {kind}")
        desc = PluginDescriptor(
            kind=kind,
            name=name,
            source="override",
            distribution=None,
            entry_point=None,
            plugin=plugin,
        )
        self._overrides[(kind, name)] = desc
        return desc

    def clear_overrides(self) -> None:
        self._overrides.clear()

    def set_entry_point_provider(self, provider: Callable[[str], list[Any]] | None) -> None:
        self._ep_provider = provider or _default_entry_point_provider

    def discover(self, kind: str) -> dict[str, PluginDescriptor]:
        if kind not in PLUGIN_GROUPS:
            raise ValueError(f"unknown plugin kind: {kind}")
        group = PLUGIN_GROUPS[kind]
        resolved: dict[str, PluginDescriptor] = {}

        # Layer 1: fallback built-ins (always available even without dist-info).
        for name, plugin in builtin_plugins_for(kind).items():
            resolved[name] = PluginDescriptor(
                kind=kind,
                name=name,
                source="builtin",
                distribution="brains-ai",
                entry_point=f"{group}:{name}",
                plugin=plugin,
            )

        # Layer 2 & 3: importlib.metadata entry points — built-in first, then third-party.
        eps = list(self._ep_provider(group))
        builtin_eps = [ep for ep in eps if (_ep_dist_name(ep) or "").lower() in CORE_DIST_NAMES]
        external_eps = [
            ep for ep in eps if (_ep_dist_name(ep) or "").lower() not in CORE_DIST_NAMES
        ]

        for is_external, batch in ((False, builtin_eps), (True, external_eps)):
            for ep in sorted(batch, key=lambda e: (e.name, getattr(e, "value", ""))):
                plugin = _instantiate(ep.load())
                dist_name = _ep_dist_name(ep)
                resolved[ep.name] = PluginDescriptor(
                    kind=kind,
                    name=ep.name,
                    source="entrypoint" if is_external else "builtin",
                    distribution=dist_name,
                    entry_point=getattr(ep, "value", None),
                    plugin=plugin,
                )

        # Layer 4: explicit runtime overrides.
        for (ov_kind, ov_name), desc in self._overrides.items():
            if ov_kind == kind:
                resolved[ov_name] = desc

        return resolved

    def get(self, kind: str, name: str) -> PluginDescriptor:
        discovered = self.discover(kind)
        if name not in discovered:
            raise KeyError(f"unknown {kind} plugin: {name}")
        return discovered[name]

    def list_all(self, kind: str | None = None) -> list[PluginDescriptor]:
        kinds = [kind] if kind is not None else list(PLUGIN_GROUPS)
        items: list[PluginDescriptor] = []
        for k in kinds:
            items.extend(self.discover(k).values())
        return items


DEFAULT_REGISTRY = PluginRegistry()


def get_plugin(kind: str, name: str) -> Any:
    return DEFAULT_REGISTRY.get(kind, name).plugin


def list_plugins(kind: str | None = None) -> list[dict[str, Any]]:
    return [desc.to_public_dict() for desc in DEFAULT_REGISTRY.list_all(kind)]


def load_harness_adapters() -> dict[str, Any]:
    """Build the active ``name -> ToolAdapter`` map from ``brains.plugins.harness``."""
    adapters: dict[str, Any] = {}
    for name, desc in DEFAULT_REGISTRY.discover("harness").items():
        plugin = desc.plugin
        if hasattr(plugin, "build_adapter"):
            adapters[name] = plugin.build_adapter()
        else:
            adapters[name] = plugin
    return adapters
