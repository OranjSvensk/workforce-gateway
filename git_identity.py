"""Set a checkout's Git author and committer to a GitHub App's bot account."""

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess

from git_fetch import FetchError, git

KEYS = ("user.name", "user.email")
# Variables that pick a different repository. Identity overrides such as
# GIT_AUTHOR_NAME are kept, so the final check sees what a commit would use.
SELECTORS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"}


class IdentityError(Exception):
    """A safe identity setup failure."""


@dataclass(frozen=True)
class Identity:
    name: str
    email: str

    @classmethod
    def for_bot(cls, login, user_id):
        # The name is the App's login, so GitHub matches commits to the bot account
        # and doesn't add a co-author trailer when it squash-merges.
        return cls(login, f"{user_id}+{login}@users.noreply.github.com")

    def value(self, key):
        return self.name if key == "user.name" else self.email


@dataclass(frozen=True)
class IdentityPlan:
    workspace: Path
    scope: str
    current: dict
    identity: Identity

    @property
    def changes(self):
        return tuple(key for key in KEYS if self.current[key] != self.identity.value(key))


def plan_identity(workspace, repository, identity):
    """Check the checkout and decide where the identity goes, without changing anything."""
    try:
        workspace = workspace.resolve()
        if Path(git(workspace, "rev-parse", "--show-toplevel")).resolve() != workspace:
            raise IdentityError("Choose the root of the configured Git checkout.")
        origin = git(workspace, "remote", "get-url", "origin").removesuffix(".git")
        if origin.casefold() != f"https://github.com/{repository}".casefold():
            raise IdentityError("The checkout origin does not match the configured GitHub repository.")
        per_worktree = git(workspace, "config", "--local", "--bool", "--get",
                           "extensions.worktreeConfig", allow_missing=True) == "true"
        listing = git(workspace, "worktree", "list", "--porcelain").splitlines()
        worktrees = sum(line.startswith("worktree ") for line in listing)
        if not per_worktree and worktrees > 1:
            raise IdentityError(
                "This repository has more than one worktree, so a repository-wide identity would "
                "change all of them. Turn on per-worktree settings first with "
                "'git config extensions.worktreeConfig true', then run this again.")
        scope = "--worktree" if per_worktree else "--local"
        current = {key: git(workspace, "config", scope, "--get-all", key, allow_missing=True)
                   for key in KEYS}
    except FetchError as error:
        raise IdentityError("Git could not read the configured checkout.") from error
    plan = IdentityPlan(workspace, scope, current, identity)
    for key in plan.changes:
        if current[key]:
            raise IdentityError(
                f"{key} is already set to something else in this checkout. Remove it with "
                f"'git config {scope} --unset-all {key}' if it should change, then run this again.")
    return plan


def effective_identity(workspace):
    """The author and committer a commit in the checkout would get, overrides included."""
    env = {key: value for key, value in os.environ.items() if key.upper() not in SELECTORS}
    found = []
    for variable in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            result = subprocess.run(["git", "-C", str(workspace), "var", variable], env=env,
                                    capture_output=True, encoding="utf-8", errors="replace", timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise IdentityError("Git could not report the effective identity.") from error
        if result.returncode:
            raise IdentityError("Git could not report the effective identity.")
        found.append(result.stdout.strip().rsplit(" ", 2)[0])
    return tuple(found)


def apply_identity(plan):
    try:
        for key in plan.changes:
            git(plan.workspace, "config", plan.scope, key, plan.identity.value(key))
    except FetchError as error:
        raise IdentityError("Git could not save the identity. Nothing else was changed.") from error
    expected = f"{plan.identity.name} <{plan.identity.email}>"
    if effective_identity(plan.workspace) != (expected, expected):
        raise IdentityError(
            "The checkout is set, but something overrides it, such as GIT_AUTHOR_NAME or "
            "GIT_COMMITTER_EMAIL in the environment. Remove the override before committing.")
