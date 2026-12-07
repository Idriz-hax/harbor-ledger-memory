# Agent instructions for this repository

## Sub-agent protocol (required — speed matters)

This build is sub-agent driven. The orchestrating session must NOT do
everything inline when work can be parallelised or delegated.

1. **Parallelise independent work with the `task` tool.** When two or more
   pieces of work do not depend on each other (e.g. writing tests for module A
   while module B is being implemented, running a gate while drafting the next
   file, exploring two code paths at once), spawn sub-agents via `task`
   (`general` for implementation, `explore` for read-only research) and run
   them concurrently instead of serially.

2. **Delegate gates and verification.** Full-suite runs (pytest, ruff,
   pyright) are slow; hand them to a sub-agent and continue drafting while it
   runs. Only the commit decision stays with the orchestrator.

3. **Delegate context gathering.** Before writing code, use an `explore`
   sub-agent to map the relevant modules and return a short brief, rather than
   reading every file in the main context.

4. **Keep the main context lean.** Sub-agents return summaries, not raw file
   dumps. Do not paste large file contents into the orchestrator turn when a
   sub-agent can act on them directly.

5. **Do not weaken the gates to go faster.** Same TDD discipline, same
   per-phase gate (ruff + pyright + pytest + eval baseline), one commit per
   phase, no push.

If the `task` tool is unavailable in a turn, say so explicitly in the output
rather than silently falling back to doing everything inline.