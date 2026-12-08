"""Brains v2 entry-point plugin kernel."""

from brains.plugins.contracts import (
    GROUP_CHANNEL,
    GROUP_HARNESS,
    GROUP_LAUNCHER,
    GROUP_RETRIEVAL,
    PLUGIN_GROUPS,
    ChannelPlugin,
    HarnessPlugin,
    LauncherPlugin,
    PluginDescriptor,
    RetrievalPlugin,
)
from brains.plugins.registry import (
    DEFAULT_REGISTRY,
    PluginRegistry,
    get_plugin,
    list_plugins,
    load_harness_adapters,
)

__all__ = [
    "ChannelPlugin",
    "DEFAULT_REGISTRY",
    "GROUP_CHANNEL",
    "GROUP_HARNESS",
    "GROUP_LAUNCHER",
    "GROUP_RETRIEVAL",
    "HarnessPlugin",
    "LauncherPlugin",
    "PLUGIN_GROUPS",
    "PluginDescriptor",
    "PluginRegistry",
    "RetrievalPlugin",
    "get_plugin",
    "list_plugins",
    "load_harness_adapters",
]
