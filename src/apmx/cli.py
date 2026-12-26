"""Native entrypoint for factories, source packages and explicit leaf contracts."""

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import click

from apmx.commands.contracts import invoke_contract
from apmx.contracts.frontend import admit_caller_policy
from apmx.contracts.models import ChainResult, ContractError, ContractLimits, Outcome, RunResult
from apmx.contracts.records import CompletionBoundary, preparation_failure
from apmx.core.contract_logger import ContractLogger
from apmx.core.output_mode import configure_output_mode, detect_output_mode
from apmx.core.tls_trust import configure_process_tls_trust
from apmx.install.contract_source import PREVIEW_SOURCE_UNAVAILABLE, prepare_contract_source
from apmx.install.contract_source_validation import validate_reference
from apmx.models.dependency.reference import DependencyReference
from apmx.utils.subprocess_env import withhold_copilot_login
from apmx.version import get_version

if TYPE_CHECKING:
    from apmx.contracts.member import Member

AUDIT = "audit"
CHECK = "check"


class PreviewSourceUnavailable(click.ClickException):
    """A preview whose package could not be fetched is unavailable, not unproven."""

    exit_code = 2


class NativeCommand(click.Command):
    """Keep the frozen MCP helper internal; route the reserved `audit` word to its command.

    `apmx <target>` stays the run shorthand. Only a first argument of exactly
    `audit` selects `apmx audit`; a directory named audit runs as ./audit.
    """

    def main(self, args=None, prog_name=None, **kwargs):
        if getattr(sys, "frozen", False) and os.environ.get("APMX_INTERNAL_REPLAY"):
            from apmx.runtime.replay import main as replay

            os.environ.pop("APMX_INTERNAL_REPLAY")
            code = replay(list(sys.argv[1:] if args is None else args))
            if kwargs.get("standalone_mode", True):
                raise SystemExit(code)
            return code
        if getattr(sys, "frozen", False) and os.environ.get("APMX_INTERNAL_ARTIFACT_SERVER"):
            from apmx.runtime.artifact_mcp import run_server

            code = run_server(Path(os.environ["APMX_INTERNAL_ARTIFACT_SERVER"]))
            if kwargs.get("standalone_mode", True):
                raise SystemExit(code)
            return code
        withhold_copilot_login()
        arguments = list(sys.argv[1:] if args is None else args)
        if arguments[:1] == [AUDIT]:
            from apmx.audit.command import audit_command

            configure_output_mode(detect_output_mode([]))
            configure_process_tls_trust()
            return audit_command.main(
                arguments[1:], prog_name=f"{prog_name or 'apmx'} {AUDIT}", **kwargs
            )
        if arguments[:1] == [CHECK]:
            from apmx.commands.check import check_command

            configure_output_mode(detect_output_mode([]))
            configure_process_tls_trust()
            return check_command.main(
                arguments[1:], prog_name=f"{prog_name or 'apmx'} {CHECK}", **kwargs
            )
        return super().main(arguments, prog_name, **kwargs)


def _finish_result(
    result: RunResult | ChainResult,
    completion: CompletionBoundary,
    logger: ContractLogger,
    member: "Member | None" = None,
) -> int:
    """Delivery failure is separate from the already-finalized execution outcome."""
    from apmx.contracts.evidence import export_completed

    if member and member.again:
        # The base has moved, so contract and checks may have, too. Everything is read again.
        member.release()
        return int(main.main(sys.argv[1:], prog_name="apmx", standalone_mode=False) or 0)
    completion.validate(result)
    logger.render_result(result)
    if result.outcome is not Outcome.COMPLETE:
        return int(result.outcome)
    try:
        package = export_completed(result, completion.fingerprint)
    except (ContractError, OSError, KeyboardInterrupt) as exc:
        reason = (
            str(exc)
            if isinstance(exc, ContractError)
            else "Export interrupted or files could not be written."
        )
        logger.evidence_delivery_failed(reason)
        if member:
            member.reason = f"The checks passed, but no receipt was written. {reason}"
        return 23
    logger.evidence_package(package)
    if member:
        member.receipt = package
    return int(result.outcome)


def _select_entry(
    contract: str | None, package_ref: str | None
) -> tuple[str, str | None, Path | None]:
    """Expand package shorthand without changing existing local workspace roots."""
    if package_ref is not None:
        return "." if contract is None else contract, package_ref, None
    if contract is None:
        raise click.UsageError(
            "No factory selected. Pass a local directory, .contract.md file, "
            "Git package reference, or --from PACKAGE_REF."
        )
    if contract in (AUDIT, CHECK):
        raise click.UsageError(
            f"'{contract}' is reserved: use 'apmx {contract} --help', "
            f"or ./{contract} to run a local directory named {contract}."
        )
    selected = Path(contract).expanduser().absolute()
    if selected.is_dir():
        return contract, None, selected
    if contract.endswith(".contract.md"):
        return contract, None, None
    if selected.exists() or selected.is_symlink():
        raise click.UsageError(
            "The selected local entry is not a factory directory or .contract.md file. "
            "Choose a factory directory or an explicit .contract.md file."
        )
    try:
        dependency = DependencyReference.parse(contract)
    except ValueError as exc:
        raise click.UsageError(
            "Selection is not a local factory directory, .contract.md file, or Git package "
            "reference. Use ./PATH for a local factory or --from PACKAGE_REF for a package."
        ) from exc
    if dependency.is_local:
        raise click.UsageError(
            "Local factory directory was not found. Check the path, or use "
            "--from PACKAGE_REF to run a package against the current project."
        )
    validate_reference(dependency)
    return ".", contract, None


@click.command(
    cls=NativeCommand,
    name="apmx",
    context_settings={"help_option_names": ["-h", "--help"]},
    help=(
        "Run a Git package, local factory directory or one .contract.md file. "
        "A factory's input and output files determine which steps run first.\n\n"
        "Packages default to the whole factory at their root. With --from, an optional "
        "entry selects a package-relative directory or .contract.md file. Package inputs "
        "and evidence belong to the calling directory.\n\n"
        "An existing positional directory is its own input, policy and evidence root. "
        "Use ./PATH to require a local directory; use --from to select a source package "
        "even when a local directory has the same name.\n\n"
        "Every COMPLETE run delivers a receipt. Verify the newest with 'apmx audit', "
        "or one with 'apmx audit RECEIPT' (see 'apmx audit --help'). "
        "'apmx check PRODUCER_RECEIPT' re-checks another run's outputs here (see "
        "'apmx check --help'). 'audit' and 'check' are reserved: run a directory with "
        "either name as ./audit or ./check."
    ),
)
@click.argument("contract", required=False, type=str, metavar="[FACTORY_OR_CONTRACT_OR_PACKAGE]")
@click.option(
    "--from",
    "package_ref",
    metavar="PACKAGE_REF",
    help="Run an APM source package against the current project; default entry: package root.",
)
@click.option(
    "--on",
    "harness",
    default="copilot",
    show_default=True,
    type=str,
    help="Agent CLI to use (copilot, opencode).",
)
@click.option("--model", metavar="MODEL", help="Model to use through the selected agent CLI.")
@click.option(
    "--plan",
    "planning",
    is_flag=True,
    help=(
        "Show steps, checks and the factory's fingerprint without running agents or installing "
        "dependencies. "
        "A package not installed here is fetched read-only into a temporary workspace."
    ),
)
@click.option(
    "--member",
    "member_page",
    metavar="FILE",
    help=(
        "Run the main agent as a member of a team outside APMX: FILE says who it is and whom it "
        "can write to. It works in the current Git worktree with a sandboxed shell, and mail "
        "reaches it while it works. Copilot on macOS and Linux only."
    ),
)
@click.option(
    "--allow-unproven-inputs",
    is_flag=True,
    help=(
        "For factories, permit fully checked native handoffs; not certification. "
        "A single contract has no handoffs, so it ignores this flag."
    ),
)
@click.option(
    "--allow-host-access",
    "allow_advisory",
    is_flag=True,
    help="Allow the selected agent CLI and checks to use host files, network and available login details.",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Stream native debug logs and show source/process details.",
)
@click.version_option(version=get_version(), prog_name="apmx")
@click.pass_context
def main(
    ctx: click.Context,
    contract: str | None,
    package_ref: str | None,
    harness: str,
    model: str | None,
    planning: bool,
    allow_advisory: bool,
    verbose: bool,
    allow_unproven_inputs: bool,
    member_page: str | None,
) -> None:
    """Dispatch the selected factory or file through canonical admission."""
    configure_output_mode(detect_output_mode([]))
    configure_process_tls_trust()
    ctx.ensure_object(dict)
    logger = ContractLogger(verbose=verbose)
    caller_root = Path.cwd().resolve()
    limits = ContractLimits()
    result = None
    completion = CompletionBoundary()
    member = None
    if member_page is not None and planning:
        raise click.UsageError("--plan starts no agent, so it takes no --member.")
    try:
        if member_page is not None:
            from apmx.contracts.member import join

            member = join(
                member_page,
                harness=harness,
                factory=" ".join(filter(None, (package_ref, contract))) or ".",
                warn=logger.warn,
            )
            contract, package_ref = member.inside(contract), member.inside(package_ref)
            caller_root = member.base
        contract, package_ref, factory_root = _select_entry(contract, package_ref)
        package_factory = package_ref is not None and not contract.endswith(".contract.md")
        if not planning and factory_root is None and not package_factory:
            logger.execution_context()
        if package_ref is None:
            result = invoke_contract(
                ctx,
                contract,
                harness=harness,
                model=model,
                verbose=verbose,
                planning=planning,
                completion=completion,
                allow_advisory=allow_advisory,
                logger=logger,
                factory_root=factory_root,
                allow_unproven_inputs=allow_unproven_inputs,
                member=member,
            )
            if result is not None:
                ctx.exit(_finish_result(result, completion, logger, member))
            return
        admit_caller_policy(caller_root, limits=limits)
        if (
            not planning
            and not allow_advisory
            and not (
                package_factory
                and not allow_unproven_inputs
                and logger.can_confirm_factory()
                and logger.confirm_package_preparation(package_ref)
            )
        ):
            raise ContractError(
                f"{ContractLogger._harness_label(harness)} and checks can read or change files, "
                "use the network, and use "
                "available login details. Run only contracts you trust. Add "
                "--allow-host-access to allow this run; policy still applies. "
                "Use --plan to preview without running.",
                code="advisory_consent_required",
                outcome=Outcome.UNPROVEN,
            )
        logger.start_activity("Loading factory and dependencies", announce=False)
        with prepare_contract_source(
            package_ref,
            contract,
            caller_root=caller_root,
            planning=planning,
            limits=limits,
            factory=package_factory,
            on_preparation=logger.on_preparation,
            verbose=verbose,
        ) as source:
            logger.stop_activity()
            result = invoke_contract(
                ctx,
                contract,
                harness=harness,
                model=model,
                verbose=verbose,
                planning=planning,
                completion=completion,
                allow_advisory=allow_advisory,
                source=source,
                logger=logger,
                factory_root=source.root / contract if package_factory else None,
                allow_unproven_inputs=allow_unproven_inputs,
                member=member,
            )
        if result is not None:
            ctx.exit(_finish_result(result, completion, logger, member))
    except ContractError as exc:
        if planning and exc.code == PREVIEW_SOURCE_UNAVAILABLE:
            logger.stop_activity()
            raise PreviewSourceUnavailable(str(exc)) from None
        error = preparation_failure(result, exc)
        logger.render_error(error)
        ctx.exit(int(error.outcome))
    except OSError:
        logger.render_error(
            preparation_failure(
                result,
                ContractError(
                    "Package preparation failed. Check source permissions and available space.",
                    code="source_filesystem",
                ),
            )
        )
        ctx.exit(int(Outcome.HALTED))
    except KeyboardInterrupt:
        logger.render_error(
            preparation_failure(
                result,
                ContractError(
                    "Package preparation interrupted. Retry after inspecting any retained run record.",
                    code="cancelled",
                ),
            )
        )
        ctx.exit(int(Outcome.HALTED))
    finally:
        if member:
            member.leave(sys.exception(), result)
        logger.close()


if __name__ == "__main__":
    main()
