"""Shared command boundary for explicit contracts, never script fallback."""

from pathlib import Path
from typing import TYPE_CHECKING

import click

from apmx.contracts.events import ImportsSelectedEvent
from apmx.contracts.models import ChainResult, ContractSource, RunResult
from apmx.contracts.records import CompletionBoundary, preparation_failure
from apmx.core.contract_logger import ContractLogger

if TYPE_CHECKING:
    from apmx.contracts.member import Member


def invoke_contract(
    ctx: click.Context,
    contract: str,
    *,
    harness: str,
    model: str | None,
    verbose: bool,
    planning: bool,
    completion: CompletionBoundary,
    allow_advisory: bool = False,
    source: ContractSource | None = None,
    logger: ContractLogger | None = None,
    factory_root: Path | None = None,
    allow_unproven_inputs: bool = False,
    member: "Member | None" = None,
) -> ChainResult | RunResult | None:
    """Plan or execute a local factory or one explicit leaf through shared admission."""
    from ..contracts import fingerprint, frontend, workspace
    from ..contracts.models import ContractError, ContractLimits, Outcome
    from ..install.contract_source import prepare_imports

    if logger is None:
        logger = ContractLogger(verbose=verbose)
    logger.remember_invocation(
        contract,
        package_ref=source.package_ref if source else None,
        harness=harness,
        model=model,
        factory=factory_root is not None,
        allow_host_access=allow_advisory,
        member=member.page.path if member else None,
    )
    joined = {"member": member} if member else {}
    local = None
    if not planning and factory_root is None:
        logger.execution_context()
    chain_result = None
    try:
        logger.start_activity("Reading contract", announce=False)
        limits = ContractLimits()
        root = Path.cwd().resolve()
        graph = None
        consent_source = "flag"
        if factory_root is not None:
            from ..contracts.resolution import resolve_factory, select_factory_root

            if source is None and member:
                source = local = member.local_factory(select_factory_root(factory_root), limits)
            if source is None:
                root = select_factory_root(factory_root)
            logger.select_factory_root(root)
        frontend.admit_caller_policy(root, limits=limits)
        selected = Path(contract)
        if not selected.is_absolute():
            selected = (source.root if source else root) / selected
        preparation_target = selected
        if factory_root is not None:
            graph = resolve_factory(factory_root, caller=root, limits=limits)
            if member:
                member.admit(graph.order)
            preparation_target = next(
                (item.path for item in graph.order if item.imports),
                graph.order[0].path,
            )
            if (
                not planning
                and not allow_advisory
                and not allow_unproven_inputs
                and logger.can_confirm_factory()
            ):
                logger.render_factory_work(
                    graph,
                    project_root=root,
                    harness=harness,
                    model=model,
                    label=source.package_ref if source else None,
                )
                if not logger.confirm_factory():
                    raise ContractError(
                        "Factory not started: the local execution profile was not authorized.",
                        code="consent_declined",
                        outcome=Outcome.UNPROVEN,
                    )
                allow_advisory = allow_unproven_inputs = True
                consent_source = "interactive"
                if resolve_factory(factory_root, caller=root, limits=limits) != graph:
                    raise ContractError(
                        "Factory changed during confirmation. Preview it again.",
                        code="plan_changed",
                    )
            if not planning:
                logger.execution_context(factory=True)
        if not planning and not allow_advisory:
            raise ContractError(
                f"{ContractLogger._harness_label(harness)}, APM and checks can use host files, "
                "network and available login details. "
                "Add --allow-host-access to allow this run; policy still applies. "
                "Factories in automation also need --allow-unproven-inputs for native handoffs.",
                code="advisory_consent_required",
                outcome=Outcome.UNPROVEN,
            )
        with prepare_imports(
            local.root if local else root,
            preparation_target,
            source=None if local else source,
            planning=planning,
            limits=limits,
            on_preparation=logger.on_preparation,
            verbose=verbose,
        ) as (imports_root, backend):
            if graph is not None:
                from ..contracts.chain import run_chain
                from ..contracts.resolution import preflight

                closure = preflight(
                    graph,
                    root,
                    harness=harness,
                    model=model,
                    source=source,
                    limits=limits,
                    imports_root=imports_root,
                    apm_backend=backend,
                    allow_unproven_inputs=allow_unproven_inputs,
                )
                planned = fingerprint.planned(
                    tuple((node.plan, node.inventory) for node in closure.nodes)
                )
                logger.stop_activity()
                if planning:
                    logger.render_chain_plan(closure)
                    logger.render_fingerprint(planned)
                    return None
                completion.fingerprint = planned.sha256
                chain_result = run_chain(
                    closure,
                    logger=logger,
                    allow_advisory=allow_advisory,
                    consent_source=consent_source,
                    **joined,
                )
                completion.capture(chain_result)
                return chain_result
            plan = frontend.plan_contract(
                Path(contract),
                root,
                harness=harness,
                model=model,
                source=source,
                imports_root=imports_root,
                apm_backend=backend,
            )
            if member:
                member.admit((plan.contract,))
            inventory = workspace.inspect_workspace(plan)
            planned = fingerprint.planned(((plan, inventory),))
            logger.stop_activity()
            if planning:
                logger.render_plan(plan, inventory)
                logger.render_fingerprint(planned)
                return
            completion.fingerprint = planned.sha256
            logger.on_preparation(ImportsSelectedEvent(plan.imported_skills))
            from ..contracts.engine import run_contract

            chain_result = run_contract(
                plan,
                logger=logger,
                allow_advisory=allow_advisory,
                announce_result=False,
                **joined,
            )
            completion.capture(chain_result)
            return chain_result
    except ContractError as exc:
        error = preparation_failure(chain_result, exc)
        logger.render_error(error)
        ctx.exit(int(error.outcome))
    except KeyboardInterrupt:
        logger.render_error(
            preparation_failure(
                chain_result,
                ContractError(
                    "Contract command interrupted. Inspect any printed run record before retrying.",
                    code="cancelled",
                ),
            )
        )
        ctx.exit(int(Outcome.HALTED))
    except OSError as exc:
        logger.render_error(
            preparation_failure(
                chain_result,
                ContractError(
                    f"Contract filesystem operation failed: {exc}. Inspect permissions and available space.",
                    code="filesystem_error",
                ),
            )
        )
        ctx.exit(int(Outcome.HALTED))
    finally:
        logger.close()
