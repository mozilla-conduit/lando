import io
import logging
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

from typing_extensions import override

from lando.main.scm.commit import CommitData
from lando.main.scm.consts import MergeStrategy, SCMType
from lando.main.scm.exceptions import (
    CommitNotFound,
    PatchConflict,
    SCMException,
    SCMInternalServerError,
    SCMTokenUnavailable,
    TagAlreadyPresentException,
)
from lando.main.scm.helpers import GitPatchHelper, PatchHelper
from lando.settings import GIT_CHECKOUT_WORKERS, LANDO_USER_EMAIL, LANDO_USER_NAME
from lando.utils.const import URL_USERINFO_RE
from lando.utils.github import GitHub, GitHubTokenUnavailable

from .abstract_scm import AbstractSCM

logger = logging.getLogger(__name__)


ISO8601_TIMESTAMP_BASIC = "%Y-%m-%dT%H%M%S%Z"

ENV_COMMITTER_NAME = "GIT_COMMITTER_NAME"
ENV_COMMITTER_EMAIL = "GIT_COMMITTER_EMAIL"


T = TypeVar("T")


# `git apply` reports a file it cannot find or create as `error: <path>:
# <reason>`, with no `patch failed` line; like a rejected hunk, it means the
# patch was written against a different tree. The path is `\S+` so an unrelated
# error ending the same way (a missing hook, an unreadable patch file) does not
# match.
FILE_MISMATCH_RE = re.compile(
    r"^error: (\S+): "
    r"(No such file or directory|already exists in working directory)$",
    re.MULTILINE,
)


def detect_patch_conflict(fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator transforming SCMExceptions to PatchConflict as appropriate."""

    @wraps(fn)
    def wrapper(self: "GitSCM", *args, **kwargs) -> T:
        try:
            return fn(self, *args, **kwargs)
        except SCMException as exc:
            try:
                conflicts = self.collect_conflicts()
            except SCMException:
                conflicts = {}
            if (
                conflicts
                or "error: patch" in exc.err
                or FILE_MISMATCH_RE.search(exc.err)
            ):
                raise PatchConflict(exc.err, conflicts=conflicts) from exc

            raise exc

    return wrapper


# Enough lines of context for `git diff` to include every line of a changed file.
# Git stores the context size in a 32-bit signed `int` and silently truncates larger
# values (`2**31` gives no context), so this is the largest value that works.
FULL_CONTEXT_LINES = 2**31 - 1


class GitSCM(AbstractSCM):
    """An implementation of the AbstractVCS for Git, for use by the Repo and LandingWorkers."""

    DEFAULT_ENV = {
        "GIT_SSH_COMMAND": (
            'ssh -o "StrictHostKeyChecking no" -o "PasswordAuthentication no"'
        ),
    }

    # XXX: The `(?:while searching for)` assertion would be better as `(?!patch
    # failed)`, but this sort of negative assertion with lookahead prevents the
    # non-matching group to be captured.
    FAILED_RE = re.compile(
        r"(?:error: ((?:while searching for):\n(?:.*\n)*?))?error: patch failed: ([^:\n]+):\d+",
        re.MULTILINE,
    )

    default_branch: str

    def __init__(self, path: str, default_branch: str = "main", **kwargs):
        self.default_branch = default_branch
        super().__init__(path)

    @staticmethod
    def authenticate_path_if_possible(url: str) -> str:
        """Return authenticated URL if it is a GitHub URL.

        Raises `SCMTokenUnavailable` when GitHub can't issue a token, so workers
        retry the job rather than failing it.
        """
        if not GitHub.is_supported_url(url):
            return url

        try:
            return GitHub(url).authenticated_url
        except GitHubTokenUnavailable as exc:
            raise SCMTokenUnavailable(str(exc), "") from exc

    @classmethod
    @override
    def scm_type(cls) -> SCMType:
        """Return a string identifying the supported SCM."""
        return SCMType.GIT

    @classmethod
    @override
    def scm_name(cls) -> str:
        """Return a _human-friendly_ string identifying the supported SCM."""
        return "Git"

    @override
    def clone(self, source: str):
        """Clone a repository from a source (pull_path)."""
        pull_path = self.authenticate_path_if_possible(source)

        # When cloning, self.path doesn't exist yet, so we need to use another CWD.
        self._git_run("clone", pull_path, self.path, cwd="/")
        self._git_run("checkout", self.default_branch, cwd=self.path)
        self._git_repo_config()

    def _git_repo_config(self):
        """Configure the git user locally to repo_dir so as not to mess with the real user's configuration."""
        self._git_run("config", "user.name", LANDO_USER_NAME, cwd=self.path)
        self._git_run("config", "user.email", LANDO_USER_EMAIL, cwd=self.path)
        # This is mandatory for SSH signature detection to work.
        self._git_run(
            "config", "gpg.ssh.allowedSignersFile", "/dev/null", cwd=self.path
        )

    @override
    def push(
        self,
        push_path: str,
        push_target: str | None = None,
        force_push: bool = False,
        tags: list[str] | None = None,
    ):
        """Push local code to the remote repository."""

        push_command = ["push"]

        if force_push:
            push_command += ["--force"]

        push_path = self.authenticate_path_if_possible(push_path)

        push_command += [push_path]

        if not push_target:
            push_target = self.default_branch

        push_command += [f"HEAD:{push_target}"]

        # If any tags were passed, ensure they are pushed.
        if tags:
            for tag in tags:
                push_command += [f"refs/tags/{tag}"]

        self._git_run(*push_command, cwd=self.path)

    def last_commit_for_path(self, path: str) -> str:
        """Find last commit to touch a path."""
        command = ["log", "--max-count=1", "--format=%H", "--", path]
        return self._git_run(*command, cwd=self.path)

    @override
    @detect_patch_conflict
    def apply_patch(
        self, diff: str, commit_description: str, commit_author: str, commit_date: str
    ):
        """Apply the given patch to the current repository."""
        f_msg = tempfile.NamedTemporaryFile(encoding="utf-8", mode="w+", suffix=".msg")
        f_diff = tempfile.NamedTemporaryFile(
            encoding="utf-8", mode="w+", suffix=".diff"
        )
        with f_msg, f_diff:
            f_msg.write(commit_description)
            f_msg.flush()
            f_diff.write(diff)
            f_diff.flush()

            cmds = [
                ["apply", "--reject", f_diff.name],
                # Use `-f` here to include files in `.gitignore`.
                ["add", "-A", "-f"],
                [
                    "commit",
                    "--date",
                    commit_date,
                    "--author",
                    commit_author,
                    "--file",
                    f_msg.name,
                ],
            ]

            for c in cmds:
                self._git_run(*c, cwd=self.path)

    @override
    def cherry_pick_commit(self, commit_id: str):
        """Use `git cherry-pick` to apply the commit to the current branch.

        `git cherry-pick` three-way merges, so a conflict is a true conflict.
        Capture the conflicting paths and raise `PatchConflict`, mirroring
        `rebase_onto`. Any cherry-pick left in progress is aborted, so the
        checkout is back on its previous `HEAD` whatever the failure.
        """
        try:
            self._git_run("cherry-pick", commit_id, cwd=self.path)
        except SCMException as exc:
            # Capture the conflict details before aborting discards the index.
            conflicts = self.collect_conflicts()
            conflict_diff = self.conflicted_tree_diff() if conflicts else ""

            if self.is_cherry_pick_in_progress():
                logger.debug(f"Aborting the failed cherry-pick of {commit_id}.")
                self._git_run("cherry-pick", "--abort", cwd=self.path)

            if conflicts:
                paths = ", ".join(conflicts)
                raise PatchConflict(
                    f"Cherry-picking {commit_id} failed with conflicts in: "
                    f"{paths}\n\n{exc.out}",
                    conflicts=conflicts,
                    conflict_diff=conflict_diff,
                ) from exc

            raise exc

    def is_cherry_pick_in_progress(self) -> bool:
        """Return `True` when a stopped cherry-pick has left `CHERRY_PICK_HEAD` behind.

        A cherry-pick stops on a conflict or when the picked commit turns out empty,
        but not when `git cherry-pick` fails before starting, e.g. on a bad revision.
        """
        try:
            self._git_run(
                "rev-parse", "--quiet", "--verify", "CHERRY_PICK_HEAD", cwd=self.path
            )
        except SCMException:
            return False

        return True

    @override
    @detect_patch_conflict
    def revert_commit(
        self, commit_id: str, max_age: timedelta, reason: str | None = None
    ):
        """Use `git revert` to back out one commit committed within `max_age`."""
        if not self.commit_exists(commit_id):
            raise CommitNotFound(f"{commit_id} is not a commit.", "")
        commit = self.describe_commit(commit_id)
        if len(commit.parents) != 1:
            raise ValueError(
                f"Root and merge commits cannot be reverted: {commit.hash}."
            )
        try:
            self._git_run(
                "merge-base", "--is-ancestor", commit.hash, "HEAD", cwd=self.path
            )
        except SCMException as exc:
            raise ValueError(f"{commit.hash} is not on the target branch.") from exc
        committed_at = datetime.fromtimestamp(
            int(
                self._git_run("show", "-s", "--format=%ct", commit.hash, cwd=self.path)
            ),
            tz=timezone.utc,
        )
        if committed_at < datetime.now(timezone.utc) - max_age:
            raise ValueError(
                f"{commit.hash} was committed at {committed_at.isoformat()}, "
                f"more than {max_age.total_seconds() / 3600:g} hours ago."
            )
        self._git_run("revert", "--no-edit", commit.hash, cwd=self.path)
        if reason:
            message = self._git_run("log", "-1", "--format=%B", cwd=self.path)
            subject, _, body = message.partition("\n")
            self._git_run(
                "commit",
                "--amend",
                "-m",
                f"{subject} {reason}\n{body}",
                cwd=self.path,
            )

    @property
    @override
    def supports_3way_apply(self) -> bool:
        """Git can reconstruct a patch at its base and rebase onto the target."""
        return True

    def reset_to_commit(self, commit_id: str):
        """Hard-reset the current work branch to the given commit.

        Also removes untracked and ignored files. A rejected `git apply --reject`
        leaves its hunks behind as `.rej` files, and `apply_patch` stages with
        `add -A -f`, which covers ignored paths too, so anything an abandoned
        attempt left would otherwise be committed by the next one.
        """
        self._git_run("reset", "--hard", commit_id, cwd=self.path)
        self._git_run("clean", "-fdx", cwd=self.path)

    @override
    def rebase_onto(self, new_base: str, upstream: str):
        """Rebase the commits in `upstream..HEAD` onto `new_base`.

        Replays each commit as a 3-way merge against `new_base`, recovering the
        context-shift failures that a 2-way apply would reject. On a genuine
        same-line conflict, abort the rebase and raise `PatchConflict`.
        """
        try:
            # `--no-autosquash` keeps `!fixup`/`!squash` commits in place rather
            # than reordering them; this is the default, but we are explicit.
            self._git_run(
                "rebase",
                "--no-autosquash",
                "--onto",
                new_base,
                upstream,
                cwd=self.path,
            )
        except SCMException as exc:
            # Capture the conflict details before aborting discards the index.
            conflicts = self.collect_conflicts()
            conflict_diff = self.conflicted_tree_diff() if conflicts else ""

            try:
                self._git_run("rebase", "--abort", cwd=self.path)
            except SCMException:
                # There may be no rebase in progress to abort; ignore.
                pass

            if conflicts:
                paths = ", ".join(conflicts)
                raise PatchConflict(
                    f"Rebase onto {new_base} failed with conflicts in: {paths}\n\n"
                    f"{exc.out}",
                    conflicts=conflicts,
                    conflict_diff=conflict_diff,
                ) from exc

            raise exc

    def collect_conflicts(self) -> dict[str, dict[str, str]]:
        """Return each conflicting path mapped to its conflict diff and changeset.

        Reads the unmerged paths from the index, so it must be called while the
        conflict is still in progress (before any `rebase --abort`).
        """
        conflicting_paths = self._git_run(
            "diff", "--name-only", "--diff-filter=U", cwd=self.path
        ).split()

        conflicts = {}
        for path in conflicting_paths:
            conflicts[path] = {
                # `git diff` on an unmerged path shows the conflicting regions
                # with markers, which is bounded and readable for display.
                "content": self._git_run("diff", "--", path, cwd=self.path),
                "changeset_id": self.last_commit_for_path(path),
            }

        return conflicts

    def conflicted_tree_diff(self) -> str:
        """Return the in-progress merge as a full-context unified diff against `HEAD`.

        Diffing the working tree against `HEAD`, rather than the index, yields a
        plain unified diff with the conflict markers in it instead of a combined
        `diff --cc`, so it can be posted as a diff in its own right. Phabricator
        compares diffs by their text, so whole files keep that comparison readable.
        """
        return self._git_run(
            "diff",
            f"--unified={FULL_CONTEXT_LINES}",
            "HEAD",
            cwd=self.path,
            rstrip=False,
        )

    def diff_from_patched_tree(
        self, commit_id: str, patch: str, other_commit_id: str
    ) -> str:
        """Return the diff from `commit_id` with `patch` applied to `other_commit_id`.

        The patch is applied to a throwaway index, so neither the working tree nor
        the checkout's index is touched.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            extra_env = {"GIT_INDEX_FILE": str(Path(tmp_dir) / "index")}
            patch_path = Path(tmp_dir) / "patch.diff"
            patch_path.write_text(patch, encoding="utf-8")

            self._git_run("read-tree", commit_id, cwd=self.path, extra_env=extra_env)
            self._git_run(
                "apply", "--cached", str(patch_path), cwd=self.path, extra_env=extra_env
            )
            patched_tree = self._git_run(
                "write-tree", cwd=self.path, extra_env=extra_env
            )

        return self._git_run(
            "diff", patched_tree, other_commit_id, cwd=self.path, rstrip=False
        )

    @override
    @detect_patch_conflict
    def apply_patch_git(self, patch_bytes: bytes):
        """Apply the Git patch, provided as encoded bytes."""
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".patch") as tmp_file:
            tmp_file.write(patch_bytes)
            tmp_file.flush()

            self._git_am(tmp_file.name)

    @detect_patch_conflict
    def add_diff_from_patches(self, patches: str) -> str:
        """Apply multiple patches and return the diff output."""
        with tempfile.NamedTemporaryFile(
            encoding="utf-8", mode="w+", suffix=".patch"
        ) as patch_file:
            patch_file.write(patches)
            patch_file.flush()

            base_commit_sha = self._git_run("rev-parse", "HEAD", cwd=self.path)
            self._git_am(patch_file.name, keep_rejects=True)

            # Write to a temp file instead of stdout so the diff stays out of command logs.
            with tempfile.NamedTemporaryFile(suffix=".diff") as diff_file:
                self._git_run(
                    "diff",
                    "--binary",
                    f"{base_commit_sha}",
                    "HEAD",
                    f"--output={diff_file.name}",
                    cwd=self.path,
                )
                diff_bytes = Path(diff_file.name).read_bytes()

            # Revert back to original state.
            self._git_run("reset", "--hard", base_commit_sha, cwd=self.path)

        try:
            diff = diff_bytes.decode("utf-8")
        except UnicodeDecodeError:
            diff = diff_bytes.decode("latin-1")

        return diff.lstrip()

    def _git_am(self, diff_name: str, *, keep_rejects: bool = False):
        """Run git am with a fallback to clean-up on error.

        Patches without a diff are applied as empty commits, rather than rejected.
        """
        command = ["am", "--keep-cr", "--empty=keep"]
        if keep_rejects:
            command.append("--reject")
        command.append(diff_name)

        try:
            self._git_run(*command, cwd=self.path)
        except SCMException as exc:
            try:
                # Clean up failed `git am`.
                self._git_run("am", "--abort", cwd=self.path)
            except SCMException:
                pass

            # Re-raise the exception from the failed `git am`.
            raise exc

    @override
    def get_patch(self, revision_id: str) -> str | None:
        """Return a complete patch for the given revision, in the git extended diff format."""
        # Write to a temp file instead of `--stdout` so the patch stays out of command logs.
        with tempfile.NamedTemporaryFile(suffix=".patch") as patch_file:
            self._git_run(
                "format-patch",
                "--keep-subject",
                f"--output={patch_file.name}",
                "-1",
                revision_id,
                cwd=self.path,
            )
            patch_bytes = Path(patch_file.name).read_bytes()

        try:
            patch = patch_bytes.decode("utf-8")
        except UnicodeDecodeError:
            patch = patch_bytes.decode("latin-1")
        patch = patch.strip()

        # We only return the patch if the `From` header indicates that it's the same as
        # the requested revision. This may not be the case when, e.g., `git
        # format-patch` processes a clean merge commit, in which case it returns a
        # parent of the merge.
        if not re.match(rf"^From {revision_id}", patch):
            logger.debug(
                f"Different revision ID found in patch for {revision_id}. Likely a merge, returning empty patch."
            )
            return None
        return patch

    @override
    def get_patch_helper(self, revision_id: str) -> PatchHelper | None:
        """Return a PatchHelper containing the patch for the given revision."""
        patch = self.get_patch(revision_id)
        signature = self._get_metadata_gpgsig(revision_id)
        return (
            GitPatchHelper.from_string_io(io.StringIO(patch), signature=signature)
            if patch
            else None
        )

    def _get_metadata_gpgsig(self, revision_id: str) -> bool:
        """Use git's %G? pretty format to get the signature status of a commit.

        From git-log(1):

             show  "G"  for  a  good (valid) signature, "B" for a bad signature, "U" for
             a good signature with unknown validity, "X" for a good signature that has
             expired, "Y" for a good signature made by an expired key, "R" for a good
             signature made by a revoked key, "E" if the signature cannot be checked
             (e.g. missing key) and "N" for no signature

        To properly detect SSH signatures, even if invalid, the system must have
        `gpg.ssh.allowedSignersFile` point to any existing file.

            git config gpg.ssh.allowedSignersFile /dev/null

        """
        return (
            self._git_run(
                "log",
                "-1",
                "--pretty=%G?",
                revision_id,
                cwd=self.path,
            )
            != "N"
        )

    @override
    def process_merge_conflict(
        self,
        pull_path: str,
        revision_id: int,
        error_message: str,
        conflicts: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Process merge conflict information captured in a PatchConflict, and return a
        parsed structure."""

        # A 3-way rebase conflict provides its conflicting paths and content
        # directly, since it leaves no `.rej` files for the parser below.
        if conflicts:
            return self.breakdown_from_conflicts(pull_path, revision_id, conflicts)

        breakdown = {
            "failed_paths": [],
            "rejects_paths": {},
            "revision_id": revision_id,
        }

        failed_paths = self.FAILED_RE.findall(error_message)

        failed_path_commits = [
            (path, self.last_commit_for_path(path), path_error)
            for path_error, path in failed_paths
        ]

        breakdown["failed_paths"] = [
            {
                "path": path,
                "url": f"{pull_path}/tree/{revision}/{path}",
                "changeset_id": revision,
            }
            for (path, revision, _) in failed_path_commits
        ]

        for path_error, path in failed_paths:
            reject = {"path": f"{path}.rej"}

            try:
                with open(Path(self.path) / reject["path"], "r") as r:
                    reject["content"] = r.read()
            except Exception as e:
                logger.exception(e)
                reject["content"] = f"error reading rejects file {reject['path']}"

            if path_error:
                reject["content"] += (
                    f"\nin addition, Git reported this error: {path_error}"
                )

            breakdown["rejects_paths"][path] = reject

        # A file the patch could not find or create leaves no `.rej`; git's own
        # line is all there is to show.
        for path, reason in FILE_MISMATCH_RE.findall(error_message):
            revision = self.last_commit_for_path(path)
            breakdown["failed_paths"].append(
                {
                    "path": path,
                    "url": f"{pull_path}/tree/{revision}/{path}",
                    "changeset_id": revision,
                }
            )
            breakdown["rejects_paths"][path] = {
                "path": path,
                "content": f"Git reported this error: {path}: {reason}",
            }

        return breakdown

    def breakdown_from_conflicts(
        self,
        pull_path: str,
        revision_id: int,
        conflicts: dict[str, dict[str, str]],
    ) -> dict[str, Any]:
        """Build an error breakdown from a mapping of conflicting path to details.

        Each value carries the conflict `content` and the `changeset_id` that
        last touched the path. This method only transforms its input; the repo
        lookups happen in `collect_conflicts`. Used for 3-way rebase conflicts,
        which report their conflicts in-memory rather than as `.rej` files on disk.
        """
        breakdown: dict[str, Any] = {
            "failed_paths": [],
            "rejects_paths": {},
            "revision_id": revision_id,
        }

        for path, details in conflicts.items():
            changeset_id = details["changeset_id"]
            breakdown["failed_paths"].append(
                {
                    "path": path,
                    "url": f"{pull_path}/tree/{changeset_id}/{path}",
                    "changeset_id": changeset_id,
                }
            )
            breakdown["rejects_paths"][path] = {
                "path": f"{path}.rej",
                "content": details["content"],
            }

        return breakdown

    @override
    def describe_commit(self, revision_id: str = "HEAD") -> CommitData:
        """Return Commit metadata."""
        return self._describe_commits(revision_id)[0]

    @override
    def describe_local_changes(self, base_cset: str = "@{u}") -> list[CommitData]:
        """Return a list of the Commits only present on this branch.

        Use the passed target changeset as the base commit. Otherwise, use the
        configured upstream branch.
        """
        refspec = f"{base_cset}.."

        return list(reversed(self._describe_commits(refspec)))

    def _describe_commits(self, ref_spec: str = "HEAD") -> list[CommitData]:
        """Return Commit metadata for a given ref_spec (including ranges)."""
        commit_separator = self._separator()
        attribute_separator = self._separator()
        format = attribute_separator.join(
            [
                commit_separator,
                "hash:%H",
                "parents:%P",
                "author:%an <%ae>",
                "datetime:%ad",
                "desc:%B",
                "files:",
            ]
        )
        date_format = "%Y-%m-%d %H:%M:%S %z"

        output = self._git_run(
            "show",
            "--stat",
            f"--pretty=format:{format}",
            f"--date=format:{date_format}",
            ref_spec,
            cwd=self.path,
        )

        commits = []

        # As we add the separator at the beginning of the format string, the first entry
        # is always empty, so we skip it.
        for commit_output in output.split(commit_separator)[1:]:
            parts = re.split(attribute_separator, commit_output)[1:]
            metadata: dict[str, Any] = dict(p.split(":", 1) for p in parts)

            metadata["parents"] = metadata["parents"].split()
            metadata["datetime"] = datetime.strptime(metadata["datetime"], date_format)
            # Parse the --stat output, removing the last summary line.
            metadata["files"] = re.split(r"\s+\|.*\n\s+", metadata["files"].strip())[
                :-1
            ]

            commits.append(CommitData(**metadata))

        return commits

    @contextmanager
    @override
    def for_pull(self):
        """Context manager to prepare the repo with the correct environment variables set for pulling."""
        yield self

    @contextmanager
    @override
    def for_push(self, requester_email: str):
        """Context manager to prepare the repo with the correct environment variables set for pushing."""
        # We set the committer name to the requester's _email_ as this is the only piece
        # of information about the user that we are comfortable making public. Names in
        # the User objects are coming from LDAP, and may not be acceptable to use
        # publicly.
        os.environ[ENV_COMMITTER_NAME] = requester_email
        os.environ[ENV_COMMITTER_EMAIL] = requester_email
        logger.debug(
            f"{ENV_COMMITTER_EMAIL} and {ENV_COMMITTER_NAME} set to {requester_email}"
        )
        try:
            yield self
        finally:
            del os.environ[ENV_COMMITTER_NAME]
            del os.environ[ENV_COMMITTER_EMAIL]

    @override
    def head_ref(self) -> str:
        """Get the current revision_id"""
        return self._git_run("rev-parse", "HEAD", cwd=self.path)

    @override
    def changeset_descriptions(self) -> list[str]:
        """Retrieve the descriptions of commits in the repository."""
        command = ["log", "--format=%s", "@{u}.."]
        return self._git_run(*command, cwd=self.path).splitlines()

    @override
    def update_repo(
        self,
        pull_path: str,
        target_cset: str | None = None,
        attributes_override: str | None = None,
    ) -> str:
        """Update the repository to the specified changeset.

        This method uses the Git commands to update the repository
        located at the given pull path to the specified target changeset.

        A new work branch will be created, using the current date in its name.
        """
        if not target_cset:
            target_cset = self.default_branch

        self.clean_repo(attributes_override=attributes_override)
        # Fetch all refs at the given pull_path, and overwrite the `origin` references.

        pull_path = self.authenticate_path_if_possible(pull_path)

        self._git_run(
            "fetch",
            "--prune",
            pull_path,
            "+refs/heads/*:refs/remotes/origin/*",
            cwd=self.path,
        )

        remote_branch = f"origin/{target_cset}"
        if self._git_run("branch", "--list", "--remote", remote_branch, cwd=self.path):
            # If the branch exists remotely, make sure we get the up-to-date version.
            target_cset = remote_branch

        # Create a new work branch, named after the current time, to work in.
        # Ideally, we'd use the revision number, too, but it's not available to the SCM.
        # A date is good enough for now, if we need to dig into issues.
        work_branch = f"lando-{datetime.now().strftime(ISO8601_TIMESTAMP_BASIC)}"
        self._git_run(
            "checkout", "--force", "-B", work_branch, target_cset, cwd=self.path
        )
        return self.head_ref()

    @override
    def startup_maintenance(self) -> None:
        """Perform maintenance when the worker starts.

        This method:
        * does nothing
        """

    @override
    def idle_maintenance(self) -> None:
        """Perform various maintenance tasks while the worker is idling.

        Currently this method cleans up leftover `lando-<timestamp>` work
        branches. Each landing creates a fresh work branch in `update_repo`,
        and they accumulate on disk indefinitely. Idle-time cleanup keeps the
        local branch list small without affecting per-job latency.
        """
        branches = self._git_run(
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads/lando-*",
            cwd=self.path,
        ).splitlines()
        if not branches:
            return

        # `git branch -D` refuses to delete the currently checked-out branch,
        # and we are always on a `lando-*` branch at this point.
        self._git_run("checkout", "--force", self.default_branch, cwd=self.path)

        self._git_run("branch", "-D", *branches, cwd=self.path)

    @override
    def clean_repo(
        self,
        *,
        attributes_override: str | None = None,
    ):
        """Reset the local repository to the origin"""
        self._git_run("reset", "--hard", f"origin/{self.default_branch}", cwd=self.path)

        # We need to differentiate between None and "" here, so we know when we were
        # explicitly given an empty string.
        if attributes_override is not None:
            # $GIT_DIR/info/attributes has the highest precedence.
            with open(f"{self._git_dir}/info/attributes", "a+") as fp:
                fp.seek(0)
                if not fp.readable() or fp.read() != attributes_override:
                    fp.seek(0)
                    fp.truncate()
                    fp.write(attributes_override)

        self._git_run("clean", "-fdx", cwd=self.path)

    @property
    def _git_dir(self) -> str:
        return self._git_run("rev-parse", "--absolute-git-dir", cwd=self.path)

    @override
    def format_stack_amend(self) -> str | None:
        """Amend the top commit in the patch stack with changes from formatting."""
        status = self._git_run("status", "--porcelain", cwd=self.path)
        if not status:
            # No changes detected.
            return None

        self._git_run("commit", "--all", "--amend", "--no-edit", cwd=self.path)
        return self.head_ref()

    @override
    def format_stack_tip(self, commit_message: str) -> str | None:
        """Add an autoformat commit to the top of the patch stack."""
        try:
            self._git_run("commit", "--all", "--message", commit_message, cwd=self.path)
        except SCMException as exc:
            if "nothing to commit, working tree clean" in exc.out:
                return None
            else:
                raise exc
        return self.head_ref()

    @override
    def changed_files(self) -> list[str]:
        """Return paths of files with uncommitted changes in the working directory."""
        output = self._git_run("diff", "--name-only", cwd=self.path)
        return output.splitlines() if output else []

    @override
    def working_directory_diff(self) -> str:
        """Return the unified diff of uncommitted working-directory changes."""
        return self._git_run("diff", cwd=self.path)

    @property
    @override
    def repo_is_initialized(self) -> bool:
        """Determine whether the target repository is initialised."""
        if not Path(self.path).exists():
            return False

        try:
            result = self._git_run("rev-parse", "--is-inside-work-tree", cwd=self.path)
        except SCMException:
            return False

        return result.strip() == "true"

    @classmethod
    @override
    def repo_is_supported(cls, path: str) -> bool:
        """Determine wether the target repository is supported by this concrete implementation."""
        try:
            cls._git_run("ls-remote", path)
        except SCMException:
            return False

        return True

    @classmethod
    def _git_run(
        cls,
        *args,
        cwd: str | None = None,
        rstrip: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> str:
        """Run a git command and return full output.

        Parameters:

        args: list[str]
            Arguments to git

        cwd: str
            Optional path to work in, default to '/'

        extra_env: dict[str, str]
            Optional environment variables to add on top of the defaults

        Returns:
            str: the standard output of the command
        """
        correlation_id = str(uuid.uuid4())
        path = cwd or "/"
        command = ["git"] + list(args)
        sanitised_command = [cls._redact_url_userinfo(a) for a in command]
        logger.info(
            "running git command #%s: %s",
            correlation_id,
            sanitised_command,
            extra={
                "command": sanitised_command,
                "command_id": correlation_id,
                "path": cwd,
            },
        )

        result = subprocess.run(
            command,
            cwd=path,
            capture_output=True,
            env=cls._git_env() | (extra_env or {}),
        )

        try:
            # Try decoding with utf-8 first.
            out = result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            # Try again with latin-1.
            out = result.stdout.decode("latin-1")

        out = out.lstrip()
        if rstrip:
            out = out.rstrip()

        if result.returncode:
            redacted_stderr = cls._redact_url_userinfo(result.stderr.decode("utf-8"))
            raise SCMInternalServerError(
                f"Error running git command; {sanitised_command=}, {path=}, {redacted_stderr}",
                cls._redact_url_userinfo(out),
                redacted_stderr,
            )

        if out:
            logger.info(
                "output from git command #%s: %s",
                correlation_id,
                out,
                extra={
                    "command_id": correlation_id,
                    "output": out,
                    "path": cwd,
                },
            )

        return out

    @staticmethod
    def _redact_url_userinfo(url: str) -> str:
        return re.sub(URL_USERINFO_RE, "[REDACTED]@", url)

    @classmethod
    def _git_env(cls) -> dict[str, str]:
        env = os.environ.copy()
        env.update(cls.DEFAULT_ENV)

        # Pass `checkout.workers` through the environment rather than the repository
        # config, so that it also applies to repositories cloned before this existed.
        # Append to any `GIT_CONFIG_COUNT` entries already present in the environment.
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
        env[f"GIT_CONFIG_KEY_{count}"] = "checkout.workers"
        env[f"GIT_CONFIG_VALUE_{count}"] = str(GIT_CHECKOUT_WORKERS)
        env["GIT_CONFIG_COUNT"] = str(count + 1)
        return env

    def get_current_branch(self) -> str:
        """Return the currently active branch."""
        return self._git_run("branch", "--show-current", cwd=self.path)

    def commit_exists(self, commit_id: str) -> bool:
        """Check if a commit exists in the repository.

        Args:
            commit_id: The commit ID to check.

        Returns:
            `True` if the commit exists, `False` otherwise.
        """
        try:
            result = self._git_run("cat-file", "-t", commit_id, cwd=self.path)
            return result == "commit"
        except SCMException as exc:
            # Check if this is the expected "object doesn't exist" error.
            if any(
                err in exc.err
                for err in (
                    "Not a valid object name",
                    "bad object",
                    "could not get object info",
                )
            ):
                logger.debug(f"Commit {commit_id} does not exist in repository")
                return False

            logger.warning(
                f"Unexpected error while checking if commit {commit_id} exists",
                exc_info=exc,
            )

            raise exc

    @override
    def merge_onto(
        self, commit_message: str, target: str, strategy: MergeStrategy | None
    ) -> str:
        """Create a merge commit on the specified repo.

        Use the specified `MergeStrategy` if passed. Otherwise, perform
        a normal merge and fail if there are merge conflicts.

        Return the SHA of the newly created merge commit.
        """

        if strategy == MergeStrategy.THEIRS:
            current_branch = self.get_current_branch()
            current_sha = self.head_ref()

            timestamp = datetime.now().strftime(ISO8601_TIMESTAMP_BASIC)
            temp_branch_name = f"theirs-merge-temp-branch-{timestamp}"

            # Switch to target and merge current into it with 'ours' strategy.
            self._git_run("switch", "-c", temp_branch_name, "--", target, cwd=self.path)

            # Create merge commit that favors the target's content
            self._git_run(
                "merge",
                "--no-ff",
                # Use the `ours` strategy after moving to the target,
                # to replicate the behaviour of the deprecated `theirs`
                # merge strategy.
                "-s",
                "ours",
                "-m",
                commit_message,
                current_sha,
                cwd=self.path,
            )

            new_merge_commit = self.head_ref()

            # Move the original branch to point to the merge commit
            self._git_run(
                "branch", "-f", current_branch, new_merge_commit, cwd=self.path
            )
            self._git_run("switch", current_branch, cwd=self.path)

            return new_merge_commit

        # Set strategy args.
        strategy_args = ["--no-ff", "-s", strategy] if strategy else []

        self._git_run(
            "merge",
            "-m",
            commit_message,
            *strategy_args,
            "--",
            target,
            cwd=self.path,
        )

        return self.head_ref()

    @override
    def tag(self, name: str, target: str | None):
        """Create a new tag called `name` on the `target` commit.

        If `target` is `None`, use the currently checked out commit.
        """
        tag_command = ["tag", "--", name]

        if target:
            tag_command.append(target)

        try:
            self._git_run(*tag_command, cwd=self.path)
        except SCMInternalServerError as exc:
            if self._git_run("tag", "-l", "--", name, cwd=self.path):
                desired_tag_target = self._git_run(
                    "rev-parse", target or "HEAD", cwd=self.path
                )
                current_tag_target = self._git_run(
                    "rev-parse", f"refs/tags/{name}", cwd=self.path
                )
                if current_tag_target != desired_tag_target:
                    raise TagAlreadyPresentException(
                        f"Tag {name} already exists, and points to different target {current_tag_target}"
                    ) from exc
                logger.warning(
                    f"Tag {name} already exists, but points to the desired target {current_tag_target}. Skipping retagging ..."
                )
                return

            # If the tag did not already exist, bubble up the exception.
            raise exc
