import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, unique
from typing import (
    Any,
    NamedTuple,
    Optional,
    Self,
)

import networkx as nx
from django.db import transaction

from lando.api.legacy.commit_message import replace_reviewers
from lando.api.legacy.stacks import (
    RevisionStack,
    build_stack_graph,
    get_diffs_by_phid,
    get_revisions_by_id,
)
from lando.main.models import Revision
from lando.main.models.configuration import ConfigurationKey, ConfigurationVariable
from lando.utils.github import PullRequest
from lando.utils.phabricator import (
    PhabricatorClient,
    PhabricatorRevisionStatus,
)

logger = logging.getLogger(__name__)

FULL_COMMIT_HASH_RE = re.compile(r"[0-9a-f]{40}")


class CommitDescription(NamedTuple):
    """Represents the value of a commit's title line and commit summary (body)."""

    title: str
    summary: str
    sanitized: bool


def gather_involved_phids(revision: dict, revision_diffs: list[dict]) -> set[str]:
    """Return the set of Phobject phids involved in a revision.

    Receives a dict representing the revision, and a list of dicts representing every
    diff that is associated with that revision.

    Gathers the PHID of the author of the revision, the set of all reviewers on the
    revision, and any user who has pushed a diff to a revision.
    """
    attachments = PhabricatorClient.expect(revision, "attachments")

    entities = {PhabricatorClient.expect(revision, "fields", "authorPHID")}
    entities.update(
        {
            PhabricatorClient.expect(diff, "fields", "authorPHID")
            for diff in revision_diffs
        }
    )

    entities.update(
        {
            PhabricatorClient.expect(r, "reviewerPHID")
            for r in PhabricatorClient.expect(attachments, "reviewers", "reviewers")
        }
    )
    entities.update(
        {
            PhabricatorClient.expect(r, "reviewerPHID")
            for r in PhabricatorClient.expect(
                attachments, "reviewers-extra", "reviewers-extra"
            )
        }
    )
    return entities


def serialize_author(phid: str, user_search_data: dict) -> dict:
    out = {"phid": phid, "username": None, "real_name": None}
    author = user_search_data.get(phid)
    if author is not None:
        out["username"] = PhabricatorClient.expect(author, "fields", "username")
        out["real_name"] = PhabricatorClient.expect(author, "fields", "realName")

    return out


def serialize_diff(diff: dict) -> dict[str, Any]:
    author_name, author_email = select_diff_author(diff)
    fields = PhabricatorClient.expect(diff, "fields")

    return {
        "id": PhabricatorClient.expect(diff, "id"),
        "phid": PhabricatorClient.expect(diff, "phid"),
        "date_created": PhabricatorClient.to_datetime(
            PhabricatorClient.expect(fields, "dateCreated")
        ).isoformat(),
        "date_modified": PhabricatorClient.to_datetime(
            PhabricatorClient.expect(fields, "dateModified")
        ).isoformat(),
        "author": {"name": author_name or "", "email": author_email or ""},
    }


def serialize_status(revision: dict) -> dict:
    status_value = PhabricatorClient.expect(revision, "fields", "status", "value")
    status = PhabricatorRevisionStatus.from_status(status_value)

    if status is PhabricatorRevisionStatus.UNEXPECTED_STATUS:
        logger.warning(
            "Revision had unexpected status",
            extra={
                "id": PhabricatorClient.expect(revision, "id"),
                "value": status_value,
            },
        )
        return {"closed": False, "value": None, "display": "Unknown"}

    return {
        "closed": status.closed,
        "value": status.value,
        "display": status.output_name,
    }


def select_diff_author(diff: dict) -> tuple[Optional[str], Optional[str]]:
    commits = PhabricatorClient.expect(diff, "attachments", "commits", "commits")
    if not commits:
        return None, None

    authors = [c.get("author", {}) for c in commits]
    authors = Counter((a.get("name"), a.get("email")) for a in authors)
    authors = authors.most_common(1)
    return authors[0][0] if authors else (None, None)


def get_base_revision_from_diff(diff: dict) -> str:
    """Return the patch's base git hash from a `differential.diff.search` result.

    Phabricator records the commit a diff was authored against as a `base` ref
    in the diff's `fields.refs`. Return its identifier, or the empty string when
    no base ref is present.
    """
    refs = PhabricatorClient.expect(diff, "fields").get("refs", [])
    for ref in refs:
        if ref.get("type") == "base":
            return ref.get("identifier", "")
    return ""


def get_first_public_parent_from_diff(diff: dict) -> str:
    """Return the first public ancestor `moz-phab` recorded for a diff.

    `moz-phab` stores it as a `firstPublicParent` key in the diff's
    `local:commits` property, which Phabricator reports on each commit of the
    `commits` attachment. Returns the empty string when the diff records no
    usable hash.
    """

    commits = PhabricatorClient.expect(diff, "attachments", "commits", "commits")
    if not commits:
        return ""

    if first_public_parent := commits[0].get("firstPublicParent"):
        if FULL_COMMIT_HASH_RE.fullmatch(first_public_parent):
            return first_public_parent
    return ""


def get_bugzilla_bug(revision: dict) -> Optional[int]:
    bug = PhabricatorClient.expect(revision, "fields").get("bugzilla.bug-id")
    return int(bug) if bug else None


def get_bug_id_for_revision(phab: PhabricatorClient, revision_id: int) -> Optional[int]:
    """Return the Bugzilla bug ID set on the given Phabricator revision.

    Returns `None` when the revision carries no bug number, or when it cannot be
    read from Phabricator with the requesting user's credentials.
    """
    logger.debug("Resolving the bug number for D%s.", revision_id)

    try:
        revisions = get_revisions_by_id(phab, [revision_id])
    except ValueError:
        logger.warning("Could not read D%s from Phabricator.", revision_id)
        return None

    return get_bugzilla_bug(next(iter(revisions.values())))


@unique
class MergeConflictVerdict(Enum):
    """Enumeration of verdicts Phabricator may report for a merge conflict check.

    Phabricator reports `unknown` for every situation it could not decide, so any
    verdict it adds in the future is treated as undecided until we handle it.
    """

    CLEAN = "clean"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"

    @classmethod
    def from_status(cls, value: str) -> Self:
        try:
            return cls(value)
        except ValueError:
            logger.warning(
                "Unknown merge conflict verdict reported by Phabricator.",
                extra={"status": value},
            )

        return cls.UNKNOWN


@dataclass(frozen=True)
class MergeConflictStatus:
    """The mergeability verdict Phabricator computed for a revision.

    Phabricator applies the revision's diff on top of every open ancestor's diff
    before merging, so the verdict on a revision describes landing that revision
    together with its parents, not the revision's own patch in isolation.
    """

    # The verdict itself.
    status: MergeConflictVerdict

    # Phabricator's own explanation of the verdict, naming how much of the stack
    # was applied before merging.
    reason: Optional[str]

    # The commit the stack was applied on top of before merging.
    base_commit: Optional[str]

    # The tip of the target branch the stack was merged into.
    target_commit: Optional[str]

    # The diff the check ran against, which is not necessarily the diff being
    # landed if the revision has been updated since.
    diff_id: Optional[int]

    # When the check ran, as a UTC epoch in seconds.
    epoch: Optional[int]

    # Whether the check ran against a diff other than the revision's current
    # active diff, in which case Phabricator has a fresh check queued.
    is_stale: bool

    @classmethod
    def from_revision(cls, revision: dict) -> Optional["MergeConflictStatus"]:
        """Return the verdict stored on a revision, or `None` when there is none.

        The custom field is absent from `differential.revision.search` when merge
        conflict detection is disabled, when the revision's repository is not being
        checked, or before the first check has run.
        """
        value = PhabricatorClient.expect(revision, "fields").get(
            "merge.conflict.status"
        )

        if not value or not value.get("status"):
            return None

        return cls(
            status=MergeConflictVerdict.from_status(value["status"]),
            reason=value.get("reason"),
            base_commit=value.get("checkedAgainstBaseCommit"),
            target_commit=value.get("checkedAgainstCommit"),
            diff_id=value.get("checkedAgainstDiffID"),
            epoch=value.get("epoch"),
            is_stale=bool(value.get("isStale")),
        )

    @property
    def has_merge_conflict(self) -> bool:
        """Is this a verdict that the landing will not merge cleanly?

        Phabricator reports `unknown` for every situation it could not decide, so
        only an explicit `conflict` is a conflict. A stale verdict is still the
        most recent one Phabricator has, so `is_stale` qualifies a conflict rather
        than hiding it.
        """
        return self.status is MergeConflictVerdict.CONFLICT

    def describe_check(self) -> Optional[str]:
        """Describe the inputs the verdict was computed from.

        Returns `None` when the verdict records none of the diff, base commit or
        time, so a caller can leave the reference out entirely.
        """
        parts = []

        if self.diff_id:
            parts.append(f"diff {self.diff_id}")

        if self.base_commit:
            parts.append(f"base commit {self.base_commit}")

        if self.epoch:
            checked_at = PhabricatorClient.to_datetime(self.epoch)
            parts.append(f"at {checked_at:%Y-%m-%d %H:%M UTC}")

        if not parts:
            return None

        return f"Last checked {', '.join(parts)}."


def get_bug_id_for_stack_tips(phab: PhabricatorClient, revision_ids: list[int]) -> int:
    """Return the Bugzilla bug shared by the tips of the selected revision stacks.

    A tip is a selected revision with no selected descendants; as in automated
    uplift, only tips need a bug. Raises `ValueError` when a revision cannot be
    read, or the tips don't share exactly one bug.
    """
    logger.debug("Resolving the bug number for %s.", revision_ids)

    try:
        revisions = get_revisions_by_id(phab, revision_ids)
    except ValueError as exc:
        raise ValueError(
            "One or more revisions could not be found on Phabricator: "
            f"{', '.join(f'D{revision_id}' for revision_id in revision_ids)}."
        ) from exc

    nodes = set(revisions)
    edges = set()
    for revision in revisions.values():
        stack_nodes, stack_edges = build_stack_graph(revision)
        nodes.update(stack_nodes)
        edges.update(stack_edges)

    stack = RevisionStack(nodes, edges)
    # Keep the full graph so selected revisions remain connected through omitted
    # ancestors. Unselected descendants do not determine the batch's tips.
    ancestors = {
        ancestor for phid in revisions for ancestor in nx.ancestors(stack, phid)
    }
    tips = revisions.keys() - ancestors

    bug_by_tip = {
        PhabricatorClient.expect(revisions[phid], "id"): get_bugzilla_bug(
            revisions[phid]
        )
        for phid in tips
    }

    missing = sorted(
        revision_id for revision_id, bug_id in bug_by_tip.items() if bug_id is None
    )
    if missing:
        raise ValueError(
            "The selected stack tips need a bug number, but these have none: "
            f"{', '.join(f'D{revision_id}' for revision_id in missing)}. "
            "Set them in Phabricator, then try again."
        )

    bug_ids = set(bug_by_tip.values())
    if len(bug_ids) > 1:
        raise ValueError(
            "The selected stack tips span more than one bug "
            f"({', '.join(str(bug_id) for bug_id in sorted(bug_ids))}). "
            "Complete an assessment for each bug's revisions separately."
        )

    return bug_ids.pop()


def blocker_diff_author_is_known(*, diff: dict, **kwargs) -> Optional[str]:
    author_name, author_email = select_diff_author(diff)
    if author_name and author_email:
        return None

    return (
        "Diff does not have proper author information in Phabricator. "
        "See the Lando FAQ for help with this error."
    )


def revision_has_needs_data_classification_tag(
    revision: dict, data_policy_review_phid: str
) -> bool:
    """Return `True` if the `needs-data-classification` tag is not present on a revision."""
    return (
        data_policy_review_phid in revision["attachments"]["projects"]["projectPHIDs"]
    )


def revision_is_secure(revision: dict, secure_project_phid: str) -> bool:
    """Does the given revision contain security-sensitive data?

    Such revisions should be handled according to the Security Bug Approval Process.
    See https://wiki.mozilla.org/Security/Bug_Approval_Process.

    Args:
        revision: A dict of the revision data from differential.revision.search
            with the 'projects' attachment.
        secure_project_phid: The PHID of the Phabricator project used to tag
            secure revisions.
    """
    revision_project_tags = PhabricatorClient.expect(
        revision, "attachments", "projects", "projectPHIDs"
    )
    return secure_project_phid in revision_project_tags


def revision_needs_testing_tag(
    revision: dict,
    repo: dict,
    testing_tag_project_phids: list[str],
    testing_policy_phid: str,
) -> bool:
    """Does the given revision contain the appropriate testing tag?

    To enable this check for a particular repo, the repo needs to be associated with
    the "needs-testing-tag" project.

    Args:
        revision (dict): A Phabricator revision.
        testing_tag_project_phids (list): A list of all testing policy tag PHIDs.
        testing_policy_phid (str): The PHID of the `testing-policy` tag, normally
            associated with a repo.

    Returns:
        bool: True if the revision needs a testing policy tag, else False.
    """
    # Check if the repo has a testing-policy tag.
    if testing_policy_phid in repo["attachments"]["projects"]["projectPHIDs"]:
        # Check if the revision contains one of the testing policy tags.
        revision_project_tags = revision["attachments"]["projects"]["projectPHIDs"]
        return not set(testing_tag_project_phids) & set(revision_project_tags)
    return False


def find_title_and_summary_for_display(
    phab: PhabricatorClient, revision: dict, secure: bool
) -> CommitDescription:
    """Find a commit's title and summary for display in Lando UI.

    This function is intended to get the commit title and summary for display to the
    end user in Lando UI. This function does NOT produce a commit title and summary
    that are suitable for landing code in a source tree because this function may
    return placeholder text for the UI.

    Args:
        phab: A PhabricatorClient instance.
        revision: A Phabricator Revision object used to generate the commit title
            and summary.
        secure: Bool indicating the revision is security-sensitive and subject to the
            sec-approval process.

    Returns: A CommitDescription object that holds the title and summary. The values
        depend on the public or secure status of the revision.
    """
    return CommitDescription(
        title=PhabricatorClient.expect(revision, "fields", "title"),
        summary=PhabricatorClient.expect(revision, "fields", "summary"),
        sanitized=False,
    )


def find_title_and_summary_for_landing(
    phab: PhabricatorClient, revision: dict, secure: bool
) -> CommitDescription:
    """Find a commit's title and summary for placing in a commit message.

    This function returns the title and summary so that it can be placed directly
    in a commit message and landed in-tree.  If this function fails to find a
    suitable commit message then an error will be raised.

    Args:
        phab: A PhabricatorClient instance.
        revision: A Phabricator Revision object used to generate the commit title
            and summary.
        secure: Bool indicating the revision is security-sensitive and subject to the
            sec-approval process.

    Returns: A CommitDescription object that holds the title and summary. The values
        depend on the public or secure status of the revision.
    """
    return CommitDescription(
        title=PhabricatorClient.expect(revision, "fields", "title"),
        summary=PhabricatorClient.expect(revision, "fields", "summary"),
        sanitized=False,
    )


def fetch_raw_diff_and_save(
    phab: PhabricatorClient,
    revision_id: int,
    diff: dict,
    commit_message: str,
    mailbox: tuple[str, str] | None = None,
) -> Revision:
    """Fetch the raw diff from Phabricator and save a `Revision` record.

    This is the shared core for building `Revision` objects from Phabricator
    data, used by both the regular landing flow and the uplift request flow.

    Args:
        phab: A PhabricatorClient instance.
        revision_id: The integer revision ID (e.g. 123 for D123).
        diff: A Phabricator diff dict with the `commits` attachment.
        commit_message: The full commit message to embed in the patch.
        mailbox: A tuple consisting of the author name and email.
    """
    diff_id = PhabricatorClient.expect(diff, "id")
    author_name, author_email = mailbox or select_diff_author(diff)
    base_revision = get_base_revision_from_diff(diff)
    first_public_parent = get_first_public_parent_from_diff(diff)

    logger.debug("Fetching raw diff for D%s (diff %s).", revision_id, diff_id)
    raw_diff = phab.call_conduit("differential.getrawdiff", diffID=diff_id)

    patch_data = {
        "author_name": author_name or "",
        "author_email": author_email or "",
        "commit_message": commit_message,
        "timestamp": str(int(datetime.now().timestamp())),
    }

    with transaction.atomic():
        revision, created = Revision.objects.update_or_create(
            revision_id=revision_id,
            defaults={
                "diff_id": diff_id,
                "base_revision": base_revision,
                "first_public_parent": first_public_parent,
            },
        )
        revision.set_patch(raw_diff, patch_data)
        revision.save()

    logger.debug("Saved Revision D%s with diff %s.", revision_id, diff_id)
    return revision


def ensure_revision_from_github(pull_request: PullRequest) -> Revision:
    """Ensure a `Revision` record exists for a GitHub pull request.

    If a `Revision` already exists for the pull request, it is returned, with its
    `patch` filled in from GitHub if it has none. Otherwise, the pull request's
    diff is fetched from GitHub and a new `Revision` is created and returned.
    """
    existing = Revision.objects.filter(
        pull_number=pull_request.number,
        pull_head_sha=pull_request.head_sha,
        pull_base_sha=pull_request.base_sha,
    ).first()

    if existing and existing.patch:
        logger.debug(
            "Revisions for PR #%s already exist locally(%s -> %s).",
            pull_request.number,
            pull_request.base_sha,
            pull_request.head_sha,
        )
        return existing

    if existing:
        # The landing endpoint stores only the raw `patches` until the landing
        # worker lands them, but uplift workers apply `patch`. Its commit metadata
        # is kept, and the landing worker rebuilds `patch` when it lands.
        logger.debug(
            "Revision for PR #%s has no patch yet. Fetching its diff from GitHub.",
            pull_request.number,
        )
        # `PullRequest.diff` checks the pull request did not change while fetching it.
        existing.set_patch(pull_request.diff)
        # Only write `patch`, so a landing worker saving the revision is not undone.
        existing.save(update_fields=["patch"])
        return existing

    logger.debug(
        "Revisions not found locally. Fetching diff for PR #%s (%s -> %s) from GitHub.",
        pull_request.number,
        pull_request.base_sha,
        pull_request.head_sha,
    )

    diff = pull_request.diff
    patch_data = build_patch_data_from_pull_request(pull_request)

    # `commit_id` stays unset: it records the landed commit, which an unlanded
    # pull request does not have yet.
    with transaction.atomic():
        revision = Revision.objects.create(
            pull_number=pull_request.number,
            pull_head_sha=pull_request.head_sha,
            pull_base_sha=pull_request.base_sha,
        )
        revision.set_patch(diff, patch_data)
        revision.save()

    logger.debug(
        "Created new Revision for PR #%s (%s -> %s).",
        pull_request.number,
        pull_request.base_sha,
        pull_request.head_sha,
    )
    return revision


def build_patch_data_from_pull_request(pull_request: PullRequest) -> dict[str, str]:
    """Build the `patch_data` of a `Revision` from a GitHub pull request.

    Approved reviewers are added to the commit message with `replace_reviewers`.
    """
    
    author_name, author_email = pull_request.author
    reviewer_map = ConfigurationVariable.get(ConfigurationKey.GITHUB_REVIEWERS_MAP, {})
    reviews_summary = pull_request.reviews_summary
    reviewers = [
        reviewer_map.get(u, u)
        for u in reviews_summary
        if reviews_summary.get(u) == pull_request.Review.APPROVED
    ]
    approvals = []
    commit_message = replace_reviewers(pull_request.commit_message, reviewers, approvals)
    return {
        "author_name": author_name or "",
        "author_email": author_email or "",
        "commit_message": commit_message,
        "timestamp": str(int(datetime.now().timestamp())),
    }


def ensure_revisions_from_phabricator(
    phab: PhabricatorClient, revision_ids: list[int]
) -> list[Revision]:
    """Return `Revision` records for each ID, fetching missing ones from Phabricator.

    Existing records are returned as-is. Missing records are fetched from
    Phabricator in batch (single API call for revisions and diffs) and saved
    locally before being returned.

    This is used when `Revision` records are needed but patches have not
    landed on autoland yet (e.g. for pre-autoland uplift requests).
    """
    existing = list(Revision.objects.filter(revision_id__in=revision_ids))
    existing_ids = {revision.revision_id for revision in existing}
    missing_ids = [rid for rid in revision_ids if rid not in existing_ids]

    if existing_ids:
        logger.debug("Revisions already exist locally: %s.", existing_ids)

    if not missing_ids:
        return existing

    logger.debug(
        "Revisions not found locally, fetching from Phabricator: %s.", missing_ids
    )

    try:
        revisions_by_phid = get_revisions_by_id(phab, missing_ids)
    except ValueError as exc:
        raise ValueError(
            f"One or more revisions not found on Phabricator: "
            f"{', '.join(f'D{rid}' for rid in missing_ids)}."
        ) from exc

    diff_phids = [
        phab.expect(rev, "fields", "diffPHID") for rev in revisions_by_phid.values()
    ]
    diffs_by_phid = get_diffs_by_phid(phab, diff_phids)

    fetched = []
    for revision_data in revisions_by_phid.values():
        rev_id = phab.expect(revision_data, "id")
        diff_phid = phab.expect(revision_data, "fields", "diffPHID")

        if diff_phid not in diffs_by_phid:
            raise ValueError(f"No diff found for revision D{rev_id} on Phabricator.")

        diff = diffs_by_phid[diff_phid]

        # Build a primitive commit message.
        title = phab.expect(revision_data, "fields", "title")
        summary = revision_data["fields"].get("summary", "")
        commit_message = f"{title}\n\n{summary}".strip()

        revision = fetch_raw_diff_and_save(phab, rev_id, diff, commit_message)
        fetched.append(revision)

    return existing + fetched


def seed_revisions_from_phabricator(
    phab: PhabricatorClient, raw_revision_ids: list[str]
) -> None:
    """Ensure `Revision` records exist for each ID, fetching from Phabricator if needed.

    Raises `ValueError` on the first revision ID that is not a valid integer or
    that cannot be seeded from Phabricator.
    """
    revision_ids = []
    for raw_id in raw_revision_ids:
        try:
            revision_ids.append(int(raw_id))
        except ValueError, TypeError:
            raise ValueError(f"Invalid revision ID: {raw_id}")

    if revision_ids:
        ensure_revisions_from_phabricator(phab, revision_ids)
