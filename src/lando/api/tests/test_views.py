import hashlib
import hmac
import itertools
import json
from typing import Callable
from unittest import mock
from unittest.mock import PropertyMock

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.utils.html import escape

from lando.conftest import FAILING_CHECK_TYPES
from lando.main.models import JobStatus, Repo, SCMType
from lando.main.models.landing_job import LandingJob, add_revisions_to_job
from lando.main.models.revision import Revision
from lando.utils.github_checks import PullRequestUserSCMLevelBlocker
from lando.utils.github_helpers import LandoPullRequest


@pytest.fixture
def csrf_client(user, user_plaintext_password):
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.login(username=user.username, password=user_plaintext_password)
    return csrf_client


@pytest.mark.django_db(transaction=True)
def test__views__git2hgCommitMapView(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    for commit_map in commit_maps:
        response = client.get(f"/api/git2hg/git_repo/{commit_map.git_hash}")
        assert response.status_code == 200
        assert response.json() == commit_map.serialize()


@pytest.mark.django_db(transaction=True)
def test__views__hg2gitCommitMapView(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    for commit_map in commit_maps:
        response = client.get(f"/api/hg2git/git_repo/{commit_map.hg_hash}")
        assert response.status_code == 200
        assert response.json() == commit_map.serialize()


@pytest.mark.django_db(transaction=True)
def test__views__hg2gitCommitMapView_unknown_commit(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    response = client.get(f"/api/hg2git/git_repo/{'1' * 40}")
    assert response.status_code == 404
    assert response.json().get("error") == "No commits found"
    assert mock_catch_up.call_count == 1
    assert mock_catch_up.call_args[0] == ("git_repo",)


@pytest.mark.django_db(transaction=True)
def test__views__git2hgCommitMapView_unknown_commit(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    response = client.get(f"/api/git2hg/git_repo/{'1' * 40}")
    assert response.status_code == 404
    assert response.json().get("error") == "No commits found"
    assert mock_catch_up.call_count == 1
    assert mock_catch_up.call_args[0] == ("git_repo",)


@pytest.mark.django_db(transaction=True)
def test__views__git2hgCommitMapView_multiple_commits(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    response = client.get("/api/git2hg/git_repo/aaaaaaa")
    assert response.status_code == 400
    assert response.json().get("error") == "Multiple commits found"


@pytest.mark.django_db(transaction=True)
def test__views__git2hgCommitMapView_short_hash(commit_maps, client, monkeypatch):
    mock_catch_up = mock.MagicMock()
    monkeypatch.setattr("lando.api.views.CommitMap.catch_up", mock_catch_up)
    commit_map = commit_maps[2]
    response = client.get("/api/git2hg/git_repo/ccccccc")
    assert response.status_code == 200
    assert response.json() == commit_map.serialize()


@pytest.mark.django_db(transaction=True)
def test__views__phabricator_auth_backend(
    phabdouble, client, user, user_phab_api_key, user_linked_to_phab, monkeypatch
):
    """Test that the Phabricator authentication backend behaves as expected."""
    response = client.get("/__version__")
    assert response.wsgi_request.user.is_anonymous

    # NOTE: due to limitations in phabdouble, the value of the token
    # is irrelevant here. This should be fixed in bug 2019413.
    headers = {"X-Phabricator-API-Key": user_phab_api_key}
    response = client.get("/__version__", headers=headers)
    assert response.wsgi_request.user.is_authenticated


@pytest.mark.django_db(transaction=True)
def test__views__phabricator_auth_backend_unknown_phid(
    phabdouble, client, user, user_phab_api_key, monkeypatch
):
    """A valid token with no matching PHID or email should not authenticate."""
    # The phabdouble user has an email that does not match any local Django user,
    # so neither the PHID lookup nor the email fallback will find a profile.
    phabdouble.user(username="unknown_phab_user", email="unknown@example.com")

    headers = {"X-Phabricator-API-Key": user_phab_api_key}
    response = client.get("/__version__", headers=headers)
    assert not response.wsgi_request.user.is_authenticated, (
        "A valid Phabricator token whose PHID and email do not match any local "
        "profile should not result in an authenticated request."
    )


@pytest.mark.django_db(transaction=True)
def test__views__phabricator_auth_backend_email_fallback(
    phabdouble, client, user, user_phab_api_key, monkeypatch
):
    """A valid token with no stored PHID should fall back to email and back-populate."""
    # The phabdouble user's email matches the local user, but the profile has no
    # `phabricator_phid` set. The backend should fall back to email lookup, authenticate
    # successfully, and store the PHID on the profile for future lookups.
    phab_user = phabdouble.user(username="phab_user", email=user.email)
    assert not user.profile.phabricator_phid, (
        "Profile should not have a PHID set before the email fallback test."
    )

    headers = {"X-Phabricator-API-Key": user_phab_api_key}
    response = client.get("/__version__", headers=headers)
    assert response.wsgi_request.user.is_authenticated, (
        "Email fallback should authenticate the user when the PHID is not yet stored."
    )

    user.profile.refresh_from_db()
    assert user.profile.phabricator_phid == phab_user["phid"], (
        "The backend should back-populate the PHID on the profile after email fallback."
    )


@pytest.mark.xfail
@pytest.mark.django_db(transaction=True)
def test__views__phabricator_auth_backend_invalid_token(
    phabdouble, client, user, user_phab_api_key, user_linked_to_phab, monkeypatch
):
    """Test that the Phabricator authentication backend behaves as expected."""
    # NOTE: Currently, PhabricatorDouble does not have any awareness of the
    # Phabricator API token being used to authorize the client. Therefore,
    # any token passed here will result in a passing test, whether it is valid
    # or not. This should be fixed (see bug 2019413.)

    headers = {"X-Phabricator-API-Key": "INVALID_TOKEN"}
    response = client.get("/__version__", headers=headers)
    assert not response.wsgi_request.user.is_authenticated


@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db(transaction=True)
def test__views__pull_request_api_view__private_repo(
    mock_lpr_fetch, github_api_client, client
):

    mock_github_api_client = mock.MagicMock()
    mock_pr = mock.MagicMock()

    mock_lpr_fetch.return_value = mock_pr
    mock_pr.client = mock_github_api_client
    github_api_client.return_value = mock_github_api_client

    repo = Repo.objects.create(
        name="git-repo-private",
        url="git.example.org/mozilla-conduit/test-repo-private",
        scm_type=SCMType.GIT,
    )

    mock_github_api_client.repo_is_private = True
    response = client.get(f"/api/pulls/{repo.name}/100/landing_jobs")
    assert response.status_code == 404

    mock_github_api_client.repo_is_private = False
    response = client.get(f"/api/pulls/{repo.name}/100/landing_jobs")
    assert response.status_code == 200


@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "payload, expected_status, expected_response",
    [
        (
            {
                "title": "Valid New Title",
                "body": "Valid New Body",
            },
            204,
            b"",
        ),
        (
            {
                "title": "",
                "body": "Valid New Body",
            },
            400,
            {
                "title": ["This field is required."],
            },
        ),
        (
            {
                "title": "a" * 300,
                "body": "Valid New Body",
            },
            400,
            {
                "title": ["Ensure this value has at most 256 characters (it has 300)."],
            },
        ),
    ],
)
def test__views__pull_request_content_api_view(
    mock_lpr_fetch,
    github_api_client,
    repo_mc,
    authenticated_client,
    repo_mc_github_api_client,
    payload,
    expected_status,
    expected_response,
):
    """Test PullRequestContentAPIView validation and success responses."""
    repo = repo_mc(SCMType.GIT, name="git-repo")
    github_api_client.return_value = repo_mc_github_api_client

    mock_pull_request = mock.MagicMock()

    mock_lpr_fetch.return_value = mock_pull_request
    repo_mc_github_api_client.update_pull_request_content.return_value = payload

    result = authenticated_client.put(
        f"/api/pulls/{repo.name}/100",
        data=payload,
        content_type="application/json",
    )

    assert result.status_code == expected_status

    if expected_status == 204:
        assert result.content == expected_response
    else:
        response_json = result.json()
        for key, value in expected_response.items():
            assert response_json.get(key) == value


@mock.patch("lando.api.views.GitHubAPIClient")
@pytest.mark.django_db(transaction=True)
def test__views__pull_request_content_api_view__unauthenticated(
    github_api_client,
    repo_mc,
    client,
    repo_mc_github_api_client,
    create_mock_pull_request,
):
    """An anonymous PUT should be rejected by the auth decorator."""
    repo = repo_mc(SCMType.GIT, name="git-repo")
    github_api_client.return_value = repo_mc_github_api_client
    mock_pr = create_mock_pull_request(repo_mc_github_api_client)

    result = client.put(
        f"/api/pulls/{repo.name}/{mock_pr.number}",
        data={"title": "Valid New Title", "body": "Valid New Body"},
        content_type="application/json",
    )

    # return 403 instead of 401 due to bug with django auth decorator. See: https://github.com/django/django/blob/main/django/core/handlers/exception.py#L75C51-L75C54
    assert result.status_code == 403
    assert b"403 Forbidden" in result.content


@mock.patch("lando.api.views.GitHubAPIClient")
@pytest.mark.django_db(transaction=True)
def test__views__pull_request_content_api_view__missing_csrf_token(
    github_api_client, repo_mc, csrf_client, repo_mc_github_api_client
):
    """An authenticated PUT without a CSRF token should be rejected."""
    repo = repo_mc(SCMType.GIT, name="git-repo")
    github_api_client.return_value = repo_mc_github_api_client

    result = csrf_client.put(
        f"/api/pulls/{repo.name}/100",
        data={"title": "Valid New Title", "body": "Valid New Body"},
        content_type="application/json",
    )
    assert result.status_code == 403
    assert b"403 Forbidden" in result.content


@pytest.mark.parametrize(
    "body, expected_body",
    (
        ("this is some commit body", "this is some commit body"),
        # Extra whitespace before and after the commit message gets stripped.
        (
            "\nsomething with more characters\n\n < > <strong>test</strong> <script>\n",
            "something with more characters\n\n < > <strong>test</strong> <script>",
        ),
    ),
)
class TestViewsPullRequestUpdateWebHook:
    hmac_secret = "test secret"

    @pytest.fixture
    def hmac_headers(self):
        def calculate_signature(body=None):
            if isinstance(body, dict):
                body = json.dumps(body)
            _hmac = hmac.new(
                self.hmac_secret.encode("utf-8"),
                msg=body.encode("utf-8") or b"--BoUnDaRyStRiNg--\r\n",
                digestmod=hashlib.sha256,
            )
            return f"sha256={_hmac.hexdigest()}"

        def _headers(signature="", body=None):
            return {
                "X-Hub-Signature-256": signature or calculate_signature(body),
                "content-type": "application/json",
            }

        return _headers

    @pytest.fixture
    def webhook_gh_client(self):
        def wrapper(github_api_client):
            mock_github_api_client = mock.MagicMock()
            mock_github_api_client.repo_is_private = False
            github_api_client.return_value = mock_github_api_client

            repo = Repo.objects.create(
                name="git-repo",
                default_branch="test_branch",
                url="https://example.org/test-org/test-repo.git",
                scm_type=SCMType.GIT,
                pr_enabled=True,
            )
            repo.set_gh_hmac_secret(self.hmac_secret)
            return mock_github_api_client

        return wrapper

    @pytest.fixture
    def webhook_content(self, pull_request_data, update_dict):
        def _webhook_content(is_bot=False, overrides=None):
            data = {
                "sender": {"type": "User" if not is_bot else "Bot"},
                "pull_request": pull_request_data(
                    **{
                        "number": 1,
                        "base": {
                            "ref": "test_branch",
                            "repo": {
                                "clone_url": "https://example.org/test-org/test-repo.git"
                            },
                        },
                    }
                ),
            }

            if overrides:
                update_dict(data, overrides)

            return data

        return _webhook_content

    @mock.patch("lando.api.views.generate_warnings_and_blockers")
    @mock.patch("lando.api.views.GitHubAPIClient")
    @pytest.mark.django_db(transaction=True)
    def test__views__pull_request_update_webhook_no_hmac_header(
        self,
        github_api_client,
        generate_warnings_and_blockers,
        body,
        client,
        expected_body,
        webhook_gh_client,
        webhook_content,
        hmac_headers,
    ):
        """Test that the webhook fails when called without correct headers."""
        content = webhook_content(overrides={"pull_request": {"body": body}})
        mock_github_api_client = webhook_gh_client(github_api_client)

        generate_warnings_and_blockers.return_value = {
            "warnings": ["a warning"],
            "blockers": ["a blocker"],
        }

        response = client.post(
            "/api/pulls/webhook",
            content,
            content_type="application/json",
            headers={},
        )

        assert mock_github_api_client.update_pull_request_body.call_count == 0
        assert response.status_code == 403

    @mock.patch("lando.api.views.generate_warnings_and_blockers")
    @mock.patch("lando.api.views.GitHubAPIClient")
    @pytest.mark.django_db(transaction=True)
    def test__views__pull_request_update_webhook_warnings_and_blockers(
        self,
        github_api_client,
        generate_warnings_and_blockers,
        body,
        expected_body,
        client,
        webhook_gh_client,
        hmac_headers,
        webhook_content,
    ):
        """Test that the webhook is calling the GitHub API with the correct parameters."""
        content = webhook_content(overrides={"pull_request": {"body": body}})
        mock_github_api_client = webhook_gh_client(github_api_client)

        generate_warnings_and_blockers.return_value = {
            "warnings": ["a warning", "another warning"],
            "blockers": ["a blocker", "another blocker", "and a third one"],
        }
        response = client.post(
            "/api/pulls/webhook",
            content,
            content_type="application/json",
            headers=hmac_headers(body=content),
        )

        assert mock_github_api_client.update_pull_request_content.call_count == 1
        pr_number, called_body = (
            mock_github_api_client.update_pull_request_content.call_args[0]
        )
        assert pr_number == 1
        assert called_body == "\n".join(
            [
                expected_body,
                "<!--/ -+-+- DO NOT MODIFY THIS LINE - ENTER COMMIT MESSAGE ABOVE -+-+- /-->",
                "",
                "---",
                "",
                "Lando: [link](https://lando.test/pulls/git-repo/1/)",
                "Bugzilla: [bug 1111111](http://bmo.test/show_bug.cgi?id=1111111), [bug 2222222](http://bmo.test/show_bug.cgi?id=2222222)",
                "",
                ":warning: This pull request has 2 warnings.",
                ":no_entry_sign: This pull request has 3 blockers.",
            ]
        )

        assert response.status_code == 200
        assert response.json() == {"status": "success"}

    @mock.patch("lando.api.views.generate_warnings_and_blockers")
    @mock.patch("lando.api.views.GitHubAPIClient")
    @pytest.mark.django_db(transaction=True)
    def test__views__pull_request_update_webhook_blockers_only(
        self,
        github_api_client,
        generate_warnings_and_blockers,
        body,
        expected_body,
        client,
        webhook_gh_client,
        hmac_headers,
        webhook_content,
    ):
        content = webhook_content(overrides={"pull_request": {"body": body}})
        mock_github_api_client = webhook_gh_client(github_api_client)
        generate_warnings_and_blockers.return_value = {
            "warnings": [],
            "blockers": ["a blocker"],
        }

        client.post(
            "/api/pulls/webhook",
            content,
            content_type="application/json",
            headers=hmac_headers(body=content),
        )
        assert mock_github_api_client.update_pull_request_content.call_count == 1
        pr_number, called_body = (
            mock_github_api_client.update_pull_request_content.call_args[0]
        )

        assert called_body == "\n".join(
            [
                expected_body,
                "<!--/ -+-+- DO NOT MODIFY THIS LINE - ENTER COMMIT MESSAGE ABOVE -+-+- /-->",
                "",
                "---",
                "",
                "Lando: [link](https://lando.test/pulls/git-repo/1/)",
                "Bugzilla: [bug 1111111](http://bmo.test/show_bug.cgi?id=1111111), [bug 2222222](http://bmo.test/show_bug.cgi?id=2222222)",
                "",
                ":no_entry_sign: This pull request has 1 blocker.",
            ]
        )

    @mock.patch("lando.api.views.generate_warnings_and_blockers")
    @mock.patch("lando.api.views.GitHubAPIClient")
    @pytest.mark.django_db(transaction=True)
    def test__views__pull_request_update_webhook_no_warnings_or_blockers(
        self,
        github_api_client,
        generate_warnings_and_blockers,
        body,
        expected_body,
        client,
        webhook_gh_client,
        hmac_headers,
        webhook_content,
    ):
        content = webhook_content(overrides={"pull_request": {"body": body}})
        mock_github_api_client = webhook_gh_client(github_api_client)
        generate_warnings_and_blockers.return_value = {
            "warnings": [],
            "blockers": [],
        }

        client.post(
            "/api/pulls/webhook",
            content,
            content_type="application/json",
            headers=hmac_headers(body=content),
        )
        assert mock_github_api_client.update_pull_request_content.call_count == 1
        pr_number, called_body = (
            mock_github_api_client.update_pull_request_content.call_args[0]
        )

        assert called_body == "\n".join(
            [
                expected_body,
                "<!--/ -+-+- DO NOT MODIFY THIS LINE - ENTER COMMIT MESSAGE ABOVE -+-+- /-->",
                "",
                "---",
                "",
                "Lando: [link](https://lando.test/pulls/git-repo/1/)",
                "Bugzilla: [bug 1111111](http://bmo.test/show_bug.cgi?id=1111111), [bug 2222222](http://bmo.test/show_bug.cgi?id=2222222)",
                ":white_check_mark: All Lando checks passed",
            ]
        )

    @mock.patch("lando.api.views.GitHubAPIClient")
    @pytest.mark.django_db(transaction=True)
    def test__views__pull_request_update_webhook_bot(
        self,
        github_api_client,
        body,
        expected_body,
        client,
        webhook_gh_client,
        hmac_headers,
        webhook_content,
    ):
        content = webhook_content(
            overrides={"pull_request": {"body": body}}, is_bot=True
        )
        mock_github_api_client = webhook_gh_client(github_api_client)
        response = client.post(
            "/api/pulls/webhook",
            content,
            content_type="application/json",
            headers=hmac_headers(body=content),
        )
        assert response.status_code == 202
        assert mock_github_api_client.update_pull_request_body.call_count == 0


@pytest.mark.parametrize("authenticated", (True, False))
@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db(transaction=True)
def test__views_landing_job_pull_request_view__post_anonymous_no_perm(
    mock_lpr_fetch: mock.Mock,
    github_api_client: mock.Mock,
    repo_mc: Callable,
    repo_mc_github_api_client: mock.Mock,
    create_mock_pull_request: Callable,
    default_pr_commit_sha: str,
    authenticated_client: Client,
    direct_push_permission: Permission,
    authenticated: bool,
):
    repo: Repo = repo_mc(SCMType.GIT)
    # Ensure an authenticated client without the right permissions is not allowed to
    # proceed.
    repo.required_permission = f"main.{direct_push_permission.codename}"
    repo.save()

    github_api_client.return_value = repo_mc_github_api_client

    mock_pr = create_mock_pull_request(repo_mc_github_api_client)
    mock_lpr_fetch.return_value = mock_pr

    if not authenticated:
        authenticated_client.logout()

    response = authenticated_client.post(
        f"/api/pulls/{repo.name}/{mock_pr.number}/landing_jobs",
        data={
            "head_sha": default_pr_commit_sha,
            "base_sha": "bbb123",
            "pull_number": 1,
            "old_warnings": [],
        },
        content_type="application/json",
    )

    if not authenticated:
        assert response.status_code == 403
    else:
        assert response.status_code == 400
        response_data = response.json()
        assert PullRequestUserSCMLevelBlocker.description() in response_data["errors"]


@mock.patch("lando.api.views.generate_warnings_and_blockers")
@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "warnings_1, warnings_2, expected_status, expected_response",
    [
        ([], [], 201, b""),
        (["warning-1", "warning-2"], ["warning-1", "warning-2"], 201, b""),
        (
            [],
            ["warning-1", "warning-2"],
            400,
            [
                "The warnings present when the request was constructed have changed. Please acknowledge the new warnings and try again."
            ],
        ),
        (
            ["warning-1", "warning-2"],
            [],
            400,
            [
                "The warnings present when the request was constructed have changed. Please acknowledge the new warnings and try again."
            ],
        ),
        (
            ["warning-1", "warning-2"],
            ["warning-3", "warning-4"],
            400,
            [
                "The warnings present when the request was constructed have changed. Please acknowledge the new warnings and try again."
            ],
        ),
    ],
)
def test__views_landing_job_pull_request_view__warnings(
    mock_lpr_fetch: mock.Mock,
    github_api_client: mock.Mock,
    mock_warnings_and_blockers: mock.Mock,
    repo_mc: Callable,
    repo_mc_github_api_client: mock.Mock,
    create_mock_pull_request: Callable,
    default_pr_commit_sha: str,
    authenticated_client: Client,
    warnings_1: list[str],
    warnings_2: list[str],
    expected_status: int,
    expected_response: str,
):
    repo = repo_mc(SCMType.GIT)
    github_api_client.return_value = repo_mc_github_api_client

    mock_pr = create_mock_pull_request(repo_mc_github_api_client)
    mock_lpr_fetch.return_value = mock_pr

    mock_warnings_and_blockers.return_value = {
        "warnings": warnings_1,
        "blockers": [],
    }

    old_warnings = authenticated_client.get(
        f"/api/pulls/{repo.name}/{mock_pr.number}/checks",
        content_type="application/json",
    ).json()["warnings"]

    mock_warnings_and_blockers.return_value = {
        "warnings": warnings_2,
        "blockers": [],
    }

    response = authenticated_client.post(
        f"/api/pulls/{repo.name}/{mock_pr.number}/landing_jobs",
        data={
            "head_sha": default_pr_commit_sha,
            "base_sha": "bbb123",
            "pull_number": 1,
            "old_warnings": old_warnings,
        },
        content_type="application/json",
    )

    assert response.status_code == expected_status
    if expected_status == 400:
        new_warnings = response.json()["new_warnings"]

        assert new_warnings == mock_warnings_and_blockers.return_value["warnings"]
        assert response.json()["errors"] == {"warnings": expected_response}


@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "job_status,expected_status",
    [
        (JobStatus.LANDED, "landed"),
        (JobStatus.SUBMITTED, "submitted"),
        (JobStatus.FAILED, "failed"),
        (JobStatus.ABORTED, "aborted"),
    ],
)
def test__views__landing_job_pull_request_view__status(
    mock_lpr_fetch: mock.Mock,
    github_api_client: mock.Mock,
    repo_mc: Callable,
    client: Client,
    repo_mc_github_api_client: mock.Mock,
    create_mock_pull_request: Callable,
    job_status: JobStatus,
    expected_status: str,
):
    """Every job status is reported for the pull request."""
    repo = repo_mc(SCMType.GIT)
    github_api_client.return_value = repo_mc_github_api_client

    mock_pr = create_mock_pull_request(repo_mc_github_api_client)
    mock_lpr_fetch.return_value = mock_pr

    job = LandingJob.objects.create(
        target_repo=repo, status=job_status, is_pull_request_job=True
    )
    add_revisions_to_job([Revision.objects.create(pull_number=mock_pr.number)], job)

    response = client.get(f"/api/pulls/{repo.name}/{mock_pr.number}/landing_jobs")

    assert response.json() == {"status": expected_status}, (
        f"A `{job_status}` job should be reported as `{expected_status}`."
    )


@mock.patch("lando.api.views.generate_warnings_and_blockers")
@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.fetch")
@pytest.mark.django_db()
def test__views_landing_job_pull_request_view__changed_head_sha(
    mock_lpr_fetch: mock.Mock,
    github_api_client: mock.Mock,
    mock_warnings_and_blockers,
    repo_mc: Callable,
    repo_mc_github_api_client: mock.Mock,
    create_mock_pull_request: Callable,
    authenticated_client: Client,
):
    repo = repo_mc(SCMType.GIT)
    github_api_client.return_value = repo_mc_github_api_client

    mock_pr = create_mock_pull_request(repo_mc_github_api_client, head_sha="newsha")
    mock_lpr_fetch.return_value = mock_pr

    mock_warnings_and_blockers.return_value = {
        "warnings": [],
        "blockers": [],
    }

    warnings = authenticated_client.get(
        f"/api/pulls/{repo.name}/{mock_pr.number}/checks",
        content_type="application/json",
    ).json()["warnings"]

    response = authenticated_client.post(
        f"/api/pulls/{repo.name}/{mock_pr.number}/landing_jobs",
        data={
            "head_sha": "oldsha",
            "base_sha": "bbb123",
            "pull_number": 1,
            "old_warnings": warnings,
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.json()["errors"] == [
        "The head of the Pull Request changed during submission. Please review and try again."
    ], "Error should mention the change in PR head."


@pytest.mark.parametrize(
    "failing_check_commit_type, authenticated",
    tuple(itertools.product(FAILING_CHECK_TYPES, (True, False))),
)
@mock.patch("lando.api.views.GitHubAPIClient")
@pytest.mark.django_db()
def test__views__landing_job_pull_request_view__checks__standard(
    github_api_client: mock.Mock,
    repo_mc: Callable,
    authenticated_client: Client,
    repo_mc_github_api_client: mock.Mock,
    failing_check_commit_type: str,
    get_failing_check_commit_reason: Callable,
    get_failing_check_diff: Callable,
    diff_to_git_patch: Callable,
    parse_user_email: Callable,
    create_mock_pull_request: Callable,
    authenticated: bool,
):
    repo = repo_mc(SCMType.GIT, hooks_to_disable=["PreventNSPRNSSCheck"])
    github_api_client.return_value = repo_mc_github_api_client

    disallowed_revision, reason = get_failing_check_commit_reason(
        failing_check_commit_type
    )

    if failing_check_commit_type == "rq":
        # r? should be allowed through checks.
        reason = None

    patch = diff_to_git_patch(
        get_failing_check_diff(failing_check_commit_type),
        commit_description=disallowed_revision["commitmsg"],
        author=disallowed_revision["author"],
    )

    mock_pr = create_mock_pull_request(
        repo_mc_github_api_client,
        author=parse_user_email(disallowed_revision["author"]),
        commit_message=disallowed_revision["commitmsg"],
        patch=patch,
    )

    if not authenticated:
        # While there is a check for the user's permission,
        # anonymous GET requests to the checks view should not trigger it.
        authenticated_client.logout()

    checks = authenticated_client.get(
        f"/api/pulls/{repo.name}/{mock_pr.number}/checks",
        content_type="application/json",
    ).json()

    blockers = checks["blockers"]
    if not reason:
        assert len(blockers) == 0, "Unexpected number of blockers found"
    else:
        assert len(blockers) == 1, "Unexpected number of blockers found"
        assert escape(reason) in blockers[0], "Expected blocker reason not found"


@pytest.mark.parametrize(
    "check_type, check, reason",
    (
        (
            "blocker",
            None,
            None,
        ),
        (
            "blocker",
            "author-name-missing",
            "Commit does not have proper author information.",
        ),
        (
            "blocker",
            "author-email-missing",
            "Commit does not have proper author information.",
        ),
        (
            "blocker",
            "label-data-classification",
            "Revision makes changes to data collection and should "
            + "have its data classification assessed before landing. ",
        ),
        (
            "blocker",
            "pr-closed",
            "Revision is closed.",
        ),
        (
            "blocker",
            "pr-conflicts",
            "This Pull Request has conflicts that must be resolved.",
        ),
        (
            "blocker",
            "pr-failing-checks",
            "This Pull Request has some failing checks: some-check.",
        ),
        (
            "blocker",
            "pr-is-draft",
            "The author has indicated they are planning changes to this revision.",
        ),
        (
            "blocker",
            "sec-bug-status-flag",
            "is missing status flags",
        ),
        (
            "blocker",
            "wrong-branch",
            "The base branch for this PR doesn't match this Tree.",
        ),
        (
            "warning",
            None,
            None,
        ),
        (
            "warning",
            "author-multiple",
            "Pull request has multiple authors.",
        ),
        (
            "warning",
            "has-previously-landed",
            "Has previously landed.",
        ),
        (
            "warning",
            "label-no-testing",
            "Pull request is missing a Testing Policy Project Tag.",
        ),
        ("warning", "review-not-accepted", "Is not Accepted."),
        (
            "warning",
            "review-blocking",
            "Has a review intended to block landing.",
        ),
        (
            "warning",
            "review-blocking-accepted",
            "Has a review intended to block landing.",
        ),
        (
            "warning",
            "review-blocking-empty-body",
            "Has a review intended to block landing.",
        ),
        (
            "warning",
            "review-missing",
            "Is missing reviews from requested reviewers. Individuals: ",
        ),
        (
            "warning",
            "review-missing-team",
            "Is missing reviews from requested reviewers. Teams: ",
        ),
        ("warning", "review-stale", "No reviewer has accepted the current diff."),
        (
            "warning",
            "sec-bug-status-flag-unverified",
            "Lando could not verify the status flags",
        ),
        (
            "warning",
            "unresolved-comment",
            "Pull request has unresolved comments.",
        ),
    ),
)
@mock.patch("lando.api.views.GitHubAPIClient")
@mock.patch("lando.api.views.LandoPullRequest.bug_ids", new_callable=PropertyMock)
@mock.patch("lando.api.views.LandoPullRequest.bugs_by_id", new_callable=PropertyMock)
@mock.patch("lando.utils.github_checks.get_jobs_for_pull")
@pytest.mark.django_db()
def test__views__landing_job_pull_request_view__checks__prs(
    mock_get_jobs_for_pull: mock.Mock,
    mock_pr_bugs_by_id: mock.Mock,
    mock_pr_bug_ids: mock.Mock,
    github_api_client: mock.Mock,
    repo_mc: Callable,
    authenticated_client: Client,
    repo_mc_github_api_client: mock.Mock,
    get_failing_check_commit_reason: Callable,
    get_failing_check_diff: Callable,
    default_pr_commit_sha: str,
    default_pr_date: str,
    diff_to_git_patch: Callable,
    parse_user_email: Callable,
    create_mock_pull_request_commit: Callable,
    create_mock_pull_request_review: Callable,
    create_mock_pull_request: Callable,
    check_type: str,
    check: str,
    reason: str,
):
    failing_check_commit_type = "valid"
    valid_revision, _ = get_failing_check_commit_reason(failing_check_commit_type)

    repo = repo_mc(SCMType.GIT, status_flag_prefix="cf_status_test")
    github_api_client.return_value = repo_mc_github_api_client

    patch = diff_to_git_patch(
        get_failing_check_diff(failing_check_commit_type),
        commit_description=valid_revision["commitmsg"],
        author=valid_revision["author"],
    )

    author = parse_user_email(valid_revision["author"])
    head_commit_sha = default_pr_commit_sha
    pr_date = default_pr_date

    pr_options = {
        "labels": [{"name": "testing-something"}],
        "reviews": [create_mock_pull_request_review()],
        "updated_at": pr_date,
    }

    if check is None:
        pass

    elif check == "author-multiple":
        pr_options["commits"] = [
            create_mock_pull_request_commit(
                sha="ccc123",
                author_name="other author",
                author_email="other@example.com",
            ),
            create_mock_pull_request_commit(),
        ]

    elif check == "author-name-missing":
        author = (None, author[1])

    elif check == "author-email-missing":
        author = (author[0], None)

    elif check == "has-previously-landed":
        job = mock.Mock()
        job.status = JobStatus.LANDED
        mock_get_jobs_for_pull.return_value = [job]

    elif check == "label-data-classification":
        pr_options["labels"] += [{"name": "needs-data-classification"}]

    elif check == "label-no-testing":
        pr_options["labels"] = []

    elif check == "pr-closed":
        pr_options["state"] = LandoPullRequest.State.CLOSED

    elif check == "pr-conflicts":
        pr_options["mergeable_state"] = LandoPullRequest.Mergeability.DIRTY

    elif check == "pr-failing-checks":
        pr_options["mergeable_state"] = LandoPullRequest.Mergeability.UNSTABLE
        pr_options["commit_checks"] = [
            {
                "name": "some-check",
                "conclusion": "failure",
            }
        ]

    elif check == "pr-is-draft":
        pr_options["is_draft"] = True

    elif check == "review-blocking":
        pr_options["reviews"][0]["state"] = LandoPullRequest.Review.CHANGES_REQUESTED

    elif check == "review-blocking-accepted":
        pr_options["reviews"].append(
            create_mock_pull_request_review(
                reviewer="other-reviewer",
                state=LandoPullRequest.Review.CHANGES_REQUESTED,
            )
        )

    elif check == "review-blocking-empty-body":
        pr_options["reviews"][0]["state"] = LandoPullRequest.Review.CHANGES_REQUESTED
        pr_options["reviews"][0]["body"] = ""

    elif check == "review-missing":
        pr_options["requested_reviewers"] = [
            {"html_url": "reviewer-alice-url", "id": "alice", "login": "alice"}
        ]

    elif check == "review-missing-team":
        pr_options["requested_teams"] = [
            {
                "description": "review-team description",
                "html_url": "review-team-url",
                "id": "review-team",
                "name": "review-team",
                "slug": "review-team",
            }
        ]

    elif check == "review-not-accepted":
        pr_options["reviews"] = []

    elif check == "review-stale":
        pr_options["reviews"][0]["commit_id"] = "bbb123"

    elif check == "sec-bug-status-flag":
        mock_pr_bugs_by_id.return_value = {
            1: {"keywords": ["sec-high"], "cf_status_test_1": "---"}
        }

    elif check == "sec-bug-status-flag-unverified":
        mock_pr_bug_ids.return_value = [1]
        mock_pr_bugs_by_id.return_value = None

    elif check == "unresolved-comment":
        pr_options["commits_comments"] = [
            {
                "body": "some unresolved comment",
                "is_resolved": False,
                "updated_at": pr_date,
                "url": "some-comment-url",
            }
        ]

    elif check == "wrong-branch":
        pr_options["base_ref"] = "wrong-branch"
    else:
        raise Exception(f"Unknown {check_type}: {check}")

    mock_pr = create_mock_pull_request(
        repo_mc_github_api_client,
        author=author,
        commit_message=valid_revision["commitmsg"],
        patch=patch,
        head_sha=head_commit_sha,
        **pr_options,
    )

    checks = authenticated_client.get(
        f"/api/pulls/{repo.name}/{mock_pr.number}/checks",
        content_type="application/json",
    ).json()

    found_checks = checks[check_type + "s"]
    if reason is None:
        assert len(found_checks) == 0, f"No {check_type}s were expected"
    else:
        assert len(found_checks) == 1, f"Unexpected number of {check_type} found"
        assert escape(reason) in found_checks[0], (
            f"Expected {check_type} reason not found"
        )

    other = "blockers" if check_type == "warning" else "warnings"
    assert len(checks[other]) == 0, f"No {other} were expected for {check_type} test"


class TestLandingBatchAPIView:
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__authentication(self, client):
        """Ensure an unauthenticated user is unable to access the endpoint."""
        response = client.post(
            "/api/batch",
            {},
            content_type="application/json",
        )
        assert response.status_code == 401

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__authorization(self, authenticated_client):
        """Ensure an unauthorized user is unable to access the endpoint."""
        response = authenticated_client.post(
            "/api/batch",
            {},
            content_type="application/json",
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "input_data,expected_error",
        [
            ({"dryrun": 0}, "This field is required."),
            ({"stacks": []}, "This field is required."),
            ({"stacks": 1}, "Stacks must be a list."),
            ({"stacks": [1, "a", 3]}, "Stacks must be a list of lists."),
            ({"stacks": [[]]}, "Stack must have at least one revision."),
            (
                {"stacks": [[1, 2], [4, 5, 6]]},
                "Stacks must consist of lists of strings.",
            ),
            (
                {"stacks": [["1", "2"], ["4", "5", "6"]]},
                "Revisions must be of the form D<integer>.",
            ),
        ],
    )
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__stacks_field_validation(
        self,
        input_data,
        expected_error,
        authenticated_client,
        authorize_user,
    ):
        """Test all validation pathways of input data."""
        authorize_user("add_landingbatch")
        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["stacks"] == [expected_error]

    @pytest.mark.parametrize("dryrun", (1, 0))
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__happy_path(
        self, dryrun, authenticated_client, authorize_user
    ):
        """Create two jobs, then submit them as a batch."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()
        job_2 = LandingJob.objects.create()

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=1),
                Revision.objects.create(revision_id=2),
            ],
            job_1,
        )

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=4),
                Revision.objects.create(revision_id=5),
                Revision.objects.create(revision_id=6),
            ],
            job_2,
        )

        input_data = {"stacks": [["D1", "D2"], ["D4", "D5", "D6"]], "dryrun": dryrun}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        if dryrun == 1:
            assert response.status_code == 200
            assert response.json() == {"result": "Would submit 2 jobs."}
        else:
            assert response.status_code == 200

            batch_id = response.json()["batch_id"]
            assert batch_id == 1

            job_1.refresh_from_db()
            job_2.refresh_from_db()

            assert job_1.status == JobStatus.SUBMITTED
            assert job_2.status == JobStatus.SUBMITTED
            assert job_1.priority == 1000
            assert job_2.priority == 999

    @pytest.mark.parametrize("dryrun", (1, 0))
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__missing_landing_job(
        self, dryrun, authenticated_client, authorize_user
    ):
        """Create one job, then try to submit two jobs as a batch."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=1),
                Revision.objects.create(revision_id=2),
            ],
            job_1,
        )

        input_data = {"stacks": [["D1", "D2"], ["D4", "D5", "D6"]], "dryrun": dryrun}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json() == {
            "__all__": [
                "Landing job for stack ['D4', 'D5', 'D6'] does not exist or has incorrect status."
            ]
        }

    @pytest.mark.parametrize("dryrun", (1, 0))
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__missing_revision(
        self, dryrun, authenticated_client, authorize_user
    ):
        """Try to submit a job with a revision mismatch."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=1),
            ],
            job_1,
        )

        input_data = {"stacks": [["D1", "D2"]], "dryrun": dryrun}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json() == {
            "__all__": [
                "Provided stack does not match job. Expected: ['D1', 'D2'] but got ['D1']."
            ]
        }

    @pytest.mark.parametrize("dryrun", (1, 0))
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__multiple_jobs(
        self, dryrun, authenticated_client, authorize_user
    ):
        """Try to submit an ambiguous job."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()
        job_2 = LandingJob.objects.create()

        revision = Revision.objects.create(revision_id=1)

        add_revisions_to_job(
            [revision],
            job_1,
        )

        add_revisions_to_job(
            [revision],
            job_2,
        )

        input_data = {"stacks": [["D1", "D2"]], "dryrun": dryrun}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json() == {"__all__": ["Multiple jobs found for ['D1', 'D2']"]}

    @pytest.mark.parametrize("dryrun", (1, 0))
    @pytest.mark.django_db()
    def test__LandingBatchAPIView__post__job_has_wrong_status(
        self, dryrun, authenticated_client, authorize_user
    ):
        """Try to submit a job that is not in the correct status."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create(status=JobStatus.SUBMITTED)

        revision = Revision.objects.create(revision_id=1)

        add_revisions_to_job(
            [revision],
            job_1,
        )

        input_data = {"stacks": [["D1", "D2"]], "dryrun": dryrun}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json() == {
            "__all__": [
                "Landing job for stack ['D1', 'D2'] does not exist or has incorrect status."
            ]
        }

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__get(self, authenticated_client, authorize_user):
        """Fetch batch data via the API after submitting some batch jobs."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()
        job_2 = LandingJob.objects.create()

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=1),
                Revision.objects.create(revision_id=2),
            ],
            job_1,
        )

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=4),
                Revision.objects.create(revision_id=5),
                Revision.objects.create(revision_id=6),
            ],
            job_2,
        )

        input_data = {"stacks": [["D1", "D2"], ["D4", "D5", "D6"]], "dryrun": 0}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        batch_id = response.json()["batch_id"]

        authorize_user("view_landingbatch")
        response = authenticated_client.get(
            f"/api/batch/{batch_id}",
        )

        assert response.status_code == 200
        assert response.json() == {
            "batch_id": batch_id,
            "landing_jobs": [
                {"id": job_1.id, "status": "SUBMITTED", "revision_ids": ["D1", "D2"]},
                {
                    "id": job_2.id,
                    "status": "SUBMITTED",
                    "revision_ids": ["D4", "D5", "D6"],
                },
            ],
        }

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__get_404(self, authenticated_client, authorize_user):
        """Fetch a non-existed batch ID."""
        authorize_user("view_landingbatch")
        response = authenticated_client.get(
            "/api/batch/1234",
        )
        assert response.status_code == 404

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__get_unauthenticated(self, client):
        """Fetch a batch without being authenticated."""
        response = client.get(
            "/api/batch/1234",
        )
        assert response.status_code == 401

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__get_unauthorized(self, authenticated_client):
        """Fetch a batch without proper authorization."""
        response = authenticated_client.get(
            "/api/batch/1234",
        )
        assert response.status_code == 403

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__delete__calls_unsubmit_jobs(
        self, authenticated_client, authorize_user, monkeypatch
    ):
        """Ensure that the delete endpoint calls batch.unsubmit_jobs."""
        authorize_user("add_landingbatch")
        job_1 = LandingJob.objects.create()

        add_revisions_to_job(
            [
                Revision.objects.create(revision_id=1),
                Revision.objects.create(revision_id=2),
            ],
            job_1,
        )

        input_data = {"stacks": [["D1", "D2"]], "check": 0}

        response = authenticated_client.post(
            "/api/batch",
            input_data,
            content_type="application/json",
        )

        batch_id = response.json()["batch_id"]

        mock_unsubmit_jobs = mock.MagicMock()
        monkeypatch.setattr(
            "lando.api.views.LandingBatch.unsubmit_jobs", mock_unsubmit_jobs
        )
        mock_unsubmit_jobs.return_value = [1, 2]

        authorize_user("delete_landingbatch")
        response = authenticated_client.delete(
            f"/api/batch/{batch_id}",
            content_type="application/json",
        )

        assert response.status_code == 200
        assert response.json() == {"unsubmitted_job_ids": [1, 2]}
        assert mock_unsubmit_jobs.call_count == 1

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__delete__invalid_batch(
        self, authenticated_client, authorize_user
    ):
        """Ensure that an invalid batch ID returns a 404."""
        authorize_user("delete_landingbatch")
        response = authenticated_client.delete(
            "/api/batch/12345",
            content_type="application/json",
        )

        assert response.status_code == 404

    @pytest.mark.django_db()
    def test__LandingBatchAPIView__delete__unauthorized(self, authenticated_client):
        """Ensure that an unauthorized request returns a 403."""
        response = authenticated_client.delete(
            "/api/batch/12345",
            content_type="application/json",
        )

        assert response.status_code == 403
