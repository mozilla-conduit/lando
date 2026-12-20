from lando.utils.cache import get_or_fetch_many
from lando.utils.phabricator import PhabricatorClient, result_list_to_phid_dict
from lando.utils.profiling import marker

USER_CACHE_TIMEOUT = 5 * 60


@marker("user_search")
def user_search(
    phabricator: PhabricatorClient, user_phids: list[str]
) -> dict[str, dict]:
    """Return a dictionary mapping phid to user information from a user.search.

    PHIDs which are not user PHIDs are ignored. Users are cached for 5 minutes.

    Args:
        phabricator: A PhabricatorClient instance.
        user_phids: A list of user phids to search.
    """

    def fetch(phids: list[str]) -> dict[str, dict]:
        users = phabricator.call_conduit_collated(
            "user.search", constraints={"phids": phids}
        )
        return result_list_to_phid_dict(phabricator.expect(users, "data"))

    return get_or_fetch_many(
        {
            phid: f"user_{phid}"
            for phid in user_phids
            if phid and phid.startswith("PHID-USER-")
        },
        fetch,
        timeout=USER_CACHE_TIMEOUT,
    )
