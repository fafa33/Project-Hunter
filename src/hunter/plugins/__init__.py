"""Public Plugin contracts, loaded only when requested.

Contract imports must not initialize the dynamic Plugin discovery machinery.
Explicit finite exports preserve the public API and DPM's exact load contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hunter.plugins.contracts import PipelineContext, Plugin, PluginMetadata
    from hunter.plugins.manager import PluginManager
    from hunter.plugins.registry import PluginRegistry

__all__ = ["PipelineContext", "Plugin", "PluginManager", "PluginMetadata", "PluginRegistry"]


def __getattr__(name: str) -> Any:
    if name in ("PipelineContext", "Plugin", "PluginMetadata"):
        import hunter.plugins.contracts as component_0

        return getattr(component_0, name)
    if name in ("PluginManager",):
        import hunter.plugins.manager as component_1

        return getattr(component_1, name)
    if name in ("PluginRegistry",):
        import hunter.plugins.registry as component_2

        return getattr(component_2, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
