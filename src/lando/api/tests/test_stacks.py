from unittest import mock

import pytest
from django.core.cache import cache
from django.http import Http404

from lando.api.legacy.api import stacks
from lando.api.legacy.projects import project_search
from lando.api.legacy.stacks import (
    RevisionStack,
    build_stack_graph,
    get_diffs_by_revision_phid,
    get_landable_repos_for_revision_data,
    get_revisions_by_phid,
    request_extended_revision_data,
    single_revision,
    stack_cache_key,
)
from lando.api.legacy.transplants import (
    build_stack_assessment_state,
    run_landing_checks,
)
from lando.api.legacy.users import user_search
from lando.main.models import Repo
from lando.utils.phabricator import PhabricatorClient, PhabricatorRevisionStatus


def test_build_stack_graph_single_node(phabdouble):
    revision = phabdouble.revision()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(revision))
    assert len(nodes) == 1
    assert nodes.pop() == revision["phid"]
    assert not edges


def test_build_stack_graph_two_nodes(phabdouble):
    r1 = phabdouble.revision()
    r2 = phabdouble.revision(depends_on=[r1])

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    assert nodes == {r1["phid"], r2["phid"]}
    assert len(edges) == 1
    assert edges == {(r2["phid"], r1["phid"])}

    # Building from either revision should result in same graph.
    nodes2, edges2 = build_stack_graph(phabdouble.api_object_for(r2))
    assert nodes2 == nodes
    assert edges2 == edges


def _build_revision_graph(phabdouble, dep_list):
    revisions = []

    for deps in dep_list:
        revisions.append(
            phabdouble.revision(depends_on=[revisions[dep] for dep in deps])
        )

    return revisions


def test_build_stack_graph_multi_root_multi_head_multi_path(phabdouble):
    # Revision stack to construct:
    # *     revisions[10]
    # | *   revisions[9]
    # |/
    # *     revisions[8]
    # |\
    # | *   revisions[7]
    # * |   revisions[6]
    # * |   revisions[5]
    # | *   revisions[4]
    # |/
    # *     revisions[3]
    # |\
    # | *   revisions[2]
    # | *   revisions[1]
    # *     revisions[0]

    # fmt: off
    revisions = _build_revision_graph(
        phabdouble, [
            [],
            [],
            [1],
            [0, 2],
            [3],
            [3],
            [5],
            [4],
            [6, 7],
            [8],
            [8],
        ]
    )
    # fmt: on

    nodes, edges = build_stack_graph(phabdouble.api_object_for(revisions[0]))
    assert nodes == {r["phid"] for r in revisions}
    assert edges == {
        (revisions[2]["phid"], revisions[1]["phid"]),
        (revisions[3]["phid"], revisions[2]["phid"]),
        (revisions[3]["phid"], revisions[0]["phid"]),
        (revisions[4]["phid"], revisions[3]["phid"]),
        (revisions[5]["phid"], revisions[3]["phid"]),
        (revisions[6]["phid"], revisions[5]["phid"]),
        (revisions[7]["phid"], revisions[4]["phid"]),
        (revisions[8]["phid"], revisions[6]["phid"]),
        (revisions[8]["phid"], revisions[7]["phid"]),
        (revisions[9]["phid"], revisions[8]["phid"]),
        (revisions[10]["phid"], revisions[8]["phid"]),
    }

    for r in revisions[1:]:
        nodes2, edges2 = build_stack_graph(phabdouble.api_object_for(r))
        assert nodes2 == nodes
        assert edges2 == edges


def test_build_stack_graph_disconnected_revisions_not_included(phabdouble):
    revisions = _build_revision_graph(
        phabdouble,
        [
            # Graph A.
            [],
            [0],
            [1],
            # Graph B.
            [],
            [3],
        ],
    )

    # Graph A.
    nodes, edges = build_stack_graph(phabdouble.api_object_for(revisions[0]))
    assert nodes == {r["phid"] for r in revisions[:3]}
    assert edges == {
        (revisions[1]["phid"], revisions[0]["phid"]),
        (revisions[2]["phid"], revisions[1]["phid"]),
    }

    # Graph B.
    nodes, edges = build_stack_graph(phabdouble.api_object_for(revisions[3]))
    assert nodes == {r["phid"] for r in revisions[3:]}
    assert edges == {(revisions[4]["phid"], revisions[3]["phid"])}


def test_request_extended_revision_data_single_revision_no_repo(phabdouble):
    phab = phabdouble.get_phabricator_client()

    diff = phabdouble.diff()
    revision = phabdouble.revision(diff=diff)
    data = request_extended_revision_data(phab, [revision["phid"]])

    assert revision["phid"] in data.revisions
    assert diff["phid"] in data.diffs
    assert not data.repositories


def test_request_extended_revision_data_single_revision_with_repo(phabdouble):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    diff = phabdouble.diff()
    revision = phabdouble.revision(diff=diff, repo=repo)
    data = request_extended_revision_data(phab, [revision["phid"]])

    assert revision["phid"] in data.revisions
    assert diff["phid"] in data.diffs
    assert repo["phid"] in data.repositories


def test_request_extended_revision_data_reuses_fetched_revision(phabdouble):
    phab = phabdouble.get_phabricator_client()

    diff = phabdouble.diff()
    revision = phabdouble.revision(diff=diff)
    fetched_revision = get_revisions_by_phid(phab, [revision["phid"]])[revision["phid"]]

    with mock.patch.object(
        phab, "call_conduit", wraps=phab.call_conduit
    ) as call_conduit:
        data = request_extended_revision_data(
            phab,
            [revision["phid"]],
            revisions=single_revision({revision["phid"]}, fetched_revision),
        )

        assert data.revisions == {revision["phid"]: fetched_revision}
        assert diff["phid"] in data.diffs
        methods = [call.args[0] for call in call_conduit.call_args_list]
        assert "differential.revision.search" not in methods, (
            "The fetched revision should not be requested again."
        )


def test_request_extended_revision_data_multiple_revisions_ignores_fetched_revision(
    phabdouble,
):
    phab = phabdouble.get_phabricator_client()

    r1 = phabdouble.revision()
    r2 = phabdouble.revision(depends_on=[r1])
    fetched_revision = get_revisions_by_phid(phab, [r1["phid"]])[r1["phid"]]

    with mock.patch.object(
        phab, "call_conduit", wraps=phab.call_conduit
    ) as call_conduit:
        data = request_extended_revision_data(
            phab,
            [r1["phid"], r2["phid"]],
            revisions=single_revision({r1["phid"], r2["phid"]}, fetched_revision),
        )

        assert set(data.revisions) == {r1["phid"], r2["phid"]}
        revision_searches = [
            call.kwargs["constraints"]["phids"]
            for call in call_conduit.call_args_list
            if call.args[0] == "differential.revision.search"
        ]
        assert revision_searches == [[r1["phid"], r2["phid"]]], (
            "All revisions of a multi-revision stack should be requested."
        )


def test_request_extended_revision_data_no_revisions(phabdouble):
    phab = phabdouble.get_phabricator_client()
    data = request_extended_revision_data(phab, [])

    assert not data.revisions
    assert not data.diffs
    assert not data.repositories


def test_request_extended_revision_data_gets_all_diffs(phabdouble):
    phab = phabdouble.get_phabricator_client()

    first_diff = phabdouble.diff()
    revision = phabdouble.revision(diff=first_diff)
    latest_diff = phabdouble.diff(
        revision=revision, author=phabdouble.user(username="other")
    )
    data = request_extended_revision_data(phab, [revision["phid"]])

    assert revision["phid"] in data.revisions
    assert first_diff["phid"] in data.diffs
    assert latest_diff["phid"] in data.diffs


def test_request_extended_revision_data_single_author_gets_active_diff(phabdouble):
    phab = phabdouble.get_phabricator_client()

    first_diff = phabdouble.diff(repo=phabdouble.repo(name="old-repo"))
    revision = phabdouble.revision(diff=first_diff, repo=phabdouble.repo())
    latest_diff = phabdouble.diff(revision=revision)
    data = request_extended_revision_data(phab, [revision["phid"]])

    assert set(data.diffs) == {latest_diff["phid"]}, (
        "Only the active diff of a revision with one diff author is needed."
    )
    assert first_diff["repositoryPHID"] in data.repositories


def test_get_diffs_by_revision_phid_cached_per_modification(phabdouble, locmem_cache):
    phab = phabdouble.get_phabricator_client()
    r1 = phabdouble.revision()
    r1_latest_diff = phabdouble.diff(revision=r1)
    r2 = phabdouble.revision()
    revisions = get_revisions_by_phid(phab, [r1["phid"], r2["phid"]])

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        first = get_diffs_by_revision_phid(phab, revisions)
        second = get_diffs_by_revision_phid(phab, revisions)
        revisions[r2["phid"]]["fields"]["dateModified"] += 1
        get_diffs_by_revision_phid(phab, revisions)

    assert r1_latest_diff["phid"] in first
    assert second == first
    active_diffs = {
        phid: revision["fields"]["diffPHID"] for phid, revision in revisions.items()
    }
    assert [
        conduit_call.kwargs["constraints"]["phids"]
        for conduit_call in call.call_args_list
    ] == [
        [active_diffs[r1["phid"]], active_diffs[r2["phid"]]],
        [active_diffs[r2["phid"]]],
    ], "Only the diffs of revisions modified since should be requested again."


def test_get_diffs_by_revision_phid_waits_for_commits(phabdouble, locmem_cache):
    phab = phabdouble.get_phabricator_client()
    revision = phabdouble.revision(diff=phabdouble.diff(commits=[]))
    revisions = get_revisions_by_phid(phab, [revision["phid"]])

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        get_diffs_by_revision_phid(phab, revisions)
        get_diffs_by_revision_phid(phab, revisions)

    assert call.call_count == 2, (
        "Diffs should not be cached until the active diff has its commits, which "
        "moz-phab sets after attaching the diff to the revision."
    )


def test_get_diffs_by_revision_phid_batches(phabdouble):
    phab = phabdouble.get_phabricator_client()
    other = phabdouble.user(username="other")
    stack = [phabdouble.revision() for _ in range(11)]
    for revision in stack:
        phabdouble.diff(revision=revision, author=other)
    revisions = get_revisions_by_phid(phab, [r["phid"] for r in stack])

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        diffs = get_diffs_by_revision_phid(phab, revisions)

    assert sorted(
        len(conduit_call.kwargs["constraints"]["revisionPHIDs"])
        for conduit_call in call.call_args_list
    ) == [1, 10], "The diffs should be searched for 10 revisions at a time."
    assert len(diffs) == 2 * len(stack)


def test_get_diffs_by_revision_phid_missing_active_diff(phabdouble):
    phab = phabdouble.get_phabricator_client()
    revision = phabdouble.revision()
    revisions = get_revisions_by_phid(phab, [revision["phid"]])

    with (
        mock.patch("lando.api.legacy.stacks.get_diffs_by_phid", return_value={}),
        pytest.raises(ValueError, match="active diffs"),
    ):
        get_diffs_by_revision_phid(phab, revisions)


def test_request_extended_revision_data_diff_and_revision_repo(phabdouble):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="repo1")
    repo2 = phabdouble.repo(name="repo2")
    diff = phabdouble.diff(repo=repo1)
    revision = phabdouble.revision(diff=diff, repo=repo2)
    data = request_extended_revision_data(phab, [revision["phid"]])

    assert revision["phid"] in data.revisions
    assert diff["phid"] in data.diffs
    assert repo1["phid"] in data.repositories
    assert repo2["phid"] in data.repositories


def test_request_extended_revision_data_unrelated_revisions(phabdouble):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="repo1")
    diff1 = phabdouble.diff(repo=repo1)
    r1 = phabdouble.revision(diff=diff1, repo=repo1)

    repo2 = phabdouble.repo(name="repo2")
    diff2 = phabdouble.diff(repo=repo2)
    r2 = phabdouble.revision(diff=diff2, repo=repo2)

    data = request_extended_revision_data(phab, [r1["phid"], r2["phid"]])

    assert r1["phid"] in data.revisions
    assert r2["phid"] in data.revisions
    assert diff1["phid"] in data.diffs
    assert diff2["phid"] in data.diffs
    assert repo1["phid"] in data.repositories
    assert repo2["phid"] in data.repositories


def test_request_extended_revision_data_stacked_revisions(phabdouble):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()

    diff1 = phabdouble.diff(repo=repo)
    r1 = phabdouble.revision(diff=diff1, repo=repo)

    diff2 = phabdouble.diff(repo=repo)
    r2 = phabdouble.revision(depends_on=[r1], diff=diff2, repo=repo)

    data = request_extended_revision_data(phab, [r1["phid"], r2["phid"]])

    assert r1["phid"] in data.revisions
    assert r2["phid"] in data.revisions
    assert diff1["phid"] in data.diffs
    assert diff2["phid"] in data.diffs
    assert repo["phid"] in data.repositories

    data = request_extended_revision_data(phab, [r1["phid"]])

    assert r1["phid"] in data.revisions
    assert r2["phid"] not in data.revisions
    assert diff1["phid"] in data.diffs
    assert diff2["phid"] not in data.diffs
    assert repo["phid"] in data.repositories


def test_request_extended_revision_data_repo_has_projects(phabdouble, secure_project):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo(projects=[secure_project])

    diff1 = phabdouble.diff(repo=repo)
    r1 = phabdouble.revision(diff=diff1, repo=repo)

    data = request_extended_revision_data(phab, [r1["phid"]])

    assert all(
        "projects" in repo["attachments"] for repo in data.repositories.values()
    ), (
        "`request_extended_revision_data` should return repos with `projects` attachment."
    )


def test_request_extended_revision_data_raises_value_error(phabdouble):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])

    # Remove r2 from the list of revisions, keeping the dependency.
    phabdouble._revisions = [
        revision for revision in phabdouble._revisions if revision["id"] != r2["id"]
    ]

    with pytest.raises(ValueError) as e:
        request_extended_revision_data(phab, [r1["phid"], r2["phid"]])
    assert e.value.args[0] == "Mismatch in size of returned data."


@pytest.mark.django_db
def test_calculate_landable_subgraphs_no_edges_open(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    revision = phabdouble.revision(repo=repo)
    revision_obj = phabdouble.api_object_for(revision)
    ext_data = request_extended_revision_data(phab, [revision["phid"]])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(revision_obj)
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()

    assert len(landable) == 1
    assert landable[0] == [revision["phid"]]


@pytest.mark.django_db
def test_calculate_landable_subgraphs_no_edges_closed(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    revision = phabdouble.revision(
        repo=repo, status=PhabricatorRevisionStatus.PUBLISHED
    )
    revision_obj = phabdouble.api_object_for(revision)
    ext_data = request_extended_revision_data(phab, [revision["phid"]])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(revision_obj)
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()

    assert not landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_closed_root(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo, status=PhabricatorRevisionStatus.PUBLISHED)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    revision_obj = phabdouble.api_object_for(r1)

    ext_data = request_extended_revision_data(phab, [r1["phid"], r2["phid"]])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(revision_obj)
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert landable == [[r2["phid"]]]


@pytest.mark.django_db
def test_calculate_landable_subgraphs_closed_root_child_merges(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    r3 = phabdouble.revision(repo=repo, status=PhabricatorRevisionStatus.PUBLISHED)
    r4 = phabdouble.revision(repo=repo, depends_on=[r2, r3])
    revision_obj = phabdouble.api_object_for(r1)

    supported_repos = Repo.get_mapping()

    ext_data = request_extended_revision_data(
        phab, [r1["phid"], r2["phid"], r3["phid"], r4["phid"]]
    )

    nodes, edges = build_stack_graph(revision_obj)
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert [r3["phid"]] not in landable
    assert [r3["phid"], r4["phid"]] not in landable
    assert [r4["phid"]] not in landable
    assert landable == [[r1["phid"], r2["phid"], r4["phid"]]]


@pytest.mark.django_db
def test_calculate_landable_subgraphs_stops_multiple_repo_paths(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="mozilla-central")
    repo2 = phabdouble.repo(name="mozilla-new")
    r1 = phabdouble.revision(repo=repo1)
    r2 = phabdouble.revision(repo=repo1, depends_on=[r1])
    r3 = phabdouble.revision(repo=repo2, depends_on=[r2])
    revision_obj = phabdouble.api_object_for(r1)

    supported_repos = Repo.get_mapping()

    ext_data = request_extended_revision_data(
        phab, [r1["phid"], r2["phid"], r3["phid"]]
    )
    nodes, edges = build_stack_graph(revision_obj)
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()

    assert landable == [[r1["phid"], r2["phid"]]]


@pytest.mark.django_db
def test_calculate_landable_subgraphs_allows_distinct_repo_paths(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="mozilla-central")
    r1 = phabdouble.revision(repo=repo1)
    r2 = phabdouble.revision(repo=repo1, depends_on=[r1])

    repo2 = phabdouble.repo(name="mozilla-new")
    r3 = phabdouble.revision(repo=repo2)
    r4 = phabdouble.revision(repo=repo2, depends_on=[r3])

    r5 = phabdouble.revision(repo=repo1, depends_on=[r2, r4])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    ext_data = request_extended_revision_data(
        phab, [r1["phid"], r2["phid"], r3["phid"], r4["phid"], r5["phid"]]
    )
    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert len(landable) == 2
    assert [r1["phid"], r2["phid"]] in landable
    assert [r3["phid"], r4["phid"]] in landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_different_repo_parents(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="mozilla-central")
    r1 = phabdouble.revision(repo=repo1)

    repo2 = phabdouble.repo(name="mozilla-new")
    r2 = phabdouble.revision(repo=repo2)

    r3 = phabdouble.revision(repo=repo2, depends_on=[r1, r2])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    ext_data = request_extended_revision_data(
        phab, [r1["phid"], r2["phid"], r3["phid"]]
    )

    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert len(landable) == 2
    assert [r1["phid"]] in landable
    assert [r2["phid"]] in landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_different_repo_closed_parent(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="mozilla-central")
    r1 = phabdouble.revision(repo=repo1, status=PhabricatorRevisionStatus.PUBLISHED)

    repo2 = phabdouble.repo(name="mozilla-new")
    r2 = phabdouble.revision(repo=repo2)

    r3 = phabdouble.revision(repo=repo2, depends_on=[r1, r2])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    ext_data = request_extended_revision_data(
        phab, [r1["phid"], r2["phid"], r3["phid"]]
    )

    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert len(landable) == 1
    assert [r2["phid"], r3["phid"]] in landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_diverging_paths_merge(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)

    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    r3 = phabdouble.revision(repo=repo, depends_on=[r2])

    r4 = phabdouble.revision(repo=repo, depends_on=[r1])
    r5 = phabdouble.revision(repo=repo, depends_on=[r4])

    r6 = phabdouble.revision(repo=repo, depends_on=[r1])

    r7 = phabdouble.revision(repo=repo, depends_on=[r3, r5, r6])

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    ext_data = request_extended_revision_data(
        phab,
        [
            r1["phid"],
            r2["phid"],
            r3["phid"],
            r4["phid"],
            r5["phid"],
            r6["phid"],
            r7["phid"],
        ],
    )

    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()
    assert len(landable) == 3
    assert [r1["phid"], r2["phid"], r3["phid"]] in landable
    assert [r1["phid"], r4["phid"], r5["phid"]] in landable
    assert [r1["phid"], r6["phid"]] in landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_complex_graph(
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    phab = phabdouble.get_phabricator_client()

    repoA = phabdouble.repo(name="mozilla-central")
    repoB = phabdouble.repo(name="mozilla-new")
    repoC = phabdouble.repo(name="try")

    # Revision stack to construct:
    # *         rB4
    # |\
    # | *       rB3
    # * |       rB2 (CLOSED)
    #   | *     rC1
    #   |/
    #   *       rA10
    #  /|\
    # * | |     rB1
    #   | *     rA9 (CLOSED)
    #   *       rA8
    #   | *     rA7
    #   |/
    #   *       rA6
    #  /|
    # | *       rA5
    # | *       rA4
    # * |\      rA3 (CLOSED)
    # | * |     rA2
    #  \|/
    #   *       rA1 (CLOSED)

    rA1 = phabdouble.revision(repo=repoA, status=PhabricatorRevisionStatus.PUBLISHED)
    rA2 = phabdouble.revision(repo=repoA, depends_on=[rA1])
    rA3 = phabdouble.revision(
        repo=repoA, status=PhabricatorRevisionStatus.PUBLISHED, depends_on=[rA1]
    )
    rA4 = phabdouble.revision(repo=repoA, depends_on=[rA1, rA2])
    rA5 = phabdouble.revision(repo=repoA, depends_on=[rA4])
    rA6 = phabdouble.revision(repo=repoA, depends_on=[rA3, rA5])
    rA7 = phabdouble.revision(repo=repoA, depends_on=[rA6])
    rA8 = phabdouble.revision(repo=repoA, depends_on=[rA6])
    rA9 = phabdouble.revision(repo=repoA, status=PhabricatorRevisionStatus.PUBLISHED)

    rB1 = phabdouble.revision(repo=repoB)

    rA10 = phabdouble.revision(repo=repoA, depends_on=[rA8, rA9, rB1])

    rC1 = phabdouble.revision(repo=repoC, depends_on=[rA10])

    rB2 = phabdouble.revision(repo=repoB, status=PhabricatorRevisionStatus.PUBLISHED)
    rB3 = phabdouble.revision(repo=repoB, depends_on=[rA10])
    rB4 = phabdouble.revision(repo=repoB, depends_on=[rB2, rB3])

    nodes, edges = build_stack_graph(phabdouble.api_object_for(rA1))
    ext_data = request_extended_revision_data(
        phab,
        [
            rA1["phid"],
            rA2["phid"],
            rA3["phid"],
            rA4["phid"],
            rA5["phid"],
            rA6["phid"],
            rA7["phid"],
            rA8["phid"],
            rA9["phid"],
            rA10["phid"],
            rB1["phid"],
            rB2["phid"],
            rB3["phid"],
            rB4["phid"],
            rC1["phid"],
        ],
    )

    supported_repos = Repo.get_mapping()

    stack = RevisionStack(set(ext_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        ext_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()

    assert len(landable) == 3
    assert [rA2["phid"], rA4["phid"], rA5["phid"], rA6["phid"], rA7["phid"]] in landable
    assert [rA2["phid"], rA4["phid"], rA5["phid"], rA6["phid"], rA8["phid"]] in landable
    assert [rB1["phid"]] in landable


@pytest.mark.django_db
def test_calculate_landable_subgraphs_missing_repo(
    phabdouble, release_management_project, needs_data_classification_project
):
    """Test to assert a missing repository for a revision is
    blocked with an appropriate error
    """
    phab = phabdouble.get_phabricator_client()
    r1 = phabdouble.revision(repo=None)

    supported_repos = Repo.get_mapping()

    nodes, edges = build_stack_graph(phabdouble.api_object_for(r1))
    revision_data = request_extended_revision_data(phab, [r1["phid"]])

    stack = RevisionStack(set(revision_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        revision_data,
        stack,
        release_management_project["phid"],
        needs_data_classification_project["phid"],
    )
    run_landing_checks(stack_state)
    landable = stack_state.landable_stack.landable_paths()

    repo_unset_warning = (
        "Revision's repository unset. Specify a target using"
        '"Edit revision" in Phabricator'
    )

    assert not landable
    assert r1["phid"] not in stack_state.landable_stack
    assert repo_unset_warning in stack_state.stack.nodes[r1["phid"]]["blocked"]


@pytest.mark.django_db
def test_get_landable_repos_for_revision_data(phabdouble, mocked_repo_config):
    phab = phabdouble.get_phabricator_client()

    repo1 = phabdouble.repo(name="mozilla-central")
    repo2 = phabdouble.repo(name="not-mozilla-central")
    r1 = phabdouble.revision(repo=repo1)
    r2 = phabdouble.revision(repo=repo2, depends_on=[r1])

    supported_repos = Repo.get_mapping()
    revision_data = request_extended_revision_data(phab, [r1["phid"], r2["phid"]])

    landable_repos = get_landable_repos_for_revision_data(
        revision_data, supported_repos
    )
    assert repo1["phid"] in landable_repos
    assert repo2["phid"] not in landable_repos
    assert landable_repos[repo1["phid"]].tree == "mozilla-central"


@pytest.mark.django_db
def test_integrated_stack_endpoint_prefetches_project_phids(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    locmem_cache,
):
    r1 = phabdouble.revision(repo=phabdouble.repo())
    phab = phabdouble.get_phabricator_client()

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        stacks.get(phab, r1["id"])

    slug_lookups = [
        conduit_call.kwargs["constraints"]["slugs"]
        for conduit_call in call.call_args_list
        if conduit_call.args[0] == "project.search"
        and "slugs" in conduit_call.kwargs["constraints"]
        and "attachments" not in conduit_call.kwargs
    ]
    existing = {"needs-data-classification", "sec-approval", "secure-revision"}
    assert existing <= set(slug_lookups[0]), "The first lookup should cover the stack."
    assert not existing & {slug for slugs in slug_lookups[1:] for slug in slugs}, (
        "Projects found by the first lookup should not be looked up again."
    )


@pytest.mark.parametrize(
    "repo_name,fetches_release_managers",
    [("mozilla-central", False), ("mozilla-uplift", True)],
)
@pytest.mark.django_db
def test_integrated_stack_endpoint_fetches_release_managers_for_uplift(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    repo_name,
    fetches_release_managers,
):
    r1 = phabdouble.revision(repo=phabdouble.repo(name=repo_name))
    phab = phabdouble.get_phabricator_client()

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        stacks.get(phab, r1["id"])

    member_lookups = [
        conduit_call
        for conduit_call in call.call_args_list
        if conduit_call.kwargs.get("attachments", {}).get("members")
    ]
    assert bool(member_lookups) is fetches_release_managers, (
        "The release managers are only needed for repositories that take uplifts."
    )


@pytest.mark.django_db
def test_integrated_stack_endpoint_reuses_cached_stack_revisions(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    locmem_cache,
):
    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    phab = phabdouble.get_phabricator_client()

    def lookups_by_id() -> int:
        return sum(
            "ids" in conduit_call.kwargs.get("constraints", {})
            for conduit_call in call.call_args_list
            if conduit_call.args[0] == "differential.revision.search"
        )

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        stacks.get(phab, r2["id"])
        assert lookups_by_id() == 1
        stacks.get(phab, r2["id"])
        assert lookups_by_id() == 1, "The second load should reuse the stack's PHIDs."

        r3 = phabdouble.revision(repo=repo, depends_on=[r2])
        result = stacks.get(phab, r2["id"])
        assert lookups_by_id() == 2, "A changed stack should be looked up again."

    assert {revision["phid"] for revision in result["revisions"]} == {
        r1["phid"],
        r2["phid"],
        r3["phid"],
    }


@pytest.mark.django_db
def test_integrated_stack_endpoint_ignores_missing_cached_stack_revisions(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    locmem_cache,
):
    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    phab = phabdouble.get_phabricator_client()
    cache.set(
        stack_cache_key(r2["id"]),
        sorted([r1["phid"], r2["phid"], "PHID-DREV-deleted"]),
    )

    result = stacks.get(phab, r2["id"])

    assert {revision["phid"] for revision in result["revisions"]} == {
        r1["phid"],
        r2["phid"],
    }, "A stack with a cached revision that cannot be found should be looked up."
    assert cache.get(stack_cache_key(r2["id"])) == sorted([r1["phid"], r2["phid"]])


@pytest.mark.django_db
def test_integrated_stack_endpoint_skips_warning_checks(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
):
    r1 = phabdouble.revision(repo=phabdouble.repo())
    phab = phabdouble.get_phabricator_client()
    check = mock.Mock(return_value=None, __name__="warning_check")

    with (
        mock.patch("lando.api.legacy.transplants.WARNING_CHECKS", [check]),
        mock.patch.object(
            PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
        ) as call,
    ):
        stacks.get(phab, r1["id"])

    check.assert_not_called()
    assert "differential.custom.revision.unresolved-inlines" not in [
        c.args[0] for c in call.call_args_list
    ], "The data only the warning checks read should not be fetched."


@pytest.mark.django_db
def test_integrated_stack_endpoint_simple(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
):
    repo = phabdouble.repo()
    unsupported_repo = phabdouble.repo(name="not-mozilla-central")
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    r3 = phabdouble.revision(repo=repo, depends_on=[r1])
    r4 = phabdouble.revision(repo=unsupported_repo, depends_on=[r2, r3])

    result = stacks.get(phabdouble.get_phabricator_client(), r3["id"])

    assert len(result["edges"]) == 4
    assert (r2["phid"], r1["phid"]) in result["edges"]
    assert (r3["phid"], r1["phid"]) in result["edges"]
    assert (r4["phid"], r2["phid"]) in result["edges"]
    assert (r4["phid"], r3["phid"]) in result["edges"]

    assert len(result["landable_paths"]) == 2
    assert [r1["phid"], r2["phid"]] in result["landable_paths"]
    assert [r1["phid"], r3["phid"]] in result["landable_paths"]

    assert len(result["revisions"]) == 4
    revisions = {r["phid"]: r for r in result["revisions"]}
    assert r1["phid"] in revisions
    assert r2["phid"] in revisions
    assert r3["phid"] in revisions
    assert r4["phid"] in revisions

    assert revisions[r4["phid"]]["blocked_reasons"] == [
        "Repository is not supported by Lando."
    ]


@pytest.mark.django_db
def test_integrated_stack_endpoint_includes_ai_change(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
):
    repo = phabdouble.repo()
    revision = phabdouble.revision(
        repo=repo, ai_change={"status": "pending", "kind": "merge-conflict"}
    )

    result = stacks.get(phabdouble.get_phabricator_client(), revision["id"])

    ai_change = result["revisions"][0]["ai_change"]
    assert (ai_change["status"], ai_change["kind"]) == ("pending", "merge-conflict"), (
        "Each revision should carry its `aiChange` state, for the uplift checklist."
    )


@pytest.mark.django_db
def test_integrated_stack_endpoint_repos(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
):
    repo = phabdouble.repo()
    unsupported_repo = phabdouble.repo(name="not-mozilla-central")
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])
    r3 = phabdouble.revision(repo=repo, depends_on=[r1])
    r4 = phabdouble.revision(repo=unsupported_repo, depends_on=[r2, r3])

    result = stacks.get(phabdouble.get_phabricator_client(), r4["id"])

    assert len(result["repositories"]) == 2

    repositories = {r["phid"]: r for r in result["repositories"]}
    assert repo["phid"] in repositories
    assert unsupported_repo["phid"] in repositories
    assert repositories[repo["phid"]]["landing_supported"]
    assert not repositories[unsupported_repo["phid"]]["landing_supported"]
    assert repositories[repo["phid"]]["url"] == "http://hg.test"
    assert repositories[unsupported_repo["phid"]]["url"] == (
        "http://phabricator.test/source/not-mozilla-central"
    )


@pytest.mark.django_db
def test_integrated_stack_has_revision_security_status(
    user,
    phabdouble,
    mock_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
):
    repo = phabdouble.repo()
    public_revision = phabdouble.revision(repo=repo)
    secure_revision = phabdouble.revision(
        repo=repo, projects=[secure_project], depends_on=[public_revision]
    )

    result = stacks.get(phabdouble.get_phabricator_client(), secure_revision["id"])

    revisions = {r["phid"]: r for r in result["revisions"]}
    assert not revisions[public_revision["phid"]]["is_secure"]
    assert revisions[secure_revision["phid"]]["is_secure"]


@pytest.mark.django_db
def test_integrated_stack_response_mismatch_returns_404(
    user,
    phabdouble,
    mock_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
):
    # If the API response contains a different number of revisions than the
    # expected number based on the stack graph, a 404 error is expected.

    repo = phabdouble.repo()
    r1 = phabdouble.revision(repo=repo)
    r2 = phabdouble.revision(repo=repo, depends_on=[r1])

    phab = phabdouble.get_phabricator_client()
    result = stacks.get(phab, r1["id"])
    assert len(result["edges"]) == 1
    assert len(result["revisions"]) == 2

    # Remove r2 from the response.
    phabdouble._revisions = [
        revision for revision in phabdouble._revisions if revision["id"] != r2["id"]
    ]

    with pytest.raises(Http404):
        stacks.get(phab, r1["id"])

    # Remove dependency on r2.
    phabdouble.update_revision_dependencies(r1["phid"], [])

    result = stacks.get(phab, r1["id"])
    assert len(result["edges"]) == 0
    assert len(result["revisions"]) == 1


def test_revisionstack_single():
    nodes = {"123"}
    edges = set()

    stack = RevisionStack(nodes, edges)

    assert list(stack.root_revisions()) == ["123"], (
        "Node `123` should be the root revision."
    )

    assert list(stack.iter_stack_from_root("123")) == [
        "123",
    ], "Iterating over the stack from the root should return the revision."


def test_revisionstack_stack():
    nodes = {"123", "456", "789"}
    edges = {("123", "456"), ("456", "789")}

    stack = RevisionStack(nodes, edges)

    assert list(stack.root_revisions()) == ["789"], (
        "Node `789` should be the root revision."
    )

    assert list(stack.leaf_revisions()) == ["123"], (
        "Node `123` should be the only leaf revisions."
    )

    assert list(stack.iter_stack_from_root("123")) == ["789", "456", "123"], (
        "Iterating over the stack from the root to the tip should "
        "result in the full graph as the response."
    )

    assert list(stack.iter_stack_from_root("456")) == ["789", "456"], (
        "Iterating over the stack from the root to a non-tip node should "
        "result in only the path from root to `head` as the response."
    )


def test_revisionstack_iter_stack_multiple_roots_disconnected():
    """Test iter_stack_from_root handles graphs with multiple roots.

    This tests the fix for bug 2011455 where the graph walking algorithm
    would fail if it picked a root that had no path to the destination.

    Graph structure (two disconnected components):
        A       C
        |       |
        B       D

    Both A and C are roots. When looking for a path to B, if root C is
    checked first, there's no path from C to B. The fix ensures we try
    all roots until we find one with a valid path.
    """
    nodes = {"A", "B", "C", "D"}
    # B depends on A, D depends on C.
    edges = {("B", "A"), ("D", "C")}

    stack = RevisionStack(nodes, edges)

    # Both A and C are roots.
    roots = set(stack.root_revisions())
    assert roots == {"A", "C"}

    # Should successfully find paths even though not all roots connect to all nodes
    result = list(stack.iter_stack_from_root("B"))
    assert result == ["A", "B"], "Should find path from root A to B."

    result = list(stack.iter_stack_from_root("D"))
    assert result == ["C", "D"], "Should find path from root C to D."

    # Roots themselves should also work.
    result = list(stack.iter_stack_from_root("A"))
    assert result == ["A"], "Root node should return itself."

    result = list(stack.iter_stack_from_root("C"))
    assert result == ["C"], "Root node should return itself."


def test_revisionstack_iter_stack_no_valid_path_raises():
    """Test that iter_stack_from_root raises when destination doesn't exist."""
    # B depends on A.
    nodes = {"A", "B"}
    edges = {("B", "A")}

    stack = RevisionStack(nodes, edges)

    # Trying to walk to a non-existent node should raise.
    with pytest.raises(
        ValueError, match="Could not walk from a root node to nonexistent"
    ):
        list(stack.iter_stack_from_root("nonexistent"))


def test_user_search_cached(phabdouble, locmem_cache):
    phab = phabdouble.get_phabricator_client()
    user = phabdouble.user(username="reviewer")
    phids = [user["phid"], "PHID-PROJ-notauser", None]

    with mock.patch.object(phab, "call_conduit", wraps=phab.call_conduit) as call:
        first = user_search(phab, phids)
        second = user_search(phab, phids)

    assert set(first) == {user["phid"]} and second == first
    assert [conduit_call.args[0] for conduit_call in call.call_args_list] == [
        "user.search"
    ], "Users should be searched once, ignoring PHIDs which are not users."


def test_project_search_cached_per_viewer(phabdouble, locmem_cache):
    project = phabdouble.project("reviewer-group")
    phab = phabdouble.get_phabricator_client()
    other_viewer = phabdouble.get_phabricator_client()
    other_viewer.api_token = "api-other-viewer"

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        first = project_search(phab, [project["phid"]])
        second = project_search(phab, [project["phid"]])
        project_search(other_viewer, [project["phid"]])

    assert second == first
    assert [c.args[0] for c in call.call_args_list].count("project.search") == 2, (
        "Projects should be cached for each viewer separately."
    )


def test_request_extended_revision_data_caches_repositories_per_viewer(
    phabdouble, locmem_cache
):
    revision = phabdouble.revision(repo=phabdouble.repo())
    phab = phabdouble.get_phabricator_client()
    other_viewer = phabdouble.get_phabricator_client()
    other_viewer.api_token = "api-other-viewer"

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        first = request_extended_revision_data(phab, [revision["phid"]])
        second = request_extended_revision_data(phab, [revision["phid"]])
        request_extended_revision_data(other_viewer, [revision["phid"]])

    assert second.repositories == first.repositories
    assert [c.args[0] for c in call.call_args_list].count(
        "diffusion.repository.search"
    ) == 2, "Repositories should be cached for each viewer separately."
