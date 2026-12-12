<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/horizontal-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/horizontal-light.svg">
    <img alt="OranjWorks" src="docs/brand/horizontal-light.svg" width="320">
  </picture>
</p>

# Workforce Gateway

Workforce Gateway is a local command-line tool and MCP server for reading a GitHub pull request and the CI signals visible on its head commit. With a profile's explicit opt-in, the command line can also push a feature branch, open a draft pull request, and open issues with labels, each after approval typed in a terminal. Each named profile selects one GitHub App installation and repository. Each running server stays bound to that profile. An **OranjWorks** project.

## Status (2026-12-12, version 0.7.0)

| Area | State |
| :--- | :--- |
| Read PRs and CI | **Done.** `pr` reads a pull request and the checks on its head commit; `ci` reads the head of the default branch. Both are also MCP tools. |
| Repository profiles | **Done.** Named profiles, each bound to one App installation and repository. Single-`[github]` configs still work. |
| Default-branch fetch | **Done.** Read-only, fast-forward-only refresh of the cached origin ref, after typed approval. |
| Commit identity | **Done.** `configure-git` sets a checkout to commit as the App's bot account, per worktree. |
| Feature-branch push and draft PRs | **Done.** Opt-in per profile, typed approval, scoped short-lived tokens, and private-file checks before anything leaves the machine. |
| Issues and labels | **Done.** `issue` opens an issue with existing labels; `labels` creates missing labels from a JSON file. Opt-in per profile with `allow_issues`, typed approval, Issues-only tokens. |
| CI | **Done.** 53 unit tests on Python 3.11 and 3.12, a private-file check, a commit-attribution check and a full-history secret scan on every pull request and push to `main`. |

### Recent changes

| Change | |
| :--- | :--- |
| `issue` and `labels` commands | this PR |
| Commit attribution check works for any repository owner | #7 |
| CI accepts the co-author line GitHub adds when squash-merging a bot's pull request | #6 |
| Commit attribution check added to CI | #5 |
| Approved feature-branch `push` and `draft-pr` commands | #4 |
| `configure-git` to commit as the App's bot account | #3 |
| CI for tests, secret scanning and private files | #2 |
| `ci` read for the default branch's head commit | #1 |

## Commands

| Command | What it does | Writes | In MCP |
| :--- | :--- | :--- | :--- |
| `pr <number>` | Read a pull request and its head commit CI | No | `pull_request_status` |
| `ci` | Read the CI of the default branch's head commit | No | `default_branch_status` |
| `serve` | Serve the read tools over stdio | No | — |
| `fetch` | Preview, then approve, a default-branch fetch | Local refs only | No |
| `configure-git` | Preview, then save, the App's bot identity in a checkout | Local Git settings only | No |
| `push` | Preview, then approve, a push of the checked-out feature branch | GitHub branch | No |
| `draft-pr` | Preview, then approve, a draft PR for the pushed branch | GitHub pull request | No |
| `issue` | Preview, then approve, an issue with existing labels | GitHub issue | No |
| `labels` | Preview, then approve, creating the missing labels from a JSON file | GitHub labels | No |

## Setup

1. Create a GitHub App and grant read-only access to Pull requests, Checks, and Commit statuses. GitHub includes Metadata access. Install the App on the repository you intend to read.
2. Generate an App private key and keep it outside this checkout. Copy `settings.example.toml` to an untracked `settings.local.toml` and fill in your own settings. Add a named profile for each App and repository you want to use. Existing configs with a single `[github]` section still work.
3. Install the package in your Python environment (3.11 or later) with `python -m pip install .`.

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

The gateway verifies the App, scopes a temporary installation token to the configured repository and read permissions, reads the PR and the checks for the returned head SHA, then revokes the token. Check visibility is scoped to the PR's base repository. The response does not include branch protection or merge readiness.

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

It changes only local Git settings and never writes to GitHub. In a repository with more than one worktree it saves per-worktree settings, so other checkouts keep their own identity. Turn those on first with `git config extensions.worktreeConfig true`. It won't overwrite a different name or email that is already set. After saving, it checks the author and committer a commit would actually get, and reports an environment override such as `GIT_AUTHOR_NAME`.

## Push a feature branch and open a draft PR

Writes are off until a profile sets `allow_push = true`, with `workspace` and `default_branch`. The App also needs Contents write (and Pull requests write for draft PRs). Commit on a feature branch in the checkout, then preview.

```text
workforce-gateway --config settings.local.toml --profile example push
workforce-gateway --config settings.local.toml --profile example draft-pr --title "Added a feature" --body-file pr.md
```

Rerun either command with `--execute`. It asks you to type `PUSH <repository> <branch> <commit>` or `DRAFT <repository> <branch>` in an interactive terminal; anything else cancels before a token exists.

- **Push** sends exactly the previewed commit of the checked-out branch and then confirms on GitHub that the branch points at it. It never pushes the default branch, a detached HEAD or with force. It refuses agent instruction files, handoff notes, local settings and key files (`.pem`, `.key`, and similar) anywhere in the pushed tree or its new commits. It runs the checkout's `pre-push` hook offline first, and stops if the branch changed since the preview. The token is scoped to Contents write, plus Workflows write only when the branch changes `.github/workflows/`, and Git receives it in a header inside a temporary repository, so hooks and the checkout's configuration never see it.
- **Draft PR** opens a draft from the pushed branch into the default branch only if GitHub's branch is at your local commit. If a matching draft is already open, it reports that one instead of opening another, and it checks that the PR GitHub returns is a draft by the App for that branch and commit.

Both revoke their token when they finish or fail.

## Open issues and create labels

Issue writes are off until a profile sets `allow_issues = true`, and the App needs Issues write. Preview first:

```text
workforce-gateway --config settings.local.toml --profile example labels --file labels.json
workforce-gateway --config settings.local.toml --profile example issue --title "Something broke" --body-file issue.md --label type:bug --label sev:polish
```

Rerun with `--execute`. It asks you to type `LABELS <repository> <count>` or `ISSUE <repository>` in an interactive terminal; anything else cancels before a token exists.

- **Labels** reads a JSON list of `{"name", "color", "description"}` objects (six-digit hex colors, single-line descriptions) and creates only the labels the repository doesn't have yet. Labels already on GitHub are never changed.
- **Issue** accepts up to 10 labels, all of which must already exist, so a typo can't create a stray label. If the App already has an open issue with the same title, it reports that one instead of opening another, and it checks that the issue GitHub returns was opened by the App with that title.

Both use a token limited to Metadata read and Issues write, and revoke it when they finish or fail.

## Local Workbench

Run a local-only browser office UI for read-only planning chats, roundtable Meeting Room brainstorming (agenda, 1-round sequential discussion, summary), at-a-glance desk Git strips and diff inspection, multi-workspace Art Wall & pixel/metadata Lightbox inspector (1×–16× zoom/pan, nearest-neighbor toggle, 3×3 tile seam preview, side-by-side A/B compare, paired `.md`/`.json` brief viewer, pure-stdlib PNG pixel & C2PA metadata audit), provider token usage meters, a 20-week local Git contributions heatmap, setup health pills, and CI status cards. Try it right away in offline demo mode with no configuration file:

```text
workforce-gateway workbench --demo
```

Then open `http://127.0.0.1:8765/` in your browser. To connect your own workspaces, read-only CLI adapters (`codex`, `claude`, `agy`, `demo`, or `stand-in`), and optional GitHub CI profiles, copy `workbench.example.toml` to an untracked `workbench.local.toml` and run:

```text
workforce-gateway workbench --workbench-config workbench.local.toml
```

The Workbench server binds only to `127.0.0.1`, guards every write endpoint with local `Host`, `Origin`, and `X-Workbench` header checks, stores conversations locally in `.workbench-state/` (git-ignored), and reads GitHub CI through `workforce_gateway`'s own read-only methods.

## Security model

- All credentials remain in the operator's local environment. Every command uses a short-lived installation token scoped to one repository and the fewest permissions it needs, and revokes it when done.
- The MCP server exposes read tools only. `fetch`, `configure-git`, `push`, `draft-pr`, `issue`, `labels` and `workbench` are command-line only, and every write needs approval typed in an interactive terminal.
- An operator who gives an agent unrestricted access to the same local account needs separate operating-system isolation for the private key.

## Development

```text
python -m pip install .
python -m unittest -v test_gateway
```

CI (`.github/workflows/ci.yml`) runs the tests on Python 3.11 and 3.12, rejects tracked private or credential files, checks commit attribution, and scans the full history for secrets with gitleaks.

## License

Licensed under the [MIT License](LICENSE).

---

<p align="center"><sub>© 2026 OranjWorks · Logo artwork from the OranjWorks Brand Identity v1.0.</sub></p>
