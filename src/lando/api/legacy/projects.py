import logging
from typing import Optional

from django.conf import settings

from lando.utils.cache import cache_method, get_or_fetch_many
from lando.utils.phabricator import PhabricatorClient, result_list_to_phid_dict
from lando.utils.profiling import marker

logger = logging.getLogger(__name__)


SEC_PROJ_SLUG = "secure-revision"
CHECKIN_PROJ_SLUG = "check-in_needed"
TICK_TOCK_PROJ_SLUG = "tick-tock"

# Testing tag slugs. Revisions need one of these tags to remove the respective warnings.
TESTING_TAG_PROJ_SLUGS = (
    "testing-approved",
    "testing-exception-elsewhere",
    "testing-exception-other",
    "testing-exception-ui",
    "testing-exception-unchanged",
)
# A repo with a "testing-policy" project will have testing policy warnings enabled.
TESTING_POLICY_PROJ_SLUG = "testing-policy"

# The name of the Phabricator project containing members of the Secure
# Bug Approval Process.
# See https://wiki.mozilla.org/Security/Bug_Approval_Process.
SEC_APPROVAL_PROJECT_SLUG = "sec-approval"

# The name of the Phabricator project containing members of the Release
# Management team, to approve uplift requests
RELMAN_PROJECT_SLUG = "release-managers"

# The name of the Phabricator project used to tag revisions requiring data classification.
NEEDS_DATA_CLASSIFICATION_SLUG = "needs-data-classification"

LANDING_CHECK_PROJECT_SLUGS = (
    NEEDS_DATA_CLASSIFICATION_SLUG,
    RELMAN_PROJECT_SLUG,
    SEC_APPROVAL_PROJECT_SLUG,
    SEC_PROJ_SLUG,
    TESTING_POLICY_PROJ_SLUG,
    *TESTING_TAG_PROJ_SLUGS,
    TICK_TOCK_PROJ_SLUG,
)


@marker("project_search")
def project_search(
    phabricator: PhabricatorClient, project_phids: list[str]
) -> dict[str, dict]:
    """Return a dictionary mapping phid to project data from a project.search.

    Args:
        phabricator: A PhabricatorClient instance.
        project_phids: A list of project phids to search.
    """

    def fetch(phids: list[str]) -> dict[str, dict]:
        projects = phabricator.call_conduit_collated(
            "project.search", constraints={"phids": phids}
        )
        return result_list_to_phid_dict(phabricator.expect(projects, "data"))

    return get_or_fetch_many(
        {
            phid: f"project_{phabricator.viewer_key}_{phid}"
            for phid in project_phids
            if phid and phid.startswith("PHID-PROJ-")
        },
        fetch,
    )


def _project_phid_cache_key(project_slug: str, *args, **kwargs) -> str:
    return f"PROJECT_{project_slug}"


@marker("prefetch_landing_check_project_phids")
def prefetch_landing_check_project_phids(phabricator: PhabricatorClient) -> None:

    def fetch(slugs: list[str]) -> dict[str, str]:
        projects = phabricator.call_conduit(
            "project.search", constraints={"slugs": slugs}
        )
        return {
            project["fields"]["slug"]: project["phid"]
            for project in phabricator.expect(projects, "data")
            if project["fields"]["slug"] in slugs
        }

    get_or_fetch_many(
        {slug: _project_phid_cache_key(slug) for slug in LANDING_CHECK_PROJECT_SLUGS},
        fetch,
        timeout=settings.PHID_CACHE_TIMEOUT,
        immutable=True,
    )


@marker("get_project_phid", "{project_slug}")
@cache_method(
    _project_phid_cache_key,
    timeout=settings.PHID_CACHE_TIMEOUT,
)
def get_project_phid(
    project_slug: str, phabricator: PhabricatorClient, allow_empty_result: bool = True
) -> Optional[str]:
    """Looks up a project's PHID.

    Args:
        project_slug: The name of the project we want the PHID for.
        phabricator: A PhabricatorClient instance.
        allow_empty_result: Should a missing project return None?
            Defaults to True.

    Raises:
        PhabricatorCommunicationException if the project could not be found and
         `allow_empty_result` is False.

    Returns:
        A string with the project's PHID or None if the project isn't found.
        Missing projects are not cached, so a project created later is picked up
        on the next call.
    """
    project = phabricator.single(
        phabricator.call_conduit(
            "project.search", constraints={"slugs": [project_slug]}
        ),
        "data",
        none_when_empty=allow_empty_result,
    )

    return phabricator.expect(project, "phid") if project else None


def get_secure_project_phid(phabricator: PhabricatorClient) -> Optional[str]:
    """Return a phid for the project indicating revision security."""
    return get_project_phid(SEC_PROJ_SLUG, phabricator)


def get_checkin_project_phid(phabricator: PhabricatorClient) -> Optional[str]:
    """Return a phid for the project indicating check-in is needed."""
    return get_project_phid(CHECKIN_PROJ_SLUG, phabricator)


def get_tick_tock_project_phid(phabricator: PhabricatorClient) -> Optional[str]:
    """Return a phid for the project marking secure revisions as tick-tock."""
    return get_project_phid(TICK_TOCK_PROJ_SLUG, phabricator)


def get_testing_policy_phid(phabricator: PhabricatorClient) -> Optional[str]:
    """Return a phid for the project indicating testing policy."""
    return get_project_phid(TESTING_POLICY_PROJ_SLUG, phabricator)


def get_testing_tag_project_phids(
    phabricator: PhabricatorClient,
) -> Optional[list[str]]:
    """Return phids for the testing tag projects."""
    tags = [get_project_phid(slug, phabricator) for slug in TESTING_TAG_PROJ_SLUGS]
    return [t for t in tags if t is not None]


def get_sec_approval_project_phid(phabricator: PhabricatorClient) -> Optional[str]:
    """Return a phid for the sec-approval group's project.

    Args:
        phabricator: A PhabricatorClient instance.

    Returns:
        A string phid if the project is found, otherwise None.
    """
    return get_project_phid(SEC_APPROVAL_PROJECT_SLUG, phabricator)


@marker("get_release_managers")
def get_release_managers(phab: PhabricatorClient) -> Optional[dict]:
    """Load the release-managers group details from Phabricator"""
    groups = phab.call_conduit(
        "project.search",
        attachments={"members": True},
        constraints={"slugs": [RELMAN_PROJECT_SLUG]},
    )
    return phab.single(groups, "data")


def get_data_policy_review_phid(phab: PhabricatorClient) -> Optional[str]:
    """Return the PHID for the `#needs-data-classification` project."""
    return get_project_phid(NEEDS_DATA_CLASSIFICATION_SLUG, phab)
