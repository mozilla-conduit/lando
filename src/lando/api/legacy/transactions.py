"""Functions for working with Phabricator transactions."""

from lando.api.legacy.stacks import RevisionData
from lando.utils.phabricator import PhabricatorClient
from lando.utils.profiling import marker


@marker("get_revisions_with_unresolved_comments")
def get_revisions_with_unresolved_comments(
    phab: PhabricatorClient, stack_data: RevisionData
) -> set[str]:
    """Return the PHIDs of the revisions in the stack with unresolved inline comments.

    Requires the `differential.custom.revision.unresolved-inlines` method of the
    Phabricator fork.
    """
    if not stack_data.revisions:
        return set()

    return set(
        phab.call_conduit(
            "differential.custom.revision.unresolved-inlines",
            revisionPHIDs=list(stack_data.revisions),
        )
    )
