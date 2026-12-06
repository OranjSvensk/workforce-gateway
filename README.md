# Workforce Gateway

Workforce Gateway is a local command-line tool and MCP server for reading a GitHub pull request and the CI signals visible on its head commit. Each running server uses one GitHub App installation and one configured repository. The MCP tool takes a PR number.

## Setup

1. Create a GitHub App and grant read-only access to Pull requests, Checks, and Commit statuses. GitHub includes Metadata access. Install the App on the repository you intend to read.
2. Generate an App private key and keep it outside this checkout. Copy `settings.example.toml` to an untracked `settings.local.toml` and fill in your own settings. Make a separate config for each App and repository you want to use.
3. Install the package in your Python environment with `python -m pip install .`.

Read a pull request locally.

```text
workforce-gateway --config settings.local.toml pr 28
```

## Use from an MCP client

Set your client's local stdio server command to the installed `workforce-gateway` executable. Give it the arguments `--config`, the absolute path to the selected config, and `serve`. Configure the client to expose `pull_request_status` for this server.

The gateway verifies the App, scopes a temporary installation token to the configured repository and read permissions, reads the PR and the checks for the returned head SHA, then revokes the token. Check visibility is scoped to the PR’s base repository. The response does not include branch protection or merge readiness.

All credentials remain in the operator's local environment. This gateway exposes a read tool. An operator who gives an agent unrestricted access to the same local account needs separate operating-system isolation for the private key.

Licensed under the [MIT License](LICENSE).
