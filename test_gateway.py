import http.client
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, mock_open, patch

from git_identity import Identity, IdentityError, apply_identity, plan_identity
from git_push import PushError, plan_push, private_path, touches_workflows
from workbench_core import adapters as wb_adapters, server as wb_server
from workbench_core.store import Store as WorkbenchStore
from workforce_gateway import (CI_SCOPES, DRAFT_SCOPES, ISSUE_SCOPES, METADATA_SCOPE, PUSH_SCOPES, GatewayError,
                               GitHub, SCOPES, configure_git, create_issue, create_labels, draft_pull_request,
                               push_branch, read_config, read_label_file, rpc)


class ReadGatewayTests(unittest.TestCase):
    def setUp(self):
        self.github = GitHub({
            "repository": "example-org/example-repository",
            "app_slug": "example-reader",
            "app_id": 123,
            "installation_id": 456,
            "private_key": Path("unused.pem"),
        })
        self.addCleanup(self.github.http.close)

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_status_uses_read_scope_and_revokes_session_token(self, read_key, sign):
        sha = "a" * 40
        self.github.request = Mock(side_effect=[
            {"id": 123, "slug": "example-reader"},
            {"account": {"login": "example-org"}},
            {"token": "mock-installation-token"},
            {"number": 28, "base": {"repo": {"full_name": "example-org/example-repository"}},
             "head": {"sha": sha}, "state": "open", "draft": True, "merged": False,
             "title": "Example pull request", "html_url": "https://example.com/example-pr"},
            {"total_count": 1, "check_runs": [{"name": "test", "status": "completed", "conclusion": "success"}]},
            {"total_count": 0, "state": "pending"},
            {},
        ])
        outcome = self.github.pull_request(28)
        calls = self.github.request.call_args_list
        self.assertEqual(calls[2].kwargs["json"], {"repositories": ["example-repository"], "permissions": SCOPES})
        self.assertTrue(all(value == "read" for value in SCOPES.values()))
        self.assertEqual(calls[-1].args, ("DELETE", "/installation/token", "mock-installation-token"))
        self.assertEqual(outcome["github_actor"], "example-reader[bot]")
        self.assertEqual(outcome["head_sha"], sha)
        self.assertIsNone(outcome["commit_status"])
        sign.assert_called_once()
        read_key.assert_called_once()

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_failed_pr_read_revokes_token(self, _read_key, _sign):
        self.github.request = Mock(side_effect=[
            {"id": 123, "slug": "example-reader"},
            {"account": {"login": "example-org"}},
            {"token": "mock-installation-token"},
            GatewayError("GitHub returned HTTP 404"),
            {},
        ])
        with self.assertRaises(GatewayError):
            self.github.pull_request(123)
        self.assertEqual(self.github.request.call_args.args,
                         ("DELETE", "/installation/token", "mock-installation-token"))

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_default_branch_reads_one_commit_with_ci_scopes(self, _read_key, _sign):
        sha = "b" * 40
        self.github.request = Mock(side_effect=[
            {"id": 123, "slug": "example-reader"},
            {"account": {"login": "example-org"}},
            {"token": "mock-installation-token"},
            {"default_branch": "main"},
            {"sha": sha, "total_count": 0, "state": "pending"},
            {"total_count": 1, "check_runs": [{"name": "tests", "status": "completed", "conclusion": "failure"}]},
            {},
        ])
        outcome = self.github.default_branch_status()
        calls = self.github.request.call_args_list
        self.assertEqual(calls[2].kwargs["json"]["permissions"], CI_SCOPES)
        self.assertNotIn("pull_requests", CI_SCOPES)
        self.assertEqual(calls[4].args[1], "/repos/example-org/example-repository/commits/main/status")
        self.assertEqual(calls[5].args[1], f"/repos/example-org/example-repository/commits/{sha}/check-runs")
        self.assertEqual(calls[-1].args, ("DELETE", "/installation/token", "mock-installation-token"))
        self.assertEqual((outcome["branch"], outcome["head_sha"]), ("main", sha))
        self.assertEqual(outcome["check_runs"][0]["conclusion"], "failure")
        self.assertIsNone(outcome["commit_status"])

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_configured_branch_is_validated_and_token_revoked(self, _read_key, _sign):
        self.github.config["default_branch"] = "../main"
        self.github.request = Mock(side_effect=[
            {"id": 123, "slug": "example-reader"},
            {"account": {"login": "example-org"}},
            {"token": "mock-installation-token"},
            {},
        ])
        with self.assertRaisesRegex(GatewayError, "default branch"):
            self.github.default_branch_status()
        self.assertEqual(self.github.request.call_args.args,
                         ("DELETE", "/installation/token", "mock-installation-token"))

    def test_both_read_tools_are_listed_and_ci_tool_takes_no_arguments(self):
        listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.github)
        self.assertEqual([t["name"] for t in listed["result"]["tools"]],
                         ["pull_request_status", "default_branch_status"])
        bad = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "default_branch_status", "arguments": {"repository": "elsewhere"}}}
        with patch.object(self.github, "default_branch_status") as read:
            self.assertEqual(rpc(bad, self.github)["error"]["code"], -32602)
            read.assert_not_called()
        good = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "default_branch_status", "arguments": {}}}
        with patch.object(self.github, "default_branch_status", return_value={"head_sha": "c" * 40}):
            self.assertFalse(rpc(good, self.github)["result"]["isError"])

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_bot_identity_uses_metadata_only_and_revokes_token(self, _read_key, _sign):
        self.github.request = Mock(side_effect=[
            {"id": 123, "slug": "example-reader"},
            {"account": {"login": "example-org"}},
            {"token": "mock-installation-token"},
            {"login": "example-reader[bot]", "id": 789, "type": "Bot"},
            {},
        ])
        identity = self.github.bot_identity()
        calls = self.github.request.call_args_list
        self.assertEqual(calls[2].kwargs["json"]["permissions"], METADATA_SCOPE)
        self.assertEqual(calls[3].args[:2], ("GET", "/users/example-reader%5Bbot%5D"))
        self.assertEqual(calls[-1].args, ("DELETE", "/installation/token", "mock-installation-token"))
        self.assertEqual(identity, Identity("example-reader[bot]",
                                            "789+example-reader[bot]@users.noreply.github.com"))

    @patch("workforce_gateway.jwt.encode", return_value="mock-app-jwt")
    @patch.object(Path, "read_bytes", return_value=b"mock-key")
    def test_bot_identity_rejects_an_account_that_is_not_the_bot(self, _read_key, _sign):
        for user in ({"login": "example-reader", "id": 789, "type": "User"},
                     {"login": "example-reader[bot]", "id": "789", "type": "Bot"}):
            self.github.request = Mock(side_effect=[
                {"id": 123, "slug": "example-reader"}, {"account": {"login": "example-org"}},
                {"token": "mock-installation-token"}, user, {},
            ])
            with self.assertRaises(GatewayError):
                self.github.bot_identity()
            self.assertEqual(self.github.request.call_args.args[0], "DELETE")

    def test_configure_git_is_not_an_mcp_tool(self):
        listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.github)
        self.assertNotIn("configure_git", [t["name"] for t in listed["result"]["tools"]])

    def test_tool_input_cannot_select_a_repository(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "pull_request_status", "arguments": {"number": 28, "repository": "elsewhere"}}}
        with patch.object(self.github, "pull_request") as read:
            self.assertEqual(rpc(msg, self.github)["error"]["code"], -32602)
            read.assert_not_called()


class ProfileTests(unittest.TestCase):
    def test_multiple_profiles_require_selection_and_keep_their_own_settings(self):
        settings = b"""
[profiles.first]
repository = "example-org/first"
app_slug = "example-reader"
app_id = 123
installation_id = 456
private_key = "first.pem"

[profiles.second]
repository = "example-org/second"
app_slug = "example-reviewer"
app_id = 124
installation_id = 457
private_key = "second.pem"
workspace = "second-checkout"
default_branch = "main"
"""
        path = Path("config/settings.local.toml")
        with patch.object(Path, "open", mock_open(read_data=settings)):
            with self.assertRaisesRegex(GatewayError, "--profile"):
                read_config(path)
            first = read_config(path, "first")
            second = read_config(path, "second")
        self.assertEqual(first["repository"], "example-org/first")
        self.assertEqual(second["repository"], "example-org/second")
        self.assertEqual(second["private_key"], path.parent.resolve() / "second.pem")
        self.assertEqual(second["workspace"], path.parent.resolve() / "second-checkout")

    def test_single_github_section_remains_compatible(self):
        settings = b"""
[github]
repository = "example-org/first"
app_slug = "example-reader"
app_id = 123
installation_id = 456
private_key = "first.pem"
"""
        with patch.object(Path, "open", mock_open(read_data=settings)):
            self.assertEqual(read_config(Path("settings.local.toml"))["repository"], "example-org/first")


REPOSITORY = "example-org/example-repository"
BOT = Identity("example-reader[bot]", "789+example-reader[bot]@users.noreply.github.com")
CLEAN = {key: value for key, value in os.environ.items()
         if not key.upper().startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}


def run_git(path, *args):
    env = {**CLEAN, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(path), *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


@patch.dict(os.environ, CLEAN, clear=True)
class GitIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.checkout = self.root / "checkout"
        run_git(self.root, "init", "-q", "-b", "main", str(self.checkout))
        run_git(self.checkout, "remote", "add", "origin", f"https://github.com/{REPOSITORY}.git")
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"

    def add_worktree(self):
        run_git(self.checkout, "-c", "user.name=Setup", "-c", "user.email=setup@example.com",
                "commit", "-q", "--allow-empty", "-m", "Start")
        other = self.root / "other"
        run_git(self.checkout, "worktree", "add", "-q", "-b", "other", str(other))
        return other

    def test_single_checkout_uses_local_settings(self):
        plan = plan_identity(self.checkout, REPOSITORY, BOT)
        self.assertEqual((plan.scope, plan.changes), ("--local", ("user.name", "user.email")))
        self.assertEqual(run_git(self.checkout, "config", "--list", "--local").count("user."), 0)
        apply_identity(plan)
        self.assertEqual(run_git(self.checkout, "config", "--local", "user.name"), BOT.name)
        self.assertEqual(plan_identity(self.checkout, REPOSITORY, BOT).changes, ())

    def test_several_worktrees_need_per_worktree_settings(self):
        other = self.add_worktree()
        with self.assertRaisesRegex(IdentityError, "worktreeConfig"):
            plan_identity(other, REPOSITORY, BOT)
        run_git(self.checkout, "config", "extensions.worktreeConfig", "true")
        plan = plan_identity(other, REPOSITORY, BOT)
        self.assertEqual(plan.scope, "--worktree")
        apply_identity(plan)
        self.assertEqual(run_git(other, "config", "user.email"), BOT.email)
        # The first checkout still has no identity of its own.
        with self.assertRaises(subprocess.CalledProcessError):
            run_git(self.checkout, "config", "user.name")

    def test_a_different_existing_identity_is_not_overwritten(self):
        run_git(self.checkout, "config", "--local", "user.name", "Someone Else")
        with self.assertRaisesRegex(IdentityError, "already set"):
            plan_identity(self.checkout, REPOSITORY, BOT)
        self.assertEqual(run_git(self.checkout, "config", "--local", "user.name"), "Someone Else")

    def test_wrong_origin_or_subfolder_is_refused(self):
        run_git(self.checkout, "remote", "set-url", "origin", "https://github.com/example-org/elsewhere.git")
        with self.assertRaisesRegex(IdentityError, "origin"):
            plan_identity(self.checkout, REPOSITORY, BOT)
        (self.checkout / "sub").mkdir()
        with self.assertRaisesRegex(IdentityError, "root"):
            plan_identity(self.checkout / "sub", REPOSITORY, BOT)

    def test_an_environment_override_is_reported(self):
        plan = plan_identity(self.checkout, REPOSITORY, BOT)
        with patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Override"}):
            with self.assertRaisesRegex(IdentityError, "overrides"):
                apply_identity(plan)

    def test_preview_changes_nothing_and_execute_saves(self):
        gateway = Mock(config={"repository": REPOSITORY, "workspace": self.checkout})
        gateway.bot_identity.return_value = BOT
        with patch("builtins.print"):
            configure_git(gateway)
            self.assertEqual(run_git(self.checkout, "config", "--list", "--local").count("user."), 0)
            configure_git(gateway, execute=True)
        self.assertEqual(run_git(self.checkout, "config", "--local", "user.email"), BOT.email)

    def test_configure_git_needs_a_workspace(self):
        with self.assertRaisesRegex(GatewayError, "workspace"):
            configure_git(Mock(config={"repository": REPOSITORY}))


@patch.dict(os.environ, CLEAN, clear=True)
class PushTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.checkout = Path(directory.name).resolve() / "checkout"
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        run_git(self.checkout.parent, "init", "-q", "-b", "main", str(self.checkout))
        run_git(self.checkout, "config", "user.name", "Example")
        run_git(self.checkout, "config", "user.email", "example@example.com")
        run_git(self.checkout, "remote", "add", "origin", f"https://github.com/{REPOSITORY}.git")
        self.commit("README.md", "start")
        run_git(self.checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
        run_git(self.checkout, "switch", "-q", "-c", "feature/one")
        self.head = self.commit("feature.py", "x = 1")
        self.config = {"repository": REPOSITORY, "app_slug": "example-reader", "allow_push": True,
                       "workspace": self.checkout, "default_branch": "main"}

    def commit(self, name, text):
        path = self.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        run_git(self.checkout, "add", name)
        run_git(self.checkout, "commit", "-q", "-m", f"Added {name}")
        return run_git(self.checkout, "rev-parse", "HEAD")

    def gateway(self, responses=()):
        gateway = GitHub(self.config)
        self.addCleanup(gateway.http.close)
        gateway.request = Mock(side_effect=list(responses))
        gateway.installation_token = Mock()
        gateway.installation_token.return_value.__enter__ = Mock(return_value="mock-token")
        gateway.installation_token.return_value.__exit__ = Mock(return_value=False)
        return gateway

    def repo_info(self):
        return {"full_name": REPOSITORY, "default_branch": "main"}

    def ref(self, sha):
        return {"ref": "refs/heads/feature/one", "object": {"sha": sha}}

    def pr(self, **changes):
        repo = {"full_name": REPOSITORY}
        pr = {"number": 7, "draft": True, "state": "open", "user": {"login": "example-reader[bot]"},
              "head": {"ref": "feature/one", "sha": self.head, "repo": repo},
              "base": {"ref": "main", "repo": repo}}
        pr.update(changes)
        return pr

    # Checks before anything is sent ----------------------------------------
    def test_plan_names_the_branch_and_exact_commit(self):
        plan = plan_push(self.checkout, REPOSITORY, "main")
        self.assertEqual((plan.branch, plan.head, plan.ref), ("feature/one", self.head, "refs/heads/feature/one"))
        self.assertFalse(touches_workflows(plan))

    def test_default_branch_and_detached_head_are_refused(self):
        run_git(self.checkout, "switch", "-q", "main")
        with self.assertRaisesRegex(PushError, "default branch"):
            plan_push(self.checkout, REPOSITORY, "main")
        run_git(self.checkout, "switch", "-q", "--detach", self.head)
        with self.assertRaisesRegex(PushError, "detached"):
            plan_push(self.checkout, REPOSITORY, "main")

    def test_wrong_origin_and_missing_base_are_refused(self):
        with self.assertRaisesRegex(PushError, "origin"):
            plan_push(self.checkout, "example-org/elsewhere", "main")
        run_git(self.checkout, "update-ref", "-d", "refs/remotes/origin/main")
        with self.assertRaisesRegex(PushError, "Fetch origin/main"):
            plan_push(self.checkout, REPOSITORY, "main")

    def test_private_files_in_the_tree_or_new_history_are_refused(self):
        self.commit("handoffs/claude/HANDOFF-x-1-Claude.md", "notes")
        with self.assertRaisesRegex(PushError, "handoffs/claude"):
            plan_push(self.checkout, REPOSITORY, "main")
        run_git(self.checkout, "rm", "-q", "-r", "handoffs")
        run_git(self.checkout, "commit", "-q", "-m", "Removed notes")
        with self.assertRaisesRegex(PushError, "new commits"):
            plan_push(self.checkout, REPOSITORY, "main")

    def test_private_path_rules(self):
        for path in ("AGENTS.md", "docs/CLAUDE.md", ".claude/settings.json", "keys/app.pem",
                     "settings.local.toml", "handoff-notes.md", ".env"):
            self.assertTrue(private_path(path), path)
        for path in ("README.md", "agents_guide.py", "settings.example.toml", "src/handoff.py"):
            self.assertFalse(private_path(path), path)

    def test_workflow_changes_are_detected(self):
        self.commit(".github/workflows/ci.yml", "on: push")
        self.assertTrue(touches_workflows(plan_push(self.checkout, REPOSITORY, "main")))

    # The push command ------------------------------------------------------
    def test_writes_are_off_unless_the_profile_allows_them(self):
        self.config["allow_push"] = False
        gateway = self.gateway()
        for action in (lambda: push_branch(gateway, True), lambda: draft_pull_request(gateway, "T", "", True)):
            with self.assertRaisesRegex(GatewayError, "allow_push"):
                action()
        gateway.installation_token.assert_not_called()

    def test_preview_and_refused_approval_ask_for_no_token(self):
        gateway = self.gateway()
        with patch("builtins.print"):
            push_branch(gateway)
            with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="PUSH yes"):
                push_branch(gateway, execute=True)
        gateway.installation_token.assert_not_called()
        with patch("sys.stdin.isatty", return_value=False), patch("builtins.print"):
            with self.assertRaisesRegex(GatewayError, "interactive terminal"):
                push_branch(gateway, execute=True)

    @patch("workforce_gateway.send_commit")
    def test_failing_pre_push_hook_stops_before_any_token(self, send):
        hook = self.checkout / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\necho blocked >&2\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        gateway = self.gateway()
        phrase = f"PUSH {REPOSITORY} feature/one {self.head[:12]}"
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=phrase), \
                patch("builtins.print"):
            with self.assertRaisesRegex(PushError, "pre-push hook"):
                push_branch(gateway, execute=True)
        gateway.installation_token.assert_not_called()
        send.assert_not_called()

    @patch("workforce_gateway.send_commit")
    def test_approved_push_sends_the_commit_and_checks_github(self, send):
        gateway = self.gateway([self.repo_info(), self.ref(self.head)])
        phrase = f"PUSH {REPOSITORY} feature/one {self.head[:12]}"
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=phrase), \
                patch("builtins.print"):
            push_branch(gateway, execute=True)
        gateway.installation_token.assert_called_once_with(PUSH_SCOPES)
        self.assertEqual(send.call_args.args[0].head, self.head)
        self.assertEqual(gateway.request.call_args.args[1], f"/repos/{REPOSITORY}/git/ref/heads/feature/one")

    @patch("workforce_gateway.send_commit")
    def test_workflow_push_asks_for_workflows_write(self, _send):
        head = self.commit(".github/workflows/ci.yml", "on: push")
        gateway = self.gateway([self.repo_info(), self.ref(head)])
        phrase = f"PUSH {REPOSITORY} feature/one {head[:12]}"
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=phrase), \
                patch("builtins.print"):
            push_branch(gateway, execute=True)
        gateway.installation_token.assert_called_once_with({**PUSH_SCOPES, "workflows": "write"})

    @patch("workforce_gateway.send_commit")
    def test_push_not_visible_on_github_is_reported(self, _send):
        gateway = self.gateway([self.repo_info(), self.ref("b" * 40)])
        phrase = f"PUSH {REPOSITORY} feature/one {self.head[:12]}"
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=phrase), \
                patch("builtins.print"):
            with self.assertRaisesRegex(GatewayError, "doesn't show"):
                push_branch(gateway, execute=True)

    # The draft-pr command --------------------------------------------------
    def draft(self, gateway, title="Added a feature"):
        phrase = f"DRAFT {REPOSITORY} feature/one"
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=phrase), \
                patch("builtins.print") as printed:
            draft_pull_request(gateway, title, "Body", execute=True)
        return " ".join(str(c.args[0]) for c in printed.call_args_list)

    def test_draft_pr_is_created_as_a_draft_and_checked(self):
        gateway = self.gateway([self.repo_info(), self.ref(self.head), [], self.pr()])
        output = self.draft(gateway)
        gateway.installation_token.assert_called_once_with(DRAFT_SCOPES)
        sent = gateway.request.call_args.kwargs["json"]
        self.assertEqual((sent["draft"], sent["head"], sent["base"]), (True, "feature/one", "main"))
        self.assertIn("Created draft PR: https://github.com/example-org/example-repository/pull/7", output)

    def test_existing_draft_is_reported_not_duplicated(self):
        gateway = self.gateway([self.repo_info(), self.ref(self.head), [self.pr()]])
        self.assertIn("Already open", self.draft(gateway))
        self.assertNotIn("POST", [c.args[0] for c in gateway.request.call_args_list])

    def test_draft_needs_the_pushed_commit_and_a_matching_pr(self):
        with self.assertRaisesRegex(GatewayError, "Push it first"):
            self.draft(self.gateway([self.repo_info(), self.ref("b" * 40)]))
        with self.assertRaisesRegex(GatewayError, "doesn't match"):
            self.draft(self.gateway([self.repo_info(), self.ref(self.head), [self.pr(draft=False)]]))

    def test_draft_title_must_be_one_line(self):
        with self.assertRaisesRegex(GatewayError, "single-line"):
            draft_pull_request(self.gateway(), "Two\nlines")

    def test_write_commands_are_not_mcp_tools(self):
        listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.gateway())
        self.assertEqual([t["name"] for t in listed["result"]["tools"]],
                         ["pull_request_status", "default_branch_status"])

    def test_allow_push_must_be_a_boolean(self):
        settings = b"""
[github]
repository = "example-org/first"
app_slug = "example-reader"
app_id = 123
installation_id = 456
private_key = "first.pem"
allow_push = "yes"
"""
        with patch.object(Path, "open", mock_open(read_data=settings)):
            with self.assertRaisesRegex(GatewayError, "allow_push"):
                read_config(Path("settings.local.toml"))


class IssueTests(unittest.TestCase):
    def setUp(self):
        self.config = {"repository": REPOSITORY, "app_slug": "example-reader", "allow_issues": True}

    def gateway(self, responses=()):
        gateway = GitHub(self.config)
        self.addCleanup(gateway.http.close)
        gateway.request = Mock(side_effect=list(responses))
        gateway.installation_token = Mock()
        gateway.installation_token.return_value.__enter__ = Mock(return_value="mock-token")
        gateway.installation_token.return_value.__exit__ = Mock(return_value=False)
        return gateway

    def issue(self, **changes):
        issue = {"number": 12, "title": "Something broke", "user": {"login": "example-reader[bot]"}}
        issue.update(changes)
        return issue

    def run_issue(self, gateway, labels=(), title="Something broke"):
        with patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", return_value=f"ISSUE {REPOSITORY}"), patch("builtins.print") as printed:
            create_issue(gateway, title, "Body", labels, execute=True)
        return " ".join(str(c.args[0]) for c in printed.call_args_list)

    def label_file(self, data):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "labels.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_issue_writes_are_off_unless_the_profile_allows_them(self):
        self.config["allow_issues"] = False
        gateway = self.gateway()
        for action in (lambda: create_issue(gateway, "T", "", (), True),
                       lambda: create_labels(gateway, [{"name": "a", "color": "ffffff", "description": ""}], True)):
            with self.assertRaisesRegex(GatewayError, "allow_issues"):
                action()
        gateway.installation_token.assert_not_called()

    def test_preview_and_refused_approval_ask_for_no_token(self):
        gateway = self.gateway()
        with patch("builtins.print"):
            create_issue(gateway, "Something broke", "Body", ["type:bug"])
            with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="ISSUE no"):
                create_issue(gateway, "Something broke", "Body", ["type:bug"], execute=True)
        gateway.installation_token.assert_not_called()

    def test_issue_is_created_with_issues_scope_and_labels(self):
        gateway = self.gateway([{"full_name": REPOSITORY}, [], {"name": "type:bug"}, self.issue()])
        output = self.run_issue(gateway, ["type:bug", "TYPE:BUG"])
        gateway.installation_token.assert_called_once_with(ISSUE_SCOPES)
        method, path = gateway.request.call_args.args[:2]
        self.assertEqual((method, path), ("POST", f"/repos/{REPOSITORY}/issues"))
        self.assertEqual(gateway.request.call_args.kwargs["json"]["labels"], ["type:bug"])
        self.assertIn(f"Created issue: https://github.com/{REPOSITORY}/issues/12", output)

    def test_open_issue_with_the_same_title_is_reported_not_duplicated(self):
        gateway = self.gateway([{"full_name": REPOSITORY}, [self.issue()]])
        self.assertIn("Already open", self.run_issue(gateway))
        self.assertNotIn("POST", [c.args[0] for c in gateway.request.call_args_list])

    def test_pull_requests_with_the_same_title_are_not_duplicates(self):
        pr = self.issue(pull_request={"url": "x"})
        gateway = self.gateway([{"full_name": REPOSITORY}, [pr], self.issue()])
        self.assertIn("Created issue", self.run_issue(gateway))

    def test_missing_labels_stop_before_anything_is_created(self):
        gateway = self.gateway([{"full_name": REPOSITORY}, [], GatewayError("GitHub returned HTTP 404 for GET x.")])
        with self.assertRaisesRegex(GatewayError, "don't exist yet: type:bug"):
            self.run_issue(gateway, ["type:bug"])
        self.assertNotIn("POST", [c.args[0] for c in gateway.request.call_args_list])

    def test_a_mismatched_created_issue_is_reported(self):
        gateway = self.gateway([{"full_name": REPOSITORY}, [], self.issue(user={"login": "someone"})])
        with self.assertRaisesRegex(GatewayError, "doesn't match"):
            self.run_issue(gateway)

    def test_title_and_label_names_are_checked(self):
        with self.assertRaisesRegex(GatewayError, "single-line"):
            create_issue(self.gateway(), "Two\nlines")
        with self.assertRaisesRegex(GatewayError, "Label names"):
            create_issue(self.gateway(), "Fine", "", ["no/slash"])
        with self.assertRaisesRegex(GatewayError, "at most 10"):
            create_issue(self.gateway(), "Fine", "", [f"l{i}" for i in range(11)])

    def test_labels_creates_only_the_missing_ones(self):
        labels = read_label_file(self.label_file([
            {"name": "type:bug", "color": "#D73A4A", "description": "Something works wrong"},
            {"name": "sev:polish", "color": "f9d0c4", "description": "A small nicety"}]))
        self.assertEqual(labels[0]["color"], "d73a4a")
        gateway = self.gateway([{"full_name": REPOSITORY}, {"name": "type:bug"},
                                GatewayError("GitHub returned HTTP 404 for GET x."), {"name": "sev:polish"}])
        with patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", return_value=f"LABELS {REPOSITORY} 2"), patch("builtins.print") as printed:
            create_labels(gateway, labels, execute=True)
        gateway.installation_token.assert_called_once_with(ISSUE_SCOPES)
        posts = [c for c in gateway.request.call_args_list if c.args[0] == "POST"]
        self.assertEqual([c.kwargs["json"]["name"] for c in posts], ["sev:polish"])
        self.assertIn("Created 1 label(s); 1 already existed", " ".join(str(c.args[0]) for c in printed.call_args_list))

    def test_label_file_is_checked(self):
        for data, message in (([], "1 to 100"), ([{"name": "a", "color": "red", "description": ""}], "hex color"),
                              ([{"name": "a", "color": "ffffff", "description": "x"},
                                {"name": "A", "color": "ffffff", "description": "y"}], "same label twice")):
            with self.assertRaisesRegex(GatewayError, message):
                read_label_file(self.label_file(data))

    def test_issue_commands_are_not_mcp_tools(self):
        listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.gateway())
        self.assertEqual([t["name"] for t in listed["result"]["tools"]],
                         ["pull_request_status", "default_branch_status"])

    def test_allow_issues_must_be_a_boolean(self):
        settings = b"""
[github]
repository = "example-org/first"
app_slug = "example-reader"
app_id = 123
installation_id = 456
private_key = "first.pem"
allow_issues = 1
"""
        with patch.object(Path, "open", mock_open(read_data=settings)):
            with self.assertRaisesRegex(GatewayError, "allow_issues"):
                read_config(Path("settings.local.toml"))


class WorkbenchCoreTests(unittest.TestCase):
    def setUp(self):
        self._old_delay = os.environ.get("WORKBENCH_DEMO_DELAY")
        os.environ["WORKBENCH_DEMO_DELAY"] = "0"
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.cfg_path = self.root / "workbench.toml"
        self.cfg_path.write_text(
            '[workbench]\n'
            'title = "Example Bench"\n'
            'owner_label = "Tester"\n\n'
            '[projects.alpha]\n'
            'repository = "example-org/alpha"\n'
            'default_branch = "main"\n'
            'gateway_config = "settings.local.toml"\n'
            'gateway_profile = "alpha"\n\n'
            '[projects.alpha.desks.builder]\n'
            'name = "Builder"\n'
            'label = "Demo"\n'
            'adapter = "demo"\n'
            'role = "Builds things"\n'
            'workspace = "repo"\n'
            'color = "#2e8b57"\n\n'
            '[projects.alpha.desks.reviewer]\n'
            'name = "Reviewer"\n'
            'label = "Demo"\n'
            'adapter = "demo"\n'
            'role = "Reviews plans"\n'
            'workspace = "repo"\n'
            'color = "#b8734b"\n\n'
            '[projects.alpha.desks.standin]\n'
            'name = "Standin"\n'
            'adapter = "stand-in"\n'
            'workspace = "repo"\n',
            encoding="utf-8",
        )
        (self.root / "settings.local.toml").write_text("# placeholder\n", encoding="utf-8")
        self.config = wb_server.load_workbench_config(self.cfg_path)
        self.bench = wb_server.Workbench(self.config, self.state)

    def tearDown(self):
        if self._old_delay is None:
            os.environ.pop("WORKBENCH_DEMO_DELAY", None)
        else:
            os.environ["WORKBENCH_DEMO_DELAY"] = self._old_delay
        self.tmp.cleanup()

    @staticmethod
    def _wait_for(condition, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.02)
        return False

    def test_store_persists_skips_torn_lines_and_backs_up_once_per_day(self):
        store = WorkbenchStore(self.state)
        store.append("alpha", "builder", "user", "hello")
        with (self.state / "conversations" / "alpha--builder.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('{"id": 2, "broken')
        reloaded = WorkbenchStore(self.state)
        self.assertEqual([m["text"] for m in reloaded.messages("alpha", "builder")], ["hello"])
        first = reloaded.backup(self.root / "backups")
        self.assertTrue((first / "conversations" / "alpha--builder.jsonl").is_file())
        self.assertIsNone(reloaded.backup(self.root / "backups"))

    def test_cli_adapters_enforce_read_only_flags(self):
        identity = {"name": "Builder", "label": "CLI"}
        store = WorkbenchStore(self.state)
        with patch.object(wb_adapters.shutil, "which", return_value="tool"), \
             patch.object(wb_adapters.CLIAdapter, "probe", lambda _self: None):
            codex = wb_adapters.CodexAdapter("alpha", "builder", identity, self.repo, store)
            claude = wb_adapters.ClaudeAdapter("alpha", "builder", identity, self.repo, store)
            agy = wb_adapters.AgyAdapter("alpha", "builder", identity, self.repo, store)

        codex_done = subprocess.CompletedProcess(
            [], 0,
            stdout='{"type":"thread.started","thread_id":"t1"}\n'
                   '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n',
            stderr="",
        )
        with patch.object(wb_adapters.subprocess, "run", return_value=codex_done) as run:
            self.assertEqual(codex.run_turn("t0", "hi"), ("ok", "t1", None))
        self.assertIn('sandbox_mode="read-only"', run.call_args.args[0])

        claude_done = subprocess.CompletedProcess(
            [], 0, stdout='{"session_id":"s1","subtype":"success","result":"ok"}', stderr=""
        )
        with patch.object(wb_adapters.subprocess, "run", return_value=claude_done) as run:
            self.assertEqual(claude.run_turn(None, "hi"), ("ok", "s1", None))
        cmd = run.call_args.args[0]
        self.assertIn("--restricted", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Grep,Glob")

        agy_done = subprocess.CompletedProcess(
            [], 0, stdout='{"conversation_id":"c1","status":"SUCCESS","response":"ok\\n"}\n', stderr=""
        )
        with patch.object(wb_adapters.subprocess, "run", return_value=agy_done) as run:
            self.assertEqual(agy.run_turn("c0", "hi"), ("ok", "c1", None))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertIn("--sandbox", cmd)

    def test_meeting_room_and_gateway_ci_integration(self):
        fake_gw = Mock()
        fake_gw.pull_request.return_value = {
            "number": 7, "title": "Generic CI", "state": "open", "merged": False,
            "url": "https://example.com/pull/7", "head_sha": "a" * 40,
            "check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"}],
            "commit_status": None,
        }
        fake_gw.default_branch_status.return_value = {
            "branch": "main", "head_sha": "b" * 40, "url": "https://example.com/commit/b",
            "check_runs": [{"name": "privacy", "status": "completed", "conclusion": "success"}],
            "commit_status": None,
        }
        bench = wb_server.Workbench(self.config, self.state, gateway_factory=lambda _p, _pr: fake_gw)
        desks = bench.project("alpha")

        targets, error = desks.send_meeting("Hello @reviewer", ["builder", "reviewer"])
        self.assertIsNone(error)
        self.assertEqual(targets, ["reviewer"])
        self.assertTrue(self._wait_for(lambda: not desks.adapters["reviewer"].working))
        self.assertTrue(any(m.get("speaker") == "reviewer" for m in bench.store.messages("alpha", "meeting")))

        ci_pr = desks.refresh_pr(7)
        self.assertEqual((ci_pr["pr"]["number"], ci_pr["pr"]["result"]), (7, "success"))
        ci_main = desks.refresh_default()
        self.assertEqual((ci_main["master"]["branch"], ci_main["master"]["result"]), ("main", "success"))
        self.assertEqual([p["id"] for p in desks.setup_check("builder")["pills"]],
                         ["cli", "workspace", "git", "gateway"])

    def test_http_guards_demo_config_and_not_in_mcp(self):
        demo = wb_server.demo_config(self.repo)
        self.assertTrue(demo["demo_mode"])
        handler = type("H", (wb_server.Handler,), {"bench": self.bench})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        handler.port = port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def req(method, path, body=None, **headers):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers.setdefault("Host", f"127.0.0.1:{port}")
                payload = None if body is None else json.dumps(body)
                conn.request(method, path, payload, {k.replace("_", "-"): v for k, v in headers.items()})
                resp = conn.getresponse()
                data = json.loads(resp.read() or b"{}")
                conn.close()
                return resp.status, data

            self.assertEqual(req("GET", "/api/health"), (200, {"ok": True}))
            self.assertEqual(req("GET", "/api/state", Host="evil.example")[0], 403)
            self.assertEqual(req("GET", "/../server.py")[0], 404)
            self.assertEqual(req("POST", "/api/conversations/builder", {"project": "alpha", "text": "hi"})[0], 403)
            self.assertEqual(req("POST", "/api/conversations/builder", {"project": "alpha", "text": "hi"},
                                 X_Workbench="1", Origin="http://evil.example")[0], 403)
            self.assertEqual(req("POST", "/api/conversations/builder", {"project": "alpha", "text": "hi"},
                                 X_Workbench="1", Origin=f"http://127.0.0.1:{port}")[0], 200)
            self.assertTrue(self._wait_for(lambda: not self.bench.project("alpha").adapters["builder"].working))
            self.assertEqual(req("POST", "/api/ui", {"project": "alpha", "theme": "bad"}, X_Workbench="1")[0], 400)
            self.assertEqual(req("POST", "/api/ui", {"project": "alpha", "theme": "dark"}, X_Workbench="1")[0], 200)
            self.assertEqual(req("POST", "/api/server/shutdown", {})[0], 403)
            with patch.object(wb_server.threading, "Timer") as timer:
                self.assertEqual(req("POST", "/api/server/shutdown", {}, X_Workbench="1")[0], 200)
            timer.assert_called_once()
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Workbench is CLI-only and never exposed as an MCP tool.
        tools = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, Mock())["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {"pull_request_status", "default_branch_status"})

    def test_roundtable_usage_contributions_and_asset_audit(self):
        import struct
        import zlib
        from workbench_core import assets as wb_assets
        from workbench_core import stats as wb_stats

        # 1. Roundtable discussion & summary
        desks = self.bench.project("alpha")
        self.bench.save_ui("alpha", {"meeting_agenda": "Architecture review"})
        targets, err = desks.discuss_round(["builder", "reviewer"])
        self.assertIsNone(err)
        self.assertEqual(targets, ["builder", "reviewer"])
        self.assertTrue(self._wait_for(lambda: not desks.roundtable_active and not any(a.working for a in desks.adapters.values())))
        who, err2 = desks.summarize_meeting(["builder", "reviewer"])
        self.assertIsNone(err2)
        self.assertEqual(who, "builder")
        self.assertTrue(self._wait_for(lambda: not desks.adapters["builder"].working))

        # 2. Token usage & contributions heatmap
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Builder"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "builder[bot]@users.noreply.github.com"], check=True)
        (self.repo / "README.md").write_text("# Alpha\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "Init"], check=True)

        wb_stats.record_usage(self.bench.store, "alpha", "builder",
                              {"input_tokens": 200, "output_tokens": 100, "total_tokens": 300})
        usage = self.bench.usage_stats("alpha")
        builder_u = next(a for a in usage["agents"] if a["id"] == "builder")
        self.assertEqual(builder_u["today"]["total_tokens"], 300)
        contrib = self.bench.contribution_stats(weeks=4, fresh=True)
        self.assertEqual(contrib["totals"]["all"], 1)

        # 3. Desk Git summary & Art Wall + PNG pixel/C2PA audit
        sprites = self.repo / "assets" / "drafts" / "sprites"
        cards = self.repo / "assets" / "drafts" / "cards"
        sprites.mkdir(parents=True)
        cards.mkdir(parents=True)

        def chunk(ctype, payload):
            crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
            return struct.pack(">I4s", len(payload), ctype) + payload + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 6, 0, 0, 0)
        raw = bytes([0, 200, 50, 50, 255, 0, 0, 0, 0, 0, 50, 180, 90, 255, 50, 180, 90, 128])
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"c2pa", b"manifest") + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
        (sprites / "orb.png").write_bytes(png)
        (cards / "orb.md").write_text("# Orb\nElement: Aether\n", encoding="utf-8")

        st = self.bench.state("alpha")
        self.assertGreaterEqual(st["desks"][0]["dirty_count"], 1)
        self.assertTrue(desks.inspect_git("builder")["ok"])

        listing = desks.list_assets(fresh=True)
        self.assertEqual(listing["total"], 1)
        item = listing["assets"][0]
        self.assertEqual((item["width"], item["height"]), (2, 2))
        self.assertEqual(item["companion"]["name"], "orb.md")
        detail = desks.asset_detail("builder", "assets/drafts/sprites/orb.png")
        self.assertIn("Element: Aether", detail["companion"]["text"])

        audit = desks.audit_asset("builder", "assets/drafts/sprites/orb.png")
        self.assertEqual(audit["png_stats"]["black_touching_art"], 1)
        self.assertIn("Embedded metadata detected", audit["report"])
        with self.assertRaises(wb_assets.AssetError):
            desks.asset_raw("builder", "../workbench.toml")
