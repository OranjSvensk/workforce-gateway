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

API = "https://api.github.com"
VERSION = "0.4.0"
SCOPES = {name: "read" for name in ("metadata", "pull_requests", "checks", "statuses")}
CI_SCOPES = {name: "read" for name in ("metadata", "checks", "statuses")}
METADATA_SCOPE = {"metadata": "read"}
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
    def read_token(self, scopes=SCOPES):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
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
    args = parser.parse_args()
    try:
        gateway = GitHub(read_config(args.config, args.profile))
        if args.command == "pr":
            print(json.dumps(gateway.pull_request(args.number), indent=2))
        elif args.command == "ci":
            print(json.dumps(gateway.default_branch_status(), indent=2))
        elif args.command == "fetch":
            refresh_default(gateway, args.execute)
        elif args.command == "configure-git":
            configure_git(gateway, args.execute)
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
    except (GatewayError, FetchError, IdentityError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("The gateway could not complete the operation. Check the local configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
