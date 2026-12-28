import re
from typing import Any, Callable
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import Client

from lando.api.tests.mocks import PhabricatorDouble
from lando.main.models import (
    JobStatus,
    Repo,
)
from lando.main.scm import SCMType
from lando.utils.phabricator import PhabricatorRevisionStatus


@pytest.fixture
def mock_phabricator_user_request() -> mock.Mock:
    mock_request = mock.Mock()
    mock_request.user = mock.Mock()
    mock_request.user.is_authenticated = True
    mock_request.user.profile = mock.Mock()
    mock_request.user.profile.phabricator_api_key = "api-mock-phabricator-key"

    return mock_request


@pytest.mark.django_db(transaction=True)
def test_RevisionView_get_no_phabricator_api_key(
    authenticated_client: Client,
    user: User,
    user_plaintext_password: str,
    mock_phabricator_user_request: mock.Mock,
    needs_data_classification_project: dict[str, Any],
    phabdouble: PhabricatorDouble,
    repo_mc: Callable,
    make_landing_job: Callable,
):
    """Revisions not returned by Phabricator for any reason should result in a 404.

    Simulate a request to Phabricator for a revision that the authenticated user
    (with or without a Phabricator key) is not allowed to see in Phabricator.
    """
    phab_repo = phabdouble.repo()
    repo = repo_mc(SCMType.GIT, name=phab_repo["name"])

    # Create a transplant pointing at a revision that doesn't exist,
    # and thus will not be returned by the PhabricatorDouble.
    make_landing_job(
        target_repo=repo,
        landing_path=[(1, 1)],
        status=JobStatus.SUBMITTED,
    )

    # Clear the user's phabricator key so the validity check on the optional
    # `phabricator_api_key` in the
    # `require_phabricator_api_key` decorator pass.
    user.profile.clear_phabricator_elements()

    response = authenticated_client.get("/D1/")

    assert response.status_code == 404, (
        "A stack for which Phabricator did not return data should result in a 404"
    )
    assert "The URL you requested (/D1/) could not be found." in response.text, (
        "A default not found message should be returned"
    )
    assert (
        "If you were trying to view a stack which includes a secure revision"
        in response.text
    ), (
        "A hint suggesting to set a phabricator_api_key for secure revisions access should be included"
    )


@pytest.mark.django_db(transaction=True)
def test_RevisionView_get_for_entire_stack(
    authenticated_client: Client,
    user: User,
    needs_data_classification_project: dict[str, Any],
    mocked_repo_config: mock.Mock,
    release_management_project,
    phabdouble: PhabricatorDouble,
    make_landing_job: Callable,
):
    phab_repo = phabdouble.repo()
    repo = Repo.objects.get(name=phab_repo["name"])

    d1a = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1a, repo=phab_repo)
    d1b = phabdouble.diff(revision=r1)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=phab_repo, depends_on=[r1])

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=phab_repo, depends_on=[r1])

    d_not_in_stack = phabdouble.diff()
    r_not_in_stack = phabdouble.revision(diff=d_not_in_stack, repo=phab_repo)

    t1 = make_landing_job(
        target_repo=repo,
        landing_path=[(r1["id"], d1a["id"])],
        status=JobStatus.FAILED,
    )
    t2 = make_landing_job(
        target_repo=repo,
        landing_path=[(r1["id"], d1b["id"])],
        status=JobStatus.LANDED,
    )
    t3 = make_landing_job(
        target_repo=repo,
        landing_path=[(r2["id"], d2["id"])],
        status=JobStatus.SUBMITTED,
    )
    t4 = make_landing_job(
        target_repo=repo,
        landing_path=[(r3["id"], d3["id"])],
        status=JobStatus.LANDED,
    )

    t_not_in_stack = make_landing_job(
        target_repo=repo,
        landing_path=[(r_not_in_stack["id"], d_not_in_stack["id"])],
        status=JobStatus.LANDED,
    )

    context_data = authenticated_client.get(f"/D{r2['id']}/").context_data

    jobs = context_data["landing_jobs"]

    assert len(jobs) == 4

    tmap = {i.id: i for i in jobs}
    assert t_not_in_stack.id not in tmap
    assert all(t.id in tmap for t in (t1, t2, t3, t4))


@pytest.mark.django_db(transaction=True)
def test_RevisionView_get_from_middle_revision(
    authenticated_client: Client,
    needs_data_classification_project: dict[str, Any],
    mocked_repo_config: mock.Mock,
    release_management_project,
    phabdouble: PhabricatorDouble,
    make_landing_job: Callable,
):
    phab_repo = phabdouble.repo()

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phab_repo)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=phab_repo, depends_on=[r1])

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=phab_repo, depends_on=[r1])

    t = make_landing_job(
        landing_path=[(r1["id"], d1["id"]), (r2["id"], d2["id"]), (r3["id"], d3["id"])],
        status=JobStatus.FAILED,
    )

    context_data = authenticated_client.get(f"/D{r2['id']}/").context_data

    jobs = context_data["landing_jobs"]

    assert len(jobs) == 1
    assert jobs[0].id == t.id


@pytest.mark.parametrize("stack_size,draw_graph", [(1, False), (2, True)])
@pytest.mark.django_db(transaction=True)
def test_RevisionView_graph_only_drawn_for_multiple_revisions(
    authenticated_client: Client,
    needs_data_classification_project: dict[str, Any],
    mocked_repo_config: mock.Mock,
    release_management_project,
    phabdouble: PhabricatorDouble,
    stack_size: int,
    draw_graph: bool,
):
    phab_repo = phabdouble.repo()

    revisions = []
    for _ in range(stack_size):
        revisions.append(
            phabdouble.revision(
                diff=phabdouble.diff(), repo=phab_repo, depends_on=revisions[-1:]
            )
        )

    context_data = authenticated_client.get(f"/D{revisions[0]['id']}/").context_data

    assert context_data["draw_graph"] is draw_graph, (
        "The stack graph should only be drawn when it connects revisions."
    )


@pytest.mark.parametrize(
    "status,closed",
    [
        (PhabricatorRevisionStatus.ACCEPTED, False),
        (PhabricatorRevisionStatus.PUBLISHED, True),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_RevisionView_stack_marks_current_revision(
    authenticated_client: Client,
    needs_data_classification_project: dict[str, Any],
    mocked_repo_config: mock.Mock,
    release_management_project,
    phabdouble: PhabricatorDouble,
    status: PhabricatorRevisionStatus,
    closed: bool,
):
    phab_repo = phabdouble.repo()

    revisions = []
    for _ in range(3):
        revisions.append(
            phabdouble.revision(
                diff=phabdouble.diff(),
                repo=phab_repo,
                depends_on=revisions[-1:],
                status=status,
            )
        )

    response = authenticated_client.get(f"/D{revisions[1]['id']}/")
    html = response.content.decode()

    radios = re.findall(r"<input[^>]*StackPage-revision-land-radio[^>]*>", html)
    markers = html.count("StackPage-revision-current-marker")

    if closed:
        assert not radios, "Closed revisions can't be landed, so get no radio."
        assert markers == 1, "Only the revision being viewed should be marked."
    else:
        assert len(radios) == len(revisions), "Landable revisions each get a radio."
        assert markers == 0, "A radio already marks the revision being viewed."
