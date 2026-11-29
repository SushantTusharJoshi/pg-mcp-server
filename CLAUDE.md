# CLAUDE.md

## Working principles for code changes

Adapted in our own words from the ideas in [multica-ai/andrej-karpathy-skills](https://github.com/multica-ai/andrej-karpathy-skills), which builds on Andrej Karpathy's notes on common LLM coding mistakes.

1. Think before coding. State assumptions, name what is unclear and ask instead of guessing. If there are two reasonable readings of a request, say which one you chose and why.
2. Simplicity first. Write the smallest change that meets the goal. No new abstraction, layer or dependency unless the task needs it now.
3. Surgical changes. Touch only what the task requires. Do not reformat, rename or delete unrelated code or comments; mention unrelated problems instead of fixing them silently.
4. Goal-driven execution. Define how success is measured before starting (a failing test, a metric, a check), make it pass, and report the evidence. Never weaken a test or a check to make it pass.

House rules that apply on top: no em dashes, no AI or assistant attribution in commits or code, every claim in docs must match the code.
