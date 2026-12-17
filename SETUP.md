# Setup and moving between PCs

AI-coordinator stores work locally. Hosted Git sync makes previously pushed work available when
the old PC is off. Offline handoff works without GitHub, Git or a cloud-drive account.
All commands below run from an authorised copy of the tool or the selected board folder.

## First setup

Use Python 3.10 or newer. UTC needs no extra package; other named time zones may need tzdata.
Run `python board.py init --path ../garden-board --project "Garden"` in a terminal.
Setup asks for a name and stable board user id with defaults from the current PC/local profile.
Names may contain spaces; ids must be 2-21 lowercase letters/digits/-/_. Automation can supply
--owner and --owner-name instead. Nothing is installed or downloaded by init.

Run `python board.py local doctor` inside the new board. It reports Python, optional Git, free
disk space, locally bound projects and their dependency files. Dependency files are identified,
not installed or executed. The core uses the Python standard library.

## Multiple projects with small agent startup context

Create a separate board for each project. Init registers a short project id in the private local
selector and remembers the chosen owner profile. Use --project-id to choose a different short id.

```
python board.py local projects
python board.py local project-run garden agent list
python board.py local project-run garden view
python board.py local project-add garden ../garden-board
```

The selector lists ids/availability; it never combines project logs, plans, tasks or handovers.
project-run executes an explicitly supplied command against one selected board. Keep that project's
current plan concise and complete; link to old evidence instead of embedding earlier plans again.
Historical records remain in logs and are read on demand. Reuse a roster template, not another
project's history. Agent session tokens and machine state remain separate per board.

One owner can use one private GitHub repository with a branch per project. Use separate repositories
when collaborators differ. A branch is not a permission boundary. No new email/account is needed for
each project; private GitHub access still requires an authorised GitHub account.

## Private hosted sync with GitHub

Keep tool distribution separate from private project boards. Do not invite new recipients to a
repository containing unrelated private branches or history. This tool creates no accounts,
repositories, invitations, public releases or paid resources.

Install Git yourself if doctor reports it missing. GitHub CLI is optional. Sign in locally using
Git Credential Manager, or `gh auth login --hostname github.com --web` (choose HTTPS and permit Git
authentication). Never paste a password/token into board files or remote URLs. Credentials remain
in the OS credential store. Metadata probes do not start an interactive login or installer.

Create a private repository in your existing GitHub account (or choose one you control).
For a fresh project, explicitly permit a new empty project branch with:

```
python board.py local github-setup OWNER/BOARD-REPO --branch project/garden --create-branch --enable
python board.py sync
```

The repository must already exist; the tool creates no accounts/repositories. The first sync can
create the approved project branch without copying another project. For an existing project branch:

```
python board.py local github-setup OWNER/BOARD-REPO --branch project/garden
python board.py local github-setup OWNER/BOARD-REPO --branch project/garden --enable
python board.py sync --dry-run
python board.py sync
```

The preview reports Git/CLI availability, the repository size estimate and branch file list when
authenticated GitHub CLI metadata is available (use --full-list for more than 40 files). Git cannot promise an exact pre-transfer byte count.
If metadata is unavailable, the preview says UNKNOWN and requires explicit approval of that fact.
Enabling permits the initial download and subsequent regular board sync. It does not install a
project environment, model or provider. BOARD_SYNC=0 still overrides all opt-ins.

In a terminal, approval defaults to no. Noninteractive callers must obtain the user's permission
and supply the exact --approve fingerprint from the preview. Changing the source, destination,
metadata or operation invalidates that fingerprint. It is an acknowledgement, not authentication.

## Download an existing board on a new PC

Start from an authorised tool copy, install Python/Git and sign in using the same authorised
account. Use `python board.py local github-projects OWNER/BOARD-REPO` to list available project
branches without loading their files or agent contexts. The old PC may be off. Only work already pushed to the host is available.

```
python board.py local github-setup OWNER/BOARD-REPO --branch project/garden --fetch-to ../garden-board
```

Read and approve the preview. Only the selected branch is downloaded; Git LFS objects and submodules
are not automatically downloaded. The working board is copied without Git metadata, its hash-chained
logs are checked, and paths/connections are derived and saved privately on the new PC. Fetched code,
hooks, environment installers and agents are not executed. Existing destinations are refused.
Sync remains off unless --enable was also explicitly selected and approved.
Shared board.json is preserved exactly, including any legacy connection fields. The new PC's
private connection and explicit sync setting override those fields locally without publishing
changes to them. Offline restore likewise preserves shared configuration and starts with a private
sync-off setting, even if this account has an older global sync opt-in.

In the downloaded board, review the files and run `python board.py start-here`, then
`python board.py prompt --write`, `python board.py local doctor`, and read START_HERE/RULES/latest
handover before starting a registered agent. Register the board with local project-add as needed.
A recent live agent session still blocks a second writer; do not take it over without owner consent.

## Bind project files privately on each PC

```
python board.py local bind repo ../project-code --primary
python board.py local locate repo
```

These mappings are stored under this PC's ~/.team_board directory, not shared board.json or prompts.
locate prints a current local path only when explicitly requested. Never copy that path into shared
instructions; use logical workspace names. Old path hints in legacy shared config are ignored for
generated prompts. Clear/change an old BOARD_STATE_DIR override before opening another board: the
tool refuses to reuse machine state belonging to a different board.

## Offline or existing-cloud-folder handoff

Use USB, a network folder, an existing OneDrive/other cloud folder, or optionally a Syncthing folder
to carry a completed archive. Cloud-only files must be explicitly downloaded through their
provider before this tool inspects them; preview never silently hydrates an identifiable placeholder. This is a private backup, not a public tool release. Syncthing itself
requires paired devices online together; hosted Git or a previously uploaded archive avoids that.

```
python board.py local plan --include repo
python board.py local export ../handoff.zip --include repo
python board.py local inspect ../handoff.zip
python board.py local restore ../handoff.zip --path ../restored-work
```

Stop active sessions and release locks first. Preview shows counts, relative filenames (first 40), sizes and totals; use --full-list on plan/inspect to see all files;
export/restore require explicit approval. No existing board is overwritten. The archive includes
board history and only explicitly selected project workspaces. Source changes during export abort it.
Restore verifies checksums and log chains, creates a new board/ and projects/ layout, derives private
workspace mappings on this PC, and leaves sync off. It executes no archive code.

Git metadata/history for project workspaces, virtual environments, caches, symbolic links, known
credential files and machine-local runtime state are excluded. Keep project Git history on its host
or back it up separately. Arbitrary selected project files may still contain private information;
review the file list. Archives are not encrypted; use a protected storage location/channel.
Existing historical notes may contain old paths; their hash-chained records are preserved unchanged.

## Explicit file downloads

`local download HTTPS-URL --bytes EXACT-SIZE --sha256 TRUSTED-HASH --path NEW-FILE` previews the source,
size, free disk and approval fingerprint. It starts no file download until approved, rejects unsafe
redirects, checks byte count/checksum and never overwrites or runs the result. Obtain size/hash from
a trusted publisher. Checksums establish integrity, not the sender's identity. There is no automatic
model, interpreter or environment download. Non-GitHub Git remotes can use local sync-config with
the same explicit opt-in; Git transfer sizes remain estimates/unknowns rather than hard byte caps.

## Using and distributing the tool

See [LICENSE](LICENSE) for the MIT terms. Keep the licence with copies of
the tool. Choose access to each board separately from distributing the
software, and keep each board's content in its project workspace.
