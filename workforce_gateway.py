"""Read GitHub pull requests and CI through a locally configured App."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import sys
import time
import tomllib
from urllib.parse import quote

import jwt
import requests

from git_fetch import FetchError, plan_fetch, stage_fetch, update_cached_branch
from git_identity import Identity, IdentityError, apply_identity, plan_identity
from git_push import PushError, plan_push, run_pre_push, send_commit, touches_workflows

API = "https://api.github.com"
VERSION = "0.7.0"
SCOPES = {name: "read" for name in ("metadata", "pull_requests", "checks", "statuses")}
CI_SCOPES = {name: "read" for name in ("metadata", "checks", "statuses")}
METADATA_SCOPE = {"metadata": "read"}
PUSH_SCOPES = {"metadata": "read", "contents": "write"}
DRAFT_SCOPES = {"metadata": "read", "contents": "read", "pull_requests": "write"}
ISSUE_SCOPES = {"metadata": "read", "issues": "write"}
LABEL_NAME = r"[A-Za-z0-9][A-Za-z0-9 :_.\-]{0,49}"
MAX_ISSUE_LABELS = 10
BRANCH = r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*"
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False}
TOOL = {
    "name": "pull_request_status",
    "description": "Read a pull request and its head commit CI from the configured repository.",
    "inputSchema": {
        "type": "object",
        "properties": {"number": {"type": "integer", "minimum": 1, "maximum": 2147483647}},
        "required": ["number"],
        "additionalProperties": False,
    },
    "annotations": READ_ONLY,
}
CI_TOOL = {
    "name": "default_branch_status",
    "description": "Read the CI of the commit at the head of the configured repository's default branch.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": READ_ONLY,
}
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


class GatewayError(Exception):
    """An error safe to show to a caller."""


def read_config(path, profile=None):
    with path.open("rb") as file:
        settings = tomllib.load(file)
    if profile is not None or "profiles" in settings:
        profiles = settings.get("profiles", {})
        if profile is None:
            if len(profiles) != 1:
                raise GatewayError("Use --profile to select a repository.")
            profile = next(iter(profiles))
        if profile not in profiles:
            raise GatewayError("The requested profile does not exist.")
        config = dict(profiles[profile])
    else:
        config = dict(settings["github"])
    names = (("repository", r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"), ("app_slug", r"[a-z0-9-]+"))
    for field, pattern in names:
        value = config.get(field)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise GatewayError(f"Set a valid GitHub {field} in the local configuration.")
    if config["repository"].split("/")[-1] in {".", ".."}:
        raise GatewayError("Set a valid GitHub repository name.")
    for field in ("app_id", "installation_id"):
        value = config.get(field)
        if type(value) is not int or value < 1:
            raise GatewayError(f"Set a positive {field} in the local configuration.")
    if type(config.setdefault("allow_push", False)) is not bool:
        raise GatewayError("Set allow_push to true or false in the local configuration.")
    if type(config.setdefault("allow_issues", False)) is not bool:
        raise GatewayError("Set allow_issues to true or false in the local configuration.")
    config["private_key"] = (path.parent / config["private_key"]).resolve()
    if "workspace" in config:
        config["workspace"] = (path.parent / config["workspace"]).resolve()
    return config


class GitHub:
    def __init__(self, config):
        self.config = config
        self.http = requests.Session()
        self.http.trust_env = False

    def request(self, method, path, token, **kwargs):
        response = self.http.request(
            method, API + path, allow_redirects=False, timeout=20,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            raise GatewayError(f"GitHub returned HTTP {response.status_code} for {method} {path}.")
        return response.json() if response.content else {}

    @contextmanager
    def installation_token(self, scopes=SCOPES):
        """A token for the one configured repository with exactly these permissions, revoked on exit."""
        config = self.config
        now = int(time.time())
        claims = {"iat": now - 60, "exp": now + 540, "iss": str(config["app_id"])}
        signed = jwt.encode(claims, config["private_key"].read_bytes(), algorithm="RS256")
        app = self.request("GET", "/app", signed)
        if app["id"] != config["app_id"] or app["slug"] != config["app_slug"]:
            raise GatewayError("The private key does not match the configured GitHub App.")
        organization, repository = config["repository"].split("/")
        installation_path = f"/app/installations/{config['installation_id']}"
        installation = self.request("GET", installation_path, signed)
        if installation["account"]["login"].casefold() != organization.casefold():
            raise GatewayError("The installation belongs to a different account.")
        session = self.request(
            "POST", installation_path + "/access_tokens", signed,
            json={"repositories": [repository], "permissions": scopes},
        )
        token = session["token"]
        try:
            yield token
        finally:
            self.request("DELETE", "/installation/token", token)

    read_token = installation_token

    def bot_identity(self):
        """The App's bot account as a Git identity, read with a metadata-only token."""
        login = f"{self.config['app_slug']}[bot]"
        with self.read_token(METADATA_SCOPE) as token:
            user = self.request("GET", f"/users/{quote(login, safe='')}", token)
        user_id = user.get("id")
        if user.get("login") != login or user.get("type") != "Bot" or type(user_id) is not int or user_id < 1:
            raise GatewayError("GitHub did not return the App's bot account.")
        return Identity.for_bot(login, user_id)

    def pull_request(self, number):
        if type(number) is not int or not 1 <= number <= 2147483647:
            raise GatewayError("Use a positive pull request number.")
        repository = self.config["repository"]
        endpoint = f"/repos/{repository}"
        with self.read_token() as token:
            pr = self.request("GET", f"{endpoint}/pulls/{number}", token)
            head = pr["head"]
            if (
                pr["number"] != number
                or pr["base"]["repo"]["full_name"].casefold() != repository.casefold()
                or not re.fullmatch(r"[a-fA-F0-9]{40}", head["sha"])
            ):
                raise GatewayError("GitHub returned an unexpected PR or head commit.")
            commit = f"{endpoint}/commits/{head['sha']}"
            runs = self.check_runs(commit, token)
            status = self.request("GET", f"{commit}/status", token, params={"per_page": 1})
        return {
            "repository": repository, "github_actor": self.config["app_slug"] + "[bot]",
            "number": number, "title": pr["title"], "state": pr["state"],
            "draft": pr["draft"], "merged": pr["merged"], "url": pr["html_url"],
            "head_sha": head["sha"], "check_runs": runs,
            "commit_status": status["state"] if status["total_count"] else None,
        }

    def check_runs(self, commit, token):
        """Every latest check run for one commit endpoint, page by page."""
        runs = []
        for page in range(1, 101):
            checks = self.request(
                "GET", f"{commit}/check-runs", token,
                params={"filter": "latest", "per_page": 100, "page": page},
            )
            batch = checks["check_runs"]
            runs.extend(
                {field: item[field] for field in ("name", "status", "conclusion")}
                for item in batch
            )
            if len(batch) < 100 or len(runs) >= checks["total_count"]:
                return runs
        raise GatewayError("Too many check runs to return a complete result.")

    def default_branch_status(self):
        """CI for the head commit of the default branch.

        The combined-status call resolves the branch to one exact SHA, and the
        check runs are read for that SHA, so both halves describe one commit
        even if the branch moves in between.
        """
        repository = self.config["repository"]
        endpoint = f"/repos/{repository}"
        with self.read_token(CI_SCOPES) as token:
            branch = self.config.get("default_branch")
            if branch is None:
                branch = self.request("GET", endpoint, token)["default_branch"]
            if not isinstance(branch, str) or not re.fullmatch(BRANCH, branch) or ".." in branch:
                raise GatewayError("The default branch name is not valid.")
            status = self.request("GET", f"{endpoint}/commits/{branch}/status", token, params={"per_page": 1})
            sha = status.get("sha") or ""
            if not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
                raise GatewayError("GitHub returned an unexpected branch head commit.")
            runs = self.check_runs(f"{endpoint}/commits/{sha}", token)
        return {
            "repository": repository, "github_actor": self.config["app_slug"] + "[bot]",
            "branch": branch, "head_sha": sha,
            "url": f"https://github.com/{repository}/commit/{sha}", "check_runs": runs,
            "commit_status": status["state"] if status["total_count"] else None,
        }


def rpc(message, gateway):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in message:
        return None
    response = {"jsonrpc": "2.0", "id": message["id"]}
    params = message.get("params", {})
    method = message.get("method")
    if not isinstance(params, dict):
        response["error"] = {"code": -32602, "message": "Invalid parameters"}
    elif method == "initialize":
        version = params.get("protocolVersion")
        response["result"] = {
            "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[-1],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "workforce-gateway", "version": VERSION},
        }
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list":
        response["result"] = {"tools": [TOOL, CI_TOOL]}
    elif method == "tools/call":
        arguments = params.get("arguments", {})
        name = params.get("name")
        if not isinstance(arguments, dict):
            read = None
        elif name == TOOL["name"] and set(arguments) == {"number"}:
            read = lambda: gateway.pull_request(arguments["number"])
        elif name == CI_TOOL["name"] and not arguments:
            read = gateway.default_branch_status
        else:
            read = None
        if read is None:
            response["error"] = {"code": -32602, "message": "Supply a PR number to pull_request_status, "
                                                            "or no arguments to default_branch_status."}
        else:
            try:
                text, failed = json.dumps(read(), indent=2), False
            except GatewayError as error:
                text, failed = str(error), True
            except Exception:
                text, failed = "GitHub could not be read. Check the local App setup.", True
            response["result"] = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        response["error"] = {"code": -32601, "message": "Unknown method"}
    return response


def refresh_default(gateway, execute=False):
    config = gateway.config
    workspace = config.get("workspace")
    branch = config.get("default_branch")
    if workspace is None or not isinstance(branch, str) or not branch:
        raise GatewayError("Set workspace and default_branch in this profile to use fetch.")
    plan = plan_fetch(workspace, config["repository"], branch)
    print(f"Repository: {plan.repository}")
    print(f"App: {config['app_slug']}[bot]")
    print(f"Cached ref: {plan.tracking} ({plan.previous or 'none'})")
    if not execute:
        print("Local preview only. Use --execute to approve the download in a terminal.")
        return
    if not sys.stdin.isatty():
        raise GatewayError("Fetch approval requires an interactive terminal.")
    phrase = f"FETCH {plan.repository} {branch}"
    try:
        approved = input(f"Type {phrase} to approve: ").strip()
    except EOFError as error:
        raise GatewayError("Fetch cancelled without approval.") from error
    if approved != phrase:
        print("Fetch cancelled.")
        return

    with TemporaryDirectory(prefix="workforce-fetch-") as directory:
        with gateway.read_token({"metadata": "read", "contents": "read"}) as token:
            info = gateway.request("GET", f"/repos/{plan.repository}", token)
            if info["full_name"].casefold() != plan.repository.casefold() or info["default_branch"] != branch:
                raise GatewayError("GitHub reported a different repository or default branch.")
            transport = stage_fetch(plan, Path(directory), token)
        head, ahead, behind = update_cached_branch(plan, transport)
    print(f"Cached {plan.tracking} at {head[:12]}. Local HEAD: ahead {ahead}, behind {behind}.")


def configure_git(gateway, execute=False):
    config = gateway.config
    workspace = config.get("workspace")
    if workspace is None:
        raise GatewayError("Set workspace in this profile to use configure-git.")
    identity = gateway.bot_identity()
    plan = plan_identity(workspace, config["repository"], identity)
    print(f"Repository: {config['repository']}")
    print(f"Checkout: {plan.workspace}")
    print(f"Identity: {identity.name} <{identity.email}>")
    print(f"Setting scope: {plan.scope.removeprefix('--')}")
    if not plan.changes:
        apply_identity(plan)  # nothing to write; still checks for overrides
        print("Already set. Verified Git author and committer.")
        return
    print("Would set: " + ", ".join(plan.changes))
    if not execute:
        print("Local preview only. Use --execute to save these Git settings in the checkout.")
        return
    apply_identity(plan)
    print(f"Verified Git author and committer: {identity.name} <{identity.email}>")


def approve(phrase, action):
    """Ask for the exact phrase in an interactive terminal. Returns False if it wasn't typed."""
    if not sys.stdin.isatty():
        raise GatewayError(f"{action} approval requires an interactive terminal.")
    try:
        typed = input(f"Type {phrase} to approve: ").strip()
    except EOFError as error:
        raise GatewayError(f"{action} cancelled without approval.") from error
    if typed != phrase:
        print(f"{action} cancelled.")
        return False
    return True


def write_plan(gateway):
    """The checked push plan for this profile, or a refusal if writes are off or unset."""
    config = gateway.config
    if config.get("allow_push") is not True:
        raise GatewayError("Writes are off for this profile. Set allow_push = true to use push and draft-pr.")
    workspace, default = config.get("workspace"), config.get("default_branch")
    if workspace is None or not isinstance(default, str) or not default:
        raise GatewayError("Set workspace and default_branch in this profile to use push and draft-pr.")
    return plan_push(workspace, config["repository"], default)


def check_repository(gateway, plan, token):
    info = gateway.request("GET", f"/repos/{plan.repository}", token)
    if info["full_name"].casefold() != plan.repository.casefold() or info["default_branch"] != plan.default:
        raise GatewayError("GitHub reported a different repository or default branch.")


def remote_head(gateway, plan, token):
    path = f"/repos/{plan.repository}/git/ref/heads/{quote(plan.branch, safe='/')}"
    ref = gateway.request("GET", path, token)
    if ref.get("ref") != plan.ref:
        raise GatewayError("GitHub returned a different branch.")
    return ref["object"]["sha"]


def push_branch(gateway, execute=False):
    plan = write_plan(gateway)
    workflows = touches_workflows(plan)
    print(f"Repository: {plan.repository}")
    print(f"App: {gateway.config['app_slug']}[bot]")
    print(f"Branch: {plan.branch}")
    print(f"Commit: {plan.head}")
    print(f"Checkout: {plan.workspace}")
    if workflows:
        print("Changes .github/workflows/, so the token will also ask for Workflows write.")
    if not execute:
        print("Local preview only. Use --execute to approve the push in a terminal.")
        return
    if not approve(f"PUSH {plan.repository} {plan.branch} {plan.head[:12]}", "Push"):
        return
    scopes = {**PUSH_SCOPES, **({"workflows": "write"} if workflows else {})}
    with TemporaryDirectory(prefix="workforce-push-") as directory:
        scratch = Path(directory)
        run_pre_push(plan, scratch)
        if write_plan(gateway) != plan:
            raise GatewayError("The branch changed after the preview. Preview it again.")
        with gateway.installation_token(scopes) as token:
            check_repository(gateway, plan, token)
            send_commit(plan, scratch, token)
            if remote_head(gateway, plan, token) != plan.head:
                raise GatewayError("GitHub doesn't show the pushed commit on the branch. Check it before retrying.")
    print(f"Pushed {plan.head[:12]} to {plan.branch}. Temporary token revoked.")


def matching_pr(pr, plan, actor):
    """The PR's number, if it is the open draft for exactly this branch, commit and App."""
    number = pr.get("number")
    if (type(number) is not int or number < 1 or pr.get("draft") is not True or pr.get("state") != "open"
            or pr["user"]["login"].casefold() != actor.casefold()
            or pr["head"]["ref"] != plan.branch or pr["head"]["sha"] != plan.head
            or pr["base"]["ref"] != plan.default
            or pr["head"]["repo"]["full_name"].casefold() != plan.repository.casefold()
            or pr["base"]["repo"]["full_name"].casefold() != plan.repository.casefold()):
        raise GatewayError("The PR on GitHub doesn't match this draft's App, branch and commit. Check it there.")
    return number


def draft_pull_request(gateway, title, body="", execute=False):
    plan = write_plan(gateway)
    title = title.strip()
    if not title or "\n" in title or "\r" in title or len(title) > 256:
        raise GatewayError("Use a single-line PR title of up to 256 characters.")
    if len(body) > 60000:
        raise GatewayError("The PR description is too long.")
    actor = f"{gateway.config['app_slug']}[bot]"
    print(f"Repository: {plan.repository}")
    print(f"App: {actor}")
    print(f"Draft PR: {plan.branch} into {plan.default} at {plan.head}")
    print(f"Title: {title}")
    if body:
        print(body)
    if not execute:
        print("Local preview only. Use --execute to approve the draft PR in a terminal.")
        return
    if not approve(f"DRAFT {plan.repository} {plan.branch}", "Draft PR"):
        return
    owner = plan.repository.split("/")[0]
    endpoint = f"/repos/{plan.repository}"
    with gateway.installation_token(DRAFT_SCOPES) as token:
        check_repository(gateway, plan, token)
        if remote_head(gateway, plan, token) != plan.head:
            raise GatewayError("The branch on GitHub isn't at your local commit. Push it first.")
        existing = gateway.request("GET", f"{endpoint}/pulls", token, params={
            "state": "open", "head": f"{owner}:{plan.branch}", "base": plan.default, "per_page": 2})
        if existing:
            if len(existing) != 1:
                raise GatewayError("More than one open PR matches this branch. Review them on GitHub.")
            number = matching_pr(existing[0], plan, actor)
            print(f"Already open: https://github.com/{plan.repository}/pull/{number}")
        else:
            created = gateway.request("POST", f"{endpoint}/pulls", token, json={
                "title": title, "body": body, "head": plan.branch, "base": plan.default, "draft": True})
            number = matching_pr(created, plan, actor)
            print(f"Created draft PR: https://github.com/{plan.repository}/pull/{number}")
    print("Temporary token revoked.")


def issue_writes(gateway):
    """The configured repository, or a refusal if issue writes are off for this profile."""
    if gateway.config.get("allow_issues") is not True:
        raise GatewayError("Issue writes are off for this profile. Set allow_issues = true to use issue and labels.")
    return gateway.config["repository"]


def checked_labels(labels):
    """Label names, deduplicated case-insensitively, each a plain name GitHub accepts."""
    names = []
    for label in labels:
        if not isinstance(label, str) or not re.fullmatch(LABEL_NAME, label):
            raise GatewayError(f"Label names use letters, digits, spaces and : _ . - (up to 50 characters): {label!r}")
        if label.casefold() not in (name.casefold() for name in names):
            names.append(label)
    if len(names) > MAX_ISSUE_LABELS:
        raise GatewayError(f"Use at most {MAX_ISSUE_LABELS} labels on an issue.")
    return names


def read_label_file(path):
    """A JSON list of {"name", "color", "description"} objects, checked."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as error:
        raise GatewayError("Could not read the label file as UTF-8 JSON.") from error
    if not isinstance(data, list) or not 1 <= len(data) <= 100:
        raise GatewayError("The label file must be a JSON list of 1 to 100 labels.")
    labels = []
    for entry in data:
        if not isinstance(entry, dict):
            raise GatewayError("Each label needs a name, a color and a description.")
        name = checked_labels([entry.get("name")])[0]
        color = str(entry.get("color", "")).removeprefix("#")
        description = entry.get("description", "")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
            raise GatewayError(f"Label {name!r} needs a six-digit hex color.")
        if not isinstance(description, str) or len(description) > 100 or "\n" in description:
            raise GatewayError(f"Label {name!r} needs a single-line description of up to 100 characters.")
        labels.append({"name": name, "color": color.lower(), "description": description})
    if len({label["name"].casefold() for label in labels}) != len(labels):
        raise GatewayError("The label file names the same label twice.")
    return labels


def label_exists(gateway, repository, name, token):
    try:
        gateway.request("GET", f"/repos/{repository}/labels/{quote(name, safe='')}", token)
    except GatewayError as error:
        if "HTTP 404 " in str(error):
            return False
        raise
    return True


def check_issue_repository(gateway, repository, token):
    info = gateway.request("GET", f"/repos/{repository}", token)
    if info["full_name"].casefold() != repository.casefold():
        raise GatewayError("GitHub reported a different repository.")


def open_issue_titled(gateway, repository, actor, title, token):
    """An open issue (not a pull request) this App opened with exactly this title, if any."""
    for page in range(1, 6):
        batch = gateway.request("GET", f"/repos/{repository}/issues", token, params={
            "state": "open", "creator": actor, "per_page": 100, "page": page})
        for item in batch:
            if ("pull_request" not in item and item.get("title") == title
                    and item["user"]["login"].casefold() == actor.casefold()):
                return item
        if len(batch) < 100:
            return None
    raise GatewayError("Too many open issues to check for a duplicate. Review them on GitHub.")


def create_issue(gateway, title, body="", labels=(), execute=False):
    repository = issue_writes(gateway)
    title = title.strip()
    if not title or "\n" in title or "\r" in title or len(title) > 256:
        raise GatewayError("Use a single-line issue title of up to 256 characters.")
    if len(body) > 60000:
        raise GatewayError("The issue description is too long.")
    labels = checked_labels(labels)
    actor = f"{gateway.config['app_slug']}[bot]"
    print(f"Repository: {repository}")
    print(f"App: {actor}")
    print(f"Issue: {title}")
    print(f"Labels: {', '.join(labels) if labels else '(none)'}")
    if body:
        print(body)
    if not execute:
        print("Local preview only. Use --execute to approve the issue in a terminal.")
        return
    if not approve(f"ISSUE {repository}", "Issue"):
        return
    with gateway.installation_token(ISSUE_SCOPES) as token:
        check_issue_repository(gateway, repository, token)
        existing = open_issue_titled(gateway, repository, actor, title, token)
        if existing:
            print(f"Already open: https://github.com/{repository}/issues/{existing['number']}")
        else:
            missing = [label for label in labels if not label_exists(gateway, repository, label, token)]
            if missing:
                raise GatewayError("These labels don't exist yet: " + ", ".join(missing)
                                   + ". Create them first with the labels command.")
            created = gateway.request("POST", f"/repos/{repository}/issues", token, json={
                "title": title, "body": body, "labels": labels})
            number = created.get("number")
            if (type(number) is not int or number < 1 or "pull_request" in created
                    or created.get("title") != title
                    or created.get("user", {}).get("login", "").casefold() != actor.casefold()):
                raise GatewayError("The issue on GitHub doesn't match this request. Check it there.")
            print(f"Created issue: https://github.com/{repository}/issues/{number}")
    print("Temporary token revoked.")


def create_labels(gateway, labels, execute=False):
    """Create the labels that don't exist yet. Labels already on GitHub are never changed."""
    repository = issue_writes(gateway)
    print(f"Repository: {repository}")
    print(f"App: {gateway.config['app_slug']}[bot]")
    for label in labels:
        print(f"  {label['name']}  #{label['color']}  {label['description']}")
    if not execute:
        print("Local preview only. Use --execute to approve in a terminal. Existing labels are never changed.")
        return
    if not approve(f"LABELS {repository} {len(labels)}", "Labels"):
        return
    created = 0
    with gateway.installation_token(ISSUE_SCOPES) as token:
        check_issue_repository(gateway, repository, token)
        for label in labels:
            if label_exists(gateway, repository, label["name"], token):
                continue
            made = gateway.request("POST", f"/repos/{repository}/labels", token, json=label)
            if made.get("name") != label["name"]:
                raise GatewayError(f"GitHub didn't create the label {label['name']!r} as asked.")
            created += 1
    print(f"Created {created} label(s); {len(labels) - created} already existed and were left as they are.")
    print("Temporary token revoked.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Path to settings.local.toml")
    parser.add_argument("--profile", help="Select a named repository profile")
    commands = parser.add_subparsers(dest="command", required=True)
    pr = commands.add_parser("pr", help="Read a pull request and its head commit CI")
    pr.add_argument("number", type=int)
    commands.add_parser("ci", help="Read the CI of the default branch's head commit")
    commands.add_parser("serve", help="Serve the read tools over stdio")
    fetch = commands.add_parser("fetch", help="Preview or approve a default-branch fetch")
    fetch.add_argument("--execute", action="store_true", help="Ask for interactive download approval")
    identity = commands.add_parser(
        "configure-git", help="Preview or set the checkout's Git author to the App's bot account")
    identity.add_argument("--execute", action="store_true", help="Save the Git settings in the checkout")
    push = commands.add_parser("push", help="Preview or approve a push of the checked-out feature branch")
    push.add_argument("--execute", action="store_true", help="Ask for interactive push approval")
    draft = commands.add_parser("draft-pr", help="Preview or approve a draft PR for the pushed feature branch")
    draft.add_argument("--title", required=True)
    draft.add_argument("--body-file", type=Path, help="Read the description from a UTF-8 file")
    draft.add_argument("--execute", action="store_true", help="Ask for interactive draft PR approval")
    issue = commands.add_parser("issue", help="Preview or approve an issue in the configured repository")
    issue.add_argument("--title", required=True)
    issue.add_argument("--body-file", type=Path, help="Read the description from a UTF-8 file")
    issue.add_argument("--label", action="append", default=[], help="An existing label (repeatable)")
    issue.add_argument("--execute", action="store_true", help="Ask for interactive issue approval")
    labels = commands.add_parser("labels", help="Preview or approve creating missing labels from a JSON file")
    labels.add_argument("--file", type=Path, required=True, help='JSON list of {"name", "color", "description"}')
    labels.add_argument("--execute", action="store_true", help="Ask for interactive label approval")
    wb = commands.add_parser("workbench", help="Start the local-only Workbench web UI")
    wb.add_argument("--workbench-config", type=Path, default=Path("workbench.local.toml"),
                    help="Path to workbench.local.toml (falls back to demo mode if absent)")
    wb.add_argument("--port", type=int, default=8765, help="Localhost port (default 8765)")
    wb.add_argument("--state", type=Path, help="Folder for local conversations and UI state")
    wb.add_argument("--backup", help="Folder for daily state backups, or 'off'")
    wb.add_argument("--demo", action="store_true", help="Launch immediately in offline demo mode")
    wb.add_argument("--adapter", action="append", default=[],
                    help="Override one desk adapter as desk=kind (repeatable)")
    args = parser.parse_args()
    try:
        if args.command == "workbench":
            from workbench_core.server import WorkbenchConfigError, default_backup_dir, run_workbench
            overrides = dict(pair.split("=", 1) for pair in args.adapter if "=" in pair)
            backup = args.backup if args.backup is not None else default_backup_dir()
            try:
                run_workbench(
                    workbench_config=args.workbench_config,
                    gateway_config=args.config,
                    gateway_profile=args.profile,
                    port=args.port,
                    state_dir=args.state,
                    backup_dir=backup,
                    demo=args.demo,
                    adapter_overrides=overrides,
                )
            except WorkbenchConfigError as error:
                raise GatewayError(str(error)) from error
            return 0
        if not args.config:
            raise GatewayError("--config is required for this command.")
        gateway = GitHub(read_config(args.config, args.profile))
        if args.command == "pr":
            print(json.dumps(gateway.pull_request(args.number), indent=2))
        elif args.command == "ci":
            print(json.dumps(gateway.default_branch_status(), indent=2))
        elif args.command == "fetch":
            refresh_default(gateway, args.execute)
        elif args.command == "configure-git":
            configure_git(gateway, args.execute)
        elif args.command == "push":
            push_branch(gateway, args.execute)
        elif args.command == "draft-pr":
            body = args.body_file.read_text(encoding="utf-8") if args.body_file else ""
            draft_pull_request(gateway, args.title, body, args.execute)
        elif args.command == "issue":
            body = args.body_file.read_text(encoding="utf-8").strip() if args.body_file else ""
            create_issue(gateway, args.title, body, args.label, args.execute)
        elif args.command == "labels":
            create_labels(gateway, read_label_file(args.file), args.execute)
        else:
            for line in sys.stdin.buffer:
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    response = {"jsonrpc": "2.0", "id": None,
                                "error": {"code": -32700, "message": "Parse error"}}
                else:
                    response = rpc(message, gateway)
                if response is not None:
                    print(json.dumps(response, ensure_ascii=True), flush=True)
    except (GatewayError, FetchError, IdentityError, PushError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("The gateway could not complete the operation. Check the local configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
