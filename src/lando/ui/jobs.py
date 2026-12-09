import logging
from abc import ABC

from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator

from lando.headless_api.models.automation_job import AutomationJob
from lando.main.auth import require_phabricator_api_key, user_can_view_repo
from lando.main.models import JobStatus, LandingJob, Worker, WorkerType
from lando.main.models.jobs import BaseJob
from lando.main.models.uplift import UpliftJob
from lando.treestatus.utils import get_tree_by_name
from lando.ui.views import LandoView
from lando.utils.github import GitHubAPIClient
from lando.utils.phabricator import PhabricatorClient, can_view_revisions

logger = logging.getLogger(__name__)  # noqa: F821


class BaseJobView(LandoView, ABC):
    # Type of Job that this view can show.
    job_type: type[BaseJob]

    # Type of the Worker implementation (for accurate queue display).
    worker_type: WorkerType

    @method_decorator(require_phabricator_api_key(optional=True, provide_client=True))
    def get(
        self, phab: PhabricatorClient, request: WSGIRequest, job_id: int
    ) -> TemplateResponse:
        job = get_object_or_404(self.job_type, id=job_id)

        context = {"job": job, "show_details": self.can_view_job_details(phab, job)}
        if job.status not in JobStatus.final():
            context["queue"] = self.get_queue(job)

        return TemplateResponse(
            request=request,
            template="jobs/job.html",
            context=context,
        )

    def can_view_job_details(self, phab: PhabricatorClient, job: BaseJob) -> bool:
        """Return `True` if the user can view the job's details."""
        return can_view_revisions(phab, job.phabricator_revision_ids())

    def get_queue(self, job: BaseJob) -> list[BaseJob]:
        """Return the jobs ahead of `job` in its worker's queue."""
        try:
            worker = Worker.objects.get(
                applicable_repos=job.target_repo,
                type=self.worker_type,
            )
        except Worker.DoesNotExist:
            return []

        queue_query = self.job_type.job_queue_query(
            repositories=worker.applicable_repos.all(),
            # We set the grace_seconds to 0, so all current jobs are shown, including
            # those in the grace period, so they don't appear unannounced later.
            grace_seconds=0,
        )
        queue = list(queue_query.all())
        # Only include jobs before the current job in the queue.
        # I'd rather do this DB-side, but I couldn't work out how.
        if job in queue:
            queue = queue[: queue.index(job)]
        return queue


class LandingJobView(BaseJobView):
    job_type = LandingJob
    worker_type = WorkerType.LANDING

    @method_decorator(require_phabricator_api_key(optional=True, provide_client=True))
    def get(
        self,
        phab: PhabricatorClient,
        request: WSGIRequest,
        job_id: int,
        revision_id: int | None,
    ) -> TemplateResponse | HttpResponseRedirect:
        landing_job = get_object_or_404(LandingJob, id=job_id)
        show_details = self.can_view_job_details(phab, landing_job)

        # Find the tip revision for the job.
        job_tip_revision = (
            landing_job.revisions.exists() and landing_job.revisions[0].revision_id
        )

        revision_in_job = revision_id and landing_job.revisions.filter(
            revision_id=revision_id
        )

        # Make sure the revision_id in the URL matches one of the revisions in
        # the stack, or redirect to the tip revision, if it exists.
        if show_details and not revision_in_job and job_tip_revision:
            return redirect(
                "revision-jobs-page", job_id=job_id, revision_id=job_tip_revision
            )

        context = {
            "job": landing_job,
            "show_details": show_details,
            "treestatus": get_tree_by_name(landing_job.target_repo.short_name),
        }
        if landing_job.status not in JobStatus.final():
            context["queue"] = self.get_queue(landing_job)

        return TemplateResponse(
            request=request,
            template="jobs/job.html",
            context=context,
        )

    def can_view_job_details(self, phab: PhabricatorClient, job: BaseJob) -> bool:
        """Return `True` if the user can view the job's details."""
        if job.is_pull_request_job:
            return user_can_view_repo(
                self.request.user, GitHubAPIClient(job.target_repo.url)
            )

        if job.status == JobStatus.LANDED:
            return True

        return super().can_view_job_details(phab, job)


class AutomationJobView(BaseJobView):
    job_type = AutomationJob
    worker_type = WorkerType.AUTOMATION


class UpliftJobView(BaseJobView):
    job_type = UpliftJob
    worker_type = WorkerType.UPLIFT
