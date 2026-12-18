import base64
import binascii
import datetime
import logging
import posixpath
import re
from io import StringIO
from typing import Annotated, Literal, Self

from django.core.handlers.wsgi import WSGIRequest
from django.db import transaction
from ninja import (
    NinjaAPI,
    Schema,
)
from ninja.responses import codes_4xx
from ninja.security import HttpBearer
from pydantic import AfterValidator, Field, TypeAdapter, model_validator

from lando.headless_api.models.automation_job import (
    AutomationAction,
    AutomationJob,
)
from lando.headless_api.models.tokens import API_TOKEN_PREFIX_LENGTH, ApiToken
from lando.main.models import JobAction, JobStatus, Repo
from lando.main.models.configuration import ConfigurationKey, ConfigurationVariable
from lando.main.scm import (
    AbstractSCM,
    MergeStrategy,
    PatchConflict,
    SCMException,
    SCMType,
)
from lando.main.scm.helpers import (
    PATCH_HELPER_MAPPING,
    PatchFormat,
)

logger = logging.getLogger(__name__)

DEFAULT_REVERT_MAX_AGE_HOURS = 24


def reject_cli_flags(value: str) -> str:
    """Reject values that could be used for git CLI or shell injection.

    Strips leading/trailing whitespace before checking, so that padded
    values like ``" --flag"`` cannot bypass the guard. Also rejects null
    bytes and newlines which could cause string truncation or argument
    injection at the C level.
    """
    if "\x00" in value:
        raise ValueError(f"Invalid value {value!r}: must not contain null bytes.")
    if "\n" in value or "\r" in value:
        raise ValueError(f"Invalid value {value!r}: must not contain newlines.")
    stripped = value.strip()
    if stripped.startswith("-"):
        raise ValueError(f"Invalid value {value!r}: must not start with `-`.")
    return stripped


SafeGitRef = Annotated[str, AfterValidator(reject_cli_flags)]

FAILED_TASK_TYPE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_\-() ]*[A-Za-z0-9)])?$")
FAILED_TEST_PATH_RE = re.compile(r"^/?[A-Za-z0-9_][A-Za-z0-9_\-./]*$")


def validate_failed_task_type(value: str) -> str:
    """Accept a task type such as `xpcshell` or `mochitest-browser-chrome (tier 2)`."""
    if not FAILED_TASK_TYPE_RE.fullmatch(value):
        raise ValueError(f"Invalid failed task type {value!r}.")
    return value


def validate_failed_test_path(value: str) -> str:
    """Accept a normalised relative test path, or a wpt path starting with `/`."""
    if (
        not FAILED_TEST_PATH_RE.fullmatch(value)
        or posixpath.normpath(value) != value
        or ".." in value.split("/")
    ):
        raise ValueError(f"Invalid failed test path {value!r}.")
    return value


class HeadlessAPIAuthentication(HttpBearer):
    """Authentication class to verify API token."""

    def authenticate(self, request: WSGIRequest, token: str) -> ApiToken | None:
        try:
            api_key = ApiToken.verify_token(token)
        except ValueError:
            # Shorten the token so we don't show it all.
            prefix_length = API_TOKEN_PREFIX_LENGTH
            if (tl := len(token)) <= prefix_length:
                prefix_length = tl // 2
            logger.info(f"Invalid headless token {token[:prefix_length]}")
            # Allow subsequent authentication methods to be tested.
            return None

        # Django-Ninja sets `request.auth` to the verified token, since
        # some APIs may have authentication without user management. Our
        # API tokens always correspond to a specific user, so set that on
        # the request here.
        request.user = api_key.user

        return api_key


api = NinjaAPI(auth=HeadlessAPIAuthentication(), urls_namespace="headless-api")


class AutomationActionException(Exception):
    """Exception thrown by automation actions."""

    def __init__(self, message: str, job_action: JobAction, is_fatal: bool):
        super().__init__()
        self.message = message
        self.job_status = job_action
        self.is_fatal = is_fatal


class AddCommitAction(Schema):
    """Create a new commit the given patch content."""

    action: Literal["add-commit"]
    content: str
    patch_format: PatchFormat

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Add a commit to the repo."""
        try:
            helper_class = PATCH_HELPER_MAPPING[self.patch_format]
        except KeyError:
            raise AutomationActionException(
                message=(
                    f"Could not find patch helper for {self.patch_format} "
                    f"in `add-commit`, action #{index}"
                ),
                job_action=JobAction.FAIL,
                is_fatal=True,
            )

        try:
            patch_helper = helper_class.from_string_io(StringIO(self.content))
        except ValueError as exc:
            message = (
                f"Could not parse patch in `add-commit`, action #{index}.: {str(exc)}"
            )
            raise AutomationActionException(
                message=message,
                job_action=JobAction.FAIL,
                is_fatal=True,
            )

        try:
            date = patch_helper.get_header("Date")
        except ValueError:
            message = (
                "Could not parse `Date` header from patch in `add-commit`, "
                f"action #{index}."
            )
            raise AutomationActionException(
                message=message,
                job_action=JobAction.FAIL,
                is_fatal=True,
            )

        try:
            name, email = patch_helper.parse_author_information()
        except ValueError:
            message = (
                "Could not parse authorship information from patch in `add-commit`, "
                f"action #{index}."
            )
            raise AutomationActionException(
                message=message,
                job_action=JobAction.FAIL,
                is_fatal=True,
            )

        try:
            scm.apply_patch(
                patch_helper.get_diff(),
                patch_helper.get_commit_description(),
                f"{name} <{email}>",
                date,
            )
        except PatchConflict as exc:
            message = (
                f"Merge conflict while applying patch in `add-commit`, "
                f"action #{index}.\n\n"
                f"{str(exc)}"
            )
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=False
            )
        except Exception as exc:
            message = f"Aborting, could not apply patch buffer from `add-commit` action #{index}."
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=False
            ) from exc

        return True


class AddCommitBase64Action(Schema):
    """Create a new commit from the given base64 patch content."""

    action: Literal["add-commit-base64"]
    content: str

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Apply the base64 encoded `git format-patch` to the repo."""
        try:
            patch_bytes = base64.b64decode(self.content)
        except binascii.Error as exc:
            message = (
                f"Aborting, could not decode patch from base64 in `add-commit-base64`, "
                f"action #{index}."
                f"\n{exc}"
            )
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            )

        try:
            scm.apply_patch_git(patch_bytes)
        except Exception as exc:
            message = f"Aborting, could not apply patch in `add-commit-base64` action #{index}."
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            ) from exc

        return True


class CreateCommitAction(Schema):
    """Create a new commit from a diff and metadata."""

    action: Literal["create-commit"]
    author: str
    commitmsg: str
    date: datetime.datetime
    diff: str

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Create a new commit from a diff and metadata."""
        try:
            scm.apply_patch(
                self.diff,
                self.commitmsg,
                self.author,
                self.date.isoformat(),
            )
        except PatchConflict as exc:
            message = (
                f"Merge conflict while creating commit in `create-commit`, "
                f"action #{index}.\n\n"
                f"{str(exc)}"
            )
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            )
        except Exception as exc:
            message = f"Aborting, could not create commit from `create-commit` action #{index}."
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            ) from exc

        return True


class MergeOntoAction(Schema):
    """Merge the current branch into the target commit."""

    action: Literal["merge-onto"]
    commit_message: str
    strategy: MergeStrategy | None
    target: SafeGitRef

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Perform a merge on the repo."""
        try:
            scm.merge_onto(
                commit_message=self.commit_message,
                target=self.target,
                strategy=self.strategy,
            )
        except PatchConflict as exc:
            message = (
                f"Merge conflict while applying patch in `merge-onto`, "
                f"action #{index}.\n\n"
                f"{str(exc)}"
            )
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=False
            )
        except Exception as exc:
            message = f"Aborting, could not perform `merge-onto`, action #{index}."
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            ) from exc

        return True


class RevertAction(Schema):
    """Generate a backout of one commit already on the target branch."""

    action: Literal["revert"]
    commit: Annotated[
        str, Field(min_length=40, max_length=40, pattern=r"^[0-9a-fA-F]{40}$")
    ]
    failed_task_type: (
        Annotated[str, AfterValidator(validate_failed_task_type)] | None
    ) = None
    failed_test_path: (
        Annotated[str, AfterValidator(validate_failed_test_path)] | None
    ) = None

    @model_validator(mode="after")
    def check_test_path_has_task_type(self) -> Self:
        """Reject a `failed_test_path` with no `failed_task_type` to attach it to."""
        if self.failed_test_path and not self.failed_task_type:
            raise ValueError("`failed_test_path` needs a `failed_task_type`.")
        return self

    @property
    def reason(self) -> str | None:
        """Build the revert subject suffix from the failure it caused."""
        if not self.failed_task_type:
            return None
        reason = f"for causing {self.failed_task_type} failures"
        if self.failed_test_path:
            reason += f" in {self.failed_test_path}"
        return reason

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        max_age_hours = ConfigurationVariable.get(
            ConfigurationKey.REVERT_MAX_AGE_HOURS,
            DEFAULT_REVERT_MAX_AGE_HOURS,
        )
        try:
            scm.revert_commit(
                self.commit,
                max_age=datetime.timedelta(hours=max_age_hours),
                reason=self.reason,
            )
        except PatchConflict as exc:
            raise AutomationActionException(
                message=f"Conflict while reverting commit {self.commit}, action #{index}.",
                job_action=JobAction.FAIL,
                is_fatal=False,
            ) from exc
        except (SCMException, ValueError) as exc:
            raise AutomationActionException(
                message=f"Could not revert commit {self.commit}, action #{index}: {exc}",
                job_action=JobAction.FAIL,
                is_fatal=False,
            ) from exc
        return True


class TagAction(Schema):
    """Create a new tag with the given name."""

    action: Literal["tag"]
    name: SafeGitRef
    target: SafeGitRef | None = None

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Add a new tag to the repo."""
        try:
            scm.tag(name=self.name, target=self.target)
        except Exception as exc:
            message = f"Aborting, could not perform `tag`, action #{index}"
            raise AutomationActionException(
                message=message, job_action=JobAction.FAIL, is_fatal=True
            ) from exc

        return True


class AddBranchAction(Schema):
    """Create a new branch at the given commit."""

    action: Literal["add-branch"]
    name: str
    commit: str

    def process(
        self, job: AutomationJob, repo: Repo, scm: AbstractSCM, index: int
    ) -> bool:
        """Add a new branch to the repo."""
        raise NotImplementedError()


Action = (
    AddCommitAction
    | AddCommitBase64Action
    | CreateCommitAction
    | MergeOntoAction
    | AddBranchAction
    | TagAction
    | RevertAction
)

ActionAdapter = TypeAdapter(Action)


def resolve_action(action_data: dict) -> Action:
    """Convert a raw `dict` into an `Action` object."""
    return ActionAdapter.validate_python(action_data)


class RelBranchSpecifier(Schema):
    """Metadata requried to specify the RelBranch for pushing."""

    # Name of the RelBranch for pushing.
    branch_name: SafeGitRef

    # Commit to point the RelBranch to, if it does not exist yet.
    commit_sha: SafeGitRef | None = None


class AutomationOperation(Schema):
    """Represents the body of an automation API operation request."""

    # `Annotated` here to specify `min_length=1`.
    actions: Annotated[list[Action], Field(min_length=1)]

    # Optional field indicating the changes should be pushed to a RelBranch.
    relbranch: RelBranchSpecifier | None = None


class ApiError(Schema):
    """Error response format."""

    details: str


class JobStatusResponse(Schema):
    """Response format of a job status report."""

    job_id: int
    status_url: str
    message: str
    created_at: datetime.datetime
    status: str
    error: str | None


@api.post("/repo/{repo_name}", response={202: JobStatusResponse, codes_4xx: ApiError})
def post_repo_actions(
    request: WSGIRequest, repo_name: str, operation: AutomationOperation
) -> tuple[int, dict]:
    """API endpoint to handle submission of pushes."""
    # Get the repo object.
    try:
        repo = Repo.objects.get(name=repo_name)
    except Repo.DoesNotExist:
        error = f"Repo {repo_name} does not exist."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 404, {"details": error}

    if repo.scm_type != SCMType.GIT:
        error = "Automation API is Git-only."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 400, {"details": error}

    if not repo.automation_enabled or not repo.required_automation_permission:
        error = f"Repo {repo_name} is not enabled for automation, or the required permission is not set."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 400, {"details": error}

    is_revert = [isinstance(action, RevertAction) for action in operation.actions]
    if any(is_revert):
        if not repo.user_can_revert(request.user):
            error = f"User {request.user.email} is not allowed to revert commits on repo {repo_name}."
            logger.info(
                error,
                extra={"user": request.user.email, "token": request.auth.token_prefix},
            )
            return 403, {"details": error}
        elif operation.relbranch is not None:
            error = "Revert actions cannot be combined with a relbranch."
            logger.info(
                error,
                extra={"user": request.user.email, "token": request.auth.token_prefix},
            )
            return 400, {"details": error}
        elif not all(is_revert):
            error = "Revert actions cannot be combined with other actions."
            logger.info(
                error,
                extra={"user": request.user.email, "token": request.auth.token_prefix},
            )
            return 400, {"details": error}
    elif not repo.user_can_use_automation(request.user):
        error = f"User {request.user.email} is not allowed to use this API for repo {repo_name}. Missing permission: {repo.required_automation_permission}."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 403, {"details": error}

    with transaction.atomic():
        automation_job = AutomationJob.objects.create(
            status=JobStatus.SUBMITTED,
            requester_email=request.user.email,
            target_repo=repo,
        )

        if operation.relbranch:
            automation_job.relbranch_name = operation.relbranch.branch_name
            automation_job.relbranch_commit_sha = operation.relbranch.commit_sha
            automation_job.save()

        for index, action in enumerate(operation.actions):
            AutomationAction.objects.create(
                job_id=automation_job,
                action_type=action.action,
                data=action.model_dump(mode="json"),
                order=index,
            )

    logger.info(
        f"Created automation job {automation_job.id} with "
        f"{len(operation.actions)} actions.",
        extra={"user": request.user.email},
    )

    return 202, automation_job.to_api_status()


@api.get("/job/{int:job_id}", response={200: JobStatusResponse, codes_4xx: ApiError})
def get_job_status(request: WSGIRequest, job_id: int) -> tuple[int, dict]:
    """Retrieve the status of a job by ID."""
    try:
        automation_job = AutomationJob.objects.get(id=job_id)
    except AutomationJob.DoesNotExist:
        error = f"Automation job {job_id} does not exist."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 404, {"details": error}

    logger.debug(
        f"Retrieved status for job {automation_job.id}.",
        extra={"user": request.user.email, "token": request.auth.token_prefix},
    )

    return 200, automation_job.to_api_status()


class RepoInfoReponse(Schema):
    """Response format for the repo lookup endpoint."""

    repo_url: str
    branch_name: str
    scm_level: str


def strip_app_from_permission(permission_str: str) -> str:
    """Strip the Django app name from a permission.

    Assumes the permission takes the form `<app>.<permission`.

    >>> strip_app_from_permission("main.scm_level_3")
    "scm_level_3"
    """
    _app, permission = permission_str.split(".")
    return permission


@api.get("/repoinfo/{short_name}", response={200: RepoInfoReponse, codes_4xx: ApiError})
def get_repo_by_short_name(request: WSGIRequest, short_name: str) -> tuple[int, dict]:
    """Retrieve repo information by short name.

    Used by merge day automation.
    """
    try:
        repo = Repo.objects.get(short_name=short_name)
    except Repo.DoesNotExist:
        error = f"Repo with short name {short_name} does not exist."
        logger.info(
            error,
            extra={"user": request.user.email, "token": request.auth.token_prefix},
        )
        return 404, {"details": error}

    stripped_permission = strip_app_from_permission(repo.required_permission)

    return 200, RepoInfoReponse(
        repo_url=repo.url,
        branch_name=repo.default_branch,
        scm_level=stripped_permission,
    )
