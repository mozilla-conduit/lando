import json
from html import unescape
from unittest.mock import Mock

import pytest
from django.urls import resolve

from lando.main.models.uplift import UpliftAssessment
from lando.ui.uplift.context import UpliftTrainOutcome
from lando.ui.uplift.help import (
    HELP_SECTIONS,
    OUTCOME_HELP,
    PAGE_HELP_SECTION,
    help_data,
    uplift_help_url,
)


def request_for(path: str) -> Mock:
    """Return a request-like object resolved the way Django resolves `path`."""
    return Mock(resolver_match=resolve(path))


def test_every_outcome_is_explained():
    """A new badge must come with help text, or this page would fail to render."""
    assert set(OUTCOME_HELP) == set(UpliftTrainOutcome)


def test_every_page_section_exists():
    assert set(PAGE_HELP_SECTION.values()) <= set(HELP_SECTIONS)


def test_help_data_follows_the_models():
    data = help_data()

    assert [q["label"] for q in data["questions"]] == list(
        UpliftAssessment.CONDUIT_FIELDS.values()
    )
    assert [o["label"] for o in data["outcomes"]] == [
        o.label for o in UpliftTrainOutcome
    ]
    assert [s["id"] for s in data["sections"]] == list(HELP_SECTIONS)


@pytest.mark.parametrize(
    "path,fragment",
    [
        ("/D123/", "#request"),
        ("/uplift/request/", "#assessment"),
        ("/uplift/request/link/", "#assessment"),
        ("/uplift/123/assessment/", "#assessment"),
        ("/uplift/123/assessment/4/", "#assessment"),
        ("/uplift/123/assessment/link/", "#assessment"),
        ("/uplift/jobs/5/", "#conflicts"),
        ("/", ""),
        ("/uplift/help/", ""),
    ],
)
def test_uplift_help_url_points_at_the_section_for_the_page(path, fragment):
    assert uplift_help_url(request_for(path)) == f"/uplift/help/{fragment}"


def test_uplift_help_url_without_a_request():
    assert uplift_help_url(None) == "/uplift/help/"
    assert uplift_help_url(Mock(resolver_match=None)) == "/uplift/help/"


@pytest.mark.django_db(transaction=True)
def test_help_page_renders_for_anonymous_users(client):
    response = client.get("/uplift/help/")

    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="uplift-help"' in html
    assert "uplift.js" in html

    # The component's data is a JSON attribute that survives HTML escaping.
    attribute = html.split('data-help="', 1)[1].split('"', 1)[0]
    data = json.loads(unescape(attribute))
    assert len(data["questions"]) == len(UpliftAssessment.CONDUIT_FIELDS)
    assert len(data["outcomes"]) == len(list(UpliftTrainOutcome))


@pytest.mark.django_db(transaction=True)
def test_help_menu_links_to_the_guide_before_the_documentation(client):
    html = client.get("/uplift/help/").content.decode()

    guide = html.index('href="/uplift/help/"')
    documentation = html.index("moz-conduit.readthedocs.io")
    assert guide < documentation
    assert "Uplift guide" in html
