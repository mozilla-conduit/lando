import pytest
from django.contrib.auth.models import User

from lando.main.models.uplift import UpliftAssessment
from lando.ui.legacy.forms import (
    TransplantRequestForm,
    UpliftAssessmentForm,
    UpliftAssessmentLinkForm,
    UserSettingsForm,
)


@pytest.mark.parametrize(
    "phabricator_api_key,is_valid",
    [
        ("", True),
        ("api-123456789012345678901234567x", True),
        ("api-123", False),
        ("xxx", False),
        ("xxx-123456789012345678901234567x", False),
        ("api-123456789012345678901234567X", False),
    ],
)
def test_user_settings(phabricator_api_key, is_valid):
    form = UserSettingsForm({"phabricator_api_key": phabricator_api_key})
    assert form.is_valid() == is_valid


@pytest.mark.parametrize(
    "revision_ids_input,expected_output,should_be_valid",
    [
        # Valid cases
        ("1234", [1234], True),
        ("1234,5678", [1234, 5678], True),
        ("1234, 5678, 9012", [1234, 5678, 9012], True),
        ("  1234  ,  5678  ", [1234, 5678], True),
        ("1234,5678,9012,3456", [1234, 5678, 9012, 3456], True),
        # Invalid cases
        ("", None, False),
        ("   ", None, False),
        ("abc", None, False),
        ("1234,abc", None, False),
        ("1234,", [1234], True),  # Trailing comma is OK, gets filtered out
        (",1234", [1234], True),  # Leading comma is OK, gets filtered out
        (
            "1234,,5678",
            [1234, 5678],
            True,
        ),  # Double comma is OK, empty strings filtered
    ],
)
def test_uplift_assessment_link_form_revision_ids(
    revision_ids_input, expected_output, should_be_valid, db, assessment_form_data
):
    """Test the revision_ids field validation in UpliftAssessmentLinkForm."""
    # Create a test user for the form
    user = User.objects.create_user(username="testuser", email="test@example.com")

    form_data = assessment_form_data(revision_ids=revision_ids_input)

    form = UpliftAssessmentLinkForm(form_data, user=user)

    if should_be_valid:
        assert form.is_valid(), f"Form should be valid but has errors: {form.errors}"
        assert form.cleaned_data["revision_ids"] == expected_output
    else:
        assert not form.is_valid()
        assert "revision_ids" in form.errors


@pytest.mark.parametrize(
    "data,mailbox,errors",
    (
        ({"author_name": "", "author_email": "", "landing_path": "1"}, None, None),
        (
            {"author_name": "test", "author_email": "", "landing_path": "1"},
            None,
            {"author_email": ["This field is required."]},
        ),
        (
            {
                "author_name": "",
                "author_email": "test@example.com",
                "landing_path": "1",
            },
            None,
            {"author_name": ["This field is required."]},
        ),
        (
            {"author_name": "", "author_email": "test", "landing_path": "1"},
            None,
            {
                "author_email": [
                    "Enter a valid email address.",
                ],
            },
        ),
        (
            {
                "author_name": "test",
                "author_email": "test@example.com",
                "landing_path": "1",
            },
            ("test", "test@example.com"),
            None,
        ),
        (
            {
                "author_name": "test",
                "author_email": "hackbot@mozilla.tld",
                "landing_path": "1",
            },
            None,
            {
                "author_email": [
                    "The email provided is not allowed",
                    "This field is required.",
                ]
            },
        ),
    ),
)
def test__TransplantRequestForm(data, mailbox, errors):
    form = TransplantRequestForm(data)
    if not errors:
        assert form.is_valid()
        assert form.cleaned_data["mailbox"] == mailbox
        if mailbox:
            assert "author_name" not in form.cleaned_data
            assert "author_email" not in form.cleaned_data
    else:
        assert form.errors == errors


@pytest.mark.parametrize(
    "answer,details,expected",
    (
        ("True", "", True),
        ("True", "New strings in the panel.", True),
        ("False", "", False),
    ),
)
def test_UpliftAssessmentForm_string_changes_answer(
    answer, details, expected, assessment_form_data
):
    form = UpliftAssessmentForm(
        assessment_form_data(has_string_changes=answer, string_changes=details)
    )

    assert form.is_valid(), f"The form should be valid, got {form.errors}."
    assert form.cleaned_data["has_string_changes"] is expected, (
        "The Yes/No answer should be a boolean."
    )
    assert form.cleaned_data["string_changes"] == details, (
        "The details should be optional and kept as entered."
    )


@pytest.mark.parametrize("answer", ("", "maybe", "None"))
def test_UpliftAssessmentForm_requires_string_changes_answer(
    answer, assessment_form_data
):
    form = UpliftAssessmentForm(assessment_form_data(has_string_changes=answer))

    assert not form.is_valid(), "A new assessment needs a Yes or No answer."
    assert "has_string_changes" in form.errors


def test_UpliftAssessmentForm_missing_string_changes_answer(assessment_form_data):
    data = assessment_form_data()
    del data["has_string_changes"]

    form = UpliftAssessmentForm(data)

    assert not form.is_valid(), "A new assessment needs a Yes or No answer."
    assert "has_string_changes" in form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("old_answer", ("None", "No changes.", "Some strings.", ""))
def test_UpliftAssessmentForm_old_assessment(user, old_answer, assessment_form_data):
    """An assessment from before the Yes/No answer is not read as "No"."""
    assessment = UpliftAssessment.objects.create(
        user=user,
        user_impact="Impact",
        risk_level_explanation="Explanation",
        string_changes=old_answer,
    )

    # Editing it starts without an answer, so none is picked by default.
    form = UpliftAssessmentForm(instance=assessment)
    assert form["has_string_changes"].value() is None, (
        "An old assessment should have no Yes/No answer."
    )
    assert not any(radio.data["selected"] for radio in form["has_string_changes"]), (
        "No radio should be checked for an old assessment."
    )

    # Resubmitting the old data, without the new answer, is refused.
    old_data = assessment_form_data(string_changes=old_answer)
    del old_data["has_string_changes"]
    resubmitted = UpliftAssessmentForm(old_data, instance=assessment)
    assert not resubmitted.is_valid(), "A Yes/No answer should be required."
    assert "has_string_changes" in resubmitted.errors

    # Answering it keeps the text as the details.
    answered = UpliftAssessmentForm(
        assessment_form_data(has_string_changes="True", string_changes=old_answer),
        instance=assessment,
    )
    assert answered.is_valid(), f"Got {answered.errors}."
    saved = answered.save()
    assert saved.has_string_changes is True
    assert saved.string_changes == old_answer, "The details should be kept."
