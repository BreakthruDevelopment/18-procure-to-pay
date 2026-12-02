"""`verify-image.yml` is the only check that reads the published image the way the deploy
does, so its own properties are checked here.

What makes that job meaningful is everything it does *not* have: no `docker/login-action`, no
secret, and `permissions: {}`, because a job holding a `packages: read` token can pass while
`30-apps-infra/deploy/aws.sh`, which has no GHCR credential at all, still cannot pull. A
later edit that adds a login to "fix" a failing run would turn the check green and leave the
deploy broken, and nothing else in this repo would notice.

**Comment lines are stripped before anything is matched**, for the reason `test_lambda_image`
strips them from the Dockerfile: a commented-out directive is not in effect, and a substring
test that counts one is a test that cannot fail.

**This is a tripwire, not a proof.** It asserts the shape of the file; whether the pull is
really anonymous is answered only by running the job, and whether the published tag is really
public is answered only by the registry. What this catches is the edit that quietly removes
the point of it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

WORKFLOW: Final = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "verify-image.yml"
)


def _effective(text: str) -> str:
    """The file with comment-only lines removed: what the runner will actually act on."""
    kept = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(kept)


def _workflow() -> str:
    return _effective(WORKFLOW.read_text(encoding="utf-8"))


def test_comment_stripping_actually_strips() -> None:
    """Guard on the guard: every assertion below is worthless if this does not hold."""
    assert _effective("  # permissions: {}\npermissions: read-all\n") == "permissions: read-all"
    assert _effective("a: 1\n# b: 2\nc: 3\n") == "a: 1\nc: 3"


def test_the_workflow_exists_and_runs_after_every_publish() -> None:
    """A check nobody triggers is a check nobody has."""
    assert WORKFLOW.is_file(), f"{WORKFLOW} is gone"
    workflow = _workflow()
    assert "workflow_run:" in workflow, "the verification does not follow a publish"
    assert 'workflows: ["Publish image"]' in workflow, "it does not follow *this* publish"
    assert "workflow_dispatch:" in workflow, "it cannot be run by hand against a chosen tag"


def test_the_job_holds_no_credentials() -> None:
    """The subject is an anonymous pull. A token in this job makes the result a different fact."""
    workflow = _workflow()
    assert "permissions: {}" in workflow, "the job must declare no permissions"
    assert "login-action" not in workflow, "a registry login makes the pull authenticated"
    assert "secrets." not in workflow, "no secret belongs in an anonymous pull"
    assert "GITHUB_TOKEN" not in workflow, "the deployer has no GITHUB_TOKEN; neither has this"


def test_a_dispatch_input_is_validated_before_it_reaches_the_environment() -> None:
    """The tag a dispatch supplies lands in `$GITHUB_ENV` and in a URL.

    A newline in it would write an environment line of someone else's choosing for every
    later step. Only write-access accounts can dispatch, so this is a lock on an inside door
    -- the kind that turns a mistake into an error instead of a surprise.
    """
    workflow = _workflow()
    assert "*[!A-Za-z0-9._-]*)" in workflow, "the dispatch tag reaches $GITHUB_ENV unchecked"


def test_the_check_asks_whether_it_can_fail() -> None:
    """The negative control, and the fact that it runs before the assertion it protects."""
    workflow = _workflow()
    assert 'fetch "sha-0000000"' in workflow, "no negative control on a tag that cannot exist"
    control = workflow.index('fetch "sha-0000000"')
    real = workflow.index('fetch "${TAG}"')
    assert control < real, "the negative control must run before the pull it validates"


def test_the_check_asserts_the_architecture_the_deploy_pulls() -> None:
    """`crane copy --platform linux/arm64`, so an amd64-only index is a failed deploy."""
    workflow = _workflow()
    assert '*" linux/arm64 "*' in workflow, "the job does not require a linux/arm64 manifest"
    assert "exit 1" in workflow, "nothing in the job fails"


def test_a_failure_says_what_to_do_about_it() -> None:
    """The remedy is a manual step in another part of GitHub; an opaque red X loses hours."""
    workflow = _workflow()
    assert "Change visibility" in workflow, "a private package is the likely cause and unsaid"
    assert "crane copy" in workflow, "the consequence for the whole fleet is unsaid"
