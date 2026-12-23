from datetime import datetime
from typing import Callable, Self, override

from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.db.models import Exists, Model, OuterRef, QuerySet, TextChoices
from django.db.models import Field as DbField
from django.forms import CheckboxSelectMultiple, MultipleChoiceField
from django.forms import Field as FormField
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy

from lando.main.models import (
    AutoformatChange,
    BaseJob,
    CommitMap,
    ConfigurationVariable,
    LandingBatch,
    LandingJob,
    Profile,
    Repo,
    Revision,
    RevisionLandingJob,
    RevisionUpliftJob,
    UpliftAssessment,
    UpliftJob,
    UpliftRevision,
    UpliftSubmission,
    Worker,
)
from lando.main.models.uplift import HackbotResolution

admin.site.site_title = gettext_lazy("Lando Admin")
admin.site.site_header = gettext_lazy("Lando Administration")
admin.site.index_title = gettext_lazy("Lando administration")


class ArrayFieldMultipleChoiceField(MultipleChoiceField):
    """Custom MultipleChoiceField adapter for ArrayField."""

    def __init__(self, **kwargs):
        # Remove ArrayField-specific arguments that MultipleChoiceField doesn't accept.
        del kwargs["base_field"]
        del kwargs["max_length"]
        super().__init__(**kwargs)


class ReadOnlyModelAdmin(admin.ModelAdmin):
    """A base ModelAdmin class for models which should never be edited."""

    def has_add_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid addition of any object from the admin interface."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid change of any object from the admin interface."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid deletion of any object from the admin interface."""
        return False


class ReadOnlyInline(admin.TabularInline):
    """
    A Tabular Inline that supports a readonly_fields to disallow editing linked models.

    The `_target_object` *string* property needs to be set on child classes whose
    `readonly_fields` live on a linked model, so those fields are automatically
    discovered. This string should be the name of the attribute on the `model` class that
    contains the link. Inlines whose `readonly_fields` are all concrete fields of `model`
    can leave it unset.

    """

    _target_object: str | None = None

    extra = 0
    can_add = False
    can_change = False
    can_delete = False
    show_change_link = False

    @classmethod
    def _field_getter_factory(cls, field_name: str) -> Callable:
        """Programatically add getters for all readonly fields which don't have one.

        [0] https://forum.djangoproject.com/t/show-all-the-fields-in-inline-of-the-many-to-many-model-instead-of-a-simple-dropdown/28062/7
        """

        def getter(self: Self) -> object:
            return getattr(getattr(self, cls._target_object), field_name)

        getter.__name__ = field_name

        return getter

    def __init__(self, *args, **kwargs):
        if self._target_object:
            for field_name in self.readonly_fields:
                if not hasattr(self, field_name):
                    setattr(self, field_name, self._field_getter_factory(field_name))
        super().__init__(*args, **kwargs)

    def has_add_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid addition of any pushlog object from the admin interface."""
        return self.can_add

    def has_change_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid change of any pushlog object from the admin interface."""
        return self.can_change

    def has_delete_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        """Forbid deletion of any pushlog object from the admin interface."""
        return self.can_delete


class RepoWorkersInline(ReadOnlyInline):
    model = Worker.applicable_repos.through
    _target_object = "worker"


class WorkerReposInline(ReadOnlyInline):
    model = Repo.worker_set.through
    _target_object = "repo"


class RevisionLandingJobInline(admin.TabularInline):
    model = RevisionLandingJob
    fields = ("revision", "commit_id")
    raw_id_fields = ("revision",)


class RevisionUpliftJobInline(admin.TabularInline):
    model = RevisionUpliftJob
    fields = ("index", "revision")
    readonly_fields = ("index", "revision")
    extra = 0
    ordering = ("index",)
    raw_id_fields = ("revision",)


class JobAdmin(admin.ModelAdmin):
    """A base admin class for jobs."""

    list_display = (
        "id",
        "status",
        "target_repo__name",
        "created_at",
        "requester_email",
        "duration_seconds",
    )
    list_filter = ("target_repo__name", "created_at")
    readonly_fields = (
        "attempts",
        "duration_seconds",
        "error",
        "landed_commit_id",
        "requester_email",
        "created_at",
        "updated_at",
    )
    search_fields = ("requester_email", "landed_commit_id")

    def view_on_site(self, instance: BaseJob) -> str:
        return instance.path()


class LandingJobAdmin(JobAdmin):
    model = LandingJob

    list_display = (
        "id",
        "revisions",
        "status",
        "is_pull_request_job",
        "target_repo__name",
        "landing_strategy",
        "created_at",
        "requester_email",
        "duration_seconds",
    )
    inlines = (RevisionLandingJobInline,)
    fields = (
        "status",
        "attempts",
        "duration_seconds",
        "error",
        "formatted_replacements",
        "landed_commit_id",
        "priority",
        "requester_email",
        "target_commit_hash",
        "landing_strategy",
        "is_pull_request_job",
        "target_repo",
        "batch",
        "created_at",
        "updated_at",
    )
    readonly_fields = JobAdmin.readonly_fields + (
        "formatted_replacements",
        "is_pull_request_job",
        "landing_strategy",
    )
    search_fields = JobAdmin.search_fields + (
        "unsorted_revisions__revision_id",
        "requester_email",
    )
    list_filter = JobAdmin.list_filter + ("is_pull_request_job", "landing_strategy")

    def revisions(self, instance: LandingJob) -> str:
        """Return a summary of revisions present in a LandingJob

        The summary is the str of the last revision, and a count of all the other
        revisions present in the Landing Job.
        """
        last_revision = instance.unsorted_revisions.order_by("-id").last()
        nrevisions = instance.unsorted_revisions.count()
        summary = "(no revision)"
        if last_revision:
            summary = str(last_revision)
            if (nrevisions := nrevisions - 1) > 0:
                summary = (
                    f"{summary} and {nrevisions} other{'s' if nrevisions > 1 else ''}"
                )

        return summary


class LandingBatchAdmin(admin.ModelAdmin):
    class LandingJobInline(ReadOnlyInline):
        model = LandingJob
        show_change_link = True
        fields = ("id", "status")

    model = LandingBatch
    inlines = [LandingJobInline]
    list_display = ["id", "created_at", "landing_jobs__count"]

    def landing_jobs__count(self, instance: LandingBatch) -> int:
        """Return the count of landing jobs in the batch."""
        return instance.landing_jobs.count()


class UsedHackbotChoices(TextChoices):
    """The choices of `UsedHackbotFilter`."""

    YES = "yes", "Yes"
    NO = "no", "No"


class UsedHackbotFilter(admin.SimpleListFilter):
    """Filter uplift jobs by whether their merge conflict was handed to Hackbot."""

    title = "used Hackbot"
    parameter_name = "used_hackbot"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        return UsedHackbotChoices.choices

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if self.value() == UsedHackbotChoices.YES:
            return queryset.filter(used_hackbot=True)
        if self.value() == UsedHackbotChoices.NO:
            return queryset.filter(used_hackbot=False)
        return queryset


class UpliftJobAdmin(JobAdmin):
    model = UpliftJob
    list_display = (
        "id",
        "revisions_summary",
        "status",
        "used_hackbot",
        "target_repo__name",
        "submission_user",
        "created_at",
        "requester_email",
        "duration_seconds",
    )
    list_filter = (
        "status",
        UsedHackbotFilter,
        "target_repo__name",
        "submission__requested_by",
    )
    inlines = (RevisionUpliftJobInline,)
    fields = (
        "status",
        "attempts",
        "duration_seconds",
        "error",
        "priority",
        "requester_email",
        "submission",
        "target_repo",
        "created_revision_ids",
        "hackbot_resolution_links",
        "landed_commit_id",
        "created_at",
        "updated_at",
    )
    readonly_fields = JobAdmin.readonly_fields + (
        "submission",
        "created_revision_ids",
        "hackbot_resolution_links",
        "created_at",
        "updated_at",
    )
    search_fields = JobAdmin.search_fields + (
        "submission__requested_by__email",
        "unsorted_revisions__revision_id",
        "created_revision_ids",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        """Annotate whether each job used Hackbot, for the list column and filter."""
        return (
            super()
            .get_queryset(request)
            .annotate(
                used_hackbot=Exists(
                    HackbotResolution.objects.filter(job=OuterRef("pk"))
                )
            )
        )

    @admin.display(description="Hackbot", boolean=True, ordering="used_hackbot")
    def used_hackbot(self, instance: UpliftJob) -> bool:
        """Return `True` when the job's merge conflict was handed to Hackbot."""
        return instance.used_hackbot

    @admin.display(description="Hackbot resolutions")
    def hackbot_resolution_links(self, instance: UpliftJob) -> str:
        """Link to each of the job's Hackbot resolutions, latest first."""
        resolutions = instance.hackbot_resolutions.order_by("-created_at", "-id")
        if not resolutions:
            return "-"
        return format_html_join(
            mark_safe("<br>"),
            '<a href="{}">{}</a>',
            (
                (
                    reverse(
                        "admin:main_hackbotresolution_change", args=(resolution.pk,)
                    ),
                    f"Resolution {resolution.pk} (run {resolution.run_id})",
                )
                for resolution in resolutions
            ),
        )

    @admin.display(description="Requester", ordering="submission__requested_by__email")
    def submission_user(self, instance: UpliftJob) -> str:
        """Return the email address of the uplift request submitter."""
        return instance.submission.requested_by.email

    @admin.display(description="Revisions")
    def revisions_summary(self, instance: UpliftJob) -> str:
        """Return a concise description of revisions processed by the job."""
        revisions = list(instance.revisions)
        if not revisions:
            return "(no revision)"
        first = revisions[0]
        remaining = len(revisions) - 1
        summary = str(first)
        if remaining > 0:
            summary = f"{summary} (+{remaining} more)"
        return summary


class RevisionAdmin(admin.ModelAdmin):
    model = Revision
    list_display = (
        "revision",
        "desc",
        "patch_timestamp",
        "author",
        "pull_number",
        "created_at",
        "updated_at",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
    )
    search_fields = ("revision_id",)

    def view_on_site(self, instance: Revision) -> str | None:
        if not instance.revision_id:
            return None
        url = reverse("revisions-page", kwargs={"revision_id": instance.revision_id})
        return url

    def revision(self, instance: Revision) -> str:
        """Return a Phabricator-like revision identifier."""
        idstr = f"{instance.id}"

        if instance.is_phabricator_revision:
            return f"D{instance.revision_id} ({idstr})"

        return idstr

    def patch_timestamp(self, instance: Revision) -> datetime | None:
        """Return a datetime based on the timestamp from the patch data."""
        ts = instance.patch_data.get("timestamp")
        if not isinstance(ts, int):
            return None
        return datetime.fromtimestamp(ts)

    def author(self, instance: Revision) -> str:
        """Return an author string based on information available in the patch data."""
        author_name = instance.patch_data.get("author_name")
        author_email = instance.patch_data.get("author_email")

        author_list = []

        if author_name:
            author_list.append(author_name)

        if author_email:
            author_email = f"<{author_email}>"
            author_list.append(author_email)

        if not author_list:
            return "-"

        return " ".join(author_list)

    def desc(self, instance: Revision) -> str:
        """Return the first line of the commit message in the patch data."""
        return (instance.patch_data.get("commit_message") or "-").splitlines()[0]


class RepoAdmin(admin.ModelAdmin):
    @override
    class form(forms.ModelForm):
        class Meta:
            model = Repo
            fields = "__all__"
            exclude = ("encrypted_gh_hmac_secret",)

        gh_hmac_secret = forms.CharField(
            required=False,
            help_text="Enter a new value that will be encrypted. Enter '-' to clear.",
            widget=forms.TextInput(attrs={"autocomplete": "off"}),
        )

        def save(self, *args, **kwargs) -> Repo:
            gh_hmac_secret = self.cleaned_data.get("gh_hmac_secret", None)
            if gh_hmac_secret == "-":
                self.instance.clear_gh_hmac_secret(save=False)
            elif gh_hmac_secret:
                self.instance.set_gh_hmac_secret(gh_hmac_secret, save=False)
            return super().save(*args, **kwargs)

    class Media:
        # By default, labels in full-width views are limited to a fixed width left
        # column.
        # When rendering multiple checkboxes, like we do for the hooks selection,
        # however, the label for each is in the right column. By default, the
        # fixed-width will still apply, forcing unecessary line breaks that end up using
        # more vertical space.
        # This override returns the width to auto in this situation.
        css = {
            "all": ("css/custom_admin.css",),
        }

    model = Repo
    list_display = (
        "name",
        "scm_type",
        "worker_count",
        "approval_required",
        "url",
        "required_permission",
        "updated_at",
    )
    list_filter = (
        "approval_required",
        "scm_type",
        "is_try",
        "required_permission",
        "required_automation_permission",
    )
    inlines = (RepoWorkersInline,)
    readonly_fields = (
        "gh_hmac_secret_is_set",
        "commit_flags",
        "system_path",
        "scm_type",
        "created_at",
        "updated_at",
    )

    search_fields = ("pull_path", "push_path", "url")

    def formfield_for_dbfield(
        self, db_field: DbField, request: HttpRequest, **kwargs
    ) -> FormField | None:
        if db_field.name == "hooks":
            return db_field.formfield(
                form_class=ArrayFieldMultipleChoiceField,
                widget=CheckboxSelectMultiple,
                choices=Repo.HooksChoices,
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def worker_count(self, instance: Repo) -> int:
        """Return the count of repositories associated to the Worker."""
        return instance.worker_set.count()

    def gh_hmac_secret_is_set(self, instance: Repo) -> bool:
        """Return True if gh_hmac_secret is set."""
        return bool(instance.gh_hmac_secret)


class HackbotResolutionAdmin(ReadOnlyModelAdmin):
    """Show Hackbot's resolutions of uplift merge conflicts, which are never edited."""

    model = HackbotResolution
    list_display = (
        "id",
        "job",
        "job__status",
        "run_id",
        "conflict_revision",
        "created_at",
    )
    list_filter = ("job__status", "job__target_repo__name")
    search_fields = ("run_id", "job__id", "conflict_revision__revision_id")
    # The patch and diffs are shown on the detail page but kept out of
    # `list_display`, since they may be large.
    fields = (
        "job",
        "conflict_revision",
        "run_id",
        "base_commit",
        "findings",
        "uplift_revision_ids",
        "conflict_diff",
        "patch",
        "resolution_diff",
        "created_at",
        "updated_at",
    )


class AutoformatChangeAdmin(admin.ModelAdmin):
    model = AutoformatChange
    list_display = (
        "id",
        "landing_job",
        "commit_sha",
        "created_at",
    )
    list_filter = ("created_at",)
    search_fields = ("commit_sha", "landing_job__id")
    # The `diff` is shown on the detail page but kept out of `list_display`
    # since it may be large.
    readonly_fields = (
        "landing_job",
        "commit_sha",
        "changed_files",
        "diff",
        "created_at",
        "updated_at",
    )


class CommitMapAdmin(admin.ModelAdmin):
    model = CommitMap
    list_display = (
        "git_repo_name",
        "git_hash",
        "hg_hash",
        "created_at",
        "updated_at",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
    )
    list_filter = ("git_repo_name",)
    search_fields = (
        "git_hash",
        "hg_hash",
    )


class ConfigurationVariableAdmin(admin.ModelAdmin):
    model = ConfigurationVariable
    list_display = (
        "key",
        "value",
        "created_at",
        "updated_at",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
    )
    search_fields = (
        "key",
        "value",
    )


class WorkerAdmin(admin.ModelAdmin):
    model = Worker
    list_display = (
        "name",
        "type",
        "scm",
        "repo_count",
        "is_paused",
        "is_stopped",
        "three_way_merge_enabled",
        "updated_at",
    )
    inlines = (WorkerReposInline,)
    readonly_fields = (
        "created_at",
        "updated_at",
    )
    search_fields = ("applicable_repos__name",)

    def repo_count(self, instance: Worker) -> int:
        """Return the count of repositories associated to the Worker."""
        return instance.applicable_repos.count()


class UpliftAssessmentAdmin(admin.ModelAdmin):
    model = UpliftAssessment
    list_display = (
        "id",
        "user_email",
        "risk_associated_with_patch",
        "covered_by_testing",
        "created_at",
        "updated_at",
    )
    list_filter = ("risk_associated_with_patch", "covered_by_testing", "created_at")
    search_fields = (
        "user__email",
        "user_impact",
        "risk_level_explanation",
        "string_changes",
    )
    readonly_fields = ("user", "created_at", "updated_at")

    @admin.display(description="Requester", ordering="user__email")
    def user_email(self, instance: UpliftAssessment) -> str:
        return instance.user.email


class UpliftRevisionAdmin(admin.ModelAdmin):
    model = UpliftRevision
    list_display = (
        "revision_identifier",
        "assessment_user",
        "created_at",
        "updated_at",
    )
    search_fields = ("revision_id", "assessment__user__email")
    readonly_fields = ("assessment", "created_at", "updated_at")

    @admin.display(description="Revision", ordering="revision_id")
    def revision_identifier(self, instance: UpliftRevision) -> str:
        return f"D{instance.revision_id}" if instance.revision_id else "-"

    @admin.display(
        description="Assessment requester", ordering="assessment__user__email"
    )
    def assessment_user(self, instance: UpliftRevision) -> str:
        return instance.assessment.user.email


class UpliftJobInline(admin.TabularInline):
    model = UpliftJob
    fields = ("id", "status", "target_repo", "created_revision_summary", "created_at")
    readonly_fields = (
        "id",
        "status",
        "target_repo",
        "created_revision_summary",
        "created_at",
    )
    extra = 0
    show_change_link = True

    @admin.display(description="Created revisions")
    def created_revision_summary(self, instance: UpliftJob) -> str:
        if not instance.created_revision_ids:
            return "-"
        revisions = [f"D{rev}" for rev in instance.created_revision_ids]
        preview = ", ".join(revisions[:3])
        remaining = len(revisions) - 3
        if remaining > 0:
            preview = f"{preview} (+{remaining} more)"
        return preview


class UpliftSubmissionAdmin(admin.ModelAdmin):
    model = UpliftSubmission
    list_display = (
        "id",
        "user_email",
        "requested_revision_summary",
        "resolve_conflicts_with_ai",
        "job_count",
        "created_at",
        "updated_at",
    )
    list_filter = ("resolve_conflicts_with_ai", "created_at")
    search_fields = ("requested_by__email", "requested_revision_ids")
    readonly_fields = ("created_at", "updated_at")
    inlines = (UpliftJobInline,)

    @admin.display(description="Requester", ordering="requested_by__email")
    def user_email(self, instance: UpliftSubmission) -> str:
        return instance.requested_by.email

    @admin.display(description="Requested revisions")
    def requested_revision_summary(self, instance: UpliftSubmission) -> str:
        revisions = [f"D{rev}" for rev in instance.requested_revision_ids or []]
        if not revisions:
            return "-"
        preview = ", ".join(revisions[:3])
        remaining = len(revisions) - 3
        if remaining > 0:
            preview = f"{preview} (+{remaining} more)"
        return preview

    @admin.display(description="Jobs")
    def job_count(self, instance: UpliftSubmission) -> int:
        return instance.uplift_jobs.count()


class ProfileInline(admin.TabularInline):
    model = Profile
    readonly_fields = (
        "pk",
        "userinfo",
        "phabricator_phid",
        "phabricator_api_key_is_set",
    )

    @staticmethod
    def phabricator_api_key_is_set(instance: Profile) -> bool:
        """Return True if phabricator_api_key is set."""
        return bool(instance.phabricator_api_key)


class CustomUserAdmin(UserAdmin):
    """Customize the default UserAdmin by adding a Profile tabular inline."""

    model = User
    inlines = (ProfileInline,)


admin.site.register(Repo, RepoAdmin)
admin.site.register(LandingJob, LandingJobAdmin)
admin.site.register(UpliftJob, UpliftJobAdmin)
admin.site.register(Revision, RevisionAdmin)
admin.site.register(Worker, WorkerAdmin)
admin.site.register(CommitMap, CommitMapAdmin)
admin.site.register(AutoformatChange, AutoformatChangeAdmin)
admin.site.register(ConfigurationVariable, ConfigurationVariableAdmin)
admin.site.register(UpliftAssessment, UpliftAssessmentAdmin)
admin.site.register(UpliftRevision, UpliftRevisionAdmin)
admin.site.register(UpliftSubmission, UpliftSubmissionAdmin)
admin.site.register(HackbotResolution, HackbotResolutionAdmin)
admin.site.register(Profile, admin.ModelAdmin)
admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)
admin.site.register(LandingBatch, LandingBatchAdmin)
