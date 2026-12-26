"""Canonical lifecycle for one captured, assessed agent leaf."""

import functools
import math
import os
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING

from ..core.contract_logger import ContractLogger
from ..runtime.factory import RuntimeFactory
from . import frontend, process, records, workspace
from .containment import check_request
from .events import EventEmitter
from .models import (
    Artifact,
    ArtifactSet,
    BaselineSnapshot,
    CheckObservation,
    ContractError,
    LeafPlan,
    Outcome,
    ProcessObservation,
    RepairContext,
    RunResult,
)
from .stream import ContractStreamDecoder
from .subagents import SubagentLog

if TYPE_CHECKING:
    from .member import Member


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ContractError("The attempt watchdog expired.", code="attempt_deadline")
    return remaining


def _producer_failure(observation: ProcessObservation) -> str | None:
    if observation.stop_reason:
        return observation.stop_reason
    if not observation.cleanup_confirmed:
        return "producer_stop_unconfirmed"
    if observation.error or observation.returncode != 0:
        return "producer_failed"
    return None


def _run_checks(
    plan: LeafPlan,
    snapshot: BaselineSnapshot,
    artifact: Artifact | ArtifactSet,
    store: records.AttemptStore,
    events: EventEmitter,
    deadline: float,
    observations: list[CheckObservation],
) -> str | None:
    """Run every eligible criterion against an independent captured subject."""
    for check in plan.contract.checks:
        _remaining(deadline)
        events.emit("check_started", name=check.name, command=check.command)
        check_root = workspace.prepare_check_workspace(
            snapshot, artifact, store.directory, check.name
        )
        integrity_ok = workspace.verify_check_integrity(snapshot, artifact, check_root)
        decoder = ContractStreamDecoder(
            events,
            limits=plan.limits,
            source="checker",
            label=check.name,
            json_stdout=False,
        )
        if not integrity_ok:
            observation = ProcessObservation(
                returncode=None, error="The supplied subject or check resources changed."
            )
        else:
            store.update("checks", active_check=check.name)
            request = check_request(
                check.command,
                check_root,
                _remaining(deadline),
            )
            observation = process.supervise_process(
                request,
                on_bytes=decoder.feed,
                on_started=lambda pid, pgid, name=check.name: store.update(
                    "checks", active_check=name, child_pid=pid, child_pgid=pgid
                ),
                events=events,
                limits=plan.limits,
            )
        decoder.finish()
        workspace.forget_files()
        integrity_ok = integrity_ok and workspace.verify_check_integrity(
            snapshot, artifact, check_root
        )
        normalized = records.normalize_check(observation, integrity_ok=integrity_ok)
        reason = (
            observation.error
            or observation.stop_reason
            or (
                f"Check '{check.name}' exited {observation.returncode}."
                if integrity_ok
                else "The supplied subject or check resources changed."
            )
        )
        checked = CheckObservation(
            name=check.name,
            command=check.command,
            process=observation,
            normalized=normalized,
            subject_digest=artifact.sha256,
            resources_digest=snapshot.resources_digest,
            reason=reason,
        )
        observations.append(checked)
        store.update("checks", checks=tuple(observations), active_check=None)
        events.emit("check_finished", observation=checked)
        if observation.stop_reason and observation.stop_reason != "timeout":
            return observation.stop_reason
        if not observation.cleanup_confirmed:
            return "checker_stop_unconfirmed"
        if time.monotonic() >= deadline:
            return "attempt_deadline"
    return None


def run_contract(
    plan: LeafPlan,
    *,
    logger: ContractLogger,
    allow_advisory: bool = False,
    consent_source: str = "flag",
    allow_unproven_inputs: bool | None = None,
    announce_result: bool = True,
    member: "Member | None" = None,
) -> RunResult:
    """Dispatch an authored budget without changing ordinary one-attempt execution."""
    runner = run_attempt
    if plan.contract.budget is not None:
        from .repair import run_repair

        _admit(plan, allow_advisory)
        runner = run_repair
    elif member:
        from .repair import run_member

        runner = run_member
    result = runner(
        plan,
        logger=logger,
        allow_advisory=allow_advisory,
        consent_source=consent_source,
        allow_unproven_inputs=allow_unproven_inputs,
        announce_result=announce_result,
        **({"member": member} if member else {}),
    )
    if member and result.outcome is Outcome.REJECTED:
        member.rejected(result, again=False)
    return result


def _admit(plan: LeafPlan, allow_advisory: bool) -> None:
    """Revalidate the original authority on every fresh attempt."""
    if plan.deferred_inputs:
        raise ContractError("Preview dependencies cannot be executed.", code="unresolved_inputs")
    if not allow_advisory:
        raise ContractError(
            "Copilot and checks can read or change files, use the network, and use "
            "available login details. Run only contracts you trust. Add "
            "--allow-host-access to allow this run; policy still applies.",
            code="advisory_consent_required",
            outcome=Outcome.UNPROVEN,
        )
    current_plan = frontend.plan_contract(
        plan.contract.path,
        plan.project_root,
        harness=plan.harness,
        model=plan.model,
        limits=plan.limits,
        source=plan.source,
        imports_root=plan.imports_root,
        apm_backend=plan.apm_backend,
        packages=plan.packages,
        deferred_inputs=plan.deferred_inputs,
        input_bindings=plan.input_bindings,
        chain_outputs=plan.chain_outputs,
        input_inventory=plan.input_inventory,
        project_snapshot=plan.project_snapshot,
    )
    if current_plan != plan:
        raise ContractError(
            "Contract source, installed context or native prerequisites changed. Plan again.",
            code="plan_changed",
        )


_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?")


@functools.lru_cache(maxsize=16)
def _probe(executable: str, harness: str, signature: tuple[int, int]) -> str | None:
    if harness == "replay":
        from ..version import get_version

        return get_version()
    try:
        completed = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    text = (completed.stdout or completed.stderr)[:4096].decode("utf-8", "replace")
    match = _VERSION.search(text)
    return match.group(0)[:64] if match else None


def harness_version(plan: LeafPlan) -> str | None:
    """``<harness> --version``, probed once per executable at run start; None if unknown.

    Never fails a run: the version is an informational self-report of the harness.
    """
    try:
        info = os.stat(plan.executable)
    except OSError:
        return None
    return _probe(str(plan.executable), plan.harness, (info.st_size, info.st_mtime_ns))


def run_attempt(
    plan: LeafPlan,
    *,
    logger: ContractLogger,
    allow_advisory: bool = False,
    consent_source: str = "flag",
    allow_unproven_inputs: bool | None = None,
    announce_result: bool = True,
    shared_deadline: float | None = None,
    repair_context: RepairContext | None = None,
    on_created: Callable[[records.AttemptStore], None] | None = None,
    member: "Member | None" = None,
) -> RunResult:
    """Admit, execute, capture, assess and atomically record one fresh run."""
    _admit(plan, allow_advisory)
    plan = replace(plan, executable_version=harness_version(plan))
    policy = (
        records.handoff_policy(allow_unproven_inputs) if allow_unproven_inputs is not None else None
    )
    store = records.AttemptStore.create(plan, consent_source=consent_source, handoff_policy=policy)
    if repair_context is not None:
        store.update(
            "admitted",
            controller={
                "record": str(repair_context.controller),
                "attempt": repair_context.attempt,
            },
        )
    if on_created is not None:
        on_created(store)
    events = EventEmitter(store.run_id, logger.on_event)
    artifact: Artifact | ArtifactSet | None = None
    checks: list[CheckObservation] = []
    stop_reason: str | None = None
    observed_models: tuple[str, ...] = ()
    native_exports = ()
    seat = producer = None
    refused = ""
    completed = False
    # APMX sets no time of its own: a contract's budget does, and the job around it.
    deadline = math.inf if shared_deadline is None else shared_deadline
    try:
        logger.attach_run(store.run_id, store.directory)
        events.emit(
            "selected",
            contract=str(
                (plan.source.original_root or plan.source.root) / plan.source.contract_relative_path
                if plan.source
                else plan.contract.path
            ),
            contract_relative_path=plan.source.contract_relative_path if plan.source else None,
            package_ref=plan.source.package_ref if plan.source else None,
            caller_root=str(plan.project_root),
            produces=plan.contract.output_label,
            needs=plan.contract.needs,
            harness=plan.harness,
            model=plan.model,
            run_directory=str(store.directory),
        )
        events.emit("phase", name="preflight")
        store.update("preflight")
        snapshot = workspace.capture_workspace(
            plan, store.directory, member.root if member else None
        )
        bindings = {item.artifact.relative_path: item for item in plan.input_bindings}
        for entry in snapshot.files:
            if entry.relative_path in plan.contract.needs:
                binding = bindings.get(entry.relative_path)
                events.emit(
                    "input_captured",
                    entry=entry,
                    origin="checked upstream output" if binding else "application",
                    producer_record=str(binding.record_path) if binding else "",
                )
        events.emit("workspace_captured", files=len(snapshot.files))
        if repair_context is not None:
            snapshot = workspace.prepare_repair_context(plan, snapshot, repair_context)
        store.update("execution", baseline=snapshot)
        if member:
            from .member import Seat

            seat = Seat(member, plan, snapshot, store.directory)
            store.update("execution", member=seat.facts())
        events.emit("phase", name="execution")
        if seat:
            from ..runtime.member_launch import launch

            request = launch(plan, snapshot, seat, timeout_seconds=_remaining(deadline))
        else:
            runtime = RuntimeFactory.get_runtime_by_name(plan.harness, plan.model)
            request = runtime.build_contract_request(
                plan, snapshot, store.directory, timeout_seconds=_remaining(deadline)
            )
        request = replace(
            request, timeout_seconds=min(request.timeout_seconds, _remaining(deadline))
        )
        store.update("execution", native_controls=request.control_observations)
        decoder = RuntimeFactory.get_contract_decoder(plan.harness, events, limits=plan.limits)
        decoder.subagents = SubagentLog(store.directory)
        decoder.sandbox_required = seat is not None

        def started(pid: int, pgid: int | None) -> None:
            store.update("execution", child_pid=pid, child_pgid=pgid)
            if seat:
                seat.started(pid)

        with seat.serve(request.timeout_seconds, decoder.subagents) if seat else nullcontext():
            producer = process.supervise_process(
                request,
                on_bytes=decoder.feed,
                on_started=started,
                events=events,
                limits=plan.limits,
            )
        decoder.finish()
        workspace.forget_files()
        if seat:
            decoder.add_requests(seat.mail.hired)
        completed = decoder.completion_seen and decoder.native_exit_code == 0
        ended = completed and producer.returncode == 0 and producer.cleanup_confirmed
        if seat and ended and producer.stop_reason == "lingering_children":
            # A forgotten background command doesn't stop a member. `residual_group` names it.
            producer = replace(producer, stop_reason=None)
            left, runs = process.describe_leftovers(producer, "agent")
            if runs:
                events.emit(
                    "diagnostic",
                    severity="warning",
                    message=left,
                    action="Stop it if you don't need it.",
                )
        observed_models = tuple(decoder.observed_models)
        store.update(
            "execution",
            producer=producer,
            observed_models=observed_models,
            native_reported_exit_code=decoder.native_exit_code,
            native_completion_observed=decoder.completion_seen,
            native_usage=decoder.native_usage,
            subagents=decoder.subagents.summary(),
        )
        stop_reason = _producer_failure(producer)
        if decoder.native_exit_code not in (None, 0):
            stop_reason = stop_reason or "native_reported_failure"
        if decoder.protocol_error:
            stop_reason = stop_reason or "native_protocol_error"
            events.emit(
                "diagnostic",
                severity="error",
                message=decoder.protocol_error,
                action="Inspect the retained native transcript before retrying.",
            )
        if not stop_reason and not decoder.completion_seen:
            stop_reason = "native_completion_unobserved"
        if stop_reason == "lingering_children":
            left, runs = process.describe_leftovers(producer, "agent")
            events.emit(
                "diagnostic",
                severity="error",
                message=left,
                action="The checks didn't run. "
                + ("Stop it, then run" if runs else "Run")
                + " again.",
            )
        elif stop_reason:
            events.emit(
                "diagnostic",
                severity="error",
                message=producer.error or f"Native execution did not complete: {stop_reason}.",
                action="Inspect the native transcript and execution prerequisites.",
            )
        # An interrupted member's files stay as they are; it goes on with them.
        if producer.cleanup_confirmed and not (seat and stop_reason):
            if not stop_reason:
                _remaining(deadline)
            events.emit("phase", name="capture")
            store.update("capture")
            if seat:
                artifact, refused = seat.deliver()
            else:
                artifact = workspace.capture_output(
                    snapshot, plan.contract.produces, store.directory
                )
            store.update("capture", artifact=artifact)
        if not stop_reason and "artifact_tools" in request.control_observations:
            from ..runtime.artifact_tools import capture_exports

            native_exports = capture_exports(
                store.directory,
                artifact,
                snapshot,
                subagent_failures=decoder.subagent_tool_failures,
            )
        if not stop_reason:
            if refused:
                checks.append(records.refusal(refused, snapshot))
                store.update("checks", checks=tuple(checks))
                events.emit("check_finished", observation=checks[0])
            elif artifact is not None:
                events.emit("phase", name="checks")
                stop_reason = _run_checks(plan, snapshot, artifact, store, events, deadline, checks)
            else:
                events.emit(
                    "diagnostic",
                    severity="warning",
                    message=f"The complete delivery ({plan.contract.output_label}) was not produced.",
                    action="Inspect the contract and retained native transcript, then rerun.",
                )
    except KeyboardInterrupt:
        stop_reason = "cancelled"
        events.emit("stop_requested", reason="cancelled")
    except (ContractError, OSError) as exc:
        stop_reason = stop_reason or (
            exc.code if isinstance(exc, ContractError) else "filesystem_error"
        )
        events.emit(
            "diagnostic",
            severity="error",
            message=str(exc),
            action="Inspect the retained record and resolve the reported failure.",
        )
    seen = {}
    if seat:
        seen["member"], problem = seat.finish(producer, completed)
        if problem:
            events.emit(
                "diagnostic",
                severity="warning",
                message=problem,
                action="An organization or a setting may forbid plug-in hooks. See docs/member.md.",
            )
    events.emit("phase", name="record")
    result = RunResult(
        run_id=store.run_id,
        run_directory=store.directory,
        consent_source=consent_source,
        handoff_policy=policy,
        retained_provenance=store.retained_provenance,
        native_exports=native_exports,
        outcome=records.reduce_outcome(artifact, tuple(checks), stop_reason),
        artifact=artifact,
        checks=tuple(checks),
        stop_reason=stop_reason,
        requested_model=plan.model,
        observed_models=observed_models,
    )
    try:
        logger.close()
        store.update("record", transcript_retention=logger.transcript_metadata, **seen)
    except (OSError, KeyboardInterrupt) as exc:
        store.fail_finalization(result, exc)
    result = store.finalize(plan, result)
    if announce_result:
        events.emit("finished", result=result)
    return result
