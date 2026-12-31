from __future__ import annotations

from collections.abc import Callable, Mapping

from hunter.automation.models import AutomationPipelinePlan
from hunter.execution.clock import FixedClock
from hunter.intelligence.engines.contracts import IntelligenceEngine
from hunter.intelligence.fusion import CrossEngineFusionEngine
from hunter.operational_corpus import monitor_due_predictions
from hunter.opportunity import OpportunityTimingEngine
from hunter.plugins.contracts import PersistenceAdapter, PipelineContext

EngineBuilder = Callable[[], IntelligenceEngine]


class AutomationPipelineExecutor:
    def __init__(
        self,
        *,
        pipeline_run: Callable[..., PipelineContext],
        engine_builders: Mapping[str, EngineBuilder],
        persistence_adapter: PersistenceAdapter | None = None,
    ) -> None:
        if not callable(pipeline_run):
            raise TypeError("pipeline_run must be callable")
        self.pipeline_run = pipeline_run
        self.engine_builders = engine_builders
        self.persistence_adapter = persistence_adapter

    def __call__(self, plan: AutomationPipelinePlan, context: PipelineContext) -> PipelineContext:
        if plan.job_kind == "real_market_validation":
            monitor_due_predictions()
            return context
        if plan.replay.as_of is not None:
            context.clock = FixedClock(plan.replay.as_of)
        context.persistence_policy = plan.persistence_policy
        if self.persistence_adapter is not None:
            context.persistence_adapter = self.persistence_adapter
        context.ensure_run(
            run_type=plan.run_type,
            target_id=plan.target.target_id,
            target_type=plan.target.target_type,
        )
        return self.pipeline_run(
            context=context,
            intelligence_engines=_engines(plan, self.engine_builders),
            persistence_adapter=context.persistence_adapter,
            fusion_engine=CrossEngineFusionEngine() if plan.run_fusion else None,
            fusion_target=plan.target if plan.run_fusion or plan.run_opportunity_timing else None,
            opportunity_timing_engine=OpportunityTimingEngine() if plan.run_opportunity_timing else None,
        )


def _engines(
    plan: AutomationPipelinePlan, builders: Mapping[str, EngineBuilder]
) -> tuple[IntelligenceEngine, ...] | None:
    if not plan.run_intelligence:
        return None
    selected = plan.selected_engines or tuple(sorted(builders))
    return tuple(builders[engine_id]() for engine_id in selected)
