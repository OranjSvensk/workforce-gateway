# Workforce Gateway

Workforce Gateway is a local command-line tool and MCP server for reading a GitHub pull request and the CI signals visible on its head commit. Each named profile selects one GitHub App installation and repository. Each running server stays bound to that profile. The MCP tool takes a PR number.

## Setup

1. Create a GitHub App and grant read-only access to Pull requests, Checks, and Commit statuses. GitHub includes Metadata access. Install the App on the repository you intend to read.
2. Generate an App private key and keep it outside this checkout. Copy `settings.example.toml` to an untracked `settings.local.toml` and fill in your own settings. Add a named profile for each App and repository you want to use. Existing configs with a single [github] section still work.
3. Install the package in your Python environment with `python -m pip install .`.

Read a pull request locally.

```text
workforce-gateway --config settings.local.toml --profile example pr 28
```

Read the CI of the commit at the head of the default branch. The profile's `default_branch` is used when set; otherwise the gateway asks GitHub for the repository's default branch. This read needs only Metadata, Checks, and Commit statuses.

```text
workforce-gateway --config settings.local.toml --profile example ci
```

## Use from an MCP client

Set your client's local stdio server command to the installed `workforce-gateway` executable. Give it `--config` and the absolute config path, `--profile` and the profile name, then `serve`. Configure the client to expose `pull_request_status` (takes a PR number) and `default_branch_status` (takes no arguments) for this server.

The gateway verifies the App, scopes a temporary installation token to the configured repository and read permissions, reads the PR and the checks for the returned head SHA, then revokes the token. Check visibility is scoped to the PR’s base repository. The response does not include branch protection or merge readiness.

## Refresh a checked-out repository

Set the profile's Git workspace and default branch, then preview the fetch.

```text
workforce-gateway --config settings.local.toml --profile example fetch
```

Rerun with `--execute` and confirm the download in the terminal. Fetch requires the App to have read access to Contents. The gateway fetches only the configured default branch and updates its cached origin ref only if it can fast-forward. It reports whether the local commit is ahead of or behind and leaves working files and local branches as they are.

All credentials remain in the operator's local environment. This gateway exposes a read tool. An operator who gives an agent unrestricted access to the same local account needs separate operating-system isolation for the private key.

Licensed under the [MIT License](LICENSE).
