from unittest.mock import MagicMock

import pytest

from lando.api.legacy.stacks import RevisionStack
from lando.jinja import tostatusbadgeclass, tostatusbadgename, uplift_status_label
from lando.main.models import JobStatus
from lando.main.models.uplift import (
    UpliftAssessment,
    UpliftJob,
    UpliftRevision,
    UpliftSubmission,
)
from lando.main.scm import SCMType
from lando.ui.uplift.context import (
    UpliftContext,
    UpliftTrainGroup,
    UpliftTrainOutcome,
    UpliftTrainRow,
)


def create_job(
    assessment: UpliftAssessment, target_repo, status=JobStatus.SUBMITTED, **fields
) -> UpliftJob:
    """Queue a job on `target_repo` from a new uplift request of `assessment`."""
    submission = UpliftSubmission.objects.create(
        requested_by=assessment.user,
        assessment=assessment,
        requested_revision_ids=[100],
    )
    return UpliftJob.objects.create(
        submission=submission,
        requester_email=assessment.user.email,
        status=status,
        target_repo=target_repo,
        **fields,
    )


@pytest.mark.django_db
def test_uplift_context_build_falls_back_on_stack_walk_error():
    """Test that UpliftContext.build() falls back to single revision on stack walk error.

    When iter_stack_from_root raises a ValueError (e.g., disconnected graph components),
    the build method should fall back to using just the current revision ID instead of
    crashing.
    """
    mock_stack = MagicMock(spec=RevisionStack)
    mock_stack.iter_stack_from_root.side_effect = ValueError(
        "Could not walk from a root node to PHID-REV-xyz."
    )

    mock_request = MagicMock()
    mock_request.user.is_authenticated = False

    revision_id = 123
    revision_phid = "PHID-REV-xyz"

    revisions = {
        revision_phid: {"id": f"D{revision_id}"},
    }

    context = UpliftContext.build(
        request=mock_request,
        revision_repo=None,
        revision_id=revision_id,
        revision_phid=revision_phid,
        revisions=revisions,
        stack=mock_stack,
    )

    assert context.request_form.initial["source_revisions"] == [revision_id], (
        "Form should be initialized with current revision."
    )


@pytest.mark.django_db
def test_uplift_context_build_walks_stack_successfully():
    """Test that UpliftContext.build() correctly walks the stack when possible."""
    # Create a simple linear stack: A -> B -> C (using PHIDs as node names).
    nodes = {"PHID-REV-a", "PHID-REV-b", "PHID-REV-c"}
    edges = {("PHID-REV-b", "PHID-REV-a"), ("PHID-REV-c", "PHID-REV-b")}
    stack = RevisionStack(nodes, edges)

    mock_request = MagicMock()
    mock_request.user.is_authenticated = False

    # We want to walk to node C. Revision IDs must be strings like "D123".
    revisions = {
        "PHID-REV-a": {"id": "D100"},
        "PHID-REV-b": {"id": "D200"},
        "PHID-REV-c": {"id": "D300"},
    }

    context = UpliftContext.build(
        request=mock_request,
        revision_repo=None,
        revision_id=300,
        revision_phid="PHID-REV-c",
        revisions=revisions,
        stack=stack,
    )

    assert context.request_form.initial["source_revisions"] == [
        100,
        200,
        300,
    ], "Should have walked from root A through B to C."


@pytest.mark.django_db
def test_card_carries_every_job_queued_from_its_assessment(
    user, repo_mc, django_assert_num_queries, uplift_assessment_answers
):
    """A submission is an assessment plus jobs, so all its jobs sit on one card.

    Requesting an uplift twice against the same assessment creates two
    submissions; both sets of jobs belong on that assessment's card.
    """
    bug_id = 424242
    beta = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    release = repo_mc(
        scm_type=SCMType.GIT, name="firefox-release", approval_required=True
    )

    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )

    jobs = [create_job(assessment, repo) for repo in (beta, release)]

    # An unrelated assessment's job must not leak onto the card.
    other_assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    other_job = create_job(other_assessment, beta)

    # Assessments, revision links, submissions, and jobs are fetched in bulk.
    with django_assert_num_queries(4):
        cards = UpliftContext.build_assessment_cards(
            bug_id, 100, None, is_uplift_revision=True
        )
    jobs_by_assessment = {
        card.assessment.pk: [
            row.job for group in card.train_groups for row in group.rows
        ]
        for card in cards
    }

    assert jobs_by_assessment[assessment.pk] == jobs, (
        "Both submissions' jobs should appear on the assessment's card."
    )
    assert jobs_by_assessment[other_assessment.pk] == [other_job], (
        "A card should only carry the jobs queued from its own assessment."
    )


@pytest.mark.django_db
def test_card_lists_the_revisions_an_uplift_was_requested_for(
    user, uplift_assessment_answers
):
    """Requesting an uplift records no revision link, so the card reads submissions.

    `UpliftRequestView` only stores `requested_revision_ids`, so without this
    the card would claim the assessment reaches no revisions at all.
    """
    bug_id = 515151
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    UpliftSubmission.objects.create(
        requested_by=user, assessment=assessment, requested_revision_ids=[100, 200]
    )

    (card,) = UpliftContext.build_assessment_cards(
        bug_id, 100, None, is_uplift_revision=True
    )

    assert card.requested_revision_ids == [100, 200], (
        "The card should list the revisions the uplift was requested for."
    )
    assert card.revision_ids == [], (
        "Requesting an uplift does not make a revision carry the form."
    )


@pytest.mark.django_db
def test_cards_include_assessments_authored_by_other_users(
    user, django_user_model, uplift_assessment_answers
):
    """A bug's assessments are shown whoever wrote them."""
    bug_id = 606060
    other_user = django_user_model.objects.create_user(
        username="colleague", email="colleague@example.com"
    )

    mine = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    theirs = UpliftAssessment.objects.create(
        user=other_user, bug_id=bug_id, **uplift_assessment_answers
    )

    cards = UpliftContext.build_assessment_cards(
        bug_id, 100, None, is_uplift_revision=True
    )

    assert [card.assessment for card in cards] == [mine, theirs], (
        "Both users' assessments should be shown, oldest first."
    )


@pytest.mark.django_db
def test_only_the_linked_assessments_card_is_marked_linked(
    user, uplift_assessment_answers
):
    """Just the assessment attached to the revision is flagged as linked."""
    bug_id = 707070
    revision_id = 100

    linked = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    UpliftRevision.link_revision_to_assessment(revision_id, linked)

    other = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )

    cards = {
        card.assessment.pk: card
        for card in UpliftContext.build_assessment_cards(
            bug_id, revision_id, linked, is_uplift_revision=True
        )
    }

    assert cards[linked.pk].is_linked, (
        "The assessment attached to the revision should be marked as linked."
    )
    assert cards[linked.pk].revision_ids == [revision_id], (
        "The linked card should list the revision carrying its form."
    )
    assert not cards[other.pk].is_linked, (
        "An assessment not attached to the revision should not be marked as linked."
    )


@pytest.mark.django_db
def test_mainline_revision_shows_only_the_uplifts_requested_from_it(
    user, uplift_assessment_answers
):
    """A mainline revision is not an uplift, so only its own uplift requests show.

    Other assessments on the bug belong to uplift revisions and would only
    invite writing or linking an assessment where none applies.
    """
    bug_id = 808080
    revision_id = 100

    requested = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    UpliftSubmission.objects.create(
        requested_by=user, assessment=requested, requested_revision_ids=[revision_id]
    )
    UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )

    mainline_cards = UpliftContext.build_assessment_cards(
        bug_id, revision_id, None, is_uplift_revision=False
    )
    uplift_cards = UpliftContext.build_assessment_cards(
        bug_id, revision_id, None, is_uplift_revision=True
    )

    assert [card.assessment for card in mainline_cards] == [requested], (
        "A mainline revision should only show the uplift requested from it."
    )
    assert len(uplift_cards) == 2, (
        "An uplift revision should show every assessment on the bug."
    )


@pytest.mark.django_db
def test_train_groups_list_each_jobs_stack_under_its_train(
    user, repo_mc, phabdouble, uplift_assessment_answers
):
    """A card groups its jobs by train, then the stacks linked from outside Lando.

    A revision a job created is that job's stack tip, so linking it to the
    assessment does not list it a second time.
    """
    bug_id = 949494
    beta = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    release = repo_mc(
        scm_type=SCMType.GIT, name="firefox-release", approval_required=True
    )
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    created = create_job(
        assessment, beta, JobStatus.LANDED, created_revision_ids=[301, 302]
    )
    conflicted = create_job(
        assessment,
        release,
        JobStatus.FAILED,
        error_breakdown={"failed_paths": [{"path": "file.txt"}]},
    )
    UpliftRevision.link_revision_to_assessment(302, assessment)
    resolution = phabdouble.revision(
        repo=phabdouble.repo(name=release.short_name), bug_id=bug_id
    )
    UpliftRevision.link_revision_to_assessment(resolution["id"], assessment)

    (card,) = UpliftContext.build_assessment_cards(
        bug_id,
        302,
        assessment,
        is_uplift_revision=True,
        phab=phabdouble.get_phabricator_client(),
    )

    assert card.train_groups == (
        UpliftTrainGroup(
            train=beta.name,
            rows=(
                UpliftTrainRow(
                    train=beta.name,
                    tip_revision_id=302,
                    outcome=UpliftTrainOutcome.CREATED_BY_LANDO,
                    job=created,
                ),
            ),
        ),
        UpliftTrainGroup(
            train=release.name,
            rows=(
                UpliftTrainRow(
                    train=release.name,
                    tip_revision_id=None,
                    outcome=UpliftTrainOutcome.MERGE_CONFLICT,
                    job=conflicted,
                ),
                UpliftTrainRow(
                    train=release.name,
                    tip_revision_id=resolution["id"],
                    outcome=UpliftTrainOutcome.SUBMITTED_WITH_MOZ_PHAB,
                ),
            ),
        ),
    ), "Each train should list its job, then the stack submitted outside Lando."


@pytest.mark.parametrize(
    "status,error_breakdown,has_hackbot_resolution,expected",
    [
        (JobStatus.LANDED, {}, False, UpliftTrainOutcome.CREATED_BY_LANDO),
        (JobStatus.LANDED, {}, True, UpliftTrainOutcome.CONFLICT_RESOLVED_BY_HACKBOT),
        (
            JobStatus.FAILED,
            {"failed_paths": []},
            False,
            UpliftTrainOutcome.MERGE_CONFLICT,
        ),
        (JobStatus.FAILED, {}, False, UpliftTrainOutcome.FAILED),
        (JobStatus.IN_PROGRESS, {}, False, UpliftTrainOutcome.IN_PROGRESS),
        (JobStatus.WAITING, {}, False, UpliftTrainOutcome.WAITING_ON_HACKBOT),
        (JobStatus.SUBMITTED, {}, False, UpliftTrainOutcome.QUEUED),
        (JobStatus.ABORTED, {}, False, UpliftTrainOutcome.CANCELLED),
    ],
)
def test_job_outcome_follows_its_status(
    status, error_breakdown, has_hackbot_resolution, expected
):
    """A job's row says what became of it, telling merge conflicts apart."""
    job = MagicMock(
        status=status,
        error_breakdown=error_breakdown,
        has_hackbot_resolution=has_hackbot_resolution,
    )

    assert UpliftTrainOutcome.for_job(job) == expected, (
        f"A `{status}` job should read `{expected.label}`."
    )


@pytest.mark.django_db
def test_authoring_an_assessment_needs_an_uplift_revision_a_bug_and_a_login(user):
    """The assessment forms are offered only to a logged-in user on an uplift.

    A mainline revision is not an uplift, so its assessments come from
    "Request Uplift" instead.
    """
    authenticated = MagicMock()
    authenticated.user.is_authenticated = True

    anonymous = MagicMock()
    anonymous.user.is_authenticated = False

    assert UpliftContext.can_author_assessment(authenticated, 123, True), (
        "A logged-in user on an uplift revision with a bug should get the forms."
    )
    assert not UpliftContext.can_author_assessment(authenticated, 123, False), (
        "A mainline revision should not offer the assessment forms."
    )
    assert not UpliftContext.can_author_assessment(authenticated, None, True), (
        "A revision with no bug has nothing to file an assessment against."
    )
    assert not UpliftContext.can_author_assessment(anonymous, 123, True), (
        "An anonymous user should not get the forms."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("with_phabricator", [False, True])
def test_train_stays_unknown_when_phabricator_cannot_say(
    user, phabdouble, with_phabricator, uplift_assessment_answers
):
    """A hand-linked stack keeps an unknown train without a lookup, or if it fails."""
    bug_id = 929292
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    UpliftRevision.link_revision_to_assessment(99999, assessment)

    (card,) = UpliftContext.build_assessment_cards(
        bug_id,
        99999,
        assessment,
        is_uplift_revision=True,
        phab=phabdouble.get_phabricator_client() if with_phabricator else None,
    )

    assert card.train_groups == (
        UpliftTrainGroup(
            train=None,
            rows=(
                UpliftTrainRow(
                    train=None,
                    tip_revision_id=99999,
                    outcome=UpliftTrainOutcome.SUBMITTED_OUTSIDE_LANDO,
                ),
            ),
        ),
    ), "The stack should still be listed, under an unknown train."


@pytest.mark.django_db
def test_train_groups_tell_hackbot_apart_by_its_commits(
    user, phabdouble, uplift_assessment_answers
):
    """A stack whose commits hackbot authored reads as hackbot's conflict fix."""
    bug_id = 939393
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=bug_id, **uplift_assessment_answers
    )
    hackbot_diff = phabdouble.diff(
        commits=[
            {
                "identifier": "1" * 40,
                "tree": None,
                "parents": ["2" * 40],
                "author": {
                    "name": "Hackbot",
                    "email": "hackbot@mozilla.tld",
                    "raw": "Hackbot <hackbot@mozilla.tld>",
                    "epoch": 1524854743,
                },
                "message": "Resolve the merge conflict.",
            }
        ]
    )
    by_hackbot = phabdouble.revision(diff=hackbot_diff, bug_id=bug_id)
    by_developer = phabdouble.revision(bug_id=bug_id)
    for revision in (by_hackbot, by_developer):
        UpliftRevision.link_revision_to_assessment(revision["id"], assessment)

    (card,) = UpliftContext.build_assessment_cards(
        bug_id,
        by_developer["id"],
        assessment,
        is_uplift_revision=True,
        phab=phabdouble.get_phabricator_client(),
    )

    outcomes = {
        row.tip_revision_id: row.outcome
        for group in card.train_groups
        for row in group.rows
    }
    assert outcomes == {
        by_hackbot["id"]: UpliftTrainOutcome.CONFLICT_RESOLVED_BY_HACKBOT,
        by_developer["id"]: UpliftTrainOutcome.SUBMITTED_WITH_MOZ_PHAB,
    }, "Hackbot's stack should be told apart from a developer's."


@pytest.mark.django_db
def test_relman_review_status_finds_the_groups_review(
    phabdouble, release_management_project
):
    """Only the release-managers group's review counts, not other reviewers'."""
    phab = phabdouble.get_phabricator_client()
    revision = {
        "reviewers": [
            {"phid": "PHID-USER-someone", "status": "accepted"},
            {"phid": release_management_project["phid"], "status": "blocking"},
        ]
    }

    assert UpliftContext.relman_review_status(phab, revision) == "blocking", (
        "The group's own review status should be returned."
    )
    assert UpliftContext.relman_review_status(phab, {"reviewers": []}) is None, (
        "A revision the group does not review should have no status."
    )
    assert UpliftContext.relman_review_status(None, revision) is None, (
        "Without Phabricator the group cannot be identified."
    )


@pytest.mark.parametrize(
    "ai_change,expected_status",
    (
        ({"status": "pending", "kind": "merge-conflict"}, "pending"),
        ({"status": "approved", "kind": "merge-conflict"}, "approved"),
        ({"status": "lapsed", "kind": "merge-conflict"}, None),
        ({"status": "none", "kind": None}, None),
        ({"status": "pending", "kind": "requested-edit"}, None),
        ({}, None),
    ),
)
def test_merge_conflict_ai_change_status(ai_change: dict, expected_status: str | None):
    revision = {"ai_change": ai_change}

    assert UpliftContext.merge_conflict_ai_change_status(revision) == expected_status, (
        "Only a pending or approved merge-conflict AI change should show in the "
        "uplift checklist."
    )


@pytest.mark.parametrize(
    "ai_change_status,relman_review,expected_ready",
    (
        (None, "accepted", True),
        ("approved", "accepted", True),
        ("pending", "accepted", False),
        ("pending", None, False),
    ),
)
def test_is_ready_for_review_waits_for_hackbot_approval(
    ai_change_status: str | None, relman_review: str | None, expected_ready: bool
):
    context = UpliftContext(
        request_form=MagicMock(),
        can_create_uplift_submission=True,
        revision_id=1,
        bug_id=1601001,
        is_uplift_revision=True,
        relman_review=relman_review,
        ai_change_status=ai_change_status,
        bug_assessments=[MagicMock(is_linked=True)],
        new_assessment_form=None,
        docs_url="",
        train_api_url="",
    )

    assert context.is_ready_for_review is expected_ready, (
        "A Hackbot resolution still pending approval should keep the checklist "
        "open, even once release-managers accept."
    )


@pytest.mark.parametrize(
    "status,has_hackbot_resolution,expected",
    [
        (
            JobStatus.WAITING,
            False,
            "Hackbot is resolving a merge conflict; Lando will create the uplift "
            "revisions from its resolution",
        ),
        (
            JobStatus.LANDED,
            True,
            "Hackbot resolved a merge conflict; uplift revisions created, and the "
            'resolution needs "Approve AI Change" on Phabricator before landing',
        ),
        (
            JobStatus.LANDED,
            False,
            "Requested revisions apply cleanly to uplift branch; uplift revisions "
            "created",
        ),
    ],
)
def test_uplift_status_label_describes_hackbot_resolutions(
    status, has_hackbot_resolution, expected
):
    job = MagicMock(
        status=status, error_breakdown={}, has_hackbot_resolution=has_hackbot_resolution
    )

    assert uplift_status_label(job) == expected, (
        f"A `{status}` job's label should say what Hackbot did, if anything."
    )


def test_waiting_job_badge_reads_as_in_progress():
    job = MagicMock(status=JobStatus.WAITING)

    assert tostatusbadgeclass(job) == "Badge Badge--warning", (
        "A job waiting on Hackbot should look in progress, not failed."
    )
    assert tostatusbadgename(job) == "Waiting on Hackbot", (
        "A waiting job's badge should say what it's waiting on."
    )
