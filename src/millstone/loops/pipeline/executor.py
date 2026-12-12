"""Pipeline executor — runs a PipelineDefinition, managing gates and checkpoints.

This is the single place where halting, checkpoint saving, and resume logic
lives, replacing all duplicated chaining in main() and run_cycle().
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from millstone.artifacts.models import Opportunity, OpportunityStatus
from millstone.loops.pipeline.pipeline import PipelineDefinition
from millstone.loops.pipeline.stage import HandoffKind, StageItem, StageResult
from millstone.loops.pipeline.stages import PlanStage
from millstone.runtime.decision_gate import DECISION_GATE_EXIT_CODE, DecisionGateHalt
from millstone.utils import progress

if TYPE_CHECKING:
    from millstone.runtime.orchestrator import Orchestrator


@dataclass
class PipelineCheckpoint:
    """Serializable checkpoint for pipeline resume.

    Attributes:
        completed_stage: Name of last completed stage (or "<name>_partial" for
            mid-batch failures).
        stage_index: Index into pipeline.stages.  For partial failures this is
            the index of the *failed* stage (resume re-enters it).
        items: Serialized StageItems pending for the next stage (or remaining
            items for partial resume).
        stage_data: Opaque stage-specific data for resume context.
        pending_mcp_syncs: Full MCP sync contract entries with ``type``,
            ``staging_file``, ``last_synced_index``, ``created_at``.
        completed_item_ids: *Input* artifact IDs already processed before a
            mid-batch failure.  On resume these are filtered from the stage's
            inputs so they are not reprocessed.
        pipeline_stages: Ordered list of stage names from the original pipeline.
            Persisted so that resume reconstructs the same pipeline shape
            instead of inferring one from a canonical stage order.
        partial_outputs: Outputs already approved before a batch stage halted.
    """

    completed_stage: str
    stage_index: int
    items: list[dict[str, Any]] = field(default_factory=list)
    stage_data: dict[str, Any] = field(default_factory=dict)
    pending_mcp_syncs: list[dict[str, Any]] = field(default_factory=list)
    completed_item_ids: list[str] = field(default_factory=list)
    pipeline_stages: list[str] = field(default_factory=list)
    partial_outputs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "completed_stage": self.completed_stage,
            "stage_index": self.stage_index,
            "items": self.items,
            "stage_data": self.stage_data,
            "pending_mcp_syncs": self.pending_mcp_syncs,
            "completed_item_ids": self.completed_item_ids,
            "pipeline_stages": self.pipeline_stages,
            "partial_outputs": self.partial_outputs,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PipelineCheckpoint:
        return cls(
            completed_stage=d["completed_stage"],
            stage_index=d["stage_index"],
            items=d.get("items", []),
            stage_data=d.get("stage_data", {}),
            pending_mcp_syncs=d.get("pending_mcp_syncs", []),
            completed_item_ids=d.get("completed_item_ids", []),
            pipeline_stages=d.get("pipeline_stages", []),
            partial_outputs=d.get("partial_outputs", []),
        )


class PipelineExecutor:
    """Executes a PipelineDefinition, managing gates and checkpoints."""

    def __init__(
        self,
        pipeline: PipelineDefinition,
        orchestrator: Orchestrator,
        enforce_gates: bool = True,
    ) -> None:
        self.pipeline = pipeline
        self.orchestrator = orchestrator
        self.enforce_gates = enforce_gates

    def run(
        self,
        *,
        initial_items: list[StageItem] | None = None,
        resume_from: PipelineCheckpoint | None = None,
    ) -> int:
        """Execute the pipeline.  Returns exit code (0=success, 1=failure/halt)."""
        # Capture original pipeline shape for checkpoints
        self._stage_names = [s.name for s in self.pipeline.stages]

        # Validate pipeline
        final_plan = (
            resume_from and resume_from.completed_stage == "plan" and not self.pipeline.stages
        )
        errors = [] if final_plan else self.pipeline.validate()
        if errors:
            for e in errors:
                progress(f"Pipeline validation error: {e}")
            return 1

        # Run preflights
        for pf in self.pipeline.preflights:
            try:
                pf.check()
            except Exception as exc:
                progress(f"Preflight failed ({pf.description}): {exc}")
                return 1

        # Determine starting point
        partial_outputs: list[StageItem] = []
        pending = []
        if resume_from:
            # Sync any pending MCP writes from the checkpoint
            if resume_from.completed_stage == "plan_partial":
                pending = resume_from.pending_mcp_syncs
            elif resume_from.pending_mcp_syncs:
                self.orchestrator._sync_pending_mcp_writes(  # noqa: SLF001
                    resume_from.pending_mcp_syncs
                )
                if any(entry.get("task_id_map") for entry in resume_from.pending_mcp_syncs):
                    self._remap_published_tasks(resume_from)

            is_partial = resume_from.completed_stage.endswith("_partial")
            completed = resume_from.completed_stage.removesuffix("_partial")
            # Rebuilt pipelines contain only the remaining stages. A position from
            # the original pipeline no longer identifies a stage in that list.
            start_index = 0
            if completed in self._stage_names:
                start_index = self._stage_names.index(completed) + (0 if is_partial else 1)

            current_items = self._deserialize_items(resume_from.items)
            partial_outputs = self._deserialize_items(resume_from.partial_outputs)

            # For partial resume, filter out already-completed items
            if is_partial and resume_from.completed_item_ids:
                completed_set = set(resume_from.completed_item_ids)
                current_items = [
                    item for item in current_items if item.artifact_id not in completed_set
                ]
        else:
            start_index = 0
            current_items = initial_items or []

        for i in range(start_index, len(self.pipeline.stages)):
            stage = self.pipeline.stages[i]

            # Skip stages that require inputs when none are available.
            # This handles the zero-tasks case: PlanStage succeeds but
            # produces no WORKLIST items, so ExecuteStage is skipped.
            if stage.input_kind is not None and not current_items:
                progress(f"Pipeline stage: {stage.name} — skipped (no items)")
                continue

            progress(f"Pipeline stage: {stage.name}")

            if isinstance(stage, PlanStage) and stage.prepare(current_items):
                self._save_checkpoint(
                    PipelineCheckpoint(
                        completed_stage="plan_partial",
                        stage_index=i,
                        items=self._serialize_items(current_items),
                        pipeline_stages=self._stage_names,
                        partial_outputs=self._serialize_items(partial_outputs),
                        pending_mcp_syncs=pending,
                    )
                )

            # Execute stage
            try:
                result = stage.execute(current_items)
            except DecisionGateHalt as exc:
                checkpoint = PipelineCheckpoint(
                    completed_stage=f"{stage.name}_partial",
                    stage_index=i,
                    items=self._serialize_items(current_items),
                    pending_mcp_syncs=[],
                    pipeline_stages=self._stage_names,
                )
                self._save_checkpoint(checkpoint)
                self.orchestrator.save_decision_gate(exc.gate)
                progress(f"Stage '{stage.name}' halted for an explicit supervisor decision.")
                self.orchestrator._print_decision_gate(exc.gate)  # noqa: SLF001
                return DECISION_GATE_EXIT_CODE

            if pending:
                result.pending_mcp_syncs = [*pending, *result.pending_mcp_syncs]
                pending = []
            if not result.success:
                # Always save a failure checkpoint so --continue can resume
                # with preserved inputs, pipeline shape, and injected text.
                # Track which *input* IDs were consumed (not output IDs).
                # Stages process inputs sequentially — N outputs means the
                # first N inputs were successfully processed.
                n_completed = len(result.outputs)
                consumed_input_ids = [item.artifact_id for item in current_items[:n_completed]]
                checkpoint = PipelineCheckpoint(
                    completed_stage=f"{stage.name}_partial",
                    stage_index=i,
                    items=self._serialize_items(current_items),
                    completed_item_ids=consumed_input_ids,
                    pending_mcp_syncs=result.pending_mcp_syncs,
                    pipeline_stages=self._stage_names,
                    partial_outputs=self._serialize_items([*partial_outputs, *result.outputs]),
                )
                self._save_checkpoint(checkpoint)
                if n_completed > 0:
                    progress(
                        f"Partial progress saved ({n_completed} of "
                        f"{len(current_items)} items). "
                        "Resume with: millstone --continue"
                    )
                else:
                    progress(
                        f"Stage '{stage.name}' failed: {result.error}  "
                        "Resume with: millstone --continue"
                    )
                return 1

            # Apply selection strategy for outputs of this stage
            if partial_outputs:
                result.outputs = [*partial_outputs, *result.outputs]
                partial_outputs = []
            selection = self.pipeline.selections.get(stage.name)
            current_items = selection.apply(result.outputs, result) if selection else result.outputs

            # Check for approval gate after this stage
            gate = self.pipeline.gates.get(stage.name)
            empty_analysis = stage.name == "analyze" and result.checkpoint_data.get(
                "analyze_result", {}
            ).get("no_opportunities")
            if gate and gate.enabled and self.enforce_gates and not empty_analysis:
                return self._halt_at_gate(gate, stage.name, i, result, current_items)

            if (
                stage.name == "plan"
                and result.pending_mcp_syncs
                and (
                    i + 1 < len(self.pipeline.stages)
                    or any(e["type"] == "local_tasks" for e in result.pending_mcp_syncs)
                )
            ):
                checkpoint = PipelineCheckpoint(
                    completed_stage=stage.name,
                    stage_index=i,
                    items=self._serialize_items(current_items),
                    pending_mcp_syncs=result.pending_mcp_syncs,
                    pipeline_stages=self._stage_names,
                )
                self._save_checkpoint(checkpoint)
                self.orchestrator._sync_pending_mcp_writes(checkpoint.pending_mcp_syncs)  # noqa: SLF001
                self._remap_published_tasks(checkpoint)
                current_items = self._deserialize_items(checkpoint.items)
                if i + 1 == len(self.pipeline.stages):
                    self.orchestrator.clear_state()

        return 0

    # -- Checkpoint helpers --------------------------------------------------

    def _halt_at_gate(
        self,
        gate: Any,
        stage_name: str,
        stage_index: int,
        result: StageResult,
        selected_items: list[StageItem],
    ) -> int:
        """Halt the pipeline at an approval gate and save checkpoint."""
        progress("")
        progress("=" * 60)
        progress(f"APPROVAL GATE: {gate.gate_name}")
        progress("=" * 60)
        progress("")
        progress("Re-run with: millstone --continue")
        progress("Or run with --no-approve for fully autonomous operation.")

        checkpoint = PipelineCheckpoint(
            completed_stage=stage_name,
            stage_index=stage_index,
            items=self._serialize_items(selected_items),
            stage_data=result.checkpoint_data,
            pending_mcp_syncs=result.pending_mcp_syncs,
            pipeline_stages=self._stage_names,
        )
        self._save_checkpoint(checkpoint)
        return 0

    def _save_checkpoint(self, checkpoint: PipelineCheckpoint) -> None:
        """Persist checkpoint via orchestrator's state mechanism."""
        self.orchestrator.save_outer_loop_checkpoint(
            checkpoint.completed_stage,
            pipeline_checkpoint=checkpoint.to_dict(),
        )

    def _remap_published_tasks(self, checkpoint: PipelineCheckpoint) -> None:
        """Save provider IDs before entering execution, including on a resumed run."""
        mappings = {
            e["staging_file"]: e.get("task_id_map", {}) for e in checkpoint.pending_mcp_syncs
        }
        for item in [*checkpoint.items, *checkpoint.partial_outputs]:
            metadata = item["metadata"]
            if (
                metadata.get("staging_file") not in mappings
                or metadata.get("approved_task_ids") is None
            ):
                continue
            id_map = mappings[metadata["staging_file"]]
            metadata["approved_task_ids"] = [
                id_map[task_id] for task_id in metadata["approved_task_ids"]
            ]
        checkpoint.pending_mcp_syncs = []
        self._save_checkpoint(checkpoint)

    # -- Serialization -------------------------------------------------------

    def _serialize_items(self, items: list[StageItem]) -> list[dict[str, Any]]:
        """Serialize StageItems for checkpoint persistence.

        For injected items (raw text), the ``original_text`` in metadata
        preserves the full content for faithful resume. Persist selected opportunity
        evidence as well so a provider edit cannot change the objective on resume.
        """
        serialized = []
        for item in items:
            entry: dict[str, Any] = {
                "kind": item.kind.value,
                "artifact_id": item.artifact_id,
                "source_stage": item.source_stage,
                "parent_id": item.parent_id,
                "metadata": item.metadata,
            }
            # Persist raw artifact content for strings (injected text, design refs)
            if isinstance(item.artifact, str):
                entry["artifact_text"] = item.artifact
            elif isinstance(item.artifact, Opportunity):
                entry["opportunity_snapshot"] = asdict(item.artifact)
            serialized.append(entry)
        return serialized

    def _deserialize_items(self, data: list[dict[str, Any]]) -> list[StageItem]:
        """Reconstruct StageItems from checkpoint data.

        Injected items are restored from persisted ``artifact_text`` or
        ``metadata.original_text``.  Provider-backed items are re-loaded
        from the appropriate provider using kind + ID.
        """
        items = []
        for d in data:
            kind = HandoffKind(d["kind"])
            metadata = d.get("metadata", {})

            snapshot = d.get("opportunity_snapshot")
            if kind == HandoffKind.OPPORTUNITY and snapshot:
                artifact = Opportunity(
                    **{**snapshot, "status": OpportunityStatus(snapshot["status"])}
                )
            else:
                artifact_text = d.get("artifact_text") or metadata.get("original_text")
                artifact = artifact_text or self._load_artifact(kind, d["artifact_id"])

            items.append(
                StageItem(
                    kind=kind,
                    artifact=artifact,
                    artifact_id=d["artifact_id"],
                    source_stage=d.get("source_stage"),
                    parent_id=d.get("parent_id"),
                    metadata=metadata,
                )
            )
        return items

    def _load_artifact(self, kind: HandoffKind, artifact_id: str) -> Any:
        """Load a provider-backed artifact by kind and ID."""
        olm = self.orchestrator._outer_loop_manager  # noqa: SLF001
        if kind == HandoffKind.OPPORTUNITY:
            opp = olm.opportunity_provider.get_opportunity(artifact_id)
            return opp if opp is not None else artifact_id
        elif kind == HandoffKind.DESIGN:
            design = olm.design_provider.get_design(artifact_id)
            return design if design is not None else artifact_id
        elif kind == HandoffKind.WORKLIST:
            return artifact_id
        return artifact_id
