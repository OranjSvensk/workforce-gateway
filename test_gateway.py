from pathlib import Path
import unittest
from unittest.mock import Mock, mock_open, patch

from workforce_gateway import CI_SCOPES, GatewayError, GitHub, SCOPES, read_config, rpc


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
