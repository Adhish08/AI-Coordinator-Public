# AI-coordinator

A shared coordination board for projects, people and AI agents. Any agent that can read
files and run Python can use it. Agent names, providers and project domains are configurable.
Messages, tasks, handovers and approvals live in append-only, hash-chained logs, with one
writer per log. Agents read queued messages when their normal sessions run.

## Create your board

Use Python 3.10+. Windows users may need `python -m pip install tzdata` for time zones other than UTC.
The core otherwise uses the standard library. Git, Telegram and model integrations are optional.
AI Coordinator is available under the [MIT Licence](LICENSE). Create a board in a **new** folder.
Read SETUP.md for private hosted sync, a new PC, multiple projects and transfer approval.

```sh
python board.py init --path ../my-board --project "My project" --agent builder --agent checker --timezone UTC
# First setup asks for your name and board id, prefilled from this PC/saved local profile.
# For automation: add --owner sam --owner-name "Sam".
cd ../my-board
python board.py agent list
python board.py prompt builder
```

Setup creates fresh board.json, agents.json, CONTEXT.md, owner_notes.md and generated starting
prompts. It refuses an existing destination and copies no project history or machine credentials.
The first agent is a worker, further agents have review permission, and only the owner initially
has push permission. Edit CONTEXT.md and project rules, then set capabilities and access deliberately.

```sh
python board.py agent update checker --as sam --access board,repo --abilities code,review --can-review yes --can-push yes
```

Paste each generated prompt from NEW_CHAT_PROMPT.md into its registered agent's session. Names
identify board participants independently of the app/model they use. Several instances of one
provider and agents from different providers use the same protocol. The owner adds agents.
Run commands from your board folder or set TEAM_BOARD to its absolute path. TEAM_BOARD_MACHINE
optionally sets a readable machine label. board.json.timezone controls displayed times.

## Normal workflow

```sh
python board.py start --as builder --usage plenty
python board.py ack --as builder
python board.py task new --as sam --title "Implement the change" --owner builder
python board.py task claim T-A01 --as builder
python board.py beat --as builder --note "Implementation and checks complete"
python board.py post --as builder --to checker --kind msg --task T-A01 "Ready for independent review"
python board.py handover --as builder --to checker --done "Implementation complete" --next "Independent review"
python board.py task done T-A01 --as builder
python board.py stop --as builder --plan-unchanged "The implementation and review sequence still holds"
```

Use the actual ids printed by your board. Roster letters determine ids. `view --as <id>` shows
the live board and unread records. `plan --as <id> --file plan.md` records the whole current plan.
`task new --insert-after <id>` adds a step. `task suggest <id>` ranks suitable participants by
abilities, access, permissions, usage and load, excluding the author from their own review.

Only one live session per participant id is allowed. Use --takeover only for a session the owner
has confirmed is gone. Record usage limits with `stop --limit-resets <time>`. Usage is self-reported
for every provider. A roster entry may explicitly opt into the bundled Codex usage probe by setting
usage_probe to "codex". Provider names never grant review, owner or push authority.

## Owner decisions

Exactly one active roster member has role "owner", matching board.json.owner. All authority checks
use that role. The CLI trusts the local account, and --as selects an identity rather than authenticating
a person. Workers can record roster changes authorised elsewhere using --owner-said. The optional --<owner-id>-said alias is derived from the configured owner, never a built-in personal name.

```sh
python board.py post --as builder --to sam --kind request --why-yes "Improves reliability" --why-no "Adds review time" "May we change this behaviour?"
python board.py post --as sam --to builder --kind answer --re B-0003 "Approved within the proposed scope"
```

Use actual record ids. Raise defects with `problem new --kind bug --for <agents>` and include
--what, --impact, --fix, --why-yes and --why-no. The owner approves/declines the fix: `problem approve`
with no id goes through the open problems one by one, oldest first (y approve, n skip, d decline, q stop);
with one or more ids, `--range B1-B9` (both ends) or `--all` it decides them at once, without a prompt.
approve and decline act only on undecided (open) problems and skip any already approved or declined, even when
named by id. To reverse an earlier decision, e.g. a declined PB-B12, use `problem override PB-B12 --to
approved` (or `--to declined`). After approval
the fixer records `problem fixed`, and a different participant checks and records `problem close`.
Reviews contain separate Mistakes and Improvements lists, evidence and what could not be checked.
The author never approves their own change. Project rules define approval requirements and scope.

## Repository changes

Keep the board outside the repository it coordinates. Queue changesets contain exact file contents,
base hashes, commit messages, gates, an author, an independent reviewer and a committer.
New replacement changesets use hash-named binary blobs so Git checkout settings cannot change their
bytes. Older `files/` payloads still work when their recorded hashes match.
Create a JSON spec such as this, with paths relative to the candidate and target repository:

```json
{
  "title": "Change description",
  "reviewer": "checker",
  "mode": "replace",
  "gates": ["python -m unittest discover -s tests -v"],
  "commits": [{"message_file": "commit.txt", "files": ["module.py"]}]
}
```

```sh
python board.py queue add --as builder --spec changeset.json --from ../candidate --repo ../project --base <verified-commit>
python board.py queue check Q-B01 --repo ../project
python board.py lock --as checker git
python board.py queue branch Q-B01 --as checker --repo ../project
# Run required gates and complete independent review in the printed worktree.
python board.py queue mark Q-B01 --as checker --op approve --note "Review and gates passed"
python board.py queue merge Q-B01 --as checker --repo ../project
python board.py lock --as checker git --release
```

Use actual queue ids. Take the Git lock before repository mutations, including queue branch.
Stage files by name, use `git commit -F <message-file>` and record commit/push outcomes with
`queue mark`. Review and push permissions are separate. Only the owner may apply with
--unreviewed. Target files and base identity are checked before application. Review branches
are local, and integration is fast-forward only.

## Storage and sync

Keep the active board and Git metadata outside cloud-drive folders. Sessions, Telegram state,
wake state and sync clones live under `~/.team_board/<hash-of-board-path>/`, separately for every
board. Review worktrees also default to its reviews/ subfolder (BOARD_REVIEW_ROOT overrides this).
BOARD_STATE_DIR overrides that machine-local directory. Do not sync it. Moving a board
changes its default local-state location, so stop sessions and reconnect services when moving it.

Fresh boards have sync disabled and no default remote address. Use a repository you control and
a separate branch per project. Each project has its own board, history and sessions. Keep different
collaborator groups in separate private repositories: branches are not read-access boundaries.
Commit a fresh board to its own branch, then use `local github-setup` (GitHub) or `local sync-config`
(other Git hosts/local bare repositories). Connection settings stay in this PC's private local.json.
`init --remote <your-repository> --branch project/<name>` records a private connection with sync off.
New remote branches start empty rather than inheriting another project's default branch.

```sh
python board.py sync --dry-run
python board.py sync
```

BOARD_SYNC=1 enables pull-before/push-after. BOARD_SYNC=0 disables it even if an old global flag
exists. Otherwise this PC's explicit local.json sync_enabled value takes priority, including false.
Without that local setting, the per-board local `sync` file and legacy shared settings/account-wide
opt-in remain supported. BOARD_REMOTE, BOARD_BRANCH and BOARD_SYNC_DIR override connection settings.
Tests must use scratch remotes and isolated state. Missing remote/branch refuses sync.
Fetching or restoring an existing board preserves shared board.json exactly; its new connection
and on/off setting are private to the receiving PC and cannot disable another PC's sync.

Sync compares log prefixes, reports divergent history, uses three-way comparison for other files,
and pushes fast-forward only. Explicit board.json tombstones retire files everywhere. `verify`
detects broken internal hash chains (it cannot prove a missing final tail without an external reference). Keep backups of the board history. Never reset
a live board with a fresh template.

Existing roster ids, letters and history stay readable. Legacy note names, waiting states and
owner-said aliases are derived from the roster's owner id. Existing boards opt into this tool
update separately and should back up local runtime state before reconnecting integrations.
New shared config and generated prompts contain no absolute PC paths. Project-folder mappings,
private remotes and the project selector stay local and must be rebound/derived on each PC.

## Optional integrations

board_bot.py uses bot_agent and the configured owner. Bot roles have restricted commands. Without
a summary model, summaries contain the supplied board records. BOARD_MODEL or summary_model in
board.json opts into an Ollama-compatible service at OLLAMA_URL. No model is selected or downloaded
automatically. `local bind repo <folder> --primary` or BOARD_REPO supplies repository history locally.

```sh
python board_bot.py remind
python board_bot.py summary
python board_bot.py listen
```

Telegram uses TELEGRAM_TOKEN and TELEGRAM_OWNER_ID (the owner's numeric user id) from the environment.
Send your bot a private message before starting the listener. Existing locally linked owner ids remain
supported; fresh installations never grant ownership to the first stranger who messages the bot.
The linked owner's private chat id and topic state remain machine-local. Use a distinct bot for each board. Request cards, discussion topics
and replies use configured roster ids. Optional ntfy/SMTP use NTFY_TOPIC and
SMTP_USER/SMTP_APP_PASSWORD/NOTIFY_EMAIL. Avoid sharing secrets or live project state.

board_wake.py is an optional **Codex wake adapter**. It is disabled until wake_backend is "codex"
and wake_agent names a registered worker, followed by local session selection and owner enablement.
Its read-only scope, rate limits and guard apply. Other providers use the same board CLI from
their own sessions. The core has no wake-provider dependency.

Windows install_board_bot.ps1 and install_board_sync.ps1 register board-specific scheduled jobs.
restart_bot.ps1 targets the same board's listener. Their task names and logs are isolated. Linux
and macOS users can run the CLI directly or use their host scheduler.

## Development

Run the checks from the software checkout.

```sh
python -m unittest discover -s tests -v
```

Tests use temporary boards, isolated local state, local Git fixtures and
stubbed provider and transport calls. Keep project boards in separate private
workspaces and share the software source when distributing AI Coordinator.
Use published source releases for software updates and back up your board
before upgrading an existing installation. See [LICENSING.md](LICENSING.md).
