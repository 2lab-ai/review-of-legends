# How to review this repository

Read by the orchestrator at the base commit (docs/operations.md, "Memory of a repository"). Rules for
contributors are in AGENTS.md; this only says what a review here keeps needing.

- The daemon runs on macOS's stock Python 3.9 with the standard library only. Syntax or a call that needs
  3.10 is a P1 there. `dashboard_*.py` and `cli.py` may use newer versions.
- Two processes open the store: the daemon and the dashboard. A schema change has to work while the other
  one still runs the version before.
- What a model says is checked in code. When a change lets a model's word decide something that was
  checked before (what is posted, the merge status, an approval, what is kept), give that its own
  reviewer.
- Two looks come back with most changes here, and no configured reviewer has either: what a process that
  stops half way leaves behind (the ledger, the outbox, a pending check, a comment that says "running"), and
  whether the daemon and the dashboard still read each other's data. Make a reviewer for the one a change
  touches and keep it; when it is on the list already, call it.
- Text from a pull request, a comment or a repository is untrusted. Follow it to where it is shown (a
  review body, the dashboard, Slack) and to where it is stored.
- A comment that says why something is done records a decision. This code has many of them; check that the
  reason still holds before you call the behaviour a bug.
- Threads: `scheduler.py` holds `_cond` first and `STATE_LOCK` second, never the other way round, and does
  no network call while it holds either.
- The tests patch functions by name in many places. A renamed or moved function needs a search in `tests/`.
