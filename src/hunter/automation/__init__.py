"""Public component exports, resolved only when requested.

Importing a submodule must not initialize unrelated execution, transport or
knowledge components. Explicit lazy branches retain the public API and give
DPM a static, exact export contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hunter.automation.configuration import AutomationConfig, automation_config_from_mapping, load_automation_config
    from hunter.automation.locking import InProcessAutomationLock
    from hunter.automation.models import AutomationJob, AutomationRun, AutomationSchedule
    from hunter.automation.n8n import (
        N8N_DESTINATION,
        N8N_TRANSPORT_IDENTITY,
        N8N_TRANSPORT_VERSION,
        N8N_WEBHOOK_TIMEOUT_ENV,
        N8N_WEBHOOK_TOKEN_ENV,
        N8N_WEBHOOK_URL_ENV,
        N8nPromptAutomationTransport,
        build_n8n_prompt_automation_dispatcher,
    )
    from hunter.automation.n8n_handoff import (
        PROMPT_AUTOMATION_HANDOFF_SCHEMA_VERSION,
        N8nPromptAutomationWorker,
        PromptAutomationEnvelopeHandoff,
        PromptAutomationHandoffError,
        serialize_prompt_automation_handoff,
    )
    from hunter.automation.runner import AutomationJobRunner
    from hunter.automation.scheduler import AutomationScheduler

__all__ = [
    "AutomationConfig",
    "AutomationJob",
    "AutomationJobRunner",
    "AutomationRun",
    "AutomationSchedule",
    "AutomationScheduler",
    "InProcessAutomationLock",
    "N8N_DESTINATION",
    "N8N_TRANSPORT_IDENTITY",
    "N8N_TRANSPORT_VERSION",
    "N8N_WEBHOOK_TIMEOUT_ENV",
    "N8N_WEBHOOK_TOKEN_ENV",
    "N8N_WEBHOOK_URL_ENV",
    "N8nPromptAutomationTransport",
    "N8nPromptAutomationWorker",
    "PROMPT_AUTOMATION_HANDOFF_SCHEMA_VERSION",
    "PromptAutomationEnvelopeHandoff",
    "PromptAutomationHandoffError",
    "automation_config_from_mapping",
    "build_n8n_prompt_automation_dispatcher",
    "load_automation_config",
    "serialize_prompt_automation_handoff",
]


def __getattr__(name: str) -> Any:
    if name in ("AutomationConfig", "automation_config_from_mapping", "load_automation_config"):
        import hunter.automation.configuration as component_0

        return getattr(component_0, name)
    if name in ("InProcessAutomationLock",):
        import hunter.automation.locking as component_1

        return getattr(component_1, name)
    if name in ("AutomationJob", "AutomationRun", "AutomationSchedule"):
        import hunter.automation.models as component_2

        return getattr(component_2, name)
    if name in (
        "N8N_DESTINATION",
        "N8N_TRANSPORT_IDENTITY",
        "N8N_TRANSPORT_VERSION",
        "N8N_WEBHOOK_TIMEOUT_ENV",
        "N8N_WEBHOOK_TOKEN_ENV",
        "N8N_WEBHOOK_URL_ENV",
        "N8nPromptAutomationTransport",
        "build_n8n_prompt_automation_dispatcher",
    ):
        import hunter.automation.n8n as component_3

        return getattr(component_3, name)
    if name in (
        "PROMPT_AUTOMATION_HANDOFF_SCHEMA_VERSION",
        "N8nPromptAutomationWorker",
        "PromptAutomationEnvelopeHandoff",
        "PromptAutomationHandoffError",
        "serialize_prompt_automation_handoff",
    ):
        import hunter.automation.n8n_handoff as component_4

        return getattr(component_4, name)
    if name in ("AutomationJobRunner",):
        import hunter.automation.runner as component_5

        return getattr(component_5, name)
    if name in ("AutomationScheduler",):
        import hunter.automation.scheduler as component_6

        return getattr(component_6, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
