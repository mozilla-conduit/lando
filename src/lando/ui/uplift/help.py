"""Content and routing for the uplift help page.

The page itself is a Vue component (`frontend/src/components/UpliftHelp.vue`).
What it shows about the request form and the status badges is read from the
models here, so changing either updates the help without further edits.
"""

from typing import Any

from django.http import HttpRequest
from django.urls import reverse

from lando.main.models.uplift import UpliftAssessment
from lando.ui.uplift.context import UpliftTrainOutcome

# Sections of the help page, in display order. The id is the URL fragment.
HELP_SECTIONS = {
    "overview": "Overview",
    "request": "Requesting an uplift",
    "assessment": "The assessment",
    "conflicts": "If the patch doesn't apply",
    "statuses": "Statuses",
}

# The section that explains each page, by URL name. Pages not listed here get
# the help page without a section.
PAGE_HELP_SECTION = {
    "revisions-page": "request",
    "uplift-request-page": "assessment",
    "uplift-request-link-page": "assessment",
    "uplift-assessment-page": "assessment",
    "uplift-assessment-edit-page": "assessment",
    "uplift-assessment-link-page": "assessment",
    "uplift-jobs-page": "conflicts",
}

# What each badge means and what to do about it. Every outcome needs an entry,
# which a test enforces.
OUTCOME_HELP = {
    UpliftTrainOutcome.QUEUED: (
        "Waiting for the uplift worker, or retrying after a temporary problem.",
        "Nothing. It retries on its own.",
    ),
    UpliftTrainOutcome.IN_PROGRESS: (
        "The worker is applying your patches and creating the uplift revisions.",
        "Nothing. This usually takes a few minutes.",
    ),
    UpliftTrainOutcome.WAITING_ON_HACKBOT: (
        "Hackbot, an AI service, is trying to resolve a merge conflict. This can "
        "take up to 24 hours.",
        "Wait. You are emailed if it fails.",
    ),
    UpliftTrainOutcome.CREATED_BY_LANDO: (
        "The uplift revisions exist in Phabricator. The patch has not reached "
        "the train yet.",
        "Wait for release manager approval, then see that the revision lands.",
    ),
    UpliftTrainOutcome.CONFLICT_RESOLVED_BY_HACKBOT: (
        "As above, with a merge conflict resolved by Hackbot.",
        'Someone must use "Approve AI Change" in Phabricator before it can land.',
    ),
    UpliftTrainOutcome.MERGE_CONFLICT: (
        "The patch conflicts with the train. The row lists the failing files.",
        "Resolve the conflict by hand and upload with moz-phab.",
    ),
    UpliftTrainOutcome.FAILED: (
        "Something other than a conflict went wrong. The error is shown on the row.",
        "Read the error. Request again if it looks like a one-off.",
    ),
    UpliftTrainOutcome.CANCELLED: (
        "Lando gave up after repeated attempts and emailed you.",
        "Request again, or ask for help.",
    ),
    UpliftTrainOutcome.SUBMITTED_WITH_MOZ_PHAB: (
        "A stack you created with `moz-phab uplift` and linked to this assessment.",
        "Continue as for a stack created by Lando.",
    ),
    UpliftTrainOutcome.SUBMITTED_OUTSIDE_LANDO: (
        "A stack carrying this assessment that Lando has no record of creating.",
        "Nothing, unless it is not meant to be there.",
    ),
}


def uplift_help_url(request: HttpRequest | None = None) -> str:
    """Return the help page URL, pointing at the section covering `request`."""
    url = reverse("uplift-help-page")

    match = getattr(request, "resolver_match", None)
    section = PAGE_HELP_SECTION.get(match.url_name) if match else None

    return f"{url}#{section}" if section else url


def uplift_help_section_url(section: str) -> str:
    """Return the help page URL for one of its `HELP_SECTIONS`."""
    if section not in HELP_SECTIONS:
        raise ValueError(f"Unknown uplift help section: {section!r}")

    return f"{reverse('uplift-help-page')}#{section}"


def help_data() -> dict[str, Any]:
    """Return what the help component shows about the form and the statuses."""
    return {
        "sections": [{"id": id, "title": title} for id, title in HELP_SECTIONS.items()],
        "questions": [
            {"field": field, "label": label}
            for field, label in UpliftAssessment.CONDUIT_FIELDS.items()
        ],
        "outcomes": [
            {
                "label": outcome.label,
                "badge_class": outcome.badge_class,
                "icon": outcome.icon,
                "meaning": OUTCOME_HELP[outcome][0],
                "action": OUTCOME_HELP[outcome][1],
            }
            for outcome in UpliftTrainOutcome
        ],
    }
