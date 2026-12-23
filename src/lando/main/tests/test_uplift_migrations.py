from importlib import import_module

import pytest
from django.apps import apps

from lando.main.models.uplift import UpliftAssessment

# The module name starts with a digit, so it cannot be imported with `import`.
migration = import_module(
    "lando.main.migrations.0076_uplift_assessment_has_string_changes"
)


@pytest.mark.parametrize(
    "text,expected",
    (
        ("No", False),
        ("no", False),
        ("NO", False),
        ("No.", False),
        ("None", False),
        ("none.", False),
        ("  None.  ", False),
        ("Yes", True),
        ("yes.", True),
        ("YES", True),
        ("Some", True),
        ("some.", True),
        ("Some strings", True),
        ("SOME STRINGS.", True),
        ("Few", True),
        ("a few.", True),
        ("A FEW", True),
        ("Some  strings", None),
        ("No changes.", None),
        ("None..", None),
        ("Yes, minor updates.", None),
        ("Some strings changed", None),
        ("N/A", None),
        ("", None),
        (".", None),
    ),
)
def test_string_changes_answer(text, expected):
    assert migration.string_changes_answer(text) is expected, (
        f"{text!r} should map to {expected!r}."
    )


@pytest.mark.django_db
def test_fill_has_string_changes(user):
    def assessment(text, **kwargs):
        return UpliftAssessment.objects.create(
            user=user,
            user_impact="Impact",
            risk_level_explanation="Explanation",
            string_changes=text,
            **kwargs,
        )

    no = assessment("No.")
    none = assessment("None")
    yes = assessment("yes")
    some = assessment("Some")
    some_strings = assessment("Some strings.")
    few = assessment("A few.")
    other = assessment("No changes.")
    blank = assessment("")
    # An answer that already exists is never changed, whatever the text says.
    answered = assessment("None", has_string_changes=True)

    migration.fill_has_string_changes(apps, None)

    answers = {
        name: UpliftAssessment.objects.get(id=obj.id).has_string_changes
        for name, obj in {
            "no": no,
            "none": none,
            "yes": yes,
            "some": some,
            "some_strings": some_strings,
            "few": few,
            "other": other,
            "blank": blank,
            "answered": answered,
        }.items()
    }

    assert answers == {
        "no": False,
        "none": False,
        "yes": True,
        "some": True,
        "some_strings": True,
        "few": True,
        "other": None,
        "blank": None,
        "answered": True,
    }, "Only the unambiguous answers should be filled in."

    assert UpliftAssessment.objects.get(id=no.id).string_changes == "No.", (
        "The free text should be kept as it was."
    )
