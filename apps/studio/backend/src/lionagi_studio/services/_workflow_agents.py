# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Profile-backed turns for a pinned fixed workflow."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .workflow_compile import WorkflowCompileError

if TYPE_CHECKING:
    from lionhub.orchestration.spawn import (
        AgentProfile,
        _AgentProfileSource,
        _PreparedFixedWorkflowProfile,
    )


def _validate_agent_config(node_id: str, config: dict) -> None:
    extra = config.keys() - {"role", "prompt"}
    if extra:
        raise WorkflowCompileError(f"unsupported config field {min(extra)!r}", node_id=node_id)
    for field in ("role", "prompt"):
        if not isinstance(config.get(field), str) or not config[field].strip():
            raise WorkflowCompileError(
                f"config.{field} must be a non-empty string", node_id=node_id
            )


class _GateVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    verdict: Literal["approve", "approve_with_fixes", "reject"]
    findings: str


def _gate_result(raw: Any) -> dict:
    try:
        verdict = (
            _GateVerdict.model_validate_json(raw)
            if isinstance(raw, str)
            else _GateVerdict.model_validate(raw)
        )
    except ValidationError as exc:
        missing = (
            raw is None
            or isinstance(raw, str)
            and not raw.strip()
            or any(
                error["loc"] == ("verdict",) and error["type"] == "missing"
                for error in exc.errors(include_input=False, include_url=False)
            )
        )
        return {
            "verdict": "reject",
            "gate_verdict": "reject",
            "findings": "Missing gate verdict" if missing else "Invalid gate verdict or findings",
        }
    result = verdict.model_dump()
    if verdict.verdict == "reject":
        result["gate_verdict"] = "reject"
    return result


def _prepare_agent_profiles(
    roles: dict[str, str],
) -> tuple[dict[str, _PreparedFixedWorkflowProfile], dict[str, dict[str, Any]]]:
    from lionhub.orchestration import spawn

    profiles: dict[str, tuple[str, AgentProfile, _AgentProfileSource]] = {}
    for node_id, role in roles.items():
        if role in profiles:
            continue
        try:
            profile, source = spawn._load_agent_profile_with_source(role)
        except spawn._UnreadableAgentProfileError as exc:
            raise WorkflowCompileError(
                f"profile {role!r} could not be read", node_id=node_id
            ) from exc
        except spawn.AgentProfileNotFoundError as exc:
            raise WorkflowCompileError(
                f"profile {role!r} could not be found", node_id=node_id
            ) from exc
        except (OSError, ValueError) as exc:
            raise WorkflowCompileError(
                f"profile {role!r} could not be read", node_id=node_id
            ) from exc
        if profile.model is None or isinstance(profile.model, str) and not profile.model.strip():
            raise WorkflowCompileError(f"profile {role!r} declares no model", node_id=node_id)
        profiles[role] = node_id, profile, source

    prepared = {}
    identities = {}
    for role, (node_id, profile, source) in profiles.items():
        try:
            worker = spawn._prepare_fixed_workflow_profile(profile)
        except ValueError as exc:
            raise WorkflowCompileError(
                f"cannot build profile {role!r}: {exc}", node_id=node_id
            ) from exc
        prepared[role] = worker
        model, effort = worker.selection
        identities[role] = {
            "source_path": source.path,
            "content_hash": source.content_hash,
            "model": model.model,
            "effort": effort,
            "tool_settings": worker.tool_settings,
        }
    return prepared, {node_id: identities[role] for node_id, role in roles.items()}


async def _bind_agent_branches(
    builder: Any,
    node_ids: dict,
    roles: dict[str, str],
    profiles: dict[str, _PreparedFixedWorkflowProfile],
    session: Any,
) -> None:
    from lionhub.orchestration.runs import RUNS_ROOT, RunDir
    from lionhub.serve.cli.orchestrate import _orchestration as workers

    root = RUNS_ROOT / str(session.id)
    run = RunDir(str(session.id), root, root / "artifacts")
    env = workers.OrchestrationEnv(
        run=run,
        session=session,
        builder=builder,
        orc_branch=session.default_branch,
        orc_profile=None,
        orc_profile_name=None,
        default_model_spec="",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=None,
        mcp_servers={},
    )

    async def gate_turn(*, gate_branch: str, **turn) -> dict:
        # One recorded model turn. Only response validation maps to a reject. Provider
        # failures and cancellation retain the executor's ordinary failure semantics.
        branch = session.branches[gate_branch]
        raw = await branch.chat_and_record(response_format=_GateVerdict, **turn)
        return _gate_result(raw)

    has_gate = False
    for node_id, role in roles.items():
        operation = builder.graph.internal_nodes[node_ids[node_id]]
        # The stable authored id is a display identifier. Only the runtime UUID is a
        # filesystem component; Studio's own working directory is never an implicit grant.
        worker_id = str(operation.id)
        env.cwd = str(run.agent_artifact_dir(worker_id))
        prepared = profiles[role]
        try:
            branch, _, _, _ = await workers.build_worker_branch(
                env,
                agent_id=worker_id,
                explicit_name=node_id,
                role=role,
                grant_spawn=False,
                system_prompt_override=prepared.profile.system_prompt,
                _fixed_profile=prepared,
            )
        except ValueError as exc:
            raise WorkflowCompileError(
                f"cannot build profile {role!r}: {exc}", node_id=node_id
            ) from exc
        operation.branch_id = branch.id
        if operation.metadata.get("is_gate"):
            operation.parameters["gate_branch"] = str(branch.id)
            has_gate = True
    if has_gate:
        session.register_operation("workflow_gate", gate_turn)
