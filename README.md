# Workforce Gateway

Workforce Gateway is a local command-line tool and MCP server for reading a GitHub pull request and the CI signals visible on its head commit. With a profile's explicit opt-in, the command line can also push a feature branch and open a draft pull request, each after approval typed in a terminal. Each named profile selects one GitHub App installation and repository. Each running server stays bound to that profile. The MCP tool takes a PR number.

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

## Commit as the App's bot account

Set the profile's `workspace`, then preview the Git identity the checkout would get.

```text
workforce-gateway --config settings.local.toml --profile example configure-git
```

The gateway reads the App's bot account from GitHub with a metadata-only token and shows the name (`<app_slug>[bot]`) and the noreply email for that account. Rerun with `--execute` to save them as the checkout's `user.name` and `user.email`. Using the App login as the name lets GitHub link the commits to the bot account, and a squash merge of the bot's pull request doesn't add a co-author line.

It changes only local Git settings and never writes to GitHub. In a repository with more than one worktree it saves per-worktree settings, so other checkouts keep their own identity. Turn those on first with `git config extensions.worktreeConfig true`. It won't overwrite a different name or email that is already set. After saving, it checks the author and committer a commit would actually get, and reports an environment override such as `GIT_AUTHOR_NAME`. This command is not exposed to MCP clients.

## Push a feature branch and open a draft PR

Writes are off until a profile sets `allow_push = true`, with `workspace` and `default_branch`. The App also needs Contents write (and Pull requests write for draft PRs). Commit on a feature branch in the checkout, then preview.

```text
workforce-gateway --config settings.local.toml --profile example push
workforce-gateway --config settings.local.toml --profile example draft-pr --title "Added a feature" --body-file pr.md
```

Rerun either command with `--execute`. It asks you to type `PUSH <repository> <branch> <commit>` or `DRAFT <repository> <branch>` in an interactive terminal; anything else cancels before a token exists.

- **Push** sends exactly the previewed commit of the checked-out branch and then confirms on GitHub that the branch points at it. It never pushes the default branch, a detached HEAD or with force. It refuses agent instruction files, handoff notes, local settings and key files (`.pem`, `.key`, and similar) anywhere in the pushed tree or its new commits. It runs the checkout's `pre-push` hook offline first, and stops if the branch changed since the preview. The token is scoped to Contents write, plus Workflows write only when the branch changes `.github/workflows/`, and Git receives it in a header inside a temporary repository, so hooks and the checkout's configuration never see it.
- **Draft PR** opens a draft from the pushed branch into the default branch only if GitHub's branch is at your local commit. If a matching draft is already open, it reports that one instead of opening another, and it checks that the PR GitHub returns is a draft by the App for that branch and commit.

Both revoke their token when they finish or fail. Neither is exposed to MCP clients.

All credentials remain in the operator's local environment. The MCP server exposes read tools only. An operator who gives an agent unrestricted access to the same local account needs separate operating-system isolation for the private key.

Licensed under the [MIT License](LICENSE).
