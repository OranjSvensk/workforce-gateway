import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, mock_open, patch

from git_identity import Identity, IdentityError, apply_identity, plan_identity
from workforce_gateway import (CI_SCOPES, METADATA_SCOPE, GatewayError, GitHub, SCOPES,
                               configure_git, read_config, rpc)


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
