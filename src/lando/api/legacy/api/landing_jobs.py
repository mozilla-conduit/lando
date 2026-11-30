import json
import logging

from django import forms
from django.core.handlers.wsgi import WSGIRequest
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View

from lando.api.legacy import api as legacy_api
from lando.api.legacy.validation import REVISION_ID_RE
from lando.api.views import APIView
from lando.main.auth import require_authenticated_user, require_phabricator_api_key
from lando.main.models import JobAction, JobStatus, LandingJob
from lando.main.support import LegacyAPIException
from lando.utils.exceptions import NotFoundProblemException
from lando.utils.landing_checks import check_bug_references
from lando.utils.phabricator import PhabricatorClient

logger = logging.getLogger(__name__)


class LandingJobForm(forms.Form):
    """Simple form to clean API endpoint fields."""

    # NOTE: this is here as a quick solution to safely check and clean user input,
    # however it will likely be deprecated in favour of a more universal solution
    # as part of bug 1870097.
    landing_job_id = forms.IntegerField()
    status = forms.CharField()


class LandingJobApiView(View):
    def get(self, request: WSGIRequest, job_id: int) -> JsonResponse:
        """Get a landing job description as JSON."""
        try:
            job = LandingJob.objects.get(id=job_id)
        except LandingJob.DoesNotExist:
            # We should raise the NotFoundProblemException from exc, but for
            # the time being, we format the response the exception ourselves,
            # as there's nothing doing it further up.
            exc = NotFoundProblemException(
                title="Landing job not found",
                detail=f"A landing job with ID {job_id} was not found.",
            )
            return JsonResponse(exc.to_response(), status=404)

        job_dict = job.to_dict()
        if job.status != JobStatus.LANDED:
            patch_helpers = [revision.patch_helper for revision in job.revisions]

            status_code = check_bug_references(patch_helpers)[1]
            if status_code in (401, 403, 404):
                if "error" in job_dict:
                    del job_dict["error"]
                if "revisions" in job_dict:
                    del job_dict["revisions"]
        return JsonResponse(job_dict)

    @method_decorator(require_authenticated_user)
    def put(self, request: WSGIRequest, job_id: int) -> JsonResponse:
        """Update a landing job.

        Checks whether the logged in user is allowed to modify the landing job that is
        passed, does some basic validation on the data passed, and updates the landing job
        instance accordingly.

        Args:
            job_id (int): The unique ID of the LandingJob object.
            data (dict): A dictionary containing the cleaned data payload from the request.

        Raises:
            LegacyAPIException: If a LandingJob object corresponding to the job_id
                is not found, if a user is not authorized to access said LandingJob object,
                if an invalid status is provided, or if a LandingJob object can not be
                updated (for example, when trying to cancel a job that is already in
                progress).
        """
        data = json.loads(request.body)
        data["landing_job_id"] = job_id
        form = LandingJobForm(data)

        if not form.is_valid():
            data = {
                "errors": [
                    f"{field}: {', '.join(field_errors)}"
                    for field, field_errors in form.errors.items()
                ]
            }
            return JsonResponse(data, status=400)

        job_id = form.cleaned_data["landing_job_id"]
        status = form.cleaned_data["status"]

        with LandingJob.lock_table():
            try:
                landing_job = LandingJob.objects.get(pk=job_id)
            except LandingJob.DoesNotExist:
                return JsonResponse(
                    {"detail": f"A landing job with ID {job_id} was not found."},
                    status=404,
                )

            ldap_username = request.user.email
            if landing_job.requester_email != ldap_username:
                return JsonResponse(
                    {"detail": f"User not authorized to update landing job {job_id}"},
                    status=403,
                )

            if status != JobStatus.CANCELLED:
                data = {"errors": [f"The provided status {status} is not allowed."]}
                return JsonResponse(data, status=400)

            if landing_job.status in (JobStatus.SUBMITTED, JobStatus.DEFERRED):
                landing_job.transition_status(JobAction.CANCEL)
                landing_job.save()
                return JsonResponse({"id": landing_job.id})
            else:
                data = {
                    "errors": [
                        f"Landing job status ({landing_job.status}) does not allow cancelling."
                    ]
                }
                return JsonResponse(data, status=400)


class RevisionLandingsView(APIView):
    @method_decorator(require_phabricator_api_key(optional=True, provide_client=True))
    def get(
        self,
        phab: PhabricatorClient,
        request: WSGIRequest,
    ) -> JsonResponse:
        """Return the landing jobs for each requested revision."""

        class Form(forms.Form):
            revision_id = forms.Field(widget=forms.MultipleHiddenInput)

            def clean_revision_id(self) -> list[str]:
                revision_ids = self.cleaned_data["revision_id"]
                invalid_revision_ids = [
                    revision_id
                    for revision_id in revision_ids
                    if not REVISION_ID_RE.match(revision_id)
                ]
                if invalid_revision_ids:
                    raise forms.ValidationError(
                        f"Revision IDs must be of the form `D<integer>`: {invalid_revision_ids}."
                    )
                return revision_ids

        form = Form(request.GET)
        if not form.is_valid():
            logger.debug(f"Rejecting invalid revision IDs: {form.errors}.")
            return JsonResponse({"errors": dict(form.errors)}, status=400)

        revision_ids = form.cleaned_data["revision_id"]

        landing_jobs_by_revision_id = {}
        for revision_id in revision_ids:
            try:
                landing_jobs = legacy_api.transplants.get_list(phab, revision_id)
            except LegacyAPIException as exc:
                logger.debug(f"Fetching jobs for revision {revision_id} failed.")
                return JsonResponse(
                    {**exc.json_detail, "revision_id": revision_id}, status=exc.status
                )

            landing_jobs_by_revision_id[revision_id] = [
                {"landing_job_id": landing_job.id, "status": landing_job.status}
                for landing_job in landing_jobs
            ]

        return JsonResponse(landing_jobs_by_revision_id, status=200)
