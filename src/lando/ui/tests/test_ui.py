import itertools
import re
from textwrap import dedent
from typing import Callable

import pytest
from django.contrib.auth.models import User
from django.test import Client

from lando import test_settings as settings
from lando.main import scm
from lando.main.models import JobStatus, LandingJob, Revision
from lando.main.models.commit_map import CommitMap
from lando.main.models.uplift import UpliftAssessment, UpliftJob, UpliftSubmission
from lando.main.scm import SCMType
from lando.treestatus.models import TreeStatus


@pytest.fixture
def visible_job_revisions(monkeypatch: pytest.MonkeyPatch):
    """Let the user view every job's revisions, without a Phabricator double."""
    monkeypatch.setattr("lando.ui.jobs.can_view_revisions", lambda phab, ids: True)


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_queued_landing_job_view(
    client: Client,
    repo_mc: Callable,
    new_treestatus_tree: Callable,
    landing_worker_instance: Callable,
    make_landing_job: Callable,
):
    repo = repo_mc(SCMType.GIT)
    new_treestatus_tree(
        tree=repo.name, status=TreeStatus.CLOSED, reason="testing closed"
    )

    # We need a landing worker to exist so the queue can be built, but we don't use it
    # directly in the test.
    landing_worker_instance(scm.SCMType.GIT)

    jobs = [
        make_landing_job(target_repo=repo, status=JobStatus.SUBMITTED) for _ in range(3)
    ]

    page_html = _fetch_job_view(client, jobs[0])
    assert "ahead in the queue" not in page_html, "Unexpected queue state in job view"
    assert re.search(f"Treestatus.*{repo.name}.*\n.*closed", page_html), (
        "Missing Treestatus information in job view"
    )

    page_html = _fetch_job_view(client, jobs[1])
    assert "There is 1 job ahead in the queue" in page_html, (
        "Unexpected queue state in job view"
    )
    page_html = _fetch_job_view(client, jobs[2])
    assert "There are 2 jobs ahead in the queue" in page_html, (
        "Unexpected queue state in job view"
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_landed_landing_job_view(
    client: Client,
    repo_mc: Callable,
    new_treestatus_tree: Callable,
    landing_worker_instance: Callable,
    make_landing_job: Callable,
    commit_maps: list[CommitMap],
):
    cmap = commit_maps[0]

    # This test assumes that the URL of the repo_mc matches commit_maps[].git_repo_name.
    repo = repo_mc(SCMType.GIT)
    repo.treeherder_name = "autoland"
    repo.save()
    new_treestatus_tree(
        tree=repo.name, status=TreeStatus.CLOSED, reason="testing closed"
    )

    # We need a landing worker to exist so the queue can be built, but we don't use it
    # directly in the test.
    landing_worker_instance(scm.SCMType.GIT)

    job = make_landing_job(
        target_repo=repo, status=JobStatus.LANDED, landed_commit_id=cmap.git_hash
    )

    page_html = _fetch_job_view(client, job)
    assert "ahead in the queue" not in page_html, (
        "Unexpected queue state in landed job view"
    )
    assert f"{settings.TREEHERDER_URL}/jobs?revision={cmap.hg_hash}" in page_html


@pytest.mark.parametrize(
    "error,error_breakdown",
    tuple(
        itertools.product(
            (
                (
                    dedent("""\
                    Problem while applying patch in revision 264890:

                    Checking patch browser/components/preferences/widgets/setting-group/setting-group.mjs...
                    Hunk #1 succeeded at 43 (offset 16 lines).
                    Hunk #2 succeeded at 114 (offset 19 lines).
                    Checking patch browser/components/preferences/widgets/setting-control/setting-control.mjs...
                    Hunk #1 succeeded at 178 (offset -10 lines).
                    error: while searching for:
                          }
                          this.#lastSetting = this.setting;
                          this.setValue();
                          this.setting.on("change", this.onSettingChange);
                        }
                        this.hidden = !this.setting.visible;
                      }

                      updated() {
                        this.controlRef?.value?.requestUpdate();
                      }

                      /**

                    error: patch failed: browser/components/preferences/widgets/setting-control/setting-control.mjs:209
                    Checking patch browser/components/preferences/tests/chrome/test_setting_group.html...
                    Checking patch browser/components/preferences/main.js...
                    Hunk #1 succeeded at 404 (offset 185 lines).
                    Applied patch browser/components/preferences/widgets/setting-group/setting-group.mjs cleanly.
                    Applying patch browser/components/preferences/widgets/setting-control/setting-control.mjs with 1 reject...
                    Hunk #1 applied cleanly.
                    Rejected hunk #2.
                    Applied patch browser/components/preferences/tests/chrome/test_setting_group.html cleanly.
                    Applied patch browser/components/preferences/main.js cleanly.
                """).strip(),
                )
            ),
            (
                None,
                {
                    "revision_id": 264890,
                    "failed_paths": [
                        {
                            "url": "https://github.com/mozilla-firefox/firefox/tree/9d7faf035e9590310b3f6c86171a06aa30c29132/browser/components/preferences/widgets/setting-control/setting-control.mjs",
                            "path": "browser/components/preferences/widgets/setting-control/setting-control.mjs",
                            "changeset_id": "9d7faf035e9590310b3f6c86171a06aa30c29132",
                        }
                    ],
                    "rejects_paths": {
                        "browser/components/preferences/widgets/setting-control/setting-control.mjs": {
                            "path": "browser/components/preferences/widgets/setting-control/setting-control.mjs.rej",
                            "content": dedent("""\
                            diff a/browser/components/preferences/widgets/setting-control/setting-control.mjs b/browser/components/preferences/widgets/setting-control/setting-control.mjs\t(rejected hunks)
                            @@ -209,13 +209,20 @@
                                   }
                                   this.#lastSetting = this.setting;
                                   this.setValue();
                                   this.setting.on("change", this.onSettingChange);
                                 }
                            +    let prevHidden = this.hidden;
                                 this.hidden = !this.setting.visible;
                            +    if (prevHidden != this.hidden) {
                            +      this.dispatchEvent(new Event("visibility-change", { bubbles: true }));
                            +    }
                               }

                            +  /**
                            +   * @type {MozLitElement[\'updated\']}
                            +   */
                               updated() {
                                 this.controlRef?.value?.requestUpdate();
                               }

                               /**

                                """).strip(),
                        }
                    },
                },
                {
                    "revision_id": 264890,
                    "failed_paths": [
                        {
                            "url": "https://github.com/mozilla-firefox/firefox/tree/9d7faf035e9590310b3f6c86171a06aa30c29132/browser/components/preferences/widgets/setting-control/setting-control.mjs",
                            "path": "browser/components/preferences/widgets/setting-control/setting-control.mjs",
                            "changeset_id": "9d7faf035e9590310b3f6c86171a06aa30c29132",
                        }
                    ],
                    "rejects_paths": {
                        "browser/components/preferences/widgets/setting-control/setting-control.mjs": {
                            "path": "browser/components/preferences/widgets/setting-control/setting-control.mjs.rej",
                            # content removed
                        }
                    },
                },
            ),
        )
    ),
)
@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_error_landing_job_view(
    client: Client,
    repo_mc: Callable,
    new_treestatus_tree: Callable,
    make_landing_job: Callable,
    error: str,
    error_breakdown: str,
):
    repo = repo_mc(SCMType.GIT)
    new_treestatus_tree(
        tree=repo.name, status=TreeStatus.CLOSED, reason="testing closed"
    )

    job = make_landing_job(
        target_repo=repo,
        status=JobStatus.FAILED,
        error=error,
        error_breakdown=error_breakdown,
    )

    page_html = _fetch_job_view(client, job)
    if error_breakdown:
        # When present, the raw error is hidden behind a button.
        assert "Show raw error output" in page_html
        assert (
            f"try rebasing your changes on the latest commits from <code>{job.target_repo.short_name}</code>"
            in page_html
        )
    else:
        assert "Raw error output" in page_html

    if error_breakdown:
        # When present, the raw error is hidden behind a button.
        assert "Show raw error output" in page_html
        path = (
            "browser/components/preferences/widgets/setting-control/setting-control.mjs"
        )
        if "content" not in error_breakdown["rejects_paths"][path]:
            assert f"Error parsing error for {path}." in page_html

    else:
        assert "Raw error output" in page_html


def _fetch_job_view(client, job: LandingJob) -> str:
    phab_id = f"D{job.revisions[0].revision_id}"
    response = client.get(
        f"/{phab_id}/landings/{job.id}/",
    )
    assert response.status_code == 200, "Job view should return an OK status code"
    page_html = response.text

    assert f"Landing Job {job.id}" in page_html, "Missing title in job view"
    assert f"{settings.PHABRICATOR_URL}/{phab_id}" in page_html, (
        "Missing Phabricator information in job view"
    )

    return page_html


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_landing_revision_redirect(
    client: Client,
    repo_mc: Callable,
    make_landing_job: Callable,
):
    # Create a job and actions
    repo = repo_mc(SCMType.GIT)
    jobs = [make_landing_job(target_repo=repo, status=JobStatus.SUBMITTED)]

    job = jobs[0]

    # Fetch job status.
    response = client.get(
        f"/landings/{job.id}/",
    )

    assert response.status_code == 302, "Landing job view should redirect"
    assert response.url == f"/D{job.revisions[0].revision_id}/landings/{job.id}/", (
        "Landing job view should redirect to revision URL"
    )


@pytest.mark.django_db
def test_landing_no_revision_no_redirect(
    client: Client,
    repo_mc: Callable,
    make_landing_job: Callable,
):
    # Create a job and actions
    repo = repo_mc(SCMType.GIT)
    jobs = [
        make_landing_job(target_repo=repo, status=JobStatus.SUBMITTED, revisions=[])
    ]

    job = jobs[0]

    # Fetch job status.
    response = client.get(
        f"/landings/{job.id}/",
    )

    assert response.status_code == 200, (
        "Landing job view without revision should render without a redirect"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("is_phabricator", [False, True])
@pytest.mark.usefixtures("visible_job_revisions")
def test_landing_job_revision_links(
    client: Client,
    repo_mc: Callable,
    make_landing_job: Callable,
    is_phabricator: bool,
):
    repo = repo_mc(SCMType.GIT, is_try=not is_phabricator)
    revisions = [
        Revision.objects.create(
            revision_id=revision_id if is_phabricator else None,
            diff_id=revision_id + 10 if is_phabricator else None,
        )
        for revision_id in (123, 456)
    ]
    job = make_landing_job(
        target_repo=repo, status=JobStatus.LANDED, revisions=revisions
    )
    job.set_landed_revision_diffs()

    response = client.get(f"/landings/{job.id}/", follow=True)

    assert response.status_code == 200
    if is_phabricator:
        for revision in revisions:
            assert (
                f"{settings.PHABRICATOR_URL}/D{revision.revision_id}?id={revision.diff_id}"
                in response.text
            )
    else:
        assert not response.redirect_chain
        assert f"{settings.PHABRICATOR_URL}/D" not in response.text
        for revision in revisions:
            assert f'<span id="r{revision.id}">{revision.id}</span>' in response.text


@pytest.mark.django_db
def test_navbar_shows_logged_in_email(client: Client, user: User):
    client.force_login(user)

    page_html = client.get("/").content.decode()

    assert f'title="Logged in as {user.email}"' in page_html, (
        "The user button's tooltip should name the logged in account."
    )
    assert f"Logged in as <strong>{user.email}</strong>" in page_html, (
        "The settings modal should name the logged in account."
    )


@pytest.fixture
def make_uplift_job(
    user: User, repo_mc: Callable, new_treestatus_tree: Callable
) -> Callable[..., UpliftJob]:
    """Create an uplift job to `firefox-beta` for the given source revisions."""

    def _make_uplift_job(
        source_revision_ids: list[int], status: JobStatus, **fields
    ) -> UpliftJob:
        repo = repo_mc(SCMType.GIT, name="firefox-beta", approval_required=True)
        new_treestatus_tree(tree=repo.name, status=TreeStatus.OPEN)

        assessment = UpliftAssessment.objects.create(
            user=user,
            user_impact="Test impact",
            risk_level_explanation="Low risk",
            string_changes="None",
        )
        submission = UpliftSubmission.objects.create(
            requested_by=user,
            assessment=assessment,
            requested_revision_ids=source_revision_ids,
        )
        job = UpliftJob.objects.create(
            target_repo=repo, status=status, submission=submission, **fields
        )
        revisions = [
            Revision.objects.create(revision_id=revision_id)
            for revision_id in source_revision_ids
        ]
        job.add_revisions(revisions)
        job.sort_revisions(revisions)
        return job

    return _make_uplift_job


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_landed_uplift_job_view(client: Client, make_uplift_job: Callable):
    job = make_uplift_job([123, 124], JobStatus.LANDED, created_revision_ids=[501, 502])

    response = client.get(f"/uplift/jobs/{job.id}/")

    assert response.status_code == 200, "The uplift job view should be accessible."
    page_html = response.text
    assert re.search(
        r"Source revisions:</strong>\s*"
        r'<a href="/D123/">D123</a> ← <a href="/D124/">D124</a>',
        page_html,
    ), "The job's source revisions should be listed, in order."
    assert "<strong>Stack:</strong>" not in page_html, (
        "An uplift job's source revisions aren't a stack."
    )
    assert "<strong>Revisions:</strong>" not in page_html, (
        "The job view should not show an empty list of revisions."
    )
    assert re.search(
        r"Uplift revisions:</strong>\s*"
        rf'<a href="{settings.PHABRICATOR_URL}/D501">D501</a> ← '
        rf'<a href="{settings.PHABRICATOR_URL}/D502">D502</a>',
        page_html,
    ), "The created uplift revisions should link to Phabricator."
    assert re.search(r"Target repository:</strong>\s*firefox-beta", page_html), (
        "The target repository should be shown."
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_failed_uplift_job_view(client: Client, make_uplift_job: Callable):
    job = make_uplift_job([123], JobStatus.FAILED, error="It failed.")

    response = client.get(f"/uplift/jobs/{job.id}/")

    assert response.status_code == 200, "The uplift job view should be accessible."
    page_html = response.text
    assert re.search(
        r'Source revision:</strong>\s*<a href="/D123/">D123</a>', page_html
    ), "A single source revision should be labelled in the singular."
    assert re.search(r"Target repository:</strong>\s*firefox-beta", page_html), (
        "The target repository should be shown for a job that didn't land."
    )
    assert "Uplift revision" not in page_html, (
        "A job that created no revisions should not list any."
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("visible_job_revisions")
def test_landing_job_view_keeps_stack(
    client: Client, repo_mc: Callable, make_landing_job: Callable
):
    job = make_landing_job(target_repo=repo_mc(SCMType.GIT), status=JobStatus.LANDED)

    page_html = _fetch_job_view(client, job)

    assert "<strong>Stack:</strong>" in page_html, (
        "A landing job should still show its stack."
    )
    assert "Target repository" not in page_html, (
        "The target repository line is only for uplift jobs."
    )
