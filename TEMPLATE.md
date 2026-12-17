# Create a reusable board

Run `python board.py init --path <new-folder> --project "<project>" --owner <owner-id>`.
Repeat --agent to choose worker ids. Defaults are worker and reviewer, with helper as bot.

The generated board has fresh configuration and no project history. Edit CONTEXT.md and RULES.md,
set roster access/permissions and use NEW_CHAT_PROMPT.md to start each agent's session.
Agent names are independent of provider. A provider account is not required for the core board.

Every board has separate local state. Optional sync needs your own remote and branch. See
README.md for sessions, approvals, testing and integrations.
