import json
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from google.api_core.exceptions import NotFound

from lando.headless_api.models.automation_job import AutomationAction, AutomationJob
from lando.main.models.commit_map import CommitMap
from lando.main.models.landing_job import AutoformatChange, LandingJob
from lando.main.models.revision import Revision, RevisionLandingJob
from lando.main.models.uplift import (
    HackbotResolution,
    RevisionUpliftJob,
    UpliftAssessment,
    UpliftJob,
    UpliftRevision,
    UpliftSubmission,
    UpliftTargetSelectionMethod,
)
from lando.treestatus.models import Log, Tree, TreeCategory, TreeStatus
from lando.utils.management.commands.etl import (
    AutoformatChangeTransformer,
    AutomationActionTransformer,
    AutomationJobTransformer,
    BigQueryLoader,
    Command,
    CommitMapTransformer,
    HackbotResolutionTransformer,
    JsonLinesLoader,
    LandingJobTransformer,
    LogTransformer,
    RepoTransformer,
    RevisionLandingJobTransformer,
    RevisionTransformer,
    RevisionUpliftJobTransformer,
    TreeTransformer,
    UpliftAssessmentTransformer,
    UpliftJobTransformer,
    UpliftRevisionTransformer,
    UpliftSubmissionTransformer,
    datetime_to_timestamp,
    extract,
    incoming_table_id,
    parse_since_timestamp,
    sql_table_id,
)


@pytest.mark.parametrize(
    "dt,expected,msg",
    [
        (None, None, "Should return `None` for `None` input."),
        (
            datetime(2024, 1, 15, 12, 30, 45, tzinfo=timezone.utc),
            1705321845,
            "Should convert `datetime` to Unix timestamp.",
        ),
        (
            datetime(2024, 1, 15, 12, 30, 45, 123456, tzinfo=timezone.utc),
            1705321845,
            "Should truncate microseconds.",
        ),
    ],
)
def test_datetime_to_timestamp(dt, expected, msg):
    result = datetime_to_timestamp(dt)
    assert result == expected, msg


def test_sql_table_id_formats_table_reference():
    table = MagicMock()
    table.project = "my-project"
    table.dataset_id = "my_dataset"
    table.table_id = "my_table"

    result = sql_table_id(table)

    assert result == "my-project.my_dataset.my_table", (
        "`sql_table_id` should output in expected format."
    )


def test_incoming_table_id_appends_incoming_suffix():
    result = incoming_table_id("project.dataset.table")
    assert result == "project.dataset.table_incoming", (
        "Should append `_incoming` suffix to table ID."
    )


@pytest.mark.django_db
def test_transform_repo(make_repo):
    repo = make_repo(1)

    transformer = RepoTransformer()
    result = transformer.transform(repo)

    assert result["id"] == repo.id, "`id` should exist and match expected value."
    assert result["name"] == "repo-1", "`name` should exist and match expected value."
    assert result["short_name"] == repo.short_name, (
        "`short_name` should exist and match expected value."
    )
    assert result["url"] == repo.url, "`url` should exist and match expected value."
    assert result["scm_type"] == "git", (
        "`scm_type` should exist and match expected value."
    )
    assert result["is_phabricator_repo"] is True, (
        "`is_phabricator_repo` should exist and match expected value."
    )
    assert result["is_try"] is False, "`is_try` should exist and match expected value."
    assert result["automation_enabled"] is False, (
        "`automation_enabled` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_commit_map():
    commit_map = CommitMap.objects.create(
        git_hash="a" * 40,
        hg_hash="b" * 40,
        git_repo_name="firefox",
    )

    transformer = CommitMapTransformer()
    result = transformer.transform(commit_map)

    assert result["id"] == commit_map.id, "`id` should exist and match expected value."
    assert result["git_hash"] == "a" * 40, (
        "`git_hash` should exist and match expected value."
    )
    assert result["hg_hash"] == "b" * 40, (
        "`hg_hash` should exist and match expected value."
    )
    assert result["git_repo_name"] == "firefox", (
        "`git_repo_name` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_uplift_assessment():
    user = User.objects.create_user(username="testuser", email="test@example.com")
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="high",
        covered_by_testing="yes",
        fix_verified_in_nightly="no",
        needs_manual_qe_testing="yes",
        qe_testing_reproduction_steps="Step 1, Step 2",
        risk_associated_with_patch="low",
        risk_level_explanation="Simple change",
        string_changes="none",
        is_android_affected="yes",
    )

    transformer = UpliftAssessmentTransformer()
    result = transformer.transform(assessment)

    assert result["id"] == assessment.id, "`id` should exist and match expected value."
    assert result["user_id"] == user.id, (
        "`user_id` should exist and match expected value."
    )
    assert result["user_impact"] == "high", (
        "`user_impact` should exist and match expected value."
    )
    assert result["covered_by_testing"] == "yes", (
        "`covered_by_testing` should exist and match expected value."
    )
    assert result["fix_verified_in_nightly"] == "no", (
        "`fix_verified_in_nightly` should exist and match expected value."
    )
    assert result["needs_manual_qe_testing"] == "yes", (
        "`needs_manual_qe_testing` should exist and match expected value."
    )
    assert result["qe_testing_reproduction_steps"] == "Step 1, Step 2", (
        "`qe_testing_reproduction_steps` should exist and match expected value."
    )
    assert result["risk_associated_with_patch"] == "low", (
        "`risk_associated_with_patch` should exist and match expected value."
    )
    assert result["risk_level_explanation"] == "Simple change", (
        "`risk_level_explanation` should exist and match expected value."
    )
    assert result["string_changes"] == "none", (
        "`string_changes` should exist and match expected value."
    )
    assert result["is_android_affected"] == "yes", (
        "`is_android_affected` should exist and match expected value."
    )
    assert result["user_email"] == "test@example.com", (
        "`user_email` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_uplift_revision():
    user = User.objects.create_user(username="testuser", email="test@example.com")
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="medium",
        risk_level_explanation="low risk",
        string_changes="none",
    )
    revision = UpliftRevision.objects.create(
        assessment=assessment,
        revision_id=12345,
    )

    transformer = UpliftRevisionTransformer()
    result = transformer.transform(revision)

    assert result["id"] == revision.id, "`id` should exist and match expected value."
    assert result["assessment_id"] == assessment.id, (
        "`assessment_id` should exist and match expected value."
    )
    assert result["revision_id"] == 12345, (
        "`revision_id` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_uplift_submission():
    user = User.objects.create_user(username="testuser", email="test@example.com")
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="medium",
        risk_level_explanation="low risk",
        string_changes="none",
    )
    submission = UpliftSubmission.objects.create(
        requested_by=user,
        assessment=assessment,
        requested_revision_ids=[100, 101, 102],
        target_selection_method=UpliftTargetSelectionMethod.WIDGET_VERSION,
        resolve_conflicts_with_ai=True,
    )

    transformer = UpliftSubmissionTransformer()
    result = transformer.transform(submission)

    assert result["id"] == submission.id, "`id` should exist and match expected value."
    assert result["requested_by_id"] == user.id, (
        "`requested_by_id` should exist and match expected value."
    )
    assert result["requested_revision_ids"] == [
        100,
        101,
        102,
    ], "`requested_revision_ids` should exist and match expected value."
    assert result["assessment_id"] == assessment.id, (
        "`assessment_id` should exist and match expected value."
    )
    assert result["requested_by_email"] == "test@example.com", (
        "`requested_by_email` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )
    assert result["target_selection_method"] == "widget_version", (
        "`target_selection_method` should exist and match expected value."
    )
    assert result["resolve_conflicts_with_ai"] is True, (
        "`resolve_conflicts_with_ai` should exist and match expected value."
    )


@pytest.mark.django_db
def test_transform_uplift_job(make_repo):
    user = User.objects.create_user(username="testuser", email="test@example.com")
    repo = make_repo(1)
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="medium",
        risk_level_explanation="low risk",
        string_changes="none",
    )
    submission = UpliftSubmission.objects.create(
        requested_by=user,
        assessment=assessment,
        requested_revision_ids=[100, 101],
    )
    job = UpliftJob.objects.create(
        status="LANDED",
        landed_commit_id="abc123",
        requester_email="user@example.com",
        attempts=2,
        priority=1,
        duration_seconds=120,
        target_repo=repo,
        created_revision_ids=[200, 201],
        submission=submission,
    )

    transformer = UpliftJobTransformer()
    result = transformer.transform(job)

    assert result["id"] == job.id, "`id` should exist and match expected value."
    assert result["status"] == "LANDED", (
        "`status` should exist and match expected value."
    )
    assert result["error"] == "", "`error` should exist and match expected value."
    assert result["error_breakdown"] == "{}", (
        "`error_breakdown` should exist and match expected value."
    )
    assert result["landed_commit_id"] == "abc123", (
        "`landed_commit_id` should exist and match expected value."
    )
    assert result["requester_email"] == "user@example.com", (
        "`requester_email` should exist and match expected value."
    )
    assert result["attempts"] == 2, "`attempts` should exist and match expected value."
    assert result["priority"] == 1, "`priority` should exist and match expected value."
    assert result["duration_seconds"] == 120, (
        "`duration_seconds` should exist and match expected value."
    )
    assert result["target_repo_id"] == repo.id, (
        "`target_repo_id` should exist and match expected value."
    )
    assert result["created_revision_ids"] == [
        200,
        201,
    ], "`created_revision_ids` should exist and match expected value."
    assert result["submission_id"] == submission.id, (
        "`submission_id` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_revision_uplift_job(make_repo):
    user = User.objects.create_user(username="testuser", email="test@example.com")
    repo = make_repo(1)
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="medium",
        risk_level_explanation="low risk",
        string_changes="none",
    )
    submission = UpliftSubmission.objects.create(
        requested_by=user,
        assessment=assessment,
        requested_revision_ids=[100],
    )
    job = UpliftJob.objects.create(
        status="SUBMITTED",
        requester_email="user@example.com",
        target_repo=repo,
        submission=submission,
    )
    revision_uplift_job = RevisionUpliftJob.objects.create(
        uplift_job=job,
        revision=None,
        index=0,
    )

    transformer = RevisionUpliftJobTransformer()
    result = transformer.transform(revision_uplift_job)

    assert result["id"] == revision_uplift_job.id, (
        "`id` should exist and match expected value."
    )
    assert result["uplift_job_id"] == job.id, (
        "`uplift_job_id` should exist and match expected value."
    )
    assert result["revision_id"] is None, "`revision_id` should exist and be `None`."
    assert result["index"] == 0, "`index` should exist and match expected value."
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.fixture
def make_hackbot_resolution(make_repo):
    """Return a factory creating a `HackbotResolution` on a new uplift job."""

    def factory(**kwargs) -> HackbotResolution:
        user = User.objects.create_user(username="testuser", email="test@example.com")
        assessment = UpliftAssessment.objects.create(
            user=user,
            user_impact="medium",
            risk_level_explanation="low risk",
            string_changes="none",
        )
        submission = UpliftSubmission.objects.create(
            requested_by=user,
            assessment=assessment,
            requested_revision_ids=[100],
            resolve_conflicts_with_ai=True,
        )
        job = UpliftJob.objects.create(
            status="WAITING",
            requester_email="user@example.com",
            target_repo=make_repo(1),
            submission=submission,
        )
        conflict_revision = Revision.objects.create(revision_id=100, diff_id=1)
        return HackbotResolution.objects.create(
            job=job,
            conflict_revision=conflict_revision,
            base_commit="a" * 40,
            conflict_diff="conflict diff",
            run_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
            **kwargs,
        )

    return factory


def extract_hackbot_resolution(resolution: HackbotResolution) -> HackbotResolution:
    """Re-fetch `resolution` the way the ETL extracts it."""
    transformer = HackbotResolutionTransformer()
    queryset = HackbotResolution.objects.annotate(**transformer.annotations)
    return queryset.defer(*transformer.defer).get(pk=resolution.pk)


@pytest.mark.django_db
def test_transform_hackbot_resolution(make_hackbot_resolution):
    findings = {
        "resolved": True,
        "confidence": "high",
        "summary": "Kept both changes.",
        "unresolved": [],
        "verification_failures": [],
    }
    resolution = make_hackbot_resolution(
        findings=findings,
        patch="From abc123 Mon Sep 17 00:00:00 2001",
        resolution_diff="resolution diff",
        uplift_revision_ids=[300, 301],
    )

    result = HackbotResolutionTransformer().transform(
        extract_hackbot_resolution(resolution)
    )

    assert result["id"] == resolution.id, "`id` should exist and match expected value."
    assert result["uplift_job_id"] == resolution.job_id, (
        "`uplift_job_id` should be the renamed `job_id` FK."
    )
    assert "job_id" not in result, "`job_id` should be renamed to `uplift_job_id`."
    assert result["conflict_revision_id"] == resolution.conflict_revision_id, (
        "`conflict_revision_id` should exist and match expected value."
    )
    assert result["base_commit"] == "a" * 40, (
        "`base_commit` should exist and match expected value."
    )
    assert result["run_id"] == "12345678-1234-5678-1234-567812345678", (
        "`run_id` should be the run UUID as a string."
    )
    assert result["resolved"] is True, "`resolved` should come from `findings`."
    assert result["confidence"] == "high", "`confidence` should come from `findings`."
    assert result["unresolved_count"] == 0, (
        "`unresolved_count` should count `findings.unresolved`."
    )
    assert result["verification_failure_count"] == 0, (
        "`verification_failure_count` should count `findings.verification_failures`."
    )
    assert result["has_patch"] is True, (
        "`has_patch` should be `True` when Hackbot's patch was downloaded."
    )
    assert result["uplift_revision_ids"] == [300, 301], (
        "`uplift_revision_ids` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )
    for text_field in ("patch", "conflict_diff", "resolution_diff"):
        assert text_field not in result, f"`{text_field}` should not be exported."


@pytest.mark.django_db
def test_transform_hackbot_resolution_unresolved(make_hackbot_resolution):
    resolution = make_hackbot_resolution(
        findings={
            "resolved": False,
            "confidence": "low",
            "unresolved": ["dom/base/Document.cpp"],
            "verification_failures": ["build failed"],
        },
    )

    result = HackbotResolutionTransformer().transform(
        extract_hackbot_resolution(resolution)
    )

    assert result["resolved"] is False, "`resolved` should come from `findings`."
    assert result["unresolved_count"] == 1, (
        "`unresolved_count` should count `findings.unresolved`."
    )
    assert result["verification_failure_count"] == 1, (
        "`verification_failure_count` should count `findings.verification_failures`."
    )
    for free_text_field in (
        "findings",
        "summary",
        "unresolved",
        "verification_failures",
    ):
        assert free_text_field not in result, (
            f"Hackbot's free text `{free_text_field}` should not be exported."
        )
    assert result["has_patch"] is False, (
        "`has_patch` should be `False` when no patch was downloaded."
    )


@pytest.mark.django_db
def test_transform_hackbot_resolution_still_running(make_hackbot_resolution):
    resolution = make_hackbot_resolution()

    result = HackbotResolutionTransformer().transform(
        extract_hackbot_resolution(resolution)
    )

    assert result["unresolved_count"] == 0, (
        "`unresolved_count` should be 0 while the run is going."
    )
    assert result["resolved"] is False, (
        "`resolved` should be `False` while the run is going."
    )
    assert result["confidence"] is None, (
        "`confidence` should be `None` while the run is going."
    )
    assert result["uplift_revision_ids"] == [], (
        "`uplift_revision_ids` should be empty before revisions are created."
    )


@pytest.mark.django_db
def test_transform_landing_job(make_repo):
    repo = make_repo(1)
    job = LandingJob.objects.create(
        status="LANDED",
        landed_commit_id="def456",
        requester_email="lander@example.com",
        attempts=1,
        priority=5,
        duration_seconds=60,
        target_repo=repo,
        is_pull_request_job=True,
        target_commit_hash="aabbcc",
        landing_strategy="THREE_WAY",
        error_breakdown={"failed_paths": ["/some/path"]},
    )

    transformer = LandingJobTransformer()
    result = transformer.transform(job)

    assert result["id"] == job.id, "`id` should exist and match expected value."
    assert result["status"] == "LANDED", (
        "`status` should exist and match expected value."
    )
    assert result["error"] == "", "`error` should exist and match expected value."
    assert result["error_breakdown"] == json.dumps({"failed_paths": ["/some/path"]}), (
        "`error_breakdown` should be a JSON string."
    )
    assert result["landed_commit_id"] == "def456", (
        "`landed_commit_id` should exist and match expected value."
    )
    assert result["requester_email"] == "lander@example.com", (
        "`requester_email` should exist and match expected value."
    )
    assert result["attempts"] == 1, "`attempts` should exist and match expected value."
    assert result["priority"] == 5, "`priority` should exist and match expected value."
    assert result["duration_seconds"] == 60, (
        "`duration_seconds` should exist and match expected value."
    )
    assert result["target_repo_id"] == repo.id, (
        "`target_repo_id` should exist and match expected value."
    )
    assert result["is_pull_request_job"] is True, (
        "`is_pull_request_job` should exist and match expected value."
    )
    assert result["target_commit_hash"] == "aabbcc", (
        "`target_commit_hash` should exist and match expected value."
    )
    assert result["landing_strategy"] == "THREE_WAY", (
        "`landing_strategy` should exist and match expected value."
    )
    assert result["handover_repo_id"] is None, (
        "`handover_repo_id` should exist and be `None`."
    )
    assert result["is_handed_over"] is None, (
        "`is_handed_over` should exist and be `None`."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_revision_landing_job(make_repo):
    repo = make_repo(1)
    revision = Revision.objects.create(
        revision_id=100,
        diff_id=200,
    )
    landing_job = LandingJob.objects.create(
        status="LANDED",
        requester_email="lander@example.com",
        target_repo=repo,
    )
    revision_landing_job = RevisionLandingJob.objects.create(
        landing_job=landing_job,
        revision=revision,
        index=0,
        diff_id=200,
        commit_id="abc123",
    )

    transformer = RevisionLandingJobTransformer()
    result = transformer.transform(revision_landing_job)

    assert result["id"] == revision_landing_job.id, (
        "`id` should exist and match expected value."
    )
    assert result["landing_job_id"] == landing_job.id, (
        "`landing_job_id` should exist and match expected value."
    )
    assert result["revision_id"] == revision.id, (
        "`revision_id` should exist and match expected value."
    )
    assert result["index"] == 0, "`index` should exist and match expected value."
    assert result["diff_id"] == 200, "`diff_id` should exist and match expected value."
    assert result["commit_id"] == "abc123", (
        "`commit_id` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_autoformat_change(make_repo):
    repo = make_repo(1)
    landing_job = LandingJob.objects.create(
        status="LANDED",
        requester_email="lander@example.com",
        target_repo=repo,
    )
    autoformat_change = AutoformatChange.objects.create(
        landing_job=landing_job,
        commit_sha="abc123",
        changed_files=["foo.py", "bar.py"],
        diff="--- a/foo.py\n+++ b/foo.py\n",
    )

    transformer = AutoformatChangeTransformer()
    result = transformer.transform(autoformat_change)

    assert result["id"] == autoformat_change.id, (
        "`id` should exist and match expected value."
    )
    assert result["landing_job_id"] == landing_job.id, (
        "`landing_job_id` should exist and match expected value."
    )
    assert result["commit_sha"] == "abc123", (
        "`commit_sha` should exist and match expected value."
    )
    assert result["changed_files"] == ["foo.py", "bar.py"], (
        "`changed_files` should be passed through as a list for the REPEATED field."
    )
    assert result["diff"] == "--- a/foo.py\n+++ b/foo.py\n", (
        "`diff` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_revision():
    revision = Revision.objects.create(
        revision_id=42,
        diff_id=99,
        pull_number=7,
        commit_id="deadbeef",
        patch_data={
            "author_name": "Test Author",
            "author_email": "author@example.com",
            "commit_message": "Fix the bug",
            "timestamp": "1700000000",
        },
    )

    transformer = RevisionTransformer()
    result = transformer.transform(revision)

    assert result["id"] == revision.id, "`id` should exist and match expected value."
    assert result["revision_id"] == 42, (
        "`revision_id` should exist and match expected value."
    )
    assert result["diff_id"] == 99, "`diff_id` should exist and match expected value."
    assert result["pull_number"] == 7, (
        "`pull_number` should exist and match expected value."
    )
    assert result["commit_id"] == "deadbeef", (
        "`commit_id` should exist and match expected value."
    )
    assert result["author_name"] == "Test Author", (
        "`author_name` should be derived from `patch_data`."
    )
    assert result["author_email"] == "author@example.com", (
        "`author_email` should be derived from `patch_data`."
    )
    assert result["commit_message"] == "Fix the bug", (
        "`commit_message` should be derived from `patch_data`."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_revision_with_empty_patch_data():
    revision = Revision.objects.create(
        revision_id=43,
        diff_id=100,
    )

    transformer = RevisionTransformer()
    result = transformer.transform(revision)

    assert result["author_name"] is None, (
        "`author_name` should be `None` when `patch_data` is empty."
    )
    assert result["author_email"] is None, (
        "`author_email` should be `None` when `patch_data` is empty."
    )
    assert result["commit_message"] is None, (
        "`commit_message` should be `None` when `patch_data` is empty."
    )


@pytest.mark.django_db
def test_transform_automation_job(make_repo):
    repo = make_repo(1)
    job = AutomationJob.objects.create(
        status="LANDED",
        landed_commit_id="aaa111",
        requester_email="automator@example.com",
        attempts=3,
        priority=10,
        duration_seconds=45,
        target_repo=repo,
        relbranch_name="FIREFOX_RELEASE_130",
        relbranch_commit_sha="bbb222",
    )

    transformer = AutomationJobTransformer()
    result = transformer.transform(job)

    assert result["id"] == job.id, "`id` should exist and match expected value."
    assert result["status"] == "LANDED", (
        "`status` should exist and match expected value."
    )
    assert result["error"] == "", "`error` should exist and match expected value."
    assert result["landed_commit_id"] == "aaa111", (
        "`landed_commit_id` should exist and match expected value."
    )
    assert result["requester_email"] == "automator@example.com", (
        "`requester_email` should exist and match expected value."
    )
    assert result["attempts"] == 3, "`attempts` should exist and match expected value."
    assert result["priority"] == 10, "`priority` should exist and match expected value."
    assert result["duration_seconds"] == 45, (
        "`duration_seconds` should exist and match expected value."
    )
    assert result["target_repo_id"] == repo.id, (
        "`target_repo_id` should exist and match expected value."
    )
    assert result["relbranch_name"] == "FIREFOX_RELEASE_130", (
        "`relbranch_name` should exist and match expected value."
    )
    assert result["relbranch_commit_sha"] == "bbb222", (
        "`relbranch_commit_sha` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_automation_action(make_repo):
    repo = make_repo(1)
    job = AutomationJob.objects.create(
        status="SUBMITTED",
        requester_email="automator@example.com",
        target_repo=repo,
    )
    action = AutomationAction.objects.create(
        job_id=job,
        action_type="add-commit",
        data={"diff": "some-diff-content", "message": "Bump version"},
        order=0,
    )

    transformer = AutomationActionTransformer()
    result = transformer.transform(action)

    assert result["id"] == action.id, "`id` should exist and match expected value."
    assert result["automation_job_id"] == job.id, (
        "`automation_job_id` should exist and match expected value."
    )
    assert "job_id_id" not in result, (
        "`job_id_id` should be renamed to `automation_job_id`."
    )
    assert result["action_type"] == "add-commit", (
        "`action_type` should exist and match expected value."
    )
    assert result["order"] == 0, "`order` should exist and match expected value."
    assert result["data"] == json.dumps(
        {"diff": "some-diff-content", "message": "Bump version"}
    ), "`data` should be a JSON string."
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_tree():
    tree = Tree.objects.create(
        tree="autoland",
        status=TreeStatus.CLOSED,
        reason="Bustage",
        message_of_the_day="Please be patient",
        category=TreeCategory.DEVELOPMENT,
    )

    transformer = TreeTransformer()
    result = transformer.transform(tree)

    assert result["id"] == tree.id, "`id` should exist and match expected value."
    assert result["tree"] == "autoland", "`tree` should exist and match expected value."
    assert result["status"] == TreeStatus.CLOSED, (
        "`status` should exist and match expected value."
    )
    assert result["reason"] == "Bustage", (
        "`reason` should exist and match expected value."
    )
    assert result["message_of_the_day"] == "Please be patient", (
        "`message_of_the_day` should exist and match expected value."
    )
    assert result["category"] == TreeCategory.DEVELOPMENT, (
        "`category` should exist and match expected value."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


@pytest.mark.django_db
def test_transform_log(new_treestatus_tree):
    tree = new_treestatus_tree(tree="autoland")
    log = Log.objects.create(
        tree=tree,
        changed_by="sheriff@example.com",
        status=TreeStatus.CLOSED,
        reason="Bustage",
        tags=["checkin_compilation"],
    )

    transformer = LogTransformer()
    result = transformer.transform(log)

    assert result["id"] == log.id, "`id` should exist and match expected value."
    assert result["tree"] == "autoland", (
        "`tree` should be the tree name, since the foreign key points at `Tree.tree`."
    )
    assert "tree_id" not in result, "`tree_id` should be renamed to `tree`."
    assert result["changed_by"] == "sheriff@example.com", (
        "`changed_by` should exist and match expected value."
    )
    assert result["status"] == TreeStatus.CLOSED, (
        "`status` should exist and match expected value."
    )
    assert result["reason"] == "Bustage", (
        "`reason` should exist and match expected value."
    )
    assert result["tags"] == ["checkin_compilation"], (
        "`tags` should be passed through as a list for the REPEATED field."
    )
    assert result["created_at"] is not None, (
        "`created_at` should exist and not be `None`."
    )
    assert result["updated_at"] is not None, (
        "`updated_at` should exist and not be `None`."
    )


def test_get_cutoff_timestamp_full_extract_returns_datetime_min():
    command = Command()

    result = command.get_cutoff_timestamp(full_extract=True, since=None)

    assert result == datetime.min.replace(tzinfo=timezone.utc), (
        "Should return `datetime.min` (UTC) for full extraction."
    )


@pytest.mark.parametrize(
    "since_arg,expected,msg",
    [
        (
            "2024-01-15T12:30:45+00:00",
            datetime(2024, 1, 15, 12, 30, 45, tzinfo=timezone.utc),
            "Should parse ISO timestamp with timezone.",
        ),
        (
            "2024-01-15T12:30:45",
            datetime(2024, 1, 15, 12, 30, 45, tzinfo=timezone.utc),
            "Should add UTC timezone to naive `datetime`.",
        ),
    ],
)
def test_parse_since_timestamp(since_arg, expected, msg):
    result = parse_since_timestamp(since_arg)

    assert result == expected, msg


def test_get_cutoff_timestamp_returns_since_when_provided():
    command = Command()
    since = datetime(2024, 1, 15, 12, 30, 45, tzinfo=timezone.utc)

    result = command.get_cutoff_timestamp(full_extract=False, since=since)

    assert result == since, "Should return the provided `since` `datetime`."


@pytest.mark.parametrize(
    "bq_return,expected,msg",
    [
        (
            datetime(2024, 1, 10, 8, 0, 0, tzinfo=timezone.utc),
            datetime(2024, 1, 10, 8, 0, 0, tzinfo=timezone.utc),
            "Should return timestamp from BigQuery.",
        ),
        (
            datetime.min.replace(tzinfo=timezone.utc),
            datetime.min.replace(tzinfo=timezone.utc),
            "Should return `datetime.min` (UTC) when BigQuery has no previous data.",
        ),
    ],
)
@patch("lando.utils.management.commands.etl.get_last_run_timestamp")
@patch("lando.utils.management.commands.etl.bigquery.Client")
def test_get_cutoff_timestamp_falls_back_to_bigquery(
    mock_bq_client, mock_get_last_run, bq_return, expected, msg
):
    command = Command()
    mock_get_last_run.return_value = bq_return

    result = command.get_cutoff_timestamp(full_extract=False, since=None)

    assert result == expected, msg


@patch("lando.utils.management.commands.etl.bigquery.Client")
def test_get_cutoff_timestamp_falls_back_to_beginning_on_bq_error(mock_bq_client):
    mock_bq_client.side_effect = Exception("Could not connect.")
    command = Command()

    result = command.get_cutoff_timestamp(full_extract=False, since=None)

    assert result == datetime.min.replace(tzinfo=timezone.utc), (
        "Should fall back to `datetime.min` (UTC) when BigQuery is unavailable."
    )


def test_json_lines_loader_raises_if_output_file_exists():
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "export.jsonl"
        output_path.touch()

        with pytest.raises(CommandError, match="Output file already exists"):
            JsonLinesLoader(output_path)


@pytest.mark.django_db
@patch("lando.utils.management.commands.etl.bigquery.Client")
def test_etl_output_file_writes_json_lines(mock_bq_client):
    # Create test data.
    user = User.objects.create_user(username="testuser", email="test@example.com")
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="high",
        covered_by_testing="yes",
        fix_verified_in_nightly="no",
        needs_manual_qe_testing="yes",
        qe_testing_reproduction_steps="Step 1, Step 2",
        risk_associated_with_patch="low",
        risk_level_explanation="Low risk.",
        string_changes="none",
        is_android_affected="yes",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "export.jsonl"

        call_command(
            "etl",
            "--output-file",
            str(output_path),
            "--full",
        )

        # Verify the file was created.
        assert output_path.exists(), "Should create output file."

        # Parse JSON Lines format.
        with open(output_path) as f:
            lines = [json.loads(line) for line in f if line.strip()]

        # Find the UpliftAssessment record.
        assessment_records = [
            record for record in lines if record.get("_model") == "UpliftAssessment"
        ]
        assert len(assessment_records) == 1, (
            "Should have one `UpliftAssessment` record."
        )

        # Verify the transformed data matches.
        record = assessment_records[0]
        assert record["_model"] == "UpliftAssessment", (
            "`_model` should exist and match expected value."
        )
        assert record["id"] == assessment.id, (
            "`id` should exist and match expected value."
        )
        assert record["user_id"] == user.id, (
            "`user_id` should exist and match expected value."
        )
        assert record["user_impact"] == "high", (
            "`user_impact` should exist and match expected value."
        )
        assert record["covered_by_testing"] == "yes", (
            "`covered_by_testing` should exist and match expected value."
        )
        assert record["risk_associated_with_patch"] == "low", (
            "`risk_associated_with_patch` should exist and match expected value."
        )
        assert record["user_email"] == "test@example.com", (
            "`user_email` should exist and match expected value."
        )
        assert record["created_at"] is not None, (
            "`created_at` should exist and not be `None`."
        )
        assert record["updated_at"] is not None, (
            "`updated_at` should exist and not be `None`."
        )

    # Should not call BigQuery client methods.
    mock_bq_client.return_value.get_table.assert_not_called()
    mock_bq_client.return_value.insert_rows_json.assert_not_called()


@pytest.mark.django_db
@patch("lando.utils.management.commands.etl.bigquery.Client")
def test_etl_output_file_writes_hackbot_resolutions(
    mock_bq_client, make_hackbot_resolution
):
    resolution = make_hackbot_resolution(patch="From abc123 Mon Sep 17 00:00:00 2001")

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "export.jsonl"
        call_command("etl", "--output-file", str(output_path), "--full")

        with output_path.open() as output_file:
            lines = [json.loads(line) for line in output_file if line.strip()]

    records = [
        record for record in lines if record.get("_model") == "HackbotResolution"
    ]
    assert [record["id"] for record in records] == [resolution.id], (
        "The ETL should export the `HackbotResolution`."
    )
    assert records[0]["has_patch"] is True, (
        "The ETL should annotate `has_patch` on the extracted queryset."
    )


@pytest.mark.django_db
def test_extract_filters_out_records_before_cutoff():
    """Records created/updated before the cutoff should not be returned."""
    user = User.objects.create_user(username="testuser", email="test@example.com")

    old_assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="low",
        risk_level_explanation="Minimal risk.",
        string_changes="none",
    )
    new_assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="high",
        risk_level_explanation="High risk.",
        string_changes="some",
    )

    # Backdate the old record so it falls before the cutoff.
    old_timestamp = datetime(2020, 1, 1, tzinfo=timezone.utc)
    UpliftAssessment.objects.filter(id=old_assessment.id).update(
        created_at=old_timestamp,
        updated_at=old_timestamp,
    )

    cutoff = datetime(2024, 1, 1, tzinfo=timezone.utc)
    results = extract(UpliftAssessment, since=cutoff)

    result_ids = list(results.values_list("id", flat=True))
    assert new_assessment.id in result_ids, (
        "Records after the cutoff should be included."
    )
    assert old_assessment.id not in result_ids, (
        "Records before the cutoff should be excluded."
    )


def test_wait_for_incoming_tables_succeeds_immediately():
    """Should return immediately when all tables are visible."""
    mock_client = MagicMock()
    loader = BigQueryLoader(mock_client)

    incoming_table = MagicMock()
    incoming_table.project = "proj"
    incoming_table.dataset_id = "ds"
    incoming_table.table_id = "tbl_incoming"
    loader.incoming_tables["key"] = incoming_table

    loader.wait_for_incoming_tables(retry_base_delay_s=0)

    assert mock_client.get_table.call_count == 1, (
        "Should call `get_table` once per incoming table."
    )


def test_wait_for_incoming_tables_retries_on_not_found():
    """Should retry when `get_table` raises `NotFound`, then succeed."""
    mock_client = MagicMock()
    mock_client.get_table.side_effect = [
        NotFound("Table not found."),
        MagicMock(),
    ]
    loader = BigQueryLoader(mock_client)

    incoming_table = MagicMock()
    incoming_table.project = "proj"
    incoming_table.dataset_id = "ds"
    incoming_table.table_id = "tbl_incoming"
    loader.incoming_tables["key"] = incoming_table

    loader.wait_for_incoming_tables(retry_base_delay_s=0)

    assert mock_client.get_table.call_count == 2, (
        "Should have retried after `NotFound`."
    )


def test_wait_for_incoming_tables_raises_after_max_retries():
    """Should raise `CommandError` when tables never become visible."""
    mock_client = MagicMock()
    mock_client.get_table.side_effect = NotFound("Table not found.")
    loader = BigQueryLoader(mock_client)

    incoming_table = MagicMock()
    incoming_table.project = "proj"
    incoming_table.dataset_id = "ds"
    incoming_table.table_id = "tbl_incoming"
    loader.incoming_tables["key"] = incoming_table

    with pytest.raises(CommandError, match="Incoming tables not visible"):
        loader.wait_for_incoming_tables(max_retries=2, retry_base_delay_s=0)
