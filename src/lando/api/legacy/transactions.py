"""Functions for working with Phabricator transactions."""

from lando.api.legacy.stacks import RevisionData, revision_cache_key
from lando.utils.cache import get_or_fetch_many
from lando.utils.phabricator import PhabricatorClient
from lando.utils.profiling import marker

UNRESOLVED_COMMENTS_CACHE_TIMEOUT = 5 * 60


@marker("get_revisions_with_unresolved_comments")
def get_revisions_with_unresolved_comments(
    phab: PhabricatorClient, stack_data: RevisionData
) -> set[str]:
    """Return the PHIDs of the revisions in the stack with unresolved inline comments.

    Requires the `differential.custom.revision.unresolved-inlines` method of the
    Phabricator fork. The state of each revision is cached until it is modified,
    which publishing a comment or marking one done does, and at most 5 minutes,
    since `dateModified` has a resolution of one second.
    """

    def fetch(phids: list[str]) -> dict[str, bool]:
        unresolved = set(
            phab.call_conduit(
                "differential.custom.revision.unresolved-inlines", revisionPHIDs=phids
            )
        )
        return {phid: phid in unresolved for phid in phids}

    states = get_or_fetch_many(
        {
            phid: revision_cache_key("unresolved_comments", revision)
            for phid, revision in stack_data.revisions.items()
        },
        fetch,
        timeout=UNRESOLVED_COMMENTS_CACHE_TIMEOUT,
    )
    return {phid for phid, unresolved in states.items() if unresolved}
