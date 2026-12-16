import copy
import functools
import hashlib
import json
import logging
from collections import defaultdict, namedtuple
from dataclasses import dataclass, replace
from typing import Any, Callable, Self

import networkx as nx
import rs_parsepatch
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db.models import Q

from lando.api.legacy.bmo import (
    BugFetchError,
    fetch_bugs,
    missing_status_flags_message,
    security_keyword,
    unset_status_flags,
    unverified_status_flags_message,
)
from lando.api.legacy.projects import (
    get_secure_project_phid,
    get_testing_policy_phid,
    get_testing_tag_project_phids,
    project_search,
)
from lando.api.legacy.reviews import (
    calculate_review_extra_state,
    get_collated_reviewers,
    reviewer_identity,
)
from lando.api.legacy.revisions import (
    MergeConflictStatus,
    blocker_diff_author_is_known,
    gather_involved_phids,
    get_bugzilla_bug,
    revision_has_needs_data_classification_tag,
    revision_is_secure,
    revision_needs_testing_tag,
)
from lando.api.legacy.stacks import (
    RevisionData,
    RevisionStack,
    get_diffs_for_revision,
    get_landable_repos_for_revision_data,
)
from lando.api.legacy.transactions import get_revisions_with_unresolved_comments
from lando.api.legacy.users import user_search
from lando.main.models import (
    DiffWarning,
    DiffWarningStatus,
    JobStatus,
    LandingJob,
    Repo,
)
from lando.main.models.uplift import HackbotResolution
from lando.main.support import LegacyAPIException, diff_has_disallowed_author
from lando.utils.landing_checks import (
    DiffAssessor,
    PreventDotGithubCheck,
    PreventNSPRCheck,
    PreventNSSCheck,
    PreventSubmodulesCheck,
    PreventSymlinksCheck,
    TryTaskConfigCheck,
)
from lando.utils.phabricator import (
    PhabricatorClient,
    PhabricatorRevisionStatus,
    ReviewerStatus,
)
from lando.utils.profiling import marker

logger = logging.getLogger(__name__)

RevisionWarning = namedtuple(
    "RevisionWarning",
    ("display", "revision_id", "details", "articulated"),
    defaults=(None, None, None, False),
)


@dataclass
class LandingAssessmentState:
    """Encapsulates the state of a landing assessment.

    Holds fields that are necessary to assess if a landing will be blocked,
    but are not necessary to run checks on the entire stack. This includes
    checks for permissions on a user to initiate a landing, whether the
    requested path can land at the current time, etc.
    """

    lando_user: User
    landing_path_by_phid: list[tuple[str, int]]
    to_land: list[tuple[dict, dict]]

    # `landing_repo` is set in the single landing repo check.
    landing_repo: Repo | None = None

    @classmethod
    def from_landing_path(
        cls,
        landing_path: list[tuple[int, int]],
        stack_data: RevisionData,
        lando_user: User,
    ) -> Self:
        landing_path_by_phid = convert_path_id_to_phid(landing_path, stack_data)

        to_land = [stack_data.revisions[r_phid] for r_phid, _ in landing_path_by_phid]
        to_land = [
            (
                revision,
                stack_data.diffs[
                    PhabricatorClient.expect(revision, "fields", "diffPHID")
                ],
            )
            for revision in to_land
        ]

        return cls(
            lando_user=lando_user,
            landing_path_by_phid=landing_path_by_phid,
            to_land=to_land,
        )


@dataclass
class StackAssessmentState:
    """Handles the state of a stack for assessment.

    Holds all data relevant to a stack such that the stack blocker/warning checks
    can be run against them. This includes the optional `LandingAssessmentState`
    which includes extra fields related to the ability to create a landing job
    for patches in the stack.
    """

    phab: PhabricatorClient
    stack_data: RevisionData
    stack: RevisionStack
    parsed_diffs: dict[int, list[dict]]
    landable_stack: RevisionStack
    statuses: dict[str, PhabricatorRevisionStatus]
    landable_repos: dict[str, Repo]
    supported_repos: dict[str, Repo]
    reviewers: dict
    users: dict
    projects: dict
    data_policy_review_phid: str
    relman_group_phid: str
    secure_project_phid: str
    testing_tag_project_phids: list[str]
    testing_policy_phid: str
    bugs_by_id: dict[int, dict] | None = None

    # State required for assessing landing requests.
    landing_assessment: LandingAssessmentState | None = None

    @classmethod
    def from_assessment(
        cls,
        phab: PhabricatorClient,
        stack_data: RevisionData,
        stack: RevisionStack,
        parsed_diffs: dict[int, dict],
        landable_repos: dict[str, Repo],
        supported_repos: dict[str, Repo],
        reviewers: dict,
        users: dict,
        projects: dict,
        data_policy_review_phid: str,
        relman_group_phid: str,
        secure_project_phid: str,
        testing_tag_project_phids: list[str],
        testing_policy_phid: str,
        bugs_by_id: dict[int, dict] | None = None,
        landing_assessment: LandingAssessmentState | None = None,
    ) -> Self:
        """Build a `StackAssessmentState` from passed arguments.

        Build any fields that are shared between checks but are derived from
        existing fields. External data (Phabricator lookups, the BMO bug fetch)
        is performed by `build_stack_assessment_state` and passed in, keeping this
        constructor free of network IO and trivially mockable.
        """
        # Create a copy of the stack so that revisions that are blocked from landing
        # can be removed from it when running landing checks. After all checks have run
        # the landing paths between nodes in this stack should all be landable.
        landable_stack = copy.deepcopy(stack)

        # Map each revision to its existing status so we can check for closed revisions.
        statuses = {
            phid: PhabricatorRevisionStatus.from_status(
                PhabricatorClient.expect(revision, "fields", "status", "value")
            )
            for phid, revision in stack_data.revisions.items()
        }

        return cls(
            phab=phab,
            stack_data=stack_data,
            stack=stack,
            statuses=statuses,
            parsed_diffs=parsed_diffs,
            landable_stack=landable_stack,
            landable_repos=landable_repos,
            supported_repos=supported_repos,
            reviewers=reviewers,
            users=users,
            projects=projects,
            data_policy_review_phid=data_policy_review_phid,
            relman_group_phid=relman_group_phid,
            secure_project_phid=secure_project_phid,
            testing_tag_project_phids=testing_tag_project_phids,
            testing_policy_phid=testing_policy_phid,
            landing_assessment=landing_assessment,
            bugs_by_id=bugs_by_id,
        )

    def for_landing(self, landing_assessment: LandingAssessmentState) -> Self:
        """Return a copy of this state for assessing the given landing request.

        The copy reuses the data already fetched for the stack, but has fresh
        copies of the stack graphs, since running the landing checks modifies them.
        """
        stack = RevisionStack(
            set(self.stack.nodes),
            {(child, parent) for parent, child in self.stack.edges},
        )

        return replace(
            self,
            stack=stack,
            landable_stack=copy.deepcopy(stack),
            landing_assessment=landing_assessment,
        )

    @functools.cached_property
    def revision_ids(self) -> list[int]:
        return [
            PhabricatorClient.expect(revision, "id")
            for revision in self.stack_data.revisions.values()
        ]

    @functools.cached_property
    def latest_landed_jobs(self) -> dict[int, LandingJob]:
        jobs = (
            LandingJob.revisions_query(self.revision_ids)
            .filter(status=JobStatus.LANDED)
            .order_by("-updated_at")
            .prefetch_related("revisionlandingjob_set__revision")
        )
        latest = {}
        for job in jobs:
            for revision_id in landed_diff_ids(job):
                latest.setdefault(revision_id, job)
        return latest

    @functools.cached_property
    def active_diff_warnings(self) -> dict[tuple[int, int], list]:
        warnings = defaultdict(list)
        for warning in DiffWarning.objects.filter(
            revision_id__in=self.revision_ids, status=DiffWarningStatus.ACTIVE
        ):
            warnings[(warning.revision_id, warning.diff_id)].append(warning.data)
        return warnings

    @functools.cached_property
    def hackbot_resolution_revision_ids(self) -> set[int]:
        if not self.revision_ids:
            return set()

        query = Q()
        for revision_id in self.revision_ids:
            query |= Q(uplift_revision_ids__contains=[revision_id])
        resolutions = HackbotResolution.objects.filter(query).values_list(
            "uplift_revision_ids", flat=True
        )
        return {
            revision_id for revision_ids in resolutions for revision_id in revision_ids
        } & set(self.revision_ids)

    def assessment_blocking_pairs(self) -> set[str]:
        """Return the set of revisions which should be considered as blockers."""
        if self.landing_assessment:
            return {
                revision_phid["phid"]
                for revision_phid, diff_id in self.landing_assessment.to_land
            }

        return set(self.stack_data.revisions.keys())

    @functools.cached_property
    def revisions_with_unresolved_comments(self) -> set[str]:
        return get_revisions_with_unresolved_comments(self.phab, self.stack_data)

    @functools.cached_property
    def landing_path_tip_phid(self) -> str | None:
        """Return the PHID of the last revision in the requested landing path.

        The landing path is ordered from the root of the stack to the revision
        being landed, so the last entry is the one every other revision merges in
        ahead of. Returns `None` when no landing is being assessed.
        """
        if not self.landing_assessment:
            return None

        revision, _diff = self.landing_assessment.to_land[-1]

        return PhabricatorClient.expect(revision, "phid")

    def revision_check_pairs(self) -> list[tuple[dict, dict]]:
        """Return the appropriate list of `revision, diff` pairs for assessing.

        If this state has an associated `LandingAssessmentState`, return the pairs
        for the landing path being assessed. Otherwise, return the pairs for every
        revision in the stack.
        """
        return [
            (
                revision,
                self.stack_data.diffs[
                    PhabricatorClient.expect(revision, "fields", "diffPHID")
                ],
            )
            for revision in self.stack_data.revisions.values()
        ]

    def get_repo_for_revision(self, revision: dict) -> Repo | None:
        """Given a revision object, return the associated `Repo` in Lando."""
        repo_phid = PhabricatorClient.expect(revision, "fields", "repositoryPHID")

        repo = self.stack_data.repositories.get(repo_phid)
        if not repo or not self.supported_repos:
            return None

        return self.supported_repos.get(repo["fields"]["shortName"])


class StackAssessment:
    """Represents an assessment of issues that may block a landing.

    Attributes:
        blocker: List of strings outlining why a revision is blocked from landing.
        warnings: List with each item being a RevisionWarning.
    """

    def __init__(self, *, blockers: list | None = None, warnings: list | None = None):
        self.blockers = blockers if blockers is not None else []
        self.warnings = warnings if warnings is not None else []

    def to_dict(self) -> dict[str, Any]:
        bucketed_warnings = {}
        for w in self.warnings:
            if w.articulated:
                for aw in w.details:
                    display = aw["message"]
                    bucketed_warnings = self._add_to_bucket(
                        bucketed_warnings, display, w.revision_id, aw
                    )
                continue

            bucketed_warnings = self._add_to_bucket(
                bucketed_warnings, w.display, w.revision_id, w.details
            )

        return {
            "blocker": "\n".join(self.blockers) if self.blockers else None,
            "warnings": list(bucketed_warnings.values()),
            "confirmation_token": self.confirmation_token(self.warnings),
        }

    @staticmethod
    def _add_to_bucket(
        bucketed_warnings: dict[str, Any],
        display: str,
        revision_id: str,
        details: str | dict[str, Any],
    ) -> dict[str, Any]:
        if display not in bucketed_warnings:
            bucketed_warnings[display] = {
                "display": display,
                "instances": [],
            }

        bucketed_warnings[display]["instances"].append(
            {
                "revision_id": revision_id,
                "details": details,
            }
        )
        return bucketed_warnings

    @staticmethod
    def confirmation_token(warnings: list[RevisionWarning]) -> str | None:
        """Return a hash of a serialized warning list.

        Returns: String.  Returns None if given an empty list.
        """
        if not warnings:
            return None

        # Convert warnings to JSON serializable form and sort.
        warnings_sorted = sorted(
            (w.display, w.revision_id, w.details) for w in warnings
        )
        return hashlib.sha256(json.dumps(warnings_sorted).encode("utf-8")).hexdigest()

    def raise_if_blocked_or_unacknowledged(self, confirmation_token: str | None):
        if self.blockers:
            error_message = "There are landing blockers present which prevent landing."
            raise LegacyAPIException(
                400,
                error_message,
                self.to_dict(),
            )

        details = self.to_dict()
        if not details["confirmation_token"] == confirmation_token:
            if confirmation_token is None:
                error_message = (
                    "There are landing warnings present which have not "
                    "been acknowledged."
                )
                raise LegacyAPIException(400, error_message, details)
            error_message = (
                "The warnings present when the request was constructed have "
                "changed. Please acknowledge the new warnings and try again."
            )
            raise LegacyAPIException(400, error_message, details)


class RevisionWarningCheck:
    def __init__(self, display: str, articulated: bool = False):
        self.display = display
        self.articulated = articulated

    def __call__(self, f: Callable) -> Callable:
        @functools.wraps(f)
        def wrapped(
            revision: dict, diff: dict, stack_state: StackAssessmentState
        ) -> RevisionWarning | None:
            result = f(revision, diff, stack_state)
            return (
                None
                if result is None
                else RevisionWarning(
                    self.display, f"D{revision['id']}", result, self.articulated
                )
            )

        return wrapped


@RevisionWarningCheck("Commit contains author that will be modified before landing.")
def warning_diff_author_is_hackbot(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Warn when revisions contain commits by disallowed authors (e.g., Hackbot)."""
    commits = PhabricatorClient.expect(diff, "attachments", "commits", "commits")
    if not commits:
        return None

    emails = (c.get("author", {}).get("email", "").strip().lower() for c in commits)
    if set(emails).intersection(settings.DISALLOWED_AUTHOR_EMAILS):
        return "Diff contains commit authored by disallowed email."


@RevisionWarningCheck("Has a review intended to block landing.")
def warning_blocking_reviews(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Warn if some blocking reviewers or teams haven't provided a review.

    Note: blocking reviewers are warnings by design, as it is expected that users with
    the necessary permission to land (generally SCM3) are trusted to do the right thing.
    """
    reviewer_extra_state = {
        phid: calculate_review_extra_state(diff["phid"], r["status"], r["diffPHID"])
        for phid, r in stack_state.reviewers[revision["phid"]].items()
    }
    blocking_phids = [
        phid
        for phid, state in reviewer_extra_state.items()
        if state["blocking_landing"]
    ]
    if not blocking_phids:
        return None

    blocking_reviewers = [
        "@{}".format(
            reviewer_identity(phid, stack_state.users, stack_state.projects).identifier
        )
        for phid in blocking_phids
    ]
    if len(blocking_reviewers) > 1:
        return (
            "Reviews from {all_but_last_reviewer}, and {last_reviewer} "
            "are in a state which is intended to prevent landings.".format(
                all_but_last_reviewer=", ".join(blocking_reviewers[:-1]),
                last_reviewer=blocking_reviewers[-1],
            )
        )

    return (
        "The review from {username} is in a state which is "
        "intended to prevent landings.".format(username=blocking_reviewers[0])
    )


def landed_diff_ids(job: LandingJob) -> dict[int, int]:
    return {
        row.revision.revision_id: row.diff_id
        for row in job.revisionlandingjob_set.all()
        if row.revision is not None
    }


@RevisionWarningCheck("Has previously landed.")
def warning_previously_landed(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    revision_id = PhabricatorClient.expect(revision, "id")
    diff_id = PhabricatorClient.expect(diff, "id")

    job = stack_state.latest_landed_jobs.get(revision_id)

    if job is None:
        return None

    revision_to_diff_id = landed_diff_ids(job)
    only_revision = len(revision_to_diff_id) == 1
    if job.revision_to_diff_id:
        legacy_data = {
            int(legacy_revision_id): int(legacy_diff_id)
            for legacy_revision_id, legacy_diff_id in job.revision_to_diff_id.items()
        }
        revision_to_diff_id.update(legacy_data)
    landed_diff_id = revision_to_diff_id[revision_id]
    same = diff_id == landed_diff_id

    return (
        "Already landed with {is_same_string} diff ({landed_diff_id}), "
        "pushed {push_string} {commit_sha}.".format(
            is_same_string=("the same" if same else "an older"),
            landed_diff_id=landed_diff_id,
            push_string=("as" if only_revision else "with new tip"),
            commit_sha=job.landed_commit_id,
        )
    )


@RevisionWarningCheck("Is not Accepted.")
def warning_not_accepted(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    status = PhabricatorRevisionStatus.from_status(
        PhabricatorClient.expect(revision, "fields", "status", "value")
    )
    if status is PhabricatorRevisionStatus.ACCEPTED:
        return None

    return status.output_name


@RevisionWarningCheck("No reviewer has accepted the current diff.")
def warning_reviews_not_current(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    for reviewer in stack_state.reviewers[revision["phid"]].values():
        extra = calculate_review_extra_state(
            diff["phid"], reviewer["status"], reviewer["diffPHID"]
        )

        if (
            reviewer["status"] == ReviewerStatus.ACCEPTED
            and not extra["for_other_diff"]
        ):
            return None

    return "Has no accepted review on the current diff."


@RevisionWarningCheck(
    "Is a secure revision and should follow the Security Bug Approval Process."
)
def warning_revision_secure(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    if stack_state.secure_project_phid is None:
        return None

    if not revision_is_secure(revision, stack_state.secure_project_phid):
        return None

    return (
        "This revision is tied to a secure bug. Ensure that you are following the "
        "Security Bug Approval Process guidelines before landing this changeset."
    )


def status_flag_prefix_for_revision(
    revision: dict, stack_state: StackAssessmentState
) -> str:
    """Return the status-flag prefix configured on the revision's target repo.

    An empty string means the security status-flag check is disabled for that repo
    (or the repo is unknown). Only repos with a `status_flag_prefix` set (e.g.
    Firefox repos with `cf_status_firefox`) are subject to it.
    """
    repo = stack_state.get_repo_for_revision(revision)
    return repo.status_flag_prefix if repo else ""


@RevisionWarningCheck("Security bug status flags could not be verified in Bugzilla.")
def warning_security_bug_status_flags_unverified(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Warn when status flags cannot be verified for a secure revision.

    When `blocker_security_bug_status_flags` cannot run — because BMO was
    unavailable, or because the referenced bug was absent from the BMO response
    (e.g. a restricted bug Lando's key cannot read) — we degrade to an
    acknowledgeable warning rather than silently allowing the landing.

    Scoped to repos requiring status flags and to secure revisions.
    """
    if not status_flag_prefix_for_revision(revision, stack_state):
        return None

    if stack_state.secure_project_phid is None or not revision_is_secure(
        revision, stack_state.secure_project_phid
    ):
        return None

    bug_id = get_bugzilla_bug(revision)
    if bug_id is None:
        return None

    if stack_state.bugs_by_id is not None and bug_id in stack_state.bugs_by_id:
        return None

    return unverified_status_flags_message([bug_id])


@RevisionWarningCheck("Revision is missing a Testing Policy Project Tag.")
def warning_revision_missing_testing_tag(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    if not stack_state.testing_tag_project_phids:
        return None

    repo_phid = PhabricatorClient.expect(revision, "fields", "repositoryPHID")
    repo = stack_state.stack_data.repositories[repo_phid]
    if not revision_needs_testing_tag(
        revision,
        repo,
        stack_state.testing_tag_project_phids,
        stack_state.testing_policy_phid,
    ):
        return None

    return (
        "This revision does not specify a testing tag. Please add one before landing."
    )


@RevisionWarningCheck("Revision has a diff warning.", True)
def warning_diff_warning(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> list[str] | None:
    return stack_state.active_diff_warnings.get((revision["id"], diff["id"]))


@RevisionWarningCheck("Revision is marked as WIP.")
def warning_wip_commit_message(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    title = PhabricatorClient.expect(revision, "fields", "title")
    if title.lower().startswith("wip:"):
        return "This revision is marked as a WIP. Please remove `WIP:` before landing."


@RevisionWarningCheck("Revision has unresolved comments.")
def warning_unresolved_comments(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    if revision["phid"] in stack_state.revisions_with_unresolved_comments:
        return "Revision has unresolved comments."


@RevisionWarningCheck("Revision has multiple authors.")
def warning_multiple_authors(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Warn the landing user when a revision has updates from multiple authors.

    Diffs authored by a disallowed author (e.g. Hackbot) are ignored: their author
    is rewritten before landing (see `warning_diff_author_is_hackbot`), so a bot
    updating an engineer's revision does not make it a multi-author revision.
    """
    revision_phid = PhabricatorClient.expect(revision, "phid")

    # Get the author PHID for each diff associated with this revision.
    author_phids = {
        PhabricatorClient.expect(diff, "fields", "authorPHID")
        for diff in stack_state.stack_data.diffs.values()
        if PhabricatorClient.expect(diff, "fields", "revisionPHID") == revision_phid
        and not diff_has_disallowed_author(diff)
    }

    if len(author_phids) > 1:
        author_usernames = sorted(
            reviewer_identity(
                author_phid, stack_state.users, stack_state.projects
            ).identifier
            for author_phid in author_phids
        )
        return f"Revision has multiple authors: {', '.join(author_usernames)}."


@RevisionWarningCheck("Phabricator has detected a merge conflict.")
def warning_merge_conflict(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Warn when Phabricator found the patch conflicts with the target branch.

    Phabricator merges a revision along with every open ancestor, so the verdict
    on a revision answers whether that revision *and its parents* can land. Only
    the tip of the requested landing path asks that question, so checking any
    other revision would warn about a landing nobody requested.
    """
    if PhabricatorClient.expect(revision, "phid") != stack_state.landing_path_tip_phid:
        return None

    merge_conflict_status = MergeConflictStatus.from_revision(revision)
    if not merge_conflict_status or not merge_conflict_status.has_merge_conflict:
        return None

    message = (
        "Phabricator has detected a merge conflict: this landing does not apply "
        "cleanly to the target branch. Rebase onto the latest changes before "
        "landing."
    )

    if description := merge_conflict_status.describe_check():
        message = f"{message} {description}"

    if merge_conflict_status.reason:
        message = f"{message} {merge_conflict_status.reason}"

    if merge_conflict_status.is_stale:
        message = (
            f"{message} This check ran against an earlier diff and may no longer apply."
        )

    return message


def blocker_user_no_auth0_email(
    stack_state: StackAssessmentState,
) -> str | None:
    """Check the user has a proper auth0 email."""
    if not stack_state.landing_assessment:
        return None

    return (
        None
        if stack_state.landing_assessment.lando_user.email
        else ("You do not have a Mozilla verified email address.")
    )


def blocker_user_scm_level(
    revision: dict,
    diff: dict,
    stack_state: StackAssessmentState,
) -> str | None:
    """Check the user has the scm level required for this repository."""
    if not stack_state.landing_assessment:
        return None

    repo_phid = PhabricatorClient.expect(revision, "fields", "repositoryPHID")
    landing_repo = stack_state.landable_repos.get(repo_phid)
    if not landing_repo:
        return "Landing repository is missing for this landing."

    lando_user = stack_state.landing_assessment.lando_user

    required_permission = landing_repo.required_permission

    if landing_repo.user_can_push(lando_user):
        return None

    return (
        "You have insufficient permissions to land or your access has expired. "
        + f"{required_permission} is required. See the FAQ for help."
    )


def blocker_latest_diffs(
    revision: dict,
    diff: dict,
    stack_state: StackAssessmentState,
) -> str | None:
    if not stack_state.landing_assessment:
        # If no revision/diff mapping is specified, we don't need to check for the
        # latest diff in the landing request.
        return None

    revision_phid = revision["phid"]
    latest_diff_phid = PhabricatorClient.expect(revision, "fields", "diffPHID")
    latest_diff_id = PhabricatorClient.expect(
        stack_state.stack_data.diffs[latest_diff_phid], "id"
    )

    revision_to_diff_id = dict(stack_state.landing_assessment.landing_path_by_phid)

    if latest_diff_id != revision_to_diff_id.get(revision_phid):
        return "A requested diff is not the latest."


def blocker_landing_already_requested(
    stack_state: StackAssessmentState,
) -> str | None:
    # Check if there is already a landing for something in the stack.
    existing_jobs = (
        LandingJob.revisions_query(
            [
                PhabricatorClient.expect(revision, "id")
                for revision in stack_state.stack_data.revisions.values()
            ]
        )
        .filter(
            status__in=(
                (
                    JobStatus.CREATED,
                    JobStatus.SUBMITTED,
                    JobStatus.DEFERRED,
                    JobStatus.IN_PROGRESS,
                    None,
                )
            )
        )
        .first()
    )
    if existing_jobs is not None:
        return "A landing for revisions in this stack is already in progress."


def blocker_stack_landing_path_valid(
    stack_state: StackAssessmentState,
) -> str | None:
    """Assert the landing path is an actual path in the stack.

    Enforce the provided landing path is an actual path within the stack.
    """
    if not stack_state.landing_assessment:
        # If no revision path is specified, we don't need to check if the path is landable.
        return None

    # Check that the provided path is a valid path in the landable stack.
    revision_path = [
        revision_phid
        for revision_phid, diff_id in stack_state.landing_assessment.landing_path_by_phid
    ]
    if not nx.is_simple_path(stack_state.landable_stack, revision_path):
        return "The requested set of revisions is not a valid stack."


def blocker_stack_landing_path_landable(
    stack_state: StackAssessmentState,
) -> str | None:
    """Assert the landing path is landable."""
    if not stack_state.landing_assessment:
        return None

    # Check that the provided path is a valid path in the landable stack.
    revision_path = [
        revision_phid
        for revision_phid, diff_id in stack_state.landing_assessment.landing_path_by_phid
    ]
    landable_paths = stack_state.landable_stack.landable_paths()
    if not landable_paths or not any(
        revision_path == path[: len(revision_path)] for path in landable_paths
    ):
        return "The requested set of revisions are not landable."


def blocker_open_parents(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    phid = revision["phid"]
    parents = stack_state.stack.predecessors(phid)
    open_parents = {p for p in parents if not stack_state.statuses[p].closed}
    if not open_parents:
        return None

    if len(open_parents) > 1:
        return "Depends on multiple open parents."

    for parent in open_parents:
        if parent not in stack_state.landable_stack:
            return "Depends on D{} which is open and blocked.".format(
                PhabricatorClient.expect(stack_state.stack_data.revisions[parent], "id")
            )

    parent = open_parents.pop()
    if (
        stack_state.stack_data.revisions[phid]["fields"]["repositoryPHID"]
        != stack_state.stack_data.revisions[parent]["fields"]["repositoryPHID"]
    ):
        return "Depends on D{} which is open and has a different repository.".format(
            stack_state.stack_data.revisions[parent]["id"]
        )


def blocker_unsupported_repo(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    repo = PhabricatorClient.expect(revision, "fields", "repositoryPHID")
    if not repo:
        return (
            "Revision's repository unset. Specify a target using"
            '"Edit revision" in Phabricator'
        )

    if repo not in stack_state.landable_repos:
        return "Repository is not supported by Lando."


def blocker_closed_revisions(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    phid = revision["phid"]
    if stack_state.statuses[phid].closed:
        return "Revision is closed."


def blocker_open_ancestor(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    if revision["phid"] not in stack_state.landable_stack:
        return "Has an open ancestor revision that is blocked."


def blocker_author_planned_changes(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    status = PhabricatorRevisionStatus.from_status(
        PhabricatorClient.expect(revision, "fields", "status", "value")
    )
    if status is not PhabricatorRevisionStatus.CHANGES_PLANNED:
        return None

    return "The author has indicated they are planning changes to this revision."


def blocker_uplift_approval(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Check that Release Managers group approved a revision"""
    local_repo = stack_state.get_repo_for_revision(revision)

    # Check if this repository needs an approval from relman.
    if not local_repo or not local_repo.approval_required:
        return None

    # Check that relman approval was requested and that the
    # approval was granted.
    reviewers = get_collated_reviewers(revision)
    relman_review = reviewers.get(stack_state.relman_group_phid)
    if relman_review is None or relman_review["status"] != ReviewerStatus.ACCEPTED:
        return (
            "The release-managers group did not accept the stack: "
            "you need to wait for a group approval from release-managers, "
            "or request a new review."
        )

    return None


def blocker_ai_change_not_approved(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Check that an AI change in the revision was approved on Phabricator.

    Phabricator reports the approval state. A revision Lando knows holds Hackbot's
    resolution is blocked even without a request, so a lost request can't let it land.
    """
    ai_change = revision["fields"].get("aiChange") or {}
    status = ai_change.get("status", "none")

    if status == "pending" and ai_change.get("kind") == "merge-conflict":
        return (
            "Hackbot resolved a merge conflict in this revision. Check the "
            'resolution, then use "Approve AI Change" on Phabricator.'
        )

    if status == "pending":
        return (
            "This revision has an AI change waiting for approval. Check it, then "
            'use "Approve AI Change" on Phabricator.'
        )

    is_hackbot_resolution = (
        revision["id"] in stack_state.hackbot_resolution_revision_ids
    )
    if status == "none" and is_hackbot_resolution:
        return (
            "Hackbot resolved a merge conflict in this revision, but Lando could "
            "not request approval of the resolution on Phabricator."
        )

    return None


def blocker_revision_data_classification(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Check that the `needs-data-classification` tag is not present on a revision."""
    if revision_has_needs_data_classification_tag(
        revision, stack_state.data_policy_review_phid
    ):
        return (
            "Revision makes changes to data collection and "
            "should have its data classification assessed before landing. "
            "See the Herald comment on your revision."
        )


def blocker_single_landing_repo(
    stack_state: StackAssessmentState,
) -> str | None:
    """Assert that a landing request has a single landing repository."""
    if not stack_state.landing_assessment:
        return None

    repo_phid = None
    for revision, _diff in stack_state.landing_assessment.to_land:
        revision_repo_phid = PhabricatorClient.expect(
            revision, "fields", "repositoryPHID"
        )
        if not repo_phid:
            repo_phid = revision_repo_phid
            continue

        if revision_repo_phid != repo_phid:
            return "Landing path contains multiple repositories."

    if not repo_phid:
        return "Landing path has no repository specified."

    if repo_phid not in stack_state.landable_repos:
        return "Landing repository is not supported by Lando."

    # If the landing repo on the current revision is set as a legacy repo
    # of another repo, then change the landing repo to match the target.
    set_repo = stack_state.landable_repos[repo_phid]
    stack_state.landing_assessment.landing_repo = (
        set_repo if not set_repo.is_legacy else set_repo.new_target
    )


def blocker_prevent_nsprnss_files(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Block revisions which contain changes to the NSS or security directories."""
    diff_id = PhabricatorClient.expect(diff, "id")
    parsed_diff = stack_state.parsed_diffs[diff_id]

    # `Prevent[NSPR|NSS]Check` only requires inspecting the diff and the commit message.
    title = PhabricatorClient.expect(revision, "fields", "title")
    diff_assessor = DiffAssessor(parsed_diff=parsed_diff, commit_message=title)

    if issues := diff_assessor.run_diff_checks([PreventNSPRCheck, PreventNSSCheck]):
        return issues[0]


def blocker_prevent_dot_github(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Block revisions which contain changes to the GitHub workflows directory."""
    repo_phid = PhabricatorClient.expect(revision, "fields", "repositoryPHID")
    repo = stack_state.landable_repos.get(repo_phid)
    if not repo:
        return None

    # Match the landing worker, which only runs hooks enabled on the target repo.
    landing_repo = repo.new_target if repo.is_legacy else repo
    if (
        not landing_repo.hooks_enabled
        or PreventDotGithubCheck.name() not in landing_repo.hooks
    ):
        return None

    diff_id = PhabricatorClient.expect(diff, "id")
    parsed_diff = stack_state.parsed_diffs[diff_id]

    # `PreventDotGithubCheck` only requires inspecting the diff and the commit message.
    title = PhabricatorClient.expect(revision, "fields", "title")
    diff_assessor = DiffAssessor(parsed_diff=parsed_diff, commit_message=title)

    if issues := diff_assessor.run_diff_checks([PreventDotGithubCheck]):
        return issues[0]


def blocker_prevent_submodules(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Block revisions which manipulate submodules."""
    diff_id = PhabricatorClient.expect(diff, "id")
    parsed_diff = stack_state.parsed_diffs[diff_id]

    # `PreventSubmodulesCheck` only requires inspecting the diff.
    diff_assessor = DiffAssessor(parsed_diff=parsed_diff)

    if issues := diff_assessor.run_diff_checks([PreventSubmodulesCheck]):
        return issues[0]


def blocker_prevent_symlinks(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Assert a revision does not add a symlink to the repo."""
    diff_id = PhabricatorClient.expect(diff, "id")
    parsed_diff = stack_state.parsed_diffs[diff_id]

    diff_assessor = DiffAssessor(parsed_diff=parsed_diff)

    if issues := diff_assessor.run_diff_checks([PreventSymlinksCheck]):
        return issues[0]


def blocker_try_task_config(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Block revisions which contain the `try_task_config.json` file."""
    diff_id = PhabricatorClient.expect(diff, "id")
    parsed_diff = stack_state.parsed_diffs[diff_id]

    # `TryTaskConfigCheck` only requires inspecting the diff.
    diff_assessor = DiffAssessor(parsed_diff=parsed_diff)

    if issues := diff_assessor.run_diff_checks([TryTaskConfigCheck]):
        return issues[0]


def blocker_security_bug_status_flags(
    revision: dict, diff: dict, stack_state: StackAssessmentState
) -> str | None:
    """Block sec-critical/sec-high revisions whose status flags are unset.

    Scoped to repos with a `status_flag_prefix` configured. When BMO data was
    unavailable, or the bug was absent from the response, this returns `None` and
    defers to `warning_security_bug_status_flags_unverified`.
    """
    prefix = status_flag_prefix_for_revision(revision, stack_state)
    if not prefix:
        return None

    if stack_state.bugs_by_id is None:
        # BMO data was unavailable; the warning check handles this.
        return None

    bug_id = get_bugzilla_bug(revision)
    if bug_id is None:
        return None

    bug = stack_state.bugs_by_id.get(bug_id)
    if bug is None:
        # Bug absent from the BMO response; the warning check handles this.
        return None

    keyword = security_keyword(bug)
    if keyword is None:
        return None

    missing_flags = unset_status_flags(bug, prefix)
    if not missing_flags:
        return None

    return missing_status_flags_message(bug_id, keyword, missing_flags)


STACK_BLOCKER_CHECKS = [
    # This check needs to be first.
    blocker_stack_landing_path_valid,
    blocker_landing_already_requested,
    blocker_user_no_auth0_email,
    blocker_single_landing_repo,
]

REVISION_BLOCKER_CHECKS = [
    blocker_user_scm_level,
    blocker_unsupported_repo,
    blocker_open_parents,
    blocker_closed_revisions,
    blocker_latest_diffs,
    blocker_author_planned_changes,
    blocker_diff_author_is_known,
    blocker_uplift_approval,
    blocker_ai_change_not_approved,
    blocker_revision_data_classification,
    # Diff-based checks.
    blocker_prevent_symlinks,
    blocker_try_task_config,
    blocker_prevent_submodules,
    blocker_prevent_nsprnss_files,
    blocker_prevent_dot_github,
    blocker_security_bug_status_flags,
    # This check needs to be last.
    blocker_open_ancestor,
]

WARNING_CHECKS = [
    warning_blocking_reviews,
    warning_previously_landed,
    warning_not_accepted,
    warning_reviews_not_current,
    warning_revision_secure,
    warning_revision_missing_testing_tag,
    warning_diff_warning,
    warning_wip_commit_message,
    warning_unresolved_comments,
    warning_multiple_authors,
    warning_diff_author_is_hackbot,
    warning_merge_conflict,
    warning_security_bug_status_flags_unverified,
]


@marker("run_landing_checks")
def run_landing_checks(
    stack_state: StackAssessmentState, run_warning_checks: bool = True
) -> StackAssessment:
    """Build a `StackAssessment` by running landing checks.

    Run each landing check and append the result to the `StackAssessment`.
    There are three categories of checks:
        - `stack_blockers` are checks that inspect the entire state of the stack, and
          will block landing the stack if the check does not pass.
        - `revision_blockers` are checks that inspect each individual revision and diff
          pair, and will block landing the revision if the check does not pass.
        - `revision_warnings` are checks that inspect each individual revision and diff
          pair, and will present a warning that must be acknowledged to land if the
          check does not pass.

    Each type of check takes the `StackAssessmentState` object, and the revision-level
    blockers and warnings also take each `(revision, diff)` pair as arguments. Checks return
    `None` on success, and a string reason explaining what went wrong in the check on error.
    """
    assessment = StackAssessment()

    # Run stack-level blocker checks.
    for block in STACK_BLOCKER_CHECKS:
        with marker(block.__name__):
            reason = block(stack_state=stack_state)
        if reason:
            assessment.blockers.append(reason)

    # Get the appropriate list of pairs to run checks against.
    revision_check_pairs = stack_state.revision_check_pairs()
    assessment_blocking_phids = stack_state.assessment_blocking_pairs()

    # Run revision-level blockers checks.
    for revision, diff in revision_check_pairs:
        phid = revision["phid"]
        for block in REVISION_BLOCKER_CHECKS:
            with marker(block.__name__, f"D{revision['id']}"):
                reason = block(
                    revision=revision,
                    diff=diff,
                    stack_state=stack_state,
                )

            # Without a reason for blocking, move to the next check.
            if not reason:
                continue

            # If the checked revision should block a landing, add the reason
            # to the assessment.
            if phid in assessment_blocking_phids:
                assessment.blockers.append(reason)

            # Remove the node from the landable stack.
            if phid is not None and phid in stack_state.landable_stack:
                stack_state.landable_stack.remove_node(phid)
                stack_state.stack.nodes[phid]["blocked"].append(reason)

    # Run revision-level warning checks.
    warning_checks = WARNING_CHECKS if run_warning_checks else []
    for revision, diff in revision_check_pairs:
        phid = revision["phid"]
        for check in warning_checks:
            with marker(check.__name__, f"D{revision['id']}"):
                reason = check(revision=revision, diff=diff, stack_state=stack_state)

            # Without a reason for warning, move to the next check.
            if not reason:
                continue

            # Add the warning to the assessment warnings if the PHID
            # should block landings.
            if phid in assessment_blocking_phids:
                assessment.warnings.append(reason)

    # Run check to assert landing path is valid.
    if reason := blocker_stack_landing_path_landable(stack_state=stack_state):
        assessment.blockers.append(reason)

    return assessment


@marker("get_raw_diff_by_id", "{diff_id}")
def get_raw_diff_by_id(phab: PhabricatorClient, diff_id: int) -> str:
    """Get a `differential.rawdiff` response for the given diff ID.

    Handles retrieving and setting responses from Phabricator in the cache.
    """
    # Check for data in the cache.
    cache_key = f"raw_diff_{diff_id}"
    if cache.has_key(cache_key):
        return cache.get(cache_key)

    # Request data from Phabricator and set in the cache.
    raw_diff = phab.call_conduit("differential.getrawdiff", diffID=diff_id)

    cache.set(cache_key, raw_diff)
    return raw_diff


@marker("get_parsed_diffs")
def get_parsed_diffs(
    phab: PhabricatorClient, stack_data: RevisionData
) -> dict[int, dict]:
    """Return a mapping of diff PHID to `rs-parsepatch` parsed `diff --git` content."""
    raw_diffs = {}

    # Get the latest diffs for each revision.
    latest_diffs = [
        stack_data.diffs[phab.expect(revision, "fields", "diffPHID")]
        for revision in stack_data.revisions.values()
    ]

    for diff in latest_diffs:
        diff_id = phab.expect(diff, "id")

        raw_diffs[diff_id] = get_raw_diff_by_id(phab, diff_id)

    with marker("rs_parsepatch.get_diffs"):
        return {
            diff_id: rs_parsepatch.get_diffs(diff)
            for diff_id, diff in raw_diffs.items()
        }


@marker("fetch_bugs_for_stack")
def fetch_bugs_for_stack(
    stack_data: RevisionData, supported_repos: dict[str, Repo]
) -> dict[int, dict] | None:
    """Fetch BMO bug data for every bug referenced by the stack, keyed by bug id.

    Returns the mapping (empty if the stack references no bugs), or `None` if the
    fetch failed (`bmo.fetch_bugs` raised `BugFetchError`), in which case the
    security status-flag checks degrade to an acknowledgeable warning rather than
    500ing the stack page.

    Skips the BMO round-trip entirely when no repo targeted by the stack has a
    `status_flag_prefix` configured (e.g. Thunderbird/NSS), so those assessments
    don't pay for an uncached BMO request.
    """
    requires_status_flags = False
    for revision in stack_data.revisions.values():
        repo_phid = PhabricatorClient.expect(revision, "fields", "repositoryPHID")
        phab_repo = stack_data.repositories.get(repo_phid)
        if not phab_repo:
            continue
        repo = supported_repos.get(phab_repo["fields"]["shortName"])
        if repo and repo.status_flag_prefix:
            requires_status_flags = True
            break

    if not requires_status_flags:
        return {}

    bug_ids = {
        bug_id
        for revision in stack_data.revisions.values()
        if (bug_id := get_bugzilla_bug(revision)) is not None
    }
    try:
        return fetch_bugs(bug_ids)
    except BugFetchError:
        return None


@marker("build_stack_assessment_state")
def build_stack_assessment_state(
    phab: PhabricatorClient,
    supported_repos: dict[str, Repo],
    stack_data: RevisionData,
    stack: RevisionStack,
    relman_group_phid: str,
    data_policy_review_phid: str,
    landing_assessment: LandingAssessmentState | None = None,
) -> StackAssessmentState:
    """Given the required state information for a stack, build a `StackAssessmentState`"""
    landable_repos = get_landable_repos_for_revision_data(stack_data, supported_repos)

    # Retrieve and parse diffs from Phabricator.
    parsed_diffs = get_parsed_diffs(phab, stack_data)

    involved_phids = set()
    reviewers = {}
    for revision in stack_data.revisions.values():
        revision_diffs = get_diffs_for_revision(revision, stack_data.diffs)
        involved_phids.update(gather_involved_phids(revision, revision_diffs))
        reviewers[revision["phid"]] = get_collated_reviewers(revision)

    # Get more Phabricator data.
    involved_phids = list(involved_phids)

    users = user_search(phab, involved_phids)
    projects = project_search(phab, involved_phids)

    secure_project_phid = get_secure_project_phid(phab)
    testing_tag_project_phids = get_testing_tag_project_phids(phab)
    testing_policy_phid = get_testing_policy_phid(phab)

    bugs_by_id = fetch_bugs_for_stack(stack_data, supported_repos)

    stack_state = StackAssessmentState.from_assessment(
        phab=phab,
        stack_data=stack_data,
        stack=stack,
        parsed_diffs=parsed_diffs,
        landable_repos=landable_repos,
        supported_repos=supported_repos,
        reviewers=reviewers,
        users=users,
        projects=projects,
        data_policy_review_phid=data_policy_review_phid,
        relman_group_phid=relman_group_phid,
        secure_project_phid=secure_project_phid,
        testing_tag_project_phids=testing_tag_project_phids,
        testing_policy_phid=testing_policy_phid,
        bugs_by_id=bugs_by_id,
        landing_assessment=landing_assessment,
    )
    return stack_state


def convert_path_id_to_phid(
    landing_path: list[tuple[int, int]], stack_data: RevisionData
) -> list[tuple[str, int]]:
    """Convert a landing path list into a mapping of PHIDs to `int` diff IDs."""
    mapping = {
        PhabricatorClient.expect(r, "id"): PhabricatorClient.expect(r, "phid")
        for r in stack_data.revisions.values()
    }
    try:
        mapped = [
            (mapping[revision_id], diff_id) for revision_id, diff_id in landing_path
        ]
    except IndexError:
        raise LegacyAPIException(400, "The provided stack_data is not valid.")

    return mapped
