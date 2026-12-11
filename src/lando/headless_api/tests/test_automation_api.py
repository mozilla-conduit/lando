import base64
import datetime
import json
import re
import secrets
import subprocess
import time
import unittest.mock as mock
from pathlib import Path
from typing import Callable

import pytest
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Permission, User
from django.test.client import Client
from pydantic import ValidationError

from lando.api.legacy.workers.automation_worker import (
    AutomationWorker,
)
from lando.conftest import (
    FAILING_CHECK_TYPES,
    PATCH_DIFF,
    PATCH_DIFF_2,
    PATCH_MILESTONE_DIFF,
)
from lando.headless_api.api import (
    MergeOntoAction,
    RelBranchSpecifier,
    TagAction,
    reject_cli_flags,
)
from lando.headless_api.models.automation_job import (
    AutomationAction,
    AutomationJob,
)
from lando.headless_api.models.tokens import ApiToken
from lando.main.models import JobStatus
from lando.main.models.configuration import (
    ConfigurationKey,
    ConfigurationVariable,
    VariableTypeChoices,
)
from lando.main.models.repo import Repo
from lando.main.scm import PatchConflict, SCMType
from lando.main.scm.abstract_scm import AbstractSCM
from lando.main.scm.exceptions import SCMInternalServerError
from lando.pushlog.models import Push
from lando.utils.github import PullRequest


@pytest.fixture
def automation_job() -> Callable:
    """Create an automation job from the specified actions."""

    def create_automation_job(
        actions: list[dict], **job_args
    ) -> tuple[AutomationJob, list[AutomationAction]]:
        job = AutomationJob.objects.create(**job_args)

        automation_actions = []
        for idx, action in enumerate(actions):
            action_type = action.get("action", "badtype")

            automation_action = AutomationAction.objects.create(
                job_id=job, action_type=action_type, data=action, order=idx
            )

            automation_actions.append(automation_action)

        return job, automation_actions

    return create_automation_job


@pytest.mark.django_db
def test_auth_missing_authorization_header(client, headless_user, automation_job):
    # Create a job and actions
    job, _actions = automation_job(
        status=JobStatus.SUBMITTED, actions=[{"content": "test"}]
    )

    # Fetch job status.
    response = client.get(
        f"/api/job/{job.id}",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
        },
    )

    assert response.status_code == 401, "Missing `Authorization` should result in 401."
    assert response.json() == {"detail": "Unauthorized"}


@pytest.mark.django_db
def test_auth_invalid_token(client, headless_user, automation_job):
    # Create a job and actions
    job, _actions = automation_job(
        status=JobStatus.SUBMITTED, actions=[{"content": "test"}]
    )

    # Fetch job status.
    response = client.get(
        f"/api/job/{job.id}",
        headers={
            "Authorization": "Bearer api-bad-key",
            "User-Agent": "Lando-User/testuser@example.org",
        },
    )

    assert response.status_code == 401, (
        "Invalid API key should result in 401 status code."
    )
    assert response.json() == {"detail": "Unauthorized"}


@pytest.mark.django_db
def test_automation_job_create_bad_repo(client, headless_user):
    user, token = headless_user

    body = {
        "actions": [
            {
                "action": "add-commit",
                "content": "TESTIN123",
                "patch_format": "git-format-patch",
            },
        ],
    }
    response = client.post(
        "/api/repo/blah",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 404, "Unknown repo should respond with 404."
    assert response.json() == {"details": "Repo blah does not exist."}


@pytest.mark.django_db
def test_automation_job_empty_actions(client, headless_user):
    user, token = headless_user

    body = {
        "actions": [],
    }
    response = client.post(
        "/api/repo/blah",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 422, (
        "Empty `actions` should result in validation error."
    )


@pytest.mark.parametrize(
    "bad_action,reason",
    (
        (
            {
                "action": "bad-action",
                "content": "TESTIN123",
                "patch_format": "git-format-patch",
            },
            "`bad-action` is an invalid action name.",
        ),
        (
            {
                "action": "add-commit",
                "content": {"test": 123},
                "patch_format": "git-format-patch",
            },
            "`content` should be a `str`.",
        ),
        (
            {
                "action": "add-commit",
                "content": 1,
                "patch_format": "git-format-patch",
            },
            "`content` should be a `str`.",
        ),
    ),
)
@pytest.mark.django_db
def test_automation_job_create_bad_action(bad_action, reason, client, headless_user):
    user, token = headless_user

    body = {
        "actions": [bad_action],
    }
    response = client.post(
        "/api/repo/blah",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 422, (
        f"Improper `actions` JSON schema should return 422 status: {reason}"
    )


@pytest.mark.django_db
def test_automation_job_create_hg_repo_rejected(
    client,
    headless_user,
    repo_mc,
):
    user, token = headless_user

    repo_mc(scm_type=SCMType.HG)

    body = {
        "actions": [
            {
                "action": "add-commit",
                "content": "0",
                "patch_format": "git-format-patch",
            },
        ],
    }
    response = client.post(
        "/api/repo/mozilla-central-hg",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 400, (
        "HG repo should be rejected by the automation API."
    )
    assert response.json() == {"details": "Automation API is Git-only."}, (
        "Response should indicate the automation API is Git-only."
    )


@pytest.mark.parametrize(
    "automation_enabled,empty_automation_permission_required",
    (
        (False, False),
        (False, True),
        (True, True),
    ),
)
@pytest.mark.django_db
def test_automation_job_create_repo_automation_disabled(
    client: Client,
    headless_user: tuple[User, str],
    repo_mc: Callable,
    automation_enabled: bool,
    empty_automation_permission_required: bool,
):
    user, token = headless_user

    repo = repo_mc(
        scm_type=SCMType.GIT,
        automation_enabled=automation_enabled,
    )

    if empty_automation_permission_required:
        repo.required_automation_permission = ""
        repo.save()

    body = {
        "actions": [
            # Set `content` to a string integer to test order is preserved.
            {
                "action": "add-commit",
                "content": "0",
                "patch_format": "git-format-patch",
            },
            {
                "action": "add-commit",
                "content": "1",
                "patch_format": "git-format-patch",
            },
        ],
    }
    response = client.post(
        "/api/repo/mozilla-central-git",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 400, (
        "Automation disabled for repo should return `400 Bad Request` status."
    )
    assert (
        response.json()["details"]
        == "Repo mozilla-central-git is not enabled for automation, or the required permission is not set."
    ), "Details should indicate automation API is disabled for repo."


@pytest.mark.parametrize(
    "as_superuser",
    (False, True),
)
@pytest.mark.django_db
def test_automation_job_create_user_no_repo_required_automation_permission(
    client: Client,
    headless_user: tuple[User, str],
    make_superuser: Callable,
    direct_push_permission: Permission,
    repo_mc: Callable,
    as_superuser: bool,
):
    user, token = headless_user

    # Disable automation enabled for user.
    user.user_permissions.remove(direct_push_permission)
    if as_superuser:
        user = make_superuser(user)

    user.save()
    user.profile.save()

    repo = repo_mc(
        scm_type=SCMType.GIT,
        automation_enabled=True,
    )

    # Send a valid request.
    body = {
        "actions": [
            {
                "action": "add-commit",
                "content": "0",
                "patch_format": "git-format-patch",
            },
            {
                "action": "add-commit",
                "content": "1",
                "patch_format": "git-format-patch",
            },
        ],
    }
    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 403, (
        "User without automation permission for repo should return 403 status code."
    )
    response_json = response.json()
    assert (
        response_json["details"]
        == f"User testuser@example.org is not allowed to use this API for repo {repo.name}. Missing permission: {repo.required_automation_permission}."
    )


def is_isoformat_timestamp(date_string: str) -> bool:
    """Return `True` if `date_string` is an ISO format datetime string."""
    try:
        datetime.datetime.fromisoformat(date_string)
        return True
    except ValueError:
        return False


@pytest.mark.django_db
def test_automation_job_create_api(client, repo_mc, headless_user):
    user, token = headless_user

    repo_mc(
        scm_type=SCMType.GIT,
        automation_enabled=True,
    )

    body = {
        "actions": [
            # Set `content` to a string integer to test order is preserved.
            {
                "action": "add-commit",
                "content": "0",
                "patch_format": "git-format-patch",
            },
            {
                "action": "add-commit",
                "content": "1",
                "patch_format": "git-format-patch",
            },
        ],
    }
    response = client.post(
        "/api/repo/mozilla-central-git",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 202, (
        "Successful submission should result in `202 Accepted` status code."
    )

    response_json = response.json()

    job_id = response_json["job_id"]
    assert isinstance(job_id, int), "Job ID should be returned as an `int`."

    assert response_json["status_url"] == f"https://lando.test/api/job/{job_id}"
    assert response_json["message"] == "Job is in the SUBMITTED state."
    assert response_json["status"] == "SUBMITTED"
    assert is_isoformat_timestamp(response_json["created_at"]), (
        "Response should include an ISO formatted creation timestamp."
    )

    job = AutomationJob.objects.get(id=job_id)

    for index, action in enumerate(job.actions.all()):
        assert action.data["content"] == str(index), (
            "Actions should be retrieved in order of submission."
        )


@pytest.mark.django_db
def test_automation_job_create_commit_request(client, repo_mc, headless_user):
    user, token = headless_user

    repo = repo_mc(SCMType.GIT)
    body = {
        "actions": [
            {
                "action": "create-commit",
                "commitmsg": "No bug: test commit message",
                "date": "2025-04-22T18:30:27.786900Z",
                "author": "Test User <test@example.com>",
                "diff": "diff --git",
            }
        ],
    }
    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 202, (
        "Successful submission should result in `202 Accepted` status code."
    )

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)
    action = job.actions.all()[0]

    assert action.data["date"] == "2025-04-22T18:30:27.786900Z", (
        "`date` field should be serialized properly."
    )


@pytest.mark.django_db
def test_get_job_status_not_found(client, headless_user):
    user, token = headless_user
    response = client.get(
        "/api/job/12345",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )
    assert response.status_code == 404, (
        "API should respond with a 404 for non-existent job ID."
    )


@pytest.mark.django_db
def test_get_job_status(client, headless_user, automation_job, repo_mc):
    user, token = headless_user
    repo = repo_mc(SCMType.GIT)

    # Create a job and actions
    job, _actions = automation_job(
        status=JobStatus.SUBMITTED, actions=[{"content": "test"}], target_repo=repo
    )

    # Fetch job status.
    response = client.get(
        f"/api/job/{job.id}",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 200, (
        "Response code should be 200 when status is retrieved successfully."
    )

    response_data = response.json()

    assert response_data["job_id"] == job.id
    assert response_data["message"] == "Job is in the SUBMITTED state.", (
        "Response message should align with current job status."
    )
    # TODO test a few more things? formatting?


@pytest.fixture
def automation_worker(landing_worker_instance):
    worker = landing_worker_instance(
        name="automation-worker-git",
        scm=SCMType.GIT,
    )
    return AutomationWorker(worker)


@pytest.fixture
def revert_repo(headless_user, repo_mc, monkeypatch):
    user, _token = headless_user
    user.user_permissions.set([Permission.objects.get(codename="can_revert_commits")])
    ConfigurationVariable.set(
        ConfigurationKey.REVERT_ALLOWED_REPOS,
        VariableTypeChoices.JSON,
        json.dumps(["ff-test-dev"]),
    )
    monkeypatch.setenv("GIT_COMMITTER_DATE", datetime.datetime.now().isoformat())
    return repo_mc(SCMType.GIT, name="ff-test-dev")


@pytest.fixture
def commit_contents(revert_repo, create_git_commit_sha):
    """Commit each content to `backout-test` in turn, returning the SHAs."""

    def _commit_contents(contents: list[str]) -> list[str]:
        return [
            create_git_commit_sha(
                Path(revert_repo.pull_path),
                message="Bug 123 - Startup change",
                name="backout-test",
                content=content,
            )
            for content in contents
        ]

    return _commit_contents


@pytest.fixture
def run_revert_job(
    client,
    headless_user,
    revert_repo,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
):
    """Submit reverts of `targets` and run the job, returning it and the checks mock."""
    _user, token = headless_user

    def _run_revert_job(
        targets: list[str],
        check_errors: tuple[str, ...] = (),
        reason: str | None = None,
    ):
        extra = {"reason": reason} if reason else {}
        response = client.post(
            f"/api/repo/{revert_repo.name}",
            data={
                "actions": [{"action": "revert", "commit": t, **extra} for t in targets]
            },
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 202, response.content
        job = AutomationJob.objects.get(id=response.json()["job_id"])
        automation_worker.worker_instance.applicable_repos.add(revert_repo)
        with (
            mock.patch("lando.api.legacy.workers.automation_worker.GitHubAPIClient"),
            mock.patch(
                "lando.api.legacy.workers.automation_worker.LandingChecks.run",
                return_value=list(check_errors),
            ) as checks,
        ):
            assert automation_worker.run_job(job)
        job.refresh_from_db()
        return job, checks

    return _run_revert_job


def seed_head(repo: Repo) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo.pull_path, text=True
    ).strip()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "contents,revert,expected_file",
    [
        (["base\n", "broken\n"], [1], "base\n"),
        (["base\n", "broken\n", "later change\n"], [2, 1], "base\n"),
    ],
)
def test_automation_revert_lands(
    revert_repo, commit_contents, run_revert_job, contents, revert, expected_file
):
    shas = commit_contents(contents)
    job, checks = run_revert_job([shas[i] for i in revert])
    assert job.status == JobStatus.LANDED, job.error
    head = seed_head(revert_repo)
    assert head == job.landed_commit_id
    scm = job.target_repo.scm
    reverted = []
    commit = head
    for _ in revert:
        commit_data = scm.describe_commit(commit)
        reverted.append(commit_data.reverted_commit_hashes())
        commit = commit_data.parents[0]
    assert reverted == [[shas[i]] for i in reversed(revert)]
    assert (
        subprocess.check_output(
            ["git", "show", "HEAD:backout-test"], cwd=revert_repo.pull_path, text=True
        )
        == expected_file
    )
    checks.assert_called_once()
    assert Push.objects.filter(repo=revert_repo).exists()


@pytest.mark.django_db
def test_automation_revert_reason(revert_repo, commit_contents, run_revert_job):
    shas = commit_contents(["base\n", "broken\n"])
    job, _checks = run_revert_job([shas[1]], reason="for causing bc failures")
    assert job.status == JobStatus.LANDED, job.error
    assert (
        subprocess.check_output(
            ["git", "show", "-s", "--format=%s", "HEAD"],
            cwd=revert_repo.pull_path,
            text=True,
        ).strip()
        == 'Revert "Bug 123 - Startup change" for causing bc failures'
    )


@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["", "for causing\nfailures"])
def test_automation_revert_invalid_reason(client, headless_user, revert_repo, reason):
    _user, token = headless_user
    response = client.post(
        f"/api/repo/{revert_repo.name}",
        data={"actions": [{"action": "revert", "commit": "a" * 40, "reason": reason}]},
        content_type="application/json",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422, response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "contents,revert,check_errors,checks_called",
    [
        (["base\n", "broken\n"], ["0" * 40], (), False),
        (["base\n", "broken\n", "later change\n"], [2, "0" * 40], (), False),
        (["base\n", "broken\n", "later change\n"], [1], (), False),
        (["base\n", "broken\n"], [1], ("Blocked",), True),
    ],
)
def test_automation_revert_fails(
    revert_repo,
    commit_contents,
    run_revert_job,
    contents,
    revert,
    check_errors,
    checks_called,
):
    shas = commit_contents(contents)
    original = seed_head(revert_repo)
    targets = [shas[r] if isinstance(r, int) else r for r in revert]
    job, checks = run_revert_job(targets, check_errors)
    assert job.status == JobStatus.FAILED, job.error
    assert seed_head(revert_repo) == original
    assert checks.called == checks_called


@pytest.mark.django_db
@pytest.mark.parametrize(
    "commit_age_hours,max_age_hours,expected_status,expected_error",
    [
        (0, 24, JobStatus.LANDED, ""),
        (48, 24, JobStatus.FAILED, "ago"),
        (48, 72, JobStatus.LANDED, ""),
    ],
)
def test_automation_revert_max_age(
    revert_repo,
    commit_contents,
    run_revert_job,
    monkeypatch,
    commit_age_hours,
    max_age_hours,
    expected_status,
    expected_error,
):
    commit_date = datetime.datetime.now() - datetime.timedelta(hours=commit_age_hours)
    monkeypatch.setenv("GIT_COMMITTER_DATE", commit_date.isoformat())
    ConfigurationVariable.set(
        ConfigurationKey.REVERT_MAX_AGE_HOURS,
        VariableTypeChoices.INT,
        str(max_age_hours),
    )
    shas = commit_contents(["base\n", "broken\n"])
    job, _checks = run_revert_job([shas[1]])
    assert job.status == expected_status, job.error
    assert expected_error in job.error


@pytest.mark.django_db
def test_automation_job_add_commit_success_git(
    automation_worker,
    repo_mc,
    mock_phab_trigger_repo_update_apply_async,
    git_patch,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a job and actions
    job, _actions = automation_job(
        actions=[
            {
                "action": "add-commit",
                "content": git_patch(),
                "patch_format": "git-format-patch",
            },
            {
                "action": "add-commit",
                "content": git_patch(
                    1
                ),  # Patch with non-UTF8 binary in text-like file.
                "patch_format": "git-format-patch",
            },
        ],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job)

    assert job.status == JobStatus.LANDED, job.error
    assert len(job.landed_commit_id) == 40, "Landed commit ID should be a 40-char SHA."

    assert scm.push.call_count == 1
    assert len(scm.push.call_args) == 2
    assert len(scm.push.call_args[0]) == 1
    assert scm.push.call_args[1] == {"push_target": "", "force_push": False, "tags": []}


@pytest.mark.django_db
def test_automation_job_add_commit_base64_success_git(
    automation_worker,
    repo_mc,
    mock_phab_trigger_repo_update_apply_async,
    git_patch,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a valid patch and base64-encode it.
    patch_text = git_patch()
    patch_bytes = patch_text.encode("utf-8")
    patch_b64 = base64.b64encode(patch_bytes).decode("ascii")

    # Create a job and the new base64 commit action.
    job, _actions = automation_job(
        actions=[
            {
                "action": "add-commit-base64",
                "content": patch_b64,
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job)
    assert scm.push.call_count == 1
    assert len(scm.push.call_args) == 2
    assert len(scm.push.call_args[0]) == 1
    assert scm.push.call_args[1] == {"push_target": "", "force_push": False, "tags": []}
    assert job.status == JobStatus.LANDED, job.error
    assert len(job.landed_commit_id) == 40, "Landed commit ID should be a 40-char SHA."


@pytest.mark.django_db
def test_automation_job_add_commit_fail(
    repo_mc,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a job and actions
    job, _actions = automation_job(
        actions=[
            {
                "action": "add-commit",
                "content": "FAIL",
                "patch_format": "git-format-patch",
            },
        ],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert not automation_worker.run_job(job)
    assert job.status == JobStatus.FAILED, "Automation job should fail."
    assert scm.push.call_count == 0


@pytest.mark.django_db
def test_automation_job_create_commit_success(
    repo_mc,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    get_failing_check_diff,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a job and actions
    job, _actions = automation_job(
        actions=[
            {
                "action": "create-commit",
                "author": "Test User <test@example.com>",
                "commitmsg": "No bug: commit success",
                "date": 0,
                "diff": get_failing_check_diff("valid"),
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job)
    assert scm.push.call_count == 1
    assert len(scm.push.call_args) == 2
    assert len(scm.push.call_args[0]) == 1
    assert scm.push.call_args[0][0] == repo.url
    assert scm.push.call_args[1] == {"push_target": "", "force_push": False, "tags": []}
    assert job.status == JobStatus.LANDED, job.error
    assert len(job.landed_commit_id) == 40, "Landed commit ID should be a 40-char SHA."


MILESTONE_TRACKING_FLAG_TEMPLATE = "cf_status_firefox{milestone}"

# Diffs applied to the commits of an uplift job, in order. The first commit adds
# `config/milestone.txt`, which is read to build the tracking flag name.
UPLIFT_JOB_DIFFS = (PATCH_MILESTONE_DIFF, PATCH_DIFF, PATCH_DIFF_2)


def make_bmo_bug(bug_id: str) -> dict:
    """Build the BMO representation of a bug awaiting an uplift landing."""
    return {
        "id": bug_id,
        "keywords": [],
        "whiteboard": "[checkin-needed-main]",
        "cf_status_firefox142": "---",
    }


@pytest.fixture
def mock_uplift_get_bug(monkeypatch) -> mock.MagicMock:
    """Stub out the BMO bug fetch made when updating bugs after an uplift."""
    mock_get_bug = mock.MagicMock()
    mock_get_bug.return_value = {"bugs": [make_bmo_bug("123456")]}

    monkeypatch.setattr("lando.api.legacy.uplift.bmo.uplift_get_bug", mock_get_bug)

    return mock_get_bug


@pytest.fixture
def mock_uplift_update_bug(monkeypatch) -> mock.MagicMock:
    """Stub out the BMO bug update made when updating bugs after an uplift."""
    mock_update_bug = mock.MagicMock()

    monkeypatch.setattr(
        "lando.api.legacy.uplift.bmo.uplift_update_bug", mock_update_bug
    )

    return mock_update_bug


@pytest.fixture
def run_uplift_automation_job(automation_worker, automation_job) -> Callable:
    """Run an automation job landing one commit per given commit message."""

    def run_job(repo: Repo, commitmsgs: list[str]) -> AutomationJob:
        if len(commitmsgs) > len(UPLIFT_JOB_DIFFS):
            raise ValueError(
                f"This fixture can land at most {len(UPLIFT_JOB_DIFFS)} commits."
            )

        job, _actions = automation_job(
            actions=[
                {
                    "action": "create-commit",
                    "author": "Test User <test@example.com>",
                    "commitmsg": commitmsg,
                    "date": 0,
                    "diff": diff,
                }
                for commitmsg, diff in zip(commitmsgs, UPLIFT_JOB_DIFFS, strict=False)
            ],
            status=JobStatus.SUBMITTED,
            requester_email="example@example.com",
            target_repo=repo,
        )

        automation_worker.worker_instance.applicable_repos.add(repo)

        repo.scm.push = mock.MagicMock()

        automation_worker.run_job(job)

        return job

    return run_job


@pytest.mark.django_db
def test_automation_job_updates_bugs_for_uplift(
    mock_phab_trigger_repo_update_apply_async,
    repo_mc,
    run_uplift_automation_job,
    mock_uplift_get_bug,
    mock_uplift_update_bug,
):
    """Bug 1979090: an uplift pushed via the CLI updates the bug tracking flags."""
    repo = repo_mc(
        SCMType.GIT,
        approval_required=True,
        milestone_tracking_flag_template=MILESTONE_TRACKING_FLAG_TEMPLATE,
    )

    job = run_uplift_automation_job(repo, ["Bug 123456: uplift a fix r=reviewer"])

    assert job.status == JobStatus.LANDED, job.error
    assert mock_uplift_update_bug.call_count == 1, (
        "Bugs should be updated after landing an uplift."
    )
    assert mock_uplift_update_bug.call_args[0][0] == {
        "ids": [123456],
        "cf_status_firefox142": "fixed",
        "whiteboard": "",
    }, "Tracking flag and whiteboard should be updated for the landed bug."


@pytest.mark.django_db
def test_automation_job_updates_bugs_for_uplift_multiple_commits(
    mock_phab_trigger_repo_update_apply_async,
    repo_mc,
    run_uplift_automation_job,
    mock_uplift_get_bug,
    mock_uplift_update_bug,
):
    """Every bug referenced by the commits of an uplift push should be updated."""
    mock_uplift_get_bug.return_value = {
        "bugs": [make_bmo_bug("123456"), make_bmo_bug("234567")]
    }
    repo = repo_mc(
        SCMType.GIT,
        approval_required=True,
        milestone_tracking_flag_template=MILESTONE_TRACKING_FLAG_TEMPLATE,
    )

    job = run_uplift_automation_job(
        repo,
        [
            "Bug 123456: uplift a fix r=reviewer",
            "Bug 234567: uplift another fix r=reviewer",
        ],
    )

    assert job.status == JobStatus.LANDED, job.error
    assert mock_uplift_get_bug.call_args[0][0] == {"id": "123456,234567"}, (
        "Bugs from every commit in the push should be fetched."
    )
    assert [call[0][0]["ids"] for call in mock_uplift_update_bug.call_args_list] == [
        [123456],
        [234567],
    ], "Each bug referenced by the push should be updated."


@pytest.mark.parametrize(
    "approval_required,commitmsg,reason",
    (
        (
            False,
            "Bug 123456: land a fix r=reviewer",
            "the repo does not require approval",
        ),
        (True, "No bug: uplift a fix r=reviewer", "no bugs are referenced"),
    ),
)
@pytest.mark.django_db
def test_automation_job_skips_bug_update(
    mock_phab_trigger_repo_update_apply_async,
    repo_mc,
    run_uplift_automation_job,
    mock_uplift_get_bug,
    mock_uplift_update_bug,
    approval_required: bool,
    commitmsg: str,
    reason: str,
):
    """Bugs should only be updated for uplift landings which reference bugs."""
    repo = repo_mc(
        SCMType.GIT,
        approval_required=approval_required,
        milestone_tracking_flag_template=MILESTONE_TRACKING_FLAG_TEMPLATE,
    )

    job = run_uplift_automation_job(repo, [commitmsg])

    assert job.status == JobStatus.LANDED, job.error
    assert mock_uplift_get_bug.call_count == 0, (
        f"Bugs should not be fetched when {reason}."
    )
    assert mock_uplift_update_bug.call_count == 0, (
        f"Bugs should not be updated when {reason}."
    )


@pytest.mark.django_db
def test_automation_job_notifies_user_of_bug_update_failure(
    mock_phab_trigger_repo_update_apply_async,
    repo_mc,
    run_uplift_automation_job,
    monkeypatch,
):
    """A failed bug update should notify the requester without failing the job."""
    mock_update_bugs = mock.MagicMock()
    mock_update_bugs.side_effect = Exception("Forcing a failed bug update")
    monkeypatch.setattr(
        "lando.api.legacy.workers.base.update_bugs_for_uplift", mock_update_bugs
    )

    mock_notify = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.base.notify_user_of_bug_update_failure", mock_notify
    )

    repo = repo_mc(
        SCMType.GIT,
        approval_required=True,
        milestone_tracking_flag_template=MILESTONE_TRACKING_FLAG_TEMPLATE,
    )

    job = run_uplift_automation_job(repo, ["Bug 123456: uplift a fix r=reviewer"])

    assert job.status == JobStatus.LANDED, job.error
    assert mock_notify.call_count == 1, (
        "Requester should be notified of the bug update failure."
    )
    assert mock_notify.call_args[0][1] == f"automation job {job.id}", (
        "Notification should identify the automation job."
    )


@pytest.mark.parametrize("bad_action_type", FAILING_CHECK_TYPES)
@pytest.mark.django_db
def test_automation_job_create_commit_failed_check_hooks_enabled(
    repo_mc,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    get_failing_check_action_reason: Callable,
    bad_action_type: str,
    extract_email: Callable,
    automation_job: Callable,
):
    bad_action, reason = get_failing_check_action_reason(bad_action_type)

    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    repo.hooks_enabled = True

    author_email = extract_email(bad_action["author"])

    job, _actions = automation_job(
        actions=[bad_action],
        status=JobStatus.SUBMITTED,
        requester_email=author_email,
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), "Job indicated that it should be retried"
    assert job.status == JobStatus.FAILED, (
        f"Job unexpectedly succeeded for commit `{bad_action['commitmsg']}`"
    )
    assert reason in job.error, "Expected job failure reason was not found"


@pytest.mark.django_db
def test_automation_job_create_commit_failed_check_hooks_disabled(
    repo_mc,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    get_failing_check_action_reason: Callable,
    extract_email: Callable,
    automation_job: Callable,
):
    bad_action, _reason = get_failing_check_action_reason("nobug")

    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    repo.hooks_enabled = False

    author_email = extract_email(bad_action["author"])

    job, _actions = automation_job(
        actions=[bad_action],
        status=JobStatus.SUBMITTED,
        requester_email=author_email,
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), "Job indicated that it should be retried"
    assert job.status == JobStatus.LANDED, "Job did not succeed despite disabled hooks."


@pytest.fixture
def get_failing_check_action_reason(get_failing_check_commit_reason):
    def failed_check_action_factory(name: str) -> tuple[dict, str] | None:
        """Factory providing a check-failing action, and the expected failure reason.

        See FAILING_CHECK_TYPES for the list of commit types available for request.

        For convenience, a "valid" case is also available.
        """
        # We simply take a failing commit metadata, and add the rest of the
        # AutomationAction payload.
        action_reason = get_failing_check_commit_reason(name)
        action_reason[0]["action"] = "create-commit"
        action_reason[0]["date"] = 0
        return action_reason

    return failed_check_action_factory


@pytest.mark.django_db
def test_automation_job_create_commit_failed_check_override(
    repo_mc,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async: mock.Mock,
    get_failing_check_action_reason: Callable,
    get_failing_check_diff,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    no_bug_action_data = get_failing_check_action_reason("nobug")[0]
    override_action_data = {
        "action": "create-commit",
        "author": "Test User <test@example.com>",
        "commitmsg": "IGNORE BAD COMMIT MESSAGES",
        "date": 0,
        "diff": get_failing_check_diff("valid2"),
    }

    # Create a job and _all_ invalid actions
    job, _actions = automation_job(
        actions=[no_bug_action_data, override_action_data],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), "Job indicated that it should be retried"
    assert job.status == JobStatus.LANDED, f"Job failed despite overrides: {job.error}"


@pytest.fixture
def mock_landing_checks_run(monkeypatch: pytest.MonkeyPatch):
    mock_run = mock.MagicMock()
    mock_run.return_value = []
    monkeypatch.setattr("lando.utils.landing_checks.LandingChecks.run", mock_run)
    return mock_run


@pytest.mark.django_db
def test_automation_job_create_commit_failed_check_unchecked(
    repo_mc: Callable,
    automation_worker: AutomationWorker,
    mock_phab_trigger_repo_update_apply_async: mock.Mock,
    mock_landing_checks_run: mock.Mock,
    get_failing_check_action_reason: Callable,
    get_failing_check_diff: Callable,
    automation_job: Callable,
    monkeypatch: pytest.MonkeyPatch,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    no_bug_action_data = get_failing_check_action_reason("nobug")[0]
    release_action_data = {
        "action": "create-commit",
        "author": "Test User <test@example.com>",
        "commitmsg": "some commit a=release",
        "date": 0,
        "diff": get_failing_check_diff("valid2"),
    }

    automation_worker.worker_instance.applicable_repos.add(repo)
    scm.push = mock.MagicMock()

    # Create a job with an invalid action.
    job, _actions = automation_job(
        actions=[no_bug_action_data],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )
    automation_worker.run_job(job)
    assert mock_landing_checks_run.call_count == 1

    # Create the same job with an invalid action and a commit with release override.
    mock_landing_checks_run.reset_mock()
    job, _actions = automation_job(
        actions=[no_bug_action_data, release_action_data],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )
    automation_worker.run_job(job)
    assert mock_landing_checks_run.call_count == 0


@pytest.mark.django_db
def test_automation_job_create_commit_patch_conflict(
    repo_mc,
    automation_worker,
    monkeypatch,
    get_failing_check_diff,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)

    job, _actions = automation_job(
        actions=[
            {
                "action": "create-commit",
                "author": "Test User <test@example.com>",
                "commitmsg": "No bug: conflict commit",
                "date": 0,
                "diff": get_failing_check_diff("valid"),
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="example@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    def raise_conflict(*args, **kwargs):
        raise PatchConflict("Conflict in patch")

    monkeypatch.setattr(repo.scm, "apply_patch", raise_conflict)

    assert not automation_worker.run_job(job)

    assert "Merge conflict while creating commit" in job.error
    job.refresh_from_db()
    assert job.status == JobStatus.FAILED


def _create_split_branches_for_merge(
    scm: AbstractSCM,
    create_git_commit: Callable,
    repo_path: str,
    main_branch: str = "main",
    feature_branch: str = "feature",
):
    subprocess.run(["git", "switch", main_branch], cwd=repo_path, check=True)
    main_file = create_git_commit(repo_path)
    main_commit = scm.head_ref()

    subprocess.run(
        ["git", "switch", "-c", feature_branch, "HEAD^"], cwd=repo_path, check=True
    )
    feature_file = create_git_commit(repo_path)
    feature_commit = scm.head_ref()

    subprocess.run(["git", "switch", main_branch], cwd=repo_path, check=True)

    return main_commit, main_file, feature_commit, feature_file


@pytest.mark.parametrize("strategy", [None, "ours", "theirs"])
@pytest.mark.django_db
def test_automation_job_merge_onto_success_git(
    strategy: str | None,
    repo_mc: Callable,
    automation_worker: AutomationWorker,
    create_git_commit: Callable,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm
    scm.push = mock.MagicMock()

    # Create a repo with diverging history
    main_commit, main_file, feature_commit, feature_file = (
        _create_split_branches_for_merge(scm, create_git_commit, repo.system_path)
    )

    job, _actions = automation_job(
        actions=[
            {
                "action": "merge-onto",
                "commit_message": f"No bug: Merge test with strategy {strategy}",
                "strategy": strategy,
                "target": feature_commit,
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert automation_worker.run_job(job)
    assert job.status == JobStatus.LANDED, f"Job unexpectedly failed: {job.error}"
    assert scm.push.called
    assert len(job.landed_commit_id) == 40


@pytest.mark.django_db
def test_automation_job_merge_onto_fast_forward_git(
    repo_mc: Callable,
    mock_landing_checks_run: mock.Mock,
    create_git_commit: Callable,
    automation_worker: AutomationWorker,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm
    scm.push = mock.MagicMock()

    repo_path = Path(repo.system_path)

    # Start on main, make a commit.
    subprocess.run(["git", "switch", "main"], cwd=repo_path, check=True)
    create_git_commit(repo_path)

    # Create feature branch from main, add another commit.
    subprocess.run(["git", "switch", "-c", "feature"], cwd=repo_path, check=True)
    create_git_commit(repo_path)
    feature_sha = scm.head_ref()

    # Return to base (fast-forward target).
    subprocess.run(["git", "switch", "main"], cwd=repo_path, check=True)

    job, _actions = automation_job(
        actions=[
            {
                "action": "merge-onto",
                "commit_message": "Fast-forward merge test",
                "strategy": None,
                "target": feature_sha,
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert automation_worker.run_job(job)
    assert mock_landing_checks_run.call_count == 0
    assert job.status == JobStatus.LANDED

    head_ref = scm.head_ref()
    assert head_ref == feature_sha, "New `head_ref` should match the `feature_sha`."

    # Confirm only one parent (not a merge commit)
    parents = (
        subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", head_ref],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .split()
    )

    assert len(parents) == 2, (
        f"Expected fast-forward commit with 1 parent, got: {parents}"
    )


@pytest.mark.django_db
def test_automation_job_merge_onto_fail(
    repo_mc,
    automation_worker,
    monkeypatch,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)

    job, _actions = automation_job(
        actions=[
            {
                "action": "merge-onto",
                "commit_message": "bad merge",
                "strategy": None,
                "target": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert not automation_worker.run_job(job), "Job should not complete."
    assert job.status == JobStatus.FAILED
    assert "Aborting, could not perform `merge-onto`" in job.error


@pytest.mark.django_db
def test_automation_job_tag_success_git_tip_commit(
    repo_mc: Callable,
    automation_worker: AutomationWorker,
    create_git_commit: Callable,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    head_ref = scm.head_ref()

    # Create a new commit that will be tagged
    create_git_commit(Path(repo.system_path))

    tag_name = "v-tagtest-git"

    job, _actions = automation_job(
        actions=[
            {
                "action": "tag",
                "name": tag_name,
                "target": head_ref,
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert automation_worker.run_job(job)
    assert job.status == JobStatus.LANDED

    # Tag should be on the most recent commit.
    expected_commit = scm.head_ref()

    # now compare to the tag
    tag_commit = subprocess.run(
        ["git", "rev-list", "-n", "1", tag_name],
        cwd=repo.system_path,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()

    assert tag_commit == expected_commit


@pytest.mark.django_db
def test_automation_job_tag_retag_success_git(
    repo_mc: Callable,
    active_mock: Callable,
    create_git_commit: Callable,
    automation_worker: AutomationWorker,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    active_mock(scm, "push")
    scm.push.side_effect = [
        SCMInternalServerError("Some Github error", "403"),
        scm.push.side_effect,
    ]

    head_ref = scm.head_ref()

    # Create a new commit that will be tagged
    create_git_commit(Path(repo.system_path))

    tag_name = "v-tagtest-git"

    job, _actions = automation_job(
        actions=[
            {
                "action": "tag",
                "name": tag_name,
                "target": head_ref,
            }
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert not automation_worker.run_job(job), (
        "The automation job should not have succeeded the first time."
    )
    assert job.status == JobStatus.DEFERRED, (
        "Job should have been deferred on first push exception."
    )
    assert "Some Github error" in job.error

    # This is an test for the current internal behaviour that a tags remains after a
    # failure, which the deferral should be able to work around.
    assert scm._git_run("tag", "-l", tag_name, cwd=scm.path), (
        f"Though the job has failed, we would have expected a stray {tag_name} tag to still be present."
    )

    assert automation_worker.run_job(job)
    assert job.status == JobStatus.LANDED, "Job should have landed on second run."

    # Tag should be on the most recent commit.
    expected_commit = scm.head_ref()

    # now compare to the tag
    tag_commit = subprocess.run(
        ["git", "rev-list", "-n", "1", tag_name],
        cwd=repo.system_path,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()

    assert tag_commit == expected_commit


@pytest.mark.django_db
def test_automation_job_tag_success_git_new_commit(
    repo_mc: Callable,
    mock_landing_checks_run: mock.Mock,
    automation_worker: AutomationWorker,
    create_git_commit: Callable,
    git_patch: Callable,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a new commit that will be tagged
    create_git_commit(Path(repo.system_path))

    tag_name = "v-tagtest-git"

    job, _actions = automation_job(
        actions=[
            {
                "action": "add-commit",
                "content": git_patch(),
                "patch_format": "git-format-patch",
            },
            {"action": "tag", "name": tag_name, "target": None},
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert automation_worker.run_job(job)
    assert mock_landing_checks_run.call_count == 1
    assert job.status == JobStatus.LANDED

    # Tag should be on the most recent commit.
    expected_commit = scm.head_ref()

    # now compare to the tag
    tag_commit = subprocess.run(
        ["git", "rev-list", "-n", "1", tag_name],
        cwd=repo.system_path,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()

    assert tag_commit == expected_commit


@pytest.mark.django_db
def test_automation_job_tag_failure_git(
    repo_mc: Callable,
    automation_worker: AutomationWorker,
    create_git_commit: Callable,
    git_patch: Callable,
    automation_job: Callable,
):
    repo = repo_mc(SCMType.GIT)

    # Create a new commit that will be tagged
    create_git_commit(Path(repo.system_path))

    tag_name = "v-tagtest-git"

    job, _actions = automation_job(
        actions=[
            {
                "action": "add-commit",
                "content": git_patch(),
                "patch_format": "git-format-patch",
            },
            {"action": "tag", "name": tag_name, "target": "bad-target"},
        ],
        status=JobStatus.SUBMITTED,
        requester_email="test@example.com",
        target_repo=repo,
    )

    automation_worker.worker_instance.applicable_repos.add(repo)

    assert not automation_worker.run_job(job)
    job.refresh_from_db()
    assert job.status == JobStatus.FAILED
    assert "Aborting, could not perform `tag`, action #1" in job.error


@pytest.mark.parametrize(
    "name,target",
    [
        ("--file=/etc/passwd", None),
        ("valid-tag", "--file=/etc/passwd"),
        ("-n", "HEAD"),
        ("--message=evil", "HEAD"),
    ],
    ids=[
        "malicious_name",
        "malicious_target",
        "option_flag_name",
        "option_flag_name_with_value",
    ],
)
def test_tag_action_rejects_option_injection(name: str, target: str | None):
    """Verify that `TagAction` rejects values starting with `-`."""
    with pytest.raises(ValidationError, match="must not start with `-`"):
        TagAction(action="tag", name=name, target=target)


@pytest.mark.parametrize(
    "target",
    [
        "--strategy-option=theirs",
        "--no-commit",
        "-s",
    ],
    ids=[
        "strategy_option_injection",
        "no_commit_flag",
        "short_option_flag",
    ],
)
def test_merge_onto_action_rejects_option_injection(target: str):
    """Verify that `MergeOntoAction` rejects `target` values starting with `-`."""
    with pytest.raises(ValidationError, match="must not start with `-`"):
        MergeOntoAction(
            action="merge-onto",
            commit_message="test merge",
            strategy=None,
            target=target,
        )


@pytest.mark.parametrize(
    "branch_name,commit_sha",
    [
        ("--option-injection", None),
        ("VALID_BRANCH", "--option-injection"),
        ("-flag", "abc123"),
    ],
    ids=[
        "malicious_branch_name",
        "malicious_commit_sha",
        "option_flag_branch_name",
    ],
)
def test_relbranch_specifier_rejects_option_injection(
    branch_name: str, commit_sha: str | None
):
    """Verify that `RelBranchSpecifier` rejects values starting with `-`."""
    with pytest.raises(ValidationError, match="must not start with `-`"):
        RelBranchSpecifier(branch_name=branch_name, commit_sha=commit_sha)


@pytest.mark.parametrize(
    "value",
    [
        "--file=/etc/passwd",
        "-n",
        "--message=evil",
        "-",
    ],
    ids=[
        "long_option_with_value",
        "short_option",
        "long_option_with_equals",
        "bare_dash",
    ],
)
def test_reject_cli_flags_rejects_flags(value: str):
    """Values starting with `-` should be rejected."""
    with pytest.raises(ValueError, match="must not start with `-`"):
        reject_cli_flags(value)


@pytest.mark.parametrize(
    "value",
    [
        "  --file=/etc/passwd",
        "\t-n",
        " --message=evil ",
        "  -  ",
    ],
    ids=[
        "leading_spaces_long_option",
        "leading_tab_short_option",
        "surrounded_by_spaces",
        "padded_bare_dash",
    ],
)
def test_reject_cli_flags_rejects_whitespace_padded_flags(value: str):
    """Whitespace-padded values that resolve to flags should be rejected."""
    with pytest.raises(ValueError, match="must not start with `-`"):
        reject_cli_flags(value)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("HEAD", "HEAD"),
        ("main", "main"),
        ("abc123", "abc123"),
        ("valid-tag", "valid-tag"),
        ("  valid-tag  ", "valid-tag"),
    ],
    ids=[
        "simple_ref",
        "branch_name",
        "commit_sha",
        "tag_with_hyphen",
        "stripped_whitespace",
    ],
)
def test_reject_cli_flags_allows_valid_values(value: str, expected: str):
    """Valid values should pass through, with whitespace stripped."""
    assert reject_cli_flags(value) == expected, (
        f"`reject_cli_flags({value!r})` should return {expected!r}."
    )


@pytest.mark.parametrize(
    "value",
    [
        "safe\x00--evil",
        "\x00",
        "HEAD\x00",
    ],
    ids=[
        "null_byte_mid_string",
        "bare_null_byte",
        "trailing_null_byte",
    ],
)
def test_reject_cli_flags_rejects_null_bytes(value: str):
    """Values containing null bytes should be rejected."""
    with pytest.raises(ValueError, match="must not contain null bytes"):
        reject_cli_flags(value)


@pytest.mark.parametrize(
    "value",
    [
        "safe\n--evil",
        "safe\r--evil",
        "safe\r\n--evil",
        "HEAD\n",
    ],
    ids=[
        "newline_mid_string",
        "carriage_return_mid_string",
        "crlf_mid_string",
        "trailing_newline",
    ],
)
def test_reject_cli_flags_rejects_newlines(value: str):
    """Values containing newlines should be rejected."""
    with pytest.raises(ValueError, match="must not contain newlines"):
        reject_cli_flags(value)


@pytest.mark.django_db
def test_create_and_push_to_new_relbranch(
    client,
    repo_mc,
    automation_worker,
    headless_user,
    request,
    git_patch,
):
    user, token = headless_user
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    # Create a base commit (HEAD)
    subprocess.run(["git", "switch", "main"], cwd=repo.system_path)
    file_path = Path(repo.system_path) / "relbranch.txt"
    file_path.write_text("relbranch base\n")
    subprocess.run(["git", "add", "."], cwd=repo.system_path)
    subprocess.run(["git", "commit", "-m", "Base commit"], cwd=repo.system_path)
    base_commit = scm.head_ref()

    # Create a second commit to ensure the RelBranch can be created from any
    # arbitrary commit, not just the current head.
    head_file = Path(repo.system_path) / "head.txt"
    head_file.write_text("head\n")
    subprocess.run(["git", "add", "."], cwd=repo.system_path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "HEAD commit"], cwd=repo.system_path, check=True
    )
    head_commit = scm.head_ref()

    assert base_commit != head_commit

    relbranch_name = "FIREFOX_ESR_999_99_X_RELBRANCH"

    body = {
        "relbranch": {
            "branch_name": relbranch_name,
            "commit_sha": base_commit,
        },
        "actions": [
            {
                "action": "add-commit",
                "content": git_patch(),
                "patch_format": "git-format-patch",
            },
        ],
    }

    # Submit the job
    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "Lando-User/testuser@example.org",
        },
    )

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)

    automation_worker.worker_instance.applicable_repos.add(repo)
    assert automation_worker.run_job(job)

    assert job.status == JobStatus.LANDED
    assert job.landed_commit_id is not None

    # Fetch from `origin` so the remotes are available locally.
    subprocess.run(["git", "fetch", "origin"], cwd=repo.system_path, check=True)

    remote_branches = subprocess.run(
        ["git", "ls-remote", "--heads", repo.push_path, relbranch_name],
        cwd=repo.system_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert f"refs/heads/{relbranch_name}" in remote_branches, (
        "Push did not create a new RelBranch."
    )

    local_sha = scm.head_ref()
    remote_sha = subprocess.run(
        ["git", "rev-parse", f"origin/{relbranch_name}"],
        cwd=repo.system_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert local_sha == remote_sha, "Remote relbranch SHA does not match local SHA."

    # Confirm new commit is based on base_commit
    current_commit = scm.head_ref()
    parents = (
        subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", current_commit],
            cwd=repo.system_path,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .split()
    )

    assert base_commit in parents[1:], (
        f"Expected base_commit {base_commit} to be parent of {current_commit}"
    )

    # Confirm that 'head.txt' is not present on the relbranch
    tree_files = (
        subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", current_commit],
            cwd=repo.system_path,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .splitlines()
    )

    assert "head.txt" not in tree_files, "'head.txt' should not exist on the relbranch"

    # Confirm `Push` has the correct branch name.
    pushes = Push.objects.all()
    assert len(pushes) == 1
    assert pushes[0].branch == relbranch_name, (
        f"Completed push should point to `{relbranch_name}`."
    )


@pytest.mark.django_db
def test_push_to_existing_relbranch(
    client,
    repo_mc,
    automation_worker,
    headless_user,
    request,
    git_patch,
):
    user, token = headless_user
    repo = repo_mc(SCMType.GIT)
    scm = repo.scm

    relbranch_name = "FIREFOX_ESR_999_99_X_RELBRANCH"

    # Create branch manually and push it to simulate an existing remote relbranch
    subprocess.run(
        ["git", "switch", "-c", relbranch_name], cwd=repo.system_path, check=True
    )
    file_path = Path(repo.system_path) / "existing-relbranch.txt"
    file_path.write_text("existing relbranch base\n")
    subprocess.run(["git", "add", "."], cwd=repo.system_path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial relbranch commit"],
        cwd=repo.system_path,
        check=True,
    )
    subprocess.run(
        ["git", "push", "origin", relbranch_name], cwd=repo.system_path, check=True
    )

    subprocess.run(["git", "switch", "main"], cwd=repo.system_path, check=True)

    body = {
        "relbranch": {"branch_name": relbranch_name},
        "actions": [
            {
                "action": "add-commit",
                "content": git_patch(),
                "patch_format": "git-format-patch",
            },
        ],
    }

    # Submit the job
    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(body),
        content_type="application/json",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "Lando-User/testuser@example.org",
        },
    )

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)

    automation_worker.worker_instance.applicable_repos.add(repo)
    assert automation_worker.run_job(job)

    assert job.status == JobStatus.LANDED
    assert job.landed_commit_id is not None

    # Fetch updated remote refs
    subprocess.run(["git", "fetch", "origin"], cwd=repo.system_path, check=True)

    # Ensure remote branch exists
    remote_branches = subprocess.run(
        ["git", "ls-remote", "--heads", repo.push_path, relbranch_name],
        cwd=repo.system_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert f"refs/heads/{relbranch_name}" in remote_branches, (
        "Expected relbranch to exist on remote after push."
    )

    # Compare local HEAD to remote relbranch SHA
    local_sha = scm.head_ref()
    remote_sha = subprocess.run(
        ["git", "rev-parse", f"origin/{relbranch_name}"],
        cwd=repo.system_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert local_sha == remote_sha, "Remote relbranch SHA does not match local SHA."

    # Confirm `Push` has the correct branch name.
    pushes = Push.objects.all()
    assert len(pushes) == 1
    assert pushes[0].branch == relbranch_name, (
        f"Completed push should point to `{relbranch_name}`."
    )


@pytest.mark.parametrize(
    "relbranch_specifier,expected_target_cset,expected_push_target",
    [
        # Case 2: Only branch_name
        (
            {"branch_name": "FIREFOX_ESR_123_45_X_RELBRANCH"},
            "FIREFOX_ESR_123_45_X_RELBRANCH",
            "FIREFOX_ESR_123_45_X_RELBRANCH",
        ),
        # Case 3: branch_name + commit_sha
        (
            {
                "branch_name": "FIREFOX_ESR_123_45_X_RELBRANCH",
                "commit_sha": "blah1234",
            },
            "blah1234",
            "FIREFOX_ESR_123_45_X_RELBRANCH",
        ),
    ],
)
@pytest.mark.django_db
def test_resolve_push_target_from_relbranch(
    repo_mc,
    relbranch_specifier,
    expected_target_cset,
    expected_push_target,
    automation_job,
):
    repo = repo_mc(SCMType.GIT)

    # Set the push target to a default for the no-relbranch case.
    repo.push_target = "default_target"

    job, _actions = automation_job(
        actions=[],
        status="SUBMITTED",
        requester_email="user@example.com",
        target_repo=repo,
    )

    if relbranch_specifier:
        job.relbranch_name = relbranch_specifier.get("branch_name")
        job.relbranch_commit_sha = relbranch_specifier.get("commit_sha")

    target_cset, push_target = job.resolve_push_target_from_relbranch(repo)

    assert target_cset == expected_target_cset, "Expected checkout target is incorrect."
    assert push_target == expected_push_target, "Expected push target is incorrect."


@pytest.mark.django_db
def test_token_generation_security(headless_user):
    user, token = headless_user

    # Retrieve the stored token object.
    token_obj = ApiToken.objects.get(user=user)

    # Verify that the stored token prefix equals the first 8 characters of the token.
    assert token_obj.token_prefix == token[:8]

    # Ensure that the stored hash is not simply the raw token.
    assert token_obj.token_hash != token

    # Use Django's check_password to verify that the hash matches the raw token.
    assert check_password(token, token_obj.token_hash)


@pytest.mark.django_db
def test_valid_token_verification(headless_user):
    user, token = headless_user

    assert ApiToken.verify_token(token).user == user, (
        "verify_token should return the user for a valid token."
    )


@pytest.mark.django_db
def test_invalid_token_prefix_invalid(headless_user):
    user, token = headless_user

    first_char = token[0]

    new_char = "a" if first_char != "a" else "b"

    # Modify the token prefix so it is invalid.
    invalid_token = new_char + token[1:]

    # verify_token should raise a `ValueError` for bad token.
    with pytest.raises(ValueError):
        ApiToken.verify_token(invalid_token)


@pytest.mark.django_db
def test_invalid_token_prefix_valid(headless_user):
    user, token = headless_user

    last_char = token[-1]

    new_char = "a" if last_char != "a" else "b"

    # Modify the end of the token to confirm a found prefix must still
    # match the hash/salt.
    invalid_token = token[:-1] + new_char

    # verify_token should raise a `ValueError` for bad token.
    with pytest.raises(ValueError):
        ApiToken.verify_token(invalid_token)


@pytest.mark.django_db
def test_token_prefix_collision(monkeypatch, headless_user):
    """Force a scenario where two tokens share the same prefix.

    Although extremely unlikely in production, this ensures our filtering plus
    hash-check strategy works.
    """
    user, token = headless_user

    original_token_hex = secrets.token_hex

    def fake_token_hex(nbytes=20):
        # Force a constant prefix ("deadbeef")
        # while keeping the rest of the token random.
        return "deadbeef" + original_token_hex(nbytes=nbytes)[8:]

    monkeypatch.setattr(secrets, "token_hex", fake_token_hex)

    token1 = ApiToken.create_token(user)
    token2 = ApiToken.create_token(user)

    # Even if both tokens share the same prefix, each should verify correctly.
    assert ApiToken.verify_token(token1).user == user, (
        "First token with common prefix should return headless user."
    )
    assert ApiToken.verify_token(token2).user == user, (
        "Second token with common prefix should return headless user."
    )


@pytest.mark.django_db
def test_get_repo_info_success(client, headless_user, repo_mc):
    user, token = headless_user

    repo = repo_mc(SCMType.GIT)

    response = client.get(
        f"/api/repoinfo/{repo.short_name}",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 200, (
        "`repoinfo` should return 200 for successful response."
    )

    response_json = response.json()
    assert response_json["repo_url"] == repo.url, "`repo_url` does not match expected."
    assert response_json["branch_name"] == repo.default_branch, (
        "`branch_name` does not match expected."
    )
    assert response_json["scm_level"] == "scm_level_3", (
        "`scm_level` does not match expected."
    )


@pytest.mark.django_db
def test_get_repo_info_not_found(client, headless_user):
    user, token = headless_user

    response = client.get(
        "/api/repoinfo/nonexistent-repo",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 404, "Non-existent repo should return 404."
    assert response.json() == {
        "details": "Repo with short name nonexistent-repo does not exist."
    }


@pytest.mark.django_db
def test_automation_job_processing(automation_job):
    # Create a job.
    job, _actions = automation_job(status=JobStatus.SUBMITTED, actions=[])

    with job.processing():
        time.sleep(1)

    # Query for the job to ensure we inspect the result as it exists in the DB.
    job_from_db = AutomationJob.objects.get(id=job.id)
    assert job_from_db.duration_seconds > 0, (
        "`processing` should set and save the job duration."
    )


MULTITRAILER_COMMIT_MESSAGE = """Bug 1234567 - do something

This PR fixes a problem that was introduced in
Pull request: https://github.com/mozilla-conduit/test-repo/pull/12345

Pull request: https://github.com/mozilla-conduit/test-repo/pull/98765"""

MULTILINE_COMMIT_MESSAGE = """Bug 1234567 - do something

Something something

Pull request: https://github.com/mozilla-conduit/test-repo/pull/11111"""


@pytest.mark.parametrize(
    "commit_message,expected",
    [
        (
            "Pull request: https://github.com/mozilla-conduit/test-repo/pull/42",
            {
                "userinfo": None,
                "owner": "mozilla-conduit",
                "repo": "test-repo",
                "number": "42",
            },
        ),
        ("No pull request trailer here.", None),
        ("Pull request: https://wronghost.com/owner/repo/pull/1", None),
        (
            MULTITRAILER_COMMIT_MESSAGE,
            {
                "userinfo": None,
                "owner": "mozilla-conduit",
                "repo": "test-repo",
                "number": "98765",
            },
        ),
        (
            MULTILINE_COMMIT_MESSAGE,
            {
                "userinfo": None,
                "owner": "mozilla-conduit",
                "repo": "test-repo",
                "number": "11111",
            },
        ),
    ],
    ids=[
        "valid_https_trailer",
        "no_trailer",
        "wrong_host",
        "multiple_trailers",
        "multiline_message",
    ],
)
def test_parse_pr_url(commit_message, expected):
    """`parse_pr_url` extracts owner/repo/number from a PR trailer, or returns `None`."""
    assert PullRequest.parse_pr_url(commit_message) == expected, (
        "`parse_pr_url` should return the expected owner/repo/number mapping."
    )


FULL_SHA = "a" * 40
ANOTHER_FULL_SHA = "b" * 40


@pytest.mark.parametrize(
    "revert_commit_message,expected_hashes",
    [
        (f"This reverts commit {FULL_SHA}.", [FULL_SHA]),
        # A squashed revert names several commits in one message.
        (
            f"This reverts commit {FULL_SHA}.\nThis reverts commit {ANOTHER_FULL_SHA}.",
            [FULL_SHA, ANOTHER_FULL_SHA],
        ),
        ("A commit message with no revert trailer.", []),
    ],
    ids=[
        "one_full_sha",
        "two_full_shas_squashed",
        "no_revert_trailer",
    ],
)
def test_reverted_commit_hashes(
    revert_commit_message, expected_hashes, make_scm_commit
):
    """`find_reverted_commit_hashes` returns every reverted SHA."""
    commit = make_scm_commit(1)
    commit.desc = revert_commit_message
    assert commit.reverted_commit_hashes() == expected_hashes, (
        "`find_reverted_commit_hashes` should match every reverted SHA."
    )


@pytest.mark.parametrize(
    "description, is_revert",
    [
        ('Revert "Bug 1 - a thing"', True),
        ("Bug 1 - a normal commit", False),
    ],
    ids=[
        "revert",
        "no_revert",
    ],
)
def test_is_revert_commit(description, is_revert, make_scm_commit):
    """`is_revert_commit` returns true if a commit is a revert."""
    commit = make_scm_commit(1)
    commit.desc = description
    assert commit.is_revert_commit() == is_revert, (
        "`is_revert_commit` should match expected value"
    )


@mock.patch("lando.api.legacy.workers.automation_worker.GitHubAPIClient")
@mock.patch("lando.api.legacy.workers.automation_worker.LandoPullRequest.fetch")
@pytest.mark.django_db
def test_comment_on_reverted_pr_single_revert(
    mock_lpr_fetch,
    github_api_client,
    client,
    git_repo_github_push_path,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    automation_job,
    headless_user,
    create_git_commit,
    mock_github_pull_request,
):
    """Test that a comment is added to a PR when it is reverted by an automation job."""

    user, token = headless_user

    repo = git_repo_github_push_path
    seed_dir = repo.pull_path

    mock_github_api_client = mock.MagicMock()
    mock_pr = mock_github_pull_request(
        number=1, title="Bug 1234 - add a line", body="test description"
    )
    mock_lpr_fetch.return_value = mock_pr
    mock_github_api_client.repo_owner = "mozilla-conduit"
    mock_github_api_client.repo_name = "test-repo"

    github_api_client.return_value = mock_github_api_client

    commit_message = "Bug 1234 - add a line\n\ntest description\n\nPull request: https://github.com/mozilla-conduit/test-repo/pull/1"
    create_git_commit(Path(seed_dir), message=commit_message)

    generate_revert_commits(Path(seed_dir), "HEAD")
    patch_b64 = generate_revert_patch(Path(seed_dir), "HEAD~1", 1)

    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(
            {
                "actions": [{"action": "add-commit-base64", "content": patch_b64}],
            }
        ),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 202, f"Unexpected status code: {response.content}"

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)
    automation_worker.worker_instance.applicable_repos.add(repo)
    job.target_repo.scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), job.error

    job.refresh_from_db()
    assert job.status == JobStatus.LANDED, f"Job failed with error: {job.error}"

    assert_reverted_pr_comment(mock_pr, pr_number=1)


@mock.patch("lando.api.legacy.workers.automation_worker.GitHubAPIClient")
@mock.patch("lando.api.legacy.workers.automation_worker.LandoPullRequest.fetch")
@pytest.mark.django_db
def test_comment_on_reverted_prs_multiple_reverts_in_one_commit(
    mock_lpr_fetch,
    github_api_client,
    client,
    git_repo_github_push_path,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    automation_job,
    headless_user,
    create_git_commit,
    mock_github_pull_request,
):
    """Test that comments are added to multiple PRs when they are reverted by a single automation job."""
    user, token = headless_user

    repo = git_repo_github_push_path

    seed_dir = repo.pull_path

    mock_github_api_client = mock.MagicMock()
    mock_github_api_client.repo_owner = "mozilla-conduit"
    mock_github_api_client.repo_name = "test-repo"
    github_api_client.return_value = mock_github_api_client

    pr_1 = mock_github_pull_request(
        number=1, title="Bug 1234 - add a line", body="test description"
    )
    pr_2 = mock_github_pull_request(number=2, title="Bug 5678 - add another line")

    prs_by_number = {"1": pr_1, "2": pr_2}
    mock_lpr_fetch.side_effect = lambda _client, pr_number: prs_by_number[pr_number]

    commit_message_1 = "Bug 1234 - add a line\n\ntest description\nPull request: https://github.com/mozilla-conduit/test-repo/pull/1"
    create_git_commit(
        Path(seed_dir),
        message=commit_message_1,
        name="test.txt",
        content="added line\n",
    )

    commit_message_2 = "Bug 5678 - add another line\n\nPull request: https://github.com/mozilla-conduit/test-repo/pull/2"
    create_git_commit(
        Path(seed_dir),
        message=commit_message_2,
        name="test.txt",
        content="added line\n added another line\n",
    )

    generate_revert_commits(Path(seed_dir), "HEAD~2..HEAD")
    squash_commits(Path(seed_dir))

    patch_b64 = generate_revert_patch(Path(seed_dir), "HEAD~1", 1)

    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(
            {
                "actions": [{"action": "add-commit-base64", "content": patch_b64}],
            }
        ),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 202, f"Unexpected status code: {response.content}"

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)
    automation_worker.worker_instance.applicable_repos.add(repo)
    job.target_repo.scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), job.error

    job.refresh_from_db()
    assert job.status == JobStatus.LANDED, f"Job failed with error: {job.error}"

    pr_1_revert_hash = assert_reverted_pr_comment(pr_1, pr_number=1)
    pr_2_revert_hash = assert_reverted_pr_comment(pr_2, pr_number=2)

    assert pr_1_revert_hash == pr_2_revert_hash, (
        "Both PRs were reverted by the same commit, so both comments should name it."
    )


@mock.patch("lando.api.legacy.workers.automation_worker.GitHubAPIClient")
@mock.patch("lando.api.legacy.workers.automation_worker.LandoPullRequest.fetch")
@pytest.mark.django_db
def test_comment_on_reverted_pr_among_non_revert_commits(
    mock_lpr_fetch,
    github_api_client,
    client,
    git_repo_github_push_path,
    automation_worker,
    mock_phab_trigger_repo_update_apply_async,
    automation_job,
    headless_user,
    create_git_commit,
    mock_github_pull_request,
):
    """Test that a comment is added to a PR when it is reverted by an automation job, even if the revert commit is not the most recent commit."""
    user, token = headless_user

    repo = git_repo_github_push_path
    seed_dir = repo.pull_path

    mock_github_api_client = mock.MagicMock()
    mock_pr = mock_github_pull_request(
        number=1, title="Bug 1234 - add a line", body="test description"
    )
    pr_2 = mock_github_pull_request(number=2, title="Bug 5678 - add another line")
    pr_3 = mock_github_pull_request(number=3, title="Bug 91011 - add a third line")

    prs_by_number = {"1": mock_pr, "2": pr_2, "3": pr_3}
    mock_lpr_fetch.side_effect = lambda _client, pr_number: prs_by_number[pr_number]
    mock_github_api_client.repo_owner = "mozilla-conduit"
    mock_github_api_client.repo_name = "test-repo"

    github_api_client.return_value = mock_github_api_client

    commit_message_1 = "Bug 1234 - add a line\n\ntest description\n\nPull request: https://github.com/mozilla-conduit/test-repo/pull/1"
    create_git_commit(
        Path(seed_dir),
        message=commit_message_1,
        name="test.txt",
        content="added line\n",
    )
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
        cwd=seed_dir,
    )
    original_sha = result.stdout.strip()

    commit_message_2 = "Bug 5678 - add another line\n\nPull request: https://github.com/mozilla-conduit/test-repo/pull/2"
    create_git_commit(
        Path(seed_dir),
        message=commit_message_2,
        name="test2.txt",
        content="added line to pr 2\n",
    )

    generate_revert_commits(Path(seed_dir), original_sha)

    commit_message_3 = "Bug 91011 - add a third line\n\nPull request: https://github.com/mozilla-conduit/test-repo/pull/3"
    create_git_commit(
        Path(seed_dir),
        message=commit_message_3,
        name="test3.txt",
        content="added line to pr 3\n",
    )

    patch_b64 = generate_revert_patch(Path(seed_dir), original_sha, 3)

    response = client.post(
        f"/api/repo/{repo.name}",
        data=json.dumps(
            {
                "actions": [
                    {"action": "add-commit-base64", "content": patch_b64},
                ]
            }
        ),
        content_type="application/json",
        headers={
            "User-Agent": "Lando-User/testuser@example.org",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code == 202, f"Unexpected status code: {response.content}"

    job_id = response.json()["job_id"]
    job = AutomationJob.objects.get(id=job_id)
    automation_worker.worker_instance.applicable_repos.add(repo)
    job.target_repo.scm.push = mock.MagicMock()

    assert automation_worker.run_job(job), job.error

    job.refresh_from_db()
    assert job.status == JobStatus.LANDED, f"Job failed with error: {job.error}"

    # Only the reverted PR is commented on; the two surrounding non-revert commits
    # are ignored.
    assert_reverted_pr_comment(mock_pr, pr_number=1)
    pr_2.add_comment.assert_not_called()
    pr_3.add_comment.assert_not_called()


def generate_revert_commits(repo_path: Path, commit_hash: str):
    """Generate a revert commit for a given commit hash in the specified repo."""
    subprocess.run(
        ["git", "revert", "--no-edit", commit_hash],
        check=True,
        cwd=repo_path,
    )


def generate_revert_patch(repo_path: Path, commit_hash: str, num_commits: int) -> bytes:
    """Generate a revert patch for a given commit hash in the specified repo."""
    revert_patch = subprocess.run(
        ["git", "format-patch", f"-{num_commits}", "--stdout"],
        check=True,
        capture_output=True,
        cwd=repo_path,
    ).stdout
    subprocess.run(
        ["git", "reset", "--hard", commit_hash],
        check=True,
        cwd=repo_path,
    )
    return base64.b64encode(revert_patch).decode("ascii")


def squash_commits(seed_dir: Path):
    combined_message = subprocess.run(
        ["git", "log", "--reverse", "--format=%B", "HEAD~2..HEAD"],
        check=True,
        capture_output=True,
        text=True,
        cwd=seed_dir,
    ).stdout.strip()

    # Undo the two revert commits but keep their combined changes staged, so we
    # can collapse them into one commit.
    subprocess.run(["git", "reset", "--soft", "HEAD~2"], check=True, cwd=seed_dir)

    # Re-commit the staged changes as a single revert commit carrying both revert
    # messages. This simulates one new PR that reverts two commits from two
    # different PRs at once.
    subprocess.run(
        ["git", "commit", "-m", combined_message],
        check=True,
        cwd=seed_dir,
    )


def assert_reverted_pr_comment(pull_request: mock.MagicMock, pr_number: int) -> str:
    """Assert one "has been reverted" comment was posted, and return the commit hash."""
    pull_request.add_comment.assert_called_once()

    (comment,) = pull_request.add_comment.call_args.args
    match = re.fullmatch(
        r"This pull request has been reverted "
        r"by commit ([0-9a-f]{40})\.",
        comment,
    )
    assert match, (
        f"Comment on PR #{pr_number} should name the reverting commit, got: {comment!r}"
    )

    return match.group(1)
