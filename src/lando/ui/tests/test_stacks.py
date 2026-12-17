from unittest import mock

import pytest

from lando.main.models import Revision
from lando.ui.legacy.forms import TransplantRequestForm
from lando.ui.legacy.stacks import (
    Edge,
    draw_stack_graph,
    sort_stack_topological,
)


def test_sort_stack_topological_single_node():
    order = sort_stack_topological({"PHID-DREV-0"}, set())
    assert len(order) == 1
    assert order[0] == "PHID-DREV-0"


def test_sort_stack_topological_linear():
    revs = ["PHID-DREV-{}".format(i) for i in range(10)]
    nodes = set(revs)
    edges = {Edge(child=revs[i], parent=revs[i - 1]) for i in range(1, 10)}

    order = sort_stack_topological(nodes, edges)
    assert order == revs


def test_sort_stack_topological_favors_minimum():
    nodes = set(range(10))
    edges = {Edge(child=0, parent=i) for i in range(1, 10)}

    order = sort_stack_topological(nodes, edges)
    assert order == list(range(1, 10)) + [0]


def test_sort_stack_topological_cycle():
    nodes = {1, 2, 3, 4}
    edges = {
        Edge(child=1, parent=2),
        Edge(child=2, parent=3),
        Edge(child=3, parent=1),
        Edge(child=1, parent=4),
    }

    with pytest.raises(ValueError):
        sort_stack_topological(nodes, edges)


def test_sort_stack_topological_complex():
    nodes = {"PHID-DREV-{}".format(i) for i in range(10)}
    edges = {
        Edge(child="PHID-DREV-1", parent="PHID-DREV-0"),
        Edge(child="PHID-DREV-2", parent="PHID-DREV-0"),
        Edge(child="PHID-DREV-2", parent="PHID-DREV-3"),
        Edge(child="PHID-DREV-4", parent="PHID-DREV-2"),
        Edge(child="PHID-DREV-5", parent="PHID-DREV-4"),
        Edge(child="PHID-DREV-6", parent="PHID-DREV-1"),
        Edge(child="PHID-DREV-7", parent="PHID-DREV-6"),
        Edge(child="PHID-DREV-7", parent="PHID-DREV-5"),
        Edge(child="PHID-DREV-9", parent="PHID-DREV-7"),
        Edge(child="PHID-DREV-8", parent="PHID-DREV-9"),
    }

    order = sort_stack_topological(nodes, edges, key=lambda x: int(x.split("-")[2]))
    assert order == [
        "PHID-DREV-0",
        "PHID-DREV-1",
        "PHID-DREV-3",
        "PHID-DREV-2",
        "PHID-DREV-4",
        "PHID-DREV-5",
        "PHID-DREV-6",
        "PHID-DREV-7",
        "PHID-DREV-9",
        "PHID-DREV-8",
    ]


def test_draw_stack_graph_complex():
    nodes = {"PHID-DREV-{}".format(i) for i in range(10)}
    edges = {
        Edge(child="PHID-DREV-1", parent="PHID-DREV-0"),
        Edge(child="PHID-DREV-2", parent="PHID-DREV-0"),
        Edge(child="PHID-DREV-2", parent="PHID-DREV-3"),
        Edge(child="PHID-DREV-4", parent="PHID-DREV-2"),
        Edge(child="PHID-DREV-5", parent="PHID-DREV-4"),
        Edge(child="PHID-DREV-6", parent="PHID-DREV-1"),
        Edge(child="PHID-DREV-7", parent="PHID-DREV-6"),
        Edge(child="PHID-DREV-7", parent="PHID-DREV-5"),
        Edge(child="PHID-DREV-9", parent="PHID-DREV-7"),
        Edge(child="PHID-DREV-8", parent="PHID-DREV-9"),
    }
    order = sort_stack_topological(nodes, edges, key=lambda x: int(x.split("-")[2]))

    width, rows = draw_stack_graph(nodes, edges, order)
    assert width == 3
    assert rows == [
        {"above": [0, 1], "below": [], "node": "PHID-DREV-0", "other": [], "pos": 0},
        {"above": [0], "below": [0], "node": "PHID-DREV-1", "other": [1], "pos": 0},
        {"above": [2], "below": [], "node": "PHID-DREV-3", "other": [0, 1], "pos": 2},
        {"above": [1], "below": [1, 2], "node": "PHID-DREV-2", "other": [0], "pos": 1},
        {"above": [1], "below": [1], "node": "PHID-DREV-4", "other": [0], "pos": 1},
        {"above": [1], "below": [1], "node": "PHID-DREV-5", "other": [0], "pos": 1},
        {"above": [0], "below": [0], "node": "PHID-DREV-6", "other": [1], "pos": 0},
        {"above": [0], "below": [0, 1], "node": "PHID-DREV-7", "other": [], "pos": 0},
        {"above": [0], "below": [0], "node": "PHID-DREV-9", "other": [], "pos": 0},
        {"above": [], "below": [0], "node": "PHID-DREV-8", "other": [], "pos": 0},
    ]


@pytest.mark.parametrize(
    "username,email,trigger",
    [
        ("Hackbot", "hackbot@mozilla.tld", True),
        ("Hackbot", " haCkbOt@moziLla.Tld ", True),
        ("Someone else", "test@example.org", False),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_transplant_disallowed_author_requires_author_override(
    username,
    email,
    trigger,
    user,
    authenticated_client,
    mocked_repo_config,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    scm_user,
):
    r1_author = phabdouble.user()
    d1_author = phabdouble.user(username=username, email=email)
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff(author=d1_author)
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    data = {"landing_path": '[{"revision_id": "D1", "diff_id": 1}]'}
    if trigger:
        revision_author = phabdouble.api_object_for(r1_author)
        context_data = authenticated_client.get(f"/D{r1['id']}/").context_data

        form = context_data["form"]
        assert (
            form.fields["author_name"].initial == revision_author["fields"]["realName"]
        )
        assert form.fields["author_email"].initial is None

        data["confirmation_token"] = context_data["dryrun"]["confirmation_token"]
        response = authenticated_client.post(f"/D{r1['id']}/", data=data)
        assert response.status_code == 302
        messages = [str(m) for m in response.wsgi_request._messages]
        assert messages == [
            "Mailbox values should be present if and only if disallowed authors are present."
        ]

        # Associate Lando user with the phabricator user and try again.
        user.profile.phabricator_phid = r1["authorPHID"]
        user.profile.save()
        form = authenticated_client.get(f"/D{r1['id']}/").context_data["form"]
        assert form.fields["author_name"].initial == user.profile.userinfo["name"]
        assert form.fields["author_email"].initial == user.profile.userinfo["email"]

        data["author_name"] = form.fields["author_name"].initial
        data["author_email"] = form.fields["author_email"].initial
        response = authenticated_client.post(f"/D{r1['id']}/", data=data)
        messages = list(response.wsgi_request._messages)
        revision = Revision.objects.get(revision_id=r1["id"], diff_id=d1["id"])
        assert len(messages) == 0

        assert revision.patch_data["author_name"] == data["author_name"]
        assert revision.patch_data["author_email"] == data["author_email"]
    else:
        form = authenticated_client.get(f"/D{r1['id']}/").context_data["form"]
        assert form.fields["author_name"].initial is None
        assert form.fields["author_email"].initial is None
        response = authenticated_client.post(f"/D{r1['id']}/", data=data)
        messages = list(response.wsgi_request._messages)
        assert len(messages) == 0

        revision = Revision.objects.get(revision_id=r1["id"], diff_id=d1["id"])
        assert revision.patch_data["author_name"] == d1["authorName"]
        assert revision.patch_data["author_email"] == d1["authorEmail"]


@pytest.mark.parametrize("tick_tock", [True, False])
@pytest.mark.django_db(transaction=True)
def test_stack_page_tick_tock_hold_checkbox(
    tick_tock,
    authenticated_client,
    mocked_repo_config,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
):
    phabrepo = phabdouble.repo(name="mozilla-central")
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    dryrun = {
        "confirmation_token": None,
        "warnings": [],
        "blocker": None,
        "tick_tock": tick_tock,
    }

    with mock.patch(
        "lando.api.legacy.api.transplants.dryrun_from_state", return_value=dryrun
    ) as mock_dryrun:
        response = authenticated_client.get(f"/D{r1['id']}/")

    mock_dryrun.assert_called_once()
    content = response.content.decode()
    assert ("StackPage-landingPreview-hold" in content) == tick_tock, (
        "The hold checkbox should only render for tick-tock landings."
    )


@pytest.mark.parametrize(
    "data, expected", [({"do_not_submit": "on"}, True), ({}, False)]
)
def test_transplant_form_hold(data, expected):
    form = TransplantRequestForm(
        {"landing_path": '[{"revision_id": "D1", "diff_id": 1}]', **data}
    )

    assert form.is_valid(), form.errors
    assert form.cleaned_data["do_not_submit"] is expected, (
        "The form should pass the hold checkbox through to the landing request."
    )
