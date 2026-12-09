import json
import logging
import os
import subprocess
import tempfile
import time
from functools import partial
from typing import Iterable

import requests
from django.conf import settings
from django.db import transaction
from typing_extensions import override

from lando.api.legacy.uplift import (
    MAX_AI_CHANGE_SUMMARY_BYTES,
    format_hackbot_run_link,
    format_later_revision_details,
    format_resolution_details,
    is_uplift_resolution_enabled,
    truncate_to_bytes,
)
from lando.api.legacy.workers.base import Worker
from lando.main.models import (
    JobAction,
    JobStatus,
    PermanentFailureException,
    Revision,
    TemporaryFailureException,
    WorkerType,
)
from lando.main.models.configuration import ConfigurationKey, ConfigurationVariable
from lando.main.models.landing_job import LandingJob, add_revisions_to_job
from lando.main.models.repo import Repo
from lando.main.models.uplift import HackbotResolution, UpliftJob, UpliftRevision
from lando.main.scm import GitSCM
from lando.main.scm.commit import CommitData
from lando.main.scm.exceptions import (
    PatchApplicationFailure,
    PatchConflict,
    SCMException,
)
from lando.main.scm.helpers import PatchHelper
from lando.try_api.api import get_commit_hash, get_commit_map
from lando.utils import hackbot
from lando.utils.landing_checks import LandingChecks, check_bug_references
from lando.utils.tasks import (
    poll_hackbot_resolution,
    request_ai_change_approval,
    send_uplift_failure_email,
    send_uplift_success_email,
    set_uplift_request_form_on_revision,
)

logger = logging.getLogger(__name__)


# Why an opted-in uplift's conflict was not handed to Hackbot: a revision applied
# from its Phabricator diff, rather than cherry-picked, leaves no conflict markers.
HACKBOT_SKIPPED_NO_CONFLICTED_TREE = (
    "Hackbot wasn't asked to resolve this conflict, because Lando applied this "
    "revision's diff without a 3-way merge, so there's no conflicted tree for it "
    "to resolve."
)


class SecurityBugReferenceException(Exception):
    """Raised when a commit message references a bug that is not public."""


class ConflictHandedToHackbotException(Exception):
    """Raised when a merge conflict has been handed to Hackbot to resolve."""


class UpliftWorker(Worker):
    """Worker to execute uplift jobs.

    This worker runs `UpliftJob`s on enabled repositories.
    These jobs apply patches to respositories and create new Phabricator
    revisions on success.
    """

    job_type = UpliftJob

    worker_type = WorkerType.UPLIFT

    @override
    def refresh_active_repos(self):
        """Override base functionality by not checking treestatus."""
        self.active_repos = self.enabled_repos

    @override
    def run_job(self, job: UpliftJob) -> bool:
        """Run an uplift job."""
        repo = job.target_repo
        submission = job.submission
        user = submission.requested_by
        job_url = job.url()

        requested_revision_ids = submission.requested_revision_ids

        try:
            created_revision_ids = self.apply_and_uplift(job)
        except ConflictHandedToHackbotException:
            # The job is waiting on Hackbot, not failed, so there is nothing to
            # notify the user about yet.
            return True
        except TemporaryFailureException:
            return False
        except PermanentFailureException:
            self.notify_uplift_failure(
                job, repo.name, job_url, user.email, requested_revision_ids
            )
            return False
        except Exception:  # pragma: no cover - defensive catch
            self.notify_uplift_failure(
                job, repo.name, job_url, user.email, requested_revision_ids
            )
            return False

        resolution = job.hackbot_resolution
        self.notify_uplift_success(
            repo.name,
            job_url,
            user.email,
            created_revision_ids,
            requested_revision_ids,
            resolution.uplift_revision_ids if resolution else [],
        )
        return True

    def apply_and_uplift(self, job: UpliftJob) -> list[int]:
        """Apply uplift patches to the repo and create new revisions.

        Returns an ordered list of created revision IDs.
        """
        repo = job.target_repo
        submission = job.submission
        user = submission.requested_by
        scm = repo.scm

        # Update to the latest commit in the target train.
        base_revision = self.update_repo(repo, job, scm, target_cset=None)
        resolution = job.hackbot_resolution
        if resolution and resolution.patch:
            new_commits = self.apply_hackbot_resolution(resolution, scm, base_revision)
        else:
            new_commits = self.apply_uplift_revisions(job, repo, scm, base_revision)

        # Run landing checks on the applied patches before invoking `moz-phab`.
        # The uplift fallback applies raw patches directly, so this is the only
        # place hooks such as `PreventHgDirectoryCheck` guard the checkout.
        self.run_landing_checks(job, repo, scm, new_commits)

        # On success: create patches.
        result = self.create_uplift_revisions(
            job, user.profile.phabricator_api_key, base_revision
        )

        # Retrieve created revision IDs and tip revision ID.
        commits = result["commits"]
        created_revision_ids = [int(commit["rev_id"]) for commit in commits]
        tip_revision_id = created_revision_ids[-1]

        UpliftRevision.link_revision_to_assessment(
            tip_revision_id, submission.assessment
        )

        # Trigger a Celery task to update the form on Phabricator.
        self.call_task(
            set_uplift_request_form_on_revision,
            tip_revision_id,
            submission.assessment.to_conduit_json_str(),
            user.id,
        )

        if resolution and resolution.patch:
            self.request_hackbot_resolution_approval(
                resolution, created_revision_ids, result.get("merge_conflict")
            )

        job.created_revision_ids = created_revision_ids
        # `LANDED` is the same as "success".
        job.status = JobStatus.LANDED
        job.save()
        if ConfigurationVariable.get(ConfigurationKey.UPLIFT_TRY_ENABLED, True):
            try:
                try_job = self.create_uplift_try_push(
                    base_revision, repo.scm_type, job, scm, new_commits
                )
            except SecurityBugReferenceException as exc:
                logger.warning(
                    "Skipping try push for uplift job due to a private bug reference",
                    extra={"job_id": job.id, "error": str(exc)},
                )
            except Exception:
                logger.exception(
                    "Failed to create try push for uplift job.",
                    extra={"job_id": job.id},
                )
            else:
                logger.info(
                    "Created try landing job for uplift job.",
                    extra={"job_id": job.id, "try_job_id": try_job.id},
                )
        return created_revision_ids

    def apply_uplift_revisions(
        self, job: UpliftJob, repo: Repo, scm: GitSCM, base_revision: str
    ) -> list[CommitData]:
        """Apply each of the job's revisions on top of `base_revision`.

        A merge conflict is handed to Hackbot when the requester opted in and
        `UPLIFT_HACKBOT_ENABLED` is set, and fails the job otherwise. A conflict
        without a conflicted tree to compare the resolution with also fails the job.
        """
        resolve_conflicts_with_ai = (
            job.submission.resolve_conflicts_with_ai and is_uplift_resolution_enabled()
        )

        # Each revision's commit before it was rebased onto the train, which the
        # next revision's diff may have been written against.
        previous_unrebased_commit = None

        new_commits = []
        for uplift_revision in job.revisions.all():
            try:
                previous_unrebased_commit = self.handle_new_commit_failures(
                    partial(self.apply_uplift_revision, scm, previous_unrebased_commit),
                    repo,
                    job,
                    scm,
                    uplift_revision,
                    reraise_conflicts=resolve_conflicts_with_ai,
                )
            except PatchConflict as exc:
                if not exc.conflict_diff:
                    logger.debug(
                        "Not handing the merge conflict to Hackbot, as there's no "
                        "conflicted tree to compare its resolution with."
                    )
                    self.fail_on_patch_conflict(
                        repo,
                        job,
                        scm,
                        uplift_revision,
                        exc,
                        note=HACKBOT_SKIPPED_NO_CONFLICTED_TREE,
                    )

                self.hand_off_conflict_to_hackbot(
                    job, repo, scm, uplift_revision, base_revision, exc
                )
                raise ConflictHandedToHackbotException() from exc

            new_commit = scm.describe_commit()
            new_commits.append(new_commit)
            logger.debug(f"Created new commit {new_commit}")

        return new_commits

    def apply_uplift_revision(
        self, scm: GitSCM, previous_unrebased_commit: str | None, revision: Revision
    ) -> str:
        """Apply `revision` to the tip of the target train.

        A revision that landed is cherry-picked from its landed commit. Any other
        revision's diff is applied by `apply_revision_diff`. Returns the revision's
        commit before it was rebased onto the train, for the next revision to use.
        """
        commit_id = revision.get_latest_landing_commit_id()

        if commit_id and scm.commit_exists(commit_id):
            logger.debug(f"Cherry-picking {revision} with commit_id: {commit_id}")
            try:
                scm.cherry_pick_commit(commit_id)
                return commit_id
            except NotImplementedError:
                logger.debug(
                    "Cherry-pick not supported for this SCM type. "
                    "Falling back to applying patch."
                )
        else:
            logger.debug(
                f"No landing commit found for {revision}. "
                f"Falling back to applying patch."
            )

        return self.apply_revision_diff(scm, previous_unrebased_commit, revision)

    def apply_revision_diff(
        self, scm: GitSCM, previous_unrebased_commit: str | None, revision: Revision
    ) -> str:
        """Apply `revision`'s diff at the first base it fits, then rebase onto the train.

        When no base fits, the diff is applied 2-way at the tip. Returns the commit made
        from the diff before it was rebased.
        """
        train_head = scm.head_ref()

        for base in self.three_way_bases(scm, previous_unrebased_commit, revision):
            logger.debug(f"Applying {revision} at base {base}.")
            scm.reset_to_commit(base)
            try:
                self.apply_revision_patch(scm, revision)
            except PatchConflict:
                logger.warning(f"{revision} does not apply at {base}; trying the next.")
                scm.reset_to_commit(train_head)
                continue

            unrebased_commit = scm.head_ref()
            logger.debug(f"Rebasing {revision} from {base} onto {train_head}.")
            scm.rebase_onto(train_head, base)
            return unrebased_commit

        logger.debug(f"Applying {revision} at the tip {train_head} (2-way).")
        self.apply_revision_patch(scm, revision)
        return scm.head_ref()

    def three_way_bases(
        self, scm: GitSCM, previous_unrebased_commit: str | None, revision: Revision
    ) -> list[str]:
        """Return the bases to try applying `revision`'s diff at, in order.

        The order is the revision's `base_revision`, the previous revision's commit
        before rebasing, then its `first_public_parent`.
        Empty when the worker has the 3-way flow disabled or the SCM can't rebase.
        """
        if not self.worker_instance.three_way_merge_enabled:
            logger.debug("3-way merge is disabled for this worker; applying at tip.")
            return []

        if not scm.supports_3way_apply:
            logger.debug("SCM does not support 3-way apply; applying at tip.")
            return []

        candidates = [
            revision.base_revision,
            previous_unrebased_commit,
            revision.first_public_parent,
        ]
        bases = []
        for candidate in candidates:
            if candidate and candidate not in bases and scm.commit_exists(candidate):
                bases.append(candidate)

        logger.debug(f"Bases to try for {revision}: {bases}.")
        return bases

    @staticmethod
    def apply_revision_patch(scm: GitSCM, revision: Revision):
        """Apply `revision`'s diff as a commit on the current checkout."""
        scm.apply_patch(
            revision.diff,
            revision.commit_message,
            revision.author,
            revision.timestamp,
        )

    def apply_hackbot_resolution(
        self, resolution: HackbotResolution, scm: GitSCM, base_revision: str
    ) -> list[CommitData]:
        """Apply Hackbot's resolved patch on top of `base_revision`.

        Hackbot resolved the conflict against `resolution.base_commit`, so the patch
        is applied there and rebased onto `base_revision`, absorbing anything that
        landed on the train while Hackbot worked.
        """
        job = resolution.job
        logger.debug(f"Applying Hackbot's resolution onto {resolution.base_commit}.")
        scm.reset_to_commit(resolution.base_commit)
        try:
            scm.apply_patch_git(resolution.patch.encode("utf-8"))
            resolution.resolution_diff = self.hackbot_resolution_diff(resolution, scm)
            resolution.save()

            if base_revision != resolution.base_commit:
                logger.debug(f"Rebasing Hackbot's resolution onto {base_revision}.")
                scm.rebase_onto(base_revision, resolution.base_commit)
        except (PatchApplicationFailure, SCMException) as exc:
            message = f"Lando could not apply the resolution from Hackbot:\n\n{exc}"
            logger.exception(message, extra={"job_id": job.id})
            job.transition_status(JobAction.FAIL, message=message)
            raise PermanentFailureException(message) from exc

        new_commits = scm.describe_local_changes(base_cset=base_revision)
        logger.debug(f"Created new commits {new_commits} from Hackbot's resolution.")
        return new_commits

    def hackbot_resolution_diff(
        self, resolution: HackbotResolution, scm: GitSCM
    ) -> str:
        """Return how Hackbot's resolution changed the conflicted tree, as a diff.

        Must run while Hackbot's commits sit on `resolution.base_commit`, one per
        revision, so the commit before the conflicting revision's is the one the
        conflict was hit on. Returns an empty string when the tree can't be rebuilt.
        """
        job = resolution.job
        resolved_commits = scm.describe_local_changes(base_cset=resolution.base_commit)
        conflict_index = resolution.conflict_revision_index
        if (
            not resolution.conflict_diff
            or conflict_index is None
            or len(resolved_commits) != job.revisions.count()
        ):
            logger.warning(
                "Could not match Hackbot's commits to the conflicting revision.",
                extra={"job_id": job.id, "conflict_index": conflict_index},
            )
            return ""

        conflict_parent = (
            resolved_commits[conflict_index - 1].hash
            if conflict_index
            else resolution.base_commit
        )
        logger.debug(
            f"Comparing the conflicted tree on {conflict_parent} to Hackbot's."
        )
        try:
            return scm.diff_from_patched_tree(
                conflict_parent,
                resolution.conflict_diff,
                resolved_commits[conflict_index].hash,
            )
        except SCMException:
            logger.warning(
                "Could not rebuild the conflicted tree to compare with Hackbot's.",
                extra={"job_id": job.id},
                exc_info=True,
            )
            return ""

    def request_hackbot_resolution_approval(
        self,
        resolution: HackbotResolution,
        created_revision_ids: list[int],
        merge_conflict: dict | None,
    ):
        """Ask for approval of Hackbot's resolution on every uplift revision it may hold.

        `merge_conflict` is what `moz-phab uplift` reported about the conflict diff
        it posted, so the request on that revision compares the two. Other requests
        have no diff to compare with, and are made on each revision's active diff.
        """
        job = resolution.job
        revision_ids = self.hackbot_resolution_revision_ids(
            resolution, created_revision_ids
        )
        resolution.uplift_revision_ids = revision_ids
        resolution.save()

        result = resolution.result
        summary = truncate_to_bytes(result.summary, MAX_AI_CHANGE_SUMMARY_BYTES)
        if summary != result.summary:
            logger.debug(
                f"Truncated Hackbot's {len(result.summary.encode('utf-8'))}-byte "
                "summary to fit Phabricator's limit."
            )
        conflict_revision_id = resolution.conflict_revision.revision_id
        for revision_id in revision_ids:
            has_comparison = (
                merge_conflict is not None
                and int(merge_conflict["rev_id"]) == revision_id
            )
            if revision_id == revision_ids[0]:
                details = format_resolution_details(
                    conflict_revision_id,
                    job.target_repo.name,
                    resolution.resolution_diff,
                    has_comparison,
                )
            else:
                details = format_later_revision_details(
                    conflict_revision_id, job.target_repo.name
                )

            request = {
                "kind": "merge-conflict",
                "summary": summary or None,
                "confidence": result.confidence,
                "details": format_hackbot_run_link(details, str(resolution.run_id)),
            }
            if has_comparison:
                request["changeDiffID"] = merge_conflict["resolution_diff_id"]
                request["baseDiffID"] = merge_conflict["diff_id"]

            logger.debug(
                f"Requesting approval of Hackbot's resolution on D{revision_id}."
            )
            self.call_task(request_ai_change_approval, revision_id, request)

    def hackbot_resolution_revision_ids(
        self, resolution: HackbotResolution, created_revision_ids: list[int]
    ) -> list[int]:
        """Return the uplift revisions that may hold Hackbot's resolution.

        Hackbot resolves the whole stack, so the conflicting revision and every one
        after it may hold its changes. When the uplift's revisions don't match the
        job's one to one, all of them are returned.
        """
        job = resolution.job
        conflict_index = resolution.conflict_revision_index
        if conflict_index is None or len(created_revision_ids) != job.revisions.count():
            logger.warning(
                "Could not match the uplift's revisions to the job's, so requesting "
                "approval of Hackbot's resolution on all of them.",
                extra={"job_id": job.id, "conflict_index": conflict_index},
            )
            return created_revision_ids

        return created_revision_ids[conflict_index:]

    def hand_off_conflict_to_hackbot(
        self,
        job: UpliftJob,
        repo: Repo,
        scm: GitSCM,
        revision: Revision,
        base_revision: str,
        conflict: PatchConflict,
    ):
        """Record a merge conflict on the job and ask Hackbot to resolve it.

        The job waits on Hackbot outside the queue until polling finds the run
        finished and either resubmits or fails it. Starting the run only queues
        it on Hackbot's side, so the worker does not wait on the agent itself.
        """
        job.error_breakdown = scm.process_merge_conflict(
            repo.normalized_url,
            revision.revision_id,
            str(conflict),
            conflicts=conflict.conflicts,
        )
        message = (
            f"Problem while applying patch in revision {revision.revision_id}:\n\n"
            f"{conflict}"
        )

        logger.info(
            f"Handing a merge conflict in {revision} to Hackbot.",
            extra={"job_id": job.id},
        )
        try:
            run = hackbot.HackbotClient().start_uplift_resolution(
                self.hackbot_uplift_inputs(job, scm, base_revision),
                on_behalf_of=job.submission.requested_by.email,
                dedupe_key=f"lando-uplift-job-{job.id}-attempt-{job.attempts}",
            )
        except requests.RequestException as exc:
            logger.exception(
                "Could not start a Hackbot run, failing on the merge conflict.",
                extra={"job_id": job.id},
            )
            job.transition_status(JobAction.FAIL, message=message)
            raise PermanentFailureException(message) from exc

        job.error = message
        job.transition_status(JobAction.WAIT)
        resolution = HackbotResolution.objects.create(
            job=job,
            conflict_revision=revision,
            base_commit=base_revision,
            conflict_diff=conflict.conflict_diff,
            run_id=run.run_id,
        )
        logger.info(
            f"Started Hackbot run {run.run_id} for {job}.",
            extra={"job_id": job.id, "hackbot_run_id": run.run_id},
        )
        self.call_task(poll_hackbot_resolution, resolution.id)

    def hackbot_uplift_inputs(
        self, job: UpliftJob, scm: GitSCM, base_revision: str
    ) -> hackbot.UpliftInputs:
        """Build the inputs for a Hackbot `uplift-resolve` run of this job.

        A revision Lando would cherry-pick is sent as its landed commit, so the
        agent repeats the same cherry-pick. Any other revision is sent as its
        Phabricator diff, pinned to the diff Lando would have applied.
        """
        sources = []
        for revision in job.revisions.all():
            commit_id = revision.get_latest_landing_commit_id()
            if commit_id and scm.commit_exists(commit_id):
                sources.append(
                    hackbot.UpliftSource.from_commit(commit_id, revision.revision_id)
                )
            else:
                sources.append(
                    hackbot.UpliftSource.from_diff(
                        revision.revision_id, revision.diff_id
                    )
                )

        return hackbot.UpliftInputs(
            target_branch=job.target_repo.default_branch,
            target_commit=base_revision,
            sources=tuple(sources),
            bug_id=job.submission.assessment.bug_id,
        )

    def run_landing_checks(
        self,
        job: UpliftJob,
        repo: Repo,
        scm: GitSCM,
        new_commits: Iterable[CommitData],
    ) -> None:
        """Run the repo's landing checks on the applied uplift patches.

        Fails the job when a check rejects the patches, e.g. when
        `PreventHgDirectoryCheck` finds `.hg/` metadata in the patch.
        """
        if not repo.hooks_enabled:
            logger.debug(f"Hooks disabled for {repo.name}, skipping landing checks.")
            return

        patch_helpers = scm.get_patch_helpers_for_commits(new_commits)
        landing_checks = LandingChecks(job.requester_email, repo.name)
        try:
            check_errors = landing_checks.run(repo.hooks, patch_helpers)
        except Exception as exc:
            # The exception message is not recorded on the job, as job errors are
            # publicly visible and the message may contain sensitive details.
            message = "Unexpected error while performing landing checks."
            logger.exception(message)
            job.transition_status(JobAction.FAIL, message=message)
            raise PermanentFailureException(message) from exc

        if check_errors:
            message = "Some checks failed before attempting to uplift:\n" + "\n".join(
                check_errors
            )
            logger.warning(message)
            job.transition_status(JobAction.FAIL, message=message)
            raise PermanentFailureException(message)

    def notify_uplift_success(
        self,
        repo_label: str,
        job_url: str,
        recipient_email: str,
        created_revision_ids: list[int],
        requested_revision_ids: list[int],
        ai_change_revision_ids: list[int],
    ) -> None:
        """Send an uplift success notification email.

        `ai_change_revision_ids` are the created revisions whose AI change needs
        approval, which the email asks the requester to get.
        """
        self.call_task(
            send_uplift_success_email,
            recipient_email,
            repo_label,
            job_url,
            created_revision_ids,
            requested_revision_ids,
            ai_change_revision_ids,
        )

    def notify_uplift_failure(
        self,
        job: UpliftJob,
        repo_label: str,
        job_url: str,
        recipient_email: str,
        requested_revision_ids: list[int],
    ) -> None:
        """Send an uplift failure notification email.

        Args:
            job: The uplift job that failed.
            repo_label: Human-readable repository name.
            job_url: URL to view job details.
            recipient_email: Email address to send notification to.
            reason: Error message describing the failure.
            requested_revision_ids: List of Phabricator revision IDs that were being uplifted.
        """
        self.call_task(
            send_uplift_failure_email,
            recipient_email,
            repo_label,
            job_url,
            job.error,
            requested_revision_ids,
        )

    def create_uplift_revisions(
        self, job: UpliftJob, api_key: str, base_revision: str
    ) -> dict:
        """Create Phabricator uplift revisions using `moz-phab uplift`."""
        env = os.environ.copy()
        env["MOZPHAB_PHABRICATOR_API_TOKEN"] = api_key

        with tempfile.NamedTemporaryFile(
            encoding="utf-8", mode="w+", suffix="json"
        ) as f_output:
            self.run_moz_phab_uplift(job, base_revision, env, f_output.name)

            f_output.seek(0)

            try:
                return json.load(f_output)
            except json.JSONDecodeError as exc:
                message = (
                    "`moz-phab uplift` may have produced revisions on Phabricator but "
                    "failed while returning results. Please check Phabricator for any "
                    "new revisions."
                )
                logger.exception(
                    message,
                    extra={
                        "moz_phab_json_error": exc.msg,
                        "moz_phab_json_position": exc.pos,
                        "moz_phab_json_raw": exc.doc,
                    },
                )
                job.transition_status(JobAction.FAIL, message=message)
                raise PermanentFailureException(message) from exc

    def run_moz_phab_uplift(
        self,
        job: UpliftJob,
        base_revision: str,
        env: dict[str, str],
        output_path: str,
    ) -> None:
        """Invoke `moz-phab uplift` for the given job and capture the output."""
        target_repo = job.target_repo
        resolution = job.hackbot_resolution
        with tempfile.NamedTemporaryFile(
            encoding="utf-8", mode="w+", suffix=".diff"
        ) as conflict_diff_file:
            conflict_diff_file.write(resolution.conflict_diff if resolution else "")
            conflict_diff_file.flush()

            self.invoke_moz_phab_uplift(
                job,
                [
                    "moz-phab",
                    "uplift",
                    # Use `--yes` to avoid confirmation prompts.
                    "--yes",
                    # Use `--no-rebase` as Lando has already applied
                    # patches to the tip of the target train.
                    "--no-rebase",
                    "--output-file",
                    output_path,
                    *self.moz_phab_merge_conflict_args(
                        job, conflict_diff_file.name, base_revision
                    ),
                    "--train",
                    target_repo.short_name,
                    base_revision,
                    "HEAD",
                ],
                env,
            )

    def moz_phab_merge_conflict_args(
        self, job: UpliftJob, conflict_diff_path: str, base_revision: str
    ) -> list[str]:
        """Return the `moz-phab uplift` arguments that post the job's merge conflict.

        `moz-phab` posts the conflicted tree at `conflict_diff_path` as the first
        diff of the conflicting revision's uplift, before Hackbot's resolution, so
        the two can be compared on Phabricator.
        """
        resolution = job.hackbot_resolution
        if not resolution or not resolution.patch or not resolution.conflict_diff:
            return []

        resolved_commits = GitSCM(job.target_repo.system_path).describe_local_changes(
            base_cset=base_revision
        )
        conflict_index = resolution.conflict_revision_index
        if conflict_index is None or len(resolved_commits) != job.revisions.count():
            logger.warning(
                "Not posting the merge conflict, as Hackbot's commits don't match "
                "the job's revisions.",
                extra={"job_id": job.id, "conflict_index": conflict_index},
            )
            return []

        return [
            "--merge-conflict",
            conflict_diff_path,
            "--merge-conflict-commit",
            resolved_commits[conflict_index].hash,
        ]

    def invoke_moz_phab_uplift(
        self, job: UpliftJob, command: list[str], env: dict[str, str]
    ) -> None:
        """Run a `moz-phab uplift` command, failing the job if it errors."""
        target_repo = job.target_repo
        try:
            subprocess.run(
                command,
                capture_output=True,
                check=True,
                cwd=target_repo.system_path,
                encoding="utf-8",
                env=env,
            )
        except subprocess.CalledProcessError as exc:
            message = "`moz-phab uplift` did not complete successfully."
            logger.exception(
                message,
                extra={
                    "returncode": exc.returncode,
                    "command": exc.cmd,
                    "stdout": exc.stdout or "",
                    "stderr": exc.stderr or "",
                },
            )
            job.transition_status(JobAction.FAIL, message=message)
            raise PermanentFailureException(message) from exc

    def create_uplift_try_push(
        self,
        target_commit_hash: str,
        repo_scm_type: str,
        job: UpliftJob,
        scm: GitSCM,
        new_commits: Iterable[CommitData],
    ) -> LandingJob:
        """Create a Try `LandingJob` for the commits landed by an uplift job."""
        patch_helpers = list(scm.get_patch_helpers_for_commits(new_commits))
        error, status_code = check_bug_references(patch_helpers)
        if status_code in (401, 403, 404):
            raise SecurityBugReferenceException(
                f"Skipping try push for uplift job:\n{', '.join(error)}"
            )
        elif error:
            raise ValueError(", ".join(error))

        try_repo = Repo.objects.get(name="try")

        if try_repo.scm_type != repo_scm_type:
            try:
                mapping_repo = get_commit_map(
                    try_repo.scm_type, try_repo.name, repo_scm_type
                )
            except ValueError:
                logger.exception(
                    "CommitMap not found",
                    extra={"job_id": job.id},
                )
                raise
            try:
                target_commit_hash = get_commit_hash(
                    mapping_repo, target_commit_hash, try_repo.scm_type
                )
            except ValueError:
                logger.exception(
                    "Error converting SCM commit IDs",
                    extra={"job_id": job.id},
                )
                raise

        with transaction.atomic():
            revisions = [
                self.create_revisions_from_patch_helper(patch_helper)
                for patch_helper in patch_helpers
            ]
            try_revision = self.create_try_revision(job.requester_email)
            revisions.append(try_revision)
            try_job = LandingJob.objects.create(
                target_repo=try_repo,
                requester_email=job.requester_email,
                target_commit_hash=target_commit_hash,
                status=JobStatus.SUBMITTED,
            )
            add_revisions_to_job(revisions, try_job)
            try_job.save()
        return try_job

    def create_try_diff_from_json(self) -> str:
        try_config_path = (
            settings.BASE_DIR / "api" / "legacy" / "workers" / "try_task_config.json"
        )
        config_contents = try_config_path.read_text()
        config_lines = config_contents.splitlines()
        diff_header_lines = [
            "diff --git a/try_task_config.json b/try_task_config.json",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/try_task_config.json",
            f"@@ -0,0 +1,{len(config_lines)} @@",
        ]
        added_lines = [f"+{line}" for line in config_lines]
        raw_diff = "\n".join(diff_header_lines + added_lines) + "\n"
        return raw_diff

    def create_try_revision(self, requester_email: str) -> Revision:
        """Build the `Revision` carrying the `try_task_config.json` change."""
        try_patch_data = {
            "author_name": "Lando",
            "author_email": requester_email,
            "commit_message": "try_task_config",
            "timestamp": str(int(time.time())),
        }
        raw_diff = self.create_try_diff_from_json()
        return Revision.new_from_patch(raw_diff=raw_diff, patch_data=try_patch_data)

    def create_revisions_from_patch_helper(self, patch_helper: PatchHelper) -> Revision:
        """Build a `Revision` from a single landed commit's `PatchHelper`."""
        author_name, author_email = patch_helper.parse_author_information()
        timestamp = patch_helper.get_timestamp()
        commit_message = patch_helper.get_commit_description()
        diff = patch_helper.get_diff()
        patch_data = {
            "author_name": author_name,
            "author_email": author_email,
            "commit_message": commit_message,
            "timestamp": timestamp,
        }
        return Revision.new_from_patch(raw_diff=diff, patch_data=patch_data)
