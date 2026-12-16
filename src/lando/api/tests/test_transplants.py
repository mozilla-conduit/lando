import json
from typing import Any, Callable
from unittest import mock
from unittest.mock import MagicMock

import pytest
import requests
from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from lando.api.legacy import api as legacy_api
from lando.api.legacy.api import transplants as legacy_api_transplants
from lando.api.legacy.projects import (
    RELMAN_PROJECT_SLUG,
    SEC_PROJ_SLUG,
    TICK_TOCK_PROJ_SLUG,
)
from lando.api.legacy.stacks import (
    RevisionData,
    get_parsed_diffs,
    get_raw_diffs,
    parsed_diff_cache_key,
    request_extended_revision_data,
)
from lando.api.legacy.transactions import get_revisions_with_unresolved_comments
from lando.api.legacy.transplants import (
    RevisionWarning,
    StackAssessment,
    StackAssessmentState,
    blocker_ai_change_not_approved,
    blocker_author_planned_changes,
    blocker_prevent_dot_github,
    blocker_prevent_nsprnss_files,
    blocker_prevent_submodules,
    blocker_prevent_symlinks,
    blocker_revision_data_classification,
    blocker_security_bug_status_flags,
    blocker_try_task_config,
    blocker_uplift_approval,
    blocker_user_scm_level,
    run_landing_checks,
    warning_merge_conflict,
    warning_multiple_authors,
    warning_not_accepted,
    warning_previously_landed,
    warning_reviews_not_current,
    warning_revision_secure,
    warning_security_bug_status_flags_unverified,
    warning_wip_commit_message,
)
from lando.api.tests.mocks import PhabricatorDouble
from lando.main.models import (
    DiffWarning,
    DiffWarningGroup,
    JobStatus,
    LandingJob,
    Repo,
)
from lando.main.models.revision import Revision
from lando.main.scm import SCMType
from lando.main.support import LegacyAPIException
from lando.utils.landing_checks import PreventDotGithubCheck
from lando.utils.phabricator import (
    PhabricatorAPIException,
    PhabricatorClient,
    PhabricatorCommunicationException,
    PhabricatorRevisionStatus,
    ReviewerStatus,
)
from lando.utils.tasks import admin_remove_phab_project


@pytest.mark.django_db(transaction=True)
def test_dryrun_no_warnings_or_blockers(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    phabdouble.reviewer(r1, phabdouble.project("reviewer2"))

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    expected_json = {
        "confirmation_token": None,
        "warnings": [],
        "blocker": None,
        "tick_tock": False,
    }
    assert result == expected_json


@pytest.mark.django_db(transaction=True)
def test_dryrun_invalid_path_blocks(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    d1 = phabdouble.diff()
    d2 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())
    r2 = phabdouble.revision(
        diff=d2, repo=phabdouble.repo(name="not-mozilla-central"), depends_on=[r1]
    )
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    phabdouble.reviewer(r1, phabdouble.project("reviewer2"))

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )

    assert (
        "Depends on D1 which is open and has a different repository"
        in result["blocker"]
    )


@pytest.mark.django_db
def test_dryrun_published_parent(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    d1 = phabdouble.diff()
    d2 = phabdouble.diff()

    repo = phabdouble.repo()

    reviewer = phabdouble.user(username="reviewer")

    r1 = phabdouble.revision(
        diff=d1, repo=repo, status=PhabricatorRevisionStatus.PUBLISHED
    )
    r2 = phabdouble.revision(diff=d2, repo=repo, depends_on=[r1])

    phabdouble.reviewer(r1, reviewer)
    phabdouble.reviewer(r2, reviewer)

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )

    assert result["blocker"] is None


@pytest.mark.django_db
def test_dryrun_open_parent(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
):
    d1 = phabdouble.diff()
    d2 = phabdouble.diff()

    repo = phabdouble.repo()

    reviewer = phabdouble.user(username="reviewer")

    r1 = phabdouble.revision(
        diff=d1, repo=repo, status=PhabricatorRevisionStatus.ACCEPTED
    )
    r2 = phabdouble.revision(diff=d2, repo=repo, depends_on=[r1])

    phabdouble.reviewer(r1, reviewer)
    phabdouble.reviewer(r2, reviewer)

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                # Set the landing path to try and land only r2, despite r1 being open
                # and part of the stack.
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )

    assert "The requested set of revisions are not landable." in result["blocker"], (
        "Landing should be blocked due to r1 still being open and part of the stack."
    )


@pytest.mark.parametrize("status", [JobStatus.SUBMITTED, JobStatus.CREATED])
@pytest.mark.django_db(transaction=True)
def test_dryrun_in_progress_transplant_blocks(
    status,
    user,
    phabdouble,
    make_landing_job,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo()

    # Structure:
    # *     merge
    # |\
    # | *   r2
    # *     r1
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=repo)

    # merge
    phabdouble.revision(diff=phabdouble.diff(), repo=repo, depends_on=[r1, r2])

    # Create am in progress transplant on r2, which should
    # block attempts to land r1.
    make_landing_job(
        landing_path=[(r1["id"], d1["id"])],
        status=status,
    )

    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    phabdouble.reviewer(r1, phabdouble.project("reviewer2"))

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    assert result["blocker"] == (
        "A landing for revisions in this stack is already in progress."
    )


@pytest.mark.django_db(transaction=True)
def test_dryrun_reviewers_warns(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())
    phabdouble.reviewer(
        r1, phabdouble.user(username="reviewer"), status=ReviewerStatus.REJECTED
    )

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    assert result["warnings"]
    assert result["confirmation_token"] is not None


# auth related issue, blockers empty.
@pytest.mark.xfail
@pytest.mark.parametrize(
    "permissions,status,blocker",
    [
        (
            (),  # No permissions
            200,
            "You have insufficient permissions to land or your access has expired. "
            + "main.scm_level_3 is required. See the FAQ for help.",
        ),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_integrated_dryrun_blocks_for_bad_userinfo(
    user,
    phabdouble,
    permissions,
    status,
    blocker,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    assert blocker in result["blocker"]


@pytest.mark.django_db(transaction=True)
def test_warning_previously_landed_no_landings(phabdouble, create_state):
    d = phabdouble.diff()
    r = phabdouble.revision(diff=d)
    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d, attachments={"commits": True})
    stack_state = create_state(revision)
    assert warning_previously_landed(revision, diff, stack_state) is None


@pytest.mark.django_db(transaction=True)
def test_warning_previously_landed_failed_landing(
    phabdouble, make_landing_job, create_state, repo_mc
):
    d = phabdouble.diff()
    r = phabdouble.revision(diff=d)

    make_landing_job(
        target_repo=repo_mc(SCMType.GIT),
        landing_path=[(r["id"], d["id"])],
        status=JobStatus.FAILED,
    )

    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d, attachments={"commits": True})

    stack_state = create_state(revision)

    assert warning_previously_landed(revision, diff, stack_state) is None


@pytest.mark.django_db(transaction=True)
def test_warning_previously_landed_landed_landing(
    phabdouble, make_landing_job, create_state, repo_mc
):
    d = phabdouble.diff()
    r = phabdouble.revision(diff=d)

    make_landing_job(
        target_repo=repo_mc(SCMType.GIT),
        landing_path=[(r["id"], d["id"])],
        status=JobStatus.LANDED,
    )

    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d, attachments={"commits": True})

    stack_state = create_state(revision)

    assert warning_previously_landed(revision, diff, stack_state) is not None


@pytest.mark.django_db
def test_warning_revision_secure_project_none(phabdouble, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_revision_secure(revision, {}, stack_state) is None


@pytest.mark.django_db
def test_warning_revision_secure_is_secure(phabdouble, secure_project, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(projects=[secure_project]),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_revision_secure(revision, {}, stack_state) is not None


@pytest.mark.django_db
def test_warning_revision_secure_is_not_secure(
    phabdouble, secure_project, create_state
):
    not_secure_project = phabdouble.project("not_secure_project")
    revision = phabdouble.api_object_for(
        phabdouble.revision(projects=[not_secure_project]),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_revision_secure(revision, {}, stack_state) is None


@pytest.fixture
def security_flags_state(phabdouble, create_state):
    """Return a factory building a stack state for a Firefox-repo revision.

    The factory creates a revision on `repo_name` tied to `bug_id` and mocks the
    BMO lookup (`uplift_get_bug`): it raises when `bmo_down`, otherwise it returns
    ``{"bugs": bugs or []}``. Pass `secure_project` to tag the revision with the
    Phabricator secure project. Returns a ``(revision, stack_state)`` tuple.
    """

    def build(
        *,
        bug_id=123,
        bugs=None,
        bmo_down=False,
        secure_project=None,
        repo_name="firefox",
    ):
        # `fetch_bugs` briefly caches results keyed by bug id; clear it so tests
        # reusing the same bug id don't see a prior test's cached payload.
        cache.clear()
        repo = phabdouble.repo(name=repo_name)
        projects = [secure_project] if secure_project is not None else []
        revision = phabdouble.api_object_for(
            phabdouble.revision(repo=repo, bug_id=bug_id, projects=projects),
            attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
        )

        if bmo_down:
            patched = mock.patch(
                "lando.api.legacy.bmo.uplift_get_bug",
                side_effect=requests.exceptions.RequestException("boom"),
            )
        else:
            patched = mock.patch(
                "lando.api.legacy.bmo.uplift_get_bug",
                return_value={"bugs": bugs if bugs is not None else []},
            )

        with patched:
            return revision, create_state(revision)

    return build


@pytest.mark.django_db
def test_blocker_security_flags_sec_high_unset_blocks(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[
            {
                "id": 123,
                "keywords": ["sec-high"],
                "cf_status_firefox130": "affected",
                "cf_status_firefox129": "---",
            }
        ],
    )

    result = blocker_security_bug_status_flags(revision, {}, stack_state)
    assert result is not None, "an unset status flag on a sec-high bug should block"
    assert "sec-high" in result, "the message should name the matched keyword"
    assert "cf_status_firefox129" in result, "the unset flag should be reported"
    assert "cf_status_firefox130" not in result, "a set flag is not missing"


@pytest.mark.django_db
def test_blocker_security_flags_sec_critical_message(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[{"id": 123, "keywords": ["sec-critical"], "cf_status_firefox130": "---"}],
    )

    result = blocker_security_bug_status_flags(revision, {}, stack_state)
    assert result is not None, "an unset flag on a sec-critical bug should block"
    assert "sec-critical" in result, "a sec-critical bug must not be called sec-high"


@pytest.mark.django_db
def test_blocker_security_flags_all_set_passes(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[
            {
                "id": 123,
                "keywords": ["sec-high"],
                "cf_status_firefox130": "affected",
                "cf_status_firefox_esr128": "unaffected",
            }
        ],
    )

    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "a bug with all status flags set should not block"
    )


@pytest.mark.django_db
def test_blocker_security_flags_question_counts_as_set(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[{"id": 123, "keywords": ["sec-high"], "cf_status_firefox130": "?"}],
    )

    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "'?' is an acknowledged value and must not count as unset"
    )


@pytest.mark.django_db
def test_blocker_security_flags_none_counts_as_unset(security_flags_state):
    # BMO returns "---" for unset flags, so a None value is anomalous; err toward
    # blocking rather than silently waving a security bug through.
    revision, stack_state = security_flags_state(
        bugs=[{"id": 123, "keywords": ["sec-high"], "cf_status_firefox130": None}],
    )

    result = blocker_security_bug_status_flags(revision, {}, stack_state)
    assert result is not None, "a None flag value should be treated as unset"
    assert "cf_status_firefox130" in result


@pytest.mark.django_db
def test_blocker_security_flags_non_security_bug_ignored(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[{"id": 123, "keywords": ["regression"], "cf_status_firefox130": "---"}],
    )

    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "a non-security bug is out of scope"
    )


@pytest.mark.django_db
def test_blocker_security_flags_non_firefox_repo_ignored(security_flags_state):
    revision, stack_state = security_flags_state(
        repo_name="mozilla-central",
        bugs=[{"id": 123, "keywords": ["sec-high"], "cf_status_firefox130": "---"}],
    )

    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "cf_status_firefox flags don't apply to non-Firefox repos"
    )


@pytest.mark.django_db
def test_blocker_security_flags_no_bug_id_ignored(security_flags_state):
    revision, stack_state = security_flags_state(bug_id=None)

    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "a revision with no bug reference has nothing to check"
    )


@pytest.mark.django_db
def test_blocker_security_flags_defers_when_bmo_down(security_flags_state):
    revision, stack_state = security_flags_state(bmo_down=True)

    assert stack_state.bugs_by_id is None
    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "with no BMO data the blocker defers to the warning"
    )


@pytest.mark.django_db
def test_blocker_security_flags_defers_when_bug_absent(security_flags_state):
    # BMO reachable but the bug is not in the response (e.g. restricted).
    revision, stack_state = security_flags_state(bugs=[])

    assert stack_state.bugs_by_id == {}
    assert blocker_security_bug_status_flags(revision, {}, stack_state) is None, (
        "a bug absent from the response defers to the warning"
    )


@pytest.mark.django_db
def test_warning_security_flags_when_bmo_down(secure_project, security_flags_state):
    revision, stack_state = security_flags_state(
        bmo_down=True, secure_project=secure_project
    )

    warning = warning_security_bug_status_flags_unverified(revision, {}, stack_state)
    assert warning is not None, "a secure revision should warn when BMO is unavailable"
    assert "could not verify" in warning.details


@pytest.mark.django_db
def test_warning_security_flags_when_bug_absent(secure_project, security_flags_state):
    revision, stack_state = security_flags_state(bugs=[], secure_project=secure_project)

    warning = warning_security_bug_status_flags_unverified(revision, {}, stack_state)
    assert warning is not None, "a secure bug Lando cannot read should warn"


@pytest.mark.django_db
def test_warning_security_flags_silent_when_not_secure(security_flags_state):
    # BMO is down, but the revision is not tagged secure -> no warning.
    revision, stack_state = security_flags_state(bmo_down=True)

    assert (
        warning_security_bug_status_flags_unverified(revision, {}, stack_state) is None
    ), "non-secure revisions must not warn, to avoid confirmation-token churn"


@pytest.mark.django_db
def test_warning_security_flags_silent_when_data_available(
    secure_project, security_flags_state
):
    revision, stack_state = security_flags_state(
        secure_project=secure_project,
        bugs=[
            {"id": 123, "keywords": ["sec-high"], "cf_status_firefox130": "affected"}
        ],
    )

    assert stack_state.bugs_by_id is not None
    assert (
        warning_security_bug_status_flags_unverified(revision, {}, stack_state) is None
    ), "when the blocker can assess the bug, no warning is needed"


@pytest.mark.django_db
def test_security_flags_blocker_surfaces_in_assessment(security_flags_state):
    revision, stack_state = security_flags_state(
        bugs=[{"id": 123, "keywords": ["sec-high"], "cf_status_firefox130": "---"}],
    )

    assessment = run_landing_checks(stack_state)

    assert any("missing status flags" in blocker for blocker in assessment.blockers), (
        "the blocker should surface in the assessment"
    )
    assert revision["phid"] not in stack_state.landable_stack, (
        "a blocked revision should be removed from the landable stack"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [
        s
        for s in PhabricatorRevisionStatus
        if s is not PhabricatorRevisionStatus.ACCEPTED
    ],
)
def test_warning_not_accepted_warns_on_other_status(phabdouble, status, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(status=status),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_not_accepted(revision, {}, stack_state) is not None


@pytest.mark.django_db
def test_warning_not_accepted_no_warning_when_accepted(phabdouble, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(status=PhabricatorRevisionStatus.ACCEPTED),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_not_accepted(revision, {}, stack_state) is None


@pytest.mark.django_db
def test_warning_reviews_not_current_warns_on_unreviewed_diff(phabdouble, create_state):
    d_reviewed = phabdouble.diff()
    r = phabdouble.revision(diff=d_reviewed)
    phabdouble.reviewer(
        r,
        phabdouble.user(username="reviewer"),
        on_diff=d_reviewed,
        status=ReviewerStatus.ACCEPTED,
    )
    d_new = phabdouble.diff(revision=r)
    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d_new, attachments={"commits": True})

    stack_state = create_state(revision)

    assert warning_reviews_not_current(revision, diff, stack_state) is not None


@pytest.mark.django_db
def test_warning_reviews_not_current_warns_on_unreviewed_revision(
    phabdouble, create_state
):
    d = phabdouble.diff()
    r = phabdouble.revision(diff=d)
    # Don't create any reviewers.

    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d, attachments={"commits": True})

    stack_state = create_state(revision)

    assert warning_reviews_not_current(revision, diff, stack_state) is not None


@pytest.mark.django_db
def test_warning_reviews_not_current_no_warning_on_accepted_diff(
    phabdouble, create_state
):
    d = phabdouble.diff()
    r = phabdouble.revision(diff=d)
    phabdouble.reviewer(
        r,
        phabdouble.user(username="reviewer"),
        on_diff=d,
        status=ReviewerStatus.ACCEPTED,
    )

    revision = phabdouble.api_object_for(
        r, attachments={"reviewers": True, "reviewers-extra": True, "projects": True}
    )
    diff = phabdouble.api_object_for(d, attachments={"commits": True})

    stack_state = create_state(revision)

    assert warning_reviews_not_current(revision, diff, stack_state) is None


def test_confirmation_token_warning_order():
    warnings_a = [
        RevisionWarning("W0", 123, "Details123"),
        RevisionWarning("W0", 124, "Details124"),
        RevisionWarning("W1", 123, "Details123"),
        RevisionWarning("W3", 13, "Details3"),
        RevisionWarning("W1000", 13, "Details3"),
    ]
    warnings_b = [
        warnings_a[3],
        warnings_a[1],
        warnings_a[0],
        warnings_a[4],
        warnings_a[2],
    ]

    assert all(
        StackAssessment.confirmation_token(warnings_a)
        == StackAssessment.confirmation_token(w)
        for w in (warnings_b, reversed(warnings_a), reversed(warnings_b))
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_reads_no_cached_phabricator_data(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo(name="mozilla-central"))
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    reviewer_group = phabdouble.project("reviewer-group")
    phabdouble.reviewer(r1, reviewer_group)
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, r1["id"])

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        legacy_api_transplants.post(
            phab,
            user,
            {"landing_path": [{"revision_id": f"D{r1['id']}", "diff_id": d1["id"]}]},
        )

    methods = [conduit_call.args[0] for conduit_call in call.call_args_list]
    project_searches = [
        conduit_call.kwargs.get("constraints", {})
        for conduit_call in call.call_args_list
        if conduit_call.args[0] == "project.search"
    ]
    assert "differential.diff.search" in methods, (
        "The diffs cached by the stack page should be fetched again."
    )
    assert any(
        reviewer_group["phid"] in constraints.get("phids", [])
        for constraints in project_searches
    ), "The projects cached by the stack page should be fetched again."
    assert methods.count("differential.custom.getrawdiffs") == 1, (
        "The files changed by each diff never change, so they should be read from "
        "the cache, and only the patches to land should be requested."
    )
    assert not any(
        SEC_PROJ_SLUG in constraints.get("slugs", [])
        for constraints in project_searches
    ), "Project PHIDs never change, so they should be read from the cache."


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_requests_patches_and_reviewers_together(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")
    landing_path = []
    parents = []
    for _ in range(3):
        diff = phabdouble.diff()
        revision = phabdouble.revision(diff=diff, repo=phabrepo, depends_on=parents)
        phabdouble.reviewer(revision, reviewer)
        landing_path.append(
            {"revision_id": f"D{revision['id']}", "diff_id": diff["id"]}
        )
        parents = [revision]
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, revision["id"])

    with (
        mock.patch.object(
            PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
        ) as call,
        CaptureQueriesContext(connection) as queries,
    ):
        _result, status_code = legacy_api_transplants.post(
            phab, user, {"landing_path": landing_path}
        )

    assert status_code == 202
    assert "differential.getrawdiff" not in [c.args[0] for c in call.call_args_list]
    assert [
        c.kwargs["diffIDs"]
        for c in call.call_args_list
        if c.args[0] == "differential.custom.getrawdiffs"
    ] == [[step["diff_id"] for step in landing_path]], (
        "The patches of the stack should be requested together."
    )
    assert [c.args[0] for c in call.call_args_list].count(
        "bugzilla.account.search"
    ) == 1, "The Bugzilla IDs of the reviewers should be looked up together."
    assert (
        sum(
            query["sql"].startswith('UPDATE "main_revision"')
            and "approved_by" in query["sql"]
            for query in queries.captured_queries
        )
        == 1
    ), "The reviewers of every revision should be saved in one query."


def new_file_patch(name: str) -> str:
    return (
        f"diff --git a/{name} b/{name}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{name}\n"
        "@@ -0,0 +1 @@\n"
        f"+{name}\n"
    )


def new_landing_stack(phabdouble, size: int) -> list[dict]:
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")
    landing_path = []
    parents = []
    for number in range(size):
        diff = phabdouble.diff(rawdiff=new_file_patch(f"file-{number}"))
        revision = phabdouble.revision(diff=diff, repo=phabrepo, depends_on=parents)
        phabdouble.reviewer(revision, reviewer)
        landing_path.append(
            {"revision_id": f"D{revision['id']}", "diff_id": diff["id"]}
        )
        parents = [revision]
    return landing_path


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_requests_patches_in_batches(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    landing_path = new_landing_stack(phabdouble, 26)
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, int(landing_path[-1]["revision_id"][1:]))

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        result, status_code = legacy_api_transplants.post(
            phab, user, {"landing_path": landing_path}
        )

    assert status_code == 202
    assert sorted(
        len(c.kwargs["diffIDs"])
        for c in call.call_args_list
        if c.args[0] == "differential.custom.getrawdiffs"
    ) == [1, 25], "The patches should be requested 25 at a time."
    job = LandingJob.objects.get(pk=result["id"])
    assert [
        f"+++ b/file-{number}" in revision.patch
        for number, revision in enumerate(job.revisions.all())
    ] == [True] * 26, "Each revision should get the patch of its own diff."


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_failed_patch_batch_requested_one_at_a_time(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    landing_path = new_landing_stack(phabdouble, 3)
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, int(landing_path[-1]["revision_id"][1:]))
    call_conduit = PhabricatorClient.call_conduit
    requested = []

    def fail_batches(client, method, **kwargs):
        if method == "differential.custom.getrawdiffs":
            requested.append(len(kwargs["diffIDs"]))
            if len(kwargs["diffIDs"]) > 1:
                raise PhabricatorCommunicationException("Response too large.")
        return call_conduit(method, **kwargs)

    with mock.patch.object(PhabricatorClient, "call_conduit", fail_batches):
        result, status_code = legacy_api_transplants.post(
            phab, user, {"landing_path": landing_path}
        )

    assert status_code == 202
    assert requested == [3, 1, 1, 1]
    job = LandingJob.objects.get(pk=result["id"])
    assert all(
        f"+++ b/file-{number}" in revision.patch
        for number, revision in enumerate(job.revisions.all())
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_missing_patch_saves_no_revision(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    landing_path = new_landing_stack(phabdouble, 2)
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, int(landing_path[-1]["revision_id"][1:]))
    call_conduit = PhabricatorClient.call_conduit

    def fail_raw_diffs(client, method, **kwargs):
        if method == "differential.custom.getrawdiffs":
            raise PhabricatorAPIException("ERR_NOT_FOUND")
        return call_conduit(method, **kwargs)

    with (
        mock.patch.object(PhabricatorClient, "call_conduit", fail_raw_diffs),
        pytest.raises(PhabricatorAPIException),
    ):
        legacy_api_transplants.post(phab, user, {"landing_path": landing_path})

    assert not Revision.objects.exists(), (
        "No revision should be saved when a patch cannot be fetched."
    )
    assert not LandingJob.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_failed_reviewer_lookup_saves_no_revision(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    landing_path = new_landing_stack(phabdouble, 2)
    phab = phabdouble.get_phabricator_client()
    call_conduit = PhabricatorClient.call_conduit

    def fail_account_search(client, method, **kwargs):
        if method == "bugzilla.account.search":
            raise PhabricatorCommunicationException("Unreachable.")
        return call_conduit(method, **kwargs)

    with (
        mock.patch.object(PhabricatorClient, "call_conduit", fail_account_search),
        mock.patch.object(
            legacy_api_transplants, "get_raw_diffs", wraps=get_raw_diffs
        ) as get_patches,
        pytest.raises(PhabricatorCommunicationException),
    ):
        legacy_api_transplants.post(phab, user, {"landing_path": landing_path})

    assert not Revision.objects.exists(), (
        "No revision should be saved when the reviewers cannot be looked up."
    )
    assert not get_patches.called, (
        "The patches should not be fetched when the reviewers cannot be looked up."
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_failed_revision_save_saves_no_revision(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    landing_path = new_landing_stack(phabdouble, 3)
    phab = phabdouble.get_phabricator_client()
    save_revision = legacy_api_transplants.save_revision_from_raw_diff
    saved = []

    def fail_on_last(*args, **kwargs):
        if len(saved) == 2:
            raise RuntimeError("Saving failed.")
        saved.append(save_revision(*args, **kwargs))
        return saved[-1]

    with (
        mock.patch.object(
            legacy_api_transplants, "save_revision_from_raw_diff", fail_on_last
        ),
        pytest.raises(RuntimeError),
    ):
        legacy_api_transplants.post(phab, user, {"landing_path": landing_path})

    assert len(saved) == 2
    assert not Revision.objects.exists(), (
        "The revisions saved before a failure should be rolled back."
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_failed_job_assembly_saves_no_job(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    landing_path = new_landing_stack(phabdouble, 2)
    phab = phabdouble.get_phabricator_client()

    with (
        mock.patch.object(
            legacy_api_transplants,
            "add_revisions_to_job",
            side_effect=RuntimeError("Adding failed."),
        ),
        pytest.raises(RuntimeError),
    ):
        legacy_api_transplants.post(phab, user, {"landing_path": landing_path})

    assert not LandingJob.objects.exists(), (
        "A failure while filling in the landing job should leave no job behind."
    )
    assert not Revision.objects.exists(), (
        "A failure while filling in the landing job should roll back its revisions."
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_saves_revisions_under_table_lock(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    landing_path = new_landing_stack(phabdouble, 2)
    phab = phabdouble.get_phabricator_client()
    save_revision = legacy_api_transplants.save_revision_from_raw_diff
    locked = []

    def save_under_lock(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE relation = %s::regclass "
                "AND mode = 'ShareRowExclusiveLock' AND granted",
                [LandingJob._meta.db_table],
            )
            locked.append(cursor.fetchone()[0] == 1)
        return save_revision(*args, **kwargs)

    with mock.patch.object(
        legacy_api_transplants, "save_revision_from_raw_diff", save_under_lock
    ):
        _result, status_code = legacy_api_transplants.post(
            phab, user, {"landing_path": landing_path}
        )

    assert status_code == 202
    assert locked == [True, True], (
        "The revisions should be saved while the landing job table is locked."
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_reuses_cached_stack_revisions(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    landing_path = new_landing_stack(phabdouble, 3)
    phab = phabdouble.get_phabricator_client()
    legacy_api.stacks.get(phab, int(landing_path[-1]["revision_id"][1:]))

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        _result, status_code = legacy_api_transplants.post(
            phab, user, {"landing_path": landing_path}
        )

    assert status_code == 202
    assert not any(
        c.args[0] == "differential.revision.search"
        and "ids" in c.kwargs.get("constraints", {})
        for c in call.call_args_list
    ), "The revisions the stack page found should be fetched directly."


@pytest.mark.parametrize("repo_name", ["mozilla-central", "uplift-target"])
@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_fetches_release_managers_for_uplift(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    repo_name,
):
    repo = phabdouble.repo(name=repo_name)
    diff = phabdouble.diff()
    revision = phabdouble.revision(diff=diff, repo=repo, uplift="Uplift it.")
    phabdouble.reviewer(revision, phabdouble.user(username="reviewer"))
    relman = phabdouble.user(username="relman")
    release_management_project["attachments"]["members"]["members"].append(
        {"phid": relman["phid"]}
    )
    phabdouble.reviewer(revision, relman)
    phabdouble.reviewer(revision, release_management_project)
    phab = phabdouble.get_phabricator_client()

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as call:
        result, status_code = legacy_api_transplants.post(
            phab,
            user,
            {
                "landing_path": [
                    {"revision_id": f"D{revision['id']}", "diff_id": diff["id"]}
                ]
            },
        )

    assert status_code == 202
    uplift = repo_name == "uplift-target"
    assert (
        any(c.kwargs.get("attachments", {}).get("members") for c in call.call_args_list)
        is uplift
    ), "The release managers are only needed to land an uplift."
    patch = LandingJob.objects.get(pk=result["id"]).revisions.get().patch
    assert ("a=relman" in patch) is uplift, (
        "A release manager's review should become an approval when landing an uplift."
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_uplift_rejects_stale_release_managers(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
    locmem_cache,
):
    former_release_managers = phabdouble.project("former-release-managers")
    cache.set(f"PROJECT_{RELMAN_PROJECT_SLUG}", former_release_managers["phid"])
    diff = phabdouble.diff()
    revision = phabdouble.revision(
        diff=diff, repo=phabdouble.repo(name="uplift-target"), uplift="Uplift it."
    )
    phabdouble.reviewer(revision, phabdouble.user(username="reviewer"))
    phabdouble.reviewer(revision, former_release_managers)

    with pytest.raises(Exception, match="`#release-managers` project changed"):
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "landing_path": [
                    {"revision_id": f"D{revision['id']}", "diff_id": diff["id"]}
                ]
            },
        )
    assert not LandingJob.objects.exists()
    assert cache.get(f"PROJECT_{RELMAN_PROJECT_SLUG}") is None, (
        "The stale project PHID should be dropped so the next request fetches it."
    )


# bug 1893453.
@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_simple_stack_saves_data_in_db(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=phabrepo, depends_on=[r1])
    phabdouble.reviewer(r2, reviewer)

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=phabrepo, depends_on=[r2])
    phabdouble.reviewer(r3, reviewer)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
                {"revision_id": "D{}".format(r3["id"]), "diff_id": d3["id"]},
            ]
        },
    )
    assert status_code == 202
    assert "id" in result
    job_id = result["id"]

    # Get LandingJob object by its id
    job = LandingJob.objects.get(pk=job_id)
    assert [
        (revision.revision_id, revision.diff_id) for revision in job.revisions.all()
    ] == [
        (r1["id"], d1["id"]),
        (r2["id"], d2["id"]),
        (r3["id"], d3["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.landed_phabricator_revisions == {1: 1, 2: 2, 3: 3}
    assert job.priority == 0, "Incorrect job priority"


@pytest.mark.parametrize(
    "secure, tick_tock, do_not_submit, expected_status",
    [
        pytest.param(True, True, True, JobStatus.CREATED, id="held"),
        pytest.param(True, True, False, JobStatus.SUBMITTED, id="not-held"),
        pytest.param(False, True, True, None, id="tick-tock-only-rejected"),
        pytest.param(True, False, True, None, id="secure-only-rejected"),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_tick_tock_hold(
    secure,
    tick_tock,
    do_not_submit,
    expected_status,
    secure_project,
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    projects = []
    if secure:
        projects.append(secure_project)
    if tick_tock:
        projects.append(phabdouble.project(TICK_TOCK_PROJ_SLUG))
    phabrepo = phabdouble.repo(name="firefox")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo, projects=projects)
    phabdouble.reviewer(r1, reviewer)
    landing_path = [{"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}]
    phab = phabdouble.get_phabricator_client()

    dryrun = legacy_api_transplants.dryrun(phab, user, {"landing_path": landing_path})
    assert dryrun["tick_tock"] == (secure and tick_tock), (
        "Dryrun should only report tick-tock for secure revisions with the tag."
    )
    request = {
        "landing_path": landing_path,
        "confirmation_token": dryrun["confirmation_token"],
        "do_not_submit": do_not_submit,
    }

    if expected_status is None:
        with pytest.raises(LegacyAPIException) as exc_info:
            legacy_api_transplants.post(phab, user, request)
        assert exc_info.value.status == 400, (
            "Holding a revision that isn't secure and tick-tock should be rejected."
        )
        assert not LandingJob.objects.exists(), "No landing job should be created."
        return

    result, status_code = legacy_api_transplants.post(phab, user, request)
    assert status_code == 202, "The landing request should be accepted."
    assert LandingJob.objects.get(pk=result["id"]).status == expected_status, (
        f"The landing job should be {expected_status}."
    )

    with pytest.raises(LegacyAPIException):
        legacy_api_transplants.post(phab, user, request)
    assert LandingJob.objects.count() == 1, (
        "A stack with a pending or held job should not be landable again."
    )


@pytest.mark.parametrize("missing_project", ["secure-revision", "tick-tock"])
def test_has_tick_tock_revision_raises_on_missing_project(
    missing_project, phabdouble, secure_project
):
    secure_project_phid = (
        None if missing_project == "secure-revision" else secure_project["phid"]
    )
    tick_tock_phid = (
        None
        if missing_project == "tick-tock"
        else phabdouble.project(TICK_TOCK_PROJ_SLUG)["phid"]
    )

    with (
        mock.patch(
            "lando.api.legacy.api.transplants.get_tick_tock_project_phid",
            return_value=tick_tock_phid,
        ),
        pytest.raises(Exception, match=missing_project),
    ):
        legacy_api_transplants.has_tick_tock_revision(
            phabdouble.get_phabricator_client(), [], secure_project_phid
        )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_SHIPPING_flag(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
            ],
            "flags": ["SHIPPING"],
        },
    )
    assert status_code == 202
    assert "id" in result
    job_id = result["id"]

    # Get LandingJob object by its id
    job = LandingJob.objects.get(pk=job_id)
    assert [
        (revision.revision_id, revision.diff_id) for revision in job.revisions.all()
    ] == [
        (r1["id"], d1["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.landed_phabricator_revisions == {1: 1}
    assert job.priority == 5, "Incorrect job priority for SHIPPING request"


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_simple_partial_stack_saves_data_in_db(
    user,
    mocked_repo_config,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
):
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    # Create a stack with 3 revisions.
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=phabrepo, depends_on=[r1])
    phabdouble.reviewer(r2, reviewer)

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=phabrepo, depends_on=[r2])
    phabdouble.reviewer(r3, reviewer)

    # Request a transplant, but only for 2/3 revisions in the stack.

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )
    assert status_code == 202
    assert "id" in result
    job_id = result["id"]

    # Get LandingJob object by its id
    job = LandingJob.objects.get(pk=job_id)
    assert job.id == job_id
    assert [(revision.revision_id, revision.diff_id) for revision in job.revisions] == [
        (r1["id"], d1["id"]),
        (r2["id"], d2["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.landed_phabricator_revisions == {1: 1, 2: 2}


@pytest.mark.parametrize(
    "scm_type",
    [SCMType.HG, SCMType.GIT],
)
@pytest.mark.django_db
def test_integrated_transplant_records_approvers_peers_and_owners(
    scm_type,
    user,
    authenticated_client,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    monkeypatch,
    normal_patch,
    phabdouble,
    checkin_project,
    get_landing_worker,
    repo_mc,
):
    landing_worker = get_landing_worker(scm_type)
    repo = repo_mc(scm_type)
    landing_worker.worker_instance.applicable_repos.add(repo)

    phabrepo = phabdouble.repo(name=repo.name)
    # Mock a few mots-related things needed by the landing worker.
    # First, mock path existance.
    mock_path = MagicMock()
    monkeypatch.setattr("lando.api.legacy.workers.landing_worker.Path", mock_path)
    (mock_path(repo.path) / "mots.yaml").exists.return_value = True

    # Then mock the directory/file config.
    mock_Directory = MagicMock()
    monkeypatch.setattr("lando.main.models.landing_job.Directory", mock_Directory)
    mock_Directory.return_value = MagicMock()
    mock_Directory().peers_and_owners = [101, 102]

    reviewer = phabdouble.user(username="reviewer")
    user2 = phabdouble.user(username="reviewer2")

    d1 = phabdouble.diff(rawdiff=normal_patch(0))
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    d2 = phabdouble.diff(rawdiff=normal_patch(1))
    r2 = phabdouble.revision(diff=d2, repo=phabrepo, depends_on=[r1])
    phabdouble.reviewer(r2, user2)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )
    assert status_code == 202
    assert "id" in result
    job_id = result["id"]

    # Get LandingJob object by its id
    job = LandingJob.objects.get(pk=job_id)
    assert job.id == job_id
    assert [
        (revision.revision_id, revision.diff_id) for revision in job.revisions.all()
    ] == [
        (r1["id"], d1["id"]),
        (r2["id"], d2["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.landed_phabricator_revisions == {1: 1, 2: 2}
    approved_by = [revision.data["approved_by"] for revision in job.revisions.all()]
    assert approved_by == [[101], [102]]

    assert landing_worker.run_job(job)
    assert job.landed_commit_id

    # Fetch Job data.
    response = authenticated_client.get(
        f"/landing_jobs/{job.id}",
        follow=True,
    )
    assert response.status_code == 200, (
        f"Invalid status code from GET /landing_jobs/{job.id}"
    )

    result = response.json()
    assert result["id"] == job.id, f"Invalid id in GET /landing_jobs/{job.id} response"
    assert result["status"] == JobStatus.LANDED, (
        f"Invalid status in GET /landing_jobs/{job.id} response"
    )
    assert result["commit_id"] == job.landed_commit_id, (
        f"Invalid commit_id in GET /landing_jobs/{job.id} response"
    )

    assert job.status == JobStatus.LANDED
    for revision in job.revisions.all():
        if revision.revision_id == 1:
            assert revision.data["peers_and_owners"] == [101]
        if revision.revision_id == 2:
            assert revision.data["peers_and_owners"] == [102]


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_updated_diff_id_reflected_in_landed_phabricator_revisions(
    user,
    authenticated_client,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    """
    Perform a simple test but with two landing jobs for the same revision.

    The test is similar to the one in
    test_integrated_transplant_simple_stack_saves_data_in_db but submits an additional
    landing job for an updated revision diff.
    """
    repo = phabdouble.repo()
    reviewer = phabdouble.user(username="reviewer")

    d1a = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1a, repo=repo)
    phabdouble.reviewer(r1, reviewer)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1a["id"]},
            ]
        },
    )
    assert status_code == 202
    assert "id" in result
    job_1_id = result["id"]

    # Get LandingJob object by its id.
    job = LandingJob.objects.get(pk=job_1_id)
    assert job.id == job_1_id
    assert [
        (revision.revision_id, revision.diff_id) for revision in job.revisions.all()
    ] == [
        (r1["id"], d1a["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.landed_phabricator_revisions == {r1["id"]: d1a["id"]}

    # Fetch JSON data.
    response = authenticated_client.get(
        f"/landing_jobs/{job.id}",
        follow=True,
    )
    assert response.status_code == 200, (
        f"Invalid status code from GET /landing_jobs/{job.id}"
    )

    result = response.json()
    assert result["id"] == job.id, f"Invalid id in GET /landing_jobs/{job.id} response"
    assert result["status"] == JobStatus.SUBMITTED, (
        f"Invalid status in GET /landing_jobs/{job.id} response"
    )

    assert len(result["revisions"]) == 1, (
        f"Revisions list of unexpected length in GET /landing_jobs/{job.id} response"
    )
    assert result["revisions"][0]["url"] == r1["uri"], (
        "Incorrect revision URL in GET /landing_jobs/{job.id} response"
    )

    db_revision = job.revisions[0]

    assert result["revisions"][0]["author_email"] == db_revision.author_email, (
        f"Incorrect revision author email in GET /landing_jobs/{job.id} response"
    )
    assert result["revisions"][0]["author_name"] == db_revision.author_name, (
        f"Incorrect revision author name in GET /landing_jobs/{job.id} response"
    )
    assert result["revisions"][0]["commit_message"] == db_revision.commit_message, (
        f"Incorrect revision commitmessage in GET /landing_jobs/{job.id} response"
    )

    # Cancel job.

    response = authenticated_client.put(
        f"/landing_jobs/{job.id}/",
        data=json.dumps({"status": "CANCELLED"}),
        content_type="application/json",
    )
    assert response.status_code == 200

    job = LandingJob.objects.get(pk=job_1_id)
    assert job.status == JobStatus.CANCELLED

    d1b = phabdouble.diff(revision=r1)
    phabdouble.reviewer(r1, reviewer)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1b["id"]},
            ]
        },
    )

    job_2_id = result["id"]

    # Get LandingJob objects by their ids.
    job_1 = LandingJob.objects.get(pk=job_1_id)
    job_2 = LandingJob.objects.get(pk=job_2_id)

    # The Revision objects always track the latest revisions.
    assert [
        (revision.revision_id, revision.diff_id) for revision in job_1.revisions.all()
    ] == [
        (r1["id"], d1b["id"]),
    ]

    assert [
        (revision.revision_id, revision.diff_id) for revision in job_2.revisions.all()
    ] == [
        (r1["id"], d1b["id"]),
    ]

    assert job_1.status == JobStatus.CANCELLED
    assert job_2.status == JobStatus.SUBMITTED

    assert job_1.landed_phabricator_revisions == {r1["id"]: d1a["id"]}
    assert job_2.landed_phabricator_revisions == {r1["id"]: d1b["id"]}


@pytest.mark.django_db(transaction=True)
def test_get_landing_jobs_404(authenticated_client):
    # Fetch JSON data.
    response = authenticated_client.get(
        "/landing_jobs/20000",
        follow=True,
    )
    assert response.status_code == 404, (
        "Incorrect status code from GET /landing_jobs/ for non-existent job"
    )
    assert response.json()["title"] == "Landing job not found"
    assert response.json()["detail"] == "A landing job with ID 20000 was not found."


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_with_flags(
    user,
    phabdouble,
    monkeypatch,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo(name="mozilla-new")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)
    phabdouble.reviewer(r1, reviewer)

    test_flags = ["VALIDFLAG1", "VALIDFLAG2"]

    mock_format_commit_message = MagicMock()
    mock_format_commit_message.return_value = "Mock formatted commit message."
    monkeypatch.setattr(
        "lando.api.legacy.api.transplants.format_commit_message",
        mock_format_commit_message,
    )

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "flags": test_flags,
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ],
        },
    )
    assert status_code == 202
    assert mock_format_commit_message.call_count == 1
    assert test_flags in mock_format_commit_message.call_args[0]


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_with_invalid_flags(
    user,
    phabdouble,
    monkeypatch,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo(name="mozilla-new")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)
    phabdouble.reviewer(r1, reviewer)

    test_flags = ["VALIDFLAG1", "INVALIDFLAG"]

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "flags": test_flags,
                "landing_path": [
                    {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
                ],
            },
        )
    assert exc_info.value.status == 400


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_legacy_repo_checkin_project_removed(
    phabdouble,
    checkin_project,
    user,
    monkeypatch,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    repo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    d = phabdouble.diff()
    r = phabdouble.revision(diff=d, repo=repo, projects=[checkin_project])
    phabdouble.reviewer(r, reviewer)

    mock_remove = MagicMock(admin_remove_phab_project)
    monkeypatch.setattr(
        "lando.api.legacy.api.transplants.admin_remove_phab_project", mock_remove
    )

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {"landing_path": [{"revision_id": "D{}".format(r["id"]), "diff_id": d["id"]}]},
    )
    assert status_code == 202
    assert mock_remove.apply_async.called
    _, call_kwargs = mock_remove.apply_async.call_args
    assert call_kwargs["args"] == (r["phid"], checkin_project["phid"])


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_repo_checkin_project_removed(
    user,
    phabdouble,
    checkin_project,
    mocked_repo_config,
    monkeypatch,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo(name="mozilla-new")
    reviewer = phabdouble.user(username="reviewer")

    d = phabdouble.diff()
    r = phabdouble.revision(diff=d, repo=repo, projects=[checkin_project])
    phabdouble.reviewer(r, reviewer)

    mock_remove = MagicMock(admin_remove_phab_project)
    monkeypatch.setattr(
        "lando.api.legacy.api.transplants.admin_remove_phab_project", mock_remove
    )

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {"landing_path": [{"revision_id": "D{}".format(r["id"]), "diff_id": d["id"]}]},
    )
    assert status_code == 202
    assert mock_remove.apply_async.called
    call_kwargs = mock_remove.apply_async.call_args[1]
    assert call_kwargs["args"] == (r["phid"], checkin_project["phid"])


@pytest.mark.django_db(transaction=True)
@pytest.mark.django_db
@pytest.mark.parametrize(
    "superuser,user_perms,group_perms",
    (
        (False, [], []),
        (False, [], ["scm_level_3"]),
        (True, [], []),
        (True, [], ["scm_level_3"]),
    ),
)
def test_integrated_transplant_without_permissions(
    scm_user: Callable,
    make_superuser: Callable,
    phabdouble: PhabricatorDouble,
    mocked_repo_config: mock.Mock,
    release_management_project: dict[str, Any],
    needs_data_classification_project: dict[str, Any],
    superuser: bool,
    user_perms: list[str],
    group_perms: list[str],
):
    """Test that a user without permissions gets blocked."""
    # Create a user with no permissions
    user_without_perms = scm_user(
        [Permission.objects.get(codename=perm) for perm in user_perms],
        "password",
        [Permission.objects.get(codename=perm) for perm in group_perms],
    )

    if superuser:
        user_without_perms = make_superuser(user_without_perms)

    repo = phabdouble.repo(name="mozilla-central")
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user_without_perms,
            {
                "landing_path": [
                    {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
                ]
            },
        )

    assert exc_info.value.status == 400
    assert (
        "You have insufficient permissions to land or your access has expired. "
        "main.scm_level_3 is required. See the FAQ for help."
    ) in exc_info.value.extra["blocker"]


@pytest.mark.django_db(transaction=True)
def test_transplant_wrong_landing_path_format(user, phabdouble):
    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {"landing_path": [{"revision_id": 1, "diff_id": 1}]},
        )
    assert exc_info.value.status == 400

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {"landing_path": [{"revision_id": "1", "diff_id": 1}]},
        )
    assert exc_info.value.status == 400

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {"landing_path": [{"revision_id": "D1"}]},
        )
    assert exc_info.value.status == 400


@pytest.mark.django_db(transaction=True)
def test_transplant_landing_path_revision_outside_stack(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    first, last = new_landing_stack(phabdouble, 2)
    diff = phabdouble.diff()
    other = phabdouble.revision(diff=diff, repo=phabdouble.repo())

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "landing_path": [
                    first,
                    {"revision_id": f"D{other['id']}", "diff_id": diff["id"]},
                    last,
                ]
            },
        )
    assert exc_info.value.status == 400
    assert exc_info.value.detail == "The provided stack_data is not valid."


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_diff_not_in_revision(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo()
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)
    d2 = phabdouble.diff()
    phabdouble.revision(diff=d2, repo=repo)

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "landing_path": [
                    {"revision_id": "D{}".format(r1["id"]), "diff_id": d2["id"]}
                ]
            },
        )
    assert exc_info.value.status == 400
    assert "A requested diff is not the latest." in exc_info.value.extra["blocker"]


@pytest.mark.django_db(transaction=True)
def test_transplant_hidden_stack_revision_returns_404(
    app,
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    landing_path = new_landing_stack(phabdouble, 3)
    hidden_id = int(landing_path[1]["revision_id"][1:])
    call_conduit = PhabricatorClient.call_conduit

    def hide_middle_revision(client, method, **kwargs):
        result = call_conduit(method, **kwargs)
        if method == "differential.revision.search":
            result["data"] = [r for r in result["data"] if r["id"] != hidden_id]
        return result

    with (
        mock.patch.object(PhabricatorClient, "call_conduit", hide_middle_revision),
        pytest.raises(LegacyAPIException) as exc_info,
    ):
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {"landing_path": landing_path},
        )
    assert exc_info.value.status == 404
    assert exc_info.value.json_detail["detail"] == "Stack Not Found"


@pytest.mark.django_db(transaction=True)
def test_transplant_nonexisting_revision_returns_404(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
):
    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {"landing_path": [{"revision_id": "D1", "diff_id": 1}]},
        )
    assert exc_info.value.status == 404
    assert exc_info.value.json_detail["detail"] == "Stack Not Found"


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_revision_with_no_repo(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
):
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1)

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "landing_path": [
                    {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
                ]
            },
        )
    assert exc_info.value.status == 400
    assert (
        "Landing repository is missing for this landing."
        in exc_info.value.extra["blocker"]
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_revision_with_unmapped_repo(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
):
    repo = phabdouble.repo(name="notsupported")
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)

    with pytest.raises(LegacyAPIException) as exc_info:
        legacy_api_transplants.post(
            phabdouble.get_phabricator_client(),
            user,
            {
                "landing_path": [
                    {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
                ]
            },
        )
    assert exc_info.value.status == 400
    assert (
        "Landing repository is missing for this landing."
        in exc_info.value.extra["blocker"]
    )


@pytest.mark.django_db(transaction=True)
def test_integrated_transplant_sec_approval_group_is_excluded_from_reviewers_list(
    app,
    user,
    phabdouble,
    sec_approval_project,
    release_management_project,
    needs_data_classification_project,
    register_codefreeze_uri,
    mocked_repo_config,
):
    repo = phabdouble.repo()
    reviewer = phabdouble.user(username="normal_reviewer")

    diff = phabdouble.diff()
    revision = phabdouble.revision(diff=diff, repo=repo)
    phabdouble.reviewer(revision, reviewer)
    phabdouble.reviewer(revision, sec_approval_project)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(revision["id"]), "diff_id": diff["id"]}
            ]
        },
    )
    assert status_code == 202

    # Check the transplanted patch for our alternate commit message.
    transplanted_patch = Revision.get_from_revision_id(revision["id"])
    assert transplanted_patch is not None, "Transplanted patch should be retrievable."
    assert sec_approval_project["name"] not in transplanted_patch.patch


@pytest.fixture
def merge_conflict_stack(
    phabdouble: PhabricatorDouble, user: User, create_state: Callable
) -> Callable:
    """Build a two revision stack and a state assessing a landing of both.

    The returned callable takes the merge conflict status payload to set on the
    tip and on the root of the stack, and returns a `(revision, diff)` tuple per
    revision, ordered from the root, along with the `StackAssessmentState` for
    landing the whole stack.
    """

    def merge_conflict_stack_handler(
        tip_status: dict | None = None, root_status: dict | None = None
    ) -> tuple[list[tuple[dict, dict]], StackAssessmentState]:
        repo = phabdouble.repo()

        root_diff = phabdouble.diff()
        root = phabdouble.revision(
            diff=root_diff, repo=repo, merge_conflict_status=root_status
        )

        tip_diff = phabdouble.diff()
        tip = phabdouble.revision(
            diff=tip_diff,
            repo=repo,
            depends_on=[root],
            merge_conflict_status=tip_status,
        )

        attachments = {"reviewers": True, "reviewers-extra": True, "projects": True}
        revisions = [
            phabdouble.api_object_for(revision, attachments=attachments)
            for revision in (root, tip)
        ]
        diffs = [
            phabdouble.api_object_for(diff, attachments={"commits": True})
            for diff in (root_diff, tip_diff)
        ]

        stack_state = create_state(
            revisions[-1],
            landing_path=[(root["id"], root_diff["id"]), (tip["id"], tip_diff["id"])],
            lando_user=user,
        )

        return list(zip(revisions, diffs, strict=True)), stack_state

    return merge_conflict_stack_handler


@pytest.mark.django_db
def test_warning_merge_conflict_warns_on_landing_tip(
    merge_conflict_stack: Callable, merge_conflict_status: Callable
):
    """A conflict recorded on the tip warns, since it describes the whole landing."""
    revision_diffs, stack_state = merge_conflict_stack(
        tip_status=merge_conflict_status()
    )
    (root_revision, root_diff), (tip_revision, tip_diff) = revision_diffs

    warning = warning_merge_conflict(tip_revision, tip_diff, stack_state)

    assert warning is not None, (
        "A conflict on the landing tip should produce a warning."
    )
    assert warning.display == "Phabricator has detected a merge conflict.", (
        "The warning should be displayed as a merge conflict."
    )
    assert "diff 456" in warning.details, (
        "The warning should name the diff the check ran against."
    )
    assert f"base commit {'a' * 40}" in warning.details, (
        "The warning should name the base commit the check ran against."
    )
    assert "2025-09-04 16:00 UTC" in warning.details, (
        "The warning should name the time the check last ran."
    )
    assert "may no longer apply" not in warning.details, (
        "A fresh verdict should not be reported as out of date."
    )

    assert warning_merge_conflict(root_revision, root_diff, stack_state) is None, (
        "A revision below the landing tip should not warn."
    )


@pytest.mark.django_db
def test_warning_merge_conflict_ignores_status_below_the_tip(
    merge_conflict_stack: Callable, merge_conflict_status: Callable
):
    """A conflict recorded below the tip describes a landing nobody requested."""
    revision_diffs, stack_state = merge_conflict_stack(
        root_status=merge_conflict_status()
    )

    assert all(
        warning_merge_conflict(revision, diff, stack_state) is None
        for revision, diff in revision_diffs
    ), "A conflict below the landing tip should not warn."


@pytest.mark.django_db
def test_warning_merge_conflict_reports_a_stale_verdict(
    merge_conflict_stack: Callable, merge_conflict_status: Callable
):
    """A verdict computed for an earlier diff is flagged as possibly out of date."""
    revision_diffs, stack_state = merge_conflict_stack(
        tip_status=merge_conflict_status(isStale=True)
    )
    tip_revision, tip_diff = revision_diffs[-1]

    warning = warning_merge_conflict(tip_revision, tip_diff, stack_state)

    assert warning is not None, "A stale conflict should still warn."
    assert "may no longer apply" in warning.details, (
        "The warning should say a stale verdict may be out of date."
    )


@pytest.mark.django_db
def test_warning_merge_conflict_without_landing_assessment(
    phabdouble: PhabricatorDouble,
    create_state: Callable,
    merge_conflict_status: Callable,
):
    """Rendering the stack page assesses every revision without a landing request.

    `lando.api.legacy.api.stacks.get` builds a `StackAssessmentState` with no
    landing assessment, so there is no landing path whose last revision the verdict
    would describe. Every revision must stay quiet rather than warn about a landing
    the user has not asked for.
    """
    revision = phabdouble.api_object_for(
        phabdouble.revision(merge_conflict_status=merge_conflict_status()),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_merge_conflict(revision, {}, stack_state) is None, (
        "A stack assessment with no landing path should not warn."
    )


@pytest.mark.django_db(transaction=True)
def test_dryrun_merge_conflict_warns(
    user: User,
    phabdouble: PhabricatorDouble,
    mocked_repo_config: None,
    release_management_project: dict,
    needs_data_classification_project: dict,
    merge_conflict_status: Callable,
):
    """A merge conflict on the landing tip surfaces as a warning from a dryrun."""
    repo = phabdouble.repo()

    root_diff = phabdouble.diff()
    root = phabdouble.revision(diff=root_diff, repo=repo)

    tip_diff = phabdouble.diff()
    tip = phabdouble.revision(
        diff=tip_diff,
        repo=repo,
        depends_on=[root],
        merge_conflict_status=merge_conflict_status(),
    )

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(root["id"]), "diff_id": root_diff["id"]},
                {"revision_id": "D{}".format(tip["id"]), "diff_id": tip_diff["id"]},
            ]
        },
    )

    displays = [warning["display"] for warning in result["warnings"]]

    assert "Phabricator has detected a merge conflict." in displays, (
        "A dryrun should warn about a merge conflict detected by Phabricator."
    )


@pytest.mark.django_db
def test_warning_wip_commit_message(phabdouble, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(
            title="WIP: Bug 123: test something r?reviewer",
            status=PhabricatorRevisionStatus.ACCEPTED,
        ),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(revision)

    assert warning_wip_commit_message(revision, {}, stack_state) is not None


@pytest.mark.django_db(transaction=True)
def test_unresolved_comment_warn(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    """Ensure a warning is generated when a revision has unresolved comments.

    This test sets up a revision and adds a resolved comment and dummy
    transaction. Sending a request should not generate a warning at this
    stage.

    Adding an unresolved comment and making the request again should
    generate a warning.
    """
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))
    phabdouble.transaction(
        transaction_type="inline",
        object=r1,
        comments=["this is done"],
        fields={"isDone": True},
    )
    phabdouble.transaction("dummy", r1)

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    assert not result["warnings"], (
        "warnings should be empty for a revision without unresolved comments"
    )

    phabdouble.transaction(
        transaction_type="inline",
        object=r1,
        comments=["this is not done"],
        fields={"isDone": False},
    )

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]}
            ]
        },
    )

    assert result["warnings"], (
        "warnings should not be empty for a revision with unresolved comments"
    )
    assert result["warnings"][0]["display"] == "Revision has unresolved comments.", (
        "the warning display should match warning_unresolved_comments"
    )


@pytest.mark.django_db(transaction=True)
def test_unresolved_comment_stack(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
):
    """
    Ensure a warning is generated when a revision in the stack has unresolved comments.

    This test sets up a stack and adds a transaction to each revision, including
    unresolved comments and a dummy transaction.
    """
    repo = phabdouble.repo()
    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)
    phabdouble.reviewer(r1, phabdouble.user(username="reviewer"))

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=repo, depends_on=[r1])
    phabdouble.reviewer(r2, phabdouble.user(username="reviewer"))

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=repo, depends_on=[r2])
    phabdouble.reviewer(r3, phabdouble.user(username="reviewer"))

    phabdouble.transaction(
        transaction_type="inline",
        object=r1,
        comments=["this is not done"],
        fields={"isDone": False},
    )

    phabdouble.transaction(
        transaction_type="inline",
        object=r2,
        comments=["this is not done"],
        fields={"isDone": False},
    )

    phabdouble.transaction(
        transaction_type="inline",
        object=r3,
        comments=["this is done"],
        fields={"isDone": True},
    )

    phabdouble.transaction("dummy", r3)

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
                {"revision_id": "D{}".format(r3["id"]), "diff_id": d3["id"]},
            ]
        },
    )

    assert result["warnings"], (
        "warnings should not be empty for a stack with unresolved comments"
    )
    assert result["warnings"][0]["display"] == "Revision has unresolved comments.", (
        "the warning display should match warning_unresolved_comments"
    )


def test_get_parsed_diffs_batches(phabdouble):
    revisions = [phabdouble.revision(diff=phabdouble.diff()) for _ in range(51)]
    phab = phabdouble.get_phabricator_client()
    stack_data = request_extended_revision_data(phab, [r["phid"] for r in revisions])

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as mock_call_conduit:
        parsed_diffs = get_parsed_diffs(phab, stack_data)

    assert sorted(
        len(call.kwargs["diffIDs"]) for call in mock_call_conduit.call_args_list
    ) == [1, 25, 25], "The raw diffs should be requested 25 at a time."
    assert len(parsed_diffs) == len(revisions)


def test_get_parsed_diffs_failed_batch_requested_one_at_a_time(phabdouble):
    revisions = [phabdouble.revision(diff=phabdouble.diff()) for _ in range(3)]
    phab = phabdouble.get_phabricator_client()
    stack_data = request_extended_revision_data(phab, [r["phid"] for r in revisions])
    call_conduit = PhabricatorClient.call_conduit
    requested = []

    def fail_batches(client, method, **kwargs):
        requested.append(len(kwargs["diffIDs"]))
        if len(kwargs["diffIDs"]) > 1:
            raise PhabricatorCommunicationException("Response too large.")
        return call_conduit(method, **kwargs)

    with mock.patch.object(PhabricatorClient, "call_conduit", fail_batches):
        parsed_diffs = get_parsed_diffs(phab, stack_data)

    assert requested == [3, 1, 1, 1], (
        "A failed batch should be requested one diff at a time."
    )
    assert len(parsed_diffs) == len(revisions)


def test_get_parsed_diffs_failed_single_diff_raises(phabdouble):
    revision = phabdouble.revision(diff=phabdouble.diff())
    phab = phabdouble.get_phabricator_client()
    stack_data = request_extended_revision_data(phab, [revision["phid"]])

    with (
        mock.patch.object(
            PhabricatorClient,
            "call_conduit",
            side_effect=PhabricatorCommunicationException("Unreachable."),
        ),
        pytest.raises(PhabricatorCommunicationException),
    ):
        get_parsed_diffs(phab, stack_data)


def test_get_parsed_diffs_cached(phabdouble, locmem_cache):
    revisions = [phabdouble.revision(diff=phabdouble.diff()) for _ in range(2)]
    phab = phabdouble.get_phabricator_client()
    stack_data = request_extended_revision_data(phab, [r["phid"] for r in revisions])
    diff_ids = [
        stack_data.diffs[revision["fields"]["diffPHID"]]["id"]
        for revision in stack_data.revisions.values()
    ]
    cache.set(parsed_diff_cache_key(diff_ids[0]), [{"filename": "cached"}])

    with mock.patch.object(
        PhabricatorClient, "call_conduit", wraps=PhabricatorClient.call_conduit
    ) as mock_call_conduit:
        parsed_diffs = get_parsed_diffs(phab, stack_data)

    assert [call.kwargs["diffIDs"] for call in mock_call_conduit.call_args_list] == [
        diff_ids[1:]
    ], "Only the diffs missing from the cache should be requested."
    assert parsed_diffs[diff_ids[0]] == [{"filename": "cached"}]
    assert parsed_diffs[diff_ids[1]] and all(
        set(parsed) == {"filename", "modes"} for parsed in parsed_diffs[diff_ids[1]]
    ), "Only the file names and modes should be kept."
    assert cache.get(parsed_diff_cache_key(diff_ids[1])) == parsed_diffs[diff_ids[1]]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path_length", [1, 2, 3])
def test_dryrun_from_state_matches_dryrun(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    path_length,
):
    repo = phabdouble.repo()
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=repo)
    phabdouble.reviewer(r1, reviewer)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=repo, depends_on=[r1])
    phabdouble.transaction(
        transaction_type="inline",
        object=r2,
        comments=["this is not done"],
        fields={"isDone": False},
    )

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(
        diff=d3, repo=phabdouble.repo(name="not-mozilla-central"), depends_on=[r2]
    )
    phabdouble.reviewer(r3, reviewer)

    data = {
        "landing_path": [
            {"revision_id": f"D{r['id']}", "diff_id": d["id"]}
            for r, d in [(r1, d1), (r2, d2), (r3, d3)][:path_length]
        ]
    }

    phab = phabdouble.get_phabricator_client()
    stack, stack_state = legacy_api.stacks.get_with_assessment_state(phab, r3["id"])
    blocked_before = {
        phid: list(attrs["blocked"]) for phid, attrs in stack["stack"].nodes.items()
    }

    result = legacy_api_transplants.dryrun_from_state(stack_state, user, data)

    assert result == legacy_api_transplants.dryrun(phab, user, data), (
        "Reusing the stack state should give the same assessment as a fresh dryrun."
    )
    assert {
        phid: attrs["blocked"] for phid, attrs in stack["stack"].nodes.items()
    } == blocked_before, "The dryrun should not modify the stack's blocked reasons."


@pytest.mark.django_db
def test_queries_do_not_grow_with_stack(
    user,
    phabdouble,
    mocked_repo_config,
    release_management_project,
    needs_data_classification_project,
    sec_approval_project,
    secure_project,
    make_landing_job,
    repo_mc,
):
    repo = phabdouble.repo()
    target_repo = repo_mc(SCMType.GIT)
    phab = phabdouble.get_phabricator_client()

    def count_queries(stack_size: int) -> tuple[int, int]:
        revisions, diffs = [], []
        for _ in range(stack_size):
            diffs.append(phabdouble.diff())
            revisions.append(
                phabdouble.revision(
                    diff=diffs[-1], repo=repo, depends_on=revisions[-1:]
                )
            )
        landing_path = [
            (revision["id"], diff["id"])
            for revision, diff in zip(revisions, diffs, strict=True)
        ]
        make_landing_job(
            target_repo=target_repo,
            landing_path=landing_path,
            status=JobStatus.LANDED,
        )
        for revision_id, diff_id in landing_path:
            DiffWarning.objects.create(
                revision_id=revision_id,
                diff_id=diff_id,
                group=DiffWarningGroup.GENERAL,
                data={"message": "warning"},
            )
        data = {
            "landing_path": [
                {"revision_id": f"D{revision_id}", "diff_id": diff_id}
                for revision_id, diff_id in landing_path
            ]
        }
        with CaptureQueriesContext(connection) as dryrun_queries:
            legacy_api_transplants.dryrun(phab, user, data)
        with CaptureQueriesContext(connection) as stack_queries:
            legacy_api.stacks.get(phab, revisions[-1]["id"])
        return len(dryrun_queries), len(stack_queries)

    count_queries(1)
    assert count_queries(2) == count_queries(6), (
        "Assessing a stack with landing history should not query for each revision."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [
        s
        for s in PhabricatorRevisionStatus
        if s is not PhabricatorRevisionStatus.CHANGES_PLANNED
    ],
)
def test_check_author_planned_changes_changes_not_planned(
    phabdouble, status, create_state
):
    revision = phabdouble.api_object_for(
        phabdouble.revision(status=status),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    stack_state = create_state(revision)
    assert (
        blocker_author_planned_changes(
            revision=revision, diff={}, stack_state=stack_state
        )
        is None
    )


@pytest.mark.django_db
def test_check_author_planned_changes_changes_planned(phabdouble, create_state):
    revision = phabdouble.api_object_for(
        phabdouble.revision(status=PhabricatorRevisionStatus.CHANGES_PLANNED),
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    stack_state = create_state(revision)
    assert (
        blocker_author_planned_changes(
            revision=revision, diff={}, stack_state=stack_state
        )
        is not None
    )


@pytest.mark.django_db
@pytest.mark.parametrize("status", list(ReviewerStatus))
def test_relman_approval_status(
    status,
    phabdouble,
    mocked_repo_config,
    create_state,
    release_management_project,
    needs_data_classification_project,
):
    """Check only an approval from relman allows landing"""
    repo = phabdouble.repo(name="uplift-target")
    repos = Repo.get_mapping()
    assert repos["uplift-target"].approval_required is True

    # Add relman as reviewer with specified status
    revision = phabdouble.revision(repo=repo, uplift="blah blah")
    phabdouble.reviewer(
        revision,
        release_management_project,
        status=status,
    )

    # Add a some extra reviewers
    for i in range(3):
        phabdouble.reviewer(revision, phabdouble.user(username=f"reviewer-{i}"))

    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(phab_revision)
    output = blocker_uplift_approval(
        revision=phab_revision, diff={}, stack_state=stack_state
    )
    if status == ReviewerStatus.ACCEPTED:
        assert output is None
    else:
        assert output == (
            "The release-managers group did not accept the stack: you need to wait "
            "for a group approval from release-managers, or request a new review."
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ai_change,hackbot_resolution,expected",
    (
        ({"status": "none"}, False, None),
        ({"status": "approved", "kind": "merge-conflict"}, True, None),
        ({"status": "lapsed", "kind": "merge-conflict"}, True, None),
        (
            {"status": "pending", "kind": "merge-conflict"},
            True,
            "Hackbot resolved a merge conflict in this revision. Check the "
            'resolution, then use "Approve AI Change" on Phabricator.',
        ),
        (
            {"status": "pending", "kind": "requested-edit"},
            False,
            "This revision has an AI change waiting for approval. Check it, then "
            'use "Approve AI Change" on Phabricator.',
        ),
        (
            {"status": "none"},
            True,
            "Hackbot resolved a merge conflict in this revision, but Lando could "
            "not request approval of the resolution on Phabricator.",
        ),
    ),
)
def test_blocker_ai_change_not_approved(
    phabdouble,
    create_state,
    user,
    repo_mc,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    ai_change: dict,
    hackbot_resolution: bool,
    expected: str | None,
):
    revision = phabdouble.revision(ai_change=ai_change)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    if hackbot_resolution:
        uplift_revision = create_patch_revision(1, patch=normal_patch(0))
        job = make_uplift_job_with_revisions(
            repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True),
            user,
            [uplift_revision],
        )
        make_hackbot_resolution(
            job, uplift_revision, uplift_revision_ids=[9999, revision["id"]]
        )

    assert (
        blocker_ai_change_not_approved(
            revision=phab_revision, diff={}, stack_state=create_state(phab_revision)
        )
        == expected
    ), (
        "An AI change should block landing while it's pending, or when Lando "
        "recorded one but Phabricator has no request."
    )


@pytest.mark.django_db
def test_relman_approval_missing(
    phabdouble,
    mocked_repo_config,
    create_state,
    release_management_project,
    needs_data_classification_project,
):
    """A repo with an approval required needs relman as reviewer"""
    repo = phabdouble.repo(name="uplift-target")
    repos = Repo.get_mapping()
    assert repos["uplift-target"].approval_required is True

    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(phab_revision)
    assert blocker_uplift_approval(
        revision=phab_revision, diff={}, stack_state=stack_state
    ) == (
        "The release-managers group did not accept the stack: "
        "you need to wait for a group approval from release-managers, "
        "or request a new review."
    )


@pytest.mark.django_db
def test_revision_has_data_classification_tag(
    phabdouble, create_state, needs_data_classification_project
):
    repo = phabdouble.repo()
    revision = phabdouble.revision(
        repo=repo, projects=[needs_data_classification_project]
    )
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(phab_revision)

    assert blocker_revision_data_classification(
        revision=phab_revision, diff={}, stack_state=stack_state
    ) == (
        "Revision makes changes to data collection and "
        "should have its data classification assessed before landing. "
        "See the Herald comment on your revision."
    ), "Revision with data classification project tag should be blocked from landing."

    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    stack_state = create_state(phab_revision)
    assert (
        blocker_revision_data_classification(
            revision=phab_revision, diff={}, stack_state=stack_state
        )
        is None
    ), "Revision with no data classification tag should not be blocked from landing."


@pytest.mark.django_db
@pytest.mark.parametrize(
    "superuser,user_perms,group_perms,should_allow",
    (
        (False, [], [], False),
        (False, [], ["scm_level_3"], False),
        (False, ["scm_level_3"], [], True),
        (True, [], [], False),
        (True, [], ["scm_level_3"], False),
        (True, ["scm_level_3"], [], True),
    ),
)
def test_blocker_scm_permission(
    phabdouble: PhabricatorDouble,
    create_state: Callable,
    scm_user: Callable,
    make_superuser: Callable,
    user_perms: list[str],
    group_perms: list[str],
    superuser: bool,
    should_allow: bool,
):
    repo = phabdouble.repo()
    # Create a revision/diff pair without NSPR or NSS changes.
    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_normal = phabdouble.diff(revision=revision)

    user = scm_user(
        [Permission.objects.get(codename=perm) for perm in user_perms],
        "password",
        [Permission.objects.get(codename=perm) for perm in group_perms],
    )

    if superuser:
        user = make_superuser(user)

    mock_landing_assessment = mock.MagicMock()
    mock_landing_assessment.lando_user = user

    stack_state = create_state(phab_revision, mock_landing_assessment)

    blocker = blocker_user_scm_level(
        revision=phab_revision, diff=diff_normal, stack_state=stack_state
    )

    if should_allow:
        assert blocker is None, "User with direct required SCM level should be allowed"
    else:
        assert blocker == (
            "You have insufficient permissions to land or your access has expired. "
            "main.scm_level_3 is required. See the FAQ for help."
        ), "User without direct required SCM level should be rejected"


@pytest.mark.django_db
def test_blocker_nsprnss_files(phabdouble, create_state, get_failing_check_diff):
    repo = phabdouble.repo()

    # Create a revision/diff pair without NSPR or NSS changes.
    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_normal = phabdouble.diff(revision=revision)

    # Create a revision/diff pair with an NSPR change, and commit message allowing it.
    revision_nspr_allowed = phabdouble.revision(
        repo=repo, depends_on=[revision], title="UPGRADE_NSPR_RELEASE"
    )
    phab_revision_nspr_allowed = phabdouble.api_object_for(
        revision_nspr_allowed,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_nspr_allowed = phabdouble.diff(
        rawdiff=get_failing_check_diff("nspr"), revision=revision_nspr_allowed
    )

    # Create a revision/diff pair with an NSS change, and commit message allowing it.
    revision_nss_allowed = phabdouble.revision(
        repo=repo, depends_on=[revision_nspr_allowed], title="UPGRADE_NSS_RELEASE"
    )
    phab_revision_nss_allowed = phabdouble.api_object_for(
        revision_nss_allowed,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_nss_allowed = phabdouble.diff(
        rawdiff=get_failing_check_diff("nss"), revision=revision_nss_allowed
    )

    # Create a revision/diff pair with an NSPR change.
    revision_nspr = phabdouble.revision(repo=repo, depends_on=[revision_nss_allowed])
    phab_revision_nspr = phabdouble.api_object_for(
        revision_nspr,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_nspr = phabdouble.diff(
        rawdiff=get_failing_check_diff("nspr"), revision=revision_nspr
    )

    # Create a revision/diff pair with an NSS change.
    revision_nss = phabdouble.revision(repo=repo, depends_on=[revision_nspr])
    phab_revision_nss = phabdouble.api_object_for(
        revision_nss,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_nss = phabdouble.diff(
        rawdiff=get_failing_check_diff("nss"), revision=revision_nss
    )

    stack_state = create_state(phab_revision_nss)

    assert (
        blocker_prevent_nsprnss_files(
            revision=phab_revision, diff=diff_normal, stack_state=stack_state
        )
        is None
    ), "Diff without NSS or NSPR changes should pass the check."

    assert (
        blocker_prevent_nsprnss_files(
            revision=phab_revision_nspr_allowed,
            diff=diff_nspr_allowed,
            stack_state=stack_state,
        )
        is None
    ), "Diff with explicit NSPR changes should pass the check."

    assert (
        blocker_prevent_nsprnss_files(
            revision=phab_revision_nss_allowed,
            diff=diff_nss_allowed,
            stack_state=stack_state,
        )
        is None
    ), "Diff with explicit NSS changes should pass the check."

    assert blocker_prevent_nsprnss_files(
        revision=phab_revision_nspr,
        diff=diff_nspr,
        stack_state=stack_state,
    ) == (
        "Revision makes changes to restricted directories: "
        + "vendored NSPR directories: `nsprpub/.keep`."
    ), "Diff with NSPR changes should fail the check."

    assert blocker_prevent_nsprnss_files(
        revision=phab_revision_nss,
        diff=diff_nss,
        stack_state=stack_state,
    ) == (
        "Revision makes changes to restricted directories: "
        + "vendored NSS directories: `security/nss/.keep`."
    ), "Diff with NSS changes should fail the check."


@pytest.mark.django_db
def test_blocker_prevent_dot_github(phabdouble, create_state, get_failing_check_diff):
    repo = phabdouble.repo()

    # Create a revision/diff pair without GitHub workflow changes.
    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_normal = phabdouble.diff(revision=revision)

    # Create a revision/diff pair with a GitHub workflow change, and title allowing it.
    revision_allowed = phabdouble.revision(
        repo=repo, depends_on=[revision], title="DOT_GITHUB_OVERRIDE"
    )
    phab_revision_allowed = phabdouble.api_object_for(
        revision_allowed,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_allowed = phabdouble.diff(
        rawdiff=get_failing_check_diff("dot_github"), revision=revision_allowed
    )

    # Create a revision/diff pair with a GitHub workflow change.
    revision_dot_github = phabdouble.revision(repo=repo, depends_on=[revision_allowed])
    phab_revision_dot_github = phabdouble.api_object_for(
        revision_dot_github,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_dot_github = phabdouble.diff(
        rawdiff=get_failing_check_diff("dot_github"), revision=revision_dot_github
    )

    stack_state = create_state(phab_revision_dot_github)

    assert (
        blocker_prevent_dot_github(
            revision=phab_revision, diff=diff_normal, stack_state=stack_state
        )
        is None
    ), "Diff without GitHub workflow changes should pass the check."

    assert (
        blocker_prevent_dot_github(
            revision=phab_revision_allowed,
            diff=diff_allowed,
            stack_state=stack_state,
        )
        is None
    ), "Diff with GitHub workflow changes and `DOT_GITHUB_OVERRIDE` should pass."

    assert blocker_prevent_dot_github(
        revision=phab_revision_dot_github,
        diff=diff_dot_github,
        stack_state=stack_state,
    ) == (
        "Revision makes changes to restricted directories: "
        + "GitHub workflows directory: `.github/workflows/.keep`. "
        + "To push this commit anyway and bypass this check, "
        + "include DOT_GITHUB_OVERRIDE in your commit message."
    ), "Diff with GitHub workflow changes and no override should fail the check."

    landing_repo = stack_state.landable_repos[repo["phid"]]
    landing_repo.hooks = [
        hook for hook in landing_repo.hooks if hook != PreventDotGithubCheck.name()
    ]
    assert (
        blocker_prevent_dot_github(
            revision=phab_revision_dot_github,
            diff=diff_dot_github,
            stack_state=stack_state,
        )
        is None
    ), "Check should be skipped when `PreventDotGithubCheck` is disabled on the repo."

    landing_repo.hooks.append(PreventDotGithubCheck.name())
    landing_repo.hooks_enabled = False
    assert (
        blocker_prevent_dot_github(
            revision=phab_revision_dot_github,
            diff=diff_dot_github,
            stack_state=stack_state,
        )
        is None
    ), "Check should be skipped when hooks are disabled on the repo."


@pytest.mark.django_db
def test_blocker_prevent_submodules(phabdouble, create_state, get_failing_check_diff):
    repo = phabdouble.repo()

    # Create a revision/diff pair without a submodule.
    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_normal = phabdouble.diff(revision=revision)

    # Create a revision/diff pair with a submodule.
    revision_submodule = phabdouble.revision(repo=repo, depends_on=[revision])
    phab_revision_submodule = phabdouble.api_object_for(
        revision_submodule,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_submodule = phabdouble.diff(
        rawdiff=get_failing_check_diff("submodule"), revision=revision_submodule
    )

    stack_state = create_state(phab_revision_submodule)

    assert (
        blocker_prevent_submodules(
            revision=phab_revision, diff=diff_normal, stack_state=stack_state
        )
        is None
    ), "Diff without submodules present should pass the check."

    assert (
        blocker_prevent_submodules(
            revision=phab_revision_submodule,
            diff=diff_submodule,
            stack_state=stack_state,
        )
        == "Revision introduces a Git submodule into the repository."
    ), "Diff with submodules present should fail the check."


@pytest.mark.django_db
def test_blocker_prevent_symlinks(phabdouble, create_state, get_failing_check_diff):
    repo = phabdouble.repo()

    # Create a revision/diff pair without a symlink.
    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_normal = phabdouble.diff(revision=revision)

    # Create a revision/diff pair with a symlink.
    revision_symlink = phabdouble.revision(repo=repo, depends_on=[revision])
    phab_revision_symlink = phabdouble.api_object_for(
        revision_symlink,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff_symlink = phabdouble.diff(
        rawdiff=get_failing_check_diff("symlink"), revision=revision_symlink
    )

    stack_state = create_state(phab_revision_symlink)

    assert (
        blocker_prevent_symlinks(
            revision=phab_revision, diff=diff_normal, stack_state=stack_state
        )
        is None
    ), "Diff without symlinks present should pass the check."

    assert (
        blocker_prevent_symlinks(
            revision=phab_revision_symlink, diff=diff_symlink, stack_state=stack_state
        )
        == "Revision introduces symlinks in the files `blahfile_symlink`."
    ), "Diff with symlinks present should fail the check."


@pytest.mark.django_db
def test_blocker_try_task_config_no_landing_state(
    phabdouble, mocked_repo_config, create_state, get_failing_check_diff
):
    repo = phabdouble.repo()

    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff = phabdouble.diff(
        revision=revision, rawdiff=get_failing_check_diff("try_task_config")
    )

    stack_state = create_state(phab_revision)

    assert (
        blocker_try_task_config(
            revision=phab_revision, diff=diff, stack_state=stack_state
        )
        == "Revision introduces the `try_task_config.json` file."
    ), "`try_task_config.json` should be rejected."


@pytest.mark.django_db
def test_blocker_try_task_config_landing_state_non_try(
    phabdouble, mocked_repo_config, create_state, get_failing_check_diff
):
    repo = phabdouble.repo()

    revision = phabdouble.revision(repo=repo)
    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )
    diff = phabdouble.diff(
        revision=revision, rawdiff=get_failing_check_diff("try_task_config")
    )

    stack_state = create_state(phab_revision)

    assert (
        blocker_try_task_config(
            revision=phab_revision, diff=diff, stack_state=stack_state
        )
        == "Revision introduces the `try_task_config.json` file."
    ), "`try_task_config.json` should be rejected."


@pytest.mark.parametrize(
    "updater_usernames,expected_details",
    [
        (["bob"], "Revision has multiple authors: alice, bob."),
        (["hackbot"], None),
        (["hackbot", "bob"], "Revision has multiple authors: alice, bob."),
    ],
)
@pytest.mark.django_db
def test_warning_multiple_authors(
    phabdouble, mocked_repo_config, create_state, updater_usernames, expected_details
):
    repo = phabdouble.repo()
    emails = {"hackbot": "hackbot@mozilla.tld"}

    # Alice authors the revision, then each updater uploads a new diff.
    alice = phabdouble.user(username="alice")
    revision = phabdouble.revision(repo=repo, author=alice)
    diff = phabdouble.diff(revision=revision, author=alice)
    for username in updater_usernames:
        updater = phabdouble.user(username=username, email=emails.get(username))
        diff = phabdouble.diff(revision=revision, author=updater)

    phab_revision = phabdouble.api_object_for(
        revision,
        attachments={"reviewers": True, "reviewers-extra": True, "projects": True},
    )

    stack_state = create_state(phab_revision)

    warning = warning_multiple_authors(phab_revision, diff, stack_state)
    assert (warning.details if warning else None) == expected_details, (
        "Diffs uploaded by Hackbot should not count as coming from another author."
    )


@pytest.mark.django_db
def test_phabdouble_diff_author_does_not_change_later_diffs(phabdouble):
    commits = [
        {
            "identifier": "b15b8fbc79c2c3977aff9e17f0dfcc34c66ec29f",
            "tree": None,
            "parents": ["cff9ba1622714e0dd82c39f912f405210489fce8"],
            "author": {
                "name": "Test User",
                "email": "test@example.com",
                "raw": '"Test User" <test@example.com>',
                "epoch": 1524854743,
            },
            "message": "This is the commit message.",
        }
    ]
    hackbot = phabdouble.user(username="hackbot", email="hackbot@example.com")
    phabdouble.diff(author=hackbot, commits=commits)

    later_diff = phabdouble.diff(commits=commits)

    assert later_diff["commits"][0]["author"]["email"] == "test@example.com", (
        "A diff's `author` shouldn't leak into `commits` shared with later diffs."
    )


@pytest.mark.django_db(transaction=True)
def test_diffwarnings_aggregation(
    user,
    phabdouble,
    release_management_project,
    needs_data_classification_project,
    mocked_repo_config,
):
    d1 = phabdouble.diff()
    d2 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabdouble.repo())
    r2 = phabdouble.revision(diff=d2, repo=phabdouble.repo(), depends_on=[r1])

    dw_message = "Some aggregatable message"
    for r, d in [(r1, d1), (r2, d2)]:
        phabdouble.reviewer(r, phabdouble.user(username="reviewer"))
        phabdouble.reviewer(r, phabdouble.project("reviewer2"))
        DiffWarning.objects.create(
            revision_id=r["id"],
            diff_id=d["id"],
            group=DiffWarningGroup.GENERAL,
            data={"message": dw_message},
        )

    # r1 has the same DiffWarning twice.
    DiffWarning.objects.create(
        revision_id=r1["id"],
        diff_id=d1["id"],
        group=DiffWarningGroup.GENERAL,
        data={"message": dw_message},
    )

    dw_message_other = "Some other message"
    DiffWarning.objects.create(
        revision_id=r1["id"],
        diff_id=d1["id"],
        group=DiffWarningGroup.GENERAL,
        data={"message": dw_message_other},
    )

    result = legacy_api_transplants.dryrun(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
            ]
        },
    )

    dw_both = [w for w in result["warnings"] if w["display"] == dw_message]
    assert len(dw_both) == 1, (
        f'Multiple warnings for "{dw_message}" should be aggregated in a single warning'
    )
    assert len(dw_both[0]["instances"]) == 3, (
        f'Unexpected number of instance(s) for "{dw_message}"'
    )

    dw_one = [w for w in result["warnings"] if w["display"] == dw_message_other]
    assert len(dw_one) == 1, f'Unexpected number of warning(s) for "{dw_message_other}"'
    assert len(dw_one[0]["instances"]) == 1, (
        f'Unexpected number of instance(s) for "{dw_message_other}"'
    )


@pytest.mark.django_db(transaction=True)
def test_transplant_on_linked_legacy_repo(
    app,
    user,
    phabdouble,
    register_codefreeze_uri,
    mocked_repo_config,
    repo_mc,
    needs_data_classification_project,
):
    new_repo = repo_mc(SCMType.GIT)
    new_repo.legacy_source = Repo.objects.get(name="mozilla-central")
    new_repo.save()
    phabrepo = phabdouble.repo(name="mozilla-central")
    reviewer = phabdouble.user(username="reviewer")

    d1 = phabdouble.diff()
    r1 = phabdouble.revision(diff=d1, repo=phabrepo)
    phabdouble.reviewer(r1, reviewer)

    d2 = phabdouble.diff()
    r2 = phabdouble.revision(diff=d2, repo=phabrepo, depends_on=[r1])
    phabdouble.reviewer(r2, reviewer)

    d3 = phabdouble.diff()
    r3 = phabdouble.revision(diff=d3, repo=phabrepo, depends_on=[r2])

    phabdouble.reviewer(r3, reviewer)

    result, status_code = legacy_api_transplants.post(
        phabdouble.get_phabricator_client(),
        user,
        {
            "landing_path": [
                {"revision_id": "D{}".format(r1["id"]), "diff_id": d1["id"]},
                {"revision_id": "D{}".format(r2["id"]), "diff_id": d2["id"]},
                {"revision_id": "D{}".format(r3["id"]), "diff_id": d3["id"]},
            ]
        },
    )
    assert status_code == 202
    assert "id" in result
    job_id = result["id"]

    # Get LandingJob object by its id
    job = LandingJob.objects.get(pk=job_id)
    assert job.id == job_id
    assert [
        (revision.revision_id, revision.diff_id) for revision in job.revisions.all()
    ] == [
        (r1["id"], d1["id"]),
        (r2["id"], d2["id"]),
        (r3["id"], d3["id"]),
    ]
    assert job.status == JobStatus.SUBMITTED
    assert job.target_repo == new_repo
    assert job.landed_phabricator_revisions == {1: 1, 2: 2, 3: 3}


def test_get_revisions_with_unresolved_comments_cached_per_modification(
    phabdouble, locmem_cache
):
    revisions = {
        f"PHID-DREV-{n}": {
            "id": n,
            "phid": f"PHID-DREV-{n}",
            "fields": {"dateModified": 1, "diffPHID": f"PHID-DIFF-{n}"},
        }
        for n in (1, 2)
    }
    stack_data = RevisionData(revisions, {}, {})
    phab = phabdouble.get_phabricator_client()

    with mock.patch.object(
        phab,
        "call_conduit",
        side_effect=lambda method, revisionPHIDs: [
            phid for phid in revisionPHIDs if phid == "PHID-DREV-1"
        ],
    ) as call_conduit:
        assert get_revisions_with_unresolved_comments(phab, stack_data) == {
            "PHID-DREV-1"
        }
        assert get_revisions_with_unresolved_comments(phab, stack_data) == {
            "PHID-DREV-1"
        }
        revisions["PHID-DREV-2"]["fields"]["dateModified"] = 2
        get_revisions_with_unresolved_comments(phab, stack_data)

    assert [
        conduit_call.kwargs["revisionPHIDs"]
        for conduit_call in call_conduit.call_args_list
    ] == [["PHID-DREV-1", "PHID-DREV-2"], ["PHID-DREV-2"]], (
        "Only revisions not cached as last modified should be requested."
    )
