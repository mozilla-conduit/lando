import logging
import urllib.parse
from typing import Any

from django.conf import settings
from django.http import Http404

from lando.api.legacy.commit_message import format_commit_message
from lando.api.legacy.projects import (
    RELMAN_PROJECT_SLUG,
    get_data_policy_review_phid,
    get_project_phid,
    get_release_managers,
    get_sec_approval_project_phid,
    prefetch_landing_check_project_phids,
)
from lando.api.legacy.reviews import (
    approvals_for_commit_message,
    get_collated_reviewers,
    reviewers_for_commit_message,
    serialize_reviewers,
)
from lando.api.legacy.revisions import (
    find_title_and_summary_for_display,
    get_bugzilla_bug,
    revision_is_secure,
    serialize_author,
    serialize_diff,
    serialize_status,
)
from lando.api.legacy.stacks import (
    REVISION_ATTACHMENTS,
    RevisionStack,
    build_stack_graph,
    request_extended_revision_data,
)
from lando.api.legacy.transplants import (
    StackAssessmentState,
    build_stack_assessment_state,
    run_landing_checks,
)
from lando.main.models import Repo
from lando.main.models.revision import Revision
from lando.utils.phabricator import PhabricatorClient
from lando.utils.profiling import marker

logger = logging.getLogger(__name__)

HTTP_404_STRING = "Revision does not exist or you do not have permission to view it"


def get(phab: PhabricatorClient, revision_id: int) -> dict[str, Any]:
    """Get the stack a revision is part of.

    Args:
        revision_id: (int) ID of the revision in 'D{number}' format
    """
    stack, _stack_state = get_with_assessment_state(phab, revision_id)
    return stack


@marker("stacks.get_with_assessment_state", "D{revision_id}")
def get_with_assessment_state(
    phab: PhabricatorClient, revision_id: int
) -> tuple[dict[str, Any], StackAssessmentState]:
    """Get the stack a revision is part of, and the state used to assess it.

    The state can be passed to `transplants.dryrun_from_state` to assess a
    landing request without fetching the stack again.
    """
    prefetch_landing_check_project_phids(phab)
    revision = phab.call_conduit(
        "differential.revision.search",
        constraints={"ids": [revision_id]},
        attachments=REVISION_ATTACHMENTS,
    )
    revision = phab.single(revision, "data", none_when_empty=True)
    if revision is None:
        raise Http404(HTTP_404_STRING)

    nodes, edges = build_stack_graph(revision)
    try:
        stack_data = request_extended_revision_data(
            phab, list(nodes), fetched_revision=revision
        )
    except ValueError:
        raise Http404(HTTP_404_STRING)

    supported_repos = Repo.get_mapping()

    relman_group_phid = get_project_phid(RELMAN_PROJECT_SLUG, phab)
    if not relman_group_phid:
        raise Exception("Could not find `#release-managers` project on Phabricator.")

    data_policy_review_phid = get_data_policy_review_phid(phab)
    if not data_policy_review_phid:
        raise Exception(
            "Could not find `#needs-data-classification` project on Phabricator."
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
    # Run landing checks and update the stack state.
    run_landing_checks(stack_state, run_warning_checks=False)
    landable = stack_state.landable_stack.landable_paths()
    uplift_repos = [
        name for name, repo in supported_repos.items() if repo.approval_required
    ]

    # Reuse the users, projects and secure project PHID fetched while building
    # the assessment state.
    users = stack_state.users
    projects = stack_state.projects
    secure_project_phid = stack_state.secure_project_phid
    if not secure_project_phid:
        raise Exception("Could not find `#secure-revision` project on Phabricator.")

    sec_approval_project_phid = get_sec_approval_project_phid(phab)
    if not sec_approval_project_phid:
        raise Exception("Could not find `#sec-approval` project on Phabricator.")

    relman_phids = set()
    if any(
        (repo := supported_repos.get(phab_repo["fields"]["shortName"]))
        and repo.approval_required
        for phab_repo in stack_data.repositories.values()
    ):
        release_managers = get_release_managers(phab)
        relman_phids = {
            member["phid"]
            for member in release_managers["attachments"]["members"]["members"]
        }

    revisions_response = []
    lando_revisions = Revision.objects.prefetch_related("landing_jobs").in_bulk(
        [phab_revision["id"] for phab_revision in stack_data.revisions.values()],
        field_name="revision_id",
    )
    for _phid, phab_revision in stack_data.revisions.items():
        lando_revision = lando_revisions.get(phab_revision["id"])
        revision_phid = PhabricatorClient.expect(phab_revision, "phid")
        fields = PhabricatorClient.expect(phab_revision, "fields")
        diff_phid = PhabricatorClient.expect(fields, "diffPHID")
        repo_phid = PhabricatorClient.expect(fields, "repositoryPHID")
        diff = stack_data.diffs[diff_phid]
        human_revision_id = "D{}".format(PhabricatorClient.expect(phab_revision, "id"))
        revision_url = urllib.parse.urljoin(settings.PHABRICATOR_URL, human_revision_id)
        secure = revision_is_secure(phab_revision, secure_project_phid)
        commit_description = find_title_and_summary_for_display(
            phab, phab_revision, secure
        )
        bug_id = get_bugzilla_bug(phab_revision)
        reviewers = get_collated_reviewers(phab_revision)
        accepted_reviewers = reviewers_for_commit_message(
            reviewers, users, projects, sec_approval_project_phid
        )

        repo_short_name = PhabricatorClient.expect(
            stack_data.repositories[repo_phid], "fields", "shortName"
        )
        approval_required = (
            repo_short_name in supported_repos
            and supported_repos[repo_short_name].approval_required
        )

        # Only update the approvals/reviewers if `approval_required` is set on the repo.
        if approval_required:
            accepted_reviewers, approval_reviewers = approvals_for_commit_message(
                reviewers, users, projects, relman_phids, accepted_reviewers
            )
        else:
            approval_reviewers = []

        commit_message_title, commit_message = format_commit_message(
            commit_description.title,
            bug_id,
            accepted_reviewers,
            approval_reviewers,
            commit_description.summary,
            revision_url,
        )
        author_response = serialize_author(phab.expect(fields, "authorPHID"), users)

        blocked_reasons = stack_state.stack.nodes[revision_phid].get("blocked")

        revisions_response.append(
            {
                "id": human_revision_id,
                "phid": revision_phid,
                "status": serialize_status(phab_revision),
                "blocked_reasons": blocked_reasons,
                "bug_id": bug_id,
                "title": commit_description.title,
                "url": revision_url,
                "date_created": PhabricatorClient.to_datetime(
                    PhabricatorClient.expect(phab_revision, "fields", "dateCreated")
                ).isoformat(),
                "date_modified": PhabricatorClient.to_datetime(
                    PhabricatorClient.expect(phab_revision, "fields", "dateModified")
                ).isoformat(),
                "summary": commit_description.summary,
                "commit_message_title": commit_message_title,
                "commit_message": commit_message,
                "repo_phid": repo_phid,
                "diff": serialize_diff(diff),
                "author": author_response,
                "reviewers": serialize_reviewers(reviewers, users, projects, diff_phid),
                "is_secure": secure,
                "is_using_secure_commit_message": commit_description.sanitized,
                "ai_change": phab_revision["fields"].get("aiChange") or {},
                "lando_revision": (
                    lando_revision.serialize() if lando_revision else None
                ),
            }
        )

    repositories = []
    for phid in stack_data.repositories.keys():
        short_name = PhabricatorClient.expect(
            stack_data.repositories[phid], "fields", "shortName"
        )

        repo = supported_repos.get(short_name)
        landing_supported = repo is not None
        url = (
            repo.url
            if landing_supported
            else f"{settings.PHABRICATOR_URL}/source/{short_name}"
        )

        repositories.append(
            {
                "approval_required": landing_supported and repo.approval_required,
                "commit_flags": repo.commit_flags if repo else [],
                "landing_supported": landing_supported,
                "phid": phid,
                "short_name": short_name,
                "url": url,
            }
        )

    return {
        "repositories": repositories,
        "revisions": revisions_response,
        "edges": list(edges),
        "landable_paths": landable,
        "uplift_repositories": uplift_repos,
        "stack": stack,
    }, stack_state
