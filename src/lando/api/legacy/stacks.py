import itertools
import logging
from collections import namedtuple
from collections.abc import (
    Callable,
    Iterator,
)
from typing import TypeVar

import networkx as nx
import rs_parsepatch
from django.core.cache import cache

from lando.main.models import Repo
from lando.utils.cache import get_or_fetch_many
from lando.utils.landing_checks import ChangedFile
from lando.utils.phabricator import (
    PhabricatorAPIException,
    PhabricatorClient,
    call_conduit_in_parallel,
    result_list_to_phid_dict,
)
from lando.utils.profiling import marker

logger = logging.getLogger(__name__)

T = TypeVar("T")


def build_stack_graph(revision: dict) -> tuple[set[str], set[tuple[str, str]]]:
    """Return a graph representation of a revision stack.

    Args:
        revision: A dictionary containing Phabricator revision data.

    Returns:
        A tuple of (nodes, edges). `nodes` is a set of strings
        PHIDs corresponding to revisions in the stack. `edges` is
        a set of tuples (child, parent) each representing an edge
        between two nodes. `child` and `parent` are also string
        PHIDs.
    """
    stack_graph = PhabricatorClient.expect(revision, "fields", "stackGraph")
    phids = set(stack_graph.keys())
    edges = set()

    for node, predecessors in stack_graph.items():
        for predecessor in predecessors:
            edges.add((node, predecessor))
    return phids, edges


def get_diffs_for_revision(revision: dict, all_diffs: dict[str, dict]) -> list[dict]:
    """Return diffs associated with the given revision."""
    return [
        diff
        for diff in all_diffs.values()
        if PhabricatorClient.expect(revision, "phid")
        == PhabricatorClient.expect(diff, "fields", "revisionPHID")
    ]


# Attachments needed on revisions to build a `RevisionData`.
REVISION_ATTACHMENTS = {
    "diff-summary": True,
    "projects": True,
    "reviewers": True,
    "reviewers-extra": True,
}

RevisionData = namedtuple("RevisionData", ("revisions", "diffs", "repositories"))

REPOSITORY_CACHE_TIMEOUT = 5 * 60


@marker("request_extended_revision_data")
def request_extended_revision_data(
    phab: PhabricatorClient,
    revision_phids: list[str],
    revisions: dict[str, dict] | None = None,
) -> RevisionData:
    """Return a RevisionData containing extended data for revisions.

    Args:
        phab: A PhabricatorClient instance.
        revision_phids: List of String PHIDs for revisions.
        revisions: Optional already fetched PHID-keyed revisions.

    Returns:
        A RevisionData containing extended data for a set of revisions.
    """
    if not revision_phids:
        return RevisionData({}, {}, {})

    revs = revisions or get_revisions_by_phid(phab, revision_phids)
    diffs = get_diffs_by_revision_phid(phab, revs)

    repo_phids = [
        phid
        for revision in revs.values()
        for phid in [
            phab.expect(revision, "fields", "repositoryPHID"),
            *phab.expect(revision, "attachments", "diff-summary", "repositoryPHIDs"),
        ]
    ]

    def fetch(phids: list[str]) -> dict[str, dict]:
        repos = phab.call_conduit_collated(
            "diffusion.repository.search",
            attachments={"projects": True},
            constraints={"phids": phids},
        )
        phab.expect(repos, "data", len(phids) - 1)
        return result_list_to_phid_dict(phab.expect(repos, "data"))

    repos = get_or_fetch_many(
        {
            phid: f"repository_{phab.viewer_key}_{phid}"
            for phid in sorted({phid for phid in repo_phids if phid is not None})
        },
        fetch,
        timeout=REPOSITORY_CACHE_TIMEOUT,
    )

    return RevisionData(revs, diffs, repos)


STACK_CACHE_TIMEOUT = 24 * 60 * 60


class StackNotFound(ValueError):
    """The requested revision of a stack cannot be found."""


def stack_cache_key(revision_id: int) -> str:
    return f"stack_phids_{revision_id}"


@marker("fetch_stack", "D{revision_id}")
def fetch_stack(
    phab: PhabricatorClient, revision_id: int
) -> tuple[RevisionData, set[tuple[str, str]]]:
    """Fetch the stack of a revision, with the data needed to assess it.

    Returns the `RevisionData` and the edges of the stack. The revisions the stack
    had on the previous call are fetched directly, and used if the stack still has
    exactly those revisions. Otherwise the revision is looked up first to find
    them. Raises `StackNotFound` if the requested revision or another revision of
    its stack cannot be found, and `ValueError` if an active diff cannot be found.
    """
    if phids := cache.get(stack_cache_key(revision_id)):
        try:
            revisions = get_revisions_by_phid(phab, phids)
        except ValueError:
            revisions = {}
        revision = next((r for r in revisions.values() if r["id"] == revision_id), None)
        if revision is not None:
            nodes, edges = build_stack_graph(revision)
            if nodes == set(phids):
                stack_data = request_extended_revision_data(
                    phab, phids, revisions=revisions
                )
                return stack_data, edges

    revision = phab.call_conduit(
        "differential.revision.search",
        constraints={"ids": [revision_id]},
        attachments=REVISION_ATTACHMENTS,
    )
    revision = phab.single(revision, "data", none_when_empty=True)
    if revision is None:
        raise StackNotFound(f"D{revision_id} was not found.")

    nodes, edges = build_stack_graph(revision)
    try:
        revisions = single_revision(nodes, revision) or get_revisions_by_phid(
            phab, list(nodes)
        )
    except ValueError as e:
        raise StackNotFound(
            f"A revision of the stack of D{revision_id} was not found."
        ) from e
    stack_data = request_extended_revision_data(phab, list(nodes), revisions=revisions)
    cache.set(stack_cache_key(revision_id), sorted(nodes), STACK_CACHE_TIMEOUT)
    return stack_data, edges


def single_revision(nodes: set[str], revision: dict) -> dict[str, dict] | None:
    """Return the PHID-keyed revision when it is the only one in its stack."""
    return {revision["phid"]: revision} if len(nodes) == 1 else None


@marker("get_revisions_by_phid")
def get_revisions_by_phid(
    phab: PhabricatorClient, revision_phids: list[str]
) -> dict[str, dict]:
    """Fetch revisions from Phabricator by PHID.

    Returns a PHID-keyed dict of revision data with reviewer and project
    attachments.  Raises `ValueError` if any PHID is not found.
    """
    revs = phab.call_conduit_collated(
        "differential.revision.search",
        constraints={"phids": revision_phids},
        attachments=REVISION_ATTACHMENTS,
        limit=len(revision_phids),
    )

    if len(revs["data"]) != len(revision_phids):
        raise ValueError("Mismatch in size of returned data.")

    phab.expect(revs, "data", len(revision_phids) - 1)
    return result_list_to_phid_dict(phab.expect(revs, "data"))


def get_revisions_by_id(
    phab: PhabricatorClient, revision_ids: list[int]
) -> dict[str, dict]:
    """Fetch revisions from Phabricator by integer ID.

    Returns a PHID-keyed dict of revision data with reviewer and project
    attachments.  Raises `ValueError` if any ID is not found.
    """
    revs = phab.call_conduit_collated(
        "differential.revision.search",
        constraints={"ids": revision_ids},
        attachments=REVISION_ATTACHMENTS,
        limit=len(revision_ids),
    )

    if len(revs["data"]) != len(revision_ids):
        raise ValueError("Mismatch in size of returned data.")

    phab.expect(revs, "data", len(revision_ids) - 1)
    return result_list_to_phid_dict(phab.expect(revs, "data"))


REVISIONS_PER_DIFF_SEARCH = 10


def search_diffs(phab: PhabricatorClient, revision_phids: list[str]) -> list[dict]:
    """Return every diff of the given revisions, with the `commits` attachment."""
    diffs = phab.call_conduit_collated(
        "differential.diff.search",
        constraints={"revisionPHIDs": revision_phids},
        attachments={"commits": True},
    )
    return phab.expect(diffs, "data")


DIFFS_CACHE_TIMEOUT = 60 * 60


def revision_cache_key(prefix: str, revision: dict) -> str:
    """Return a cache key for data of the revision which changes when it is modified."""
    fields = PhabricatorClient.expect(revision, "fields")
    return (
        f"{prefix}_{revision['phid']}_"
        f"{PhabricatorClient.expect(fields, 'dateModified')}_"
        f"{PhabricatorClient.expect(fields, 'diffPHID')}"
    )


def has_active_diff_commits(revision: dict, diffs: list[dict]) -> bool:
    active_diff_phid = PhabricatorClient.expect(revision, "fields", "diffPHID")
    return any(
        diff["phid"] == active_diff_phid
        and PhabricatorClient.expect(diff, "attachments", "commits", "commits")
        for diff in diffs
    )


@marker("get_diffs_by_revision_phid")
def get_diffs_by_revision_phid(
    phab: PhabricatorClient, revisions: dict[str, dict]
) -> dict[str, dict]:
    """Fetch the diffs of the given PHID-keyed revisions from Phabricator.

    Returns a PHID-keyed dict of diff data with the `commits` attachment. Only the
    active diff is fetched for a revision whose diffs all have the same author,
    since the other diffs are only read for their authors and repositories, which
    the `diff-summary` attachment of the revision gives. The diffs of the other
    revisions are searched for `REVISIONS_PER_DIFF_SEARCH` revisions at a time,
    concurrently.
    The diffs of a revision are cached until it is modified or its active diff
    changes, once the active diff has its commits, which moz-phab sets after
    attaching the diff. Raises `ValueError` if the active diff of a revision is
    missing.
    """

    def fetch(phids: list[str]) -> dict[str, list[dict]]:
        diffs_by_revision = {phid: [] for phid in phids}
        several_authors = [
            phid
            for phid in phids
            if len(
                PhabricatorClient.expect(
                    revisions[phid], "attachments", "diff-summary", "authorPHIDs"
                )
            )
            > 1
        ]
        active_diffs = get_diffs_by_phid(
            phab,
            [
                PhabricatorClient.expect(revisions[phid], "fields", "diffPHID")
                for phid in phids
                if phid not in several_authors
            ],
        )
        batches = [
            list(batch)
            for batch in itertools.batched(
                several_authors, REVISIONS_PER_DIFF_SEARCH, strict=False
            )
        ]
        searched = call_conduit_in_parallel(phab, search_diffs, batches)
        for diff in [*active_diffs.values(), *itertools.chain(*searched)]:
            revision_phid = PhabricatorClient.expect(diff, "fields", "revisionPHID")
            diffs_by_revision[revision_phid].append(diff)

        if missing := [
            phid
            for phid in phids
            if PhabricatorClient.expect(revisions[phid], "fields", "diffPHID")
            not in {diff["phid"] for diff in diffs_by_revision[phid]}
        ]:
            raise ValueError(f"The active diffs of {missing} were not found.")

        return diffs_by_revision

    diffs_by_revision = get_or_fetch_many(
        {
            phid: revision_cache_key("revision_diffs", revision)
            for phid, revision in revisions.items()
        },
        fetch,
        timeout=DIFFS_CACHE_TIMEOUT,
        cacheable=lambda phid, diffs: has_active_diff_commits(revisions[phid], diffs),
    )
    return result_list_to_phid_dict(
        [diff for diffs in diffs_by_revision.values() for diff in diffs]
    )


def get_diffs_by_phid(
    phab: PhabricatorClient, diff_phids: list[str]
) -> dict[str, dict]:
    """Fetch specific diffs from Phabricator by their PHIDs.

    Unlike `get_diffs_by_revision_phid`, this fetches only the diffs with the
    given PHIDs rather than all diffs associated with a set of revisions.

    Returns a PHID-keyed dict of diff data with the `commits` attachment.
    """
    if not diff_phids:
        return {}

    diffs = phab.call_conduit_collated(
        "differential.diff.search",
        constraints={"phids": diff_phids},
        attachments={"commits": True},
    )
    return result_list_to_phid_dict(phab.expect(diffs, "data"))


class RevisionStack(nx.DiGraph):
    def __init__(self, nodes: set[str], edges: set[tuple[str, str]]):
        super().__init__(
            # Reverse the order of the nodes in the edges set as `networkx`
            # represents `a -> b` as `(a, b)` but Lando uses `(b, a)`.
            (successor, predecessor)
            for predecessor, successor in edges
        )

        # Individually add each node to set the `blocked` attribute.
        for node in nodes:
            self.add_node(node, blocked=[])

    def root_revisions(self) -> Iterator[str]:
        """Iterate over the set of root revisions in the stack.

        A root revision is a revision in a graph with no predecessors.

        For example in this stack, where A is the tip revision:
        A
        |\
        B C
        | |
        D E

        `set(stack.root_revisions()) == {"D", "E"}`.
        """
        return (node for node, degree in self.in_degree if degree == 0)

    def leaf_revisions(self) -> Iterator[str]:
        """Iterate over the set of root revisions in the stack.

        A leaf revision is a revision in a graph with no successors.

        For example in this stack, where A is the tip revision:
        A
        |\
        B C
        | |
        D E

        `set(stack.leaf_revisions()) == {"A"}`.
        """
        return (node for node, degree in self.out_degree if degree == 0)

    def iter_stack_from_root(self, dest: str) -> Iterator[str]:
        """Iterate over the revisions in the stack starting from the root.

        Walks from one of the root nodes of the graphs to `dest`. If multiple
        root nodes exist, it will select one naively.
        """
        for root in self.root_revisions():
            if root == dest:
                yield root
                return

            paths = list(nx.all_simple_paths(self, root, dest))

            if not paths:
                logger.debug(f"Graph has no paths from {root} to {dest}.")
                continue

            # Select one of the available paths.
            path = paths[0]

            for node in path:
                yield node

            return

        raise ValueError(f"Could not walk from a root node to {dest}.")

    def landable_paths(self) -> list[list[str]]:
        """Return the landable paths for the given stack."""
        leaf_nodes = list(self.leaf_revisions())

        landable_paths = []
        for root in self.root_revisions():
            # If the root is the same as the leaf node, it is a landable single revision.
            # Add it as a landable path since networkx doesn't consider a single node as a path.
            if root in leaf_nodes:
                landable_paths.append([root])
                continue

            # Find the paths between each landable root and landable leaf node.
            for path in nx.all_simple_paths(self, root, leaf_nodes):
                landable_paths.append(path)

        return landable_paths


def get_landable_repos_for_revision_data(
    revision_data: RevisionData, supported_repos: dict[str, Repo]
) -> dict[str, Repo]:
    """Return a dictionary mapping string PHID to landable Repo

    Args:
        revision_data: A RevisionData.
        supported_repos: A dictionary mapping repository shortname to
        a Repo for repositories lando supports.

    Returns:
        A dictionary where each key is a string PHID for a repository from
        revision_data and the value is a Repo taken from supported_repos.
        Repositories in revision_data which are unsupported will not be
        present in the dictionary.
    """
    repo_phids = {
        PhabricatorClient.expect(revision, "fields", "repositoryPHID")
        for revision in revision_data.revisions.values()
        if PhabricatorClient.expect(revision, "fields", "repositoryPHID")
    }
    repos = {
        phid: supported_repos.get(
            PhabricatorClient.expect(
                revision_data.repositories[phid], "fields", "shortName"
            )
        )
        for phid in repo_phids
        if phid in revision_data.repositories
    }
    return {phid: repo for phid, repo in repos.items() if repo}


PARSED_DIFFS_CACHE_TIMEOUT = 24 * 60 * 60
RAW_DIFFS_PER_REQUEST = 25


def parsed_diff_cache_key(diff_id: int) -> str:
    return f"parsed_diff_{diff_id}"


def fetch_raw_diffs(phab: PhabricatorClient, diff_ids: list[int]) -> dict[int, str]:
    """Get the raw diffs of the given diffs in one request, keyed by diff ID.

    Requires the `differential.custom.getrawdiffs` method of the Phabricator fork.
    """
    raw_diffs = phab.call_conduit("differential.custom.getrawdiffs", diffIDs=diff_ids)
    return {int(diff_id): raw_diff for diff_id, raw_diff in raw_diffs.items()}


def parse_changed_files(raw_diffs: dict[int, str]) -> dict[int, list[ChangedFile]]:
    """Return the files each of the given raw diffs changes, keyed by diff ID."""
    with marker("rs_parsepatch.get_diffs"):
        return {
            diff_id: [
                {"filename": parsed["filename"], "modes": parsed["modes"]}
                for parsed in rs_parsepatch.get_diffs(raw_diff)
            ]
            for diff_id, raw_diff in raw_diffs.items()
        }


def request_one_at_a_time_on_failure(
    request: Callable[[PhabricatorClient, list[int]], dict[int, T]],
    phab: PhabricatorClient,
    diff_ids: list[int],
) -> dict[int, T]:
    """Return `request(phab, diff_ids)`, or its results for one diff at a time.

    The diffs are requested one at a time if the request fails, for example
    because the patches together are too large for Phabricator to return at once.
    """
    try:
        return request(phab, diff_ids)
    except PhabricatorAPIException:
        if len(diff_ids) == 1:
            raise
        logger.warning(
            "Requesting raw diffs together failed, requesting them one at a time.",
            extra={"diff_ids": diff_ids},
        )
        results = {}
        for diff_id in diff_ids:
            results |= request(phab, [diff_id])
        return results


def request_raw_diffs(phab: PhabricatorClient, diff_ids: list[int]) -> dict[int, str]:
    """Get the raw diffs of the given diffs, one at a time if together fails."""
    return request_one_at_a_time_on_failure(fetch_raw_diffs, phab, diff_ids)


def request_changed_files(
    phab: PhabricatorClient, diff_ids: list[int]
) -> dict[int, list[ChangedFile]]:
    """Get the files the given diffs change from their raw diffs, keyed by diff ID."""
    return request_one_at_a_time_on_failure(
        lambda client, ids: parse_changed_files(fetch_raw_diffs(client, ids)),
        phab,
        diff_ids,
    )


def raw_diff_batches(diff_ids: list[int]) -> list[list[int]]:
    return [
        list(batch)
        for batch in itertools.batched(diff_ids, RAW_DIFFS_PER_REQUEST, strict=False)
    ]


@marker("get_raw_diffs")
def get_raw_diffs(phab: PhabricatorClient, diff_ids: list[int]) -> dict[int, str]:
    """Get the raw diffs of the given diffs from Phabricator, keyed by diff ID.

    The raw diffs are requested `RAW_DIFFS_PER_REQUEST` at a time, concurrently.
    """
    raw_diffs = {}
    for batch in call_conduit_in_parallel(
        phab, request_raw_diffs, raw_diff_batches(diff_ids)
    ):
        raw_diffs |= batch
    return raw_diffs


@marker("get_parsed_diffs")
def get_parsed_diffs(
    phab: PhabricatorClient, stack_data: RevisionData
) -> dict[int, list[ChangedFile]]:
    """Return the files the latest diff of each revision changes, keyed by diff ID.

    The raw diffs are requested `RAW_DIFFS_PER_REQUEST` at a time, concurrently,
    and the files they change are cached, since a diff never changes.
    """
    latest_diff_ids = [
        phab.expect(stack_data.diffs[phab.expect(revision, "fields", "diffPHID")], "id")
        for revision in stack_data.revisions.values()
    ]

    def fetch(diff_ids: list[int]) -> dict[int, list[ChangedFile]]:
        changed_files = {}
        for batch in call_conduit_in_parallel(
            phab, request_changed_files, raw_diff_batches(diff_ids)
        ):
            changed_files |= batch
        return changed_files

    return get_or_fetch_many(
        {diff_id: parsed_diff_cache_key(diff_id) for diff_id in latest_diff_ids},
        fetch,
        timeout=PARSED_DIFFS_CACHE_TIMEOUT,
        immutable=True,
    )
