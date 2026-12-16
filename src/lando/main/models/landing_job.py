import datetime
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import models, transaction
from django.db.models import F, Q, QuerySet
from mots.config import FileConfig
from mots.directory import Directory

from lando.main.models.base import BaseModel
from lando.main.models.jobs import BaseJob, JobAction, JobStatus
from lando.main.models.repo import Repo
from lando.main.models.revision import Revision, RevisionLandingJob

logger = logging.getLogger(__name__)


class LandingStrategy(models.TextChoices):
    """How a landing job's patches were applied to the target branch."""

    THREE_WAY = "THREE_WAY", "3-way merge (reconstructed at base and rebased)"
    TWO_WAY = "TWO_WAY", "2-way apply (applied at the target tip)"


class LandingBatch(BaseModel):
    # Minimum priority to start job at in a batch.
    PRIORITY_NAMESPACE = 1000

    def unsubmit_jobs(self) -> list[int]:
        """UNSUBMIT any outstanding jobs that were not processed.

        Unsubmitted jobs are also dissociated from batch."""
        with transaction.atomic():
            remaining_landing_jobs = self.landing_jobs.filter(
                status=JobStatus.SUBMITTED
            )
            job_ids = list(remaining_landing_jobs.values_list("id", flat=True))
            for job in remaining_landing_jobs:
                job.batch_id = None
                job.transition_status(JobAction.UNSUBMIT)
        return job_ids

    def to_dict(self) -> dict[str, Any]:
        landing_jobs = self.landing_jobs.all()
        data = {
            "batch_id": self.id,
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
        return data


class LandingJob(BaseJob):
    """A landing job for Phabricator revisions."""

    type: str = "Landing"

    details_view_name: str = "jobs-page"

    # revision_to_diff_id and revision_order are deprecated and kept for historical reasons.
    revision_to_diff_id = models.JSONField(null=True, blank=True, default=dict)
    revision_order = models.JSONField(null=True, blank=True, default=dict)

    # Error details in a dictionary format, listing failed merges, etc...
    # E.g. {
    #    "failed_paths": [{"path": "...", "url": "..."}],
    #    "rejects_paths": [{"path": "...", "content": "..."}]
    # }
    error_breakdown = models.JSONField(null=True, blank=True, default=dict)

    # JSON array of changeset hashes which replaced reviewed changesets
    # after autoformatting.
    # eg.
    #    ["", ""]
    formatted_replacements = models.JSONField(null=True, blank=True, default=None)

    # How the patches were applied: a 3-way merge (reconstructed at the recorded
    # base and rebased onto the target) or a 2-way apply at the target tip.
    # `None` until the apply step runs. See `LandingWorker.determine_rebase_base`.
    landing_strategy = models.CharField(
        max_length=16,
        choices=LandingStrategy,
        null=True,
        blank=True,
        default=None,
    )

    # Identifier of the published commit which this job should land on top of.
    target_commit_hash = models.TextField(blank=True, default="")

    unsorted_revisions = models.ManyToManyField(
        Revision, through="RevisionLandingJob", related_name="landing_jobs"
    )

    is_pull_request_job = models.BooleanField(default=False, blank=True)

    # NOTE: The handover fields are legacy and are kept for reference only.
    # Reference to the handover repo. A handover repo is a repo that a landing
    # job is handed over to after being processed in a previous state. If this value
    # is set, the job will be processed twice, but pushed once.
    handover_repo = models.ForeignKey(
        Repo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handover_jobs",
    )
    is_handed_over = models.BooleanField(null=True, blank=True)

    batch = models.ForeignKey(
        LandingBatch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="landing_jobs",
        help_text="Groups landing jobs by batch for reference.",
    )

    @property
    def landed_phabricator_revisions(self) -> dict:
        """Return a mapping associating Phabricator revision IDs with the ID of the landed Diff."""
        revision_ids = [revision.id for revision in self.unsorted_revisions.all()]
        revision_landing_jobs = (
            RevisionLandingJob.objects.filter(
                revision__id__in=revision_ids,
                landing_job=self,
            )
            .order_by("index")
            .values_list("revision__revision_id", "diff_id")
        )
        return dict(revision_landing_jobs)

    @property
    def landed_revisions(self) -> dict:
        """Return a mapping associating internal revision IDs with the ID of the landed Diff.

        Note that the concept of a landed Diff is only relevant to Phabricator
        transplants, and may therefore be None for other types of revisions.

        """
        revision_ids = [revision.id for revision in self.unsorted_revisions.all()]
        revision_landing_jobs = (
            RevisionLandingJob.objects.filter(
                revision__id__in=revision_ids,
                landing_job=self,
            )
            .order_by("index")
            .values_list("revision_id", "diff_id")
        )
        return dict(revision_landing_jobs)

    @property
    def serialized_landing_path(self) -> list[dict]:
        """Return landing path based on associated revisions or legacy fields.

        If the first revision in the list has a Phabricator revision ID, the whole stack
        is assumed to be a Phabricator stack, and those IDs are returned. Otherwise,
        internal IDs are returned as the revision_id.
        """
        if not self.unsorted_revisions:
            # Legacy revisions.
            return [
                {"revision_id": "D{}".format(r), "diff_id": self.revision_to_diff_id[r]}
                for r in self.revision_order
            ]

        if self.has_phabricator_revisions:
            return [
                {
                    "revision_id": "D{}".format(revision_id),
                    "diff_id": diff_id,
                }
                for revision_id, diff_id in self.landed_phabricator_revisions.items()
            ]

        return [
            {
                "revision_id": "{}".format(revision_id),
                "diff_id": diff_id,
            }
            for revision_id, diff_id in self.landed_revisions.items()
        ]

    @property
    def has_phabricator_revisions(self) -> bool:
        """Indicate if this job has Phabricator revisions by checking the first in the stack."""
        return self.unsorted_revisions.first().is_phabricator_revision

    @property
    def human_friendly_identifier(self) -> str:
        """Human-readable representation of the branch head.

        Returns a Phabricator revision ID if the revisions are associated with a Phabricator
        repo, otherwise the first line of the commit message.
        """
        if not self.unsorted_revisions.exists():
            raise ValueError(
                "Job must be associated with a revision to have a relevant identifier."
            )

        head = self.unsorted_revisions.order_by("id").first()
        if head.revision_id:
            # Return the Phabricator identifier if the head revision has one.
            return f"D{head.revision_id}"

        # If there is no Phabricator identifier, return the first line of the
        # non-try-syntax commit's message for the patch.
        if self.unsorted_revisions.count() > 1:
            head = self.unsorted_revisions.order_by("-id")[1]

        commit_message = head.patch_data.get("commit_message")
        if commit_message:
            return f"try push with tip commit '{commit_message.splitlines()[0]}'"

        # Return a placeholder in the event neither exists.
        return "unknown"

    @classmethod
    def revisions_query(cls, revisions: Iterable[int | str]) -> QuerySet:
        """Return all landing jobs associated with a given list of revision IDs."""
        revision_ids = [int(r) for r in revisions]
        return cls.objects.filter(
            unsorted_revisions__revision_id__in=revision_ids
        ).distinct()

    def to_dict(self) -> dict[str, Any]:
        job_dict = super().to_dict()
        job_dict["revisions"] = [
            {
                "author_email": r.author_email,
                "author_name": r.author_name,
                "commit_message": r.commit_message,
                "url": r.url(),
            }
            for r in self.revisions
        ]
        job_dict["url"] = f"{settings.SITE_URL}/landings/{self.id}"

        return job_dict

    @classmethod
    def job_queue_query(
        cls,
        repositories: Iterable[str] | None = None,
        grace_seconds: int = settings.LANDING_WORKER_DEFAULT_GRACE_SECONDS,
        **kwargs,
    ) -> QuerySet:
        """Return a query which selects the queued jobs.

        Args:
            repositories (iterable): A list of repository names to use when filtering
                the landing job search query.
            grace_seconds (int): Ignore landing jobs that were submitted after this
                many seconds ago.
        """
        q = super().job_queue_query()

        if repositories:
            q = q.filter(
                Q(target_repo__in=repositories) | Q(handover_repo__in=repositories)
            )
        if grace_seconds:
            now = datetime.datetime.now(datetime.timezone.utc)
            grace_cutoff = now - datetime.timedelta(seconds=grace_seconds)
            q = q.filter(created_at__lt=grace_cutoff)

        return q

    def add_revisions(self, revisions: list[Revision]):
        """Associate a list of revisions with job."""
        for revision in revisions:
            self.unsorted_revisions.add(revision)

    def sort_revisions(self, revisions: list[Revision]):
        """Sort the associated revisions based on provided list."""
        if len(revisions) != self.unsorted_revisions.count():
            raise ValueError("List of revisions does not match associated revisions")

        # Update association table records with correct index values.
        indexes = {revision.id: index for index, revision in enumerate(revisions)}
        associations = [
            association
            for association in RevisionLandingJob.objects.filter(landing_job=self)
            if association.revision_id in indexes
        ]
        for association in associations:
            association.index = indexes[association.revision_id]
        RevisionLandingJob.objects.bulk_update(associations, ["index"])

    @property
    def revisions(self) -> QuerySet:
        return self.unsorted_revisions.all().order_by("revisionlandingjob__index")

    def set_landed_revision_diffs(self):
        """Assign diff_ids, if available, to each association row."""
        # Update association table records with current diff_id values.
        associations = list(
            RevisionLandingJob.objects.filter(
                landing_job=self, revision__isnull=False
            ).annotate(current_diff_id=F("revision__diff_id"))
        )
        for association in associations:
            association.diff_id = association.current_diff_id
        RevisionLandingJob.objects.bulk_update(associations, ["diff_id"])

    def set_landed_commit_ids(self):
        """Assign `commit_id`, if available, to each association row."""
        for revision in self.unsorted_revisions.all():
            RevisionLandingJob.objects.filter(
                revision=revision, landing_job=self
            ).update(commit_id=revision.commit_id)

    def set_landed_reviewers(self, path: Path):
        """Set approving peers and owners at time of landing."""
        directory = Directory(FileConfig(path))
        for revision in self.unsorted_revisions.all():
            approved_by = revision.data.get("approved_by")
            if not approved_by:
                continue

            if "peers_and_owners" not in revision.data:
                revision.data["peers_and_owners"] = []

            for reviewer in approved_by:
                if (
                    reviewer in directory.peers_and_owners
                    and reviewer not in revision.data["peers_and_owners"]
                ):
                    revision.data["peers_and_owners"].append(reviewer)

            revision.save()


def add_job_with_revisions(
    revisions: list[Revision],
    **params,
) -> LandingJob:
    """Creates a new job and associates provided revisions with it."""
    job = LandingJob(**params)
    # We need to save the job prior to adding revisions, so the PKs can be linked.
    job.save()
    add_revisions_to_job(revisions, job)
    job.save()
    return job


def add_revisions_to_job(revisions: list[Revision], job: LandingJob):
    """Given an existing job, add and sort provided revisions."""
    job.add_revisions(revisions)
    job.sort_revisions(revisions)


def get_jobs_for_pull(target_repo: Repo, pull_number: int) -> QuerySet[LandingJob]:
    """Given a target repo and a pull number, return all landing jobs."""
    revisions = Revision.objects.filter(
        landing_jobs__target_repo=target_repo,
        pull_number=pull_number,
    )
    return LandingJob.objects.filter(unsorted_revisions__in=revisions).order_by(
        "-created_at"
    )


class AutoformatChange(BaseModel):
    """Record of autoformatting changes applied to a commit during landing."""

    landing_job = models.ForeignKey(
        "LandingJob",
        on_delete=models.SET_NULL,
        null=True,
        related_name="autoformat_changes",
    )

    # Commit SHA where autoformatting was applied (amended or new commit).
    commit_sha = models.CharField(max_length=40)

    # File paths modified by autoformatting.
    changed_files = models.JSONField(default=list)

    # Unified diff of the autoformatting changes.
    diff = models.TextField(blank=True, default="")
