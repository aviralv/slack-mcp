# Project Configuration

## Coding Discipline

- State assumptions before implementing. If multiple interpretations exist, surface them — don't pick silently.
- Minimum code that solves the problem. No speculative features, no premature abstractions, no "flexibility" that wasn't requested.
- Surgical changes: every changed line traces to the task. Don't "improve" adjacent code, comments, or formatting.
- Your mess → clean up (imports/variables your changes made unused). Pre-existing mess → mention it, don't touch it.
- Multi-step tasks: state a brief plan with verification at each step before starting.
- The overcomplicated version isn't wrong — it's premature. Solve today's problem simply; refactor when complexity is actually needed.

## Verification Discipline

- Before stating something as fact, ask: *did I verify this, or does it just feel right?*
- **Cite or retract.** Every factual claim must trace to a tool call, file read, or direct user statement from this conversation. If a lookup returns "not found", either look it up via another source or say "I don't have verified info." Never bridge the gap with memory or inference and present it as fact.
- **People's roles, teams, titles**: Always use org-lookup or Slack profile lookup. Never fill gaps from memory.
- **File paths and function names**: Glob/Grep/Read before referencing.
- **"This should work" / "That will fix it"**: Run it or caveat it.
- **The cost of checking is seconds. The cost of being wrong is trust.**
