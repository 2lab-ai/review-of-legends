# Review of Legends

**A self-hosted code review bot that brings several specialist reviewers to every pull request.**

Connect your own llmux accounts, choose GitHub repositories, and let the bot post actionable inline findings, a change outline, and an executive summary. Reviews run on your machine; the configured model provider receives the review prompts and what the reviewers open of the change and the repository.

## What it does today

- **An orchestrator that leads each review:** it reads the change, decides which reviewers to call and what each should look at, checks every finding in the code, merges duplicates, and writes the one report that is posted. Its model and effort are settings.
- **Eight review perspectives it can call:** correctness, regression, security, maintainability, tests, reliability, red-team, and simplification. Enable the optional server architect per repository.
- **Reviewers that open the code themselves:** no prompt carries a diff. Read-only MCP tools let each reviewer diff the change and read, search and list the repository before and after it.
- **A report that is checked:** no finding disappears without a reason, and a blocking one is dropped or lowered only with lines quoted from the repository, which the service looks up itself.
- **Reviews that follow the conversation:** merge findings on the same line, avoid repeating open findings, respect earlier answers, answer what people write back in the thread, and tally feedback. Resolving outdated threads requires optional Contents write permission.
- **You have the last word on a P0/P1:** tick its checkbox in the bot's comment and it does not come back on that pull request, whatever its wording or line. When none is left open, the pull request is approved right away, without a new commit ([Dismissing a P0/P1](docs/operations.md#dismissing-a-p0p1)).
- **A review scope that says what it skipped:** generated files, documentation and vendored dependencies are not reviewed unless a repository asks for them, secret files such as `.env` are never shown to a model, and every review names the files nobody opened.
- **It learns your repository:** the orchestrator keeps short pages about each repository and reads its own `.rol/orchestrator.md`. When no configured reviewer covers what a change needs, it writes one, runs it, and can keep it for that repository ([Memory](docs/operations.md#memory-of-a-repository)).
- **You know when it is done:** the pull request shows when the review started, when it should be finished and, while it waits, its place in the queue. A Slack message or a mention tells its author when it is done, as each person chose ([Notifications](docs/operations.md#notifications)). The review explains where its time went.
- **Visible progress:** a live PR comment reports whom the orchestrator called and each one's progress; a visual outline explains the change and a separate summary synthesizes the results.
- **UI diff for web frontends:** switch it on per repository and the visual outline also carries before/after screenshots of the changed screens with the changed pixels highlighted, made by [ui-diff](https://github.com/imuratalpay/ui-diff) and stored on the repository's own `ui-diff-assets` branch. The PR's code it starts can run in a Docker container that sees nothing of the host.
- **A contributor gate for public repositories:** review, and approve fork CI for, only approved contributors listed in the repository's own `.github/APPROVED_CONTRIBUTORS`; company accounts get in by verifying their email domain, anyone else by signing a contributor pledge that a maintainer accepts with one merge.
- **Continuous review without a webhook server:** poll open PRs, skip drafts, review new commits, cap concurrency, and retry failed attempts with backoff.
- **Your models and rules:** use llmux's ChatGPT/Codex accounts, configure fallback models, tune prompts, and incorporate repository rules from the PR's base revision.
- **Controlled merge checks:** minimum reviewer quorum and optional required reviewers, whose blocking findings fail a commit status. The `reviewed/<branch>` status records review history, not proof that the latest head passed.
- **Auto-approve:** when every changed file was opened in full and no blocking finding is open (none was raised, or people dismissed them), a second GitHub account approves the PR at the reviewed commit, through `gh` with that account's own key. It is on for every repository by default and switched per repository in the config or on the dashboard. Nothing is approved until you set the key with `rol approver set`: a fine-grained token limited to the reviewed repositories with *Pull requests: Read and write*. A later commit that fails review dismisses that approval. See [Auto-approve](docs/operations.md#auto-approve).
- **Optional operator dashboard:** queue, history, retries, model policy, prompts, repository settings, and account usage. Its web/OAuth deployment is separate from the CLI quick start.

## Install and set up

Install from the 2lab-ai Homebrew tap (published with each stable release):

```sh
brew tap 2lab-ai/tap
brew install review-of-legends
rol setup
```

Or use the fully qualified formula, following [llmux's installation pattern](https://github.com/2lab-ai/llmux#install):

```sh
brew install 2lab-ai/tap/review-of-legends
rol setup
```

For [xbrew](https://github.com/2lab-ai/xbrew) users, the included bundle installs llmux and RoL together after the taps are published. From a checkout:

```sh
# If Homebrew is absent: xbrew install brew, then apply its printed PATH instructions.
xbrew bundle packaging/xbrew/software.yaml
rol setup
```

The bundle registers and trusts both taps before installation. An optional macOS local recipe for `xbrew install review-of-legends` is included; see [xbrew distribution](docs/distribution.md#xbrew).

Until publication, run from a checkout with Python 3.10+, Git, GitHub CLI, and OpenSSL installed:

```sh
git clone https://github.com/2lab-ai/review-of-legends.git
cd review-of-legends
./bin/rol setup
```

`rol setup` walks through:

1. GitHub CLI authentication (needed to clone PR source).
2. Reusing llmux via `llmux env`, or installing `2lab-ai/tap/llmux`; optionally connecting your ChatGPT subscription with `llmux login --codex`. A stopped local server can be started by setup.
3. Naming and creating your own GitHub App through GitHub's browser manifest flow, automatically saving its key, or importing an existing App. Setup suggests a unique name; you approve the installation on GitHub.
4. Choosing an installation and the repositories to monitor, selecting a model, and deciding whether to process existing PRs on first start.
5. Saving private configuration, running diagnostics, offering to set the auto-approve key, and offering to start the review bot. A Homebrew installation starts a background service; a source checkout runs in the foreground.

Re-run setup to change the configuration. Existing configuration is backed up; an interrupted App installation resumes from the saved registration. Keep the terminal open during browser authorization. Setup uses no hosted callback service.

**Before starting:** the bot posts to the selected repositories and uses your connected model account. By default, existing PRs form a baseline; subsequent PRs and commits are reviewed. Choose backlog review in setup to include existing PRs immediately.

## Everyday commands

```sh
rol doctor                        # check configuration, GitHub credentials, and proxy reachability
rol start                         # Homebrew background service
rol status
rol stop
rol daemon                        # foreground, also usable with your own supervisor
rol once --repo owner/repo --pr 42 --dry-run
rol once --repo owner/repo --pr 42
rol approver set                  # the key auto-approve approves with (set | status | clear)
```

Configuration and credentials live in `~/.config/review-of-legends/`; state and review workspaces live in its `data/` directory. Credentials are written with mode `0600`. They are not stored in the Homebrew Cellar or repository. `ROL_HOME` selects another directory for foreground use. `rol --config /path/reviewer.json daemon` runs an existing deployment configuration.

Homebrew upgrades retain settings and state. `brew services restart review-of-legends` loads an upgrade. llmux is managed independently (`llmux update`, `llmux restart`). Setup's local llmux process survives the terminal but is not registered for reboot; use llmux's own service management for unattended restarts.

## Configuration and boundaries

- The default model is the `sol` alias (the newest GPT Sol [1M] model in llmux's catalog), then `grok`; `astra`, `sol` and `grok` follow llmux's model updates, and the review names the model that ran. Select a model your llmux account can serve. A reachable model catalog is not a guarantee of available subscription quota.
- The default App needs Contents read, Pull requests write, Issues write (for reactions to comment commands), and Commit statuses write. No webhook endpoint is required. It cannot resolve threads automatically without Contents write.
- One setup selects one GitHub App installation. For multiple organizations, use separate `ROL_HOME` directories and foreground supervisors.
- llmux keeps upstream subscription credentials. RoL stores only its downstream client key; it does not copy ChatGPT login tokens. Remote llmux endpoints must use HTTPS in setup.
- Dashboard installation is not part of `rol setup`; see [operations](docs/operations.md#admin-dashboard) and [deployment settings](docs/operations.md#deployment-settings).

## Documentation and development

- [Operations reference](docs/operations.md): scheduling, finding lifecycle, agents, merge checks, dashboard, and self-hosted deployment.
- [Distribution](docs/distribution.md): release channels, Homebrew formula, checksums, and xbrew.
- [AGENTS.md](AGENTS.md): architecture rules, conventions, and the release runbook.
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

```sh
make check
```

The review daemon is Python standard-library only. The optional dashboard dependencies are pinned in `requirements-dashboard.txt`.

## License

MIT. See [LICENSE](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md).
