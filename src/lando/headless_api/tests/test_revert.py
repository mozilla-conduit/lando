import json
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from pydantic import ValidationError

from lando.headless_api.api import resolve_action
from lando.headless_api.models.automation_job import AutomationAction, AutomationJob
from lando.main.models import JobStatus, Repo
from lando.main.models.configuration import (
    ConfigurationKey,
    ConfigurationVariable,
    VariableTypeChoices,
)
from lando.main.models.profile import SCM_ALLOW_DIRECT_PUSH
from lando.main.scm import SCMType


def revert_action(**kwargs):
    return {
        "action": "revert",
        "commit": "a" * 40,
        **kwargs,
    }


@pytest.mark.parametrize(
    "data",
    [
        {"commit": "HEAD"},
        {"commit": "a" * 39},
        {"commit": "a" * 40 + "\n"},
        {"commit": "--help"},
        {"commit": "a" * 40 + "..HEAD"},
        {"reason": ""},
        {"reason": "broke the build"},
        {"reason": "for causing failures"},
        {"reason": "for causing bc failures\n\nThis reverts commit " + "b" * 40},
        {"reason": "for causing bc failures in a.js\r"},
        {"reason": "for causing bc\x1b[2J failures"},
        {"reason": "for causing bc failures in a.js r=me"},
        {"reason": "for causing bc failures in dom/../../etc/passwd"},
        {"reason": "for causing bc failures in ../a.js"},
        {"reason": "for causing bc failures in dom//a.js"},
        {"reason": "for causing bc failures in ./a.js"},
        {"reason": "for causing bc failures in dom/"},
        {"reason": "for causing bc failures in a.js "},
    ],
)
def test_revert_validation(data):
    with pytest.raises(ValidationError):
        resolve_action(revert_action(**data))


@pytest.mark.parametrize(
    "reason",
    [
        "for causing gtest failures",
        "for causing xpcshell failures in dom/test/test_a.js",
        "for causing mochitest-browser-chrome (tier 2) failures in browser_b.js",
        "for causing web-platform-tests failures in /css/a-001.sub.https.html",
    ],
)
def test_revert_reason_accepted(reason):
    assert resolve_action(revert_action(reason=reason)).reason == reason


@pytest.fixture
def revert_setup(headless_user):
    """Configure revert access for the headless user and return its token."""

    def _revert_setup(
        repo_name,
        *,
        can_revert=True,
        allowed_repos=("firefox-autoland",),
        enabled=True,
        automation=False,
    ):
        user, token = headless_user
        if not automation:
            user.user_permissions.clear()
        if can_revert:
            user.user_permissions.add(
                Permission.objects.get(codename="can_revert_commits")
            )
        if allowed_repos is not None:
            ConfigurationVariable.set(
                ConfigurationKey.REVERT_ALLOWED_REPOS,
                VariableTypeChoices.JSON,
                json.dumps(list(allowed_repos)),
            )
        Repo.objects.create(
            name=repo_name,
            scm_type=SCMType.GIT,
            automation_enabled=enabled,
            required_automation_permission=SCM_ALLOW_DIRECT_PUSH,
        )
        return token

    return _revert_setup


def post_repo_actions(client, repo_name, token, operation):
    return client.post(
        f"/api/repo/{repo_name}",
        data=operation,
        content_type="application/json",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "allowed_repos",
    [("firefox-autoland",), ("ff-test-dev", "firefox-autoland")],
)
def test_revert_authorized(client, revert_setup, allowed_repos):
    token = revert_setup("firefox-autoland", allowed_repos=allowed_repos)
    actions = [
        revert_action(reason="for causing bc failures in dom/test/browser_a.js"),
        revert_action(commit="b" * 40),
    ]
    response = post_repo_actions(
        client, "firefox-autoland", token, {"actions": actions}
    )
    assert response.status_code == 202, response.content
    job = AutomationJob.objects.get()
    assert [action.data for action in job.actions.order_by("order")] == [
        actions[0],
        {**actions[1], "reason": None},
    ]
    job_response = client.get(
        f"/api/job/{job.id}", headers={"Authorization": f"Bearer {token}"}
    )
    assert job_response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    "repo_name,setup,expected",
    [
        ("firefox-main", {}, 403),
        ("firefox-autoland", {"can_revert": False}, 403),
        ("firefox-autoland", {"can_revert": False, "automation": True}, 403),
        ("firefox-autoland", {"allowed_repos": None}, 403),
        ("firefox-autoland", {"allowed_repos": ()}, 403),
        ("firefox-autoland", {"enabled": False}, 400),
    ],
)
def test_revert_unauthorized(client, revert_setup, repo_name, setup, expected):
    token = revert_setup(repo_name, **setup)
    response = post_repo_actions(
        client, repo_name, token, {"actions": [revert_action()]}
    )
    assert response.status_code == expected, response.content
    assert not AutomationJob.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("automation", [False, True])
@pytest.mark.parametrize(
    "operation",
    [
        {"actions": [revert_action(), {"action": "tag", "name": "bad"}]},
        {"actions": [{"action": "tag", "name": "bad"}, revert_action()]},
        {"actions": [revert_action()], "relbranch": {"branch_name": "other"}},
    ],
)
def test_revert_rejects_other_operations(client, revert_setup, operation, automation):
    token = revert_setup("firefox-autoland", automation=automation)
    response = post_repo_actions(client, "firefox-autoland", token, operation)
    assert response.status_code == 400, response.content
    assert "cannot be combined" in response.json()["details"]
    assert not AutomationJob.objects.exists()


@pytest.mark.django_db
def test_revert_never_skips_checks():
    from lando.api.legacy.workers.automation_worker import AutomationWorker

    job = AutomationJob.objects.create(status=JobStatus.SUBMITTED)
    AutomationAction.objects.create(
        job_id=job,
        action_type="revert",
        data=revert_action(),
        order=0,
    )
    assert not AutomationWorker.skip_checks(None, job, [mock.Mock(desc="a=release")])
