from unittest import mock

import pytest
import requests
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.urls import reverse

from lando.api.legacy import bmo, uplift_wontfix
from lando.api.legacy.uplift_wontfix import WontfixTrain, wontfix_trains
from lando.api.tests.test_uplift import UPLIFT_ASSESSMENT_ANSWERS, UPLIFT_BUG_ID
from lando.main.models.uplift import UpliftSubmission
from lando.main.scm import SCMType

VERSIONS = {"firefox-beta": 150, "firefox-release": 149}


@pytest.fixture
def train_repos(repo_mc):
    templates = {
        "firefox-beta": "cf_status_firefox{milestone}",
        "firefox-release": "cf_status_firefox{milestone}",
        "firefox-esr140": "cf_status_firefox_esr{milestone}",
    }
    return [
        repo_mc(
            scm_type=SCMType.GIT,
            name=name,
            approval_required=True,
            milestone_tracking_flag_template=template,
        )
        for name, template in templates.items()
    ]


@pytest.fixture
def bug_flags():
    """Set the flags BMO returns for the uplift bug, and the train versions."""
    bug = {"id": UPLIFT_BUG_ID}
    with (
        mock.patch.object(bmo, "fetch_bugs", return_value={UPLIFT_BUG_ID: bug}),
        mock.patch.object(
            uplift_wontfix, "fetch_train_versions", return_value=VERSIONS
        ),
    ):
        yield bug


@pytest.mark.django_db
def test_wontfix_trains_matches_each_train_to_its_version(train_repos, bug_flags):
    bug_flags.update(
        {
            "cf_status_firefox150": "wontfix",
            "cf_status_firefox149": "affected",
            "cf_status_firefox_esr140": "wontfix",
        }
    )

    assert wontfix_trains(UPLIFT_BUG_ID, train_repos) == [
        WontfixTrain("firefox-beta", 150),
        WontfixTrain("firefox-esr140", 140),
    ]


@pytest.mark.django_db
def test_wontfix_trains_skips_the_schedule_without_a_wontfix_flag(
    train_repos, bug_flags
):
    bug_flags["cf_status_firefox150"] = "affected"

    assert wontfix_trains(UPLIFT_BUG_ID, train_repos) == []
    uplift_wontfix.fetch_train_versions.assert_not_called()


@pytest.mark.django_db
def test_wontfix_trains_fails_open(train_repos):
    with mock.patch.object(bmo, "fetch_bugs", side_effect=bmo.BugFetchError):
        assert wontfix_trains(UPLIFT_BUG_ID, train_repos) == []


@pytest.mark.django_db
def test_wontfix_trains_still_reports_esr_without_the_schedule(train_repos):
    cache.clear()
    bug = {
        "cf_status_firefox150": "wontfix",
        "cf_status_firefox_esr140": "wontfix",
    }
    with (
        mock.patch.object(bmo, "fetch_bugs", return_value={UPLIFT_BUG_ID: bug}),
        mock.patch.object(
            uplift_wontfix.requests,
            "get",
            side_effect=requests.exceptions.ConnectionError,
        ),
    ):
        assert wontfix_trains(UPLIFT_BUG_ID, train_repos) == [
            WontfixTrain("firefox-esr140", 140)
        ]


def test_fetch_train_versions_reads_the_release_schedule():
    cache.clear()
    response = mock.Mock()
    response.json.return_value = {"beta": {"version": 150}, "release": {"version": 149}}

    with mock.patch.object(uplift_wontfix.requests, "get", return_value=response):
        assert uplift_wontfix.fetch_train_versions() == VERSIONS

    cache.clear()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "repositories,posted,expected",
    (
        # Unacknowledged `wontfix` trains are refused.
        (["firefox-beta"], {"wontfix_reason": "Regression"}, None),
        (
            ["firefox-beta", "firefox-release"],
            {"acknowledge_wontfix": "on", "wontfix_reason": "Regression"},
            (["firefox-beta"], "Regression"),
        ),
        (["firefox-beta"], {"acknowledge_wontfix": "on"}, (["firefox-beta"], "")),
        # Nothing is recorded for a train that isn't `wontfix`.
        (["firefox-release"], {"wontfix_reason": "Stray"}, ([], "")),
    ),
)
def test_uplift_request_requires_acknowledging_wontfix(
    authenticated_client,
    user,
    phabdouble,
    create_patch_revision,
    normal_patch,
    train_repos,
    bug_flags,
    repositories: list,
    posted: dict,
    expected: tuple | None,
):
    bug_flags["cf_status_firefox150"] = "wontfix"
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision_id = phabdouble.revision(bug_id=UPLIFT_BUG_ID)["id"]
    create_patch_revision(revision_id, patch=normal_patch(0))

    response = authenticated_client.post(
        reverse("uplift-page"),
        data={"source_revisions": [revision_id], "repositories": repositories}
        | UPLIFT_ASSESSMENT_ANSWERS
        | posted,
        HTTP_REFERER=f"/D{revision_id}",
    )

    flash = [str(message) for message in get_messages(response.wsgi_request)]
    if expected is None:
        assert not UpliftSubmission.objects.exists(), (
            f"The request should be refused: {flash}"
        )
        assert any("marked wontfix for firefox-beta" in text for text in flash)
        return

    submission = UpliftSubmission.objects.get()
    assert (submission.wontfix_trains, submission.wontfix_reason) == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("flag_value,warned", (("wontfix", True), ("affected", False)))
def test_stack_page_warns_about_wontfix_trains(
    authenticated_client,
    user,
    phabdouble,
    needs_data_classification_project,
    mocked_repo_config,
    release_management_project,
    train_repos,
    bug_flags,
    flag_value: str,
    warned: bool,
):
    bug_flags["cf_status_firefox150"] = flag_value
    phabdouble.user(api_key=user.profile.phabricator_api_key)
    revision = phabdouble.revision(
        diff=phabdouble.diff(), repo=phabdouble.repo(), bug_id=UPLIFT_BUG_ID
    )

    response = authenticated_client.get(f"/D{revision['id']}/")

    assert ('data-wontfix-repo="firefox-beta"' in response.text) is warned
    assert 'data-wontfix-repo="firefox-release"' not in response.text
