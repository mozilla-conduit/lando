"""Find the uplift trains a bug is marked `wontfix` for in Bugzilla.

The result only drives a warning on the uplift request form, so every lookup fails
open: when Bugzilla or the release schedule can't be read, no train is reported.
"""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

import requests
from django.conf import settings

from lando.api.legacy import bmo
from lando.main.models import Repo
from lando.utils.cache import cache_method

logger = logging.getLogger(__name__)

WONTFIX = "wontfix"

# ESR trains carry their version in the repo name, e.g. `firefox-esr140`.
ESR_REPO_RE = re.compile(r"esr(\d+)$")

# Repos whose version comes from the release schedule, by schedule train.
SCHEDULE_REPOS = {"firefox-beta": "beta", "firefox-release": "release"}

SCHEDULE_CACHE_TIMEOUT = 10 * 60


@dataclass(frozen=True, slots=True)
class WontfixTrain:
    """An uplift train the bug is marked `wontfix` for."""

    repo_name: str
    version: int


@cache_method(lambda: "uplift_train_versions", timeout=SCHEDULE_CACHE_TIMEOUT)
def fetch_train_versions() -> dict[str, int]:
    """Return the Firefox version of each train in the release schedule."""
    response = requests.get(
        settings.WHATTRAINISITNOW_UPLIFT_TRAIN_API_URL,
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=settings.BMO_REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    schedule = response.json()

    return {
        repo_name: int(schedule[train]["version"])
        for repo_name, train in SCHEDULE_REPOS.items()
    }


def _train_version(repo_name: str) -> int | None:
    """Return the Firefox version `repo_name` currently ships, if known."""
    if esr := ESR_REPO_RE.search(repo_name):
        return int(esr.group(1))

    if repo_name not in SCHEDULE_REPOS:
        return None

    try:
        return fetch_train_versions()[repo_name]
    except requests.exceptions.RequestException, KeyError, TypeError, ValueError:
        logger.warning("Could not read the release schedule.", exc_info=True)
        return None


def wontfix_trains(bug_id: int, repos: Iterable[Repo]) -> list[WontfixTrain]:
    """Return the trains among `repos` that bug `bug_id` is marked `wontfix` for."""
    try:
        bug = bmo.fetch_bugs({bug_id}).get(bug_id, {})
    except bmo.BugFetchError:
        return []

    wontfix_flags = {name for name, value in bug.items() if value == WONTFIX}
    if not wontfix_flags:
        # Most bugs: there's no need to look up any train's version.
        return []

    trains = []
    for repo in repos:
        if not repo.milestone_tracking_flag_template:
            continue

        version = _train_version(repo.name)
        if version is None:
            continue

        flag = repo.milestone_tracking_flag_template.format(milestone=version)
        if flag in wontfix_flags:
            trains.append(WontfixTrain(repo_name=repo.name, version=version))

    return trains
