import json
from unittest import mock

import pytest

from lando.main.models import JobStatus, LandingBatch, LandingJob, Repo
from lando.main.scm import SCMType


@pytest.fixture
def landing_job(repo_mc):
    def _landing_job(status, requester_email="tuser@example.com", error: str = ""):
        job = LandingJob(
            error=error,
            status=status,
            revision_to_diff_id={},
            revision_order=[],
            requester_email=requester_email,
            target_repo=repo_mc(scm_type=SCMType.GIT),
        )
        job.save()
        return job

    return _landing_job


@pytest.mark.parametrize(
    "status,batch,end_status,response_code",
    [
        (JobStatus.CREATED, False, JobStatus.CANCELLED, 200),
        (JobStatus.CREATED, True, JobStatus.CANCELLED, 200),
        (JobStatus.SUBMITTED, False, JobStatus.CANCELLED, 200),
        (JobStatus.SUBMITTED, True, JobStatus.SUBMITTED, 400),
        (JobStatus.DEFERRED, False, JobStatus.CANCELLED, 200),
        (JobStatus.DEFERRED, True, JobStatus.DEFERRED, 400),
    ],
)
@pytest.mark.django_db
def test_cancel_landing_job_cancels_when_created_submitted_deferred(
    status, batch, end_status, response_code, authenticated_client, user, landing_job
):
    """Test happy path; cancelling a job that has not started yet."""
    job = landing_job(status, requester_email=user.email)
    if batch:
        job.batch = LandingBatch.objects.create()
        job.save()

    response = authenticated_client.put(
        f"/landing_jobs/{job.id}/",
        json.dumps({"status": JobStatus.CANCELLED.value}),
    )

    assert response.status_code == response_code
    if response.status_code == 200:
        assert response.json()["id"] == job.id
    job.refresh_from_db()
    assert job.status == end_status


@pytest.mark.django_db
def test_cancel_landing_job_fails_in_progress(
    authenticated_client, user, landing_job, mock_permissions
):
    """Test trying to cancel a job that is in progress fails."""
    job = landing_job(JobStatus.IN_PROGRESS, requester_email=user.email)
    response = authenticated_client.put(
        f"/landing_jobs/{job.id}/",
        json.dumps({"status": JobStatus.CANCELLED.value}),
        permissions=mock_permissions,
    )

    assert response.status_code == 400
    assert (
        "Landing job status (IN_PROGRESS) does not allow cancelling."
        in response.json()["errors"]
    )
    job.refresh_from_db()
    assert job.status == JobStatus.IN_PROGRESS


@pytest.mark.django_db
def test_cancel_landing_job_fails_not_owner(
    authenticated_client, landing_job, mock_permissions
):
    """Test trying to cancel a job that is created by a different user."""
    job = landing_job(JobStatus.SUBMITTED, "anotheruser@example.org")
    response = authenticated_client.put(
        f"/landing_jobs/{job.id}/",
        json.dumps({"status": JobStatus.CANCELLED.value}),
        permissions=mock_permissions,
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        f"User not authorized to update landing job {job.id}"
    )

    job.refresh_from_db()
    assert job.status == JobStatus.SUBMITTED


@pytest.mark.django_db
def test_cancel_landing_job_fails_not_found(
    authenticated_client, landing_job, mock_permissions
):
    """Test trying to cancel a job that does not exist."""
    response = authenticated_client.put(
        "/landing_jobs/1/",
        json.dumps({"status": JobStatus.CANCELLED.value}),
        permissions=mock_permissions,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == ("A landing job with ID 1 was not found.")


@pytest.mark.django_db
def test_cancel_landing_job_fails_bad_input(
    authenticated_client, user, landing_job, mock_permissions
):
    """Test trying to send an invalid status to the update endpoint."""
    job = landing_job(JobStatus.SUBMITTED, requester_email=user.email)
    response = authenticated_client.put(
        f"/landing_jobs/{job.id}/",
        json.dumps({"status": JobStatus.IN_PROGRESS.value}),
        permissions=mock_permissions,
    )

    assert response.status_code == 400
    assert (
        "The provided status IN_PROGRESS is not allowed." in response.json()["errors"]
    )
    job.refresh_from_db()
    assert job.status == JobStatus.SUBMITTED


@pytest.mark.django_db
def test_landing_job_acquire_job_job_queue_query(mocked_repo_config):
    REPO = Repo.objects.create(name="test-repo", scm_type=SCMType.GIT)
    jobs = [
        LandingJob(
            status=JobStatus.SUBMITTED,
            requester_email="test@example.com",
            target_repo=REPO,
            revision_to_diff_id={"1": 1},
            revision_order=["1"],
        ),
        LandingJob(
            status=JobStatus.SUBMITTED,
            requester_email="test@example.com",
            target_repo=REPO,
            revision_to_diff_id={"2": 2},
            revision_order=["2"],
        ),
        LandingJob(
            status=JobStatus.SUBMITTED,
            requester_email="test@example.com",
            target_repo=REPO,
            revision_to_diff_id={"3": 3},
            revision_order=["3"],
        ),
    ]
    for job in jobs:
        job.save()
    # Queue order should match the order the jobs were created in.

    for qjob, job in zip(
        LandingJob.job_queue_query(repositories=[REPO]), jobs, strict=False
    ):
        assert qjob.id == job.id

    # Update the last job to be in progress and mark the middle job to be
    # cancelled so that the queue changes.
    jobs[2].status = JobStatus.IN_PROGRESS
    jobs[1].status = JobStatus.CANCELLED

    for job in jobs:
        job.save()
    # The now IN_PROGRESS job should be first, and the cancelled job should
    # not appear in the queue.
    queue_items = LandingJob.job_queue_query(repositories=[REPO], grace_seconds=0).all()
    assert len(queue_items) == 2
    assert queue_items[0].id == jobs[2].id
    assert queue_items[1].id == jobs[0].id
    assert jobs[1] not in queue_items


@pytest.mark.parametrize(
    "job_status, error",
    [
        (JobStatus.LANDED, ""),
        (JobStatus.CANCELLED, "Problem while applying patch in revision..."),
    ],
)
@pytest.mark.django_db
def test_landing_job_hides_unlanded_secure_revision_data(
    authenticated_client,
    user,
    landing_job,
    monkeypatch,
    create_patch_revision,
    job_status,
    error,
):
    job = landing_job(
        job_status,
        requester_email=user.email,
        error=error,
    )
    revision = create_patch_revision(1)
    job.add_revisions([revision])
    job.save()

    mock_bug_search = mock.MagicMock()
    mock_status_code = mock.MagicMock()
    if job_status == JobStatus.LANDED:
        mock_bug_search.return_value = {revision.diff_id}
        mock_status_code.return_value = 200
    else:
        mock_bug_search.return_value = set()
        mock_status_code.return_value = 401
    monkeypatch.setattr(
        "lando.utils.landing_checks.get_status_code_for_bug",
        mock_status_code,
    )
    monkeypatch.setattr("lando.utils.landing_checks.search_bugs", mock_bug_search)

    response = authenticated_client.get(f"/landing_jobs/{job.id}/").json()

    if job_status == JobStatus.LANDED:
        assert response["error"] == job.error
        assert response["revisions"] == job.to_dict()["revisions"]

    else:
        # Confirm the landing job has the error and revisions in the database,
        # but the endpoint response does not include them for a secure revision.

        assert job.error == error
        assert job.revisions.count() == 1
        assert revision in job.revisions.all()

        assert "error" not in response
        assert "revisions" not in response


@pytest.mark.django_db
def test_revision_landings_view_returns_jobs_by_revision(
    client, make_landing_job, repo_mc
):
    """Test happy path; the view lists each requested revision's landing jobs."""
    target_repo = repo_mc(SCMType.GIT)
    first_job = make_landing_job(
        landing_path=[(1, 1)], target_repo=target_repo, status=JobStatus.LANDED
    )
    second_job = make_landing_job(
        landing_path=[(2, 2)], target_repo=target_repo, status=JobStatus.SUBMITTED
    )

    response = client.get("/api/revision_landings/", data={"revision_id": ["D1", "D2"]})

    assert response.status_code == 200, "The view should respond with `200`."
    assert response.json() == {
        "D1": [
            {
                "landing_job_id": first_job.id,
                "landing_job_status": JobStatus.LANDED.value,
            }
        ],
        "D2": [
            {
                "landing_job_id": second_job.id,
                "landing_job_status": JobStatus.SUBMITTED.value,
            }
        ],
    }, "The response should map each revision ID to its landing job and status."


@pytest.mark.django_db
def test_revision_landings_view_returns_empty_list_without_jobs(client):
    """A revision with no landing jobs maps to an empty list."""
    response = client.get("/api/revision_landings/", data={"revision_id": ["D1"]})

    assert response.status_code == 200, "The view should respond with `200`."
    assert response.json() == {"D1": []}, (
        "A revision without landing jobs should map to an empty list."
    )


@pytest.mark.django_db
def test_revision_landings_view_requires_revision_id(client):
    """The view rejects a request that has no `revision_id` parameter."""
    response = client.get("/api/revision_landings/")

    assert response.status_code == 400, "A missing `revision_id` should return `400`."
    assert "This field is required." in response.json()["errors"]["revision_id"][0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "revision_ids",
    [["123"], ["D"], ["D0"], ["Dabc"], ["D12x"], [""], ["D1", "abc"]],
)
def test_revision_landings_view_rejects_malformed_revision_ids(client, revision_ids):
    """The view rejects any revision ID that is not of the form `D<integer>`."""
    response = client.get("/api/revision_landings/", data={"revision_id": revision_ids})

    assert response.status_code == 400, "Malformed revision IDs should return `400`."
    assert (
        "Revision IDs must be of the form `D<integer>`"
        in response.json()["errors"]["revision_id"][0]
    )


@pytest.mark.django_db
def test__LandingBatch__unsubmit_jobs():
    """A batch with mixed statuses only reverts SUBMITTED jobs back to CREATED."""
    batch = LandingBatch.objects.create()
    job1 = LandingJob.objects.create(status=JobStatus.LANDED, batch=batch)
    job2 = LandingJob.objects.create(status=JobStatus.IN_PROGRESS, batch=batch)
    job3 = LandingJob.objects.create(status=JobStatus.SUBMITTED, batch=batch)

    result = batch.unsubmit_jobs()
    assert result == [job3.pk]

    job1.refresh_from_db()
    job2.refresh_from_db()
    job3.refresh_from_db()

    assert job1.status == JobStatus.LANDED
    assert job2.status == JobStatus.IN_PROGRESS
    assert job3.status == JobStatus.CREATED

    assert job1.batch == batch
    assert job2.batch == batch
    assert not job3.batch


@pytest.mark.parametrize(
    "job_status",
    (
        JobStatus.CREATED,
        JobStatus.SUBMITTED,
        JobStatus.IN_PROGRESS,
        JobStatus.DEFERRED,
        JobStatus.FAILED,
        JobStatus.LANDED,
        JobStatus.CANCELLED,
        JobStatus.ABORTED,
        JobStatus.WAITING,
    ),
)
@pytest.mark.django_db
def test__LandingBatch__unsubmit_jobs_all_same(job_status):
    """For any job status except "SUBMITTED", jobs should remain the same.

    SUBMITTED jobs get reverted back to CREATED, and their batch ID gets reset.
    """
    batch = LandingBatch.objects.create()
    jobs = []
    for _i in range(3):
        jobs.append(LandingJob.objects.create(status=job_status, batch=batch))

    batch.unsubmit_jobs()

    for job in jobs:
        job.refresh_from_db()

    if job_status != JobStatus.SUBMITTED:
        for job in jobs:
            assert job.status == job_status
            assert job.batch == batch
    else:
        for job in jobs:
            assert job.status == JobStatus.CREATED
            assert not job.batch
