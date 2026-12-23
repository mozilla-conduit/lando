import json
from dataclasses import dataclass
from typing import Any

from django.contrib.auth.models import User
from django.db import models

from lando.main.models import BaseModel
from lando.main.models.jobs import BaseJob, JobStatus
from lando.main.models.revision import Revision
from lando.utils.hackbot import UpliftResult

# Yes/No constants for re-use in `TextChoices`, since `Enum`
# can't be subclassed.
YES = "yes", "Yes"
NO = "no", "No"


class YesNoChoices(models.TextChoices):
    """A yes/no choice selection."""

    YES = YES
    NO = NO


class YesNoUnknownChoices(models.TextChoices):
    """A yes/no/unknown choice selection."""

    YES = YES
    NO = NO
    UNKNOWN = "unknown", "Unknown"


class LowMediumHighChoices(models.TextChoices):
    """A low/medium/high choice selection."""

    LOW = "low", "Low"
    MEDIUM = "medium", "Medium"
    HIGH = "high", "High"


class UpliftTargetSelectionMethod(models.TextChoices):
    """How the uplift target repositories were selected at submission time."""

    # The user chose a Firefox version in the Vue widget, which resolved to the
    # target train(s). The train checkboxes may have been adjusted afterwards.
    WIDGET_VERSION = "widget_version", "Widget (version)"

    # The Vue widget loaded, but the user checked the target train(s) directly
    # without ever choosing a Firefox version.
    WIDGET_MANUAL = "widget_manual", "Widget (manual)"

    # The server-rendered checkboxes were used directly, e.g. with JavaScript
    # disabled or when the widget failed to load.
    SERVER_RENDERED = "server_rendered", "Server-rendered"


@dataclass(frozen=True, slots=True)
class UpliftAssessmentAnswer:
    """A single question from the uplift assessment form and its answer."""

    # The question, worded as it appears on the form.
    label: str

    # The answer, resolved to its human-readable form for choice fields.
    value: str


class UpliftAssessment(BaseModel):
    """Represents the responses to the uplift request form."""

    # Fields to include in conduit JSON output, mapped to their display labels.
    CONDUIT_FIELDS = {
        "user_impact": "User impact if declined/Reason for urgency",
        "covered_by_testing": "Code covered by automated testing?",
        "fix_verified_in_nightly": "Fix verified in Nightly?",
        "needs_manual_qe_testing": "Needs manual QE testing?",
        "qe_testing_reproduction_steps": "Steps to reproduce for manual QE testing",
        "risk_associated_with_patch": "Risk associated with taking this patch",
        "risk_level_explanation": "Explanation of risk level",
        "has_string_changes": "String changes made/needed?",
        "string_changes": "String changes details",
        "is_android_affected": "Is Android affected?",
    }

    # Fields of `CONDUIT_FIELDS` exported by their label, "Yes" or "No", rather
    # than by their stored value, which is a boolean.
    CONDUIT_DISPLAYED_FIELDS = ("has_string_changes",)

    # User who submitted the form.
    user = models.ForeignKey(User, on_delete=models.DO_NOTHING)

    # Bugzilla bug the assessment covers, read from the Phabricator
    # `bugzilla.bug-id` field of the revision it was created against. Uplifts
    # always reference a bug, so this is only null on rows that predate the
    # field.
    bug_id = models.IntegerField(blank=True, null=True, db_index=True)

    user_impact = models.TextField(blank=False)

    covered_by_testing = models.CharField(
        blank=False,
        choices=YesNoUnknownChoices.choices,
        max_length=8,
        default=YesNoUnknownChoices.YES,
    )

    fix_verified_in_nightly = models.CharField(
        blank=False,
        choices=YesNoChoices.choices,
        max_length=3,
        default=YesNoChoices.YES,
    )

    needs_manual_qe_testing = models.CharField(
        blank=False,
        choices=YesNoChoices.choices,
        max_length=3,
        default=YesNoChoices.YES,
    )

    qe_testing_reproduction_steps = models.TextField(blank=True)

    risk_associated_with_patch = models.CharField(
        blank=False,
        choices=LowMediumHighChoices.choices,
        max_length=6,
        default=LowMediumHighChoices.LOW,
    )

    risk_level_explanation = models.TextField(blank=False)

    # Whether string changes were made or are needed. It is `None` on the
    # assessments from before the question had a Yes/No answer, whose free-text
    # answer is in `string_changes`; the form requires it on any new assessment.
    has_string_changes = models.BooleanField(blank=True, null=True, default=None)

    # Details of the string changes. On assessments with no `has_string_changes`,
    # this is the whole answer to the question.
    string_changes = models.TextField(blank=True)

    is_android_affected = models.CharField(
        blank=False,
        choices=YesNoUnknownChoices.choices,
        max_length=8,
        default=YesNoUnknownChoices.YES,
    )

    @classmethod
    def visible_on_revision(
        cls, bug_id: int | None, revision_id: int
    ) -> models.QuerySet:
        """Return the uplift assessments a revision's page should display.

        That is every assessment on the revision's bug, plus those the revision
        reaches directly, which is how assessments from before `bug_id` existed
        stay visible.
        """
        reachable = models.Q(revisions__revision_id=revision_id) | models.Q(
            uplift_submission__requested_revision_ids__contains=[revision_id]
        )

        # A revision an uplift job created also reaches the assessment behind it.
        reachable |= models.Q(
            uplift_submission__uplift_jobs__created_revision_ids__contains=[revision_id]
        )

        if bug_id is not None:
            reachable |= models.Q(bug_id=bug_id)

        return (
            cls.objects.filter(reachable)
            .select_related("user")
            .prefetch_related("revisions")
            .order_by("created_at")
            .distinct()
        )

    @classmethod
    def for_bug(cls, bug_id: int) -> models.QuerySet:
        """Return every uplift assessment filed against the given bug, whoever wrote it."""
        return (
            cls.objects.filter(bug_id=bug_id)
            .select_related("user")
            .prefetch_related("revisions")
            .order_by("created_at")
        )

    @classmethod
    def selectable_for_bug(cls, bug_id: int, user: User) -> models.QuerySet:
        """Return the assessments a user may attach to revisions on the given bug.

        That is every assessment filed against the bug, plus the user's own from
        before `bug_id` existed, which have no bug to match yet.
        """
        return cls.objects.filter(
            models.Q(bug_id=bug_id) | models.Q(bug_id__isnull=True, user=user)
        )

    def requested_revision_ids(self) -> list[int]:
        """Return the revisions an uplift was requested for, oldest request first."""
        requested = []

        # Sort in memory so a prefetched relation does not issue another query.
        for submission in sorted(
            self.uplift_submission.all(), key=lambda submission: submission.created_at
        ):
            for revision_id in submission.requested_revision_ids:
                if revision_id not in requested:
                    requested.append(revision_id)

        return requested

    def get_has_string_changes_display(self) -> str:
        """Return the answer to the string changes question, as `get_FOO_display` would.

        That is "Yes" or "No", or for an assessment from before the question had
        a Yes/No answer, the free text that was entered instead.
        """
        if self.has_string_changes is None:
            return self.string_changes

        return "Yes" if self.has_string_changes else "No"

    def answer(self, name: str, *, display: bool) -> str:
        """Return the answer to the question stored in the field `name`.

        With `display`, a field with a `get_<field>_display` method answers with the
        human-readable label it returns. Otherwise only the fields in
        `CONDUIT_DISPLAYED_FIELDS` do, and the rest answer with their stored value.
        """
        get_display = getattr(self, f"get_{name}_display", None)

        if get_display and (display or name in self.CONDUIT_DISPLAYED_FIELDS):
            return get_display()

        return getattr(self, name)

    def display_answers(self) -> list[UpliftAssessmentAnswer]:
        """Return every question on the form with its answer, for display."""
        return [
            UpliftAssessmentAnswer(label=label, value=self.answer(name, display=True))
            for name, label in self.CONDUIT_FIELDS.items()
            # Without a Yes/No answer, the question's answer is the details already.
            if not (name == "string_changes" and self.has_string_changes is None)
        ]

    def to_conduit_json(self) -> dict[str, Any]:
        """Return the assessment in Conduit API JSON format."""
        return {
            label: self.answer(name, display=False)
            for name, label in self.CONDUIT_FIELDS.items()
        }

    def to_conduit_json_str(self) -> str:
        """Return the assessment as a Conduit API JSON string."""
        return json.dumps(self.to_conduit_json())


class UpliftRevision(BaseModel):
    """Link an uplift request form to a revision."""

    assessment = models.ForeignKey(
        UpliftAssessment, on_delete=models.CASCADE, related_name="revisions"
    )

    # Phabricator revision ID, ie `1234` for `D1234`.
    revision_id = models.IntegerField(blank=True, null=True, unique=True)

    class Meta:
        unique_together = ("assessment", "revision_id")

    @classmethod
    def link_revision_to_assessment(
        cls, revision_id: int, assessment: UpliftAssessment
    ) -> tuple["UpliftRevision", bool]:
        """Link a revision to an assessment, creating or updating the record.

        Returns a tuple of the `UpliftRevision` instance and a boolean
        indicating whether a new record was created (`True`) or an
        existing one was updated (`False`).
        """
        return cls.objects.update_or_create(
            revision_id=revision_id,
            defaults={"assessment": assessment},
        )


class UpliftSubmission(BaseModel):
    """Represents a single uplift submission.

    Ties together all associated uplift jobs and the uplift request assessment form.
    """

    # User who requested the uplift.
    requested_by = models.ForeignKey(User, on_delete=models.DO_NOTHING)

    # The revision Phabricator IDs to be uplifted.
    requested_revision_ids = models.JSONField(default=list)

    assessment = models.ForeignKey(
        UpliftAssessment,
        on_delete=models.PROTECT,
        related_name="uplift_submission",
    )

    # Records how the uplift target repositories were selected, distinguishing
    # the Vue widget from the server-rendered checkbox fallback.
    target_selection_method = models.CharField(
        max_length=20,
        choices=UpliftTargetSelectionMethod.choices,
        default=UpliftTargetSelectionMethod.SERVER_RENDERED,
    )

    # Whether a merge conflict should be handed to Hackbot to resolve, rather
    # than failing the job.
    resolve_conflicts_with_ai = models.BooleanField(default=False)


class RevisionUpliftJob(BaseModel):
    """Through model to map revisions to uplift jobs."""

    uplift_job = models.ForeignKey("UpliftJob", on_delete=models.SET_NULL, null=True)
    revision = models.ForeignKey(Revision, on_delete=models.SET_NULL, null=True)
    index = models.IntegerField(null=True, blank=True)


class UpliftJob(BaseJob):
    """Represents an uplift job against a single train.

    Most of the data is derived from `BaseJob`, with the extra content residing in
    the associated `UpliftSubmission`.
    """

    type: str = "Uplift"

    details_view_name: str = "uplift-jobs-page"

    # Phabricator uplift revision IDs as an ordered list of integers.
    # Example: If D1->D2->D3 is requested for uplift to beta, which
    # creates revisions D4->D5->D6, this field will be set to
    # `[4, 5, 6]`.
    created_revision_ids = models.JSONField(default=list, blank=True)

    # Error details in a dictionary format, listing failed merges, etc...
    # E.g. {
    #    "failed_paths": [{"path": "...", "url": "..."}],
    #    "rejects_paths": [{"path": "...", "content": "..."}]
    # }
    error_breakdown = models.JSONField(null=True, blank=True, default=dict)

    submission = models.ForeignKey(
        UpliftSubmission, on_delete=models.DO_NOTHING, related_name="uplift_jobs"
    )

    # Unsorted references to the `Revision` objects the job will use
    # to apply the uplift request to the target.
    unsorted_revisions = models.ManyToManyField(
        Revision, through=RevisionUpliftJob, related_name="uplift_jobs"
    )

    def add_revisions(self, revisions: list[Revision]):
        """Associate a list of revisions with job."""
        for revision in revisions:
            self.unsorted_revisions.add(revision)

    def sort_revisions(self, revisions: list[Revision]):
        """Sort the associated revisions based on provided list."""
        if len(revisions) != len(self.unsorted_revisions.all()):
            raise ValueError("List of revisions does not match associated revisions")

        # Update association table records with correct index values.
        for index, revision in enumerate(revisions):
            RevisionUpliftJob.objects.filter(revision=revision, uplift_job=self).update(
                index=index
            )

    @property
    def revisions(self) -> models.QuerySet:
        """Return and ordered list of revisions for this job."""
        return self.unsorted_revisions.all().order_by("revisionupliftjob__index")

    def phabricator_revision_ids(self) -> set[int]:
        """Return the IDs of every Phabricator revision this job references.

        Includes the requested revisions and the uplift revisions created from them.
        """
        revision_ids = super().phabricator_revision_ids()
        revision_ids.update(self.submission.requested_revision_ids)
        revision_ids.update(self.created_revision_ids)
        return revision_ids

    @property
    def hackbot_resolution(self) -> HackbotResolution | None:
        """Return the latest Hackbot resolution of this job's merge conflict, if any."""
        return self.hackbot_resolutions.order_by("-created_at", "-id").first()

    @property
    def has_hackbot_resolution(self) -> bool:
        """Return `True` when Hackbot has resolved this job's merge conflict."""
        resolution = self.hackbot_resolution
        return resolution is not None and bool(resolution.patch)

    @property
    def has_created_revisions(self) -> bool:
        """Return True when the job landed and recorded created revisions."""
        try:
            status = JobStatus(self.status)
        except ValueError:
            return False
        return status == JobStatus.LANDED and bool(self.created_revision_ids)


class HackbotResolution(BaseModel):
    """A Hackbot run resolving an uplift job's merge conflict, and what came of it.

    A job waiting on Hackbot waits on its latest resolution, and a retried job keeps
    one resolution per attempt.
    """

    # The uplift job whose merge conflict Hackbot is resolving.
    job = models.ForeignKey(
        UpliftJob, on_delete=models.CASCADE, related_name="hackbot_resolutions"
    )

    # The job's revision whose patch conflicted.
    conflict_revision = models.ForeignKey(
        Revision, on_delete=models.CASCADE, related_name="+"
    )

    # The target train commit the uplift was applied onto when it conflicted,
    # which pins the commit Hackbot resolves the conflict against.
    base_commit = models.CharField(max_length=40)

    # The conflicted tree, with conflict markers, as a unified diff against the
    # commit the conflicting revision was applied onto: `base_commit` plus any
    # earlier revisions of the job, kept to compare with Hackbot's resolution.
    conflict_diff = models.TextField(blank=True, default="")

    # The Hackbot run resolving the conflict.
    run_id = models.UUIDField(unique=True)

    # The `findings` Hackbot reported for the run, an `UpliftResult`.
    findings = models.JSONField(blank=True, default=dict)

    # The `git format-patch` mbox Hackbot produced with the conflict resolved.
    patch = models.TextField(blank=True, default="")

    # How Hackbot's resolution changed the conflicted tree, as a unified diff from
    # the tree with conflict markers to the resolved one.
    resolution_diff = models.TextField(blank=True, default="")

    # The uplift revisions that may hold the resolution, which need approval before
    # they can land: the conflicting revision's uplift and every one after it.
    uplift_revision_ids = models.JSONField(blank=True, default=list)

    def __str__(self) -> str:
        return f"HackbotResolution {self.id} of {self.job} [{self.run_id}]"

    @property
    def result(self) -> UpliftResult:
        """Return the findings Hackbot reported, parsed."""
        return UpliftResult.from_json(self.findings)

    @property
    def conflict_revision_index(self) -> int | None:
        """Return the position of the conflicting revision in the job's revisions."""
        for index, revision in enumerate(self.job.revisions):
            if revision.id == self.conflict_revision_id:
                return index
        return None
