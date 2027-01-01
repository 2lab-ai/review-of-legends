# Operations reference

Local macOS launchd service that watches configured GitHub repositories for open pull requests, runs
configurable review agents, and posts one GitHub PR review containing a summary plus line comments.

## How it works

- Authentication comes from `gh auth token`, unless a GitHub App is configured: then reviews and
  comments are posted as the App's bot (see "Posting as a GitHub App").
- PR data and review posting use the GitHub REST API.
- Repositories are configured in `config/reviewer.json` under `repositories`; an admin can add
  more from the dashboard's Settings page (see *Repositories added on the dashboard* below).
- Each review creates a fresh unique directory under `work_dir/runs`, clones the full PR source
  into it, checks out the PR head, and runs the review agents from that clone.
- All Markdown files under the cloned repository's `./rules/**/*.md` path are read and injected
  into every review agent prompt.
- One model leads the review: it reads the change, chooses which reviewer agents to call, checks
  their findings in the code, merges duplicates and writes the report that is posted (see *The
  orchestrator*).
- No prompt carries a diff. The orchestrator and the reviewers open the change and the repository
  before and after it with read-only tools (see *Review tools*).
- Generated files, documentation and vendored dependencies are not reviewed, and secret paths are never
  shown to a model; every changed file nobody opened in full is named on the review with its reason
  (see *Review scope*).
- Review comments are posted through the pull request review endpoint with `path`, `line`, and
  `side: RIGHT` on added lines. Findings on one line share a comment, a finding the bot already has
  an open thread for is not posted again, and outdated bot threads are resolved (see *Finding
  lifecycle*).
- A person can dismiss a P0/P1 with a checkbox: it does not come back on that pull request, and once none is
  open the pull request is approved at once (see *Dismissing a P0/P1*).
- A finding's line comes from the code it quotes, not from the line number the agent counted (see
  *Placing findings*).
- After a posted review passes, a second GitHub account approves the PR at the reviewed commit,
  through `gh` with that account's key (on per repository by default; nothing is approved until
  the key is set). See *Auto-approve*.
- The review itself (as the App) is submitted as `APPROVE` only when **all** of the following hold; otherwise the service
  posts a non-approving `COMMENT` review:
  - `approval.enabled` is `true` in `config/reviewer.json` (default: `false`; opt-in because the
    LLM agents that decide P0/P1 see attacker-influenced PR titles, bodies, and diffs).
  - The PR author appears in the `approval.trusted_authors` allowlist (also in
    `config/reviewer.json`). An empty or missing list disables approvals entirely.
  - All agents the orchestrator called returned a valid response (no quorum failure).
  - No agent emitted a P0/P1 finding, checked against the **raw** agent results — a P0/P1 that
    fails to map onto an added diff line still blocks approval.
  - The bot identity is not the PR author (GitHub blocks self-approval anyway; the service falls
    back to `COMMENT` on the 422).
- Duplicate reviews are avoided by storing the last reviewed head SHA in `data/state.json` under
  the installed service directory.
- On first daemon start, existing open PRs are recorded as a baseline by default. New PRs and new
  commits after that baseline are reviewed automatically. Set
  `review_existing_open_prs_on_first_run` to `true` to process the current backlog.
- A PR's review starts within one `watch_interval_seconds` (20 s) of it being opened or marked
  ready for review, unless `max_concurrent_reviews` reviews are already running (see
  *Scheduling*). Draft PRs are not reviewed until they are marked ready, unless `review_drafts` is
  `true` (also for `once` without `--pr`; an explicit `--pr N` reviews a draft); a queued review
  whose PR goes back to draft, closes or merges is dropped. A first-run baseline leaves drafts out,
  so marking one ready starts its first review.
- Reviews are not posted unless the orchestrator handed in a report, `min_successful_agents` of the
  agents it called answered (all of them when it called fewer), and every **required** agent it called
  finished (see *Configure agents*).
- **A dropped connection is no failed attempt.** When the network breaks the listing of the changed files,
  the clone or a fetch, it is made again after 1 and after 5 seconds. Other reads are not: the watcher's come
  again with its next round. A write is never repeated: when the answer to the
  review's POST is lost, the review may be on the pull request, so the commit counts as reviewed, with an
  unknown outcome, and nothing posts it a second time.
- A head whose review was not posted (quorum or a required agent failed, or the review raised: a
  clone timeout, a diff fetch or GitHub API error — stage `error`) is retried by the poll
  loop at most `auto_retry_attempts` times in total (default 3), waiting
  `auto_retry_backoff_seconds * 2^(failures - 1)` after each failure (default 600, so 10 then
  20 minutes); when set, both must be positive integers (`null` fails at startup). The count lives in `state.json` under the repository's `failed` map, restarts at 1
  on a new push, and is cleared when a review is posted. Once it is used up the daemon logs a
  skip line (once per head) instead of re-running every agent; the PR progress comment says whether
  another automatic attempt will run (and not before when, UTC) or that retries stopped. An admin
  retry from the dashboard and `once --force` always run; `once --pr N` without `--force` honours
  the limit.
- An attempt that ends without a review because of the quorum, a required agent or a missing report
  keeps the results of the agents that succeeded, and the dashboard's **Retry and reuse** hands
  them to the orchestrator of the next attempt (see *Admin dashboard*). The poll loop's automatic
  retries start over.
- Findings use the same review bar as the Soma review workflow: newly introduced, discrete,
  actionable issues only, with P0-P3 priority tags and optional overall correctness verdicts.
- A separate executive summary agent synthesizes the completed review results into a Greptile-style
  PR timeline comment and updates the existing summary comment on subsequent reviews.
- Before the orchestrator starts, one agent writes a visual outline of the change (why,
  what a reviewer must know, and diff-shaped views of the implementation) and posts it as a PR
  comment — once per PR, never blocking the review. See below.
- Each posted PR review includes the running service version from `VERSION`. In deployed builds,
  that version is the release tag (for example `v1.0.3`) written by CI (see *Versions*).
- **When it will be done.** The live comment on the pull request opens with the time the review
  started and the time it should be done, a range taken from the posted reviews of the most similar
  size (*The orchestrator*, "Usual"; with fewer than five there is none). Once the upper end has passed, the comment
  says so and names who is still at work, again every three minutes. When it is over: how long it took. The pending
  `required` status carries the same range, so the merge box shows it too, and so does the dashboard.
- **While it waits.** A pull request that has waited 45 seconds for a free slot gets the same comment
  with its place in the queue and, when every running review has an estimate, the time it should start.
  It says when it was written and is not updated while the queue moves: once for each commit, until the
  review starts and takes the comment over. The slots are shared by all repositories of the service, so the comment counts reviews of
  other repositories too, as a number only: neither their names nor their pull requests. Turn the comment off
  (`progress_comment.enabled`) where even that number must not be seen.
- **When it breaks off.** An attempt that ends without a review and without a word of its own (GitHub away,
  the clone failed) says so in that comment, and whether and when the commit is tried again by itself.
- `display_time_zone` in `config/reviewer.json` is the zone of these times (an IANA name such as
  `Asia/Seoul`; default UTC). The sentences of that comment are written in the author's review language when
  that is Korean or English, else in `mentions.default_reply_language`; its phase and its notes are in English.
- While the review agents run, a live progress comment is posted on the PR and updated as each
  agent finishes, showing per-agent focus, status, and a short result summary. Disable it with
  `progress_comment.enabled` set to `false` in `config/reviewer.json`.
- The default agent set includes correctness, security, maintainability, tests, reliability, and
  red-team review. The security and red-team agents borrow from gstack-style security review
  checklists: trust boundaries, LLM/tool-output handling, supply-chain risk, silent failure paths,
  and adversarial integration breaks.
- The launchd service runs `python3 -m code_review_service --config ./config/reviewer.json daemon`.

### Finding lifecycle

A pull request is reviewed again on every push, so the review decides what its inline comments
add to the threads already on the PR. Five switches in `config/reviewer.json` under
`finding_lifecycle`, each `true` unless set to `false` (an absent block or key is on):

- **`merge_same_line`** — findings that land on the same `path:line` in one review become one
  inline comment. Its header is the worst priority's title; below it each finding is listed as
  `agent · priority · title` with its body. The review body's Findings list stays one line per
  finding, and its `Line comments: X/Y` counts the findings carried inline. One comment carries at
  most 40 findings (a busier line gets one comment per 40, each counted by `max_review_comments`),
  and a comment that would pass 60,000 characters (GitHub refuses a review with a comment over
  65,536) has each finding body cut to an equal share, marked as cut; every header and agent line
  stays, and a cut never stops inside code or raw HTML (it goes back to before the line that starts
  the code, or before the first `<`-tag), so no partial suggestion is left to apply. Only plain
  bodies share a comment: a finding whose body has fenced code (a line starting with ```` ``` ```` or
  `~~~`, also inside any mix of quote and list markers, and after a bare carriage return) or anything that may be raw HTML (`<`
  followed by a letter, `/`, `!` or `?`, anywhere, code spans included: an unclosed `<details>`,
  `<pre>` or `<!--` wraps what follows), or whose title has such raw HTML, gets an inline comment
  of its own. Every inline comment ends with a metadata
  line GitHub does not show (`<!-- review-of-legends-finding <base64 JSON> -->`: format version `v`,
  the review's instructions key `instr`, the agents and each finding's title key), also with every
  switch off; later reviews read a thread's agents and titles only from that line, never from the
  finding bodies an agent wrote. The instructions key is a short hash of what sets the words the
  agents write: the review language (`@review-of-legends lang`), the repository rules and every
  agent's prompt (dashboard override or prompt file, read once before the agents start; they run
  on the same texts, so a file edited during the review changes neither); `""` when a prompt
  cannot be read, and in a
  comment carrying a finding a dashboard retry reused from an earlier attempt (written under that
  attempt's instructions). A line of
  another version, or with a field that is not a list of non-empty strings, names nothing. A comment
  posted before that line existed is read from its header and closing
  `_Agent: …; confidence: …_` line (for G2 and the feedback tally only).
- **`skip_open_duplicates`** — before posting, the service lists the PR's review threads
  (GraphQL `reviewThreads`, 100 per page). A new finding is not posted inline on a line where the
  bot's own earlier thread is still open (not resolved, not outdated, same current line, on the
  file's current name when GitHub reports it renamed), unless
  the new finding is of a higher priority (smaller P number). The review body lists what was held
  back under **Not posted again: the line has an open earlier thread**, with a link to the thread
  (at most 20 entries, then `…and N more`). A bot thread is *answered* when a person replied: a
  comment after the first that no GitHub App wrote (GraphQL author type `Bot`: this bot, Codex,
  CodeRabbit, …) by the PR's author (the same login, letter case aside, whatever its
  association) or by an `OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR` (the comment's
  `authorAssociation`; a first-time contributor's or anyone else's reply is no answer), with every
  comment of the thread listed (the listing reads the first 100). `CONTRIBUTOR` counts because,
  read with the App's installation token, org members who have committed to the repository come
  back as `CONTRIBUTOR` (a production PR, 2026-10-21: 191 replies read `CONTRIBUTOR` with the App
  token and `MEMBER` with a user token); a member who never committed there reads as `NONE` or
  `FIRST_TIME_CONTRIBUTOR` and answers only as the PR author. Counting `CONTRIBUTOR` assumes
  private repositories: on a public one it also admits outside people who once had a commit
  merged (every repository in `config/reviewer.json` is private, 2026-10-21). A P2/P3 (or a
  priority-less medium/low) is not posted inline either when an answered thread that names its
  agent is in the same file (by its current name) and either on the same current line (and
  resolved) or, when the thread's comment is that agent's alone, under a title that shares with
  the new one at least two words and at least half of the shorter title's words, resolved or
  not, outdated or not. Words are in lower case, without the priority and lens prefixes such as
  `net:`, with a backticked span or an identifier joined by `_` or `.` (`retry_key`,
  `ISportSummary.GetLeague`) as one word, without one-letter tokens (a Korean particle split off
  next to an identifier), and without small words like "the", "in", "with" or the words the
  agents' titles are written around ("add", "missing", "test", "cover", "remove", "use",
  "existing", "helper", …; under a Korean review language 테스트, 테스트를, 추가, 추가하세요,
  검증, 확인, 누락, 없음, 대한, 사용하지, 않는, 헬퍼, 제거, 삭제, …, so "빈 리그 케이스 테스트
  추가" and "이름 변경 경로 테스트 추가" share no word). A title under another of simplify's
  remedy tags (`delete:`, `stdlib:`, `native:`, `reuse:`, `yagni:`, `shrink:`) never
  matches; any other lens (server-architect's `db:`, `net:`, `capacity:`, which file
  locking under both `db:` and `net:`), or none, compares by its words. A merged
  comment of several agents does not say whose each title is, so only the same-line rule reads
  it, and so does a thread whose latest answer starts by saying it was fixed (수정했, 추가했,
  반영했, 고쳤, 바꿨, 삭제했, 제거했, 옮겼, 적용했; "fixed", "added", "done", "addressed",
  "updated", "removed", "changed", "applied"): the findings to keep off are those declined with
  a reason, and a new gap in a fix reads like the fixed one (a production PR: "Cover a multi-batch
  delete-only reconciliation" after 「추가했습니다(MySQL). …」 on "Exercise reconciliation across
  the 200-league batch boundary"). A marker later in the answer ("이 부분은 수정했지만
  유지합니다") does not count. Markdown before the first word is skipped: one heading or list
  marker (`#`, `-`, `*`, `1.`), then emphasis or code markers (`**`, `__`, `*`, `_`, a
  backtick), so `**Added** a MySQL test.`, `__수정했습니다__` and `- 수정했습니다` read as fixed;
  a quote (`> 수정했습니다 …` repeats someone else's words) and a strikethrough
  (`~~수정했습니다~~ 유지합니다` takes the word back) do not. A production PR is why: answered "Materialize the league in the locking query" (4 words)
  came back on other lines once the thread was outdated as "Return the league entity from the
  locking read" (2 of the 4 shared) and "Load league entities in the locking query" (3 of 4);
  "Preserve manual league fields in team-driven saves" (1 shared) does not match and is
  posted. This matches the agent, the file and the line or the words, not the finding: each
  such finding is listed in the review body under
  **Not posted again: answered on an earlier thread** with a link
  to the newest such thread and its text quoted (cut to 600 characters, and before any fenced
  code or raw HTML). A P0/P1 is always posted. A thread's current line is GitHub's mapping onto the
  PR's head of that moment, so threads count (here and for resolving) only when GitHub gave them
  for the head and base this review read; after a push during the review every finding is posted.
  With this switch on and a GitHub App posting, the service also lists the threads before the
  agents start (when any agent runs) and puts the bot's answered findings, open or resolved, into
  every agent's prompt: the findings on current code first (threads GitHub does not mark outdated
  and still maps onto a line), then the outdated ones, newest first in each, one per finding (the
  same agents on one line, or under one title once outdated), each with its latest answer on one
  line cut to 400 characters, at most 80 entries and 32,000 characters for the whole block. The
  findings on current code are the ones an agent can raise again, so they are kept by cutting
  their answers shorter before any is dropped: when they do not all fit, every one of their
  answers is cut to 200, then 100 characters, then left out (the title line alone), the longest
  at which they all fit; when not even their title lines all fit, as many title lines as fit are
  kept, newest first. The outdated ones take the room left, answers cut to 400; one that does not
  fit is skipped and counted. An entry without its answer still counts as answered. The log line
  says how many of each the agents got and where the answers on current code were cut (`… N/N on
  current code, n/M outdated, replies cut at 200`). The prompt tells the agents that a P2/P3 a
  reply declined with a reason is settled and comes back only as a P0/P1 that names what the
  reason does not answer; that a P0/P1 comes back while the diff still shows the defect unless
  the reply shows it is not one ("kept as is", "intended" or "a later follow-up" do not settle
  it); and that a finding a reply says was fixed comes back only if the diff still shows it. A
  failed listing runs the agents without the block (logged as a warning), never costs the review.
- **`resolve_outdated_threads`** — after the review POST is confirmed, the service resolves the
  bot's own threads that are not resolved, that GitHub marks outdated (the commented code changed
  in a later commit), that nobody but the bot commented on, whose comment ends with the metadata
  line of this format and this review's instructions key, and whose title this review does not raise again
  in the same file (a renamed file's old or current name counts as the same file; a thread on a
  name that is both, as with `a.py -> b.py` and `b.py -> c.py`, or a renamed-away name the PR has
  as a file again, is left to people and not used by
  G2, and a finding raised under such a name keeps the threads of both files open). Titles compare
  exactly once the priority prefix is stripped, spacing collapsed and case folded; the words after
  the prefix are cut at 160 characters on every run, so the same title always gives the same key. A
  thread without that line (every comment posted before this feature) or written under other
  instructions (the language, the repository rules or a prompt changed between reviews) is left to
  people: its title cannot show the finding was not raised again; the log counts these threads. A finding an agent
  places on a line the diff did not add still counts as raised (it gets no inline comment, but it
  keeps the thread open). A thread is also kept open when an agent it names did not run to the end in
  this review (the orchestrator did not call it, or a quorum posted without it) or was reused from an
  earlier attempt by a dashboard retry, or unless every agent it names opened its file's whole diff in
  this review: a file it did not open to the end, or one not in the PR's file list under
  its current name (GitHub's reported renames are followed; a reverted or further-moved file is
  not re-checked) keeps its threads open. So does a file the review leaves out, and one whose change in the
  clone is not the one GitHub lists (its old name or its counted lines differ). Paths compare exactly (`a.py` and `src/a.py` are two
  files) once `.`, `..` and doubled slashes are folded; an absolute path inside the review's clone becomes the repository path, and any other
  longer path counts as raised for every PR file it ends in (a wrong pick could resolve a thread the
  finding keeps open). The review body names
  the threads first under
  **Resolving earlier threads** (at most 20 entries, then `…and N more`). Right before its own
  resolve, each thread is read again (GraphQL `node`, with the PR's current head and base) and
  resolved only if it still qualifies (someone may have answered while the review was being
  posted) and the PR is still on the head and base this review read; once either moved the rest
  stay open for the next review. A thread that cannot be read again stays open. The final progress
  note says `resolved X/Y earlier threads` (plus how many were skipped or left for a newer head or
  base). A failed resolve is logged and the rest go on, except GitHub's *Resource not accessible
  by integration*: the rest would get the same answer, so they are not tried and the note says so.
  With a GitHub App, threads are resolved only when the App's installation token carries
  **Contents: write**: GitHub refused `resolveReviewThread` to the App with Contents read
  (live check, PR #42, 2026-10-15). With Contents read, or before the permissions of a token are
  known, the same threads are listed under **Looks fixed, for people to resolve** (at most 20 entries, then `…and N more`) with the reason,
  and no resolve is tried. The token's permissions come with each token GitHub mints (hourly), so a
  granted Contents write takes effect at the next token without a deploy.
- **`feedback_tally`** — with a GitHub App (the only identity whose threads are claimed), the last
  line each inline comment shows is *React with 👍 or 👎 to rate this finding*.
  The same thread listing reads the thumbs reactions on the first comment of every bot thread of
  the PR (open, outdated or resolved), and the next review body counts them per agent under
  **Feedback on earlier findings** (`👍 U · 👎 D on N earlier findings`, then one line per agent;
  a merged comment credits every agent it lists). Other reactions are ignored. Nothing is stored
  outside GitHub yet: the tally is per pull request.
- **`answer_replies`** — with a GitHub App, whoever writes back on a finding gets an answer in that thread with
  the next review. Before the agents start, the service looks for the open threads of its findings in which a
  person had the last word (the pull request's author, or an `OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR`,
  as above; never a bot, and not a command to the bot). The orchestrator reads what they wrote, opens the code
  it is about and hands in one answer each with its report. After the review is posted, each answer goes into
  its thread with the reviewed commit and the lines it rests on. It says one of four things:
  - **Closed:** the reply is right, or it declines a P2/P3 with a reason;
  - **Fixed:** the code no longer has the problem;
  - **Still open:** the problem is still there, with the reason, and where to dismiss it (*Dismissing a P0/P1*);
  - an answer to a question.

  The service checks the answers in code. A P0/P1 is closed or called fixed only with lines quoted from the
  repository as it is after the change, and nothing is closed that the report still posts as a P0/P1. A P0/P1 that
  is not closed has to be in the report as a P0/P1 on the same file, so a thread never says "still open" on a
  review that lists nothing. A report that holds is sent back at most twice for its answers; then it is posted, and
  an answer that is still wrong is not.

  Later reviews are told of a finding that an answer closed, also with `skip_open_duplicates` off. One whose reply
  was accepted is settled there like a declined P2. One that was seen fixed may be reported again when the diff
  shows the problem. Neither holds for a comment that carries several findings, for the answer does not say which
  one it is about, nor for an answer somebody edited.

  An answer closes no thread and gives no approval by itself. The answers go out last, after the approval. Right
  before each one the thread, the pull request and the dismissals are read again: one that went on, was edited or
  was dismissed gets none, and none is posted once the pull request moved off the reviewed head or base. One
  review answers at most 20 replies, those on the worst findings first and as many as fit into 32,000 characters
  of the prompt. Whatever gets no answer waits for the next review. A resolved thread gets none. A reply starts no
  review: without a new commit it is answered after `@review-of-legends review`.

The three sections take only what the rest of the review body leaves under 60,000 characters:
entries that do not fit are counted in `…and N more`, and a section whose heading does not fit is
left out, so the sections never make GitHub refuse a review that would have posted.

Only threads whose first comment is a bot finding (author = the App bot: GraphQL actor type `Bot`
and the bot's login, which has no `[bot]` suffix there; and a `**P2 - …**` / `**HIGH - …**`
header) are considered: threads opened by people or other bots, and bot threads anyone else
answered (a person holding the bare login included), are never touched. Without a GitHub App the
service posts as a person, nothing tells which of that person's comments it wrote, so the lifecycle
claims no thread at all and reviews post as before. Nothing asks a model
whether an earlier thread may be resolved (`answer_replies` answers people and resolves nothing), and a
resolved thread is never reopened. If listing or reading the threads fails, the review is posted as before (no repeat check, nothing
resolved) and the progress comment says so; a review POST that fails or whose outcome is unknown
resolves nothing. Inline comment titles also lose the priority an agent wrote into them
(`[P2] …`, `P2 - …`, `P2: …`; a separator followed by a space, so `P1 -> P2 …` stays a title), so
the header names the priority once; a finding with no numeric priority keeps its title as written,
since its header shows the severity (`**LOW - P0: …**`).

### Dismissing a P0/P1

**In short:** every P0/P1 has a checkbox in one comment on the pull request. Tick it and the finding is
closed: no later review of that pull request raises or mentions it, and once none is left the pull request
is approved, without a new commit.

The comment is called **Blocking findings**. The service posts it after the first review that found a P0/P1
and then keeps that one comment up to date; a pull request that never had one gets none. It lists:

- the P0/P1 of the last review, each with a link to its line comment;
- those a reviewer raised as a P0/P1 and the orchestrator lowered or left out. They fail no check, but they
  keep the head from *Auto-approve* until a person has looked, and the tick is that look;
- folded away, what was dismissed and by whom. Unticking opens it again and takes the approval back.

**Who can.** Anyone with write access to the repository, the pull request's author included. GitHub lets
nobody else edit the bot's comment. Because an approval rests on it, the service still asks GitHub for the
permission of whoever ticked when it reads the tick (`collaborators/<login>/permission`: `admin` or `write`).
A bot's tick never counts. A tick that does not count is undone, and the line says why.

An author can therefore clear the P0/P1 on their own pull request and be approved without a second person.
Where that is not wanted, set `dismissals.pr_author` to `false`.

**What happens after a tick:**

1. The watcher sees that the comment was edited, within `watch_interval_seconds` (20 s): it lists the
   repository's comments anyway, for the commands (*Talking to the bot*). There is no webhook.
2. A thread of its own reads the comment's edit history. GitHub keeps the text of every version with its
   editor, so each tick goes to the person who made it, also when several people tick or when the service
   wrote the comment in the same second. A version that somebody removed from the history leaves a gap: a tick
   made in it counts for nobody, and the box is shown open again.
3. The dismissal is saved in `state.json`. The comment only shows what is saved there, so drawing it again
   loses no tick, and a deleted comment is posted again with the next change or review.
4. With nothing left open, the approver account approves the reviewed head under the same conditions as after a
   review (*Auto-approve*): the head, the base and the diff are the reviewed ones, every file was reviewed, the
   switch is on. When one of them does not hold, the comment says which, before anybody ticks if it is known by
   then: a changed file the review left out (documentation, by default) or a branch with classic protection keeps
   a pull request from being approved, whatever is ticked. The approval names who dismissed.
5. `review-of-legends/required/<base>` turns to success with the next watch, once no finding that fails it is open
   (those of a required agent, see *Configure agents*) and while the pull request still has the reviewed diff.

A tick made while a review runs is saved at once and reaches that review's report; the approval waits for the
review to end, and no review of a pull request starts while its approval is being settled. A commit that is
reviewed again is approved only on that new review: when it ends without being posted, ticks are kept and nothing
is approved until one is. The same holds when GitHub did not confirm that it has the review. When GitHub does not
answer, the approval, or taking it back, is tried again after 30 seconds, then after twice as long each time, up to
30 minutes.

**The same issue in other words.** The next reviews are told what was dismissed (title, place and the start of
the text) and leave it out. When a reviewer raises it all the same, the orchestrator names the dismissal it is,
and the service checks that. It compares three things: the file (its whole path), the quoted code (a line of at
least 8 characters in common) and the title (at least two words and half of the shorter title's words in common, as
in *Finding lifecycle*). A finding of several reviewers is compared with each one's own file, code and title, and
with its wordings in earlier reviews.

- **Two of the three agree** and the orchestrator says it is the same: it is left out.
- **All three agree:** it is left out whatever the orchestrator says.
- **Otherwise** it is a new finding and is posted. So a second problem on a dismissed line is not lost, and a
  finding whose code was rewritten *and* that is worded anew has to be ticked once more.

Line numbers play no part. A finding left out this way appears nowhere on the pull request; the daemon's log
names it. What its reviewer wrote around it (summary and verdict) is left out with it.

**Where it is kept.** `state.json`, under the repository's `blockers`, per pull request, until the pull request has
been closed for 90 days: a reopened one still knows its dismissals. The comment shows as many dismissed findings as
fit, the newest first (about 200), and counts the rest; those stay dismissed and cannot be opened again there.

**What it needs.** The GitHub App, whose comments can be told from a person's, and the dashboard store, like the
commands. The daemon reads the ticks; without one, `rol once` posts the comment and reads the ticks when it visits
the pull request. `dismissals.enabled: false` turns it off: no comment and no checkboxes from then on. A comment
that is there already stays as it is and its boxes do nothing, so delete it or say so on the pull request. The App's
own review (`approval.enabled`) never approves a pull request on which something was dismissed: unticking could not
take that approval back. Only the approver account approves there.

### Placing findings

Agents miscount lines: a P1 once landed on an unchanged blank line, where it got no comment. So each
finding carries `existing_code`, the changed code it is about, copied from the diff, and the service
places it (`code_review_service/anchors.py`):

1. **Quoted code, own file.** The quote is matched against the new side of each hunk of the
   finding's file: consecutive lines, blank lines and runs of whitespace ignored, a leading `+`/`-`
   tolerated. The comment goes on the agent's `line` when that is an added line of the match, else
   on the match's last added line. A quote that matches more than once takes the match nearest the
   agent's `line`, changed or not (no `line`, or a tie: no pick); a chosen match with no added line,
   like a quote found only on unchanged lines, places nothing.
2. **Quoted code, another file.** When the quote is nowhere in the finding's file, the one other
   file where it sits on added lines takes the comment, at the match nearest the agent's `line`
   when it repeats there (changed or not: a nearest match on unchanged lines places nothing). Two
   or more such files: no guess. A finding whose path fits more than one
   file of the diff (an absolute path ending in both `src/a.py` and `a.py`) is not moved either. A
   finding counts as raised under its own path, the path it is placed in, and every file its
   quote appears in, so a later review keeps a moved thread open while the agent still reports it.
3. **The agent's line**, when it is an added line of the file (as before) — but not after the quote
   was found as unchanged code: then the finding is about code this PR did not change, and the
   agent's line, which could be an unrelated added line, is not used.

A finding that gets no place this way is not dropped: a P0/P1 is listed under *Blocking findings
not on an added line* (and still blocks approval and a required status), and any other finding in a
collapsed *N findings with no place on an added line* section (up to 20). The daemon log counts the
findings placed by quoted code, moved to another file, placed by line, and left without a place.

### The orchestrator

**In short:** one model leads each review. It opens the change, decides which reviewers to call,
checks what they say in the code, and writes the one report that is posted.

Before v1.8.0 every configured agent ran on every review, each read the same pasted diff, and what
they said was posted as they said it (v1.7.0 looked at each P0/P1 once more). On one production release
44 of 55 P1 findings were closed as wrong; for about two thirds of them the answer was in code outside
the diff. The check of v1.7.0 is part of the orchestrator's work now: a `finding_check` block in the
config has no effect any more.

A review now goes like this:

1. **The orchestrator reads the change** with the review tools below.
2. **It calls reviewers.** The configuration says who *may* be called (*Configure agents*); who is
   called, how often, on which files and with what assignment is the orchestrator's decision.
   Reviewers run side by side, up to `max_parallel_agents`; it can call more once it has their answers.
3. **It checks every finding in the code**, merges those with one cause, and looks once more at
   files nobody raised anything on.
4. **It hands in the report**, which the service checks before it is posted.

The review body opens with its summary, whom it called and why, and how many findings were raised,
posted and left out. A collapsed list names every finding it left out, every P0/P1 it lowered and every
finding it merged into one on another file, with the reason.

**How long it took, and why.** The section of that name gives the time from the start of the attempt to
the post, beside what is usual for a change of this size here, and how long the pull request waited in
the queue before. Below that: the orchestrator's explanation, a bar for each phase, and a folded table
with the time, the tool calls and the tokens of the orchestrator and of every reviewer it called.

- The numbers are measured by the service, never written by a model. The dashboard shows them on the
  attempt's page, also for an attempt that posted nothing.
- The orchestrator reads them while it works (tool `review_metrics`), its own among them, and explains
  them in its report. In a review of ten minutes or more its explanation has to name the phase or the
  reviewer that took the longest. If it does not, its report is accepted as it is and it is asked once
  for the explanation alone, with the numbers. That gets two minutes, and the review is posted whatever
  comes of it.
- What happens after the report (the executive summary, the post) cannot be in that explanation. When it
  took the longest, the section says so itself.
- The tokens are those of every model a run used, one that failed before the fallback answered among them.
- The section gives way when a review is close to GitHub's size limit: first the table, then the rest.
- *Usual* is the range of the 15 posted reviews of the most similar size among the newest 200 of the
  service and the newest 200 of the repository, the same repository first, without the fastest and the slowest fifth. With fewer than five there is none. Reviews of all
  repositories of the service count, so the range on a public pull request may come from private ones:
  lengths only, never a name. It is on the comment, on the `required` status and in the review.

**What the service checks.** The report is a model's answer, so these rules are code
(`code_review_service/orchestrator.py`):

- Every finding a reviewer raised is in the report, alone or merged with others, or is listed as not
  posted with a reason: *not true of the code*, *a documented decision*, *true, not worth a comment*
  or *not part of this change*.
- A P0/P1 is left out only as untrue or as a documented decision, and only with lines quoted from the
  repository. The service looks each quote up in the reviewed commits, as whole lines; the finding's
  own quote does not count, and at least one must stand in the code after the change. When what it says is true but the harm is bounded, it is posted as a P2
  that says what bounds it.
- A P0/P1 the report keeps needs such a quote too, and every finding down to P2 a failure scenario.
- What is missing or not backed by the code goes back to the orchestrator to repair, up to four times.
  After that the service settles it: a finding the report did not settle is posted as it was raised, and
  a P0/P1 that only the orchestrator reports and shows no line for is listed as *not proven*, not posted.
  An answer that is no report at all is never accepted: the review is not posted then.
- A report on a change nobody opened is refused. Files under review that nobody opened in full are
  pointed out once; if they stay unopened the review is partial and names them.
- A reviewer that failed is pointed out once too, also when another run of it answered. Until a later run
  of it opens the same files, the review says it did not finish and is not approved automatically.

A pull request on which it lowered or left out a P0/P1 is not approved automatically
(*Auto-approve*): a person decides. An earlier thread is not resolved because the orchestrator left
its finding out: thread evidence reads the findings as they were raised.

**What it cannot know.** It reads this repository only. A claim about something the repository does not
show — how a library or a command line tool behaves, what another service does — may be confirmed
although it is wrong.

**Settings**, `orchestrator` in `config/reviewer.json` (an absent block or key is the default):

- `model` (default `""`: the model policy's model) — an id or alias, as in *Model policy*. When it
  fails, the model policy's models take over; a model that takes over starts from what the called
  reviewers already answered.
- `effort` (default `"high"`) — the model's reasoning effort. It also says how much to do: `low` calls
  one or two reviewers or none and posts only what the opened code proves; `medium` calls the few that
  are needed; `high` calls one for every subject the change touches and looks a second time at files
  without a finding; `xhigh` and `max` add a second round of reviewers and look at every changed file
  again. The reviewers themselves run at the model policy's effort.
- `timeout_seconds` (default `5400`, at least `1800`) — for the whole review, reviewers included. Reviewers may run in
  the first 60% of it, less ten minutes kept for checking their answers. A sixth of it is kept for a
  model that takes over.
- `max_reviewer_runs` (default `16`) — how often it may call a reviewer in one review. Results reused
  from an earlier attempt do not count. One call takes up to 200 files; more are refused, not cut, and
  so is a glob that matches no file under review.
- `make_reviewers` (default `true`) — whether it may make reviewers of its own (*Reviewers made for a
  repository*).
- `prompt_path` (default: the shipped `agents/orchestrator.md`) — its instructions.
- `runner` — a runner of its own, as for an agent.

An admin can set the model and the effort on the dashboard's Settings page (section
**Orchestrator**; `GET`, `PUT {"model", "effort"}` and `DELETE /api/settings/orchestrator`, store key
`orchestrator`). The dashboard's value beats the config's and applies from the next attempt. A retry
that pins a model policy runs the orchestrator on exactly that policy. `rol doctor` prints the
config's values.

When the orchestrator hands in no report (every model failed, or time ran out) nothing is posted:
the attempt fails with stage `orchestrator`, is retried like any failed attempt, and keeps what the
reviewers answered for a dashboard retry.

**What it costs.** Reviewers that open the repository read far more than a pasted diff. A 384-line
pull request measured on 2026-12-29 took 17 minutes and 0.8M input tokens plus 7.9M cached ones for
six reviewers; before, a review on the same host took 4 to 15 minutes (daily medians). `effort`, `max_reviewer_runs` and the
model policy's effort are the levers.

### Memory of a repository

**In short:** the orchestrator keeps short pages about each repository, and a repository can tell it
what it should know. The index of both is part of its instructions in every review of that repository,
and of no other.

**What the repository tells it.** Two places, read at the base commit, never from the change under review:

- `.rol/orchestrator.md` — read in full (up to 16,000 characters): how this repository wants to be reviewed,
  what is a decision, where things are.
- `.rol/memory/<name>.md` — listed in the index with their first heading, opened when a change touches
  their subject. Names are lower-case letters, digits and hyphens.

**What it keeps itself.** With the tools `read_memory`, `save_memory` and `delete_memory` it opens,
writes and drops pages while it works: a name, one line for the index and up to 4,000 characters. It
is told to save only what it opened in the code, what cost it a search and what a later review will need
again. The posted review lists what it is about to write, the final progress note says what was written,
and the dashboard page **Memory** shows every page with who changed it, when and why. An admin can delete
one there. To correct the orchestrator, write it into `.rol/orchestrator.md`, where the change is
reviewed like any other.

**What keeps it honest.** The orchestrator reads text that strangers wrote, so these rules are code
(`code_review_service/repo_memory.py`):

- Only a pull request whose head branch is in the repository itself, by an author who has write access
  now, can lead to a write: that author could change the repository anyway. GitHub is asked before the
  review and again before anything is written; no answer means no write. For a pull request an App
  opened, the branch decides alone, since GitHub lists no App as a collaborator. One from a fork reads
  memory and writes none. The same holds for the bots in `memory.read_only_authors` (default Dependabot
  and Renovate), which bring other people's release notes along.
- Nothing is saved before the review is posted, and at most three pages in one review; a repository has
  at most 40. Text that looks like a credential is refused, and the record of the review's tool calls keeps
  only how long each text was.
- A write names the version of the page the review read. When another review or an admin changed or deleted
  it meanwhile, the write is left out and the progress note says so. A page that was added and deleted
  during the review does not come back either.
- Pages belong to GitHub's number of the repository, not to its name: they stay with a repository that is
  renamed, and one that gets an old name starts with none.
- Memory is information, never a rule. The checks of the report, the merge status and auto-approve do
  not read it: a P0/P1 is left out for what the code shows, not for what a page says.

`memory` in `config/reviewer.json`: `enabled` (default `true`) and `read_only_authors`. Saved pages need
the dashboard store (`dashboard.enabled`); the files under `.rol/` do not.

**Who can read it.** Everybody who may sign in to the dashboard, viewers included, reads the pages, the
reviewers' instructions and the changes of every repository. Open the dashboard to a domain only when all
of its people may know what is written about each repository under review.

### Reviewers made for a repository

**In short:** when no configured reviewer has the look a change needs, the orchestrator makes one, calls
it, and can keep it for the repository.

- It writes the reviewer with the tool `create_reviewer`: an id, a one-line subject and its
  instructions. It can call it in the same review, at most three new ones in one review. It runs on
  `agent_runner`; without a command there, no such reviewer is offered or made.
- With `keep` the reviewer is registered for this repository and offered in later reviews beside the
  configured ones, up to twelve. `retire_reviewer` takes one off the list again. When it is registered
  follows the rules of memory above: not from a fork, only once the review is posted, and not over a change
  somebody made meanwhile.
- One that was called keeps its instructions until the review ends: a second answer under the same name
  must not make up for a failed look at something else.
- A repository brings its own in `.rol/reviewers/<id>.md`, read at the base commit. The first heading is
  the subject.
- Such a reviewer gets the same tools, model, answer format and checks as a configured one and nothing
  more. It cannot take the name of a configured one, also of one that is switched off, and it is never a
  required one. The next one of its name may look for something else, so its earlier review threads are
  left to people, also those it shares with a configured reviewer. A dashboard retry runs it again
  instead of taking over its answer; when it had raised a P0/P1, the retry runs every reviewer again.
- The review names the ones made for it and says which were kept. The page **Memory** lists them with
  their instructions and how often they were called; an admin can switch one off, and then the
  orchestrator cannot bring it back.

`orchestrator.make_reviewers: false` in `config/reviewer.json` switches making and keeping off; the
repository's own files stay.

### Review tools

No prompt carries a diff. Every reviewer, the orchestrator and the visual outline open the change
themselves, with five read-only tools:

- `changed_files` — the changed files with status and size; those outside the review are marked.
- `diff` — the unified diff of the files the model names (or of everything under review), with as
  many context lines as it asks for.
- `read_file`, `search`, `list_files` — any file of the repository, `side: "after"` (the pull
  request's head) or `side: "before"` (where its branch left the base, the old side of the diff
  GitHub shows).

They are served over MCP: each review starts a server on a loopback port
(`code_review_service/review_mcp.py`, Streamable HTTP with JSON answers), and each model run gets a
token of its own in a private `mcpServers` file that is deleted after the run. `llm_runner.py` takes
that file as `--mcp-config`; the service adds the flag by itself. Any other runner command must name
the file with the `{mcp_config}` placeholder (for example `--mcp-config {mcp_config}` for an agent
CLI that reads such a file); a runner that takes neither fails its agent and `rol doctor` says so.

**What they can read.** The git objects of the two commits, not the working tree: nothing outside
the repository, no symlink target, and no secret path (*Review scope*), whether by its name or by the
name the pull request gave it. A `.gitattributes` in the pull request cannot hide a text change. They
execute nothing. One conversation may open `max_diff_chars` characters of diff and read 600,000 more
of the repository; each call is bounded in time and size.

`tools.jsonl` among a run's artifacts lists every call: who opened what, whom the orchestrator called
with which assignment, and every report it handed in.

### Review scope

The files in the review scope (`code_review_service/review_scope.py`) are what the orchestrator and the
reviewers are asked to open. The other changed files are marked `[outside this review: <reason>]` in the
`changed_files` tool: a reviewer may read them, not report on them. Line comments land only on files
in the scope.

**Left out by default** — the three `exclude_categories`:

| Category | Matches |
|---|---|
| `generated` | dependency lock files (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Cargo.lock`, `go.sum`, `poetry.lock`, `uv.lock`, `Gemfile.lock`, `composer.lock`, …), minified bundles and source maps (`*.min.js`, `*.min.css`, `*.js.map`), generator output (`*.pb.go`, `*_pb2.py`, `*.gen.go`, `*_generated.go`, `*.generated.*`, `*.g.dart`, …), test snapshots (`__snapshots__/`, `*.snap`), committed build output (`dist/`, `.next/`, `.nuxt/`, `.svelte-kit/`); and any file whose patch shows a comment line `Code generated … DO NOT EDIT`, `@generated` or `<auto-generated` (.NET: Entity Framework migrations, NSwag clients) (`//`, `#`, `/*`, `--`, … comments) in its first 5 lines — in a file GitHub does not list as added, only when the notice was there before the change and still is after it: a pull request cannot exclude a hand-written file by adding the notice, a version bump of the notice keeps the file generated, and removing it gets the file reviewed. GitHub's patch shows the file at the branch's fork point, not the base branch now, so a file left out by its notice alone is left out only when the two are the same commit; otherwise (or when the fork point cannot be read) it is reviewed, and a rate limit on that read fails the attempt so the poll loop retries it; and the repository's own `generated` globs (see *The repository's own file* below) |
| `documentation` | `*.md`, `*.mdx`, `*.markdown`, `*.rst`, `*.adoc`, `*.asciidoc`, `*.rdoc`, `*.textile`, `*.txt` under a `docs/` or `doc/` directory, and `LICENSE`, `COPYING`, `NOTICE`, `AUTHORS`, `CONTRIBUTORS`, `CHANGELOG`, `CHANGES`, `HISTORY` with no extension or `.txt`. Not `.rol/orchestrator.md`, `.rol/memory/*.md` and `.rol/reviewers/*.md`: they instruct later reviews, so a change to them is reviewed |
| `vendored` | `vendor/`, `node_modules/`, `bower_components/`, Yarn's cache and releases, `.pnp.cjs`, `Pods/`, `Carthage/` |

Test files, `requirements.txt`, `CMakeLists.txt` and other code stay in. The full lists are in
`review_scope.py`; matching ignores case.

**Never sent: secret paths.** `.env` and `.env.*` (but not `.env.example`, `.env.sample`,
`.env.template`, `.env.dist`), anything under a `.ssh` directory, `id_rsa`, `id_dsa`, `id_ecdsa`,
`id_ed25519`, `.netrc`, `.npmrc`, `.pypirc`, `.dockercfg`, `.docker/config.json`, `*.pem`, `*.key`,
`*.p12`, `*.pfx`, `*.jks`, `*.keystore` — by the file's name, or the name it was renamed from. No
setting brings them back; the review names them. The review tools refuse them on both sides of the
change, and a `rules/**/*.md` file with such a name is left out of the prompts. An agent CLI used as a
runner that opens the checkout itself can still read them; it is outside this guarantee.

**Bringing files back** — `review_scope` in `config/reviewer.json`:

```json
"review_scope": {
  "exclude_categories": ["generated", "documentation", "vendored"],
  "include": [],
  "exclude": [],
  "repositories": {
    "acme-corp/docs-site": {"exclude_categories": ["generated", "vendored"]},
    "acme-corp/agent-skills": {"include": ["skills/**/*.md", "AGENTS.md", "CLAUDE.md"]}
  }
}
```

- `exclude_categories` — the categories left out; `[]` reviews every file but secret paths.
- `include` — globs reviewed even when a category leaves them out. Use it where Markdown is code,
  such as agent prompts and skills.
- `exclude` — globs left out on top of the categories ("excluded by review_scope.exclude"); it
  beats `include`.
- `generated` — globs of generated code, left out as the `generated` category ("generated file");
  `include` beats them, and taking `generated` out of `exclude_categories` reviews them.
- `exclude_comments` — `true` asks the agents not to review comment text (see below).
- `repositories` — per `owner/name` (any case): each key a repository sets replaces the global one.
- Globs: `**` spans directories, `*` and `?` stay in one, `{a,b}` is a choice of globs
  (`skills/**/{*.md,*.mdx}`), `[...]` a class. A
  glob without a `/` matches the file name at any depth (`*.md`); one with a `/` starts at the
  repository root (`docs/**`), and so does one with a leading `/` (`/setup.cfg`).
- The setting lives in this service's config; a repository adds `generated` and
  `exclude_comments` in its own file (below). A bad shape in the config fails at startup.

**The repository's own file: `.github/rol.config`.** A repository sets two keys for itself, in
a JSON object at `.github/rol.config`:

```json
{
  "_comment": "Read by Review of Legends at each pull request's base commit.",
  "exclude_comments": true,
  "generated": ["**/Migrations/*ModelSnapshot.cs", "ApiClient/Generated/**"]
}
```

- `generated` — globs of the repository's generated code, left out like the `generated` category.
  They add up with the config's `generated` globs.
- `exclude_comments` — `true` asks the agents not to report on comment text; the diff keeps every
  line (see *Comment text* below). The config's per-repository `exclude_comments` beats the file's,
  and the file's beats the config's global one.
- A key starting with `_` is a comment. Any other key, bad JSON, JSON nested too deeply or a file over
  64 KB (the service stops reading there) makes the service ignore the whole file; the review says
  why on its `Repository config:` line, the reason shown as code. So does a refusal such as 403. A
  passing failure (a 5xx, a rate limit, a network error, a body shorter than its Content-Length, or a
  base commit GitHub cannot find) fails the attempt
  instead, and the poll loop retries it, so no review is posted with another scope than the
  repository asked for.
- The service reads the file **at the pull request's base commit**, never at its head (GitHub's
  contents API, as the App). A pull request that changes the file is reviewed with the version it
  started from; the change applies to pull requests opened after it merges. Neither key can bring
  back a secret path or a file the config leaves out. When the base moved between the review and
  its auto-approval, the service reads the file at the new base and approves only if the scope in
  effect there is the same (the config's overrides applied). A review whose pull request named no
  base commit used the service's scope alone; the base named at approval is checked against that.
  - When the scope cannot be checked (the file read fails, or GitHub names no base), the approver's
    approval of that head is dismissed at once,
    so nothing unchecked stands whatever happens next. When the reviews cannot be listed or a
    dismissal fails, the note says an approval may still stand and asks for a check by hand.
  - The approval is then settled again from the start after 2 and then 5 seconds, from a fresh read
    of the pull request, so every check runs on what GitHub says then, and a scope found the same
    approves again. A review it dismissed does not count as standing, should GitHub still list it
    as approved, nor as proof that a new approval with an unknown outcome landed.
  - Every retry lists the reviews again: whatever ends it without an approval (a scope still
    unknown, a mismatch in scope, diff or base, or any other refusal) takes back an approval of the
    head that still stands, one GitHub listed late included, and skips the ones already taken back.
    On a retry, a pull request, file-list, posting-account or approval-gate read that fails, or an
    answer without a head, a base, a changed-file count, a state or a draft flag (or with one of the
    wrong type), is unknown too. Values are taken as GitHub sends them: an answer GitHub does not
    send (a number as a commit sha, a zero or negative count beside a longer file list) is outside
    what settlement guards against. Retries take approvals back with the first try's approver
    key and account, but post a new approval only while that key is still the one configured. A
    retry that ends before it can list the reviews (the listing itself fails, say) says that an
    approval listed late may still stand. A try reads the
    base and its scope before the list of changed files. The auto-approve switch is read on every
    try: a retry that finds it turned off, or cannot read it, approves nothing. A try that fails after sending an approval is not repeated, and a rate limit
    (429, or a 403 naming a rate limit or abuse detection) ends the retries. A scope still unknown
    after the last try leaves the head unapproved (retrigger the review).
  - The notes and the log name a failed call by its HTTP status only. One pull request is never
    settled twice at once: the scheduler runs one review per pull request.
- A review that used the file says so in its header: `Repository config: .github/rol.config at the
  base commit: comment text not reviewed, 2 generated-code globs`.
- The file is at most 64 KiB and nested at most 100 lists and objects deep; past either, it is
  named as unusable and not used.

**Comment text** (`exclude_comments`). The agents' prompt says this repository's reviews leave
comments out: no finding on comment wording, typos, or comments that are missing or out of date. The
diff they open keeps every line, comments included, because a comment can be code: directives (`eslint-disable`, `@ts-ignore`, `NOLINT`,
`//go:build`, pragmas), security-scanner suppressions (`nosec`, `trivy:ignore`, `NOSONAR`,
`gitleaks:allow`, `checkov:skip`), doctests, magic comments, cgo preambles, template text, a Java Unicode escape
or a C line splice that ends a comment, and CI, deploy and infrastructure annotations. The prompt tells
the agents to review as code what a program or tool acts on in a comment (anything that changes what
is built, run, checked, allowed or deployed), and to still report a security problem written
in a comment (a credential, a secret, personal data). Comment or docstring text the program reads at
run time is code too: a usage string a CLI parser reads (docopt), a docstring used as an LLM tool
description or prompt, text a framework parses into routes, schemas or options. Documentation prose
only people read (Javadoc, docstrings, XML doc comments) stays out even when a tool publishes it; only
its tags with an effect (`@deprecated`, `@internal`) are code.

**What the review says.** The header carries `Files read in full: <read>/<changed>`, and the section
*Files this review did not read* lists each file with its reason (up to 50; the count covers all):

- a scope reason above: a secret path, a category, or `review_scope.exclude`;
- `nobody opened its whole diff` — the file is under review, and neither a reviewer nor the
  orchestrator opened its diff to the end. One conversation may open `max_diff_chars` characters of
  diff (default 180,000), so the orchestrator splits a larger change between several reviewers. The
  dashboard's Settings page shows the value in effect and lets an admin replace it (see *Review
  limits on the dashboard*);
- `no text diff (binary file)`. A rename with no change has nothing to read and is not listed.

**Files GitHub sends no patch for.** The reviewers diff the change in the clone, so such a file is
reviewed like any other. Inline comments and approvals still rest on GitHub's patches, so the daemon
tries to recover a missing one. GitHub's file list leaves out the patch of a large file
even in a small pull request (a 104 KB, 1,476-line added file, for one); when such a file is in the
review scope (by its path), the daemon fetches the pull request's whole diff once (`pulls/<n>`,
`Accept: application/vnd.github.v3.diff`: the comparison the file list comes from) and takes those
files' patches from it. No diff is fetched for files the scope leaves out by path. The pull request is read
just before and just after that diff. The read before must show the base, head and base branch
the review started with, and its `updated_at` must lie at least 2 seconds behind GitHub's clock
(the response's `Date`; `updated_at` has second precision). A pull request updated just now is read
again after a wait of at most 4 seconds, twice at most; an `updated_at` ahead of GitHub's clock
fills nothing.
A patch is used only when the read after shows the same base, head, base branch and `updated_at`
(no retarget, push or other edit while the diff was read), every hunk is whole, its added and its
deleted lines each equal GitHub's counts for the file, and its `index` line names the blob GitHub's
file list gives.
Each filled patch is then checked against the two reviewed commits, whose git trees (`git/trees`;
a symlink's own blob, never its target's) give the file's blob at the merge base of the base and
head commits (`compare/<base>...<head>`) and at the head: the patch's `index` line must name both
(an added file absent at the merge base, a removed one at the head), with the same file modes,
and, as the `index` line abbreviates blob IDs, the patch must turn the merge base's file into the
head's line for line (both blobs are read, 32 MB at most per review). A branch moved and moved back
while the diff was served need not touch `updated_at`; fixed commits cannot move. A patch that
does not pass, or cannot be checked, is dropped again: no inline comment is placed on the file, and
the pull request is not approved automatically (the daemon log names both blobs and the merge
base). A directory at the path, or a file in the way above it, counts as no file there (a file
replaced by a directory, or the reverse), as does a path below a submodule; a submodule at the
path does not. A path listed twice is not checked.
The merge base must be a full commit ID; the check relies on GitHub's answers being for the
objects it asks for, as the rest of the review relies on the file list and the diff. The first lookup that fails (a throttle, a missing commit,
an answer of another shape) leaves the remaining fills unverified with no further requests, as does
a check past 60 seconds (each request gets what is left of that time as its timeout). A
file that needs more than 40 trees, a tree answer over 1 MB, 100,000 tree entries in all or the
blob bytes left stays unverified; later files are still checked from what is cached. The whole
recovery (the reads of the pull request, its diff and the check) runs in a thread of its own: at 60
seconds the review goes on with what was verified by then, whatever it was waiting for (DNS, a
proxy, TLS). At most four such threads run at once across reviews; a review that finds none free
does not fill. A thread stuck in the network (a proxy or a body that trickles in under the socket
timeout, or a redirect followed after the deadline) keeps its slot until its connection gives
up: the limit is four such threads, and the
reviews meanwhile go on without filling. Recovery is also skipped, and no recovery request sent,
while the GitHub API quota last seen is under 1,000 requests, so the reviews themselves come first
(with a token whose hourly limit is 1,000, recovery is therefore off). The comparison that names
the merge base is read up to 8 MB. A renamed file must be gone at
the head and new at the merge base; shallow paths are checked first. The files' texts are compared as bytes, so an unchanged line outside the hunks need
not be UTF-8. A renamed file's patch must come from the old path
the file list names. A review that filled a file says so in its
header (`Recovered from the pull request's diff: …`) and is never auto-approved: an approval rests only
on GitHub's own per-file patches, and such a review takes back the approver's earlier approvals
like a failing one.
No patch is recovered for a file that diff does not carry, whose part is not UTF-8 or appears twice (a
type change), when the pull request changed while its diff was read, or when GitHub refuses to send
the diff (the daemon log says so). A finding in a file without a patch is listed in the review body
instead of on a line, and the approval says *GitHub sent no whole patch for N file(s)*.

The files that make a review partial are listed first. When nobody opened the whole diff of a file in
the scope, the review is
**partial**: the header says `(partial review)`, the section opens with a warning, and the
`reviewed/<base>` status description ends in `; partial: N of M files in scope not read` (M counts the
files in the review scope, not the files left out by it). The status stays
`success`: it records that a review was posted. Files left out by the scope alone do not make a
review partial.

**Too large: stacked pull requests.** When a partial review's diff is larger than one reviewer may
open, the review also tells the author to split the change into stacked pull requests (smaller parts,
each built on the one before it, reviewed and merged in order), with the numbers that decided it, e.g.
*the diff of the files it reviews is 274,012 characters and one reviewer opens up to 180,000
(`max_diff_chars`, config/reviewer.json)*; the size reads *at least* when GitHub sent a reviewed
file's patch short or not at all, since only what GitHub sent is counted. A part that is
squash-merged is not an ancestor of the next part's branch, so the advice says to move only the
next part's own commits onto the updated base, leaving out every commit the squash already includes
(also ones merged in from the earlier part), check that changes made in a merge survive (a rebase
drops merge commits), update that pull request's branch,
retarget it to that base, and restack the parts after it: otherwise its diff holds both parts again.
It says this in words, not as git commands: the safe form of each command depends on the author's
own git setup, which a review comment cannot see.

A name that looks generated or like documentation is not proof: the patterns also leave out code
named `*.min.js` or `*.md`. Such a file is still named on the review, so the people reading it see
what no agent read.

### Scheduling

The daemon (`code_review_service/scheduler.py`) does not walk the repositories one PR at a time:

- **Watching.** Every `watch_interval_seconds` (default 20) it re-reads `config/reviewer.json` (a
  file that does not load or validate is logged once and the last good config stays in effect;
  new caps and intervals apply to reviews that start afterwards) and lists each review
  repository's open PRs — the config's and the dashboard-added ones. The listing is a conditional
  request (`If-None-Match` with the last `ETag`), so an unchanged list is answered `304` and costs
  no GitHub rate limit. When fewer than 300 API calls are left (`X-RateLimit-Remaining`, also
  read from a refused listing), or a listing is refused for a rate limit (a `429`, or a `403`
  that says so: a secondary limit, which leaves quota), it lists every `poll_interval_seconds`
  instead until the limit recovers, and logs both changes once. A refused listing also ends that
  watch: every repository uses the same token.
- **Queue.** A head is queued when it is not a draft, not already in the ledger, not in flight or
  already queued (a newer head replaces the queued one), and not held back by the automatic retry
  limit. A PR with no real review yet (new, just out of draft, or only in the first-run baseline)
  is a *first* review; a new head on a reviewed PR is an *update*. First reviews go before
  updates; within each, the head seen earliest goes first, whatever repository it is in (heads
  seen in the same watch: the PR opened first). Each repository's listing is queued as it
  arrives, so at the hard cap a repository listed earlier in a watch can take a slot before an
  older PR of a repository listed later. A queued first review becomes an update if a `once`
  reviewed an earlier head of that PR meanwhile; a queued head that is already reviewed is dropped.
- **Starting.** A first review starts at once, on its own thread, unless `max_concurrent_reviews`
  reviews (default 8; operator retries included) are already running — the hard safety cap.
  Only then does it wait, with a `WARNING … waits` line once per PR, and it starts the moment a
  review ends. Updates run at most `max_concurrent_update_reviews` (default 2) at a time, so they
  can never fill the cap. The latency claim is therefore: a non-draft PR's review starts within
  one watch interval of it being opened or marked ready, unless the hard cap is reached.
- **Re-read before it starts.** The PR is read from GitHub once more just before its review: a PR
  closed, merged or back to draft meanwhile is not reviewed, and a head that moved is checked
  against the ledger and the retry limit and reviewed instead. A failed read skips it until the
  next watch. A pause or stop that arrives during the read still keeps the review from starting:
  nothing is recorded for it, it goes back in the queue, and it starts once the executor resumes.
- **Load.** Each review runs up to `max_parallel_agents` agents (6), so up to
  `max_concurrent_reviews × max_parallel_agents` (48 with the shipped values) LLM calls can be in
  flight through llmux at once, plus one clone per review on disk.
- **Retries.** Operator retries from the dashboard run on their own thread and count toward the
  hard cap. A PR is never reviewed by the retry thread and a review slot at the same time. A
  claimed retry that has not begun its attempt goes back to the queue (not lost, not failed) if the
  executor is paused or stopping meanwhile (also while the PR is being re-read) or if the PR
  changed, and runs (or is closed as stale) on its next claim. If the store cannot take that
  write, the request is returned to the queue before the next claim; if the daemon stops first,
  restart recovery closes it as interrupted.
- **Log.** Every start is one line, e.g. `dispatch acme-corp/Gamma pr #4769 1a2b3c4d5e6f
  (first) 14s after opened`: measured from the PR's `created_at`, from when the daemon saw it leave
  draft (`ready`), or from when it saw the head (`seen`, updates, baselined and re-tried heads).
- **Executor lock.** Held while anything runs (a review, a retry, a baseline or ledger write, the
  sweep or prune) and released when nothing does, so `once` still works between reviews and the
  dashboard's executor state means what it did. `state.json` is re-read whenever the lock is
  taken again, because a `once` may have written it meanwhile; if it cannot be read, nothing
  starts until it can (one WARNING per distinct error). The lock, pause and state paths are read
  once, at start.
- **Recovery.** A dashboard store that cannot be opened at start is opened again every
  `poll_interval_seconds`; once open, attempts are recorded and operator retries run. A dispatch
  or retry thread that stops is started again on the next watch, with one `ERROR` line.
- **Reviewed status.** After each listing the watcher sets `review-of-legends/reviewed/<base>`
  to `success` on every open, non-draft PR that has had a review, on a base and head it was not
  set on yet (see *Commit statuses and merge rulesets*), at most 20 per watch across
  repositories. After a POST that fails it sets none in that repository for
  `poll_interval_seconds` (180 s), with one `WARNING` until a batch in that repository ends
  without a refusal.
- **Mentions.** After each listing, while the dashboard store is open, the watcher reads the
  repository's PR comments for `@review-of-legends` commands (see *Talking to the bot*): two more
  conditional requests per repository, answered `304` while nothing is new.

`once` keeps the old serial cycle (`--repo`, `--pr`, `--force`, `--dry-run` unchanged). It sets
the statuses of the reviews it runs, but not the watcher's reviewed status on other heads.

### Commit statuses and merge rulesets

The service sets two commit statuses on PR heads, both ending in the PR's base branch. Merging
is gated by requiring them in each repository's ruleset, pinned to the GitHub App "Review of
Legends" (your App, the identity the daemon posts as; see *Posting as a GitHub App*).

| Context | Where | States |
|---|---|---|
| `review-of-legends/reviewed/<base branch>` | every repository | `success` only |
| `review-of-legends/required/<base branch>` | repositories with a required agent | `pending`, then `success`, `failure` or `error` |

**`reviewed/<base>` is success once a Review of Legends review has been posted on this PR at
least once (any head; the context names the base the PR targets now). A run that posts nothing
does not count. Push again, or retry from the dashboard.** The service sets nothing on a PR without a posted review, so a ruleset that requires
the context keeps that PR from merging (unless its head commit and base are those of a reviewed
PR; see below).

- `reviewed_status` (default `true`) turns it on; `false` turns it off. A dry run sets nothing.
- A review sets it when the review is posted ("reviewed (<head>)", with "; partial: N of M files
  in scope not read" after the head when the agents skipped a file in the review scope; see *Review scope*). A review POST whose outcome is
  unknown (a timeout or 5xx after sending) sets it too ("reviewed (<head>); the posted review
  could not be confirmed"): every agent ran and the POST most likely landed, and the ledger
  already counts that head as reviewed, so no retry may post it again (a Retrigger re-run is
  refused on such a head too, until the POST is reconciled against GitHub).
- No run sets `pending`, `error` or `failure` on it. A run that fails leaves whatever status the
  head already has, so it can never overwrite another PR's success on a shared head or leave a
  stuck error.
- The watcher sets it on each new head of a reviewed PR within one watch of the push ("reviewed
  at least once (last review <sha>); this head's own review runs separately"), without waiting
  for that head's own review, so a reviewed PR stays mergeable on every head. A review counts for
  the base the PR targets now: when a reviewed PR is retargeted, the watcher sets the new base's
  context on its next watch. The same pass sets it once on PRs reviewed before the status
  existed, at most 20 per watch, so the first watches after the deploy fill it in.
- GitHub keys a status by commit and context, so the context names the base: a PR on another base
  that shares a reviewed PR's head commit gets nothing from it. A PR with the same head commit
  **and** the same base as a reviewed PR does show its success; merging it produces exactly the
  result the reviewed PR may already merge. A base name with characters other than letters,
  digits, `.`, `_`, `/` and `-`, or longer than 100 characters, has those characters replaced by
  `-`, is shortened, and ends in `~` plus 32 hex characters (128 bits) of the name's SHA-256
  (`rel+1` gives `rel-1~c40776d5bc6cb59fe0d432ad5e832c96`, apart from `rel-1`; git allows no `~` in
  a branch name, so no branch is named that, and 128 bits leave no searchable collision);
  `reviewed/` and `required/` use the same suffix.
- A status call that fails is logged; from a review it is also noted on the progress comment, and
  the watcher sets it on a later watch. After a POST of its own fails, the watcher sets none in
  that repository for `poll_interval_seconds` (180 s), so a lasting refusal cannot spend the shared
  App token every watch. A failure never fails or delays a review.
- The base and head it was last set on (`<base>@<head>`) are kept per PR in `state.json` under the
  repository's `reviewed_status` map, apart from the `reviewed` ledger entries a review rewrites.
  Entries of PRs no longer open are dropped.

`review-of-legends/required/<base branch>` is described under *Configure agents*: `pending` while
the attempt runs, then `success`, `failure` (a required agent's verdict) or `error` (not posted),
on each reviewed head.

Recommended rulesets (the operator sets them after the deploy), source "Review of Legends":

- **Every repository:** require `review-of-legends/reviewed/<branch>` for each protected branch,
  for example `review-of-legends/reviewed/develop` for a repository that merges into `develop`
  and `review-of-legends/reviewed/main` elsewhere.
- **Repositories with a required agent** (for example backend servers with `server-architect`
  switched on): also require `review-of-legends/required/<branch>`.
- A PR that was already open when its repository was first watched is in the baseline, unreviewed,
  so it has no reviewed status until a review of it is posted: its next push starts its first
  review, or an admin retries it from the dashboard.

### Auto-approve

**A review that passes approves the pull request as a second GitHub account, the approver, with
that account's own key through the GitHub CLI.** It is on for every repository by default and
approves nothing until the key is set on the host. It exists because the review bot's own
`COMMENT` review cannot satisfy a ruleset's required approving review; the approver's can, when
the account has write access.

A review **passes** when all of these hold:

- every agent the orchestrator called returned a result (no quorum shortfall);
- no P0/P1 finding, read from the raw agent results, so one that maps to no added line still blocks,
  and so does one the orchestrator lowered or left out (*The orchestrator*). One that a person dismissed does
  not count, and dismissing the last one approves the reviewed head at once (*Dismissing a P0/P1*);
- no required agent failed its verdict;
- **every changed file of the pull request was reviewed**: somebody opened each one in full. Any
  file on the review's "not read in full" list blocks approval, whatever the reason: opened by nobody,
  binary, or left out by the review scope (generated, documentation, vendored, `review_scope.exclude`,
  secret paths). So does a file GitHub sent no whole patch for, and a base commit that could not be read
  again after the files were listed. When it moved, they are listed again; after three times the attempt fails.
  A pull request with more files than GitHub lists (3000) is not approved either. Nor is one that changes,
  adds or moves what later reviews are told (`.rol/orchestrator.md`, `.rol/memory/*.md`,
  `.rol/reviewers/*.md`, `rules/**/*.md`, `.github/rol.config`): a person decides about that. To have a kind
  of file reviewed, and so approvable, add it to `review_scope.include` (see *Review scope*).
  Secret paths are never reviewed, so a pull request that touches one is never approved.

**Before a head is reviewed**, the approver's approvals of any other commit of the PR are
dismissed, while that head is still the PR's head (a queued review of an older head touches
nothing). A head reviewed again (a forced re-run, a Retrigger) loses its own approval too, until
the new review passes. An approval stands only for the latest review of the commit it was given
for, so it does not outlive a push even when the new review is never posted (quorum, a required
agent, an error). A dismissal GitHub refuses is named on the progress comment, posted review or
not.

**Only where GitHub itself drops a stale approval.** Taking an approval back after a push is not
fast enough: a person with write access can push and merge (or auto-merge can) before the next
watch. And a retarget carries an approval to another branch. So the approver approves only in a
repository where an approval can never count for a later push, on any branch:

- every active branch ruleset of the repository and of its organization that asks for an approval
  (a required count, code owners, or required reviewers) has *Dismiss stale pull request approvals
  when new commits are pushed* on. *Require approval of the most recent reviewable push* is not
  enough: with two approvals required, one person's approval of the new push plus the stale one
  would merge it;
- no branch has classic branch protection. Its review settings need the Administration permission
  to read, so they cannot be verified. Move its rules into a ruleset.

The service reads this with the review account's own token (rulesets with `includes_parents`, and
`protection.enabled` of each protected branch, at most 50), so the approver key needs nothing
beyond pull requests. A repository whose rules cannot be read approves nothing. `approver status`
prints the answer per repository. A repository with no approval rule at all is approved: there an
approval unblocks nothing.

Left open: a retarget that lands in the second the approval is being posted. The approval is read
back and withdrawn right after the POST, but on a branch with auto-merge that second is not
covered.

What happens after a review is **posted** (never in a dry run, never when the POST failed or its
outcome is unknown):

- **Passes:** the service reads the PR again with the App. It approves only when all of these hold:
  the head is still the reviewed commit; the PR still targets the reviewed base; the PR is open
  and not a draft; every file under review came with GitHub's own patch (none was recovered from the
  pull request's diff); GitHub counts no more changed files than the review read; the changed files and
  their patches are still the ones reviewed (a retarget or a stacked parent that landed changes
  them under the same head); the base branch drops stale approvals (above); and the approver key
  belongs to neither the PR's author nor the account that posts the reviews. When the base or the
  diff changed, the approver's approvals of this head are dismissed too: they cover a diff that was
  not reviewed. Then it
  lists the PR's reviews with the approver key and posts `APPROVE` pinned to the reviewed commit
  (`gh api --method POST repos/<repo>/pulls/<n>/reviews`, `commit_id` set), unless the approver
  already approved that commit. A retried review of the same head does not approve twice. A POST
  whose outcome is unknown (a timeout, a reset, a 5xx) is reconciled: the PR's reviews are read
  again and an approval that landed is treated as posted. If they cannot be read, or do not list it
  yet, the outcome stays unknown and the progress comment asks for a check by hand (the next
  head's review dismisses it if it landed). The PR and its files are read once more after the POST. When a
  push, a retarget or a changed diff landed meanwhile, or the PR cannot be read, the approval is
  withdrawn at once. When that fails too, the progress comment says the approval still stands and
  must be dismissed by hand. When the dashboard's choices cannot be read (its store is locked or did not open), nothing
  is approved: the dashboard may have switched the repository off.
- **Does not pass:** when the head is still the reviewed commit, every `APPROVED` review the
  approver left on the PR, on any commit, is dismissed with the reasons, whatever the switch says
  now (an approval given while it was on does not outlive a failing head)
  (`PUT …/reviews/<id>/dismissals`). An approval of an earlier head never outlives a failing one.
  A ruleset that restricts who may dismiss reviews can refuse this. The progress comment then says
  to dismiss the approval by hand.
- The outcome ("Approved by <login> at <head>", "Already approved …", "Not approved: <reason>",
  "Dismissed N earlier approval(s) …") is added to the live progress comment and the log. A
  missing key is logged only: it is the operator's to fix, not the PR author's. Approval is best
  effort: a gh failure never fails the review, which is already posted.

**Per repository.** Each repository's switch is the first of these that is set:

1. The dashboard's Settings → Repositories switch, admin only
   (`PUT /api/settings/repositories/<owner>/<name>/auto-approve`, body `{"enabled": true|false}`,
   `null` hands it back to the config; store key `auto_approve_repositories`). The daemon reads it
   after each posted review.
2. `auto_approve.repositories` in `config/reviewer.json`: `{"owner/name": {"enabled": false}}`
   (repositories in `config.repositories` only).
3. `auto_approve.enabled`: the default for every repository, `true` when absent.

The Settings page shows each switch with its source, and says when a switch is on but no key is
set.

**The key.** GitHub has no approve-only permission. The narrowest key that can approve is a
**fine-grained personal access token** of the approver account, with:

- *Repository access*: only the reviewed repositories. For an organisation, its owner may have to
  allow fine-grained tokens and approve the request.
- *Permissions*: **Pull requests: Read and write**. *Metadata: Read* comes with it. Nothing else.

Its approval counts toward a ruleset's required reviews only when the account has write access
to the repository. Use an account that does not author the pull requests: GitHub refuses
self-approval. Set it up on the review host, as the account the daemon runs as:

```sh
rol approver set                       # prompts for the key (hidden), or reads stdin
rol approver set --token-file key.txt  # or from a file
rol approver status                    # the approver's login, each repository's access and switch
rol approver clear                     # delete the key; nothing is approved from the next review on
# a deployed tree: python3 -m code_review_service --config config/reviewer.json approver set
```

`approver set` checks the key before it saves anything. The key must be one GitHub token. It must
be fine-grained, unless `--allow-broad-token` is given. It must belong to an account other than
the account that posts the reviews (the App's bot, or without an App the host's `gh` login). It must read the pull requests of at least one review repository. For each
repository it also says whether the account has write access. The key is written to
`auto_approve.token_path` with mode 600 (relative to the config file). Without it the key is
`approver.token` next to the config file, or `~/.config/review-of-legends/approver.token` when the
config file is in an installed tree (`<tree>/config/reviewer.json`), which a deploy replaces.
`approver set` refuses a path inside the installed tree, `doctor` warns about one, and
`.gitignore` lists `approver.token`. A key file that other accounts can read, or that is not
text, is refused and reported, not used. `rol setup` offers this step after its checks, and `doctor` prints each
repository's switch and the key's state.

How the key is used: the service starts `gh` (`gh_bin`) with the key in `GH_TOKEN`, an empty
private `GH_CONFIG_DIR` and `HOME`, and only `PATH` from its own environment. The host's own `gh`
login is never read or changed. The key never reaches an agent, a prompt, a log line or a comment.

**Risk.** Anyone with write access, the author included, can dismiss a P0/P1 and so bring about the approval
(*Dismissing a P0/P1*). The agents that decide whether a review passes read the PR's title, body and diff,
which the PR's author controls, so a prompt-injected PR that passes the review is approved too.
On a public repository, keep the contributor gate on (see *Contributor gate*). Switch
auto-approve off where an approval must come from a person, and keep a ruleset that dismisses
stale approvals on new commits.

## Configure agents

Edit `config/reviewer.json`:

- Add, remove, or disable entries in `agents`: the reviewers the orchestrator **may** call. Which of
  them run on a pull request is its decision (*The orchestrator*). Eight agents ship on by default
  (correctness, regression, security, maintainability, tests, reliability, red-team, simplify);
  `server-architect` ships with `"opt_in": true`, so it can be called nowhere until a repository
  switches it on. The first paragraph of an agent's prompt tells the orchestrator what it is for.
  The id `orchestrator` is taken. Every agent
  (enabled or not) needs an `id` of 1-64 lowercase letters, digits or `-`, starting with a letter
  or digit; any other id fails at startup, because it could not take a dashboard override.
- Switch agents per repository in `repository_agents`, keyed by `owner/name`:
  `{"acme-corp/api": {"server-architect": true}}` turns the opt-in architect on for
  `acme-corp/api`, and `{"owner/name": {"red-team": false}}` turns a default agent off for one
  repository. The switch lives here, not in the reviewed repository, so a PR author cannot
  toggle reviewers on their own PR. Unknown repository or agent ids, non-boolean values, a
  repository left with fewer than 3 agents, and a `min_successful_agents` above a repository's
  selected count fail at startup (`doctor` prints the per-repository list). A switch on an agent
  that is globally `"enabled": false` is accepted and the agent runs nowhere. The model-policy
  metadata on a PR is judged on the runners that repository actually executes.
- Mark an agent `"required": true` (default `false`) when a P0/P1 it raises must block the merge.
  Required covers two failures:
  - **Run**: the orchestrator called the agent and it never finished — timeout, every model in the
    ladder exhausted, or invalid JSON. The attempt ends like a quorum failure: no review is posted, the
    attempt is recorded failed with stage `required`, and the PR progress comment names the agent and why.
  - **Verdict**: the report keeps a P0/P1 (or a priority-less high severity) that the agent raised,
    alone or with others, or that the orchestrator found itself. When the orchestrator did not call
    every required agent, or a run of one failed and was not repeated, any P0/P1 of the report counts:
    not calling the reviewer a repository relies on cannot let a blocker through. The
    service derives every agent's verdict from its findings: "patch is incorrect" exactly when it
    has a P0/P1, "patch is correct" otherwise, whatever the agent wrote in `overall_correctness`.
    A "patch is incorrect" without a P0/P1 is rewritten to "patch is correct" (and a P0/P1 under
    "patch is correct" to "patch is incorrect"), and the review body's correctness verdicts show
    what the agent wrote, e.g. *patch is correct (no P0/P1 finding; the agent wrote "patch is
    incorrect")*. On a failed verdict the review **is** posted as usual (never as `APPROVE`), with
    a line such as *Required review failed: server-architect reported a P1 finding* on the review
    and the progress comment.

  On a repository where at least one selected agent is required (config or dashboard), the
  service sets the commit status `review-of-legends/required/<base branch>` (e.g.
  `review-of-legends/required/main`) on the PR head: `pending` as soon
  as the attempt starts, `success` when the review is posted and every required agent passed,
  `failure` when a required agent failed its verdict, `error` when the review was not posted
  (a required agent did not finish, the quorum failed, the orchestrator handed in no report, or
  anything raised — the diff fetch, the clone, posting), so a re-run of a head never keeps an earlier result. The base branch is part
  of the context because two open PRs can share a head commit with different bases (different
  diffs, different verdicts) and GitHub keys a status by commit and context. To block merging,
  make the context for that branch a required status check in its branch protection (for
  `main`: `review-of-legends/required/main`). The status links the
  dashboard attempt page when `dashboard.public_url` is set (shipped:
  `https://rol.company.example`), else the PR. A status call that fails is logged and
  noted on the progress comment; it never fails or delays the review. The result of a posted
  review is kept with the commit in the ledger until GitHub has it: when it could not be set, the
  daemon sets it with a later watch, also after a restart. Repositories without a
  required agent get no required status, and a dry run makes none. Every repository also gets
  `review-of-legends/reviewed/<base branch>` (see *Commit statuses and merge rulesets*).
  `server-architect` ships required (switch it on for backend server repositories). `doctor`
  marks required agents in the per-repository list, and the PR progress table labels them
  `(required)`.
- Point `prompt_path` at any Markdown instruction file.
- Override `agent_runner.command` globally, or add a per-agent `runner` object.
- Available placeholders in runner args: `{prompt_file}`, `{work_dir}`, `{run_dir}`,
  `{artifact_dir}`, `{service_root}`, `{agent_id}`, `{repo}`, `{pr_number}`, `{head_sha}`, and
  `{mcp_config}` (the file that connects the model to the review tools; see *Review tools*).

The default runner is `code_review_service/llm_runner.py`, a stdlib-only script that POSTs
the rendered prompt to an Anthropic-Messages-compatible proxy (llmux) and writes the model's
text output to `{response_file}`:

```sh
python3 {service_root}/code_review_service/llm_runner.py \
  --prompt-file {prompt_file} --response-file {response_file} --meta-file {meta_file} \
  --base-url http://localhost:3456 \
  {model_policy_args}   # expands to: --model 'gpt-6.2-sol[1m]' --effort xhigh --fallback-model grok-4.7
```

### Model policy

Which models review, at what effort, and in what fallback order is one object,
`model_policy` in `config/reviewer.json`:

```json
"model_policy": { "model": "sol", "effort": "xhigh", "fallback_models": ["grok"] }
```

A model is an id from llmux's catalog (`gpt-6.2-sol[1m]`) or an alias that follows
llmux's model updates:

| Alias | Runs | Usable |
|---|---|---|
| `astra` | the newest `gpt-<version>-astra[1m]` | yes |
| `sol` | the newest `gpt-<version>-sol[1m]` | yes |
| `grok` | the newest `grok-<version>` | yes |
| `fable`, `opus`, `sonnet` | the newest Claude model of that family | no (Claude) |

Each attempt reads `GET /llmux/models` from the runner's `--base-url` once and replaces every
alias in the ladder, the agents' models and a retry's pinned model with the newest id of its
family (versions compare as numbers: `gpt-6.10` is newer than `gpt-6.9`). The runner gets that
id, so the `--model-ceiling` prefixes still match, and the progress comment, the review and the
dashboard name the id that ran with the alias beside it: `` `gpt-6.2-sol[1m]` (alias `sol`) ``.
When the catalog cannot be read, or has no model of an alias's family, the alias goes to llmux as
written (llmux resolves its own aliases) and the daemon logs a warning. An alias and an id it
resolves to count once in the ladder. The shipped policy is `sol` at effort xhigh, then `grok`.

The runner walks the ladder in order. A model whose usage window is used up
(llmux answers `429 rate_limit_error` with a long `Retry-After`) is skipped at once,
without the transient-error retry sleep, so the next model starts within seconds.
Transient errors (502 `proxy_error`, 5xx, timeouts) are retried per model first.

The ladder shares one wall-clock budget (`--total-budget`, 2200s shipped, below
`agent_timeout_seconds` 2300s), and while a fallback model is still untried it keeps
`--fallback-reserve` (300s) for it. While a fallback is untried a retry is skipped, its time
left to the fallback, when it would get less than `--min-attempt-seconds` (60s), less time
than the request that just failed ran, or when that request ran into the model's
`--model-ceiling` (a policy: the untried fallback is the better use of the time). llmux's codex route ends every request at about 900s (no codex reply
through llmux has taken longer than 900.3s), so the shipped `--model-ceiling gpt-=900`
marks such a cut as final: a retry would be cut at the same point. The budget fits one cut
primary, a full 900s window for the next model and the reserve (observed in production:
astra was cut twice at 900s, then `gpt-6.1-sol` got two 1s windows; it answers the same
prompt in 791s).

The policy is resolved per attempt with this precedence:

1. the model chosen on the dashboard's retry panel for that one retry (`source: request`),
2. the policy saved on the dashboard **Settings** page (`source: dashboard`, stored in
   `data/dashboard/dashboard.sqlite3`, survives restarts and deploys),
3. `model_policy` in the config (`source: config`), or the legacy `--model` argv if the
   config predates the block (`source: command`).

Claude models can never be selected: this service has no Anthropic account leg through
llmux, so the daemon, the settings API and the retry API all refuse `claude*` ids and the
`fable`, `opus` and `sonnet` aliases with that reason, and the Settings page lists them greyed
out. The catalog the page offers is llmux's own (`GET /llmux/models`), so a newly deployed
model appears without a release. Every model picker (Settings, Agents, the retry panel) opens
with the usable aliases, each naming the model it picks now (`sol → gpt-6.2-sol[1m]`), then
llmux's models by provider, then the greyed Claude aliases and the Claude models.

### Review metadata on the pull request

Every `llm_runner` invocation carrying `--meta-file` (the shipped argv does; the Codex
CLI rollback argv does not) writes `<agent>.meta.json` next to its response: the ladder, the
model that answered, the effort, token usage (input/output/cache), each attempt with
its outcome (`quota_exhausted`, `transient_error`, `succeeded`, …), the proxy's response
id and stop reason, and timings. The service publishes that record where the operator
looks:

- the **progress comment** on the PR shows the policy in effect, a Model/effort and a
  Tokens column per agent, running totals, and a collapsible "Model and usage metadata"
  block with every field above (including the fallback route, e.g.
  `gpt-6-astra[1m] ✗ quota (retry-after 3600s) → grok-4.6 ✓`);
- the **posted review** header lists the policy, the models used, the token totals and the time it
  took; its section *How long this took, and why* says where that time went (*The orchestrator*);
- the **dashboard** attempt detail shows the same per agent and per attempt.

The record never contains the API key or the prompt; filesystem paths are scrubbed from
its free-text `error` fields, and what reaches the PR is the bounded projection in
`service.llm_fields_from_meta` (model, effort, outcome, tokens, route), never the free text.

On the dashboard run view, an agent row whose route has a failed hop (or an agent that
failed outright) carries a collapsed **Why** block: for every failed hop the model, attempt,
a plain cause (out of quota, rate-limited burst, transient timeout/5xx, rejected by the
upstream, reply without JSON, …), the HTTP status, the retry-after window, and the response
text the proxy or model sent back (up to 2,000 characters; paths and credential-shaped tokens
redacted), plus the agent's own failure output. When many agents fail at once the text is
shortened, and then older failed hops are counted ("N earlier hops not shown") rather than
shown, so the rows still fit the store; at the last step each agent keeps only its newest
failed hop's model, attempt, outcome and HTTP status, and the row's own metadata (route,
summary, models, tokens) gives way before that hop does.
That text is dashboard-only: it never appears on the PR.

**Runtime dependency:** a running llmux daemon on the service host (`localhost:3456` by
default). llmux owns account selection and token refresh across its Claude/Codex/Grok
account pools, so the service no longer reads or copies any credential file. The runner is
fail-closed: if the proxy is unreachable, every retry is exhausted, or the response has no
text, it exits non-zero and the service records an agent failure (quorum still applies) —
it can never silently fall through to a direct upstream endpoint.

Model fallback runs in order: the primary `--model` first, then each `--fallback-model`
(repeatable), both taken from the model policy above. The shipped ladder is
`gpt-6-astra[1m]` at effort `xhigh`, then `grok-4.6` at the same effort, and the same
`agent_runner` block serves the review agents and the executive summary, so changing the
policy in one place changes it for every agent. Requests carry no vendor client-identity or
billing metadata: the body is the model, the token budget, the prompt, and the effort.

### Visual outline comment

Before the orchestrator starts, one agent opens the change (*Review tools*) and drafts a humanlayer `visual-pr`-style outline of the
change and posts it as a PR timeline comment: **왜 이 변경인가** (one sentence), **다이어그램** (one
Mermaid diagram of the changed behaviour, below), **리뷰어가 알아야 할 것** (1-3 bullets a reviewer
would be hurt by not knowing), and **변경 개요** — the smallest set of "show me" views that explain
the implementation (pseudocode, call/control/data flow, contract or schema changes, a shallow
annotated file tree, a component tree), `diff`-shaped when an existing shape changed. It orients a
reader; it never carries findings or a verdict, which is the reviewers' job.

- **Diagram.** The 다이어그램 section is one ```mermaid block, the way Greptile's summary draws one:
  `%%{init: {'theme': 'neutral'}}%%` then either `flowchart TD` or `sequenceDiagram` — each with its
  own syntax the prompt pins separately, never mixed:
  - `flowchart TD` (the default, unless the change is mainly an interaction over time): 4-12 nodes,
    decisions as `{...}` with `-->|예|` / `-->|아니오|` edges, every node label in double quotes, no
    HTML or backticks in a label, ASCII node ids.
  - `sequenceDiagram` (only for a change that is mainly an interaction between components over
    time): participants declared first (`participant A as "..."`), each step `A->>B: ...` (no
    quotes needed in a message), no `;` and no `#` anywhere in the diagram, ASCII node ids as above
    — never `{...}` decision nodes or `-->|...|` edges, which belong to `flowchart TD` only.

  Either way: only behaviour visible in the diff, one diagram only. A diff with no flow to draw
  (docs, config, a rename) gets `- 없음.` instead. The block passes through the markdown unwrap and
  the comment body untouched.
- **Once per PR.** The comment carrying `visual_marker` is the whole ledger: if any comment on the
  PR already contains that marker, the stage is skipped without spending an agent run. New commits
  therefore do **not** regenerate the outline. A failed attempt posts no comment, so the next review
  of that PR tries again. If listing the PR comments fails, the stage is skipped rather than risking
  a duplicate. The one exception is a **Retrigger** re-run (see *Admin dashboard*): it drafts the
  outline again and edits the service's own outline comment in place, which is how a PR reviewed
  before the diagram existed gets one.
- **Same runner and model policy as the reviewers**, so the primary → fallback ladder above applies
  unchanged, and the outline's model/tokens appear in the progress comment's metadata block and in
  the attempt's LLM record. It runs with `--output-contract markdown` (not JSON: the outline's
  nested code fences do not survive a JSON string), and a wrapping ```markdown fence, if the model
  adds one, is stripped.
- **Never blocks the review.** A timeout, a non-zero runner exit, empty output, or a failed comment
  POST is logged and the review continues; the outline plays no part in quorum or approval.
- **Config** (`config/reviewer.json`): `visual_marker`, and the `visual_outline` block with
  `enabled`, `prompt_path` (default `../agents/visual-outline.md`), optional `runner`, and
  `timeout_seconds` (falls back to `agent_timeout_seconds`). Set `visual_outline.enabled` to `false`
  — or remove the block entirely, which is the default when it is absent — to disable the stage.
- **Artifacts** land next to the agents' own, in the run's `.review-of-legends` artifact directory
  (mode `0600`): `visual-outline.prompt.md`, `.response.md`, `.meta.json`, `.stdout.txt`,
  `.stderr.txt`.
- **Per repository.** Which repositories get the outline: the admin's choice on the dashboard
  (Settings → Repositories, below), else `visual_outline.repositories` in the config
  (`{"owner/name": {"enabled": false, "ui_diff": true}}`, names must be in `repositories`), else
  `visual_outline.enabled`. The daemon reads the answer at the start of every review attempt. A
  repository switched on from the dashboard gets the outline even when the config has no
  `visual_outline` block: the shipped prompt and the reviewers' runner are the defaults.

#### UI diff (ui-diff)

For a web frontend the outline can carry a **UI diff**: before/after screenshots of the screens the
PR changed, with the changed pixels highlighted, made by
[ui-diff](https://github.com/imuratalpay/ui-diff). It is off everywhere until a repository turns
it on (`ui_diff: true` per repository, as above) and the deployment says how to start ui-diff.

- **What runs.** Beside the reviewer agents, on the review's clone: `ui-diff run --config <file>
  --base <PR base> --head <PR head>` (git worktrees of both sides, dependencies installed, both dev
  servers started, Playwright captures, pixelmatch), then `ui-diff publish --no-comment`, which
  pushes the images to the repository's own orphan branch `ui-diff-assets` and writes the comment
  markdown. The markdown becomes the **UI diff section** of the outline comment, between
  `<!-- review-of-legends:ui-diff:start -->` and `…:end -->`. Each reviewed head replaces the
  section and leaves the outline text alone; the review itself is posted first and never waits
  for it. Images link as `https://github.com/<owner>/<repo>/raw/ui-diff-assets/…`, which renders
  only for people who can read the repository; ui-diff refuses to upload to a public repository.
- **The ui-diff config.** The repository's own `ui-diff.config.json` at its root wins. Otherwise
  `visual_outline.ui_diff.configs["owner/name"]` (the same JSON) is written to the clone root, so
  its relative paths mean what they would in the repository. With neither, the section says so.
  ui-diff only finds the routes a change affects through `routes[].files`, `globalFiles` and
  file-system routing conventions; a react-router app needs `routes[].files`.
- **Credentials.** `ui-diff run` starts the PR's own code (install scripts, the dev server), so it
  gets an allowlisted environment and **no credential**: `PATH` (the configured node's directory
  first), `LANG`, `TMPDIR`, `CI=1`, a private `HOME`, `npm_config_cache` and
  `PLAYWRIGHT_BROWSERS_PATH` under `cache_dir`, the host's git config left out, plus
  `visual_outline.ui_diff.env`. Only `publish` — ui-diff's own code — gets the App's installation
  token (for `gh` and the push). It runs in a fresh temporary repository outside the clone, with a
  copy of `.ui-diff` that keeps regular files only (no symlink — `.ui-diff` itself included — FIFO or
  file over 64 MiB; at most 5000 files and 1 GiB), a fresh `HOME` with no npm user config (the run
  step's `HOME` and caches were writable by the PR's code), git hooks switched off, and the ui-diff config as read before the PR's code ran, without its `publish`
  block; remote, branch, repository and image link base
  are passed on the command line, so a repository's config cannot point the upload anywhere else
  or allow a public upload.
- **Trust.** Without `container` (below) this is the PR's code running on the review host as the
  daemon's user: it can read whatever that user can, the App key and other processes' environment
  included (the macOS sandbox below narrows files, not that). Turn the UI diff on that way only
  for private repositories whose PR authors you already trust with that host (as with a
  self-hosted CI runner); otherwise use `container`. Only a head that GitHub places in the repository itself runs (by
  repository id when GitHub sends both): a fork's PR, or one whose fork was deleted, never does.
  `once --dry-run` renders the section text-only and pushes nothing.
- **Sandbox (macOS).** With `visual_outline.ui_diff.sandbox` set, the run step runs under
  `/usr/bin/sandbox-exec` with a profile that allows everything except: reading or writing the
  `deny` paths (e.g. the daemon user's home and other tenants' trees), the GitHub App key's
  directory (resolved), `data/dashboard`, the review ledger, the review work directory (other
  reviews' clones) and the ui-diff caches (other repositories'); writing the service tree, every
  directory on the run's `PATH`, the real install
  of every program publish starts afterwards outside the sandbox (the command's interpreter and
  script, `git`, `gh`; a program inside a Homebrew `Cellar` protects the whole Homebrew prefix),
  the directory of each symlink that leads to one, and the `deny_write` paths (`~` is expanded
  in all of them, and in the App key path, before anything is resolved). Last, this review's
  clone, this run's own temp directory (ui-diff's worktrees) and this repository's own caches are
  readable and writable again; the rest of the review's run directory (the service's artifacts,
  the reviewers' prompts and answers) stays out of reach. They are checked with `lstat` first and
  granted as checked, never re-resolved: a cache directory a PR's code swapped for a symlink is
  replaced by a fresh directory, a run directory or clone that is not a plain directory fails the
  stage. The publish copy is made under `cache_dir/publish`, which the run step can neither read
  nor write. Every entry the kernel looks up on the way to a protected or denied path, to a
  program publish runs, to a `PATH` entry or to the App key is pinned (no rename, no replacement
  by a symlink): each unresolved directory, each symlink followed one hop at a time, each link
  inside a link's target, and each directory of the final path; so are the granted roots. Such
  an entry inside a granted place fails the stage. Without a sandbox the cache directories are
  used as configured (a cache symlinked to preinstalled browsers stays). Beyond files, the profile refuses launchd job creation, LaunchServices opens,
  AppleEvents, the keychain service, `proc_info` looks into other processes, and
  `osascript`/`automator`/`shortcuts`/`open`; a program the PR's own code builds to send AppleEvents still needs macOS
  Automation consent, which a headless review daemon does not hold. Publish also runs sandboxed,
  with the secret paths unreadable (its own copy under `cache_dir/publish` excepted), so a report
  the PR's code tampered with cannot make it upload the App key: under a sandbox the caches are kept per
  repository (`cache_dir/repositories/<owner>/<name>`), so one repository's PR code cannot plant
  a package or a browser build another repository's run picks up. A protected program inside one
  of those two writable places fails the stage instead of running unprotected. Publish holds the
  token in its environment, which macOS does not show to other processes, and only runs after the
  run step's processes were swept, inside the same slot. Set
  it on any host where a PR author must not reach other credentials. A configured sandbox fails
  closed: without `sandbox-exec` the PR's code is not run and the section says why. The work
  directory and `cache_dir` must not sit under a `deny` path. This is an allow-default profile
  that closes the paths and services above, not a full jail. **It does not hide other processes'
  arguments and environment:** macOS gives those to any process of the same user (`sysctl
  KERN_PROCARGS2`) and the sandbox has no rule for it. On a host where processes of the daemon's
  user carry secrets in their environment (other services' tokens and keys), the PR's code can
  read them: run the daemon as a user whose processes hold none, or keep the UI diff off there.
- **Container (Docker, recommended).** With `visual_outline.ui_diff.container` set, the run step
  happens in a fresh Docker container per run instead of on the host: `docker create` (no host
  path mounted, the Docker socket never, `--cap-drop ALL`, `--security-opt no-new-privileges`, a
  PID limit, optional `memory`/`cpus`, and one Docker volume per repository at `/cache` for its
  npm cache and `HOME`), `docker cp` of the clone's contents to `/work/source` (symlinks copied as
  links), `docker start -a`, then `docker cp` of `/work/source/.ui-diff` back as a tar stream, of
  which only regular files under `.ui-diff` are written on the host (links, devices, absolute names
  and `..` dropped, the publish size caps applied); `docker rm -f` removes the container whatever
  happened, a timeout or a cancel included. The PR's code then sees none of the host's files or
  processes. It still has the network (the install needs it), which on Docker Desktop includes
  the host's own ports through `host.docker.internal`. Publish runs on the host as before (under
  the publish profile when `sandbox` is also set). The image is built from
  `container/ui-diff/Dockerfile` (Playwright's browsers, git, CJK fonts and ui-diff at a pinned
  commit): `docker build -t rol-ui-diff:<commit> container/ui-diff`. Keys: `image` (required),
  `docker` (the CLI, default `docker` on `PATH`; on macOS usually
  `/Applications/Docker.app/Contents/Resources/bin/docker`), `command` (in the image, default
  `["node", "/opt/ui-diff/skills/ui-diff/bin/ui-diff.mjs"]`), `memory`, `cpus`, `shm_size`
  (Chromium's `/dev/shm`, default `1g`; Docker's 64 MB fails long screenshots), `pids_limit`
  (default 4096). The host-side `command` is still needed: publish runs it.
- **Pushing needs Contents: write.** The default App has Contents: read; without write, the push is
  refused (ui-diff exits 3) and the section is posted text-only (changed captures, percentages,
  summary) with a note saying why. `upload: false` posts text-only on purpose.
- **Processes.** ui-diff starts installs and dev servers detached, in their own process groups.
  Each run gets a private `TMPDIR` (ui-diff's worktrees land in it). While it runs the daemon
  records every descendant's group every 2 seconds; when it ends, those groups, ui-diff's own
  group and the group of every process still working under that temp directory (`lsof`) get
  SIGKILL, so a dev server it left behind does not outlive the run. The clone itself is never a
  sweep root: the reviewer agents work in it at the same time. A run past its
  timeout gets SIGTERM first (ui-diff stops its own servers), then SIGKILL. A review that cannot
  wait any longer (past `timeout_seconds` + 2 × `publish_timeout_seconds` and a slot wait) stops the
  UI diff the same way before it removes the clone.
- **Failures** — no config, a dev server that never answers, a timeout — post a one-line ⚠️
  section instead; nothing here
  touches the review, quorum or approval. When the outline agent produced nothing, the UI diff is
  posted on a marker comment marked `<!-- review-of-legends:outline-pending -->`, which does not
  count as an outline, so the next review still drafts one.
- **Config** (`visual_outline.ui_diff`): `command` (argv that starts ui-diff, e.g.
  `["/opt/homebrew/bin/node", "/opt/ui-diff/skills/ui-diff/bin/ui-diff.mjs"]`; without it the UI
  diff never runs), `configs`, `env`, `cache_dir` (default `../data/ui-diff`, relative to the
  config), `timeout_seconds` (run, default 1500), `publish_timeout_seconds` (default 300),
  `max_concurrent` (ui-diff runs at once across reviews, default 1; a change takes effect after a
  restart), `assets_branch` (default
  `ui-diff-assets`), `upload` (default `true`), `sandbox` (`{"deny": [...], "deny_write": [...]}`,
  absolute paths; see above), `container` (see above).
- **Install** ui-diff once on the host, at a pinned commit, outside the deployed tree:
  `git clone https://github.com/imuratalpay/ui-diff.git /opt/ui-diff && git -C /opt/ui-diff checkout
  --detach <commit>`, then with the same `HOME`/`npm_config_cache`/`PLAYWRIGHT_BROWSERS_PATH` as
  above: `npm --prefix /opt/ui-diff/skills/ui-diff install`, `npm --prefix … run build`,
  `npx --prefix /opt/ui-diff/skills/ui-diff playwright install chromium`. Node 20.10+.
- **Artifacts:** `ui-diff.run.stdout.txt` / `.stderr.txt`, `ui-diff.publish.*`, `ui-diff.comment.md`
  and `ui-diff.report.json` next to the outline's.

### Agent isolation

PR titles, bodies, and diffs are attacker-controlled. To make prompt-injection less useful:

- The service runs each agent with a tight environment: only
  `agent_runner.env_allowlist` (default: `PATH`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`) is
  inherited. Tokens like `OPENAI_API_KEY`, `GH_TOKEN`, `GITHUB_TOKEN`, and AWS credentials
  are **not** passed through and would have to be allow-listed explicitly.
- `HOME` and `CODEX_HOME` are redirected to private subdirectories of the PR's run dir.
  With the default llmux runner no credential file is copied at all (the proxy holds the
  accounts); when the runner command is `codex`, only the operator's
  `~/.codex/auth.json` is copied (not symlinked) into the isolated `CODEX_HOME`. Set
  `agent_runner.isolate_home` to `false` to opt out.
- The default llmux runner makes two kinds of requests: to the configured `--base-url`, and to the
  review's own tool server on this host. It executes nothing from the PR checkout, and the tools only
  read git objects (*Review tools*), so a model is read-only toward the repository by construction.
  Each model run has a token of its own; only the orchestrator's can call reviewers and hand in the
  report, and every token dies with its run. A reviewer's answer reaches the orchestrator as data, and
  the report passes the checks in *The orchestrator* whatever a pull request told the model.
  Repository `./rules/**/*.md` files are
  still used because the service reads them from the clone and injects them into the
  prompt explicitly.
- Review prompts, agent responses, and stdout/stderr captures are written with mode `0600`.

These mitigations narrow the blast radius but are not a full sandbox. For repositories that
accept untrusted PRs, run the service under a dedicated low-privilege macOS account whose
Codex credential is scoped to a separate billing/budget envelope.

### State recovery

`state.json` is the daemon's idempotency ledger. If it is corrupt at startup the daemon
moves it to `state.json.corrupt-<UTC-timestamp>` and exits with an error rather than
silently re-baselining open PRs. To recover, inspect the backup, either restore it from a
known-good copy or delete the active state file to force a fresh baseline cycle.

Each agent must return JSON:

```json
{
  "summary": "short summary",
  "findings": [
    {
      "path": "relative/file",
      "line": 10,
      "severity": "high",
      "priority": 1,
      "title": "short title",
      "body": "actionable review comment",
      "confidence": 0.85
    }
  ],
  "overall_correctness": "patch is correct",
  "overall_explanation": "No blocking correctness issues were found.",
  "overall_confidence_score": 0.8
}
```

The parser also accepts Soma/Codex-style findings with `confidence_score` and
`code_location.absolute_file_path` plus `line_range.start`.

## Disk: what a review leaves behind

Each review clones the PR into `work_dir/runs/<run>/source` (hundreds of MB for a large repo).
That clone is deleted when the review ends — posted, quorum failure, or any exception on any
stage — leaving only the small `.review-of-legends/` artifacts (prompts, responses, meta) for
inspection. While no review is in flight — when the daemon starts, when it resumes from a pause,
and at the start of every `once` — `work_dir/runs` is swept: any
leftover clone (from a crash, a kill, or a deploy mid-review) is removed, and run directories
older than `run_dir_retention_days` (default 14; `0` disables) are deleted whole. While reviews
run, the daemon only prunes: at most once an hour it deletes whole run directories past the
retention age, never strips a clone, and never touches a run directory of a PR in flight. The
same hourly prune deletes, whatever their age, the run directories of a PR that a successful
listing of its repository stopped showing (merged or closed), every head of it: only those whose
`.review-of-legends/repository` names that repository (run directory names carry just the number
and head, which two repositories can share). A run directory from before that file existed, or of
a PR that closed while the daemon was down, waits for its retention age. A clone that fails is removed at once and the log says so. With
`sweep_legacy_work_dir: true` (set in the deployed config) the sweep also covers the pre-service-local default
`~/.local/share/review-of-legends/runs`, which earlier deployments wrote to; it is an explicit migration switch because
another configuration may still own that directory. Set
`cleanup_run_dir` to `false` only for a debugging session; it is the one way to keep a clone, and it also
stops the sweep from stripping clones and the prune from deleting closed PRs' run directories
(retention pruning still applies). A failed `state.json` write removes its temp file. A run dir the sweep cannot
read or delete is logged and skipped; it never stops the rest of the sweep.

## Posting as a GitHub App

By default the daemon talks to GitHub with the host's `gh` login. With a `github_app` block in
`config/reviewer.json`, every GitHub API call it makes (PR reads, the review and its line comments,
the progress, visual-outline and executive-summary comments, the `review-of-legends/reviewed/<base>`
and `review-of-legends/required/<base>` commit statuses) goes out as the App's installation, so it shows up as the bot (for example
`review-of-legends[bot]`) instead of a person's account:

```json
"github_app": {
  "app_id": 123456,
  "installation_id": 7890123,
  "private_key_path": "~/.config/review-of-legends/github-app.pem",
  "bot_login": "review-of-legends[bot]"
}
```

- Repository permissions the App needs: Contents read, Metadata read, Pull requests read and
  write, Issues read and write, Commit statuses read and write. Contents read and write is needed
  only for the bot to resolve its own fixed threads (`resolve_outdated_threads`) and to open the
  contributor-pledge pull request (*Contributor gate*); with Contents read it lists threads for
  people instead and asks a maintainer to add a pledged login. Actions read and write lets the
  contributor gate approve an approved author's waiting fork CI runs (`rol setup` asks for it). Contents write also lets the App's key push to every repository
  the App is installed on, so weigh that before granting it. Install it on every configured
  repository. No webhook: the daemon watches the PR lists and the PR comments (see *Scheduling* and
  *Talking to the bot*).
- Keep the private key (the `.pem` GitHub generates) outside the repository and the deployed
  tree, readable only by the service user (`chmod 600`). `private_key_path` may use `~`; a relative
  path is resolved against the config file's directory. A missing key file stops the service at
  config load with the path (never the key) in the error, and every process that loads the config
  (daemon, dashboard, the deploy's `doctor`) checks it, so put the key on the host before the
  config change deploys.
- `bot_login` is the App's login: its slug followed by `[bot]`. An installation token cannot ask
  GitHub who it is, so this value is how the service finds its own progress and summary comments.
- The daemon signs a short-lived JWT with `openssl` (the macOS system one is enough) and exchanges
  it for an installation token, which lives one hour; the token is cached and replaced five minutes
  before it expires. Tokens and JWTs are never logged or put in errors.
- Cloning the PR source still uses the host's `gh` login, so that account keeps needing read access.
  The dashboard's retry check, which only reads the PR, also stays on the `gh` login.
- `code-review-service doctor` prints `github app: id …, installation …, posts as …` and mints a
  token (`github app token: ok`, or `FAILED (reason)` with a non-zero exit, which fails deploy
  verification).
- Comments made earlier by the previous identity are not edited or removed. On an open PR the next
  review posts a new progress and summary comment as the bot and updates those from then on; the
  visual outline is once per PR, so a PR that already has one keeps the old one (a Retrigger re-run
  posts a fresh outline as the bot, since the old identity's comment is not the bot's to edit).

## Talking to the bot

PR authors can set their own options and send feedback by writing `@review-of-legends` in a pull
request comment, either a timeline comment or a review (line) comment.

**Why GitHub does not notify the bot.** No GitHub user is called `review-of-legends` (the App posts
as `review-of-legends[bot]`), so the mention links to nobody, GitHub does not offer it in
autocomplete, and GitHub does not deliver mentions to an App's bot. The App also subscribes to no
webhook events. So the daemon reads the comments itself: after the PR listings (every
`watch_interval_seconds`, 20 s) it asks GitHub for each review repository's PR comments updated
since its cursor (`GET /repos/{repo}/issues/comments` and `/pulls/comments`, `sort=updated`,
oldest first, conditional, so a quiet repository costs two `304`s). `since` is inclusive, so the
listing follows the next page while a page holds only the cursor's own second: any number of
comments updated in one second is read through. Such a listing is read twice and used only when
the second read starts with every comment of the first, in order (offset pages shift if one is
edited in between). Typing the mention is enough.
In normal operation (no backlog of commands, no rate limiting, the dashboard store available) the
answer comes within a watch; otherwise the command waits, in order, for a later one (see *Limits*).

**Commands** (a comment that starts with the mention; the command is the rest of that first line;
case does not matter, `[bot]` may follow the name):

| Command | What it does |
|---|---|
| `@review-of-legends lang <code>` | Reviews of **your** pull requests are written in that language. A code is 2-3 letters, optionally `-` and a 2-8 character region or script (`ko`, `en`, `ja`, `zh`, `zh-tw`, `pt-br`); `korean`/`한국어`/`kr`, `english`/`영어`, `japanese`/`일본어` and `chinese`/`중국어` work too. Stored lowercase, per GitHub login. |
| `@review-of-legends lang off` | Clears it (`lang default` and `lang reset` too); reviews go back to the service default. |
| `@review-of-legends lang` | Replies with your current language. An invalid code replies with the accepted forms and changes nothing. |
| `@review-of-legends notify` | Replies with how you are told that a review is done. `notify slack`, `notify github`, `notify slack github` and `notify off` choose the channel; `notify start on` / `start off` adds or removes the message at the start. See *Notifications*. |
| `@review-of-legends settings` | Replies with your settings and this list (`help`, `config`, or the mention alone, too). |
| `@review-of-legends review` | A fresh review of this PR's current commit, **PR author only, once per head**. `rereview` and `retrigger` are aliases; the first word is case-insensitive. |
| `@review-of-legends verify <code>` | Contributor gate: binds your GitHub login to the email you signed in to the dashboard with (the code is on its **Contributor** page, `#contributor`). See *Contributor gate*; *Notifications* use the link too, also without a gate. |
| `@review-of-legends I have read the Contributor Pledge and I agree to it.` | Contributor gate: signs `.github/CONTRIBUTOR_PLEDGE.md` (PR author only); the bot opens the pull request that adds you to `.github/APPROVED_CONTRIBUTORS`. See *Contributor gate*. |
| `@review-of-legends <anything else>` | Feedback to the maintainers: the text from the mention to the end of the comment (up to 4,000 characters), with the repository, PR and comment link. |

- **Author rereviews.** The bot reads the live PR and compares the commenter's GitHub login
  with its author's, case-insensitively. Closed, merged or draft PRs, queued or running reviews,
  heads without a completed review, and unknown review-posting outcomes are refused with a reason.
  An accepted comment queues all reviewers for the live head, attributed as `github:<login>`
  in the dashboard. Each head permits one comment-requested rereview, even if that request later
  fails; push a commit or ask a maintainer after using it. Maintainers with dashboard admin access
  can use the **Retrigger** badge on the review without this per-head limit. The comment's
  `updated_at` (or `created_at`) is saved so execution refuses if another review was recorded
  after the author asked. A review of the head recorded as completed at or after the comment —
  in the dashboard or the review ledger — already answers it: the reply says so, and nothing is
  queued or counted against the head's one request.
  A failed GitHub read leaves the comment unread for the next watch.
- **What counts.** A comment whose first non-blank line starts with the mention (indented at most
  3 spaces), on a pull request (not a plain issue), by a person (never the bot itself or any bot
  account): one command per comment. CommonMark makes that first line plain text whatever follows,
  so no Markdown is parsed: a mention in code, a quote, a list or the middle of a comment is never
  a command, and quoting the welcome comment or pasting an example never triggers anything. A
  comment anyone but its author ever edited is never a command: GitHub keeps a comment's author
  when a collaborator edits it, so before answering, the daemon reads the comment from GraphQL
  (body, author, `updatedAt` and `userContentEdits`, one query per command). If that copy is not
  the comment as listed, the command waits for the next listing; if another account ever edited
  it, it is passed over; the author's own edits are fine. A command is answered once, when first read; editing
  it later does nothing. Comments written before the daemon first watched a repository are not
  answered: the cursor starts at GitHub's clock (the `Date` of the PR listing; a start whose save
  failed keeps that time). One exception: without that clock the cursor starts 120 s
  before the daemon's (so a daemon clock that runs ahead takes no new comment for history), and a
  command written in those 120 s before the first watch is answered, once.
- **Acknowledgement.** Every command gets a 👍 reaction and a short reply: a new PR comment that
  @-mentions the commenter and quotes the command, or, for a review comment, a reply in its
  thread (under the thread's first comment: GitHub takes no reply to a reply). Replies are in
  Korean or English: the commenter's language when it is `ko` or `en`, English for any other
  language, and `mentions.default_reply_language` (default `ko`) when none is set. A reaction or
  reply that fails is logged and not retried.
- **Order, and what a failure costs.** A command is recorded in the store, then the cursor is
  saved in `state.json`, then the reaction and the reply go out. When the cursor cannot be saved
  nothing is posted and the comment is applied again on the next watch, which changes nothing
  twice (a language is set to the same value; feedback is one row per comment; a rereview returns
  the request already queued for that comment). A daemon that
  stops between the save and the reply loses that reaction and reply: an acknowledgement is sent
  at most once, never twice.
- **One order.** Both kinds of comment are answered in one order, oldest `updated_at` first, so
  a `lang` in a review thread and a newer one in the timeline end with the newer. A repository's
  commands wait while either of its listings fails. Across repositories the store keeps the
  newest: a language command older than the one the setting came from (its comment's
  `updated_at`; within one second, the comment's identity decides, so a replay never undoes a later
  command) changes nothing, and its reply names the language that stands.
- **Limits.** The cursor of a repository seen for the first time starts at GitHub's clock as
  of that watch's PR listing (kept while the executor lock is busy or the save fails). A command
  costs two content POSTs (the reaction and the reply), like a reviewed status. A `review`
  command also costs one live PR GET, tracked by the client's read limit rather than
  the content-POST budget. Per watch,
  statuses get 18 of the 20 POSTs, and commands what is left, at most 10 and always at least one; the rest wait for the next watch, in order. The repositories take turns
  going first, one turn per mention phase run. A watch whose PR listing was refused for the rate limit reads no comments; a
  reviewed-status POST refused for it also ends the watch, slows the next ones, and holds every
  command until `poll_interval_seconds` have passed. A
  rate-limit refusal (`429`, or a `403` that says so) of a comment listing, a live PR read, a reaction or a reply
  ends that watch's mention work and slows the next watches, as for the PR listing; a command
  whose acknowledgement was refused stays answered (it is not applied again). While the dashboard
  store is unavailable no comment is read and the cursors stay where they are, so nothing is
  lost; a command the store refuses to record is read again on the next watch, and nothing is
  posted for it until it is.
- **Where it is kept.** The cursors live in `state.json` per repository and comment kind: the
  newest `updated_at` read, the ids read in that very second with a hash of what each said then
  (`since` is inclusive, and an edit within that second keeps its `updated_at`), and the id of
  every command answered or passed over, for good (commands are rare; the comments read for
  nothing are not kept). The settings and feedback live in the dashboard store (`pr_authors`, `feedback`, one row per
  comment; the newest 2,000 feedback rows are kept).
  Author rereviews have a durable `author_review_requests` receipt keyed by the comment's
  `source_key`, with a unique repository/PR/head constraint. The receipt and retry queue row
  are inserted in the same transaction: concurrent requests cannot spend the allowance twice,
  and replay after a cursor-save failure or restart returns the original request. Receipts
  survive completion, and badge requests do not consume them.

**The language effect.** At the start of each review the PR author's language is read from the
store. When one is set, the visual outline, every reviewer agent and the executive summary are
asked to write every human-readable sentence (summaries, finding titles and bodies, verdicts,
outline text) in it, keeping code, identifiers, paths, commands, JSON keys and the format's fixed
values (`patch is correct` / `patch is incorrect`, severity, priority, scores) unchanged; the
posted review header gains `Language: <code> (set by @<login>)`. Headings the service itself
writes stay as they are. A store that cannot be read means the default language (logged), never
a skipped review.

**The welcome comment.** The first time the service reviews a pull request (first review or an
update) by an author who has not been welcomed, it posts one comment (marker
`<!-- review-of-legends-welcome -->`) explaining what the bot does, the `reviewed` and `required`
checks, and every command above, in the author's language when it is `ko` or `en`, otherwise
the default reply language. It is recorded only after the post succeeds, so a failed post is
tried again on the author's next reviewed pull request; a welcome the service already posted on
that pull request (one with the marker, written by the service's own account; a pasted copy
does not count) is recorded instead of posted again. One that went up but could not be recorded
is recorded on the author's next reviewed pull request, not posted again, and one whose POST
answer was lost (a timeout) is looked for on its pull request first (10 minutes after the attempt,
so GitHub has settled) and posted again only if it is not there (both until the daemon restarts; while 200 wait to be recorded, no new welcome is
posted). Bots get none, and nothing is posted while
the store cannot be read (it could not be recorded). The feature is new to everyone, so
**existing authors get it too, once, on their next reviewed pull request.**

**Where feedback shows up.** The dashboard's Settings page lists, read-only for every signed-in
account, the PR authors with a language or a welcome (up to 20 pages of 200; a note says when
there are more) and the feedback, newest first, each linked to its comment (`GET /api/authors`,
`GET /api/feedback`). Feedback is paged by row id, not by offset: `before_id=N` returns the rows
below `N`, newest first, and `after_id=N` the rows right above it, oldest first, each up to
`limit` (default 50, at most 200) with `has_more` for that direction. Ids only grow, so feedback
that arrives while pages load never shifts a page: "Show older feedback" asks below the oldest
row shown, and a live refresh (an event, a resync, Reload) asks above the newest one and follows
`has_more`, so new feedback joins the list without dropping, skipping or repeating a row. A
refresh that cannot catch up within 10 pages starts again from the newest page and says so on
the page; "Show older feedback" reads back from there. Nothing there changes
them: authors change their own settings by commenting on GitHub. The event stream announces a
change with the login and row id only, never the text.

**Config** (`config/reviewer.json`): `mentions.default_reply_language`, `"ko"` (default) or
`"en"`: the language of replies and of the welcome comment for someone who has not set one.
Any other value fails at config load.

## Notifications

**In short:** when the review of a pull request is done, the person it belongs to gets a message: the
result, how long it took and why, and a link. Each person chooses the channel.

**Channels.** A Slack direct message, or a comment on the pull request that mentions the person, so
that GitHub notifies them the way they set it up there (e-mail, phone). A newer mention of the same
person replaces the older one. Somebody who never chose gets a Slack message once their Slack account
can be found, else nothing.

**Events.** *done* and *failed* by default, *started* (with the expected finish) on request. *Failed*
is sent when the service does not review that commit again by itself, with the reason in a few words;
the error itself stays on the dashboard. When GitHub did not confirm the review, the message says that.

**How a person sets it.** `@review-of-legends notify ...` in a comment (*Talking to the bot*), or the
**Notifications** page of the dashboard, which can also send a test message. Whatever was said last
counts, for channels and events separately. Nobody else can change it, an admin included; an admin sees
how everybody is told and what became of the last message, without the addresses.

**Whose pull request it is.** The author's. When a bot account opened it: the assignees and the
co-authors of the commits under review, else the people `bot_authors` names for that bot. An address in a
`Co-Authored-By` trailer is no proof of anything. It counts only when it belongs to a person known here.

**Who may read it.** Before a Slack message goes out, the service asks GitHub whether this account can read
the repository now, whatever it was when the review ran. Somebody who lost their access gets nothing, and
nobody else is told in their place. A mention names the account as it is called at that moment.

**How a Slack account is found.** By the address the person signed in to the dashboard with, once it is
linked to their GitHub account with a one-time code (`#contributor`, then `@review-of-legends verify <code>`),
or by what `people` in the config says about them. Everything here belongs to the number GitHub gives an
account, not to its name: somebody who takes over a login gets none of its messages, choices or history. An
account linked before the service kept that number has to be linked once more.

**Setting up Slack.** Create a Slack app with a bot user and the bot scopes `chat:write`,
`users:read` and `users:read.email`, install it to the workspace, and save its bot token (`xoxb-...`)
in a file only the service's account can read:

```sh
install -m 600 /dev/null ~/.config/review-of-legends/slack.token
pbpaste > ~/.config/review-of-legends/slack.token   # the token is on the clipboard
```

Then name the file in `config/reviewer.json`; the daemon reads both again by itself:

```json
"notifications": {"slack": {"token_file": "slack.token"}}
```

`notifications` in `config/reviewer.json` (absent: on, without Slack):

- `enabled` (default `true`).
- `slack.token_file` — relative to the config file itself, also when that is reached through a link. A file
  other accounts can read is not used, nor is a link: replace the file to change the token. A UI diff in the
  sandbox cannot read it.
- `people` — `[{"github", "id", "emails", "slack", "channels", "events"}]`, all but `github` and `id` optional.
  `id` is the number of the account: `gh api users/<login> --jq .id`. They say where to reach
  somebody who has not linked their account, and what they get until they choose themselves. `emails` are the
  person's own: whoever signs in to the dashboard with one can choose for this account.
- `bot_authors` — `{"<bot login>": ["<github login>", ...]}`, the last resort described above; each of them is
  listed in `people`.

**Delivery.** A message is stored with the attempt and sent by a thread of the daemon (`once` sends its own
after the cycle), at most once per attempt, person, event and channel, also across a restart: one whose
outcome is unknown is not sent again. Right before it goes out, everything is asked again: whether the
person still wants it, on that channel, whether a newer review of the pull request has a result already, and
for a start message whether the review still runs. When Slack or GitHub ask to wait, that channel rests for
as long as they said. What could not be sent for another reason is tried up to five times. After six hours a
message is dropped as old news. At most three mentions are written in one round, so that the reviews keep their
share of GitHub's limits. A paused service goes on sending while its last reviews finish, and sends the rest after
the pause. Sending never delays or fails a review.
This needs the dashboard store (`dashboard.enabled`).

## Contributor gate

On a public repository anyone can open a pull request. With `contributor_gate.enabled`, the daemon reviews a pull request, and approves its waiting fork CI runs, only when its author is an **approved contributor**. The list lives in the repository itself, in the format [herdr](https://github.com/herdrdev/herdr) uses.

```json
"contributor_gate": {
  "enabled": true,
  "trusted_email_domains": ["example.com"],
  "trusted_bots": ["dependabot[bot]", "renovate[bot]", "github-actions[bot]"],
  "approved_logins": [],
  "approve_fork_ci": true,
  "open_pledge_pull_request": true
}
```

Add `"repositories": ["owner/name"]` to gate only those repositories. Without it, the gate covers every review repository; an empty list gates none, and `doctor` says so.

**Who is approved.** The author of a pull request is approved when any of these holds:

- They have write or admin permission on the repository. This is GitHub's base permission, so maintain and a custom role built on write count too.
- Their login is listed in `.github/APPROVED_CONTRIBUTORS` on the default branch. The format is one login per line; `#` starts a comment.
- They proved an email at a trusted domain. A trusted domain is either a `*@example.com` line in that file or an entry in `trusted_email_domains`. Write an internationalized domain in its punycode form (`*@xn--e1afmkfd.xn--p1ai`).
- They are one of `trusted_bots`, or one of `approved_logins`. `approved_logins` approves a login in every gated repository, for private repositories that carry no list file. Put the bot accounts of your own GitHub Apps that open pull requests in `trusted_bots` (`name[bot]`); a bot is never a collaborator, so without a line it is gated.

Unlike herdr, there is no `.github/MAINTAINERS`: write access already approves.

**What an unapproved author sees.**

- The pull request is not reviewed. Its fork CI stays waiting for approval.
- It gets one comment (marker `review-of-legends-contributor-gate`) that lists the ways in.
- The daemon checks the pull request again on every watch. Reading the list costs a conditional request (a `304` when nothing changed).
- When the author becomes approved, the comment says so and the review starts. At most three gate comment writes are tried per watch, failed ones included, the least recently tried first; one that has to wait is written on a later watch, also after the head was reviewed.
- `@review-of-legends review` from an unapproved author is refused with the same pointer.

**Domain verification.** A commit email is never evidence: anyone can put any address in a commit.

1. The contributor signs in to the dashboard with Google. The sign-in rules are those of *Admin dashboard*: a verified email, and a Workspace `hd` claim that matches a viewer domain.
2. On the **Contributor** page they enter their GitHub login and get a one-time code **for that login**. A code lives 1 hour and is stored hashed. It works only in a comment by that login, so a code read off a public comment is worthless to anyone else.
3. They comment `@review-of-legends verify <code>` on their pull request.
4. The daemon binds the account to the signed-in email, and replies. The binding is to the login and to GitHub's immutable user id, so a renamed or reassigned login does not inherit it. If GitHub fails before the code is used, the code stays valid for the retry; the same comment handled again within a day gets the same answer, while another comment with a used code is refused.

From then on, any pull request by that login passes the gate when the email's domain is trusted. Removing the domain line removes the trust; the binding alone approves nothing.

**Contributor pledge.**

1. The repository carries `.github/CONTRIBUTOR_PLEDGE.md`.
2. The author comments `@review-of-legends I have read the Contributor Pledge and I agree to it.` on their pull request. Case, extra spaces and the final period do not matter.
3. The daemon records the signature in the history store: login, user id, comment link, time, and the pledge file's blob SHA.
4. It opens a pull request that adds the login to `APPROVED_CONTRIBUTORS`, with the record in its body. Its one commit is built on the default branch as it is at that moment.
5. Merging that pull request is the maintainer's acceptance. Closing it declines.

When two contributors sign before either pull request is merged, both add a line at the end of the list, so merging one puts the other in conflict. Signing again (the same comment, once more) rebuilds the open pull request on the current default branch. Only a moved default branch rebuilds it: signing again from another pull request keeps its line and its head, so it cannot be used to start CI runs on the onboarding pull request. A branch left from a declined pull request is rebuilt the same way on the next signature.

Opening the pull request needs Contents write. Without it, the reply asks a maintainer to add the line, and the signature is still recorded.

**Fork CI.** Set the repository's Actions setting *Approval for running fork pull request workflows from contributors* to **Require approval for all external contributors**. For an approved author, the daemon then approves the pull request's waiting runs (`POST /repos/{repo}/actions/runs/{id}/approve`): only runs of its head commit from its own fork and branch. Another pull request at the same commit is not covered. It tries each head on every watch for 30 minutes, counted from when it first sees the author approved, independently of the review: workflows start at different times, and a pledge accepted hours later still gets its CI approved. While approval backs off after a refusal, that time does not count, and a watch whose Actions call fails (an outage) starts the 30 minutes again. A run deleted between listing and approval is skipped. Pull requests that share a fork, branch and commit (into different base branches, say) are approved together, only when every one of their authors is approved: GitHub cannot tell their runs apart. Drafts count among them: a draft gets no CI approval of its own, but an unapproved author's draft on the same fork, branch and commit keeps the shared runs waiting. A run GitHub links to pull requests is approved only when every one it names, closed ones too, has an approved author. GitHub often leaves a fork run without its pull request; such a run is approved only when every pull request ever opened from that fork branch at that commit, closed ones too, has an approved author (read from GitHub, up to 1,000; with more, the run waits). A run held back for another pull request's author (an open one, a draft opened later, or a closed one) does not use up the 30 minutes, so that author's later acceptance still counts. A run approved once is not approved again for another pull request sharing it, and a run someone else approved meanwhile is no refusal. This needs the App's **Actions: read and write** permission. Without it the runs wait for a person, and `doctor` says so.

## Commands

```sh
./bin/code-review-service doctor
./bin/code-review-service approver status   # set | status | clear: the auto-approve key (see Auto-approve)
./bin/code-review-service once --dry-run
./bin/code-review-service once --repo 2lab-ai/review-of-legends --dry-run
./bin/code-review-service once --pr 123 --force
./service status
./service logs all 100
./service logs follow
./service dashboard verify
./install.sh
./uninstall.sh
```

## Admin dashboard

The admin dashboard (Google-authenticated run queue, retry dispatch, live event stream, llmux
usage) is part of this repository and part of every deployment.

**Roles.** The address in `ROL_DASHBOARD_OWNER` (see *Deployment settings*) is the owner and always admin: retries, the model policy, review agent
prompts and required flags, and per-account llmux usage. The owner can grant the same admin rights to
other addresses on the Settings page (see *Admins granted on the dashboard* below). Any other Google
account whose verified email
domain **and** Workspace `hd` claim are one of `ROL_DASHBOARD_VIEWER_DOMAINS` signs in as a **viewer**: the queue,
attempt detail, the live stream, the policy in effect and the review agents' prompts are readable; every mutation and `/api/usage` answer 403. Every other account
is refused at sign-in. It runs as a **second launchd
job** (label `ROL_DASHBOARD_LABEL`, default `ai.2lab.review-of-legends.dashboard`), because the web tier needs
Starlette/Uvicorn/Authlib while the review daemon stays stdlib-only on `/usr/bin/python3`:

- Runtime: a per-version virtualenv at `$HOME/review-of-legends/venvs/<VERSION>`, built
  from the newest Homebrew Python >= 3.10 found on the host and `requirements-dashboard.txt`
  (pinned; the workflow refuses unpinned lines). A re-run of an already tagged commit deploys the
  same version and so reuses its venv. The venv lives **outside** the deployed tree
  because `rsync --delete` would otherwise wipe it mid-deploy. Old version venvs are rollback
  runtimes: once the new job is confirmed running, the installer keeps the venv it just
  installed, the one the job ran before this deploy (its plist, the program launchd had loaded, and
  the venv the last confirmed-running install recorded in `venvs/.last-running`), and the newest 5
  others; when neither launchd nor that record says what ran before, it removes none that deploy
  (`VENV_KEEP_PREVIOUS`), and removes the rest (without this they pile up, one per deploy). A failed or unconfirmed deploy removes none; a venv that cannot be removed is
  logged and never fails the deploy; only directories holding a `pyvenv.cfg` are candidates (symlinks,
  files and other directories under the venv root are never touched), and a reused venv counts as recent.
- Bind: `127.0.0.1:8840` only; public access is `ROL_DASHBOARD_PUBLIC_URL` through
  a reverse proxy you run. Nothing binds a public interface.
- Settings: `$HOME/review-of-legends/dashboard-secrets.json`, mode `0600`, **outside** the rsynced
  tree and never committed. The installer only writes the non-secret `public_url` (always the
  canonical origin, which the web tier requires) and `config_path`, plus a one-time random
  `session_secret` that signs this deployment's own cookies. Google and llmux credentials are
  operator-provisioned; the installer never invents, prints, or rewrites them.
- Until a Google client and llmux admin key are provisioned the web app cannot boot, so the
  deploy fails with the missing **non-secret setting names** (secret names are withheld, values
  never appear). To ship the dashboard before that provisioning, run
  `./service.sh install --allow-unconfigured` or set `ROL_DASHBOARD_ALLOW_UNCONFIGURED=1` — both
  log the choice on every run.

The dashboard's **Settings** page also shows, read-only, PR authors' own settings and their
feedback (see *Talking to the bot*). It edits the model policy (default model, effort, ordered
fallbacks) from the llmux catalog; the attempt page's retry panel can pin a model for a
single retry. Both go through `/api/settings/model-policy` and `/api/runs/{id}/retry`
with the same validation the daemon applies (see *Model policy* above).

**Retry** (admin; the attempt page, `POST /api/runs/{id}/retry` with body `{"head_sha", "model_policy"?,
"scope"?}`) queues a new attempt of a failed, interrupted or stale one on the same head:

- An attempt that ended because too few agents succeeded, a required agent failed or the orchestrator
  handed in no report keeps the results of the agents that succeeded (in the dashboard store: at most 32 results, 32,000
  characters each and 128,000 in total; a result over that is not kept and is lost).
  Its panel offers **Retry and reuse N results**, N being the agents with a kept result, and
  **Retry from scratch**, with a line naming the agents whose results are reused.
- The orchestrator of the new attempt finds the kept results in its first look at the review and
  decides whom to call again; it checks and merges their findings like fresh ones, and they count
  toward the quorum and the required check. What those reviewers opened in the earlier attempt does
  not count as opened in this one. The new attempt's agent rows and the PR progress comment mark those agents
  "reused from the previous attempt", and their tokens stay with the attempt that spent them: the
  progress comment and the posted review count only the tokens of the agents that ran. A model
  pinned for the retry applies to the agents that run.
  A result is kept per agent id, head, base, diff and review language: a prompt or model changed on
  the Agents page since the failed attempt does not invalidate it. To apply such a change to every agent, use **Retry
  from scratch**.
- An attempt that kept nothing (interrupted, stale, failed before its agents finished) offers the
  whole review only.
- `scope` is `failed` or `all`. It defaults to `failed` when the attempt kept results and to `all`
  otherwise; `failed` on an attempt that kept nothing answers 409. A request already queued for
  the head is reused with the model and scope it was created with.
- The daemon reuses a kept result only on the head, the base commit and the diff it was reviewed
  against, and only in the review language it was written in: the PR's `base.sha` (repository rules
  load from it), a fingerprint of the PR files the agents read, and the PR author's language (see
  *Talking to the bot*; none set is a language of its own). A PR moved to another base, or whose base
  branch took in some of its commits, keeps its head but gets a different diff, so every agent runs
  again; new base commits that leave the PR's diff unchanged do not cost the reuse. An author who
  sets or clears a language with `@review-of-legends lang` after the failed attempt gets every
  agent on the next retry, so no reused result is in the old language; a result kept before the
  language was recorded counts as written with none set. It reuses only for an agent the repository still
  may call; the log names the reused agents or says why none was reused. Only the agents' ids reach the browser (`reusable_agents`); the results stay in
  the store.

**Retrigger** (admin; the badge on the posted review and on the executive summary, the way
Greptile's summary carries one). With `dashboard.public_url` set, both comment headings carry a
right-aligned **Retrigger** badge linking `{public_url}/#retrigger/{owner}/{repo}/{pr}` — keyed by
repository and PR number, never by an attempt id, so the link on an old comment still opens the
page for the PR's current head. Without `public_url` there is no badge, as there is no status link.
The page (`GET /api/retrigger/{owner}/{repo}/{pr}`, any signed-in account) shows the PR's current
head, the latest attempt of that head, and whether a review of the PR is already queued or
running; signing in from the badge lands back on it. The page's GitHub read of the PR is reused
for 15 seconds (concurrent page loads share one read, and a failed read is remembered as long), the
page's GitHub reads are capped at 30 a minute and 4 at once across all PRs (answering 429 beyond the
minute cap), and the
page only refreshes while it is open, so watching it does not spend the
GitHub quota once per review event; the POST always reads GitHub live. Only dashboard admins get the **Re-run
review** button (`POST /api/retrigger` with body `{"repo", "pr", "head_sha", "latest_run_id", "observed_at"}`: the
head and the latest attempt of that head the page showed, `null` when it showed none, and the GET's
`observed_at`, when the server read that snapshot — an ISO 8601 time with an offset, a later one counting as
now); everyone else reads the same card with "Only dashboard admins can re-run a review."

- A re-run is a fresh review of the current head: nothing is reused, and the orchestrator chooses again
  which reviewers to call. It posts a new review, a new executive summary and the commit statuses again, even though the head may
  already carry a review — a second review on the same head is intended. The attempt's trigger is
  `retrigger`. The visual outline is drafted again and the bot's existing outline comment is edited
  in place (a PR with no outline gets one).
- It is refused (409) when the repository is not configured for review, the pull request is not
  open or is a draft, the current head differs from the one the page showed (reload the page), an attempt of the head
  newer than the one the page showed exists (a review ran meanwhile; reload the page), a
  review of the pull request is already queued or running (any head), or the latest attempt of
  the head stopped where the review POST may have landed (reconcile first, as for a retry). GitHub
  errors answer 502 without upstream text. The daemon re-checks the same things before it runs and
  additionally refuses a head whose ledger entry records an unverified POST, and a head that an
  attempt newer than the one the page showed already reviewed while the request waited (a pool
  review that took the PR first), or that the ledger records as reviewed after the page's snapshot
  (`observed_at`, compared to the microsecond with the ledger's `reviewed_at_exact`, an equal time
  counting as after; an older entry with only whole-second `reviewed_at` refuses within the snapshot's
  second; this is the same pool review when its attempt row could not be written): one click never posts
  two reviews. A refusal at that point ends
  the request with its reason as the error, which the page shows.
- The request is a retry-queue request with `kind: rereview` and `scope: all` (`GET /api/retries`
  and the event stream show the kind), so the queue view and the attempt lineage follow it like a
  retry; one request per repo/PR/head is active at a time.
- **Config:** `dashboard.retrigger_badge` = `{"light": url, "dark": url}` replaces the badge images
  (GitHub proxies comment images, so they must be reachable from the internet; the defaults are
  public shields.io badges). Each given URL must be `https://` or the config fails to load, like
  `public_url`.

The **Agents** page (between Accounts and Settings) lists every enabled **review agent**: its
focus, the repositories it runs on, whether it is required, its model, and its prompt. Any
signed-in account can read them; only an admin can edit a prompt (at most 48,000 characters),
switch *required* on or off, pick a model for that one agent, or reset the agent to its prompt
file, config value and the default model (`GET /api/settings/agents`, `PUT`/`DELETE
/api/settings/agents/{id}`, body fields `prompt`, `required`, `model`; `null` clears a field).
An agent's model replaces only the first rung of the ladder: the model policy's model and its
fallbacks follow it as fallbacks, so an agent whose model fails still reviews on the models
everyone else runs. A retry that pins a model for the attempt wins over every agent's model;
the visual outline and the executive summary always run the model policy. An override is stored in `data/dashboard/dashboard.sqlite3` under
the key `agent:<id>` — never truncated: an oversized value is refused — and is read once at the
start of each review attempt, so attempts already running keep what they started with. A
malformed override is logged and ignored (the config and the prompt file apply). The event
stream announces a change without the prompt text. The fields the server manages (which prompt
file an edit was written against, who saved it and when, and a replaced edit) live beside it under
`agent_meta:<id>`, so `agent:<id>` keeps the shape the previous release reads: rolling back to it
keeps every prompt, required and model override. The sidecar records which overrides it belongs
to; once the previous release saves or resets `agent:<id>`, it no longer applies and is ignored, so
a replaced edit kept at that point is dropped rather than shown against the wrong prompt.

A saved prompt also records which prompt file it was written against (`prompt_base_sha`, set by
the server, never by the PUT body). When that file changes — a deploy ships a new default — the
edit is replaced by the new default **once**: the daemon does it at the start of the next attempt
and the dashboard does it when the Agents page loads, both through the same store transaction,
so the file runs and the edit moves aside as `prompt_superseded` (an edit that already equals the
new file is simply dropped). The card then shows a **[!]**, with an accessible label. The Agents
nav entry shows one too, once the Agents page has loaded its data in this tab (until then the
browser has not read the agents). Clicking it (or the prompt area) opens a compare,
built lazily so the diff is not computed at page render: the new default on the left (the editable
textarea, in use) and the replaced edit, verbatim, on the right, with its lines not in the new
default marked (a marked line really is missing from the new default: a moved line is not marked,
and a line the edit has twice and the default once is marked once; copying the right pane yields
the replaced edit exactly — a line only in the new default is never shown there). Three ways out,
bound to the exact replaced edit on screen by its sha (`prompt_superseded.sha`; a refresh that
brings a different one disarms a pending confirmation): **Discard B** (confirmed
inline; `DELETE /api/settings/agents/{id}/superseded?sha=<sha of B>`) — this is how to keep the new
default as it is; **Rollback to B** (`POST /api/settings/agents/{id}/superseded/restore?sha=<sha of
B>`, the edit runs again until the file changes once more); or editing the left pane and saving,
which only lands when the text differs from the new default (saving it unchanged is Discard B's
job, not a third way to say the same thing). Discard B and Rollback to B need the `sha` (400
without it), answer 404 when there is no replaced edit and 409 when the server's replaced edit is
another one. Then nothing changes: the card shows the error and reads the agent again, so the edit
the server holds now appears. Both keep unsaved edits in the card: Discard B changes no field and
Rollback to B only the prompt. While a replaced edit is kept, **Reset to defaults** deletes it too
(with every other dashboard setting of the agent), so it asks first, inline, and sends
`?superseded_sha=<sha of B>`; without the matching sha the server answers 409 and deletes nothing.
With no replaced edit, Reset acts at once and the parameter is ignored. Only the last direct edit
is kept. A prompt saved before this tracking existed has no base: it is adopted against the
current file on first sight, never replaced by the deploy that brings the feature.

Each agent row also carries `default_sha`: the sha256 of its prompt file now (surrounding whitespace
ignored; `null` when the file is unreadable), or, for a dashboard prompt, of the file that prompt was
written against (so a page read whose reconcile could not run, say on a busy store, never presents
the edit as one of a newer file). An edit remembers the `default_sha` it started from,
and a Save that sends a prompt sends it back as `expected_default_sha`. The server compares it
inside the save's write transaction: if the file changed since, or cannot be read right now, it
answers 409 and saves nothing; the card keeps the edit and shows the error. The check is opt-in: a
client that sends no `expected_default_sha` (a script, say) saves against whatever file is current.
A save, a Rollback and a page read all take the prompt file from the config as it is at their
write, so a deploy that moves `prompt_path` while a request waits is seen too. A review attempt
reconciles only while the config on disk still names the prompt file the attempt loaded; after
such a move it runs the dashboard prompt and leaves the reconcile to the next attempt (logged).
When a review attempt cannot read the prompt file of an agent that has a dashboard prompt, the
daemon logs `WARNING agent <id>: the prompt file cannot be read, ...` and runs the dashboard
prompt; nothing is replaced until the file can be read again. If a page
read finds that the default changed under an unsaved prompt edit, the editor shows the new default
and the unsaved text is kept below it, read-only, with **Put back in editor** (the text then
applies to the new default) and **Drop**. If that editor had focus, the read releases it, so the
set-aside text and both buttons show at once and the next keystroke cannot land in the new default.

#### Review limits on the dashboard

The Settings page's **Review limits** section shows how many characters of diff one reviewer may open
(`max_diff_chars`) and where the value comes from: set on the dashboard (when; by whom, for admins), from
`config/reviewer.json`, or the built-in default of 180,000. Every signed-in account reads it. An
admin types a new value (10,000 to 2,000,000 characters) and saves it, or **Use config** hands it back
to `config/reviewer.json`. The daemon reads the value at the start of every review attempt: a
running attempt keeps the limit it started with. API: `GET`, `PUT {"max_diff_chars": N}` and
`DELETE /api/settings/review-limits` (store key `review_limits`). A store that cannot be read fails
the `GET` (503) instead of showing the config's value; the page then marks the value it showed as
*last known* and keeps what the admin typed; **Use config** waits for a successful read, since a
last-known override may have been replaced already. A `PUT` or `DELETE` answers only with what that write
did (a `DELETE` with `source` `unknown`), reading neither the store nor the config after it; the
page takes that answer as an acknowledgement, starts a read at once, and keeps the form busy until
that read says which limit is in effect (at most 20 seconds; then it asks for a reload and does not
send the write again). A `GET` reads the config before the store. A page keeps one read in flight: an ordinary
read (Reload, a setting event, opening Settings) waits behind one in flight and runs once after it;
the one read after a write does not wait, aborts the one in flight and covers the reads asked for
before it; that read says what became of the write, and a later write by another admin shows when its
own setting event's read answers. Each read is given up after 20 seconds, so the form waits at most
20 seconds from a write's answer. On the server, a `GET` reads the config and the store on two threads of its
own, not the pool other endpoints share (a page that gave a read up does not stop it); more reads wait
for one of them, and a read that waited longer than the page waits (20 seconds) is skipped when its
turn comes. These reads are not rate-limited per session, and their queue is not bounded beyond that: while
the store stalls, each read asked for (a tab asks for one at a time, a new one at most every 20
seconds) waits on the server until a thread frees, then is skipped if stale. An account that floods
them slows only other review-limits reads, never a save or another page. When a save or reset gets no answer at all
(or a gateway's 502 or 504), the page reads at once and shows what is in effect, keeping the draft
(not sent again unedited until a read has shown what is in effect); until a read shows what the
write asked for, the page says the change was not confirmed (it may still take effect), without
claiming either outcome. The page sends `X-Limits-Answer: write`
with both; a write without it (a page loaded before this behaviour, which would take the answer as
the value in effect) gets 409 and a request to reload. When the config cannot be read and no
dashboard value is set, the `GET` answers 503 with `source` `unknown` and the range, and the page
offers a blank form: a dashboard value decides without the config. A stored value out of range is
ignored, and the config applies. The config's own `max_diff_chars` must be a positive whole number
(anything `int()` reads, such as digits in a string, is accepted as before); anything else fails at
startup.

The limit counts characters, not lines. In one measured pull request the diff ran about 73
characters per line, so 5,000 lines took about 365,000 characters. It is one reviewer's limit, not the
review's: the orchestrator shares a larger change out between several.

#### Repositories added on the dashboard

The same page lists every repository the service reviews — the ones in `config/reviewer.json` and
the ones added on the dashboard — with the agents that review each (`GET
/api/settings/repositories`, any signed-in account). Only an admin can add or remove one:

- **Add** (`POST /api/settings/repositories`, body `{"repo": "owner/name"}`). The name must be
  `owner/name` (owner: letters, digits, `-`, at most 39; name: letters, digits, `.`, `-`, `_`, at
  most 100; `.` and `..` are refused), its owner must already own a config repository (today
  `acme-corp`), it must not already be on the list (compared case-insensitively), at most
  50 repositories can be added this way, and the agents it would get must pass the same check as a
  config repository (at least 3, and not fewer than an explicit `min_successful_agents`). The
  dashboard then runs `gh api repos/<owner>/<name> --jq .full_name` with the config's `gh_bin` —
  the login the daemon clones with, and polls with unless a GitHub App is configured — and refuses
  the repository (400, with gh's reason, e.g. `HTTP 404`) when that account cannot see it; a
  missing `gh` or no answer within 20 seconds is a 503 and nothing is stored. With a GitHub App,
  also install the App on the repository: the add check does not test the App. The name is
  stored as GitHub spells it.
- **Baseline.** The daemon re-reads the list on every watch. A repository's first watch records every
  pull request already open as seen without reviewing it (unless
  `review_existing_open_prs_on_first_run` is on); their next push is reviewed, as is every pull
  request opened later. Removing a repository keeps its entry in `state.json`, so
  adding it back resumes from that ledger instead of taking a new baseline: pull requests pushed
  while it was removed are reviewed on the next watch. The entry is matched case-insensitively,
  so a repository added back under another spelling (GitHub changed its case) resumes too; one
  renamed to a different name on GitHub is a new repository and takes a new baseline. `once
  --repo` matches case-insensitively as well.
- **Visual outline switches.** Every row shows whether the repository gets the visual outline and
  its UI diff, and where each answer comes from (set here, `config/reviewer.json`, or the config
  default). An admin flips either with a checkbox (`PUT /api/settings/repositories/{owner}/{name}/
  visual-outline`, body `{"enabled": true|false|null, "ui_diff": true|false|null}`; `null` hands the
  flag back to the config, and **Use config** sends both). Switching the UI diff on is refused
  (400) while `visual_outline.ui_diff.command` is not set; a UI diff that is on but cannot run (the
  outline is off, no ui-diff config) says why under the row. The choices are stored under the key
  `visual_outline_repositories` and read by the daemon at the start of each review attempt.
- **Remove** (`DELETE /api/settings/repositories/{owner}/{name}`) takes a dashboard-added
  repository off the list from the next watch; a review already running finishes, and a retry
  queued for it afterwards is refused as not configured. A repository from `config/reviewer.json`
  answers 409: remove it there, through git.
- An added repository gets the default agent set: opt-in agents stay off and
  `repository_agents` switches cannot name it (they are config-only, validated against
  `config.repositories`). To switch agents for it, move it into `config/reviewer.json`; the config
  entry then wins and the dashboard entry is ignored. If the config later changes so that an added
  repository would get too few agents, the daemon skips it (logged) and the Settings page marks it
  "Not reviewed" with the reason until the config is fixed or the repository is removed.
- The list is stored in `data/dashboard/dashboard.sqlite3` under the key `repositories`; an add or
  remove writes back every stored entry it did not name, as stored. When the daemon cannot read
  the store, or the saved list is unreadable, it reviews the config repositories only (logged) and
  the Settings page says so. An add or remove then changes nothing: an unreadable saved list is a
  409 (repair or delete the row first), a store that cannot be read a 503. `doctor` and
  `once --dry-run` read the config only (a dry run opens no store), so `once --dry-run --repo` with
  a dashboard-added repository answers "unknown configured repository"; `once --repo` without
  `--dry-run` accepts it.

#### Admins granted on the dashboard

The Settings page also lists who is admin: the owner first ("Owner — always admin"), then every
address the owner added, with who added it and when (`GET /api/settings/admins`, any signed-in
account; `can_edit` is true only for the owner).

- **Owner-only edits.** Only the owner (`ROL_DASHBOARD_OWNER`) can add (`POST /api/settings/admins`, body
  `{"email": "name@example.com"}`) or remove (`DELETE /api/settings/admins/{email}`) an address;
  an added admin has every other admin right but gets 403 here, so a grant cannot be passed on or
  kept alive after the owner revokes it. Both need the CSRF token and the dashboard origin. The
  address is stripped and lowercased and must be at most 254 characters with exactly one `@`, text
  on both sides, no whitespace or invisible characters, and ASCII only (400 otherwise: a Cyrillic
  letter would look identical to a Latin one, and lowercasing folds the Kelvin sign into `k`); the
  owner's own address and an address already on the list are refused (400), at most 50 addresses
  can be added, and removing the owner answers 409.
- **Exact match only, and only where Google vouches for the holder.** A grant is one address,
  matched byte for byte against the email Google verified (`email_verified` must be `true`), never
  a domain or a prefix. It counts only for a `@gmail.com` address or a Google Workspace account
  (the ID token carries a nonempty `hd`): for any other address Google is not authoritative for who
  holds it now, and `email_verified` can stay `true` after the mailbox changes hands, so that
  sign-in is refused (403, "an admin grant needs a Gmail address or a Google Workspace account")
  even when the address is listed. The account does not need to be on a viewer Workspace
  domain. Any account other than the owner whose Google email is not ASCII is refused at sign-in.
- **Effect on the next request.** Every request re-derives the role from the current list, so a grant
  applies on the person's next request: a viewer who is already signed in becomes admin without
  signing in again (the page picks it up from the event stream).
- **Removal signs the person out.** Removing an address deletes the sessions that signed in through
  its grant at once, so adding the address back later revives none of them; each one gets 401 on its
  next request (including an open event stream). Such a session is not downgraded to viewer, because
  its sign-in never proved viewer eligibility. Signing in again then gives whatever the address is
  still entitled to (viewer for an account on a viewer Workspace domain, nothing otherwise). A viewer
  who was granted admin and then removed keeps its viewer session and simply returns to viewer. A
  sign-in under that grant that is still in progress when the address is removed is finished first
  and then deleted with the others. The sessions are deleted before the list is written: if that
  fails, nothing is removed (500) and the removal can be tried again. Adding an address also first
  deletes any admin session it was left with (after a hand edit of the store, say), so a grant never
  revives an old one.
- The list is stored in `data/dashboard/dashboard.sqlite3` under the key `admins`. When the store
  cannot be read, or the saved list is unreadable, nobody but the owner is admin (added admins are
  signed out, and a failed read or an unreadable list logs `dashboard admins unreadable, only the owner is admin: ...` to
  `logs/dashboard.err.log`) and the Settings page says so; an add or remove then changes nothing (503,
  or 409 for an unreadable list). When the owner's list, add or remove cannot read the store, it logs
  `dashboard admin list unreadable: ...` there too. The event stream announces a change by key only (`admins`); the store's own event
  record carries only the addresses and the account that changed the list (only the key when the
  addresses would not fit in an event, so every open tab still re-reads its role).

### Summary endpoint for a co-hosted portal

`GET /api/summary` answers one JSON object (version, executor state, queue bucket counts, the
model policy in effect, newest event timestamp) for an intranet portal running on the same host.
It is **not** part of the browser API: no session, no cookie, no CSRF.

- **Guard.** The request must come from a loopback peer (`127.0.0.1`/`::1`) **and** carry
  `X-Service-Token` matching the settings key `rol_service_token` (constant-time compare). A
  non-loopback peer is 403, a missing or wrong token is 403.
- **Optional by design.** Without `rol_service_token` in `dashboard-secrets.json` the route
  answers 404 as though it did not exist, so an existing deployment is unchanged by this feature.
  When the key is present it must be a string of at least 32 characters or the web app refuses to
  boot (the value is never printed). Provision it like the other secrets: operator-set, in the
  `0600` settings file, never committed.
- Counts use the queue page's own buckets (`active` = running, `attention` = failed / interrupted
  / stale, `history` = every attempt, the console's unfiltered History query); `succeeded_24h` / `failed_24h` count attempts whose `updated_at`
  — the completion time of a terminal attempt — falls within the last 24 hours.

```sh
curl -sS -H "X-Service-Token: $ROL_SERVICE_TOKEN" http://127.0.0.1:8840/api/summary
```

Lifecycle is coupled to the daemon: `./service.sh install` installs both jobs (and fails if the
dashboard cannot be installed), `stop`/`uninstall` shut both down, and `uninstall` preserves
`data/` (review state and attempt history) plus the external settings file. Dashboard-specific
operations go through `./service.sh dashboard <preflight|install|verify|start|stop|uninstall|resume>`.

## Deployment

The service runs from a plain directory tree on a macOS host: the review daemon and the dashboard
are two launchd jobs started from that tree. Homebrew users can run `rol` instead (see
`docs/distribution.md`); this section is for a self-hosted tree, for example
`/opt/review-of-legends/main`.

```sh
git clone https://github.com/2lab-ai/review-of-legends.git /opt/review-of-legends/main
cd /opt/review-of-legends/main
cp config/deploy.env.example config/deploy.env   # then edit it
$EDITOR config/reviewer.json                     # repositories, GitHub App, dashboard URL
./install.sh
```

### Deployment settings

Everything that names a host, a company or a person is configuration, never code:

- `config/reviewer.json`: repositories to review, the GitHub App (`app_id`, `installation_id`,
  `private_key_path`), the dashboard public URL, the model policy and per-repository agents.
- `config/deploy.env` (optional, `KEY=VALUE` lines, each key once, read as data and never
  executed; a variable set and non-empty in the environment wins):

  | Key | Default | Used by |
  | --- | --- | --- |
  | `ROL_SERVICE_LABEL` | `ai.2lab.review-of-legends` | daemon launchd job |
  | `ROL_DASHBOARD_LABEL` | `<ROL_SERVICE_LABEL>.dashboard` | dashboard launchd job |
  | `ROL_DASHBOARD_OWNER` | none: the dashboard refuses to start | the one owner address, always admin |
  | `ROL_DASHBOARD_VIEWER_DOMAINS` | none: no viewers | comma-separated Google Workspace domains that sign in read-only |
  | `ROL_DASHBOARD_PUBLIC_URL` | none: the dashboard refuses to start | the HTTPS origin the reverse proxy serves |

- Secrets stay outside the tree with mode `0600`: the App private key (`private_key_path`) and
  the dashboard settings file `$HOME/review-of-legends/dashboard-secrets.json`.

`./install.sh` refuses to install when another LaunchAgent already runs from the same tree (two
daemons on one tree would post every review twice): uninstall the other job first.

Both jobs (the daemon and the dashboard) stay in the launchd domain they are loaded in: the console
login's `gui/<uid>`, or the per-user background domain `user/<uid>` of a host kept running with
nobody logged in. A job loaded nowhere goes to `gui/<uid>` when the host has a console login, else
to `user/<uid>`. A process in the background session (a deploy runner started before anyone logged
in) cannot bootstrap into `gui/<uid>` even while a console login exists (`Bootstrap failed: 5:
Input/output error`); the install then puts the job in `user/<uid>`. A `user/` plist carries
`LimitLoadToSessionType` `Background`, which launchd requires there; `start` reads that key with a
plist parser, so a binary plist or the list `[Aqua, Background]` counts too, and a plist it cannot
parse stops `start` before anything is unloaded. One install, start, stop or uninstall of a label
runs at a time on a host: each holds a lock on `$HOME/.review-of-legends-locks/<label>.lock` (flock;
the directory must be the user's own, mode 0700, and the file mode 0600), and a second one is
refused at once (the dashboard installer exits with 75 then, and `./service.sh stop`, which asks the
dashboard installer whenever the tree has one (and fails, after stopping the daemon, when a
dashboard plist is installed but the tree has no installer), stops there instead of going on to the
daemon). The lock belongs to the open lock file: `service.sh` keeps it open on descriptor 9 while
the shell runs, the dashboard installer while it runs, and both hand it on to the `launchctl` calls
they start, so a call still running after its installer is killed keeps the lock until it ends; each
such call runs under a `python3` process of its own that still kills it at its time limit then, or
when the installer is interrupted (commands without a time limit, such as building the dashboard's
venv, do not get the lock). The installers read the plist without following a link or blocking (a
FIFO there counts as not theirs). Before install or start unloads a working job, launchctl must
answer for it in both domains (loaded, or not found); otherwise nothing is written or unloaded.
Install publishes its new plist (a private temporary file, then one rename) before it unloads
anything, so a write that fails (a full or read-only disk, an immutable plist, a directory at the
path) leaves the job running, and so does an installed plist it could not safely put back: one it
cannot read, a symbolic link or a file with other hard links (the rename would cut them), or one
that is not the user's or that others can write. If the old job then does not leave, the plist that
was there goes back with its mode (it was copied beside it first, checked on the descriptor it was
read from), unless another process has replaced the new one meanwhile: then the copy stays where it
is and the error says where. `install --no-launchctl` touches no job and may rewrite a plist it
cannot read. Every install, stop and uninstall first unloads the job from both domains (each
`bootout` bounded to 10 seconds), so it is loaded once, and waits until launchd no longer lists it:
`launchctl bootout` returns while the job is still exiting, and a `bootstrap` of the same label
before then fails with error 5. The wait is 60 seconds on a monotonic clock (`CLOCK_MONOTONIC`, read
with `python3`; a wall-clock step does not move it), and no single `launchctl print` may take more
than 10 of them (`python3`'s `subprocess` kills it with SIGKILL at the limit, and a probe cut off
says nothing else). Only launchctl's own "not found" ends the wait; a `launchctl print` that fails
or hangs keeps it waiting, and at the deadline the install fails without bootstrapping. Each
`bootstrap` may take 30 seconds; one that does not answer fails the install with no fallback (it may
still land), and so does a `launchctl` that cannot be started at all (it never reached launchd). The
installers assume that no other process loads these labels or writes their plists while they run,
and do not compete with one: if launchd refuses the bootstrap because another process (a host's own
recovery job, say) loaded the label meanwhile, the install fails and leaves that job as it is; if
the plist is not the one the install wrote once launchd has read it, the install unloads the job
launchd loaded from it and fails; the fallback to `user/<uid>` rewrites the plist only while it is
still the install's own. A job loaded again during the wait cannot be told apart from the one
draining: the install then fails after the 60 seconds. A host that runs such a recovery job should
keep it off the labels while a deploy runs, and run the deploy again after such a failure. A restart
checks that its target domain exists before it unloads anything. The drain below counts the daemon
as running when it runs in either domain, and a deployment's verify step should look for it in both.

A deployment repository can automate the steps: pin a released commit of this repository, copy its
own `config/reviewer.json` and `config/deploy.env` over the tree, run the test suite with the
host's `/usr/bin/python3`, drain (below), sync the tree with `data/` and `logs/` excluded, and run
`./install.sh`. The maintainers deploy their own instance that way from a private repository.

### Versions

Releases follow llmux's two channels (see `AGENTS.md`):

- **Preview:** every push to `main` publishes a GitHub prerelease `preview-<UTC minute>-<sha12>`
  with a source archive and `SHA256SUMS`.
- **Stable:** the Release workflow tags the next `vMAJOR.MINOR.PATCH` (`scripts/release.py` holds
  the rule) and publishes the archive, `SHA256SUMS` and the Homebrew formula.

A deployed tree carries `VERSION` (the tag) and `version.json` (the commit, the build time and the
commits since the previous release). To see which version is running: `/healthz`, the dashboard
footer, `bin/code-review-service version` in the tree, or the `Version:` line at the top of every
posted PR review.

### Draining a review before the tree is replaced

Replacing the tree while a review is running would lose the attempt, so the deploy asks the daemon
to pause instead of killing it, **before** the rsync:

1. the deploy creates the pause sentinel `data/executor.pause` (kept by the `data/` rsync
   exclude, so it survives the tree swap and the reinstall);
2. the daemon checks that sentinel before it starts a review or claims a retry, and again right
   after it takes the executor lock — so while it exists no new review, PR or retry is picked up.
   What is already running is never killed; when the last review in flight finishes the daemon
   releases the lock and waits, checking the sentinel every 5 seconds;
3. the deploy continues only once the executor lock (`data/executor.lock`) is observably free on
   two consecutive checks, which happens when the in-flight reviews finish on their own. Otherwise
   the deploy is refused (exit 3) with "re-run after it finishes". No attempt is ever declared dead
   because of its age, and the sentinel/lock paths are read from the deployed tree's own
   `dashboard_execution` + `config/reviewer.json` rather than hardcoded here;
4. the final deploy step always removes the sentinel (`./service.sh dashboard resume`) so a
   failed deploy cannot leave the daemon paused. The lock file itself is never touched.

The daemon's launchd status is read as three values, and only a positive "not loaded" counts as
stopped: a launchctl error is **unknown**, and unknown is drained exactly like running. The executor
lock is probed for **every** status, including "not loaded", because `code-review-service once`
(`run_once`) takes the same lock from a plain shell without launchd — a stopped launchd job is never
taken as proof that nothing is reviewing.

### Verification

The same deploy that installs the code verifies both halves: `code-review-service doctor` plus
`launchctl state = running` for the daemon, and for the dashboard `launchctl state = running`,
`/healthz` reporting the deployed `VERSION`, and `401` on `/api/me`, `/api/runs`, `/api/usage`
and `/api/events` without a session (a run payload in an anonymous response fails the deploy).

The launchd plists (`ROL_SERVICE_LABEL`, `ROL_DASHBOARD_LABEL`) live under `$HOME`, but runtime
state is local to the deployed tree: `data/state.json`, `data/work`, and `logs/`. A deploy must
exclude `data/` and `logs/` when it replaces the tree, so code changes never drop review state or logs.
The tree also includes `service.sh` and a `service` wrapper, so from the tree you can run `./service status`, `./service start`, `./service stop`,
`./service restart`, and `./service logs follow`.

## Notes

The current GitHub CLI account must be authenticated and authorized for every configured
repository: it clones PR sources, and it posts unless a GitHub App is configured. If
`gh auth status` reports an invalid token, run `gh auth login -h github.com` before expecting the
service to fetch PRs or post comments.

## Portable dashboard deployment

The original deployment examples above describe a historical installation. New installations have no built-in dashboard owner or viewer domain. Set the following deployment environment before provisioning/starting the optional dashboard:

```sh
export ROL_DASHBOARD_OWNER='owner@example.com'
export ROL_DASHBOARD_VIEWER_DOMAINS='example.com'
export ROL_DASHBOARD_PUBLIC_URL='https://reviews.example.com'
```

The public URL must be an HTTPS origin and must match `public_url` in the protected dashboard settings. The legacy installer copies these policy variables into its LaunchAgent. Keep the same values on subsequent installs; do not reuse the internal identities in the historical examples. An empty viewer-domain list disables domain-wide viewer access. Google OIDC validation still applies; setting an owner never bypasses verified sign-in.

Provision the existing Google client ID/secret, llmux admin key, session secret, and HTTPS reverse proxy using the dashboard procedure above. Enable `dashboard.enabled` in the reviewer configuration to record dashboard data, and set its `dashboard.public_url` to your public URL for commit-status links. The CLI setup keeps the dashboard disabled until this separate configuration is complete.
