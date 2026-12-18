import json
import logging
import subprocess
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import pytest
import requests
from django.contrib.messages import get_messages
from django.http import QueryDict
from django.template import engines
from django.test import override_settings
from django.urls import reverse
from packaging.version import (
    Version,
)

from lando.api.legacy.commit_message import parse_bugs
from lando.api.legacy.revisions import get_bug_id_for_stack_tips
from lando.api.legacy.uplift import (
    MAX_AI_CHANGE_SUMMARY_BYTES,
    create_uplift_bug_update_payload,
    format_hackbot_run_link,
    format_later_revision_details,
    format_resolution_details,
    parse_milestone_version,
    truncate_to_bytes,
)
from lando.api.legacy.workers.uplift_worker import HACKBOT_SKIPPED_NO_CONFLICTED_TREE
from lando.api.tests.test_landings import (
    PATCH_CHANGE_MISSING_CONTENT,
    setup_three_way_repo,
)
from lando.conftest import (
    UPDATED_UPLIFT_ASSESSMENT_ANSWERS,
    UPLIFT_ASSESSMENT_ANSWERS,
)
from lando.main.models import JobStatus, PermanentFailureException
from lando.main.models.commit_map import CommitMap
from lando.main.models.landing_job import LandingJob
from lando.main.models.revision import Revision, RevisionLandingJob
from lando.main.models.uplift import (
    LowMediumHighChoices,
    RevisionUpliftJob,
    UpliftAssessment,
    UpliftJob,
    UpliftRevision,
    UpliftSubmission,
    YesNoChoices,
    YesNoUnknownChoices,
)
from lando.main.scm import SCMType
from lando.main.scm.exceptions import PatchConflict
from lando.main.scm.git import GitSCM
from lando.main.scm.helpers import HgPatchHelper
from lando.ui.legacy.forms import (
    UpliftAssessmentForm,
    UpliftRequestForm,
)
from lando.utils import hackbot

MILESTONE_TEST_CONTENTS_1 = """
# Holds the current milestone.
# Should be in the format of
#
#    x.x.x
#    x.x.x.x
#    x.x.x+
#
# Referenced by build/moz.configure/init.configure.
# Hopefully I'll be able to automate replacement of *all*
# hardcoded milestones in the tree from these two files.
#--------------------------------------------------------

84.0a1
"""

MILESTONE_TEST_CONTENTS_2 = """
# Holds the current milestone.
# Should be in the format of
#
#    x.x.x
#    x.x.x.x
#    x.x.x+
#
# Referenced by build/moz.configure/init.configure.
# Hopefully I'll be able to automate replacement of *all*
# hardcoded milestones in the tree from these two files.
#--------------------------------------------------------

105.0
"""


def test_parse_milestone_version():
    assert parse_milestone_version(MILESTONE_TEST_CONTENTS_1) == Version("84.0a1"), (
        "Test milestone file 1 should have 84 as major milestone version."
    )

    assert parse_milestone_version(MILESTONE_TEST_CONTENTS_2) == Version("105.0"), (
        "Test milestone file 2 should have 84 as major milestone version."
    )

    bad_milestone_contents = "blahblahblah"
    with pytest.raises(ValueError, match=bad_milestone_contents):
        parse_milestone_version(bad_milestone_contents)


@pytest.mark.django_db
def test_uplift_creation_uses_existing_revisions_and_links_jobs(
    authenticated_client, user, repo_mc, create_patch_revision, normal_patch, phabdouble
):
    """Uplift creation endpoint happy-path test."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    # Create two target repos.
    repo_a = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    repo_b = repo_mc(
        scm_type=SCMType.GIT, name="firefox-release", approval_required=True
    )

    # The revisions must exist in Phabricator so the view can resolve the bug
    # the assessment covers.
    first_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    second_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]

    # Create the local records with the second revision before the first to
    # ensure the passed ordering in `source_revisions` is preserved instead of
    # the default queryset ordering.
    revisions_created = [
        create_patch_revision(second_id, patch=normal_patch(1)),
        create_patch_revision(first_id, patch=normal_patch(0)),
    ]
    revisions_ordered = list(reversed(revisions_created))
    url = reverse("uplift-page")
    form_data = {
        "source_revisions": [revision.revision_id for revision in revisions_ordered],
        "repositories": [repo_a.name, repo_b.name],
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS

    # POST form to Lando. Use the second revision as the referrer since it is the tip.
    referrer = f"/D{second_id}"
    response = authenticated_client.post(url, data=form_data, HTTP_REFERER=referrer)

    # Redirect + success message.
    assert response.status_code == 302, "Successful creation should return 302."
    assert response["Location"] == referrer, (
        "Successful creation should redirect to tip revision."
    )
    messages = list(get_messages(response.wsgi_request))
    assert any("Uplift request queued." in str(message) for message in messages), (
        f"Successful creation should flash success: {messages=}"
    )

    # Assessment created and owned by the requester.
    assert UpliftAssessment.objects.count() == 1, (
        "A new `UpliftAssessment` should be created."
    )
    assessment = UpliftAssessment.objects.get()
    assert assessment.user_id == user.id, "New assessment should belong to the user."
    assert assessment.bug_id == UPLIFT_BUG_ID, (
        "New assessment should record the bug of the tip revision."
    )

    # Parent request created and linked to assessment.
    assert UpliftSubmission.objects.count() == 1, (
        "New uplift request should be created."
    )
    submission = UpliftSubmission.objects.select_related(
        "assessment", "requested_by"
    ).get()
    assert submission.assessment_id == assessment.id, (
        "Uplift request should be associated with assessment."
    )
    assert submission.requested_by_id == user.id, (
        "Uplift request should belong to the user."
    )
    assert submission.requested_revision_ids == [
        first_id,
        second_id,
    ], "Both revisions should be tracked, in the correct order, in uplift request."
    assert submission.target_selection_method == "server_rendered", (
        "Without the widget field, the submission should default to server-rendered."
    )

    jobs = list(
        UpliftJob.objects.select_related("target_repo").filter(submission=submission)
    )
    assert len(jobs) == 2, "Two uplift jobs should be created."
    assert all(job.status == JobStatus.SUBMITTED for job in jobs), (
        "Newly created uplift jobs should be submitted for processing."
    )
    repo_names = sorted(job.target_repo.name for job in jobs)
    assert repo_names == [
        repo_a.name,
        repo_b.name,
    ], "Both requested repos should have an uplift job."

    assert (
        list(
            submission.uplift_jobs.order_by("target_repo__name").values_list(
                "target_repo__name", flat=True
            )
        )
        == repo_names
    ), "Querying uplift request for jobs should show one for each repo."

    for job in jobs:
        job_rev_ids = list(job.revisions.values_list("revision_id", flat=True))
        assert job_rev_ids == [
            first_id,
            second_id,
        ], "Each job should reference the requested Revision."

        for idx, revision in enumerate(revisions_ordered):
            thru = RevisionUpliftJob.objects.get(uplift_job=job, revision=revision)
            assert thru.index == idx, (
                "Revisions should be indexed in the submitted order."
            )


@pytest.mark.django_db
def test_uplift_creation_seeds_revisions_from_phabricator(
    authenticated_client, repo_mc, user, phabdouble
):
    """Test uplift creation endpoint behaviour without previous landing."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    repo_a = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    repo_b = repo_mc(
        scm_type=SCMType.GIT, name="firefox-release", approval_required=True
    )

    # Create revisions in Phabricator but not in the local database.
    phab_rev_a = phabdouble.revision(title="Bug 1 - First patch", bug_id=UPLIFT_BUG_ID)
    phab_rev_b = phabdouble.revision(title="Bug 1 - Second patch", bug_id=UPLIFT_BUG_ID)
    rev_id_a = phab_rev_a["id"]
    rev_id_b = phab_rev_b["id"]

    assert not Revision.objects.filter(revision_id__in=[rev_id_a, rev_id_b]).exists(), (
        "Revisions should not exist in the database before the request."
    )

    url = reverse("uplift-page")
    form_data = {
        "source_revisions": [rev_id_a, rev_id_b],
        "repositories": [repo_a.name, repo_b.name],
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS

    response = authenticated_client.post(url, data=form_data, HTTP_REFERER="/D456")

    assert response.status_code == 302, "Successful creation should return 302."
    flash_messages = list(get_messages(response.wsgi_request))
    assert any(
        "Uplift request queued." in str(message) for message in flash_messages
    ), f"Successful creation should flash success: {flash_messages=}"

    # Revisions should have been seeded from Phabricator.
    assert Revision.objects.filter(revision_id=rev_id_a).exists(), (
        "Revision A should be seeded from Phabricator."
    )
    assert Revision.objects.filter(revision_id=rev_id_b).exists(), (
        "Revision B should be seeded from Phabricator."
    )

    # Uplift jobs should be created and linked to the seeded revisions.
    assert UpliftSubmission.objects.count() == 1, (
        "An `UpliftSubmission` should be created."
    )
    assert UpliftJob.objects.count() == 2, "Two uplift jobs should be created."

    for job in UpliftJob.objects.all():
        job_rev_ids = sorted(job.revisions.values_list("revision_id", flat=True))
        assert job_rev_ids == sorted([rev_id_a, rev_id_b]), (
            "Each job should reference the seeded revisions."
        )


@pytest.mark.django_db
def test_uplift_creation_fails_when_seeding_fails(
    authenticated_client, repo_mc, user, phabdouble
):
    """Test that seeding failures redirect with error flash messages."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)

    url = reverse("uplift-page")
    form_data = {
        "source_revisions": [999999],
        "repositories": ["firefox-beta"],
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS

    response = authenticated_client.post(url, data=form_data, HTTP_REFERER="/D999999")

    assert response.status_code == 302, "Failed seeding should redirect."
    assert response["Location"] == "/D999999", (
        "Failed seeding should redirect back to the referer."
    )
    flash_messages = list(get_messages(response.wsgi_request))
    assert any(
        "not found on Phabricator" in str(message) for message in flash_messages
    ), f"Should flash an error about the missing revision: {flash_messages=}"
    assert UpliftSubmission.objects.count() == 0, (
        "No `UpliftSubmission` should be created when seeding fails."
    )


@pytest.mark.django_db
def test_uplift_creation_records_widget_target_selection(
    authenticated_client, user, repo_mc, create_patch_revision, normal_patch, phabdouble
):
    """The widget-supplied `target_selection_method` is recorded on the submission."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    repo = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    revision = create_patch_revision(revision_id, patch=normal_patch(0))

    url = reverse("uplift-page")
    form_data = {
        "source_revisions": [revision.revision_id],
        "repositories": [repo.name],
        "target_selection_method": "widget_version",
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS

    response = authenticated_client.post(
        url, data=form_data, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "Successful creation should return 302."
    submission = UpliftSubmission.objects.get()
    assert submission.target_selection_method == "widget_version", (
        "The widget-supplied selection method should be recorded on the submission."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "posted_opt_in,hackbot_enabled,expected_opt_in",
    (
        ({"resolve_conflicts_with_ai": "on"}, True, True),
        ({}, True, False),
        ({"resolve_conflicts_with_ai": "on"}, False, False),
    ),
)
def test_uplift_creation_records_ai_conflict_resolution_opt_in(
    authenticated_client,
    user,
    repo_mc,
    create_patch_revision,
    normal_patch,
    phabdouble,
    request,
    posted_opt_in: dict,
    hackbot_enabled: bool,
    expected_opt_in: bool,
):
    if hackbot_enabled:
        request.getfixturevalue("hackbot_uplift_enabled")

    phabdouble.user(api_key=user.profile.phabricator_api_key)

    repo = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    revision = create_patch_revision(revision_id, patch=normal_patch(0))

    form_data = {
        "source_revisions": [revision.revision_id],
        "repositories": [repo.name],
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS | posted_opt_in

    response = authenticated_client.post(
        reverse("uplift-page"), data=form_data, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "Successful creation should return 302."
    assert (
        UpliftSubmission.objects.get().resolve_conflicts_with_ai is expected_opt_in
    ), (
        "The submission should record the opt-in only while "
        "`UPLIFT_HACKBOT_ENABLED` is set."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("hackbot_enabled", (True, False))
def test_uplift_request_form_offers_ai_conflict_resolution_when_enabled(
    request, hackbot_enabled: bool
):
    if hackbot_enabled:
        request.getfixturevalue("hackbot_uplift_enabled")

    assert (
        "resolve_conflicts_with_ai" in UpliftRequestForm().fields
    ) is hackbot_enabled, (
        "`UpliftRequestForm` should offer the Hackbot opt-in only while "
        "`UPLIFT_HACKBOT_ENABLED` is set."
    )


@pytest.mark.django_db
def test_uplift_request_form_ticks_ai_conflict_resolution_by_default(
    hackbot_uplift_enabled,
):
    assert UpliftRequestForm()["resolve_conflicts_with_ai"].value() is True, (
        "The Hackbot opt-in should start ticked, so requesters opt out rather than in."
    )


@pytest.mark.parametrize(
    "repo_names,android_answer,expected_answer",
    [
        (["firefox-esr140"], "yes", "no"),
        (["firefox-esr115", "firefox-esr140"], "yes", "no"),
        (["firefox-esr140"], None, "no"),
        (["firefox-esr140", "firefox-beta"], "yes", "yes"),
        (["firefox-beta"], "unknown", "unknown"),
        (["firefox-beta"], None, None),
    ],
)
@pytest.mark.django_db
def test_uplift_request_form_answers_android_for_esr_only_requests(
    repo_mc,
    create_patch_revision,
    normal_patch,
    repo_names,
    android_answer,
    expected_answer,
):
    for name in ["firefox-esr115", "firefox-esr140", "firefox-beta"]:
        repo_mc(scm_type=SCMType.GIT, name=name, approval_required=True)
    revision = create_patch_revision(1, patch=normal_patch(0))

    form_data = {
        "source_revisions": [revision.revision_id],
        "repositories": repo_names,
    } | UPLIFT_ASSESSMENT_ANSWERS
    del form_data["is_android_affected"]
    if android_answer:
        form_data["is_android_affected"] = android_answer

    form = UpliftRequestForm(QueryDict(urlencode(form_data, doseq=True)))

    if expected_answer is None:
        assert not form.is_valid(), (
            "Android must be answered when ESR isn't the only target."
        )
        assert "is_android_affected" in form.errors, (
            "The missing Android answer should be reported."
        )
        return

    assert form.is_valid(), f"The form should be valid: {form.errors}"
    assert form.cleaned_data["is_android_affected"] == expected_answer, (
        "ESR-only requests should record that Android isn't affected, "
        "and any other request should keep the submitted answer."
    )


@pytest.mark.django_db
def test_uplift_request_form_template_can_tell_esr_trains_apart(repo_mc):
    for name in ["firefox-esr140", "firefox-beta"]:
        repo_mc(scm_type=SCMType.GIT, name=name, approval_required=True)

    # The expression `uplift-form.html` uses to mark ESR trains for the JavaScript.
    template = engines["jinja2"].from_string(
        "{% for checkbox in form.repositories %}"
        "{{ checkbox.data.value.instance.name }}="
        "{{ checkbox.data.value.instance.is_esr }};"
        "{% endfor %}"
    )

    assert template.render({"form": UpliftRequestForm()}) == (
        "firefox-beta=False;firefox-esr140=True;"
    ), "The template should be able to tell which train checkboxes are ESR."


def test_create_uplift_bug_update_payload():
    bug = {
        "cf_status_firefox100": "---",
        "id": 123,
        "keywords": [],
        "whiteboard": "[checkin-needed-beta]",
    }
    payload = create_uplift_bug_update_payload(
        bug, "beta", 100, "cf_status_firefox{milestone}"
    )

    assert payload["ids"] == [123], "Passed bug ID should be present in the payload."
    assert payload["whiteboard"] == "", (
        "checkin-needed flag should be removed from whiteboard."
    )
    assert payload["cf_status_firefox100"] == "fixed", (
        "Custom tracking flag should be set to `fixed`."
    )

    bug = {
        "cf_status_firefox100": "---",
        "id": 123,
        "keywords": ["leave-open"],
        "whiteboard": "[checkin-needed-beta]",
    }
    payload = create_uplift_bug_update_payload(
        bug, "beta", 100, "cf_status_firefox{milestone}"
    )

    assert "cf_status_firefox100" not in payload, (
        "Status should not have been set with `leave-open` keyword on bug."
    )


@pytest.mark.django_db
def test_to_conduit_json_transforms_fields(user):
    instance = UpliftAssessment.objects.create(
        user=user,
        user_impact="Impact",
        covered_by_testing=YesNoUnknownChoices.YES,
        fix_verified_in_nightly=YesNoChoices.NO,
        needs_manual_qe_testing=YesNoChoices.YES,
        qe_testing_reproduction_steps="Steps",
        risk_associated_with_patch=LowMediumHighChoices.HIGH,
        risk_level_explanation="Explanation",
        string_changes="Changes",
        is_android_affected=YesNoUnknownChoices.UNKNOWN,
    )

    conduit_dict = instance.to_conduit_json()
    assert isinstance(conduit_dict, dict), "`to_conduit_json` should return a `dict`."
    assert conduit_dict["User impact if declined/Reason for urgency"] == "Impact", (
        "`user_impact` field should not be transformed."
    )
    assert conduit_dict["Code covered by automated testing?"] == "yes", (
        "`covered_by_testing` value should be preserved as a string."
    )
    assert conduit_dict["Fix verified in Nightly?"] == "no", (
        "`fix_verified_in_nightly` value should be preserved as a string."
    )
    assert conduit_dict["Needs manual QE testing?"] == "yes", (
        "`needs_manual_qe_testing` value should be preserved as a string."
    )
    assert conduit_dict["Is Android affected?"] == "unknown", (
        "`is_android_affected` value should be preserved as a string."
    )
    assert conduit_dict["Risk associated with taking this patch"] == "high", (
        "`risk_associated_with_patch` value should be preserved as a string."
    )

    conduit_str = instance.to_conduit_json_str()

    assert (
        conduit_str
        == '{"User impact if declined/Reason for urgency": "Impact", "Code covered by automated testing?": "yes", "Fix verified in Nightly?": "no", "Needs manual QE testing?": "yes", "Steps to reproduce for manual QE testing": "Steps", "Risk associated with taking this patch": "high", "Explanation of risk level": "Explanation", "String changes made/needed?": "Changes", "Is Android affected?": "unknown"}'
    ), "`to_conduit_json_str` should return dict as a string."


# Bug number set on the Phabricator revisions used by the uplift view tests.
UPLIFT_BUG_ID = 1234567


@pytest.mark.django_db
def test_get_latest_landing_commit_id_with_null_commit_id():
    """Test that get_latest_landing_commit_id returns None when commit_id is NULL."""
    # Create a revision.
    revision = Revision.objects.create(revision_id=9999, diff_id=9999)

    # Create a `RevisionLandingJob` with empty `commit_id`.
    RevisionLandingJob.objects.create(
        revision=revision,
        commit_id=None,
    )

    assert revision.get_latest_landing_commit_id() is None, (
        "`None` should be returned when `commit_id` is `None`."
    )

    # Create another landing job with empty string `commit_id`.
    RevisionLandingJob.objects.create(
        revision=revision,
        commit_id="",
    )

    result = revision.get_latest_landing_commit_id()
    assert result == "", f"Expected None or empty string, got {result!r}."

    # Create a landing job with a valid `commit_id`.
    RevisionLandingJob.objects.create(
        revision=revision,
        commit_id="abc123def456",
    )

    assert revision.get_latest_landing_commit_id() == "abc123def456", (
        "Should return the commit ID from the most recent landing job."
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_patch_assessment_creates_and_updates(
    mock_apply_async, authenticated_client, user, phabdouble
):
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    url = reverse("uplift-assessment-page", args=[revision_id])
    referrer = f"/D{revision_id}"

    form = UpliftAssessmentForm(data=UPLIFT_ASSESSMENT_ANSWERS)
    assert form.is_valid(), f"Form was invalid: {form.errors.as_json()}"

    # Submit the form for a revision.
    response = authenticated_client.post(
        url, data=UPLIFT_ASSESSMENT_ANSWERS, HTTP_REFERER=referrer
    )
    assert response.status_code == 302, (
        "Updating assessment form should redirect back to referrer."
    )

    # Check that a new response was created.
    responses = UpliftAssessment.objects.all()
    assert responses.count() == 1, "Updating a form should result in a single form."

    response_obj = responses.first()
    assert response_obj.user_impact == UPLIFT_ASSESSMENT_ANSWERS["user_impact"], (
        "`user_impact` field should match the initial value."
    )

    assert response_obj.bug_id == UPLIFT_BUG_ID, (
        "New assessment should record the bug of the revision it was created against."
    )

    revision = UpliftRevision.objects.get()
    assert revision.revision_id == revision_id, (
        "Revision ID should match initial value."
    )
    assert revision.assessment == response_obj, (
        "Response object for the revision should match the queried model."
    )

    # Assert Celery task was called.
    assert mock_apply_async.call_count == 1, (
        "`set_uplift_request_form_on_revision` should be called."
    )
    _, kwargs = mock_apply_async.call_args
    task_revision_id, conduit_json_str, user_id = kwargs["args"]

    assert task_revision_id == revision_id, (
        "Revision ID for `set_uplift_request_form_on_revision` should match expected."
    )
    assert isinstance(conduit_json_str, str), (
        "Uplift form be JSON string from `to_conduit_json_str()`."
    )
    assert user_id == user.id, (
        "User ID for `set_uplift_request_form_on_revision` should match expected."
    )

    # Editing the assessment names it explicitly; the bare URL only creates.
    edit_url = reverse(
        "uplift-assessment-edit-page", args=[revision_id, response_obj.id]
    )
    response = authenticated_client.post(
        edit_url, data=UPDATED_UPLIFT_ASSESSMENT_ANSWERS, HTTP_REFERER=referrer
    )
    assert response.status_code == 302, (
        "Updating assessment form should redirect back to referrer."
    )

    # Check that the existing response was updated in place.
    responses = UpliftAssessment.objects.all()
    assert responses.count() == 1, "Updating a form should result in a single form."

    updated_response_obj = responses.first()
    assert updated_response_obj.pk == response_obj.pk, (
        "Assessment should be updated in place, not replaced."
    )
    assert (
        updated_response_obj.user_impact
        == UPDATED_UPLIFT_ASSESSMENT_ANSWERS["user_impact"]
    ), "User impact should be updated to a new value."

    revision.refresh_from_db()
    assert revision.assessment == updated_response_obj, (
        "Revision should point to the new response."
    )

    # Assert Celery task was called again.
    assert mock_apply_async.call_count == 2, (
        "`set_uplift_request_form_on_revision` should be called."
    )
    _, kwargs = mock_apply_async.call_args
    task_revision_id, conduit_json_str, user_id = kwargs["args"]

    assert task_revision_id == revision_id, (
        "Revision ID for `set_uplift_request_form_on_revision` should match expected."
    )
    assert isinstance(conduit_json_str, str), (
        "Uplift form be JSON string from `to_conduit_json_str()`."
    )
    assert user_id == user.id, (
        "User ID for `set_uplift_request_form_on_revision` should match expected."
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_patch_assessment_rejects_revision_without_bug(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """An assessment cannot be created for a revision that carries no bug number."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision()["id"]
    url = reverse("uplift-assessment-page", args=[revision_id])

    response = authenticated_client.post(
        url, data=UPLIFT_ASSESSMENT_ANSWERS, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "Missing bug number should redirect."
    assert response.url == f"/D{revision_id}", (
        "The error should be shown back on the revision page."
    )
    assert UpliftAssessment.objects.count() == 0, (
        "No assessment should be created for a revision without a bug number."
    )
    assert UpliftRevision.objects.count() == 0, (
        "No revision link should be created for a revision without a bug number."
    )
    mock_apply_async.assert_not_called()

    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any("require a bug number" in message for message in flash_messages), (
        f"Should flash an error about the missing bug number: {flash_messages=}"
    )


@pytest.mark.django_db
def test_assessment_with_no_bug_still_shows_on_its_revisions(user, repo_mc):
    """Assessments predating `bug_id` stay visible through the revisions they reach."""
    linked_revision_id = 100
    requested_revision_id = 200
    created_revision_id = 300
    repo = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)

    linked = UpliftAssessment.objects.create(
        user=user, bug_id=None, **UPLIFT_ASSESSMENT_ANSWERS
    )
    UpliftRevision.link_revision_to_assessment(linked_revision_id, linked)

    requested = UpliftAssessment.objects.create(
        user=user, bug_id=None, **UPLIFT_ASSESSMENT_ANSWERS
    )
    submission = UpliftSubmission.objects.create(
        requested_by=user,
        assessment=requested,
        requested_revision_ids=[requested_revision_id],
    )
    UpliftJob.objects.create(
        submission=submission,
        requester_email=user.email,
        status=JobStatus.SUBMITTED,
        target_repo=repo,
        created_revision_ids=[created_revision_id],
    )

    unrelated = UpliftAssessment.objects.create(
        user=user, bug_id=None, **UPLIFT_ASSESSMENT_ANSWERS
    )

    for revision_id, expected in (
        (linked_revision_id, linked),
        (requested_revision_id, requested),
        (created_revision_id, requested),
    ):
        visible = list(UpliftAssessment.visible_on_revision(None, revision_id))
        assert visible == [expected], (
            f"D{revision_id} should reach assessment {expected.pk} with no bug set."
        )
        assert unrelated not in visible, (
            "An assessment the revision does not reach should stay hidden."
        )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_edit_assessment_updates_every_linked_revision(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Editing an assessment refreshes the form on all revisions carrying it."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    other_revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]

    # An assessment authored elsewhere in the bug, linked to two revisions.
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )
    UpliftRevision.link_revision_to_assessment(revision_id, assessment)
    UpliftRevision.link_revision_to_assessment(other_revision_id, assessment)

    url = reverse("uplift-assessment-edit-page", args=[revision_id, assessment.id])
    response = authenticated_client.post(
        url, data=UPDATED_UPLIFT_ASSESSMENT_ANSWERS, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "A successful edit should redirect."

    assessment.refresh_from_db()
    assert assessment.bug_id == UPLIFT_BUG_ID, (
        "Editing an assessment should not change the bug it is filed against."
    )

    updated_revision_ids = sorted(
        kwargs["args"][0] for _, kwargs in mock_apply_async.call_args_list
    )
    assert updated_revision_ids == sorted([revision_id, other_revision_id]), (
        "Both revisions carrying the assessment should be refreshed on Phabricator."
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_edit_assessment_rejects_assessment_from_another_bug(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """An assessment filed against a different bug cannot be edited from this page."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID + 1, **UPLIFT_ASSESSMENT_ANSWERS
    )

    url = reverse("uplift-assessment-edit-page", args=[revision_id, assessment.id])
    response = authenticated_client.post(
        url, data=UPDATED_UPLIFT_ASSESSMENT_ANSWERS, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "A rejected edit should redirect."

    assessment.refresh_from_db()
    assert assessment.user_impact == UPLIFT_ASSESSMENT_ANSWERS["user_impact"], (
        "An assessment for another bug should be left untouched."
    )
    mock_apply_async.assert_not_called()

    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any("doesn't belong to" in message for message in flash_messages), (
        f"Should flash an error about the assessment not being shown: {flash_messages=}"
    )


@pytest.mark.parametrize(
    "revision_bug_id,assessment_bug_id,expected_error",
    [
        (UPLIFT_BUG_ID, UPLIFT_BUG_ID + 1, "Select a valid choice"),
        (None, UPLIFT_BUG_ID, "require a bug number"),
    ],
)
@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_link_assessment_rejects_assessments_the_revision_does_not_display(
    mock_apply_async,
    authenticated_client,
    user,
    phabdouble,
    revision_bug_id,
    assessment_bug_id,
    expected_error,
):
    """A revision can only be linked to an assessment filed against its own bug."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=revision_bug_id)["id"]
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=assessment_bug_id, **UPLIFT_ASSESSMENT_ANSWERS
    )

    response = authenticated_client.post(
        reverse("uplift-assessment-link-page", args=[revision_id]),
        data={"assessment": assessment.pk},
        HTTP_REFERER=f"/D{revision_id}",
    )

    assert response.status_code == 302, "A rejected link should redirect."
    assert UpliftRevision.objects.count() == 0, "No link should be created."
    mock_apply_async.assert_not_called()
    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any(expected_error in message for message in flash_messages), (
        f"Should explain why the link was refused: {flash_messages=}"
    )


@pytest.mark.django_db
def test_uplift_creation_rejects_revision_without_bug(
    authenticated_client, user, repo_mc, create_patch_revision, normal_patch, phabdouble
):
    """An uplift request is refused when the tip revision carries no bug number."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    repo = repo_mc(scm_type=SCMType.GIT, name="firefox-beta", approval_required=True)
    revision_id = phabdouble.revision()["id"]
    revision = create_patch_revision(revision_id, patch=normal_patch(0))

    url = reverse("uplift-page")
    form_data = {
        "source_revisions": [revision.revision_id],
        "repositories": [repo.name],
    }
    form_data |= UPLIFT_ASSESSMENT_ANSWERS

    response = authenticated_client.post(
        url, data=form_data, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "Missing bug number should redirect."
    assert UpliftSubmission.objects.count() == 0, (
        "No `UpliftSubmission` should be created without a bug number."
    )
    assert UpliftAssessment.objects.count() == 0, (
        "No assessment should be created without a bug number."
    )
    assert UpliftJob.objects.count() == 0, (
        "No uplift jobs should be queued without a bug number."
    )

    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any("require a bug number" in message for message in flash_messages), (
        f"Should flash an error about the missing bug number: {flash_messages=}"
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_patch_assessment_form_invalid(
    mock_apply_async, authenticated_client, user, phabdouble
):
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    url = reverse("uplift-assessment-page", args=[revision_id])

    # Form is invalid because required fields are missing or invalid.
    invalid_data = {
        # Required field left empty.
        "user_impact": "",
        "covered_by_testing": "yes",
        "fix_verified_in_nightly": "no",
        "needs_manual_qe_testing": "yes",
        # Required as `needs_manual_qe_testing` is `yes`.
        "qe_testing_reproduction_steps": "",
        "risk_associated_with_patch": "low",
        "risk_level_explanation": "Low risk because it's well-tested.",
        "string_changes": "No changes.",
        "is_android_affected": "no",
    }

    response = authenticated_client.post(
        url, data=invalid_data, HTTP_REFERER=f"/D{revision_id}"
    )

    assert response.status_code == 302, "Submission should redirect on error."
    assert UpliftAssessment.objects.count() == 0, (
        "Assessment should not be saved on error."
    )
    assert UpliftRevision.objects.count() == 0, (
        "Assessment should not be associated with a revision."
    )

    messages = [str(message) for message in get_messages(response.wsgi_request)]
    for bad_field in ("qe_testing_reproduction_steps", "user_impact"):
        assert any(bad_field in message for message in messages), (
            f"Validation message not sent for `{bad_field}`: {messages=}"
        )

    assert mock_apply_async.call_count == 0, "Uplift form task should not be called."


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_link_assessment_links_existing_form(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Linking endpoint should tie an existing assessment to a revision."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    referrer = f"/D{revision_id}"

    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )
    url = reverse("uplift-assessment-link-page", args=[revision_id])

    response = authenticated_client.post(
        url,
        data={"assessment": assessment.pk},
        HTTP_REFERER=referrer,
    )

    assert response.status_code == 302, "Successful link should redirect to referrer."
    assert response["Location"] == referrer, (
        "Linking should return to the revision page."
    )
    messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any(
        "Linked existing assessment to this revision." in message
        for message in messages
    ), f"Successful link should flash confirmation: {messages=}"

    revision_link = UpliftRevision.objects.get()
    assert revision_link.revision_id == revision_id, (
        "Revision link should target the requested revision."
    )
    assert revision_link.assessment_id == assessment.id, (
        "Revision should be associated with the selected assessment."
    )

    assessment.refresh_from_db()
    assert assessment.revisions.count() == 1, (
        "Assessment should now be linked to exactly one revision."
    )

    assert mock_apply_async.call_count == 1, "Celery task should update Phabricator."
    _, kwargs = mock_apply_async.call_args
    task_revision_id, conduit_json_str, user_id = kwargs["args"]
    assert task_revision_id == revision_id, (
        "Celery task should publish the linked revision ID."
    )
    assert isinstance(conduit_json_str, str), (
        "Celery task should receive the serialized assessment payload."
    )
    assert user_id == user.id, "Celery task should run under the submitting user."


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_link_assessment_replaces_existing_form(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Link endpoint should flash replacement message when swapping assessments."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)

    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    referrer = f"/D{revision_id}"

    previous_assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )
    replacement_assessment = UpliftAssessment.objects.create(
        user=user,
        bug_id=UPLIFT_BUG_ID,
        # Ensure unique data to avoid accidental equality with previous form fields.
        user_impact="Affects nightly users.",
        covered_by_testing="no",
        fix_verified_in_nightly="no",
        needs_manual_qe_testing="no",
        qe_testing_reproduction_steps="",
        risk_associated_with_patch="medium",
        risk_level_explanation="Moderate risk because coverage incomplete.",
        string_changes="No string changes.",
        is_android_affected="yes",
    )

    # Pre-link the previous assessment to the revision.
    UpliftRevision.objects.create(
        revision_id=revision_id,
        assessment=previous_assessment,
    )

    url = reverse("uplift-assessment-link-page", args=[revision_id])
    response = authenticated_client.post(
        url,
        data={"assessment": replacement_assessment.pk},
        HTTP_REFERER=referrer,
    )

    assert response.status_code == 302, "Successful replacement should redirect."
    assert response["Location"] == referrer, "Replacement should return to revision."
    messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any(
        "Replaced linked assessment for this revision." in message
        for message in messages
    ), f"Replacement action should flash confirmation: {messages=}"

    revision_link = UpliftRevision.objects.get(revision_id=revision_id)
    assert revision_link.assessment_id == replacement_assessment.id, (
        "Revision should link to the replacement assessment."
    )

    mock_apply_async.assert_called_once()
    _, kwargs = mock_apply_async.call_args
    task_revision_id, conduit_json_str, user_id = kwargs["args"]
    assert task_revision_id == revision_id, "Celery task should receive revision ID."
    assert user_id == user.id, "Celery task should use the requesting user's identity."
    assert isinstance(conduit_json_str, str), (
        "Celery task should receive serialized payload."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("secure", [True, False])
def test_uplift_worker_applies_patches_and_creates_uplift_revision_success_git(
    repo_mc,
    user,
    uplift_worker,
    secure,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
    caplog,
):
    def mock_write_update_commits(commits):
        def _write_uplift_commits(job_arg, base_rev, env, output_path):
            with open(output_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "commits": commits,
                    },
                    fh,
                )

        return _write_uplift_commits

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)

    try_repo = repo_mc(SCMType.HG, name="try", is_try=True)

    # Hardcode the mapping between the Git base commit to its Hg
    # equivalent that would exist in the database in production so
    # the lookup succeeds.
    mapped_hg_hash = "a" * 40
    base_git_hash = GitSCM(repo.pull_path).head_ref()
    CommitMap.objects.create(
        git_hash=base_git_hash,
        hg_hash=mapped_hg_hash,
        git_repo_name="firefox",
    )

    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]

    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    # Two small valid patches.
    job = make_uplift_job_with_revisions(repo, user, revisions)
    mock_task = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.set_uplift_request_form_on_revision",
        mock_task,
    )

    mock_bug_search = mock.MagicMock()
    mock_status_code = mock.MagicMock()
    if secure:
        mock_bug_search.return_value = set()
        mock_status_code.return_value = 401

    else:
        bug_ids = parse_bugs(revisions[0].commit_message)
        mock_bug_search.return_value = set(bug_ids)
        mock_status_code.return_value = 200

    monkeypatch.setattr(
        "lando.utils.landing_checks.get_status_code_for_bug",
        mock_status_code,
    )
    monkeypatch.setattr("lando.utils.landing_checks.search_bugs", mock_bug_search)
    # Let update_repo/apply_patch run for real and only mock moz-phab uplift to return new tip D-IDs.
    monkeypatch.setattr(
        uplift_worker,
        "run_moz_phab_uplift",
        mock_write_update_commits(
            [
                {"rev_id": 4567},
                {"rev_id": 4568},
            ]
        ),
    )

    # Simulate that these revisions were previously landed to autoland
    # by applying the patches to a separate branch and creating `RevisionLandingJob`
    # entries. Create a `GitSCM` instance for the pull_path to apply patches there.
    source_scm = GitSCM(repo.pull_path)

    # Create a separate `autoland` branch to simulate landing to autoland.
    # This branch will have the patches applied, while main remains unchanged.
    subprocess.run(
        ["git", "switch", "-c", "autoland", "main"],
        check=True,
        cwd=repo.pull_path,
    )

    # Apply patches to the autoland branch so they're available for cherry-picking.
    for revision in revisions:
        # Parse the patch to extract metadata.
        patch_helper = HgPatchHelper.from_string_io(StringIO(revision.patch))

        # Apply patch to the autoland branch.
        source_scm.apply_patch(
            patch_helper.get_diff(),
            patch_helper.get_commit_description(),
            patch_helper.get_header("User"),
            patch_helper.get_header("Date"),
        )
        commit_id = source_scm.head_ref()

        # Create `RevisionLandingJob` entry with the commit ID.
        RevisionLandingJob.objects.create(
            revision=revision,
            commit_id=commit_id,
        )

    # Switch back to main so the uplift worker can check out from it.
    subprocess.run(
        ["git", "checkout", "main"],
        check=True,
        cwd=repo.pull_path,
    )

    # Capture the repo head before running the uplift to compare after.
    old_head = repo.scm.head_ref()

    assert uplift_worker.run_job(job), "Job should have completed successfully."

    job.refresh_from_db()
    expected_task_args = (
        job.created_revision_ids[-1],
        job.submission.assessment.to_conduit_json_str(),
        user.id,
    )
    mock_task.apply_async.assert_called_once_with(args=expected_task_args)
    assert job.status == JobStatus.LANDED, (
        "Successful uplift job should transition to LANDED."
    )
    assert job.created_revision_ids == [
        4567,
        4568,
    ], "Successful uplift job should store all created revision IDs."

    # Validate that HEAD changed after applying patches locally.
    new_head = repo.scm.head_ref()
    assert new_head != old_head, (
        "Repository HEAD should have advanced after applying patches."
    )

    # Validate that UpliftRevision objects are created and linked.
    assert UpliftRevision.objects.count() == 1, (
        "Successful uplift job should create a single UpliftRevision link."
    )
    ur = UpliftRevision.objects.get()
    assert ur.revision_id == 4568, (
        "Created UpliftRevision should point to the latest revision ID."
    )
    assert ur.assessment_id == job.submission.assessment_id, (
        "Created UpliftRevision should link back to the original assessment."
    )

    if secure:
        assert not LandingJob.objects.filter(target_repo__name="try").exists(), (
            "Secure uplift should not create a public Try push."
        )
        assert any(
            record.levelno == logging.WARNING
            and "Skipping try push" in record.getMessage()
            for record in caplog.records
        )
    else:
        try_jobs = LandingJob.objects.filter(target_repo=try_repo)
        assert try_jobs.count() == 1, (
            "A single try-push `LandingJob` should be created."
        )
        try_job = try_jobs.get()
        assert try_job.target_commit_hash == mapped_hg_hash, (
            "Try-push base should be converted to the try repo's SCM via CommitMap."
        )
        assert try_job.status == JobStatus.SUBMITTED, (
            "Try-push job should be submitted for processing."
        )
        assert try_job.requester_email == user.email, (
            "Try-push job should record the original requester."
        )
        assert try_job.target_commit_hash, (
            "Try-push job should have a base commit hash."
        )
        # One revision per uplift revision, plus the try_task_config revision.
        assert try_job.revisions.count() == len(revisions) + 1, (
            "Try-push job should bundle the uplift revisions and the config revision."
        )

    # Mock `moz-phab uplift` again with new created commits.
    monkeypatch.setattr(
        uplift_worker,
        "run_moz_phab_uplift",
        mock_write_update_commits(
            [
                {"rev_id": 5000},
                {"rev_id": 5001},
            ]
        ),
    )

    job.refresh_from_db()
    job.status = JobStatus.SUBMITTED
    job.save(update_fields=["status"])

    assert uplift_worker.run_job(job), "Re-running job should still succeed."

    mock_success_task.apply_async.assert_called()
    mock_failure_task.apply_async.assert_not_called()

    args = mock_success_task.apply_async.call_args[1]["args"]
    assert args[0] == user.email
    assert args[1] == (repo.short_name or repo.name)
    assert args[3] == [
        5000,
        5001,
    ], "Revision identifiers should be in the correct order."
    assert args[5] == [], "Without Hackbot, no revision should need AI approval."
    assert mock_task.apply_async.call_count == 2, (
        "Celery task should be dispatched on each successful run."
    )

    expected_task_args = (
        job.created_revision_ids[-1],
        job.submission.assessment.to_conduit_json_str(),
        user.id,
    )
    assert mock_task.apply_async.call_args_list[-1].kwargs == {
        "args": expected_task_args
    }, "Celery task should be called with latest revision metadata."

    job.refresh_from_db()
    assert job.created_revision_ids == [
        5000,
        5001,
    ], "Re-running job should leave created_revision_ids unchanged."
    assert UpliftRevision.objects.count() == 2, (
        "Re-running job should create a second UpliftRevision record."
    )


@pytest.mark.django_db
def test_uplift_worker_fallback_to_patch_when_no_landing_commit_id(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
):
    """Test that uplift falls back to applying patches when no landing commit ID exists."""

    def mock_write_update_commits(commits):
        def _write_uplift_commits(job_arg, base_rev, env, output_path):
            with open(output_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "commits": commits,
                    },
                    fh,
                )

        return _write_uplift_commits

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)

    # Create revisions WITHOUT associated `RevisionLandingJob` entries.
    # This simulates old revisions that were landed before commit tracking.
    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]

    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    job = make_uplift_job_with_revisions(repo, user, revisions)
    mock_task = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.set_uplift_request_form_on_revision",
        mock_task,
    )

    # Mock moz-phab uplift to return new tip D-IDs.
    monkeypatch.setattr(
        uplift_worker,
        "run_moz_phab_uplift",
        mock_write_update_commits(
            [
                {"rev_id": 7000},
                {"rev_id": 7001},
            ]
        ),
    )

    # Note: We're NOT creating RevisionLandingJob entries here
    # This means get_latest_landing_commit_id() will return `None`
    # and the worker should fall back to applying patches.

    old_head = repo.scm.head_ref()

    assert uplift_worker.run_job(job), (
        "Job should complete successfully with patch fallback."
    )

    job.refresh_from_db()
    expected_task_args = (
        job.created_revision_ids[-1],
        job.submission.assessment.to_conduit_json_str(),
        user.id,
    )
    mock_task.apply_async.assert_called_once_with(args=expected_task_args)
    assert job.status == JobStatus.LANDED, (
        "Uplift job should succeed using patch fallback."
    )
    assert job.created_revision_ids == [
        7000,
        7001,
    ], "Job should store all created revision IDs."

    new_head = repo.scm.head_ref()
    assert new_head != old_head, (
        "Repository HEAD should advance when patches are applied."
    )

    assert UpliftRevision.objects.count() == 1, (
        "Successful uplift should create a UpliftRevision link."
    )

    ur = UpliftRevision.objects.get()
    assert ur.revision_id == 7001, (
        "UpliftRevision should point to the latest revision ID."
    )

    mock_success_task.apply_async.assert_called()
    mock_failure_task.apply_async.assert_not_called()


def setup_mixed_stack_repo(
    git_repo: Path,
    apply_patch: Callable,
    base_diff: str,
    landed_diff: str,
    train_diff: str,
) -> tuple[str, str]:
    """Seed `git_repo` with a base, a landed commit on `autoland`, and a train commit.

    The landed commit applies `landed_diff` on an `autoland` branch off the base,
    and the train commit applies `train_diff` on `main`. Returns the base commit SHA
    and the landed commit SHA.
    """
    scm = GitSCM(str(git_repo))
    apply_patch(scm, base_diff, "Base content for 3-way test")
    base_sha = scm.head_ref()

    subprocess.run(
        ["git", "switch", "-c", "autoland", base_sha], check=True, cwd=git_repo
    )
    apply_patch(scm, landed_diff, "Bug 123: modify line 8")
    landed_sha = scm.head_ref()

    subprocess.run(["git", "switch", "main"], check=True, cwd=git_repo)
    apply_patch(scm, train_diff, "Change a line on the train")
    return base_sha, landed_sha


def mock_moz_phab_uplift(
    monkeypatch: pytest.MonkeyPatch, uplift_worker, revision_ids: list[int]
):
    """Stub out `moz-phab uplift` to report `revision_ids`, and the form update task."""

    def write_uplift_commits(job_arg, base_rev, env, output_path):
        commits = [{"rev_id": revision_id} for revision_id in revision_ids]
        with open(output_path, "w", encoding="utf-8") as output_file:
            json.dump({"commits": commits}, output_file)

    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", write_uplift_commits)
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.set_uplift_request_form_on_revision",
        mock.MagicMock(),
    )


@pytest.mark.parametrize(
    "three_way_enabled, expected_status",
    [
        # D2's `base_revision` is D1's local commit, which isn't in the repo, so
        # D2 is applied at D1's landed commit.
        pytest.param(True, JobStatus.LANDED, id="missing-base-uses-landed-parent"),
        # Without the 3-way flow, D2 is applied 2-way at the tip, where the train's
        # change to its context rejects it.
        pytest.param(False, JobStatus.FAILED, id="2-way-at-tip-rejects"),
    ],
)
@pytest.mark.django_db
def test_uplift_worker_mixed_stack_applies_unlanded_revision_at_landed_parent(
    three_way_enabled: bool,
    expected_status: str,
    repo_mc: Callable,
    git_repo: Path,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_patch_diff: str,
    three_way_context_shift_diff: str,
    three_way_patch: str,
    three_way_patch_dependent_patch: str,
):
    """An unlanded revision written on a landed one applies at that landed commit."""
    base_sha, landed_d1_sha = setup_mixed_stack_repo(
        git_repo,
        apply_patch,
        three_way_base_diff,
        three_way_patch_diff,
        three_way_context_shift_diff,
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = three_way_enabled

    landed_revision = create_patch_revision(1, patch=three_way_patch)
    RevisionLandingJob.objects.create(revision=landed_revision, commit_id=landed_d1_sha)

    unlanded_revision = create_patch_revision(2, patch=three_way_patch_dependent_patch)
    unlanded_revision.base_revision = "a" * 40
    unlanded_revision.first_public_parent = base_sha
    unlanded_revision.save()

    job = make_uplift_job_with_revisions(
        repo, user, [landed_revision, unlanded_revision]
    )
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000, 8001])

    uplift_worker.run_job(job)

    job.refresh_from_db()
    assert job.status == expected_status, (
        "D2 should apply only when it can be rebased from D1's landed commit."
    )
    if expected_status == JobStatus.LANDED:
        applied_lines = repo.scm.read_checkout_file("test.txt").splitlines()
        assert "line6 changed on tip" in applied_lines, (
            "The train's own change should be kept."
        )
        assert "line8 modified by patch" in applied_lines, (
            "D1 should be cherry-picked from its landed commit."
        )
        assert "line9 modified by the revision above" in applied_lines, (
            "D2 should be rebased onto the train from D1's landed commit."
        )
        train_head = repo.scm.describe_commit("origin/main").hash
        assert repo.scm.describe_commit("HEAD~2").hash == train_head, (
            "Only D1 and D2 should be replayed on top of the train."
        )


BASE_REVISION = "b" * 40
PREVIOUS_UNREBASED_COMMIT = "c" * 40
FIRST_PUBLIC_PARENT = "d" * 40


@pytest.mark.parametrize(
    "base_revision, previous_unrebased_commit, "
    "first_public_parent, existing_commits, expected",
    [
        # Every base in the repo is tried, in order.
        pytest.param(
            BASE_REVISION,
            PREVIOUS_UNREBASED_COMMIT,
            FIRST_PUBLIC_PARENT,
            {BASE_REVISION, PREVIOUS_UNREBASED_COMMIT, FIRST_PUBLIC_PARENT},
            [BASE_REVISION, PREVIOUS_UNREBASED_COMMIT, FIRST_PUBLIC_PARENT],
            id="all-present-in-order",
        ),
        # A `base_revision` missing from the repo, like a local commit, is skipped.
        pytest.param(
            BASE_REVISION,
            PREVIOUS_UNREBASED_COMMIT,
            FIRST_PUBLIC_PARENT,
            {PREVIOUS_UNREBASED_COMMIT, FIRST_PUBLIC_PARENT},
            [PREVIOUS_UNREBASED_COMMIT, FIRST_PUBLIC_PARENT],
            id="base-missing",
        ),
        # The first revision in the job has no previous commit.
        pytest.param(
            BASE_REVISION,
            None,
            FIRST_PUBLIC_PARENT,
            {BASE_REVISION, FIRST_PUBLIC_PARENT},
            [BASE_REVISION, FIRST_PUBLIC_PARENT],
            id="first-revision-has-no-previous",
        ),
        # Nothing recorded means there is nothing to reconstruct onto.
        pytest.param("", None, "", set(), [], id="nothing-recorded"),
        # Recorded bases that are all missing from the repo leave only the tip.
        pytest.param(
            BASE_REVISION,
            PREVIOUS_UNREBASED_COMMIT,
            FIRST_PUBLIC_PARENT,
            set(),
            [],
            id="none-in-repo",
        ),
    ],
)
@pytest.mark.django_db
def test_three_way_bases(
    uplift_worker,
    base_revision: str,
    previous_unrebased_commit: str | None,
    first_public_parent: str,
    existing_commits: set[str],
    expected: list[str],
):
    """`three_way_bases` returns the recorded bases in the repo, in order."""
    uplift_worker.worker_instance.three_way_merge_enabled = True
    revision = mock.Mock(
        base_revision=base_revision, first_public_parent=first_public_parent
    )
    scm = mock.Mock()
    # `supports_3way_apply` is a property, so assign the value directly.
    scm.supports_3way_apply = True
    scm.commit_exists.side_effect = lambda commit_hash: commit_hash in existing_commits

    bases = uplift_worker.three_way_bases(scm, previous_unrebased_commit, revision)
    assert bases == expected, (
        "`three_way_bases` should return the recorded bases in the repo, in order."
    )


@pytest.mark.parametrize(
    "provide_base, provide_parent, expected_status",
    [
        # With the base available, the worker applies there and rebases, so the
        # context shift is recovered and the uplift succeeds.
        pytest.param(True, False, JobStatus.LANDED, id="with-base-recovers"),
        # When the base is absent but the first public parent is available, the
        # worker applies there and rebases, so the uplift succeeds.
        pytest.param(False, True, JobStatus.LANDED, id="with-parent-recovers"),
        # Without either, the worker applies at the tip with a 2-way apply, which
        # the context shift defeats.
        pytest.param(False, False, JobStatus.FAILED, id="without-base-or-parent-fails"),
    ],
)
@pytest.mark.django_db
def test_uplift_worker_three_way_handles_context_shift(
    provide_base: bool,
    provide_parent: bool,
    expected_status: str,
    repo_mc: Callable,
    git_repo: Path,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_context_shift_diff: str,
    three_way_patch: str,
):
    """A recorded base lets the worker recover a context shift that 2-way rejects."""
    base_sha = setup_three_way_repo(
        git_repo, apply_patch, three_way_base_diff, three_way_context_shift_diff
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = True

    revision = create_patch_revision(1, patch=three_way_patch)
    if provide_base:
        revision.base_revision = base_sha
    if provide_parent:
        revision.base_revision = "a" * 40
        revision.first_public_parent = base_sha
    revision.save()

    job = make_uplift_job_with_revisions(repo, user, [revision])
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000])

    uplift_worker.run_job(job)

    job.refresh_from_db()
    assert job.status == expected_status, (
        "Base availability should determine whether the context shift uplifts."
    )
    if expected_status == JobStatus.LANDED:
        applied_lines = repo.scm.read_checkout_file("test.txt").splitlines()
        assert "line6 changed on tip" in applied_lines, (
            "The train's own change should be kept."
        )
        assert "line8 modified by patch" in applied_lines, (
            "The revision should be rebased onto the train."
        )


@pytest.mark.django_db
def test_uplift_worker_mixed_stack_chains_unlanded_revisions(
    repo_mc: Callable,
    git_repo: Path,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_patch_diff: str,
    three_way_context_shift_diff: str,
    three_way_patch: str,
    three_way_patch_dependent_patch: str,
    three_way_second_dependent_patch: str,
):
    """Each unlanded revision applies at the unrebased commit of the one below it.

    D1 landed as L1. D2 fits only at L1, and D3 fits only at D2's commit on L1, as
    it edits D2's line and keeps the line 6 that the train changed.
    """
    base_sha, landed_d1_sha = setup_mixed_stack_repo(
        git_repo,
        apply_patch,
        three_way_base_diff,
        three_way_patch_diff,
        three_way_context_shift_diff,
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = True

    landed_revision = create_patch_revision(1, patch=three_way_patch)
    RevisionLandingJob.objects.create(revision=landed_revision, commit_id=landed_d1_sha)

    middle_revision = create_patch_revision(2, patch=three_way_patch_dependent_patch)
    middle_revision.base_revision = "a" * 40
    middle_revision.save()

    top_revision = create_patch_revision(3, patch=three_way_second_dependent_patch)
    top_revision.base_revision = "b" * 40
    top_revision.save()

    job = make_uplift_job_with_revisions(
        repo, user, [landed_revision, middle_revision, top_revision]
    )
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000, 8001, 8002])

    uplift_worker.run_job(job)

    job.refresh_from_db()
    assert job.status == JobStatus.LANDED, (
        "D3 should apply at D2's unrebased commit and rebase onto the train."
    )
    applied_lines = repo.scm.read_checkout_file("test.txt").splitlines()
    assert "line6 changed on tip" in applied_lines, (
        "The train's own change should be kept."
    )
    assert "line8 modified by patch" in applied_lines, (
        "D1 should be cherry-picked from its landed commit."
    )
    assert "line9 modified by the top revision" in applied_lines, (
        "D3's change should replace D2's on line 9."
    )
    train_head = repo.scm.describe_commit("origin/main").hash
    assert repo.scm.describe_commit("HEAD~3").hash == train_head, (
        "Only D1, D2 and D3 should be replayed on top of the train."
    )


@pytest.mark.django_db
def test_uplift_worker_three_way_fallback_conflict_reports_breakdown(
    repo_mc: Callable,
    git_repo: Path,
    caplog: pytest.LogCaptureFixture,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_context_shift_diff: str,
    three_way_unapplicable_patch: str,
):
    """A diff rejected at its recorded base and at the tip fails with a breakdown."""
    base_sha = setup_three_way_repo(
        git_repo, apply_patch, three_way_base_diff, three_way_context_shift_diff
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = True

    revision = create_patch_revision(1, patch=three_way_unapplicable_patch)
    revision.base_revision = base_sha
    revision.save()

    job = make_uplift_job_with_revisions(repo, user, [revision])
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000])

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "A diff that applies at neither base should fail the job."
    )
    assert f"does not apply at {base_sha}" in caplog.text, (
        "The recorded base should have been tried and abandoned."
    )
    assert "test.txt" in job.error, "The job error should name the rejected file."

    assert job.error_breakdown, "A rejected diff should produce an error breakdown."
    failed_paths = [path["path"] for path in job.error_breakdown["failed_paths"]]
    assert failed_paths == ["test.txt"], (
        "The breakdown should record only the rejected path, not leftovers from "
        "the abandoned attempt."
    )
    assert job.error_breakdown["rejects_paths"]["test.txt"].get("content"), (
        "The breakdown should carry the rejected hunk for display."
    )


@pytest.mark.django_db
def test_uplift_worker_three_way_rebase_conflict_reports_breakdown(
    repo_mc: Callable,
    git_repo: Path,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_conflicting_diff: str,
    three_way_patch: str,
):
    """A genuine conflict while rebasing onto the train fails with a breakdown."""
    base_sha = setup_three_way_repo(
        git_repo, apply_patch, three_way_base_diff, three_way_conflicting_diff
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = True

    revision = create_patch_revision(1, patch=three_way_patch)
    revision.base_revision = base_sha
    revision.save()

    job = make_uplift_job_with_revisions(repo, user, [revision])
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000])

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, "A true 3-way conflict should fail the job."
    assert "test.txt" in job.error, "The job error should name the conflicting file."
    assert "conflict" in job.error.lower(), (
        "The job error should indicate a merge conflict."
    )

    assert job.error_breakdown, "A conflict should produce an error breakdown."
    rejects_paths = job.error_breakdown.get("rejects_paths")
    assert rejects_paths, "The breakdown should record the conflicting paths."
    assert rejects_paths["test.txt"].get("content"), (
        "The breakdown should include the conflict content for display."
    )
    failed_paths = [path["path"] for path in job.error_breakdown["failed_paths"]]
    assert set(failed_paths) == set(rejects_paths.keys()), (
        "`failed_paths` and `rejects_paths` should be consistent."
    )


@pytest.mark.django_db
def test_uplift_worker_three_way_rebase_conflict_hands_off_to_hackbot(
    repo_mc: Callable,
    git_repo: Path,
    user,
    uplift_worker,
    create_patch_revision: Callable,
    monkeypatch: pytest.MonkeyPatch,
    make_uplift_job_with_revisions: Callable,
    mock_uplift_email_tasks,
    hackbot_uplift_enabled,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_conflicting_diff: str,
    three_way_patch: str,
):
    """A rebase conflict is handed to Hackbot with the rebase's conflicted tree."""
    base_sha = setup_three_way_repo(
        git_repo, apply_patch, three_way_base_diff, three_way_conflicting_diff
    )

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    uplift_worker.worker_instance.three_way_merge_enabled = True

    revision = create_patch_revision(1, patch=three_way_patch)
    revision.base_revision = base_sha
    revision.save()

    job = make_uplift_job_with_revisions(repo, user, [revision])
    job.submission.resolve_conflicts_with_ai = True
    job.submission.save()
    mock_moz_phab_uplift(monkeypatch, uplift_worker, [8000])

    start_resolution = mock.MagicMock(
        return_value=hackbot.RunRef(
            run_id=HACKBOT_RUN_ID, agent="uplift-resolve", status="pending"
        )
    )
    monkeypatch.setattr(
        hackbot.HackbotClient, "start_uplift_resolution", start_resolution
    )
    poll_task = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.poll_hackbot_resolution", poll_task
    )

    raised_conflicts = []
    original_rebase_onto = GitSCM.rebase_onto

    def spy_rebase_onto(scm: GitSCM, new_base: str, upstream: str):
        try:
            original_rebase_onto(scm, new_base, upstream)
        except PatchConflict as exc:
            raised_conflicts.append(exc)
            raise

    monkeypatch.setattr(GitSCM, "rebase_onto", spy_rebase_onto)

    assert uplift_worker.run_job(job), (
        "Handing a conflict to Hackbot should finish the worker's part of the job."
    )

    job.refresh_from_db()
    assert job.status == JobStatus.WAITING, "The job should wait on Hackbot."
    start_resolution.assert_called_once()
    assert len(raised_conflicts) == 1, "The rebase should have raised one conflict."

    resolution = job.hackbot_resolution
    assert resolution.conflict_revision == revision, (
        "The resolution should record which revision conflicted."
    )
    assert resolution.conflict_diff == raised_conflicts[0].conflict_diff, (
        "The resolution should save the conflicted tree the rebase captured."
    )
    assert "+<<<<<<<" in resolution.conflict_diff, (
        "The saved conflicted tree should hold the conflict markers."
    )
    poll_task.apply_async.assert_called_once_with(args=(resolution.id,))


PATCH_ADDS_HG_DIRECTORY = r"""
# HG changeset patch
# User Test User <test@example.com>
# Date 0 0
#      Thu Jan 01 00:00:00 1970 +0000
# Diff Start Line 7
Bug 1: add a Mercurial configuration file
diff --git a/.hg/hgrc b/.hg/hgrc
new file mode 100644
--- /dev/null
+++ b/.hg/hgrc
@@ -0,0 +1,1 @@
+[ui]
""".lstrip()


@pytest.mark.django_db
def test_uplift_worker_rejects_hg_directory_before_invoking_moz_phab(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
):
    """`PreventHgDirectoryCheck` blocks a patch that adds `.hg/` before `moz-phab` runs."""
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)

    revisions = [create_patch_revision(0, patch=PATCH_ADDS_HG_DIRECTORY)]

    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    job = make_uplift_job_with_revisions(repo, user, revisions)

    # `moz-phab uplift` must never run once the check rejects the patch.
    mock_moz_phab = mock.MagicMock()
    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", mock_moz_phab)

    assert not uplift_worker.run_job(job), (
        "Job should not complete when a patch adds `.hg/` metadata."
    )

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "Uplift job should fail when a landing check rejects the patch."
    )
    assert ".hg/hgrc" in job.error, (
        "Job error should identify the restricted `.hg/hgrc` path."
    )
    # `moz-phab uplift` must not run after a failed check.
    mock_moz_phab.assert_not_called()
    mock_success_task.apply_async.assert_not_called()
    mock_failure_task.apply_async.assert_called()


@pytest.mark.django_db
def test_create_uplift_revisions_invokes_cli_and_returns_response(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
):
    repo = repo_mc(SCMType.GIT, name="firefox-release", approval_required=True)

    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)

    api_key = user.profile.phabricator_api_key
    base_revision = "abcd1234"

    expected_response = {"commits": [{"rev_id": 9001}]}

    captured_call = {}

    def _capture_run(job_arg, base_rev_arg, env_arg, output_path_arg):
        captured_call["job"] = job_arg
        captured_call["base_revision"] = base_rev_arg
        captured_call["env"] = env_arg
        captured_call["output_path"] = output_path_arg
        with open(output_path_arg, "w", encoding="utf-8") as fh:
            json.dump(expected_response, fh)

    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", _capture_run)

    response = uplift_worker.create_uplift_revisions(job, api_key, base_revision)

    assert response == expected_response, (
        "`create_uplift_revisions` should return the JSON read from the output file."
    )
    assert captured_call, (
        "`create_uplift_revisions` should invoke `run_moz_phab_uplift`."
    )
    assert captured_call["job"] == job, (
        "`run_moz_phab_uplift` should be called with the uplift job."
    )
    assert captured_call["base_revision"] == base_revision, (
        "`run_moz_phab_uplift` should receive the base revision."
    )
    assert captured_call["env"]["MOZPHAB_PHABRICATOR_API_TOKEN"] == api_key, (
        "`run_moz_phab_uplift` should set the API key in the environment."
    )


@pytest.mark.django_db
def test_create_uplift_revisions_invalid_json_marks_job_failed(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
):
    repo = repo_mc(SCMType.GIT, name="firefox-release", approval_required=True)
    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)

    api_key = user.profile.phabricator_api_key

    def _write_invalid_json(job_arg, base_rev_arg, env_arg, output_path_arg):
        with open(output_path_arg, "w", encoding="utf-8") as fh:
            fh.write("not-json")

    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", _write_invalid_json)

    with pytest.raises(PermanentFailureException):
        uplift_worker.create_uplift_revisions(job, api_key, "abcd1234")

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, "Invalid JSON output should fail the job."


@pytest.mark.django_db
def test_run_moz_phab_uplift_invokes_subprocess_with_expected_args(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    monkeypatch,
    tmp_path,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)

    env = {"MOZPHAB_PHABRICATOR_API_TOKEN": user.profile.phabricator_api_key}
    output_path = tmp_path / "uplift.json"
    base_revision = "abcd1234"

    fake_run = mock.MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(subprocess, "run", fake_run)

    uplift_worker.run_moz_phab_uplift(
        job,
        base_revision,
        env,
        str(output_path),
    )

    fake_run.assert_called_once()
    called_cmd = fake_run.call_args.args[0]
    assert called_cmd[:5] == [
        "moz-phab",
        "uplift",
        "--yes",
        "--no-rebase",
        "--output-file",
    ], "`run_moz_phab_uplift` should call moz-phab uplift with no prompts or rebase."
    expected_repo_identifier = repo.short_name or repo.name
    assert called_cmd[6:] == [
        "--train",
        expected_repo_identifier,
        base_revision,
        "HEAD",
    ], "`run_moz_phab_uplift` should include repo and revisions in the command."
    assert fake_run.call_args.kwargs["cwd"] == repo.system_path, (
        "`run_moz_phab_uplift` should use the repo path as the cwd."
    )
    assert fake_run.call_args.kwargs["env"] == env, (
        "`run_moz_phab_uplift` should forward the prepared environment."
    )
    assert fake_run.call_args.kwargs["encoding"] == "utf-8", (
        "`run_moz_phab_uplift` should request UTF-8 encoding."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "resolved_commit_count,expect_merge_conflict",
    (
        (1, True),
        (2, False),
    ),
)
def test_run_moz_phab_uplift_passes_the_merge_conflict_of_a_resolved_job(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    monkeypatch,
    tmp_path,
    resolved_commit_count: int,
    expect_merge_conflict: bool,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revision = create_patch_revision(1)
    job = make_uplift_job_with_revisions(repo, user, [revision])
    make_hackbot_resolution(
        job,
        revision,
        conflict_diff=CONFLICT_DIFF,
        patch="From 1234 Mon Sep 17 00:00:00 2001\n",
    )

    resolved_commits = [
        mock.MagicMock(hash=f"{index}" * 40) for index in range(resolved_commit_count)
    ]
    describe_local_changes = mock.MagicMock(return_value=resolved_commits)
    monkeypatch.setattr(GitSCM, "describe_local_changes", describe_local_changes)

    offered_conflict_diffs = []

    def run_moz_phab(command, **kwargs):
        if "--merge-conflict" in command:
            conflict_diff_path = command[command.index("--merge-conflict") + 1]
            offered_conflict_diffs.append(Path(conflict_diff_path).read_text())
        return subprocess.CompletedProcess(command, 0, "", "")

    fake_run = mock.MagicMock(side_effect=run_moz_phab)
    monkeypatch.setattr(subprocess, "run", fake_run)

    uplift_worker.run_moz_phab_uplift(job, "abcd1234", {}, str(tmp_path / "out.json"))

    describe_local_changes.assert_called_once_with(base_cset="abcd1234")
    command = fake_run.call_args.args[0]
    if not expect_merge_conflict:
        assert "--merge-conflict" not in command, (
            "The merge conflict should be left out when Hackbot's commits don't "
            "match the job's revisions."
        )
        return

    assert offered_conflict_diffs == [CONFLICT_DIFF], (
        "The conflicted tree should be passed to `moz-phab uplift` as a diff file."
    )
    assert command[command.index("--merge-conflict-commit") + 1] == "0" * 40, (
        "The merge conflict should go on the conflicting revision's commit."
    )


@pytest.mark.django_db
def test_uplift_worker_mozphab_failure_marks_failed(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)

    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=normal_patch(1)),
    ]

    # Two small valid patches.
    job = make_uplift_job_with_revisions(repo, user, revisions)

    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    # Allow real update_repo/apply_patch; make `moz-phab uplift` throw.
    def _uplift_fail(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=2,
            cmd=["moz-phab", "uplift", "--yes", "--no-rebase"],
            output="",
            stderr="boom",
        )

    # Patch subprocess.run inside the worker's `run_moz_phab_uplift`.
    monkeypatch.setattr(subprocess, "run", _uplift_fail)

    assert not uplift_worker.run_job(job), "Job should not complete successfully."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "Job should be marked FAILED on moz-phab error."
    )
    assert UpliftRevision.objects.count() == 0, (
        "No UpliftRevision should be created on failure."
    )
    mock_failure_task.apply_async.assert_called_once()
    mock_success_task.apply_async.assert_not_called()


@pytest.mark.django_db
def test_uplift_worker_apply_patch_invalid_patch_raises_and_does_not_land(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
):
    repo = repo_mc(SCMType.GIT, name="firefox-esr", approval_required=True)

    # Create a job where one revision has a bad patch.
    revisions = [
        create_patch_revision(0, patch=normal_patch(0)),
        create_patch_revision(1, patch=PATCH_CHANGE_MISSING_CONTENT),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)

    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    # Ensure run_moz_phab_uplift won't be triggered if apply_patch fails.
    mocked_run_moz = mock.MagicMock()
    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", mocked_run_moz)

    assert not uplift_worker.run_job(job), "Job should not complete successfully."

    job.refresh_from_db()
    assert job.status != JobStatus.LANDED, (
        "Job must not be LANDED when apply_patch fails."
    )
    assert UpliftRevision.objects.count() == 0, (
        "Apply-patch failure should not create UpliftRevision records."
    )
    assert job.created_revision_ids == [], (
        "Apply-patch failure should leave created_revision_ids empty."
    )

    mock_failure_task.apply_async.assert_called_once()
    mock_success_task.apply_async.assert_not_called()
    mocked_run_moz.assert_not_called()

    failure_args = mock_failure_task.apply_async.call_args[1]["args"]
    assert failure_args[0] == user.email
    assert failure_args[1] == (repo.short_name or repo.name)
    assert failure_args[2], "Job URL should be included for patch failures."
    assert failure_args[3], "Failure reason should be included for patch failures."


HACKBOT_RUN_ID = "0b6c1f4e-6c1a-4bd4-9a77-3c1d1f3f4d10"

CONFLICT_DIFF = """diff --git a/README b/README
--- a/README
+++ b/README
@@ -1 +1,5 @@
+<<<<<<< HEAD
 tip
+=======
+uplift
+>>>>>>> 1234567 (Uplift me)
"""


@pytest.fixture
def conflict_on_second_revision(monkeypatch: pytest.MonkeyPatch):
    """Make `GitSCM.apply_patch` conflict on the second revision of a job."""
    original_apply_patch = GitSCM.apply_patch
    applied_diffs = []

    def apply_patch_conflicting(scm: GitSCM, diff: str, *args, **kwargs):
        applied_diffs.append(diff)
        if len(applied_diffs) == 2:
            raise PatchConflict(
                "Cherry-picking 1234567 failed with conflicts in: README",
                conflicts={"README": {"content": CONFLICT_DIFF, "changeset_id": "abc"}},
                conflict_diff=CONFLICT_DIFF,
            )
        return original_apply_patch(scm, diff, *args, **kwargs)

    monkeypatch.setattr(GitSCM, "apply_patch", apply_patch_conflicting)


@pytest.mark.django_db
def test_uplift_worker_hands_conflict_to_hackbot_when_opted_in(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
    conflict_on_second_revision,
    hackbot_uplift_enabled,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    job.submission.resolve_conflicts_with_ai = True
    job.submission.save()

    start_resolution = mock.MagicMock(
        return_value=hackbot.RunRef(
            run_id=HACKBOT_RUN_ID, agent="uplift-resolve", status="pending"
        )
    )
    monkeypatch.setattr(
        hackbot.HackbotClient, "start_uplift_resolution", start_resolution
    )
    poll_task = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.poll_hackbot_resolution", poll_task
    )
    run_moz_phab_uplift = mock.MagicMock()
    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", run_moz_phab_uplift)
    mock_success_task, mock_failure_task = mock_uplift_email_tasks

    assert uplift_worker.run_job(job), (
        "Handing a conflict to Hackbot should finish the worker's part of the job."
    )

    job.refresh_from_db()
    resolution = job.hackbot_resolution
    assert job.status == JobStatus.WAITING, "The job should wait on Hackbot."
    assert str(resolution.run_id) == HACKBOT_RUN_ID, (
        "The Hackbot run ID should be saved for polling."
    )
    assert resolution.conflict_revision == revisions[1], (
        "The resolution should record which revision conflicted."
    )
    assert len(resolution.base_commit) == 40, (
        "The commit the uplift was applied onto should be saved."
    )
    assert resolution.conflict_diff == CONFLICT_DIFF, (
        "The conflicted tree's diff should be saved to compare with the resolution."
    )
    assert job.error_breakdown["revision_id"] == 2, (
        "The breakdown should still describe the conflict."
    )
    poll_task.apply_async.assert_called_once_with(args=(resolution.id,))

    inputs = start_resolution.call_args.args[0]
    assert inputs.to_json() == {
        "target_branch": repo.default_branch,
        "target_commit": resolution.base_commit,
        "sources": (
            {"kind": "phabricator", "revision_id": 1, "diff_id": 1},
            {"kind": "phabricator", "revision_id": 2, "diff_id": 2},
        ),
    }, "Every revision of the job should be sent, pinned to its diff and base."
    assert start_resolution.call_args.kwargs["on_behalf_of"] == user.email, (
        "The run should be requested on behalf of the uplift requester."
    )

    run_moz_phab_uplift.assert_not_called()
    mock_success_task.apply_async.assert_not_called()
    mock_failure_task.apply_async.assert_not_called()


@pytest.mark.django_db
def test_hackbot_uplift_inputs_name_the_revision_of_a_landed_commit(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    landed = {1: "a" * 40}
    monkeypatch.setattr(
        Revision,
        "get_latest_landing_commit_id",
        lambda revision: landed.get(revision.revision_id),
    )
    scm = mock.MagicMock()
    scm.commit_exists.return_value = True

    inputs = uplift_worker.hackbot_uplift_inputs(job, scm, "b" * 40)

    assert inputs.to_json()["sources"] == (
        {"kind": "git", "commit": "a" * 40, "revision_id": 1},
        {"kind": "phabricator", "revision_id": 2, "diff_id": 2},
    ), "A landed revision should be sent as its commit, with its revision ID."


@pytest.mark.django_db
def test_uplift_worker_fails_conflict_when_hackbot_cannot_start(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
    conflict_on_second_revision,
    hackbot_uplift_enabled,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    job.submission.resolve_conflicts_with_ai = True
    job.submission.save()

    monkeypatch.setattr(
        hackbot.HackbotClient,
        "start_uplift_resolution",
        mock.MagicMock(side_effect=requests.ConnectionError("Hackbot is down")),
    )
    _mock_success_task, mock_failure_task = mock_uplift_email_tasks

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "A conflict Hackbot cannot be asked about should fail the job as before."
    )
    assert job.error_breakdown["revision_id"] == 2, (
        "The failed job should still carry the merge conflict breakdown."
    )
    assert not job.hackbot_resolutions.exists(), "No Hackbot run should be recorded."
    mock_failure_task.apply_async.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "opted_in,hackbot_enabled",
    (
        (False, True),
        (True, False),
    ),
)
def test_uplift_worker_fails_conflict_without_opt_in_or_config(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
    conflict_on_second_revision,
    request,
    opted_in: bool,
    hackbot_enabled: bool,
):
    if hackbot_enabled:
        request.getfixturevalue("hackbot_uplift_enabled")

    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    job.submission.resolve_conflicts_with_ai = opted_in
    job.submission.save()

    start_resolution = mock.MagicMock()
    monkeypatch.setattr(
        hackbot.HackbotClient, "start_uplift_resolution", start_resolution
    )

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "Without both the opt-in and `UPLIFT_HACKBOT_ENABLED`, a merge conflict "
        "should fail the job."
    )
    start_resolution.assert_not_called()


@pytest.mark.django_db
def test_uplift_worker_fails_conflict_without_a_conflicted_tree(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    monkeypatch,
    make_uplift_job_with_revisions,
    mock_uplift_email_tasks,
    hackbot_uplift_enabled,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revision = create_patch_revision(1, patch=normal_patch(0))
    job = make_uplift_job_with_revisions(repo, user, [revision])
    job.submission.resolve_conflicts_with_ai = True
    job.submission.save()

    monkeypatch.setattr(
        GitSCM,
        "apply_patch",
        mock.MagicMock(side_effect=PatchConflict("error: patch failed: README:1")),
    )
    start_resolution = mock.MagicMock()
    monkeypatch.setattr(
        hackbot.HackbotClient, "start_uplift_resolution", start_resolution
    )
    _mock_success_task, mock_failure_task = mock_uplift_email_tasks

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, (
        "A conflict with no conflicted tree to compare a resolution with should "
        "fail the job."
    )
    start_resolution.assert_not_called()
    mock_failure_task.apply_async.assert_called_once()
    assert job.error.startswith(HACKBOT_SKIPPED_NO_CONFLICTED_TREE), (
        "The job's error should say why Hackbot wasn't asked to resolve the conflict."
    )
    assert job.error_breakdown["note"] == HACKBOT_SKIPPED_NO_CONFLICTED_TREE, (
        "The breakdown should carry the reason, so the job page shows it."
    )


DIFF_MISSING_CONTENT = """diff --git a/test.txt b/test.txt
--- a/test.txt
+++ b/test.txt
@@ -1,1 +1,1 @@
-LINE THAT IS NOT HERE
+adding different line
"""


def git_output(repo_path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo_path, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def resubmitted_hackbot_job(
    repo_mc,
    git_repo,
    user,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    diff_to_git_patch,
) -> Callable[[str], UpliftJob]:
    """Build an uplift job resubmitted with a Hackbot resolution of `diff`."""

    def make_resubmitted_job(diff: str | None = None) -> UpliftJob:
        repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
        revision = create_patch_revision(1, patch=normal_patch(0))
        job = make_uplift_job_with_revisions(repo, user, [revision])
        make_hackbot_resolution(
            job,
            revision,
            base_commit=git_output(git_repo, "rev-parse", "HEAD"),
            run_id=HACKBOT_RUN_ID,
            patch=diff_to_git_patch(
                diff or revision.diff,
                commit_description=revision.commit_message,
                author="Dev Eloper <dev@mozilla.example>",
            )
            + "\n",
        )
        return job

    return make_resubmitted_job


@pytest.fixture
def mock_request_approval_task(monkeypatch: pytest.MonkeyPatch) -> mock.MagicMock:
    """Replace the task requesting approval of an AI change on Phabricator."""
    request_approval_task = mock.MagicMock()
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.request_ai_change_approval",
        request_approval_task,
    )
    return request_approval_task


@pytest.mark.django_db
def test_uplift_worker_applies_hackbot_resolution_onto_moved_tip(
    git_repo,
    uplift_worker,
    monkeypatch,
    mock_uplift_email_tasks,
    resubmitted_hackbot_job,
    mock_request_approval_task,
):
    job = resubmitted_hackbot_job()

    # The train moves on while Hackbot resolves the conflict.
    (git_repo / "drift.txt").write_text("drift\n")
    git_output(git_repo, "add", "drift.txt")
    git_output(git_repo, "commit", "-m", "Bug 2: land something else on the train")
    moved_tip = git_output(git_repo, "rev-parse", "HEAD")

    uplift_base_revisions = []

    def write_uplift_commits(job_arg, base_revision, env, output_path):
        uplift_base_revisions.append(base_revision)
        with open(output_path, "w", encoding="utf-8") as output_file:
            json.dump({"commits": [{"rev_id": 7000}]}, output_file)

    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", write_uplift_commits)
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.set_uplift_request_form_on_revision",
        mock.MagicMock(),
    )
    cherry_pick_commit = mock.MagicMock()
    monkeypatch.setattr(GitSCM, "cherry_pick_commit", cherry_pick_commit)

    assert uplift_worker.run_job(job), "Applying the resolution should succeed."

    job.refresh_from_db()
    assert job.status == JobStatus.LANDED, "The uplift should be created."
    assert job.created_revision_ids == [7000], "The new revision should be recorded."
    assert uplift_base_revisions == [moved_tip], (
        "`moz-phab uplift` should run from the train's current tip."
    )
    cherry_pick_commit.assert_not_called()

    checkout = job.target_repo.system_path
    assert git_output(checkout, "rev-parse", "HEAD~1") == moved_tip, (
        "The resolution should be rebased onto the train's current tip."
    )
    assert git_output(checkout, "log", "-1", "--format=%an <%ae>") == (
        "Dev Eloper <dev@mozilla.example>"
    ), "The resolution should keep the author from Hackbot's patch."
    assert "adding another line" in (Path(checkout) / "test.txt").read_text(), (
        "The resolution's change should be in the checkout."
    )


# The conflicted `test.txt`, as `GitSCM.conflicted_tree_diff` would capture it when
# `normal_patch(0)` conflicts on the seeded repository.
SEEDED_REPO_CONFLICT_DIFF = """\
diff --git a/test.txt b/test.txt
--- a/test.txt
+++ b/test.txt
@@ -1 +1,5 @@
 TEST
+<<<<<<< HEAD
+=======
+adding another line
+>>>>>>> 1234567 (Bug 35: add another line)
"""


@pytest.mark.django_db
@pytest.mark.parametrize(
    "conflict_diff,expect_resolution_diff",
    (
        (SEEDED_REPO_CONFLICT_DIFF, True),
        ("", False),
    ),
)
def test_uplift_worker_records_how_hackbot_resolved_the_conflict(
    uplift_worker,
    monkeypatch,
    mock_uplift_email_tasks,
    resubmitted_hackbot_job,
    mock_request_approval_task,
    conflict_diff: str,
    expect_resolution_diff: bool,
):
    job = resubmitted_hackbot_job()
    resolution = job.hackbot_resolution
    resolution.conflict_diff = conflict_diff
    resolution.save()

    def write_uplift_commits(job_arg, base_revision, env, output_path):
        with open(output_path, "w", encoding="utf-8") as output_file:
            json.dump(
                {
                    "commits": [{"rev_id": 7000}],
                    "merge_conflict": {
                        "rev_id": 7000,
                        "diff_id": 50,
                        "resolution_diff_id": 51,
                    },
                },
                output_file,
            )

    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", write_uplift_commits)
    monkeypatch.setattr(
        "lando.api.legacy.workers.uplift_worker.set_uplift_request_form_on_revision",
        mock.MagicMock(),
    )

    assert uplift_worker.run_job(job), "Applying the resolution should succeed."

    job.refresh_from_db()
    revision_id, request = mock_request_approval_task.apply_async.call_args.kwargs[
        "args"
    ]
    assert revision_id == 7000, (
        "Approval should be requested on the new uplift revision."
    )
    resolution.refresh_from_db()
    assert resolution.uplift_revision_ids == [7000], (
        "The resolution should record which revision needs the approval."
    )
    mock_success_task, _mock_failure_task = mock_uplift_email_tasks
    assert mock_success_task.apply_async.call_args.kwargs["args"][5] == [7000], (
        "The success email should list the revisions needing approval."
    )
    details = request["details"]
    assert details.startswith("Lando encountered a merge conflict"), (
        "The request's details should lead with what happened to this revision."
    )
    assert "when uplifting D1 to `firefox-beta`" in details, (
        "The request's details should name the revision that conflicted."
    )

    if not expect_resolution_diff:
        assert resolution.resolution_diff == "", (
            "Without the conflicted tree, no comparison can be made."
        )
        return

    assert resolution.resolution_diff not in details, (
        "The resolution diff should be left to the diff comparison, not repeated."
    )

    assert "-<<<<<<< HEAD" in resolution.resolution_diff, (
        "The resolution diff should show Hackbot removing the conflict markers."
    )
    assert "\n adding another line\n" in resolution.resolution_diff, (
        "Lines the conflict and the resolution share should only be context."
    )


@pytest.mark.django_db
def test_uplift_worker_requests_approval_of_the_resolution(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    mock_request_approval_task,
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
        create_patch_revision(3, patch=normal_patch(2)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    resolution = make_hackbot_resolution(
        job,
        revisions[1],
        findings={"summary": "Kept both sides.", "confidence": "high"},
    )

    uplift_worker.request_hackbot_resolution_approval(
        resolution,
        [7000, 7001, 7002],
        {"rev_id": "7001", "diff_id": 50, "resolution_diff_id": 51},
    )

    requests_by_revision = dict(
        call.kwargs["args"]
        for call in mock_request_approval_task.apply_async.call_args_list
    )
    assert resolution.uplift_revision_ids == [7001, 7002], (
        "The conflicting revision and every one after it may hold Hackbot's "
        "resolution, so each should need approval."
    )
    assert list(requests_by_revision) == [7001, 7002], (
        "Approval should be requested on every revision that may hold the resolution."
    )
    assert requests_by_revision[7001] == {
        "kind": "merge-conflict",
        "changeDiffID": 51,
        "baseDiffID": 50,
        "summary": "Kept both sides.",
        "confidence": "high",
        "details": format_hackbot_run_link(
            format_resolution_details(2, "firefox-beta", "", has_comparison=True),
            str(resolution.run_id),
        ),
    }, "The request should compare the conflict diff with the resolution diff."
    assert requests_by_revision[7002] == {
        "kind": "merge-conflict",
        "summary": "Kept both sides.",
        "confidence": "high",
        "details": format_hackbot_run_link(
            format_later_revision_details(2, "firefox-beta"), str(resolution.run_id)
        ),
    }, "A later revision's request has no diffs to compare, so uses its active diff."


@pytest.mark.django_db
def test_uplift_worker_truncates_a_long_summary_in_approval_requests(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    mock_request_approval_task,
):
    """Bug 2098365: a summary over Phabricator's limit is trimmed, not rejected."""
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revision = create_patch_revision(1, patch=normal_patch(0))
    job = make_uplift_job_with_revisions(repo, user, [revision])
    long_summary = "Kept both sides. " * 2000
    resolution = make_hackbot_resolution(
        job, revision, findings={"summary": long_summary, "confidence": "medium"}
    )

    uplift_worker.request_hackbot_resolution_approval(resolution, [7000], None)

    mock_request_approval_task.apply_async.assert_called_once()
    revision_id, request = mock_request_approval_task.apply_async.call_args.kwargs[
        "args"
    ]
    assert len(request["summary"].encode("utf-8")) <= MAX_AI_CHANGE_SUMMARY_BYTES, (
        "The summary should fit Phabricator's `summary` limit."
    )
    assert request["summary"].endswith("…"), "A cut summary should end in an ellipsis."
    assert resolution.result.summary == long_summary, (
        "The resolution should keep Hackbot's full summary."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "created_revision_ids,expected_revision_ids",
    (
        ([7000, 7001], [7000, 7001]),
        ([7000, 7001, 7002], [7000, 7001, 7002]),
    ),
)
def test_uplift_worker_requests_approval_without_a_merge_conflict(
    repo_mc,
    user,
    uplift_worker,
    create_patch_revision,
    normal_patch,
    make_uplift_job_with_revisions,
    make_hackbot_resolution,
    mock_request_approval_task,
    created_revision_ids: list[int],
    expected_revision_ids: list[int],
):
    repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
    revisions = [
        create_patch_revision(1, patch=normal_patch(0)),
        create_patch_revision(2, patch=normal_patch(1)),
    ]
    job = make_uplift_job_with_revisions(repo, user, revisions)
    resolution = make_hackbot_resolution(job, revisions[0])

    uplift_worker.request_hackbot_resolution_approval(
        resolution, created_revision_ids, None
    )

    requests_by_revision = dict(
        call.kwargs["args"]
        for call in mock_request_approval_task.apply_async.call_args_list
    )
    assert resolution.uplift_revision_ids == expected_revision_ids, (
        "Every revision from the conflict on should need approval, or all of them "
        "when the revisions don't match one to one."
    )
    assert list(requests_by_revision) == expected_revision_ids, (
        "Approval should be requested on every revision that may hold the resolution."
    )
    assert not any(
        "changeDiffID" in request for request in requests_by_revision.values()
    ), "Without a merge conflict diff, each request should use the active diff."


@pytest.mark.django_db
def test_uplift_worker_fails_when_hackbot_resolution_does_not_apply(
    uplift_worker,
    monkeypatch,
    mock_uplift_email_tasks,
    resubmitted_hackbot_job,
):
    job = resubmitted_hackbot_job(DIFF_MISSING_CONTENT)

    run_moz_phab_uplift = mock.MagicMock()
    monkeypatch.setattr(uplift_worker, "run_moz_phab_uplift", run_moz_phab_uplift)
    _mock_success_task, mock_failure_task = mock_uplift_email_tasks

    assert not uplift_worker.run_job(job), "The job should not complete."

    job.refresh_from_db()
    assert job.status == JobStatus.FAILED, "A resolution that won't apply should fail."
    assert job.error.startswith("Lando could not apply the resolution from Hackbot"), (
        "The error should say the Hackbot resolution failed to apply."
    )
    run_moz_phab_uplift.assert_not_called()
    mock_failure_task.apply_async.assert_called_once()


def test_assessment_bug_uses_selected_tips_with_gaps(phabdouble):
    """Omitted intermediate revisions preserve ancestry; omitted tips are ignored."""
    root = phabdouble.revision(bug_id=UPLIFT_BUG_ID + 1)
    middle = phabdouble.revision(depends_on=[root])
    selected_tip = phabdouble.revision(bug_id=UPLIFT_BUG_ID, depends_on=[middle])
    phabdouble.revision(bug_id=UPLIFT_BUG_ID + 2, depends_on=[selected_tip])

    assert (
        get_bug_id_for_stack_tips(
            phabdouble.get_phabricator_client(), [selected_tip["id"], root["id"]]
        )
        == UPLIFT_BUG_ID
    ), "Only the selected tip's bug should be used, not its ancestors' or descendants'."


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_files_a_new_assessment_under_the_bug(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Mixed-bug stacks sharing a tip bug can be assessed and linked together."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    first_root = phabdouble.revision(bug_id=UPLIFT_BUG_ID + 1)
    first_tip = phabdouble.revision(bug_id=UPLIFT_BUG_ID, depends_on=[first_root])
    second_root = phabdouble.revision(bug_id=None)
    second_tip = phabdouble.revision(bug_id=UPLIFT_BUG_ID, depends_on=[second_root])
    # Selection order must not decide which revisions are tips.
    revision_ids = [
        first_tip["id"],
        second_root["id"],
        second_tip["id"],
        first_root["id"],
    ]
    revisions_param = ",".join(str(revision_id) for revision_id in revision_ids)

    response = authenticated_client.get(
        reverse("uplift-request-page"), {"revisions": revisions_param}
    )
    assert response.status_code == 200, "Mixed-bug stacks should load the batch page."
    assert response.context_data["bug_id"] == UPLIFT_BUG_ID, (
        "The page should resolve the bug shared by the stack tips."
    )

    response = authenticated_client.post(
        reverse("uplift-request-page"),
        data={
            "revision_ids": revisions_param,
            **UPLIFT_ASSESSMENT_ANSWERS,
        },
    )

    assert response.status_code == 302, "A successful submission should redirect."
    assessment = UpliftAssessment.objects.get()
    assert assessment.bug_id == UPLIFT_BUG_ID, (
        "The new assessment should be filed under the stack tips' common bug."
    )
    assert sorted(assessment.revisions.values_list("revision_id", flat=True)) == sorted(
        revision_ids
    ), "Every revision should be linked to the assessment."


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_links_an_existing_assessment_without_duplicating(
    mock_apply_async, authenticated_client, user, phabdouble, django_user_model
):
    """Reusing a colleague's assessment links it without creating another."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    colleague = django_user_model.objects.create_user(
        username="colleague", email="colleague@example.com"
    )
    existing = UpliftAssessment.objects.create(
        user=colleague, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )

    authenticated_client.post(
        reverse("uplift-request-page"),
        data={
            "revision_ids": str(revision_id),
            "assessment": existing.id,
            **UPLIFT_ASSESSMENT_ANSWERS,
        },
    )

    assert UpliftAssessment.objects.count() == 1, (
        "Reusing an assessment should not create a new one."
    )
    existing.refresh_from_db()
    assert existing.user == colleague, "A reused assessment should keep its author."
    assert UpliftRevision.objects.get(revision_id=revision_id).assessment == existing, (
        "The revision should be linked to the reused assessment."
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_files_the_users_legacy_assessment_under_the_bug(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Reusing an assessment from before `bug_id` existed files it under the bug."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    legacy = UpliftAssessment.objects.create(
        user=user, bug_id=None, **UPLIFT_ASSESSMENT_ANSWERS
    )

    authenticated_client.post(
        reverse("uplift-request-page"),
        data={
            "revision_ids": str(revision_id),
            "assessment": legacy.id,
            **UPLIFT_ASSESSMENT_ANSWERS,
        },
    )

    legacy.refresh_from_db()
    assert legacy.bug_id == UPLIFT_BUG_ID, (
        "The user's legacy assessment should be filed under the bug it is reused for."
    )


@pytest.mark.parametrize(
    "tip_bug_id,expected_error",
    [
        (UPLIFT_BUG_ID + 1, "stack tips span more than one bug"),
        (None, "stack tips need a bug number"),
    ],
)
@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_requires_stack_tips_to_share_a_bug(
    mock_apply_async, authenticated_client, user, phabdouble, tip_bug_id, expected_error
):
    """Every selected tip needs the same bug, including branches of one stack."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    root = phabdouble.revision(bug_id=UPLIFT_BUG_ID)
    revision_ids = [
        root["id"],
        phabdouble.revision(bug_id=UPLIFT_BUG_ID, depends_on=[root])["id"],
        phabdouble.revision(bug_id=tip_bug_id, depends_on=[root])["id"],
    ]
    revisions_param = ",".join(str(revision_id) for revision_id in revision_ids)

    response = authenticated_client.get(
        reverse("uplift-request-page"), {"revisions": revisions_param}
    )
    assert response.status_code == 302, "An invalid batch should redirect."

    response = authenticated_client.post(
        reverse("uplift-request-page"),
        data={
            "revision_ids": revisions_param,
            **UPLIFT_ASSESSMENT_ANSWERS,
        },
    )

    assert response.status_code == 302, "A refused submission should redirect."
    assert UpliftAssessment.objects.count() == 0, (
        "No assessment should be created when the stack tips lack a common bug."
    )
    assert UpliftRevision.objects.count() == 0, "No revision should be linked."
    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    mock_apply_async.assert_not_called()
    assert any(expected_error in message for message in flash_messages), (
        f"Should explain why the tips cannot share an assessment: {flash_messages=}"
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_links_an_existing_assessment_in_one_click(
    mock_apply_async, authenticated_client, user, phabdouble, django_user_model
):
    """Linking from the batch page needs no answers and leaves the assessment as is."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_ids = [
        phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"],
        phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"],
    ]
    colleague = django_user_model.objects.create_user(
        username="colleague", email="colleague@example.com"
    )
    existing = UpliftAssessment.objects.create(
        user=colleague, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )

    response = authenticated_client.post(
        reverse("uplift-request-link-page"),
        data={
            "revision_ids": ",".join(str(revision_id) for revision_id in revision_ids),
            "assessment": existing.id,
        },
    )

    assert response.status_code == 302, "Linking should redirect."
    assert response.url == reverse("revisions-page", args=[revision_ids[0]]), (
        "Linking should land on the first revision's page."
    )
    assert UpliftAssessment.objects.count() == 1, (
        "Linking should not create another assessment."
    )
    existing.refresh_from_db()
    assert existing.user == colleague, "A linked assessment should keep its author."
    assert existing.user_impact == UPLIFT_ASSESSMENT_ANSWERS["user_impact"], (
        "Linking should leave the assessment's answers unchanged."
    )
    assert set(
        UpliftRevision.objects.filter(assessment=existing).values_list(
            "revision_id", flat=True
        )
    ) == set(revision_ids), "Every revision should be linked to the assessment."
    assert mock_apply_async.call_count == len(revision_ids), (
        "The form should be set on every revision carrying the assessment."
    )


@mock.patch("lando.ui.legacy.revisions.set_uplift_request_form_on_revision.apply_async")
@pytest.mark.django_db
def test_batch_page_link_rejects_an_assessment_from_another_bug(
    mock_apply_async, authenticated_client, user, phabdouble
):
    """Only an assessment filed against the revisions' bug may be linked."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    other_bug = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID + 1, **UPLIFT_ASSESSMENT_ANSWERS
    )

    response = authenticated_client.post(
        reverse("uplift-request-link-page"),
        data={"revision_ids": str(revision_id), "assessment": other_bug.id},
    )

    assert not UpliftRevision.objects.filter(revision_id=revision_id).exists(), (
        "The revision should not be linked to another bug's assessment."
    )
    mock_apply_async.assert_not_called()
    flash_messages = [str(message) for message in get_messages(response.wsgi_request)]
    assert any("not filed against bug" in message for message in flash_messages), (
        f"Should explain why the assessment cannot be linked: {flash_messages=}"
    )


@pytest.mark.django_db
def test_display_answers_resolves_choice_labels(user):
    """Every question is returned, with choice fields in human-readable form."""
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )

    answers = {answer.label: answer.value for answer in assessment.display_answers()}

    assert set(answers) == set(UpliftAssessment.CONDUIT_FIELDS.values()), (
        "Every question on the form should be returned for display."
    )
    labels = UpliftAssessment.CONDUIT_FIELDS
    assert answers[labels["covered_by_testing"]] == "Yes", (
        "A choice field should be shown as its label, not its stored value."
    )
    assert answers[labels["risk_associated_with_patch"]] == "Low", (
        "`risk_associated_with_patch` should be shown as its label."
    )
    assert answers[labels["user_impact"]] == UPLIFT_ASSESSMENT_ANSWERS["user_impact"], (
        "A free-text field should be shown exactly as it was entered."
    )


@pytest.mark.django_db
def test_batch_page_offers_the_bugs_existing_assessments(
    authenticated_client, user, phabdouble
):
    """The page shows the assessments already filed against the revisions' bug."""
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    assessment = UpliftAssessment.objects.create(
        user=user, bug_id=UPLIFT_BUG_ID, **UPLIFT_ASSESSMENT_ANSWERS
    )

    response = authenticated_client.get(
        reverse("uplift-request-page"), {"revisions": str(revision_id)}
    )

    assert response.status_code == 200, "The batch page should load."
    assert response.context_data["bug_assessments"] == [assessment], (
        "The bug's existing assessment should be offered for reuse."
    )


RESOLUTION_DIFF = """\
diff --git a/test.txt b/test.txt
--- a/test.txt
+++ b/test.txt
@@ -1,5 +1,2 @@
 TEST
-<<<<<<< HEAD
-=======
 adding another line
->>>>>>> 1234567 (Bug 35: add another line)
"""


def test_format_resolution_details_points_at_the_comparison():
    details = format_resolution_details(
        1234, "firefox-beta", RESOLUTION_DIFF, has_comparison=True
    )

    assert details.startswith(
        "Lando encountered a merge conflict in `test.txt` when uplifting D1234 to "
        "`firefox-beta`, and Hackbot resolved it."
    ), "The details should name the conflicted files, the revision and the train."
    assert "The diff comparison shows how Hackbot changed" in details, (
        "The details should point at the diff comparison for the change itself."
    )
    assert "```" not in details and "<<<<<<<" not in details, (
        "The resolution diff should be left to the diff comparison, not repeated."
    )


def test_format_later_revision_details_says_this_revision_did_not_conflict():
    details = format_later_revision_details(1234, "firefox-beta")

    assert details.startswith("Lando didn't hit a conflict on this revision"), (
        "A later revision's details should lead with what happened to it."
    )
    assert "D1234" in details and "`firefox-beta`" in details, (
        "The details should name the conflicting revision and the train."
    )


def test_format_resolution_details_without_a_comparison():
    details = format_resolution_details(1234, "firefox-beta", "", has_comparison=False)

    assert details.startswith(
        "Lando encountered a merge conflict when uplifting D1234 to `firefox-beta`"
    ), "Without a resolution diff, the details can't name the conflicted files."
    assert "there is no diff comparison" in details, (
        "The details should say why there's no comparison to review."
    )


@pytest.mark.parametrize(
    "text,max_bytes,expected",
    (
        ("short", 10, "short"),
        ("exactly10!", 10, "exactly10!"),
        ("a" * 20, 10, "a" * 7 + "…"),
        # `«` is two bytes, so a cut through it drops the whole character.
        ("aaaaaa«bbb", 10, "aaaaaa…"),
        ("words and    more", 15, "words and…"),
    ),
)
def test_truncate_to_bytes(text, max_bytes, expected):
    truncated = truncate_to_bytes(text, max_bytes)

    assert truncated == expected, f"`truncate_to_bytes` should return {expected!r}."
    assert len(truncated.encode("utf-8")) <= max_bytes, (
        "The result should fit in `max_bytes` of UTF-8."
    )


@override_settings(HACKBOT_CONSOLE_URL="https://hackbot.example")
def test_format_hackbot_run_link():
    details = format_hackbot_run_link("Lando hit a merge conflict.", "run-1")

    assert details == (
        "Lando hit a merge conflict.\n\nHackbot's full summary and log are on "
        "[[https://hackbot.example/runs/run-1 | its run]]."
    ), "The details should end with a Remarkup link to the run in the console."
