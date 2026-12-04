import json
import logging
from collections import defaultdict
from datetime import datetime
from functools import wraps
from json.decoder import JSONDecodeError
from typing import Any, Callable

from django import forms
from django.conf import settings
from django.core.handlers.wsgi import WSGIRequest
from django.db import transaction
from django.forms import ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.html import escape
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from requests import HTTPError

from lando.api.legacy.commit_message import parse_bugs, replace_reviewers
from lando.api.legacy.validation import REVISION_ID_RE, revision_id_to_int
from lando.main.auth import (
    PrivateRepoPermissionMixin,
    require_authenticated_user,
    require_github_signature,
)
from lando.main.models import (
    CommitMap,
    JobAction,
    JobStatus,
    LandingBatch,
    LandingJob,
    Repo,
    Revision,
    add_revisions_to_job,
)
from lando.main.models.configuration import ConfigurationKey, ConfigurationVariable
from lando.main.models.landing_job import get_jobs_for_pull
from lando.main.models.revision import DiffWarning, DiffWarningStatus
from lando.main.scm import SCMType
from lando.utils.github import (
    PR_DELIMITER,
    GitHubAPIClient,
)
from lando.utils.github_checks import (
    ALL_PULL_REQUEST_BLOCKERS,
    ALL_PULL_REQUEST_WARNINGS,
    PullRequestChecks,
)
from lando.utils.github_helpers import (
    LandoPullRequest,
    PullRequestPatchHelper,
    ignore_bot_sender,
)
from lando.utils.landing_checks import LandingChecks
from lando.utils.phabricator import PHABRICATOR_API_KEY_HEADER, get_phabricator_client

logger = logging.getLogger(__name__)


class APIView(View):
    """A base class for API views."""

    pass


def phabricator_api_key_required(func: Callable) -> Callable:
    """A simple wrapper that checks for a valid Phabricator API token."""

    @wraps(func)
    def _wrapper(self: View, request: WSGIRequest, *args, **kwargs) -> Callable:
        if PHABRICATOR_API_KEY_HEADER not in request.headers:
            return JsonResponse(
                {"error": f"{PHABRICATOR_API_KEY_HEADER} missing."}, status=400
            )

        api_key = request.headers[PHABRICATOR_API_KEY_HEADER]
        client = get_phabricator_client(api_key=api_key)
        if not client.verify_api_token():
            return JsonResponse({"error": "Invalid Phabricator API token."}, status=401)

        return func(self, request, *args, **kwargs)

    return _wrapper


def generate_warnings_and_blockers(
    target_repo: Repo,
    pull_request: LandoPullRequest,
    request: HttpRequest,
    do_escape: bool = True,
) -> dict[str, list[str]]:
    """Run checks on a pull request and return blockers and warnings."""
    # PullRequestPatchHelper.diff doesn't include binary changes.
    # This is not considered an issue for checks at the moment, but may need to be kept in
    # mind for the future.
    patch_helper = PullRequestPatchHelper(pull_request)
    author_email = pull_request.author[1]
    # Landing requests should not be blocked by checks that lando will fix,
    # such as `r?` flags.
    landing_checks = LandingChecks(author_email, target_repo.name, is_push=False)
    blockers = landing_checks.run(
        target_repo.hooks,
        [patch_helper],
    )
    pr_checks = PullRequestChecks(pull_request.client, target_repo, request)
    pr_blockers = [chk.name() for chk in ALL_PULL_REQUEST_BLOCKERS]
    blockers += pr_checks.run(pr_blockers, pull_request)
    pr_warnings = [chk.name() for chk in ALL_PULL_REQUEST_WARNINGS]
    warnings = pr_checks.run(pr_warnings, pull_request)

    if do_escape:
        # Sanitize blockers and warnings as they may be rendered in a page.
        warnings = [escape(warning) for warning in warnings]
        blockers = [escape(blocker) for blocker in blockers]

    return {"warnings": warnings, "blockers": blockers}


@method_decorator(csrf_exempt, name="dispatch")
class LegacyDiffWarningView(View):
    """
    This class provides the API controllers for the legacy `DiffWarning` model.

    These API endpoints can be used by clients (such as Code Review bot) to
    get, create, or archive warnings.
    """

    @phabricator_api_key_required
    def post(self, request: WSGIRequest) -> JsonResponse:
        """Create a new `DiffWarning` based on provided revision and diff IDs.

        Args:
            data (dict): A dictionary containing data to store in the warning. `data`
                should contain at least a `message` key that contains the message to
                show in the warning.

        Returns:
            dict: a dictionary representation of the object that was created.
        """

        class Form(forms.Form):
            def data_validator(data):
                if not data or "message" not in data:
                    raise forms.ValidationError(
                        "Provided data is missing the message value"
                    )

            revision_id = forms.IntegerField()
            diff_id = forms.IntegerField()
            group = forms.CharField()
            data = forms.JSONField(validators=[data_validator])

        # TODO: validate whether revision/diff exist or not.
        form = Form(json.loads(request.body))
        if form.is_valid():
            data = form.cleaned_data
            warning = DiffWarning.objects.create(**data)
            return JsonResponse(warning.serialize(), status=201)

        return JsonResponse({"errors": dict(form.errors)}, status=400)

    @phabricator_api_key_required
    def delete(self, request: WSGIRequest, diff_warning_id: int) -> JsonResponse:
        """Archive a `DiffWarning` based on provided pk."""
        warning = DiffWarning.objects.get(pk=diff_warning_id)
        if not warning:
            return JsonResponse({}, status=404)

        warning.status = DiffWarningStatus.ARCHIVED
        warning.save()
        return JsonResponse(warning.serialize(), status=200)

    @phabricator_api_key_required
    def get(self, request: WSGIRequest, **kwargs) -> JsonResponse:
        """Return a list of active revision diff warnings, if any."""

        class Form(forms.Form):
            revision_id = forms.IntegerField()
            diff_id = forms.IntegerField()
            group = forms.CharField()

        form = Form(request.GET)
        if form.is_valid():
            warnings = DiffWarning.objects.filter(**form.cleaned_data).all()
            return JsonResponse(
                [warning.serialize() for warning in warnings], status=200, safe=False
            )

        return JsonResponse({"errors": dict(form.errors)}, status=400)


class CommitMapBaseView(View):
    """CommitMap base view to be extended for bidirectional git - hg mapping."""

    scm: str

    def get(
        self, request: WSGIRequest, git_repo_name: str, commit_hash: str
    ) -> JsonResponse:
        try:
            commit = CommitMap.map_hash_from(self.scm, git_repo_name, commit_hash)
        except CommitMap.DoesNotExist as exc:
            error_detail = f"No commit found in {self.scm} for {commit_hash} in {git_repo_name}: {exc}"
            return JsonResponse(
                {"error": "No commits found", "detail": error_detail}, status=404
            )
        except CommitMap.MultipleObjectsReturned as exc:
            error_detail = f"Multiple commits found in {self.scm} for {commit_hash} in {git_repo_name}: {exc}"
            return JsonResponse(
                {"error": "Multiple commits found", "detail": error_detail}, status=400
            )

        return JsonResponse(commit.serialize(), status=200)


@method_decorator(csrf_exempt, name="dispatch")
class git2hgCommitMapView(CommitMapBaseView):
    """Return corresponding CommitMap given a git hash."""

    scm = SCMType.GIT


@method_decorator(csrf_exempt, name="dispatch")
class hg2gitCommitMapView(CommitMapBaseView):
    """Return corresponding CommitMap given an hg hash."""

    scm = SCMType.HG


class PullRequestAPIView(View, PrivateRepoPermissionMixin):
    """Set various common attributes for views that extend this one."""

    target_repo: Repo
    client: GitHubAPIClient
    pull_request: LandoPullRequest

    def dispatch(
        self, request: WSGIRequest, repo_name: str, pull_number: int, *args, **kwargs
    ) -> JsonResponse:
        try:
            self.target_repo = Repo.objects.get(name=repo_name)
        except Repo.DoesNotExist as e:
            raise Http404 from e

        self.client = GitHubAPIClient(self.target_repo.url)
        self.raise_404_if_needed(request, self.client)

        try:
            self.pull_request = LandoPullRequest.fetch(self.client, pull_number)
        except HTTPError as e:
            if e.response.status_code == 404:
                raise Http404 from e
            raise
        return super().dispatch(request, repo_name, pull_number, *args, **kwargs)


class LandingJobPullRequestAPIView(PullRequestAPIView):
    """Handle pull request landing jobs in the API."""

    def get(
        self, request: WSGIRequest, repo_name: str, pull_number: int
    ) -> JsonResponse:
        """Return the status of a pull request based on landing job counts."""

        landing_jobs = get_jobs_for_pull(self.target_repo, pull_number)
        landing_jobs_by_status = defaultdict(list)
        for landing_job in landing_jobs:
            landing_jobs_by_status[landing_job.status].append(landing_job.id)

        status = None
        # Return the first encountered status in this list.
        for _status in [
            JobStatus.LANDED,
            JobStatus.CREATED,
            JobStatus.SUBMITTED,
            JobStatus.IN_PROGRESS,
            JobStatus.FAILED,
            JobStatus.ABORTED,
        ]:
            if landing_jobs_by_status[_status]:
                status = str(_status).lower()
                break

        return JsonResponse({"status": status}, status=200)

    @method_decorator(require_authenticated_user)
    def post(
        self, request: WSGIRequest, repo_name: str, pull_number: int
    ) -> JsonResponse:
        """Create a new landing job for a pull request."""

        class Form(forms.Form):
            """Simple form to get clean some fields."""

            def clean(self) -> dict[str, Any]:

                cleaned_data = self.cleaned_data
                new_warnings = cleaned_data["new_warnings"] or []
                old_warnings = cleaned_data["old_warnings"] or []

                if sorted(new_warnings) != sorted(old_warnings):
                    self.errors["warnings"] = [
                        "The warnings present when the request was constructed have changed. "
                        "Please acknowledge the new warnings and try again."
                    ]

                return cleaned_data

            head_sha = forms.CharField()
            new_warnings = forms.JSONField(required=False)
            old_warnings = forms.JSONField(required=False)
            # TODO: use this for verification later, see bug 1996571.
            # base_ref = forms.CharField()

        ldap_username = request.user.email

        warnings_and_blockers = generate_warnings_and_blockers(
            self.target_repo, self.pull_request, request
        )

        if blockers := warnings_and_blockers["blockers"]:
            return JsonResponse({"errors": blockers}, status=400)

        data = json.loads(request.body)
        # add new warnings to the data so that the form can validate that they match the old warnings
        new_warnings = warnings_and_blockers["warnings"]
        data["new_warnings"] = new_warnings
        form = Form(data)
        if not form.is_valid():
            return JsonResponse(
                {"errors": form.errors, "new_warnings": new_warnings}, status=400
            )

        if self.pull_request.head_sha != form.cleaned_data["head_sha"]:
            return JsonResponse(
                {
                    "errors": [
                        "The head of the Pull Request changed during submission. Please review and try again."
                    ]
                },
                status=400,
            )

        job = LandingJob.objects.create(
            target_repo=self.target_repo,
            requester_email=ldap_username,
            is_pull_request_job=True,
        )
        author_name, author_email = self.pull_request.author

        reviews_summary = self.pull_request.reviews_summary

        reviewer_map = ConfigurationVariable.get(
            ConfigurationKey.GITHUB_REVIEWERS_MAP, {}
        )

        reviewers = [
            reviewer_map.get(u, u)
            for u in reviews_summary
            if reviews_summary.get(u) == self.pull_request.Review.APPROVED
        ]
        approvals = []

        commit_message = replace_reviewers(
            self.pull_request.commit_message, reviewers, approvals
        )

        patch_data = {
            "author_name": author_name,
            "author_email": author_email,
            "commit_message": commit_message,
            "timestamp": int(datetime.now().timestamp()),
        }
        revision = Revision.objects.create(
            pull_number=self.pull_request.number,
            pull_head_sha=self.pull_request.head_sha,
            pull_base_sha=self.pull_request.base_sha,
            patches=self.pull_request.patch,
            patch_data=patch_data,
        )
        add_revisions_to_job([revision], job)
        job.status = JobStatus.SUBMITTED
        job.save()

        return JsonResponse({"id": job.id}, status=201)


class PullRequestChecksAPIView(PullRequestAPIView):
    def get(
        self, request: WSGIRequest, repo_name: str, pull_number: int
    ) -> JsonResponse:
        try:
            warnings_and_blockers = generate_warnings_and_blockers(
                self.target_repo, self.pull_request, request
            )
        except LandoPullRequest.StaleMetadataException as exc:
            # The StaleMetadataException error message is safe for user consumption.
            return JsonResponse({"errors": [str(exc)]}, status=500)
        return JsonResponse(warnings_and_blockers)


class PullRequestContentAPIView(PullRequestAPIView):
    """Handle pull request content updates in the API."""

    @method_decorator(require_authenticated_user)
    def put(
        self, request: WSGIRequest, repo_name: str, pull_number: int
    ) -> JsonResponse:
        """Update pull request content"""
        if not self.target_repo.user_can_push(request.user):
            return JsonResponse(
                {"errors": ["You do not have permission to modify this pull request."]},
                status=403,
            )

        class Form(forms.Form):
            body = forms.CharField(required=False)
            title = forms.CharField(max_length=256)

        form = Form(json.loads(request.body))
        if not form.is_valid():
            return JsonResponse(form.errors, status=400)

        self.client.update_pull_request_content(
            self.pull_request.number,
            form.cleaned_data["body"],
            form.cleaned_data["title"],
        )
        return HttpResponse(status=204)


@method_decorator(csrf_exempt, name="dispatch")
class PullRequestUpdateWebhook(View, PrivateRepoPermissionMixin):
    """API method called by GitHub to update Lando data in pull request."""

    @staticmethod
    def _get_pull_request_data(request_body: str) -> dict[str, Any]:
        """Return arguments that will be redirected to dispatch."""
        try:
            post_data = json.loads(request_body)
        except JSONDecodeError as e:
            raise ValueError("Could not load JSON content") from e

        if "pull_request" not in post_data:
            raise ValueError("Could not find pull request data in JSON")

        return post_data["pull_request"]

    def dispatch(self, request: WSGIRequest) -> JsonResponse:
        try:
            pull_request_data = self._get_pull_request_data(request.body)
        except ValueError as e:
            logger.exception(e)
            return JsonResponse({"message": str(e)}, status=202)

        try:
            self.target_repo = Repo.objects.get(
                url=pull_request_data["base"]["repo"]["clone_url"],
                default_branch=pull_request_data["base"]["ref"],
            )
        except (Repo.DoesNotExist, Repo.MultipleObjectsReturned) as e:
            raise Http404 from e

        self.client = GitHubAPIClient(self.target_repo.url)
        self.raise_404_if_needed(request, self.client)
        self.pull_request = LandoPullRequest(self.client, pull_request_data)

        return super().dispatch(request)

    def generate_context(self, request: HttpRequest) -> dict[str, str | list[str]]:
        """Generate various context variables used in rendering the template."""
        context = generate_warnings_and_blockers(
            self.target_repo, self.pull_request, request
        )

        path = reverse(
            "pull-request",
            kwargs={
                "repo_name": self.target_repo.name,
                "number": self.pull_request.number,
            },
        )

        context["lando_url"] = f"{settings.SITE_URL}{path}"
        context["pr_delimiter"] = PR_DELIMITER
        bugs = parse_bugs(self.pull_request.title)
        context["bugs"] = bugs
        context["title"] = self.pull_request.title

        # This commit body refers to the portion of the description below the
        # delimiter (i.e., user-inputted value).
        context["commit_body"] = self.pull_request.commit_body
        return context

    @require_github_signature
    @ignore_bot_sender
    def post(self, request: WSGIRequest, *args, **kwargs) -> JsonResponse:
        """Generate content and update PR description."""
        context = self.generate_context(request)
        rendered = render_to_string("pr_description.md", context)
        self.client.update_pull_request_content(self.pull_request.number, rendered)
        return JsonResponse({"status": "success"})


class LandingBatchAPIView(APIView):
    def dispatch(self, request: WSGIRequest, *args, **kwargs) -> JsonResponse:
        if not request.user.is_authenticated:
            return JsonResponse({}, status=401)
        return super().dispatch(request, *args, **kwargs)

    def delete(
        self, request: WSGIRequest, batch_id: int, *args, **kwargs
    ) -> JsonResponse:
        """Move remaining jobs back to CREATED state in a given batch."""
        if not request.user.has_perm("main.delete_landingbatch"):
            return JsonResponse({}, status=403)
        try:
            batch = LandingBatch.objects.get(pk=batch_id)
        except LandingBatch.DoesNotExist:
            raise Http404
        unsubmitted_job_ids = batch.relieve_jobs()
        return JsonResponse({"unsubmitted_job_ids": unsubmitted_job_ids}, status=200)

    def get(self, request: WSGIRequest, batch_id: int, *args, **kwargs) -> JsonResponse:
        """Return a given batch's landing job statuses and list of revision IDs."""
        if not request.user.has_perm("main.view_landingbatch"):
            return JsonResponse({}, status=403)
        try:
            batch = LandingBatch.objects.get(pk=batch_id)
        except LandingBatch.DoesNotExist:
            raise Http404

        landing_jobs = batch.landing_jobs.all()
        data = {
            "batch_id": batch.id,
            "landing_jobs": [
                {
                    "id": job.id,
                    "status": job.status,
                    "revision_ids": [
                        f"D{revision_id}"
                        for revision_id in job.revisions.all().values_list(
                            "revision_id", flat=True
                        )
                    ],
                }
                for job in landing_jobs
            ],
        }
        return JsonResponse(data)

    def post(self, request: WSGIRequest, *args, **kwargs) -> JsonResponse:
        """Given a list of stacks, submit their respective landing jobs.

        If `check` parameter is passed as True, only checks if landing jobs can
        be submitted (i.e., perform a "dry run").

        """
        if not request.user.has_perm("main.add_landingbatch"):
            return JsonResponse({}, status=403)

        def stacks_validator(stacks: Any):  # noqa ANN401
            """Perform various validations on the stacks input."""
            if not isinstance(stacks, list):
                raise ValidationError("Stacks must be a list.")
            if not all(isinstance(stack, list) for stack in stacks):
                raise ValidationError("Stacks must be a list of lists.")
            for i in range(len(stacks)):
                stack = stacks[i]
                if not stack:
                    raise ValidationError("Stack must have at least one revision.")
                if not all(isinstance(revision, str) for revision in stack):
                    raise ValidationError("Stacks must consist of lists of strings.")
                if not all(REVISION_ID_RE.match(revision) for revision in stack):
                    raise ValidationError("Revisions must be of the form D<integer>.")

        class Form(forms.Form):
            """Helper form to validate POST data."""

            stacks = forms.JSONField(validators=[stacks_validator])
            check = forms.BooleanField(required=False)

            def clean(self) -> dict[str, Any]:
                """Convert provided stacks to a list of landing jobs."""
                self.cleaned_data = super().clean()
                stacks = self.cleaned_data.get("stacks", [])
                landing_jobs = []
                for stack in stacks:
                    stack_ints = [revision_id_to_int(entry) for entry in stack]
                    first_revision_id = stack_ints[0]
                    try:
                        job = LandingJob.objects.get(
                            status=JobStatus.CREATED,
                            unsorted_revisions__revision_id=first_revision_id,
                        )
                    except LandingJob.MultipleObjectsReturned:
                        raise ValidationError(f"Multiple jobs found for {stack}")
                    except LandingJob.DoesNotExist:
                        raise ValidationError(
                            f"Landing job for stack {stack} does not exist or has incorrect status."
                        )

                    revision_ids = list(
                        job.revisions.values_list("revision_id", flat=True)
                    )
                    d_revision_ids = [f"D{revision_id}" for revision_id in revision_ids]
                    if revision_ids != stack_ints:
                        raise ValidationError(
                            f"Provided stack does not match job. Expected: {stack} but got {d_revision_ids}."
                        )

                    landing_jobs.append(job)

                self.cleaned_data["landing_jobs"] = landing_jobs
                return self.cleaned_data

        form = Form(json.loads(request.body))
        if not form.is_valid():
            return JsonResponse(form.errors, status=400)

        data = form.cleaned_data
        if data["check"]:
            return JsonResponse(
                {"result": f"Would submit {len(data['landing_jobs'])} jobs."}
            )
        else:
            with transaction.atomic():
                batch = LandingBatch.objects.create()
                for i, job in enumerate(data["landing_jobs"]):
                    job.batch = batch
                    job.priority = batch.PRIORITY_NAMESPACE + i
                    job.transition_status(JobAction.SUBMIT)
            return JsonResponse({"batch_id": batch.id})
