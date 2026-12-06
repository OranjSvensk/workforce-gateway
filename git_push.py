"""Check and push one feature branch without exposing the token to the checkout."""

from base64 import b64encode
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import subprocess

from git_fetch import FetchError, git

REPOSITORY = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
SHA = r"[0-9a-f]{40}"
# Folders and files that hold agent instructions, notes or credentials.
PRIVATE_DIRS = {"agents", "thoughts", "handoffs", "credentials", ".claude", ".codex", ".gemini"}
PRIVATE_NAMES = {"agents.md", "claude.md", "gemini.md", ".env", "settings.local.toml"}
PRIVATE_SUFFIXES = (".pem", ".pfx", ".p12", ".key")


class PushError(Exception):
    """A safe push failure."""


@dataclass(frozen=True)
class PushPlan:
    workspace: Path
    repository: str
    default: str
    branch: str
    head: str
    base: str

    @property
    def remote(self):
        return f"https://github.com/{self.repository}.git"

    @property
    def ref(self):
        return f"refs/heads/{self.branch}"


def private_path(path):
    parts = PurePosixPath(path.casefold()).parts
    name = parts[-1]
    return (bool(PRIVATE_DIRS.intersection(parts[:-1])) or name in PRIVATE_NAMES
            or (name.startswith("handoff") and name.endswith(".md"))
            or name.endswith(PRIVATE_SUFFIXES))


def _git(workspace, *args, allow_missing=False):
    try:
        return git(workspace, *args, allow_missing=allow_missing)
    except FetchError as error:
        raise PushError(f"Git could not check the branch ({args[0]}).") from error


def plan_push(workspace, repository, default):
    """Describe what would be pushed, refusing anything that isn't a clean feature branch."""
    if not re.fullmatch(REPOSITORY, repository) or repository.split("/")[-1] in {".", ".."}:
        raise PushError("Set a valid GitHub repository.")
    workspace = workspace.resolve()
    if Path(_git(workspace, "rev-parse", "--show-toplevel")).resolve() != workspace:
        raise PushError("Choose the root of the configured Git checkout.")
    origin = _git(workspace, "remote", "get-url", "origin").removesuffix(".git")
    if origin.casefold() != f"https://github.com/{repository}".casefold():
        raise PushError("The checkout origin does not match the configured GitHub repository.")
    branch = _git(workspace, "symbolic-ref", "--quiet", "--short", "HEAD", allow_missing=True)
    if not branch:
        raise PushError("Check out a feature branch first; HEAD is detached.")
    if branch.casefold() in {default.casefold(), "main", "master", "head"}:
        raise PushError("The default branch is never pushed. Commit to a feature branch.")
    _git(workspace, "check-ref-format", f"refs/heads/{branch}")
    head = _git(workspace, "rev-parse", "--verify", "HEAD^{commit}")
    base = _git(workspace, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default}^{{commit}}",
                allow_missing=True)
    if not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base or ""):
        raise PushError(f"Fetch origin/{default} first, so the branch can be compared with it.")
    plan = PushPlan(workspace, repository, default, branch, head, base)
    check_private_paths(plan)
    return plan


def check_private_paths(plan):
    """Refuse agent files and credentials in the pushed tree or anywhere in its new history."""
    snapshot = _git(plan.workspace, "ls-tree", "-r", "--name-only", "-z", plan.head)
    outgoing = _git(plan.workspace, "log", "--format=", "--name-only", "--diff-filter=ACMR", "-m", "-z",
                    f"{plan.base}..{plan.head}", "--")
    paths = [p.strip("\n") for p in (snapshot + "\0" + outgoing).split("\0") if p.strip("\n")]
    found = sorted({p for p in paths if private_path(p)})
    if found:
        raise PushError("Private, agent or credential files are in the branch or its new commits: "
                        + ", ".join(found[:5]))


def touches_workflows(plan):
    """GitHub refuses App pushes that change workflow files unless the token has Workflows write."""
    changed = _git(plan.workspace, "diff", "--name-only", "-z", plan.base, plan.head, "--", ".github/workflows/")
    return bool(changed.strip("\0\n"))


def run_pre_push(plan, scratch):
    """Run the checkout's own pre-push hook offline, before any token exists."""
    if _git(plan.workspace, "status", "--porcelain", "--untracked-files=no"):
        raise PushError("Commit or set aside the uncommitted tracked changes, so the hook checks the pushed commit.")
    previous = _git(plan.workspace, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{plan.branch}",
                    allow_missing=True)
    refs = scratch / "refs.txt"
    refs.write_text(f"{plan.ref} {plan.head} {plan.ref} {previous or '0' * 40}\n", encoding="ascii")
    try:
        git(plan.workspace, "hook", "run", "--ignore-missing", f"--to-stdin={refs}", "pre-push", "--",
            "origin", plan.remote, settings=(("credential.helper", ""),))
    except FetchError as error:
        raise PushError("The repository's pre-push hook failed. Fix what it reports, then preview again.") from error


def send_commit(plan, scratch, token):
    """Push the exact commit from a temporary bare repository, never with force."""
    transport = scratch / "transport.git"
    git(scratch, "init", "--bare", "--template=", str(transport))
    objects = Path(_git(plan.workspace, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    (transport / "objects" / "info" / "alternates").write_bytes((objects.as_posix() + "\n").encode("utf-8"))
    header = b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    settings = (("credential.helper", ""), ("http.followRedirects", "false"), ("http.sslVerify", "true"),
                (f"http.{plan.remote}.extraHeader", f"Authorization: Basic {header}"))
    try:
        git(transport, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
            plan.remote, f"{plan.head}:{plan.ref}", protocol="https", settings=settings)
    except FetchError as error:
        raise PushError("GitHub did not accept the push. If the remote branch has commits you don't "
                        "have, fetch and rebase; the gateway never force-pushes.") from error
