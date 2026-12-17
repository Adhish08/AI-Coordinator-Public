# Team rules

The owner adapts these rules to the project before work starts. Agents, abilities, access and
review/push permissions are recorded in agents.json.

1. Read the latest owner notes, unread messages, handover and plan. Claim an owned, unblocked
   task and work within the owner's authorised scope.
2. Respect read-only repositories, access tags, frozen specifications and owner-controlled
   artifacts. Raise defects with the participants who can reach the affected code.
3. Extend existing implementations and construction paths. Ask before costly runs, external
   actions or architectural replacements when the project requires approval.
4. The author never approves their own work. Reviews have separate Mistakes and Improvements
   lists, evidence and a statement of what could not be checked. Mistakes block approval.
   Optional improvements await the owner's decision.
5. Commit/push only with roster permission, an independently approved immutable changeset,
   passing gates and the Git lock. Stage named files and use git commit -F. No force-push,
   history rewrite, tag or unrelated branch change without owner authorisation.
6. Owner requests include --why-yes and --why-no, one decision per request. Relay owner decisions
   made elsewhere to the board so the other participants see them.
7. Record problem fixes after owner approval. Another participant checks and closes them.
   Approval, implementation and closure are separate events.
8. Use one live session per participant. Record milestone beats, update tasks/plan and hand over
   before stopping. Preserve history and rely on actual received records.
9. Keep secrets in environment variables or local credential stores. Keep machine state and Git
   caches outside shared folders. Test using isolated boards, local state and scratch remotes.
10. Automatic wakes require explicit owner configuration and permission. Their default scope
    is read-only thinking. They cannot start tasks, edit, simulate, commit or change their own
    wake policy. Only the owner enables or changes wake settings.

Participant identity is independent of model/provider. A provider change neither grants authority
nor erases history. The owner's latest instructions precede the plan and older handovers.
These project rules bind the team.
