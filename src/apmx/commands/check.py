"""``apmx check``: re-check another run's outputs here, where no agent ran.

The CI producer boundary. An agent runs as the runner user, so it could
rewrite its own job's check scripts or results. ``apmx check`` therefore takes
only the **output bytes** from the producer's receipt (untrusted data: each
stage's outputs, by digest, from the producer's ``evidence/``, keyed by
contract digest) and runs the factory from *this* checkout: each contract's
outputs are replayed into a fresh workspace, the factory's own checks run on
them, and a new receipt of record is written. The producer's checks, record
and claims are never reused. Only the harness, its version and the models the
producer reported are carried into the receipt of record, labelled
``reportedBy: producer``, with the producer bundle's digest as an input.

With ``--change`` there is no producer receipt at all: the patch is made here
from two commits and is the factory's one output. The receipt then says that
no producer was observed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

import click

from apmx.audit import verifier
from apmx.contracts import git_change
from apmx.contracts.evidence import ENV_PRODUCER
from apmx.contracts.models import ContractError
from apmx.runtime.replay import CHANGE, ENV_BUNDLE

CHECK_HELP = (
    "Re-check a producer's outputs on this machine and write the receipt of record.\n\n"
    "PRODUCER_RECEIPT is the receipt.intoto.jsonl (or its run directory, with evidence/) of a "
    "run made elsewhere, for example by an agent job in CI. Only its output bytes are used, "
    "matched to contracts by SHA-256; its checks, records and claims are ignored, except the "
    "harness and models it reports, which are recorded as reported by the producer. FACTORY (default: the current directory) is run from this "
    "checkout with the replay producer: no agent runs, the factory's own checks run on the "
    "replayed outputs, and a new receipt is written under FACTORY/.apm/. The new receipt "
    "must have the same factory definition digest as the producer's.\n\n"
    "With --from PACKAGE_REF, the factory is that APM package (FACTORY then selects an "
    "optional package-relative entry) run against the current directory, as in "
    "`apmx --from PACKAGE_REF`; the receipt is written under ./.apm/. The definition digest "
    "covers the package's resolved commit and content, so a different package, ref or "
    "commit withdraws the receipt.\n\n"
    "With --change DIRECTORY BASE HEAD, there is no PRODUCER_RECEIPT: apmx makes the patch from "
    "BASE to HEAD itself, from the commits in the Git checkout that DIRECTORY is in. DIRECTORY "
    "is the factory's (or, with --from, the workspace's) own directory there. FACTORY must hold "
    "BASE's files and have one contract that produces one file, the patch. The receipt says that "
    "no producer was observed.\n\n"
    "A patch that changes a contract, its checks, apm-policy.yml, .github/ or agent settings "
    "gets no receipt.\n\n"
    "Checks run with host access, as in `apmx FACTORY --allow-host-access`. "
    "Exit codes are those of a factory run; 1 also means the producer receipt is invalid "
    "or its definition differs."
)


class CheckError(click.ClickException):
    exit_code = 1


def extract_outputs(receipt: Path, destination: Path) -> tuple[str, int, dict]:
    """Write each stage's outputs to ``destination/<contract sha256>/``.

    Returns the definition digest, the file count and the producer's stage record.
    """
    bundle = receipt / verifier.BUNDLE if receipt.is_dir() else receipt
    parsed, failure = verifier.inspect(bundle)
    if failure is not None:
        raise CheckError(f"The producer receipt is invalid ({failure.row}: {failure}).")
    count = 0
    seen: set[str] = set()
    for stage in parsed.stages:
        if stage["harness"] is None:
            raise CheckError("The producer receipt names no harness: it isn't a producer's.")
        digest = stage["contractSha256"]
        if digest in seen:
            raise CheckError(
                f"The producer receipt has two runs of contract sha256:{digest[:12]}.."
            )
        seen.add(digest)
        for item in stage["outputs"]:
            raw = parsed.blob(item["digest"]["sha256"])
            if raw is None:
                raise CheckError(
                    f"The producer receipt's evidence/ lacks output {item['name']} of stage "
                    f"{stage['contract']}; copy the run directory with its evidence."
                )
            target = destination / digest
            for part in PurePosixPath(item["name"]).parts:
                target = target / part
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            count += 1
    producer = {
        "receiptSha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "stages": [
            {
                key: stage.get(key)
                for key in (
                    "contractSha256",
                    "harness",
                    "harnessVersion",
                    "requestedModel",
                    "observedModels",
                    *(("member",) if "member" in stage else ()),
                )
            }
            for stage in parsed.stages
        ],
    }
    return parsed.definition_sha256, count, producer


def _control_error(control: list[str]) -> CheckError:
    return CheckError(
        f"The change isn't accepted: it changes control files ({', '.join(control)}). "
        "They decide what is checked and allowed, so a person changes them separately."
    )


def extract_change(directory: Path, base: str, head: str, target: Path) -> set[str]:
    """Write the change between two commits as a patch; the files it touches, below ``directory``."""
    try:
        prefix = git_change.directory_prefix(directory)
        paths = git_change.changed_paths(directory, base, head)
        control = git_change.control_files(paths, [f"{prefix}checks"])
        if control:
            raise _control_error(control)
        git_change.make_patch(directory, base, head, target)
    except ContractError as exc:
        raise CheckError(str(exc)) from exc
    return {path.removeprefix(prefix) for path in paths}


def _withdraw(receipt: Path) -> None:
    receipt.unlink()
    for name in (verifier.OUTPUTS, verifier.EVIDENCE):
        shutil.rmtree(receipt.parent / name, ignore_errors=True)


def _receipts(root: Path) -> set[Path]:
    return {
        path
        for kind in ("runs", "chains", "controllers")
        for path in (root / ".apm" / kind).glob(f"*/{verifier.BUNDLE}")
    }


def _newest_receipt(root: Path, before: set[Path]) -> Path | None:
    created = sorted(_receipts(root) - before, key=lambda path: path.parent.name)
    return created[-1] if created else None


@click.command(
    name="check", help=CHECK_HELP, context_settings={"help_option_names": ["-h", "--help"]}
)
@click.argument("arguments", nargs=-1, metavar="PRODUCER_RECEIPT [FACTORY]")
@click.option(
    "--change",
    nargs=3,
    metavar="DIRECTORY BASE HEAD",
    help="Check the change between two commits instead of a PRODUCER_RECEIPT.",
)
@click.option(
    "--from",
    "package_ref",
    metavar="PACKAGE_REF",
    help="Check an APM source package's outputs against the current directory.",
)
@click.option("--verbose", "-v", is_flag=True, help="Stream native debug logs.")
def check_command(
    arguments: tuple[str, ...],
    change: tuple[str, str, str] | None,
    package_ref: str | None,
    verbose: bool,
) -> None:
    from apmx.cli import main as run

    if not (0 if change else 1) <= len(arguments) <= (1 if change else 2):
        raise click.UsageError(
            "Give either PRODUCER_RECEIPT or --change, then at most one FACTORY."
        )
    factory = arguments[-1] if len(arguments) == (1 if change else 2) else "."
    if change is None:
        producer = Path(arguments[0])
        bundle = producer / verifier.BUNDLE if producer.is_dir() else producer
        if not bundle.is_file():
            raise click.UsageError(f"No receipt at {producer}: expected {verifier.BUNDLE}.")
    if package_ref is not None:
        root = Path.cwd().absolute()
        selection = ([] if factory == "." else [factory]) + ["--from", package_ref]
    else:
        root = Path(factory).expanduser().absolute()
        if not root.is_dir():
            raise click.UsageError(
                "FACTORY must be a local factory directory; use --from PACKAGE_REF for a package."
            )
        selection = [factory if factory != "." else "./"]
    before = _receipts(root)
    with tempfile.TemporaryDirectory(prefix="apmx-check-") as temporary:
        replayed = Path(temporary) / "outputs"
        replayed.mkdir()
        record = None
        if change is not None:
            directory, base, head = change
            changed = extract_change(Path(directory), base, head, replayed / CHANGE)
            count = len(changed)
            click.echo(
                f"[i] Checking {count} changed file{'s' if count != 1 else ''}, {base[:12]} to "
                f"{head[:12]}; no agent runs here."
            )
        else:
            definition, count, reported = extract_outputs(producer, replayed)
            record = Path(temporary) / "producer.json"
            record.write_text(json.dumps(reported, sort_keys=True), encoding="ascii")
            click.echo(
                f"[i] Replaying {count} recorded output file{'s' if count != 1 else ''} from "
                f"{producer} (definition sha256:{definition[:12]}..); no agent runs here."
            )
        previous = {name: os.environ.pop(name, None) for name in (ENV_BUNDLE, ENV_PRODUCER)}
        os.environ[ENV_BUNDLE] = str(replayed)
        if record is not None:
            os.environ[ENV_PRODUCER] = str(record)
        try:
            options = [*selection, "--on", "replay"]
            # Handoffs between contracts are checked by this run before they are used.
            options += ["--allow-host-access", "--allow-unproven-inputs"]
            options += ["--verbose"] if verbose else []
            code = run.main(options, prog_name="apmx", standalone_mode=False)
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
    code = int(code or 0)
    if code != 0:
        raise SystemExit(code)
    receipt = _newest_receipt(root, before)
    if receipt is None:
        raise CheckError("The check run completed but delivered no receipt.")
    parsed, failure = verifier.inspect(receipt)
    if failure is None:
        # An agent's patch can't have them; a contract may name one as its output.
        named = {item["name"] for stage in parsed.stages for item in stage["outputs"]}
        delivered = {*parsed.subjects, *parsed.deleted}
        if control := git_change.control_files(sorted(delivered - named), ["checks"]):
            _withdraw(receipt)
            raise _control_error(control)
    if change is not None:
        if failure is not None or parsed.subjects.keys() | parsed.deleted.keys() != changed:
            _withdraw(receipt)
            raise CheckError(
                "The receipt doesn't list exactly the changed files, so it was withdrawn. FACTORY "
                f"must hold the files of {base[:12]}; files that .gitignore names can't be checked."
            )
        click.echo(f"[+] Checked here: receipt of record {receipt}")
        return
    actual = parsed.definition_sha256 if failure is None else "unverifiable"
    if actual != definition:
        _withdraw(receipt)
        raise CheckError(
            f"This checkout's factory definition sha256:{actual[:12]}.. differs from the "
            f"producer's sha256:{definition[:12]}..; the receipt was withdrawn. Check out the "
            "commit the producer ran"
            + (", with the same package ref and commit." if package_ref else ".")
        )
    click.echo(f"[+] Checked here: receipt of record {receipt}")
