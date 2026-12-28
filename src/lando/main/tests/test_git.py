import base64
import datetime
import io
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from textwrap import dedent
from typing import Any
from unittest import mock
from unittest.mock import MagicMock, PropertyMock

import pytest

from lando.main.scm.consts import MergeStrategy
from lando.main.scm.exceptions import (
    PatchConflict,
    SCMException,
    SCMInternalServerError,
    TagAlreadyPresentException,
)
from lando.main.scm.git import GitSCM
from lando.main.scm.helpers import GitPatchHelper


@pytest.mark.parametrize(
    "path,expected",
    (
        ("/non-existent-path", False),
        ("/tmp", False),
        (None, True),  # generate a default path
    ),
)
def test_GitSCM_is_initialised(git_repo: Path, path: str, expected: bool):
    if not path:
        path = str(git_repo)
    scm = GitSCM(path)
    assert scm.repo_is_initialized == expected


def test_GitSCM_str(git_repo: Path):
    path = str(git_repo)
    scm = GitSCM(path)
    scm_str = str(scm)
    assert "Git" in scm_str
    assert path in scm_str


@pytest.mark.parametrize(
    "repo_path,expected",
    (
        ("", True),
        ("/", False),
    ),
)
def test_GitSCM_repo_is_supported(repo_path: str, expected: bool, git_repo: Path):
    scm = GitSCM
    if not repo_path:
        repo_path = str(git_repo)
    assert scm.repo_is_supported(repo_path) == expected, (
        f"{scm} did not correctly report support for {repo_path}"
    )


def test_GitSCM_clone(
    git_repo: Path,
    active_mock: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    clone_path = tmp_path / request.node.name
    scm = GitSCM(str(clone_path))

    mock_git_run = active_mock(scm, "_git_run")

    scm.clone(str(git_repo))

    mock_git_run.assert_any_call("clone", str(git_repo), str(clone_path), cwd="/")
    assert clone_path.exists(), f"New git clone {clone_path} wasn't created"
    assert (clone_path / ".git").exists(), (
        f"New git clone {clone_path} doesn't contain a .git directory"
    )


def test_GitSCM_clean_repo(
    git_repo: Path,
    git_setup_user: Callable,
    active_mock: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    original_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(clone_path), capture_output=True
    ).stdout

    # Create an empty commit that we expect to see rewound, too
    subprocess.run(
        [
            "git",
            "commit",
            "--fixup",
            "reword:HEAD",
            "--no-edit",
        ],
        cwd=str(clone_path),
        check=True,
    )
    # Those two command should not raise exceptions
    new_file = create_git_commit(clone_path)

    new_untracked_file = clone_path / "new_untracked_file"
    new_untracked_file.write_text("test", encoding="utf-8")

    mock_git_run = active_mock(scm, "_git_run")

    scm.clean_repo()

    mock_git_run.assert_called_with("clean", "-fdx", cwd=str(clone_path))
    mock_git_run.assert_any_call(
        "reset", "--hard", f"origin/{scm.default_branch}", cwd=str(clone_path)
    )
    current_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(clone_path), capture_output=True
    ).stdout
    assert current_commit == original_commit, (
        f"`clean_repo` should rewind to {original_commit}, got {current_commit}."
    )
    assert not new_file.exists(), (
        f"`clean_repo` should remove the new commit's file: {new_file}"
    )


@pytest.mark.parametrize(
    "current_gitattributes,new_gitattributes",
    (
        (None, "* !diff"),
        ("* !diff", None),
        ("", "* !diff"),
        ("* !diff", "* !diff"),
        ("* !diff", ""),
    ),
)
def test_GitSCM_clean_repo_gitattributes(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    current_gitattributes: str | None,
    new_gitattributes: str | None,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    attributes_file = clone_path / ".git" / "info" / "attributes"

    if current_gitattributes is None:
        attribute_mtime = 0
    else:
        with open(attributes_file, "w") as file:
            file.write(current_gitattributes)
        attribute_mtime = attributes_file.stat().st_mtime

    scm.clean_repo(attributes_override=new_gitattributes)

    new_attribute_mtime = attributes_file.stat().st_mtime

    expected_gitattributes = (
        # We want to allow empty strings to go through, so we need an explicit
        # comparison to None.
        new_gitattributes if new_gitattributes is not None else current_gitattributes
    )
    with open(attributes_file, "r") as file:
        assert file.read() == expected_gitattributes, (
            f"{attributes_file} contents does not match expected overrides"
        )

    if new_gitattributes == current_gitattributes or new_gitattributes is None:
        assert new_attribute_mtime == attribute_mtime, (
            f"{attributes_file} with same content should not have been modified"
        )


def _list_branches(clone_path: Path) -> list[str]:
    """Return all local branch names in `clone_path`."""
    result = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        cwd=str(clone_path),
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.splitlines()


@pytest.mark.parametrize("checked_out_branch", ["lando-2025-01-01T120000", "main"])
def test_GitSCM_idle_maintenance(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    checked_out_branch: str,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    lando_branches = [
        "lando-2025-01-01T120000",
        "lando-2025-04-30T135037",
        "lando-2025-05-01T022525",
    ]
    for branch in lando_branches:
        subprocess.run(["git", "branch", branch], cwd=str(clone_path), check=True)
    subprocess.run(
        ["git", "branch", "feature-keep-me"], cwd=str(clone_path), check=True
    )

    subprocess.run(
        ["git", "checkout", checked_out_branch], cwd=str(clone_path), check=True
    )

    scm.idle_maintenance()

    remaining = _list_branches(clone_path)
    assert all(not branch.startswith("lando-") for branch in remaining), (
        f"All `lando-*` branches should have been deleted; got {remaining}."
    )
    assert "feature-keep-me" in remaining, (
        "Non-`lando-*` branches should be left alone."
    )
    assert scm.default_branch in remaining, "Default branch should still exist."


def test_GitSCM_maintenance_noop_without_lando_branches(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    branches_before = _list_branches(clone_path)

    scm.idle_maintenance()

    assert _list_branches(clone_path) == branches_before, (
        "`maintenance` should be a no-op when there are no `lando-*` branches."
    )


def remove_git_version_from_patch(patch: str) -> str:
    """Return a patch with the Git version stripped."""
    return re.sub(r"\d+(\.\d+)+$", "", patch)


def test_GitSCM_apply_get_patch(git_repo: Path, git_patch: Callable):
    scm = GitSCM(str(git_repo))

    # Choose the patch to apply wisely: the original patch may have a `[PATCH]`
    # in the subject that will get stripped on on application and subsequent export,
    # leading to a spurious test failure when comparing output to expected.
    patch = git_patch()

    ph = GitPatchHelper.from_string_io(io.StringIO(patch))

    author_name, author_email = ph.parse_author_information()
    author = f"{author_name} <{author_email}>"
    scm.apply_patch(
        ph.get_diff(), ph.get_commit_description(), author, ph.get_timestamp()
    )

    commit = scm.describe_commit()

    expected_patch = patch
    new_patch = scm.get_patch(commit.hash)

    assert new_patch, f"Empty patch unexpectedly generated for {commit.hash}"

    # The git version stamp varies. Strip it from the output before comparing.
    no_version_patch = remove_git_version_from_patch(new_patch)

    assert no_version_patch == expected_patch


def test_GitSCM_apply_get_patch_merge(
    git_repo: Path,
    git_patch: Callable,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    scm = GitSCM(str(git_repo))

    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    main_branch = "main"
    scm = GitSCM(str(clone_path), default_branch=main_branch)
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    # Create a new commit on a branch for merging
    create_git_commit(clone_path)
    scm.head_ref()

    # Switch to target branch and create another commit.
    target_branch = "target"
    subprocess.run(
        ["git", "switch", "-c", target_branch, "HEAD^"], cwd=str(clone_path), check=True
    )

    # Choose the patch to apply wisely: the original patch may have a `[PATCH]`
    # in the subject that will get stripped on on application and subsequent export,
    # leading to a spurious test failure when comparing output to expected.
    patch = git_patch()
    ph = GitPatchHelper.from_string_io(io.StringIO(patch))
    author_name, author_email = ph.parse_author_information()
    author = f"{author_name} <{author_email}>"
    scm.apply_patch(
        ph.get_diff(), ph.get_commit_description(), author, ph.get_timestamp()
    )

    # Merge feature into main
    subprocess.run(["git", "switch", main_branch], cwd=str(clone_path), check=True)
    strategy = MergeStrategy.THEIRS
    commit_msg = f"Merge main into feature with strategy {strategy}"
    merge_commit = scm.merge_onto(commit_msg, target_branch, strategy)

    commit = scm.describe_commit(merge_commit)
    merge_patch_helper = scm.get_patch_helper(commit.hash)

    assert merge_patch_helper is None


def test_GitSCM_apply_patch_git(git_repo: Path, git_patch: Callable):
    scm = GitSCM(str(git_repo))

    # Get patch content as bytes
    patch_str = git_patch()
    patch_bytes = patch_str.encode("utf-8")

    # Apply patch using the new method
    scm.apply_patch_git(patch_bytes)

    commit = scm.describe_commit()

    expected_patch = patch_str
    new_patch = scm.get_patch(commit.hash)

    assert new_patch, f"Empty patch unexpectedly generated for {commit.hash}"

    # The git version stamp varies. Strip it from the output before comparing.
    no_version_patch = remove_git_version_from_patch(new_patch)

    assert no_version_patch == expected_patch


def test_GitSCM_apply_patch_git_base64(git_repo: Path, git_patch: Callable):
    scm = GitSCM(str(git_repo))

    patch_str = git_patch()
    patch_b64 = base64.b64encode(patch_str.encode("utf-8")).decode("ascii")

    patch_bytes = base64.b64decode(patch_b64)
    scm.apply_patch_git(patch_bytes)

    commit = scm.describe_commit()

    expected_patch = patch_str
    new_patch = scm.get_patch(commit.hash)

    assert new_patch, f"Empty patch unexpectedly generated for {commit.hash}"

    # The git version stamp varies. Strip it from the output before comparing.
    no_version_patch = remove_git_version_from_patch(new_patch)

    assert no_version_patch == expected_patch


def test_GitSCM_apply_patch_git_empty_commits(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """Patches without a diff are applied as empty commits, with their message intact."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=clone_path, capture_output=True, check=True, text=True
        ).stdout

    base = git("rev-parse", "HEAD").strip()

    # Mix empty and non-empty commits, with and without a message body.
    git("commit", "--allow-empty", "-m", "empty, subject only")
    (clone_path / "some-file").write_text("content\n", encoding="utf-8")
    git("add", "some-file")
    git("commit", "-m", "not empty, subject only")
    git("commit", "--allow-empty", "-m", "empty, with body", "-m", "The body.")

    log_command = ("log", "--reverse", "--format=%T%n%B", f"{base}..HEAD")
    expected_log = git(*log_command)
    patches = git("format-patch", "--always", "--no-signature", "--stdout", base)
    git("reset", "--hard", base)

    scm.apply_patch_git(patches.encode("utf-8"))

    assert git(*log_command) == expected_log, (
        "Applied commits should have the same trees and messages as the originals."
    )


def test_GitSCM_apply_patch_git_aborts_on_failure(
    git_repo: Path,
    git_patch: Callable,
):
    scm = GitSCM(str(git_repo))

    rebase_apply = Path(git_repo) / ".git" / "rebase-apply"

    # Ensure the repo is clean.
    assert not rebase_apply.exists()

    # Apply a bad patch.
    with pytest.raises(SCMException):
        scm.apply_patch_git(b"blah")

    # Ensure the `rebase-apply` directory is gone.
    assert not rebase_apply.exists(), (
        "`rebase-apply` dir was not cleaned up after failed git am"
    )


DIFF_WITH_IGNORED_JSON = """\
diff --git a/ignored.json b/ignored.json
new file mode 100644
index 0000000..e69de29
--- /dev/null
+++ b/ignored.json
@@
+{"key": "value"}
"""


def test_GitSCM_apply_patch_includes_ignored_files(
    git_repo: Path,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    git_setup_user: Callable,
):
    scm = GitSCM(str(git_repo))

    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    main_branch = "main"
    scm = GitSCM(str(clone_path), default_branch=main_branch)
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    # Add .gitignore that ignores `ignored.json`.
    (clone_path / ".gitignore").write_text("ignored.json\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=clone_path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "add .gitignore"], cwd=clone_path, check=True
    )

    # Apply the patch.
    commit_msg = "add ignored.json"
    author = "Patch Author <author@example.com>"
    commit_date = "Thu, 1 Jan 1970 00:00:00 +0000"
    scm.apply_patch(DIFF_WITH_IGNORED_JSON, commit_msg, author, commit_date)

    # Check that ignored.json is tracked
    result = subprocess.run(
        ["git", "ls-files", "ignored.json"],
        cwd=clone_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert result == "ignored.json", "`ignored.json` was not tracked after patch apply."

    # Check that the commit message matches.
    last_commit_msg = subprocess.run(
        ["git", "log", "-1", "--pretty=%B"],
        cwd=clone_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert last_commit_msg == commit_msg, "Commit message did not match."

    # Check that ignored.json is part of that commit.
    files_in_commit = subprocess.run(
        ["git", "show", "--pretty=", "--name-only", "HEAD"],
        cwd=clone_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "ignored.json" in files_in_commit, (
        "`ignored.json` not found in committed files."
    )


def test_GitSCM_describe_commit(git_repo: Path):
    scm = GitSCM(str(git_repo))

    commit = scm.describe_commit()
    prev_commit = scm.describe_commit("HEAD^")

    assert commit.hash, "Hash missing"
    assert len(commit.hash) == 40, "Incorrect hash length"
    assert commit.parents, "Non-initial commit should have parents"
    assert commit.author == "Test User <test@example.com>"
    assert commit.datetime == datetime.datetime.fromtimestamp(0, datetime.timezone.utc)
    assert (
        commit.desc
        == """add another file
"""
    )
    assert len(commit.files) == 1
    assert "test.txt" in commit.files

    assert prev_commit.hash, "Hash missing"
    assert not prev_commit.parents, "Initial commit should not have parents"
    assert prev_commit.author == "Test User <test@example.com>"
    assert prev_commit.datetime == datetime.datetime.fromtimestamp(
        0, datetime.timezone.utc
    )
    assert (
        prev_commit.desc
        == """initial commit
"""
    )
    assert len(prev_commit.files) == 1
    assert "README" in prev_commit.files


def test_GitSCM_changed_files_and_diff(git_repo: Path):
    scm = GitSCM(str(git_repo))

    assert scm.changed_files() == [], "A clean working tree should report no changes."
    assert scm.working_directory_diff() == "", "A clean working tree should be empty."

    (git_repo / "test.txt").write_text("modified content\n")

    assert scm.changed_files() == ["test.txt"], (
        "`changed_files` should list the modified file."
    )

    diff = scm.working_directory_diff()
    assert "test.txt" in diff, "The diff should reference the modified file."
    assert "modified content" in diff, "The diff should include the new content."


def test_GitSCM_describe_local_changes(
    git_repo: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))

    file1 = create_git_commit(clone_path)
    file2 = create_git_commit(clone_path)

    changes = scm.describe_local_changes()

    assert file1.name in changes[0].files
    assert file2.name in changes[1].files


def test_GitSCM_describe_local_changes_with_explicit_target_cset(
    git_repo: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    # Clone the repo into a new directory
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))

    # Create a base commit
    base_commit_file = create_git_commit(clone_path)
    base_commit_sha = scm.head_ref()

    # Create two more commits
    second_commit_file = create_git_commit(clone_path)
    third_commit_file = create_git_commit(clone_path)

    # Now get commits since the base commit explicitly
    commits = scm.describe_local_changes(base_cset=base_commit_sha)

    # We expect exactly two new commits
    assert len(commits) == 2, "Expected exactly two commits since the base commit."

    changed_files = [file for commit in commits for file in commit.files]

    assert second_commit_file.name in changed_files
    assert third_commit_file.name in changed_files
    assert base_commit_file.name not in changed_files, (
        "Base commit file should not appear in local changes."
    )


@pytest.mark.parametrize("target_cs", [None, "main", "dev", "git-ref"])
def test_GitSCM_update_repo(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
    target_cs: str,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    original_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(clone_path),
        capture_output=True,
    ).stdout

    if target_cs == "git-ref":
        # Special case for a naked git reference
        target_cs = original_commit.decode("utf-8").strip()
    elif target_cs:
        original_commit = subprocess.run(
            ["git", "rev-parse", f"origin/{target_cs}"],
            cwd=str(clone_path),
            capture_output=True,
        ).stdout

    # Create an empty commit that we expect to see rewound, too
    subprocess.run(
        [
            "git",
            "commit",
            "--fixup",
            "reword:HEAD",
            "--no-edit",
        ],
        cwd=str(clone_path),
        check=True,
    )
    create_git_commit(clone_path)

    attributes_override = "some/weird/file diff"

    scm.update_repo(str(git_repo), target_cs, attributes_override=attributes_override)

    current_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(clone_path), capture_output=True
    ).stdout
    assert current_commit == original_commit, (
        f"Not on original_commit {original_commit} updating repo: {current_commit}"
    )

    current_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(clone_path),
        capture_output=True,
    ).stdout
    assert current_branch.startswith(b"lando-"), (
        f"Not on a work branch after update_repo: {current_branch}"
    )

    gitattributes = clone_path / ".git" / "info" / "attributes"
    with open(gitattributes, "r") as f:
        assert f.read() == attributes_override, (
            f".gitattributes override not in {gitattributes}"
        )


@pytest.mark.parametrize(
    "on_parent",
    [
        False,
        # XXX: changeset_descriptions doesn't work when update_repo has been used with a commit rev
        # as the target_cs. This is generally used when grafting a revision for Try, which
        # doesn't use changeset_descriptions, so we tolerate this for now.
        #
        # True,
    ],
)
def test_GitSCM_changeset_descriptions_on_workbranch(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
    on_parent: str,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    target_cs = ""
    if on_parent:
        target_cs = scm.describe_commit().parents[0]

    scm.update_repo(str(git_repo), target_cs)

    create_git_commit(clone_path)

    assert len(scm.changeset_descriptions()) == 1, (
        "Incorrect number of commit from the local changeset"
    )


@pytest.mark.parametrize("push_target", [None, "main", "dev"])
def test_GitSCM_push(
    git_repo: Path,
    git_setup_user: Callable,
    active_mock: Callable,
    push_target: str | None,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    default_branch = "dev"
    scm = GitSCM(str(clone_path), default_branch=default_branch)
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    create_git_commit(clone_path)

    new_untracked_file = clone_path / "new_untracked_file"
    new_untracked_file.write_text("test", encoding="utf-8")

    mock_git_run = active_mock(scm, "_git_run")

    scm.push(str(git_repo), push_target)

    if not push_target:
        push_target = default_branch
    mock_git_run.assert_called_with(
        "push", str(git_repo), f"HEAD:{push_target}", cwd=str(clone_path)
    )


@pytest.fixture
def mock_github_authenticated_url(monkeypatch: pytest.MonkeyPatch):
    mock_authenticated_url = PropertyMock()

    mock_authenticated_url.return_value = (
        "ssh+git:ghs_yolo@github.com/some-org/some-repo"
    )

    monkeypatch.setattr(
        "lando.utils.github.GitHub.authenticated_url", mock_authenticated_url
    )

    return mock_authenticated_url


def test_GitSCM_push_github_authenticated_url(
    git_repo: Path, mock_github_authenticated_url: mock.Mock
):
    scm = GitSCM(str(git_repo))
    scm._git_run = MagicMock()

    scm.push("https://github.com/some/repo")

    assert scm._git_run.call_count >= 1, "_git_run wasn't called when pushing"
    assert mock_github_authenticated_url.call_count == 1, (
        "GitHub.authenticated_url wasn't accessed when pushing to a github-like URL"
    )
    assert "git:ghs_yolo@github.com" in scm._git_run.call_args[0][1], (
        "GitHub authenticated_url was not found in rewritten push_path"
    )


@pytest.mark.parametrize(
    "string,should_be_redacted",
    [("user:password", True), ("user", False), ("guage@2x.png", False)],
)
def test_GitSCM_git_run_redact_url_userinfo(
    git_repo: Path, string: str, should_be_redacted: bool
):
    scm = GitSCM(str(git_repo))
    with pytest.raises(SCMException) as exc:
        scm.push(
            f"http://{string}@this-shouldn-t-resolve-otherwise-this-will-timeout-and-this-test-will-take-longer/some/repo"
        )

    if should_be_redacted:
        assert string not in exc.value.out
        assert string not in exc.value.err
        assert string not in str(exc.value)
        assert string not in repr(exc.value)
        assert "[REDACTED]" in str(exc.value)
    else:
        assert string in str(exc.value)
        assert string in repr(exc.value)
        assert "[REDACTED]" not in str(exc.value)


@pytest.mark.parametrize("strategy", [None, MergeStrategy.OURS, MergeStrategy.THEIRS])
def test_GitSCM_merge_onto(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
    strategy: MergeStrategy | None,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    main_branch = "main"
    scm = GitSCM(str(clone_path), default_branch=main_branch)
    scm.clone(str(git_repo))

    git_setup_user(str(clone_path))

    # Create a new commit on a branch for merging
    main_commit_file = create_git_commit(clone_path)
    main_commit = scm.head_ref()

    # Switch to target branch and create another commit.
    target_branch = "target"
    subprocess.run(
        ["git", "switch", "-c", target_branch, "HEAD^"], cwd=str(clone_path), check=True
    )
    target_commit_file = create_git_commit(clone_path)
    target_commit = scm.head_ref()

    # Merge feature into main
    subprocess.run(["git", "switch", main_branch], cwd=str(clone_path), check=True)
    commit_msg = f"Merge main into feature with strategy {strategy}"
    merge_commit = scm.merge_onto(commit_msg, target_branch, strategy)

    # Assert we are on the correct branch.
    current_branch = (
        subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=str(clone_path),
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    current_sha = scm.head_ref()
    assert current_branch == main_branch, (
        "`merge_onto` incorrectly changed the current branch."
    )
    assert current_sha == merge_commit, (
        "`merge_onto` did not leave the repo on the merge commit."
    )

    # Confirm the new commit has two parents.
    parents = (
        subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", merge_commit],
            cwd=str(clone_path),
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
        .split()
    )
    # Len is 3 here due to 2 parents + the commit itself.
    assert len(parents) == 3, f"Expected merge commit with 2 parents, got: {parents}"

    assert main_commit in parents and target_commit in parents, (
        "Unexpected merge parents."
    )
    assert commit_msg in scm.changeset_descriptions(), (
        "Commit message is not found in descriptions."
    )

    file_to_check = target_commit_file
    expected_sha = None
    if strategy == "ours":
        # The file in the merge commit should be the same as `main`.
        file_to_check = main_commit_file
        expected_sha = main_commit
    elif strategy == "theirs":
        # The file in the merge commit should be the same as `target`.
        file_to_check = target_commit_file
        expected_sha = target_commit

    # # Get the contents of the file at the merge commit.
    merged_file = subprocess.run(
        ["git", "show", f"{merge_commit}:{file_to_check.name}"],
        cwd=clone_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Get expected content based on strategy.
    if expected_sha:
        expected_content = subprocess.run(
            ["git", "show", f"{expected_sha}:{file_to_check.name}"],
            cwd=clone_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        assert all({merged_file, expected_content}), (
            "File contents should be non-empty."
        )

        assert merged_file == expected_content, (
            f"File contents did not match expected for strategy {strategy}"
        )


def test_GitSCM_merge_onto_fast_forward(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Create base commit on main.
    create_git_commit(clone_path)

    # Create a feature branch and add a commit.
    subprocess.run(["git", "switch", "-c", "feature"], cwd=clone_path, check=True)
    create_git_commit(clone_path)
    feature_commit = scm.head_ref()

    # Switch back to base.
    subprocess.run(["git", "switch", "main"], cwd=clone_path, check=True)
    base_commit = scm.head_ref()

    # Merge (should fast-forward).
    commit_msg = "Fast-forward merge"
    new_head = scm.merge_onto(commit_msg, feature_commit, strategy=None)

    # Check that the HEAD matches the feature commit (i.e. fast-forward happened)
    assert new_head == feature_commit, (
        "Returned head for `main` should point to the same SHA as `feature`."
    )
    assert new_head != base_commit, (
        "Returned head for `main` should not point to the old base."
    )
    assert scm.head_ref() == feature_commit, (
        "Current head should point to the same SHA as `feature`."
    )
    assert scm.head_ref() != base_commit, (
        "Returned head for `main` should not point to the old base."
    )

    # Check that no merge commit was created.
    parents = (
        subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", new_head],
            cwd=clone_path,
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split()
    )

    assert len(parents) == 2, (
        "Fast-forward should have one parent (i.e. no merge commit)."
    )


def test_GitSCM_tag(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Create a new commit and get its SHA
    create_git_commit(clone_path)
    commit_sha = (
        subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=clone_path,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )

    # Tag the current commit
    tag_name = "v1.0"
    scm.tag(tag_name, None)

    # Check that the tag exists
    tag_output = (
        subprocess.run(
            ["git", "tag", "--list"], cwd=clone_path, capture_output=True, check=True
        )
        .stdout.decode()
        .splitlines()
    )

    assert tag_name in tag_output, f"New tag {tag_name} should be present in tags list."

    # Check the tag points to the expected commit
    tag_sha = (
        subprocess.run(
            ["git", "rev-list", "-n", "1", tag_name],
            cwd=clone_path,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )

    assert tag_sha == commit_sha, "Tag should point to expected commit."


def test_GitSCM_tag_retag(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
    caplog: pytest.LogCaptureFixture,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    old_commit = scm.head_ref()

    # Create a new commit and get its SHA
    create_git_commit(clone_path)

    # Tag the current commit
    tag_name = "v1.0"
    scm.tag(tag_name, None)

    scm.tag(tag_name, "HEAD")
    assert "already exists, but points to the desired target" in caplog.text, (
        "No warning that the tag was already present."
    )

    with pytest.raises(TagAlreadyPresentException):
        scm.tag(tag_name, old_commit)


def test_GitSCM_tag_rejects_option_injection(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """Verify that `--` separator prevents git option injection via `target`."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Attempting to use `--file` as a target should fail as an invalid ref,
    # not read a file from disk.
    with pytest.raises(SCMException):
        scm.tag("test-tag", "--file=/etc/passwd")

    # Verify no tag was created.
    tag_output = subprocess.run(
        ["git", "tag", "--list"],
        cwd=clone_path,
        capture_output=True,
        check=True,
    ).stdout.decode()

    assert "test-tag" not in tag_output, (
        "No tag should be created from an option-injection attempt."
    )


def test_GitSCM_merge_onto_rejects_option_injection(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """Verify that `--` separator prevents git option injection via `target`."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Attempting to use a git option as a target should fail as an invalid ref,
    # not be interpreted as a git option.
    with pytest.raises(SCMException):
        scm.merge_onto(
            commit_message="test merge",
            target="--strategy-option=theirs",
            strategy=None,
        )


def test_GitSCM_process_merge_conflict_no_reject(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    conflict_message = dedent("""\
        Problem while applying patch in revision 264890:

        Checking patch test.txt...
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

        error: patch failed: test.txt:209
        Hunk #1 succeeded at 404 (offset 185 lines).
        Applying patch test.txt with 1 reject...
        Hunk #1 applied cleanly.
        Rejected hunk #2.
        error: patch failed: that-other-file.txt:209
        Rejected hunk #1.""").strip()

    error_breakdown = scm.process_merge_conflict("wherever", 42, conflict_message)

    assert (
        "while searching for:"
        in error_breakdown["rejects_paths"]["test.txt"]["content"]
    ), "Missing details from `content` in rejects_paths for test.txt"
    assert (
        "error reading rejects file"
        in error_breakdown["rejects_paths"]["that-other-file.txt"]["content"]
    ), "Missing default message from `content` in rejects_paths for that-other-file.txt"


def test_GitSCM_add_diff_from_patches(
    git_patch: Callable,
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Normal, Binary, and DOS-LE patches
    patches = git_patch(0) + git_patch(2) + git_patch(3)
    # Manually re-created based on the patches above.
    expected_diff = dedent("""
        diff --git a/.gitattributes b/.gitattributes
        new file mode 100644
        index 0000000..358bd01
        --- /dev/null
        +++ b/.gitattributes
        @@ -0,0 +1 @@
        +almost-not-binary diff
        diff --git a/almost-not-binary b/almost-not-binary
        new file mode 100644
        index 0000000..226cdd7
        --- /dev/null
        +++ b/almost-not-binary
        @@ -0,0 +1,2 @@
        +\x00\x01£j*.0emm.com
        +*.advisor.ws
        diff --git a/test-dos.txt b/test-dos.txt
        new file mode 100644
        index 0000000..f04873a
        --- /dev/null
        +++ b/test-dos.txt
        @@ -0,0 +1,2 @@
        +one DOS-terminated line in the file\r
        +one DOS-terminated line\r
        diff --git a/test.txt b/test.txt
        index 2a02d41..45e9938 100644
        --- a/test.txt
        +++ b/test.txt
        @@ -1 +1,2 @@
         TEST
        +adding another line
        diff --git a/test2.txt b/test2.txt
        new file mode 100644
        index 0000000..7898192
        --- /dev/null
        +++ b/test2.txt
        @@ -0,0 +1 @@
        +a
        """).lstrip()

    diff = scm.add_diff_from_patches(patches)
    assert diff == expected_diff, "Did not generate expected diff from patches"


def test_GitSCM_add_diff_from_patches__add_remove_files_multiple_commits(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """Test that adding and removing a file in different commits results in an empty diff."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Create a revision.patches equivalent.
    some_file = clone_path / "some-file"
    with some_file.open("w") as f:
        f.write("this is a test")
    subprocess.run(["git", "add", "-A"], cwd=clone_path)
    subprocess.run(["git", "commit", "-m", "add file"], cwd=clone_path)
    some_file.unlink()
    subprocess.run(["git", "add", "-A"], cwd=clone_path)
    subprocess.run(["git", "commit", "-m", "delete file"], cwd=clone_path)
    patches = subprocess.run(
        ["git", "format-patch", "HEAD^^", "--stdout"],
        capture_output=True,
        cwd=clone_path,
    ).stdout.decode("utf-8")

    # Reset repo back to origin.
    subprocess.run(["git", "reset", "--hard", "origin/main"], cwd=clone_path)

    # Generate diff.
    diff = scm.add_diff_from_patches(patches)

    assert diff == "", "diff should be an empty string since no files were added"


def test_GitSCM_add_diff_from_patches__empty_commit(
    git_patch: Callable,
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """Test that an empty commit among the patches does not affect the diff."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "empty"], cwd=clone_path, check=True
    )
    empty_patch = subprocess.run(
        ["git", "format-patch", "--always", "-1", "--stdout"],
        capture_output=True,
        cwd=clone_path,
        check=True,
        text=True,
    ).stdout
    subprocess.run(
        ["git", "reset", "--hard", "origin/main"], cwd=clone_path, check=True
    )

    expected_diff = scm.add_diff_from_patches(git_patch())
    assert expected_diff, "The non-empty patch should generate a diff."

    diff = scm.add_diff_from_patches(empty_patch + git_patch())
    assert diff == expected_diff, "The empty commit should not affect the diff."


# Bug 2059348. This is protected by the CommitMessageCheck blocker.
@pytest.mark.xfail(
    reason="Git itself is not immune to diffs smuggled in the commit message when dealing with plain patch files."
)
def test_GitSCM_add_diff_from_patches_diff_injection(
    git_patch: Callable,
    diff_to_git_patch: Callable,
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    commit_desc = """\
add a

Some comment.

diff --git a/b b/b
new file mode 100644
index 00000000..72943a16
--- /dev/null
+++ b/b
@@ -0,0 +1 @@
+bbb
    """.strip()

    diff = """\
diff --git a/a b/a
new file mode 100644
index 00000000..72943a16
--- /dev/null
+++ b/a
@@ -0,0 +1 @@
+aaa
""".strip()

    # Normal, then diff injection.
    patches = git_patch(0) + diff_to_git_patch(diff, commit_description=commit_desc)

    diff = scm.add_diff_from_patches(patches)
    assert "diff --git a/a b/a" in diff
    assert "diff --git a/b b/b" not in diff, "Diff injection!"


@pytest.mark.parametrize("has_changes", (True, False))
def test_GitSCM_format_stack_amend_with_changes(
    has_changes: bool,
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    """Test format_stack_amend when there are changes to amend."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    # Create a commit with a file.
    created_file = create_git_commit(clone_path)
    original_commit = scm.head_ref()

    # Modify the existing file, simulating autoformatting changes.
    if has_changes:
        created_file.write_text("autoformatted content", encoding="utf-8")

    result = scm.format_stack_amend()

    if has_changes:
        assert result is not None, (
            "`format_stack_amend` should return a SHA when changes exist."
        )
        assert isinstance(result, str), (
            "`format_stack_amend` should return a SHA string."
        )

        new_commit = scm.head_ref()
        assert new_commit != original_commit, (
            "Commit SHA should change when amending with changes"
        )
        assert result == new_commit, "Returned SHA should match the new HEAD"
    else:
        assert result is None, (
            "`format_stack_amend` should return `None` when no changes exist."
        )

        # The commit SHA should remain unchanged.
        current_commit = scm.head_ref()
        assert current_commit == original_commit, (
            "Commit SHA should not change when there are no changes to amend."
        )


def test_GitSCM_commit_exists(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    create_git_commit: Callable,
):
    """Test commit_exists method returns correct values."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    existing_commit = scm.head_ref()
    assert scm.commit_exists(existing_commit), (
        f"`commit_exists` should return `True` for existing commit {existing_commit}."
    )

    create_git_commit(clone_path)
    new_commit = scm.head_ref()
    assert scm.commit_exists(new_commit), (
        f"`commit_exists` should return `True` for new commit {new_commit}."
    )

    fake_commit = "0000000000000000000000000000000000000000"
    assert not scm.commit_exists(fake_commit), (
        f"`commit_exists` should return `False` for non-existent commit {fake_commit}."
    )

    assert not scm.commit_exists("this-is-not-a-valid-commit"), (
        "`commit_exists` should return `False` for invalid commit reference."
    )


def clone_git_repo(
    git_repo: Path, clone_path: Path, git_setup_user: Callable
) -> GitSCM:
    """Clone `git_repo` into `clone_path` and return a configured `GitSCM`."""
    clone_path.mkdir()
    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))
    return scm


def test_GitSCM_supports_3way_apply(git_repo: Path):
    """Git supports the reconstruct-at-base 3-way landing flow."""
    scm = GitSCM(str(git_repo))
    assert scm.supports_3way_apply is True, (
        "`supports_3way_apply` should return `True` for Git."
    )


def test_GitSCM_reset_to_commit(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
):
    """`reset_to_commit` moves the work branch back to the given commit."""
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    base_commit = scm.head_ref()
    apply_patch(scm, three_way_base_diff, "Add base content")
    assert scm.head_ref() != base_commit, "A new commit should advance `HEAD`."

    scm.reset_to_commit(base_commit)
    assert scm.head_ref() == base_commit, (
        "`reset_to_commit` should move `HEAD` back to the base commit."
    )


def test_GitSCM_reset_to_commit_removes_leftovers(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """An abandoned attempt's leftovers do not survive the reset.

    A rejected `git apply --reject` leaves `.rej` files, and `apply_patch` stages
    with `add -A -f`, so they reach the next commit unless the reset removes them.
    """
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)
    base_commit = scm.head_ref()

    checkout = Path(scm.path)
    (checkout / "test.txt.rej").write_text("rejected hunk\n")
    (checkout / ".gitignore").write_text("ignored.txt\n")
    (checkout / "ignored.txt").write_text("ignored\n")

    scm.reset_to_commit(base_commit)

    assert not (checkout / "test.txt.rej").exists(), (
        "The reset should remove the reject file."
    )
    assert not (checkout / "ignored.txt").exists(), (
        "The reset should remove ignored files, which `add -A -f` would stage."
    )


def test_GitSCM_rebase_onto_recovers_context_shift(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_context_shift_diff: str,
    three_way_patch_diff: str,
):
    """`rebase_onto` 3-way merges across an unrelated context shift."""
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    # On the target branch, change an unrelated line, shifting context.
    apply_patch(scm, three_way_context_shift_diff, "Shift context on target")
    target_tip = scm.head_ref()

    # On a work branch from the base, change a different line.
    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_patch_diff, "Apply the patch on the work branch")

    scm.rebase_onto(target_tip, base_commit)

    assert scm.describe_commit().parents == [target_tip], (
        "Rebased commit's parent should be the target tip."
    )
    merged = scm.read_checkout_file("test.txt")
    assert "line6 changed on tip" in merged, "Target change should survive the rebase."
    assert "line8 modified by patch" in merged, (
        "Work-branch change should survive the rebase."
    )


def test_GitSCM_rebase_onto_raises_on_conflict(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_conflicting_diff: str,
    three_way_patch_diff: str,
):
    """`rebase_onto` raises `PatchConflict` and aborts on a true conflict."""
    clone_path = tmp_path / request.node.name
    scm = clone_git_repo(git_repo, clone_path, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    # Both branches change the same line, so the rebase cannot merge cleanly.
    apply_patch(scm, three_way_conflicting_diff, "Change the patched line on target")
    target_tip = scm.head_ref()

    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_patch_diff, "Apply the patch on the work branch")

    with pytest.raises(PatchConflict) as exc_info:
        scm.rebase_onto(target_tip, base_commit)

    # The raised conflict should carry the conflicting path, its content, and the
    # changeset so `process_merge_conflict` can build a breakdown after the abort.
    conflicts = exc_info.value.conflicts
    assert "test.txt" in conflicts, (
        "`PatchConflict.conflicts` should record the conflicting path."
    )
    assert "<<<<<<<" in conflicts["test.txt"]["content"], (
        "Captured conflict content should include the conflict markers."
    )
    assert conflicts["test.txt"]["changeset_id"], (
        "Captured conflict should include the changeset that last touched the path."
    )

    conflict_diff = exc_info.value.conflict_diff
    assert conflict_diff.startswith("diff --git a/test.txt b/test.txt"), (
        "`conflict_diff` should be a plain unified diff, not a combined `diff --cc`."
    )
    assert "+<<<<<<<" in conflict_diff, (
        "`conflict_diff` should add the conflict markers to the file."
    )
    assert "\n line1\n" in conflict_diff, (
        "`conflict_diff` should carry the whole file, not just the conflict's context."
    )

    git_dir = clone_path / ".git"
    assert not (git_dir / "rebase-merge").exists(), (
        "A conflicting rebase should be aborted, leaving no rebase state."
    )
    assert not (git_dir / "rebase-apply").exists(), (
        "A conflicting rebase should be aborted, leaving no rebase state."
    )


def test_GitSCM_breakdown_from_conflicts_is_pure(git_repo: Path):
    """`breakdown_from_conflicts` builds the breakdown purely from its input.

    The `changeset_id` is taken from the input, not looked up in the repo: the
    fabricated value below does not exist in `git_repo`, yet it appears verbatim.
    """
    scm = GitSCM(str(git_repo))
    conflicts = {
        "dir/file.txt": {
            "content": "<<<<<<< conflict diff",
            "changeset_id": "deadbeef",
        },
    }

    breakdown = scm.breakdown_from_conflicts("https://example.test/repo", 42, conflicts)

    assert breakdown["revision_id"] == 42, "The revision ID should be carried through."
    assert breakdown["failed_paths"] == [
        {
            "path": "dir/file.txt",
            "url": "https://example.test/repo/tree/deadbeef/dir/file.txt",
            "changeset_id": "deadbeef",
        }
    ], "`failed_paths` should be built from the input changeset."
    assert breakdown["rejects_paths"]["dir/file.txt"] == {
        "path": "dir/file.txt.rej",
        "content": "<<<<<<< conflict diff",
    }, "`rejects_paths` should carry the input content."


@pytest.mark.parametrize(
    "method_name, method_args",
    (
        ("add_diff_from_patches", {"patches": ""}),
        (
            "apply_patch",
            {
                "diff": "",
                "commit_description": "",
                "commit_author": "",
                "commit_date": "",
            },
        ),
        ("apply_patch_git", {"patch_bytes": b""}),
    ),
)
def test_GitSCM__detect_patch_conflict(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    method_name: str,
    method_args: dict[str, Any],
):
    """Tests that select methods correctly transform generic SCMException into PatchConflict."""
    clone_path = tmp_path / request.node.name
    clone_path.mkdir()

    scm = GitSCM(str(clone_path))
    scm.clone(str(git_repo))
    git_setup_user(str(clone_path))

    scm._git_run = mock.MagicMock()
    scm._git_run.side_effect = SCMException(
        msg="can't apply",
        out="out",
        err=dedent("""\
        error: patch failed: security/manager/tools/PreloadedHPKPins.json:25
        error: security/manager/tools/PreloadedHPKPins.json: patch does not apply
        error: patch failed: taskcluster/docker/periodic-updates/scripts/genHPKPStaticPins.js:121
        error: taskcluster/docker/periodic-updates/scripts/genHPKPStaticPins.js: patch does not apply
        error: patch failed: taskcluster/docker/periodic-updates/scripts/getHSTSPreloadList.js:17
        error: taskcluster/docker/periodic-updates/scripts/getHSTSPreloadList.js: patch does not apply
        """).strip(),
    )

    with pytest.raises(PatchConflict) as exc_info:
        getattr(scm, method_name)(**method_args)

    assert exc_info.match("patch failed: security/manager/tools/PreloadedHPKPins.json")


@pytest.mark.parametrize(
    "diff, expected_error",
    [
        pytest.param(
            dedent("""\
            diff --git a/missing.txt b/missing.txt
            --- a/missing.txt
            +++ b/missing.txt
            @@ -1 +1 @@
            -old
            +new
            """),
            "missing.txt: No such file or directory",
            id="missing-file",
        ),
        pytest.param(
            dedent("""\
            diff --git a/test.txt b/test.txt
            new file mode 100644
            --- /dev/null
            +++ b/test.txt
            @@ -0,0 +1 @@
            +new
            """),
            "test.txt: already exists in working directory",
            id="existing-file",
        ),
    ],
)
def test_GitSCM_apply_patch_file_mismatch_is_conflict(
    diff: str,
    expected_error: str,
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """A patch to a file the checkout lacks, or creating one it has, is a conflict.

    `git apply` reports either as `error: <path>: <reason>` with no `patch
    failed` line, and a revision touching a file created after its stack's
    recorded base needs that classified as a conflict to reach the tip.
    """
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    with pytest.raises(PatchConflict) as exc_info:
        scm.apply_patch(
            diff, "modify a mismatched file", "Test User <test@example.com>", "0 0"
        )

    assert exc_info.match(expected_error)


def test_GitSCM_process_merge_conflict_missing_file(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """A missing-file conflict names the file in the breakdown despite no `.rej`."""
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    conflict_message = dedent("""\
        Problem while applying patch in revision 42:

        Checking patch new.txt...
        error: new.txt: No such file or directory""").strip()

    error_breakdown = scm.process_merge_conflict("wherever", 42, conflict_message)

    failed_paths = [path["path"] for path in error_breakdown["failed_paths"]]
    assert failed_paths == ["new.txt"], "The missing file should be a failed path."
    assert (
        "No such file or directory"
        in error_breakdown["rejects_paths"]["new.txt"]["content"]
    ), "The breakdown should carry git's error for the missing file."


def test_GitSCM_cherry_pick_commit_recovers_context_shift(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_context_shift_diff: str,
    three_way_patch_diff: str,
):
    """`cherry_pick_commit` 3-way merges across an unrelated context shift."""
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    # The commit to uplift changes line 8.
    apply_patch(scm, three_way_patch_diff, "Apply the patch")
    patch_commit = scm.head_ref()

    # The target branch changes an unrelated line, shifting context.
    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_context_shift_diff, "Shift context on target")

    scm.cherry_pick_commit(patch_commit)

    merged = scm.read_checkout_file("test.txt")
    assert "line6 changed on tip" in merged, (
        "The target branch's change should survive the cherry-pick."
    )
    assert "line8 modified by patch" in merged, (
        "The uplifted commit's change should survive the cherry-pick."
    )


def test_GitSCM_cherry_pick_commit_raises_on_conflict(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_conflicting_diff: str,
    three_way_patch_diff: str,
):
    """`cherry_pick_commit` raises `PatchConflict` and aborts on a true conflict.

    This is the uplift path: a failed `git cherry-pick` has to carry its
    conflicts so `process_merge_conflict` can build an `error_breakdown`.
    """
    clone_path = tmp_path / request.node.name
    scm = clone_git_repo(git_repo, clone_path, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    apply_patch(scm, three_way_patch_diff, "Apply the patch")
    patch_commit = scm.head_ref()

    # The target branch changes the same line, so nothing can merge cleanly.
    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_conflicting_diff, "Change the patched line on target")
    target_tip = scm.head_ref()

    with pytest.raises(PatchConflict) as exc_info:
        scm.cherry_pick_commit(patch_commit)

    conflicts = exc_info.value.conflicts
    assert list(conflicts) == ["test.txt"], (
        "`PatchConflict.conflicts` should record only the conflicting path."
    )

    content_lines = conflicts["test.txt"]["content"].splitlines()
    conflict_start = content_lines.index("++<<<<<<< HEAD")
    assert content_lines[conflict_start : conflict_start + 4] == [
        "++<<<<<<< HEAD",
        " +line8 changed on tip",
        "++=======",
        "+ line8 modified by patch",
    ], "Captured conflict content should show both sides of the conflicting line."
    assert content_lines[conflict_start + 4].startswith("++>>>>>>> "), (
        "Captured conflict content should end the conflict with the picked commit."
    )
    assert content_lines[conflict_start + 4].endswith("(Apply the patch)"), (
        "The closing conflict marker should name the picked commit."
    )
    assert conflicts["test.txt"]["changeset_id"] == target_tip, (
        "Captured conflict should name the target commit that last touched the path."
    )

    conflict_diff = exc_info.value.conflict_diff
    assert conflict_diff.startswith("diff --git a/test.txt b/test.txt"), (
        "`conflict_diff` should be a plain unified diff, not a combined `diff --cc`."
    )
    assert "+<<<<<<<" in conflict_diff, (
        "`conflict_diff` should add the conflict markers to the file."
    )
    assert "\n line1\n" in conflict_diff, (
        "`conflict_diff` should carry the whole file, not just the conflict's context."
    )

    git_dir = clone_path / ".git"
    assert not (git_dir / "CHERRY_PICK_HEAD").exists(), (
        "A conflicting cherry-pick should be aborted, leaving no cherry-pick state."
    )
    assert scm.head_ref() == target_tip, (
        "Aborting should leave the work branch back on the target tip."
    )


RESOLVED_CONFLICT_DIFF = """\
diff --git a/test.txt b/test.txt
--- a/test.txt
+++ b/test.txt
@@ -5,7 +5,7 @@
 line5
 line6
 line7
-line8 changed on tip
+line8 changed on tip and modified by patch
 line9
 line10
 line11
"""


def test_GitSCM_diff_from_patched_tree_shows_conflict_resolution(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_conflicting_diff: str,
    three_way_patch_diff: str,
):
    """`diff_from_patched_tree` compares a conflicted tree with its resolution."""
    clone_path = tmp_path / request.node.name
    scm = clone_git_repo(git_repo, clone_path, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    apply_patch(scm, three_way_patch_diff, "Apply the patch")
    patch_commit = scm.head_ref()

    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_conflicting_diff, "Change the patched line on target")
    target_tip = scm.head_ref()

    with pytest.raises(PatchConflict) as exc_info:
        scm.cherry_pick_commit(patch_commit)

    apply_patch(scm, RESOLVED_CONFLICT_DIFF, "Resolve the conflict")
    resolved_commit = scm.head_ref()

    resolution_diff = scm.diff_from_patched_tree(
        target_tip, exc_info.value.conflict_diff, resolved_commit
    )

    assert "-<<<<<<<" in resolution_diff, (
        "The resolution diff should remove the conflict markers."
    )
    assert "-line8 modified by patch" in resolution_diff, (
        "The resolution diff should drop the conflicting side it replaced."
    )
    assert "+line8 changed on tip and modified by patch" in resolution_diff, (
        "The resolution diff should add the resolved line."
    )
    assert scm.head_ref() == resolved_commit, (
        "`diff_from_patched_tree` should leave the work branch where it was."
    )
    assert not scm._git_run("status", "--porcelain", cwd=scm.path), (
        "`diff_from_patched_tree` should not touch the working tree or index."
    )


def test_GitSCM_cherry_pick_commit_reraises_non_conflict_failure(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    """A cherry-pick that fails for any other reason is not reported as a conflict.

    An unknown commit leaves no unmerged paths, so `collect_conflicts` finds
    nothing and the original `SCMException` is re-raised rather than being
    dressed up as a merge conflict the developer could resolve.
    """
    scm = clone_git_repo(git_repo, tmp_path / request.node.name, git_setup_user)

    with pytest.raises(SCMInternalServerError) as exc_info:
        scm.cherry_pick_commit("0000000000000000000000000000000000000000")

    assert type(exc_info.value) is SCMInternalServerError, (
        "A missing commit should re-raise `_git_run`'s error, not `PatchConflict`."
    )
    assert "bad object" in str(exc_info.value), (
        "The original `git cherry-pick` error should be re-raised."
    )


def test_GitSCM_cherry_pick_commit_aborts_empty_cherry_pick(
    git_repo: Path,
    git_setup_user: Callable,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    apply_patch: Callable,
    three_way_base_diff: str,
    three_way_patch_diff: str,
):
    """An already-applied commit stops the cherry-pick without conflicts.

    The cherry-pick is still in progress, so it is aborted before the original
    `SCMException` is re-raised.
    """
    clone_path = tmp_path / request.node.name
    scm = clone_git_repo(git_repo, clone_path, git_setup_user)

    apply_patch(scm, three_way_base_diff, "Add base content")
    base_commit = scm.head_ref()

    apply_patch(scm, three_way_patch_diff, "Apply the patch")
    patch_commit = scm.head_ref()

    # The target branch already has the same change, so the pick comes out empty.
    scm.reset_to_commit(base_commit)
    apply_patch(scm, three_way_patch_diff, "Apply the patch on target")
    target_tip = scm.head_ref()

    with pytest.raises(SCMInternalServerError) as exc_info:
        scm.cherry_pick_commit(patch_commit)

    assert type(exc_info.value) is SCMInternalServerError, (
        "An empty cherry-pick should re-raise `_git_run`'s error, not `PatchConflict`."
    )
    assert "cherry-pick is now empty" in str(exc_info.value), (
        "The original `git cherry-pick` error should be re-raised."
    )
    assert not (clone_path / ".git" / "CHERRY_PICK_HEAD").exists(), (
        "An empty cherry-pick should be aborted, leaving no cherry-pick state."
    )
    assert scm.head_ref() == target_tip, (
        "Aborting should leave the work branch back on the target tip."
    )


@pytest.mark.parametrize("workers", [-1, 1, 4])
def test_GitSCM_git_run_sets_checkout_workers(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, workers: int
):
    monkeypatch.setattr("lando.main.scm.git.GIT_CHECKOUT_WORKERS", workers)

    # The value reaches git commands run in an existing repository, whose own config
    # doesn't set it.
    configured = GitSCM._git_run(
        "config", "--get", "checkout.workers", cwd=str(git_repo)
    )
    assert configured == str(workers)


def test_GitSCM_git_env_keeps_existing_git_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    monkeypatch.setattr("lando.main.scm.git.GIT_CHECKOUT_WORKERS", 3)

    env = GitSCM._git_env()

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("core.abbrev", "12")
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == (
        "checkout.workers",
        "3",
    )
