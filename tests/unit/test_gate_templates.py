"""The shipped gate workflows never come from the pull request and never execute its code."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ["examples/accept-factory-prs/audit.yml", "examples/factory-platform/audit.yml"]
HEAD = "${{ github.event.pull_request.head.sha }}"


def _load(name: str) -> dict:
    workflow = yaml.safe_load((ROOT / name).read_text())
    workflow["on"] = workflow.pop(True, workflow.get("on"))  # YAML 1.1 reads `on` as true
    return workflow


OWN = {
    "pull_request_target": {
        "types": ["opened", "synchronize", "reopened", "edited"],
        # Another base branch has its own policy; its result must not count for this one.
        "branches": ["main"],
    }
}


@pytest.mark.parametrize(
    ("name", "event"),
    [
        # On pull_request the PR's own copy would run, which it can edit to `exit 0`.
        (TEMPLATES[0], OWN),
        # A ruleset takes this one from the central repository, whatever the event.
        (TEMPLATES[1], {"pull_request": None}),
    ],
)
def test_the_gate_does_not_run_the_pull_requests_copy(name, event) -> None:
    workflow = _load(name)
    assert workflow["on"] == event
    assert workflow["permissions"] == {"contents": "read", "attestations": "read"}
    (job,) = workflow["jobs"].values()
    assert "if" not in job, "a skipped required job counts as passed"
    assert "permissions" not in job


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_gate_checks_out_pr_bytes_and_executes_only_apmx(name) -> None:
    (job,) = _load(name)["jobs"].values()
    steps = job["steps"]
    checkouts = [
        step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    (checkout,) = checkouts
    expected = {"ref": HEAD, "fetch-depth": 0, "persist-credentials": False}
    if name == TEMPLATES[0]:
        expected["allow-unsafe-pr-checkout"] = True  # else pull_request_target refuses forks
    assert checkout["with"] == expected
    runs = [step["run"] for step in steps if "run" in step]
    allowed = (["apmx audit"], ["apmx audit --policy acme/.github-private"])
    assert runs in allowed, "nothing else may run in the PR's checkout"
    assert all("working-directory" not in step for step in steps)
    actions = [str(step["uses"]).split("@")[0] for step in steps if "uses" in step]
    assert set(actions) <= {
        "actions/checkout",
        "actions/create-github-app-token",
        "danielmeppiel/apmx/.github/actions/setup",
    }
    assert actions.index("actions/checkout") < actions.index(
        "danielmeppiel/apmx/.github/actions/setup"
    )
