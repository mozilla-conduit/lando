import logging
import urllib.parse
from typing import Any

import kombu
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from lando.api.legacy.commit_message import format_commit_message
from lando.api.legacy.projects import (
    CHECKIN_PROJ_SLUG,
    RELMAN_PROJECT_SLUG,
    get_checkin_project_phid,
    get_data_policy_review_phid,
    get_project_phid,
    get_release_managers,
    get_sec_approval_project_phid,
    get_tick_tock_project_phid,
    project_phid_cache_key,
)
from lando.api.legacy.reviews import (
    approvals_for_commit_message,
    get_approved_by_ids,
    get_collated_reviewers,
    reviewers_for_commit_message,
)
from lando.api.legacy.revisions import (
    find_title_and_summary_for_landing,
    get_bugzilla_bug,
    revision_is_secure,
    revision_is_tick_tock,
    save_revision_from_raw_diff,
)
from lando.api.legacy.stacks import (
    REVISION_ATTACHMENTS,
    RevisionStack,
    StackNotFound,
    build_stack_graph,
    fetch_stack,
    get_raw_diffs,
    request_extended_revision_data,
    single_revision,
)
from lando.api.legacy.transplants import (
    LandingAssessmentState,
    StackAssessment,
    StackAssessmentState,
    build_stack_assessment_state,
    run_landing_checks,
)
from lando.api.legacy.validation import (
    parse_landing_path,
)
from lando.main.models import (
    SHIPPING,
    JobStatus,
    LandingJob,
    Repo,
    Revision,
    add_revisions_to_job,
)
from lando.main.support import LegacyAPIException, diff_has_disallowed_author
from lando.utils.cache import uncached_reads
from lando.utils.phabricator import PhabricatorClient
from lando.utils.profiling import marker
from lando.utils.tasks import admin_remove_phab_project

logger = logging.getLogger(__name__)


def _parse_transplant_request(data: dict) -> dict:
    """Extract confirmation token, flags, and the landing path from provided data.

    Args
        data (dict): A dictionary representing the transplant request.

    Returns:
        dict: A dictionary containing the landing path, confirmation token and flags.
    """
    landing_path = parse_landing_path(data["landing_path"])

    if not landing_path:
        error_message = "A non empty landing_path is required."
        raise LegacyAPIException(400, error_message)

    flags = data.get("flags", [])

    # Confirmation token is optional. Convert usage of an empty
    # string to None as well to make using the API easier.
    confirmation_token = data.get("confirmation_token") or None

    return {
        "landing_path": landing_path,
        "confirmation_token": confirmation_token,
        "flags": flags,
        "do_not_submit": bool(data.get("do_not_submit")),
    }


def _choose_middle_revision_from_path(path: list[tuple[int, int]]) -> int:
    if not path:
        raise ValueError("path must not be empty")

    # For even length we want to choose the greater index
    # of the two middle items, so doing floor division by 2
    # on the length, rather than max index, will give us the
    # desired index.
    return path[len(path) // 2][0]


def _get_middle_revision_from_landing_path(
    phab: PhabricatorClient, landing_path: list[tuple[int, int]]
) -> dict:
    """Return the middle (or only) revision from the landing path."""
    a_revision_id = _choose_middle_revision_from_path(landing_path)
    revision = phab.call_conduit(
        "differential.revision.search",
        constraints={"ids": [a_revision_id]},
        attachments=REVISION_ATTACHMENTS,
    )
    revision = phab.single(revision, "data", none_when_empty=True)
    if revision is None:
        raise LegacyAPIException(404, "Stack Not Found")
    return revision


def has_tick_tock_revision(
    phab: PhabricatorClient, revisions: list[dict], secure_project_phid: str | None
) -> bool:
    """Return whether any of `revisions` is a secure revision tagged tick-tock."""
    tick_tock_phid = get_tick_tock_project_phid(phab)
    if tick_tock_phid is None:
        raise Exception("Could not find `#tick-tock` project on Phabricator.")
    if secure_project_phid is None:
        raise Exception("Could not find `#secure-revision` project on Phabricator.")
    return any(
        revision_is_tick_tock(revision, secure_project_phid, tick_tock_phid)
        for revision in revisions
    )


@marker("transplants.dryrun")
def dryrun(phab: PhabricatorClient, user: User, data: dict) -> dict[str, Any]:
    """Perform a dryrun of a landing to check for warnings and blockers."""
    landing_path = _parse_transplant_request(data)["landing_path"]

    release_managers = get_release_managers(phab)
    if not release_managers:
        raise Exception("Could not find `#release-managers` project on Phabricator.")

    data_policy_review_phid = get_data_policy_review_phid(phab)
    if not data_policy_review_phid:
        raise Exception(
            "Could not find `#needs-data-classification` project on Phabricator."
        )

    supported_repos = Repo.get_mapping()

    relman_group_phid = phab.expect(release_managers, "phid")
    revision = _get_middle_revision_from_landing_path(phab, landing_path)
    nodes, edges = build_stack_graph(revision)
    stack_data = request_extended_revision_data(
        phab, list(nodes), revisions=single_revision(nodes, revision)
    )
    stack = RevisionStack(set(stack_data.revisions.keys()), edges)
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        stack_data,
        stack,
        relman_group_phid,
        data_policy_review_phid,
    )
    return dryrun_from_state(stack_state, user, data)


@marker("transplants.dryrun_from_state")
def dryrun_from_state(
    stack_state: StackAssessmentState, user: User, data: dict
) -> dict[str, Any]:
    """Perform a dryrun of a landing using an already assessed stack."""
    landing_path = _parse_transplant_request(data)["landing_path"]
    landing_assessment = LandingAssessmentState.from_landing_path(
        landing_path, stack_state.stack_data, user
    )
    assessment = run_landing_checks(stack_state.for_landing(landing_assessment))

    # NOTE: we should switch to returning the `StackAssessment` directly.
    result = assessment.to_dict()
    result["tick_tock"] = has_tick_tock_revision(
        stack_state.phab,
        [revision for revision, _diff in landing_assessment.to_land],
        stack_state.secure_project_phid,
    )
    return result


@uncached_reads()
def post(phab: PhabricatorClient, user: User, data: dict) -> tuple[dict[str, int], int]:
    """Submit a landing request."""
    parsed_transplant_request = _parse_transplant_request(data)
    confirmation_token = parsed_transplant_request["confirmation_token"]
    flags = parsed_transplant_request["flags"]
    landing_path = parsed_transplant_request["landing_path"]

    extra_job_options = {}

    logger.info(
        "transplant requested by user",
        extra={
            "has_confirmation_token": confirmation_token is not None,
            "landing_path": str(landing_path),
            "flags": flags,
        },
    )

    relman_group_phid = get_project_phid(RELMAN_PROJECT_SLUG, phab)
    if not relman_group_phid:
        raise Exception("Could not find `#release-managers` project on Phabricator.")

    data_policy_review_phid = get_data_policy_review_phid(phab)
    if not data_policy_review_phid:
        raise Exception(
            "Could not find `#needs-data-classification` project on Phabricator."
        )

    supported_repos = Repo.get_mapping()

    try:
        stack_data, edges = fetch_stack(phab, landing_path[-1][0])
    except StackNotFound:
        raise LegacyAPIException(404, "Stack Not Found")
    stack = RevisionStack(set(stack_data.revisions.keys()), edges)

    landing_assessment = LandingAssessmentState.from_landing_path(
        landing_path, stack_data, user
    )
    stack_state = build_stack_assessment_state(
        phab,
        supported_repos,
        stack_data,
        stack,
        relman_group_phid,
        data_policy_review_phid,
        landing_assessment=landing_assessment,
    )
    assessment = run_landing_checks(stack_state)
    to_land, landing_repo = (
        landing_assessment.to_land,
        landing_assessment.landing_repo,
    )

    assessment.raise_if_blocked_or_unacknowledged(confirmation_token)

    if not all((to_land, landing_repo, stack_data)):
        raise ValueError(
            "One or more values missing in access transplant request: "
            f"{to_land}, {landing_repo}, {stack_data}"
        )

    allowed_flags = [f[0] for f in landing_repo.commit_flags]
    invalid_flags = set(flags) - set(allowed_flags)
    if invalid_flags:
        error_message = (
            f"Flags must be one or more of {allowed_flags}; {invalid_flags} provided."
        )
        raise LegacyAPIException(400, error_message)

    if SHIPPING[0] in flags:
        extra_job_options["priority"] = 5

    mailbox = data.get("mailbox", None)
    has_disallowed_author_diffs = any(
        diff_has_disallowed_author(diff) for revision, diff in to_land
    )
    if (has_disallowed_author_diffs and not mailbox) or (
        not has_disallowed_author_diffs and mailbox
    ):
        # TODO: it would be more ideal if this is a validation error, however, we do not have the
        # necessary information at the time of form submission to determine this without performing
        # additional redundant processing outside the form.
        raise LegacyAPIException(
            400,
            "Mailbox values should be present if and only if disallowed authors are present.",
        )

    if assessment.warnings:
        # Log any warnings that were acknowledged, for auditing.
        logger.info(
            "Transplant with acknowledged warnings is being requested",
            extra={
                "landing_path": str(landing_path),
                "warnings": [
                    {
                        "display": w.display,
                        "revision_id": w.revision_id,
                        "details": w.details,
                    }
                    for w in assessment.warnings
                ],
            },
        )

    revisions = [r[0] for r in to_land]

    do_not_submit = parsed_transplant_request["do_not_submit"]
    if do_not_submit and not has_tick_tock_revision(
        phab, revisions, stack_state.secure_project_phid
    ):
        raise LegacyAPIException(
            400,
            "Only secure revisions tagged tick-tock can be queued for the security team.",
        )

    # Reuse the users, projects and secure project PHID fetched while building
    # the assessment state, which cover every revision in the stack.
    users = stack_state.users
    projects = stack_state.projects
    secure_project_phid = stack_state.secure_project_phid

    # Take note of any revisions that the checkin project tag must be
    # removed from.
    checkin_phid = get_checkin_project_phid(phab)
    checkin_revision_phids = [
        r["phid"]
        for r in revisions
        if checkin_phid in phab.expect(r, "attachments", "projects", "projectPHIDs")
    ]

    sec_approval_project_phid = get_sec_approval_project_phid(phab)
    relman_phids = set()
    if landing_repo.approval_required:
        release_managers = get_release_managers(phab)
        if phab.expect(release_managers, "phid") != relman_group_phid:
            cache.delete(project_phid_cache_key(RELMAN_PROJECT_SLUG))
            raise Exception("The `#release-managers` project changed on Phabricator.")
        relman_phids = {
            member["phid"]
            for member in release_managers["attachments"]["members"]["members"]
        }

    approved_by = get_approved_by_ids(
        phab,
        {
            PhabricatorClient.expect(revision, "id"): PhabricatorClient.expect(
                revision, "attachments", "reviewers", "reviewers"
            )
            for revision, _diff in to_land
        },
    )
    raw_diffs = get_raw_diffs(
        phab, [PhabricatorClient.expect(diff, "id") for _revision, diff in to_land]
    )

    # Build the patches to land.
    patches = []
    for revision, diff in to_land:
        reviewers = get_collated_reviewers(revision)
        accepted_reviewers = reviewers_for_commit_message(
            reviewers, users, projects, sec_approval_project_phid
        )

        # Find RelMan reviews for rewriting to `a=<reviewer>`.
        if landing_repo.approval_required:
            accepted_reviewers, approval_reviewers = approvals_for_commit_message(
                reviewers, users, projects, relman_phids, accepted_reviewers
            )
        else:
            approval_reviewers = []

        secure = revision_is_secure(revision, secure_project_phid)
        commit_description = find_title_and_summary_for_landing(phab, revision, secure)

        commit_message = format_commit_message(
            commit_description.title,
            get_bugzilla_bug(revision),
            accepted_reviewers,
            approval_reviewers,
            commit_description.summary,
            urllib.parse.urljoin(
                settings.PHABRICATOR_URL, "D{}".format(revision["id"])
            ),
            flags,
        )[1]

        patches.append((revision, diff, commit_message))

    ldap_username = user.email

    submitted_assessment = StackAssessment(
        blockers=[
            "This stack was submitted for landing by another user at the same time."
        ]
    )
    stack_ids = [revision["id"] for revision, _diff in to_land]
    # The transaction holds the table lock until it commits, so a concurrent
    # request for the same stack waits here, then finds this job and is
    # rejected before it can overwrite the revisions this job lands.
    with transaction.atomic(), LandingJob.lock_table():
        if (
            LandingJob.revisions_query(stack_ids)
            .filter(
                status__in=(
                    [JobStatus.CREATED, JobStatus.SUBMITTED, JobStatus.IN_PROGRESS]
                )
            )
            .count()
            != 0
        ):
            submitted_assessment.raise_if_blocked_or_unacknowledged(None)

        lando_revisions = [
            save_revision_from_raw_diff(
                revision["id"],
                diff,
                commit_message,
                raw_diffs.pop(PhabricatorClient.expect(diff, "id")),
                mailbox=mailbox if diff_has_disallowed_author(diff) else None,
            )
            for revision, diff, commit_message in patches
        ]

        # Trigger a local transplant
        job = LandingJob(
            requester_email=ldap_username,
            target_repo=landing_repo,
            **extra_job_options,
        )
        job.save()
        add_revisions_to_job(lando_revisions, job)
        logger.info(f"Setting {approved_by} reviewer data on each revision.")
        now = timezone.now()
        for revision in lando_revisions:
            revision.data = {"approved_by": approved_by[revision.revision_id]}
            revision.updated_at = now
        Revision.objects.bulk_update(lando_revisions, ["data", "updated_at"])

        # Submit landing job.
        # Held jobs are landed later by the security team, so they stay CREATED.
        if not do_not_submit:
            job.status = JobStatus.SUBMITTED
        job.set_landed_revision_diffs()
        job.save()

    logger.info(f"New landing job {job.id} created for {landing_repo.tree} repo.")

    # Asynchronously remove the checkin project from any of the landing
    # revisions that had it.
    for r_phid in checkin_revision_phids:
        try:
            admin_remove_phab_project.apply_async(
                args=(r_phid, checkin_phid),
                kwargs={"comment": f"#{CHECKIN_PROJ_SLUG} handled, landing queued."},
            )
        except kombu.exceptions.OperationalError:
            # Best effort is acceptable here, Transplant *is* going to land
            # these changes so it's better to return properly from the request.
            pass

    return {"id": job.id}, 202
