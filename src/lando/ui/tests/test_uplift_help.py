import json
import re
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.template.loader import render_to_string
from django.urls import resolve

from lando.main.models.uplift import UpliftAssessment
from lando.ui.uplift.context import UpliftTrainOutcome
from lando.ui.uplift.help import (
    HELP_SECTIONS,
    OUTCOME_HELP,
    PAGE_HELP_SECTION,
    help_data,
    uplift_help_section_url,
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


def test_uplift_help_section_url():
    assert uplift_help_section_url("conflicts") == "/uplift/help/#conflicts"

    with pytest.raises(ValueError):
        uplift_help_section_url("nonsense")


def test_templates_only_link_to_sections_that_exist():
    """Every help link in a template must name a real section of the guide."""
    templates = Path(__file__).parents[1] / "jinja2"
    used = set()

    for template in templates.rglob("*.html"):
        used |= set(
            re.findall(
                r"uplift_help_section_url\(\s*'(\w+)'\s*\)", template.read_text()
            )
        )

    assert used, "expected templates to link to the guide"
    assert used <= set(HELP_SECTIONS)


def test_failed_job_resolution_steps_link_to_the_conflicts_section():
    job = SimpleNamespace(
        id=1,
        error="conflict",
        error_breakdown=None,
        target_repo=SimpleNamespace(short_name="beta", default_branch="beta"),
        revisions=SimpleNamespace(all=lambda: []),
        submission=SimpleNamespace(assessment=SimpleNamespace(id=7)),
    )

    html = render_to_string("stack/partials/uplift-job-error.html", {"job": job})

    assert 'href="/uplift/help/#conflicts"' in html
