from typing import Any

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.forms.widgets import RadioSelect

from lando.api.legacy.uplift import is_uplift_resolution_enabled
from lando.api.legacy.validation import REVISION_ID_RE, parse_revision_ids
from lando.main.models import Repo, Revision
from lando.main.models.uplift import (
    UpliftAssessment,
    UpliftTargetSelectionMethod,
    YesNoChoices,
    YesNoUnknownChoices,
)


class TransplantRequestForm(forms.Form):
    landing_path = forms.JSONField(widget=forms.widgets.HiddenInput)
    confirmation_token = forms.CharField(
        widget=forms.widgets.HiddenInput, required=False
    )
    flags = forms.JSONField(widget=forms.widgets.HiddenInput, required=False)
    do_not_submit = forms.BooleanField(required=False)

    # Mailbox fields.
    author_name = forms.CharField(
        required=False, widget=forms.TextInput(attrs={"class": "input"})
    )

    author_email = forms.EmailField(
        required=False,
        widget=forms.TextInput(attrs={"class": "input"}),
    )

    def clean_author_email(self) -> str:
        """Normalize author_email by lower-casing and stripping, then validating the value."""
        value = self.cleaned_data.get("author_email", "").strip().lower()
        if value in settings.DISALLOWED_AUTHOR_EMAILS:
            raise ValidationError("The email provided is not allowed")
        return value

    def clean(self) -> dict[str, Any]:
        """Perform custom validation on mailbox input.

        The author name and email fields are optional, however, if one is provided
        then the other must be provided as well. This is how the mailbox value is
        determined and set in cleaned data at the end of this process.

        """
        cleaned_data = super().clean()

        # If a validation error was raised on one of the fields, it's important to
        # retain those original errors.
        name, email = cleaned_data.get("author_name"), cleaned_data.get("author_email")

        if name and not email:
            self.add_error("author_email", "This field is required.")
        if email and not name:
            self.add_error("author_name", "This field is required.")

        if name and email:
            cleaned_data["mailbox"] = (name, email)
            del cleaned_data["author_name"]
            del cleaned_data["author_email"]
        else:
            cleaned_data["mailbox"] = None

        return cleaned_data


class UpliftAssessmentForm(forms.ModelForm):
    """Form to process the uplift request assessment."""

    class Meta:
        model = UpliftAssessment
        # `bug_id` is resolved from Phabricator server-side rather than
        # submitted, so it must never appear as a form field.
        exclude = ["id", "user", "bug_id"]
        widgets = {
            "user_impact": forms.Textarea,
            "qe_testing_reproduction_steps": forms.Textarea,
            "risk_level_explanation": forms.Textarea,
            "string_changes": forms.Textarea,
            "covered_by_testing": RadioSelect,
            "fix_verified_in_nightly": RadioSelect,
            "needs_manual_qe_testing": RadioSelect,
            "risk_associated_with_patch": RadioSelect,
            "is_android_affected": RadioSelect,
        }
        labels = UpliftAssessment.CONDUIT_FIELDS

    def clean(self):
        """Ensure QE reproduction steps are given if manual QE testing is required."""
        cleaned_data = super().clean()

        needs_manual_qe_testing = cleaned_data.get("needs_manual_qe_testing")

        if needs_manual_qe_testing == YesNoChoices.YES and not cleaned_data.get(
            "qe_testing_reproduction_steps"
        ):
            self.add_error(
                "qe_testing_reproduction_steps",
                "QE testing reproduction steps must be provided if manual testing is required.",
            )


class LinkUpliftAssessmentForm(forms.Form):
    """Form to link one of the assessments a revision displays to it."""

    # `queryset` is defined in `__init__` as it depends on the bug.
    assessment = forms.ModelChoiceField(queryset=None)

    def __init__(self, *args, bug_id: int, revision_id: int, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["assessment"].queryset = UpliftAssessment.visible_on_revision(
            bug_id, revision_id
        )


class UpliftAssessmentLinkForm(UpliftAssessmentForm):
    """Form for creating/updating an assessment and linking to multiple revisions."""

    assessment = forms.ModelChoiceField(
        queryset=UpliftAssessment.objects.none(),
        widget=forms.widgets.HiddenInput(),
        required=False,
        help_text="Existing assessment to update (optional)",
    )

    revision_ids = forms.CharField(
        widget=forms.widgets.HiddenInput(),
        help_text="Comma-separated list of Phabricator revision IDs",
    )

    def __init__(
        self,
        *args,
        user: User | None = None,
        bug_id: int | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        # Any assessment on the bug may be reused, not just the user's own, so a
        # developer is steered to the form a colleague already filled in.
        self.fields["assessment"].queryset = UpliftAssessment.selectable_for_bug(
            bug_id, user
        )

    def clean_revision_ids(self) -> list[int]:
        """Parse and validate the comma-separated revision IDs."""
        revision_ids_str = self.cleaned_data["revision_ids"]

        try:
            return parse_revision_ids(revision_ids_str)
        except ValueError as e:
            raise forms.ValidationError(str(e)) from e


class UpliftRequestForm(UpliftAssessmentForm):
    """Form used to request uplift of a stack."""

    source_revisions = forms.ModelMultipleChoiceField(
        queryset=Revision.objects.all(),
        to_field_name="revision_id",
        widget=forms.CheckboxSelectMultiple(),
    )
    repositories = forms.ModelMultipleChoiceField(
        queryset=Repo.objects.filter(approval_required=True).order_by("name"),
        widget=forms.CheckboxSelectMultiple(),
        to_field_name="name",
    )

    # Populated by the Vue widget to record how the target was selected. Stays
    # empty (and defaults to server-rendered) when the widget never mounts.
    target_selection_method = forms.ChoiceField(
        choices=UpliftTargetSelectionMethod.choices,
        widget=forms.widgets.HiddenInput(),
        required=False,
    )

    # Opt in to Hackbot resolving any merge conflicts, rather than failing. Ticked
    # by default, so requesters opt out rather than in.
    resolve_conflicts_with_ai = forms.BooleanField(
        label="Ask Hackbot to resolve merge conflicts",
        required=False,
        initial=True,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Set the rendered value of the repository to the
        # name, instead of the default `__str__` representation.
        self.fields["repositories"].label_from_instance = lambda repo: repo.name

        # Without the field, the form neither renders nor accepts the opt-in.
        if not is_uplift_resolution_enabled():
            del self.fields["resolve_conflicts_with_ai"]

    def clean(self):
        """Record that Android isn't affected when only ESR trains are targeted.

        ESR isn't shipped on Android, so the question is hidden for such requests
        and its answer can't be left to whatever the hidden input holds.
        """
        super().clean()

        repositories = self.cleaned_data.get("repositories")
        if repositories and all(repo.is_esr for repo in repositories):
            self.cleaned_data["is_android_affected"] = YesNoUnknownChoices.NO
            self.errors.pop("is_android_affected", None)

    def clean_target_selection_method(self) -> str:
        """Default an absent selection method to the server-rendered fallback."""
        return (
            self.cleaned_data.get("target_selection_method")
            or UpliftTargetSelectionMethod.SERVER_RENDERED
        )

    def clean_source_revisions(self) -> list[Revision]:
        """Return source revisions in the same order they were submitted."""
        revisions_qs = self.cleaned_data["source_revisions"]
        requested_order = self.data.getlist(self.add_prefix("source_revisions"))

        revisions_by_id = {
            str(revision.revision_id): revision for revision in revisions_qs
        }
        ordered_revisions = [
            revisions_by_id[rev_id]
            for rev_id in requested_order
            if rev_id in revisions_by_id
        ]

        return ordered_revisions


class UserSettingsForm(forms.Form):
    """Form used to provide the Phabricator API Token."""

    phabricator_api_key = forms.RegexField(
        required=False,
        regex="^api-[a-z0-9]{28}$",
        label="Phabricator API Key",
    )
    phabricator_api_key.widget.attrs.update({"class": "input"})
    reset_key = forms.BooleanField(required=False, label="Delete")


class RevisionIDsField(forms.Field):
    """A multi-value form field of revision IDs of the form `D<integer>`.

    Reads repeated query parameters, e.g. `?revision_id=D1&revision_id=D2`.
    """

    widget = forms.MultipleHiddenInput

    def validate(self, value: list[str]):
        """Raise `ValidationError` unless each revision ID matches `REVISION_ID_RE`."""
        super().validate(value)

        invalid_revision_ids = [
            revision_id
            for revision_id in value
            if not REVISION_ID_RE.match(revision_id)
        ]
        if invalid_revision_ids:
            raise forms.ValidationError(
                "Revision IDs must be of the form `D<integer>`: "
                f"{invalid_revision_ids}."
            )
