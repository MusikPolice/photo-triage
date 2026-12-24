# photo-triage

A self-hosted photo library explorer and triage tool.

- `docs/plan.md` is the spec. §11 lists the phases of work.
- `docs/dev-environment.md` records the decisions: tooling and pins, testing
  strategy (§6), safety invariants (§7), checks (§8) and the workflow (§9).
- `docs/dev-reference.md` describes how things currently are: the layout,
  every recipe and dev switch (§2), the tests at each layer (§3).

## Tracking work

Each phase in plan §11 is a GitHub milestone, and each deliverable is an issue
that one PR closes. `scripts/tracker.py` does every mechanical step. Run it
rather than calling `gh` by hand, so issues, branches and PRs stay consistent.

- **Start every session with `scripts/tracker.py status`.** It shows the current
  phase, which issues are in progress, ready or blocked, and which PRs are open.
- To plan a phase, use the `plan-phase` skill. Draft issues and get the user's
  approval before filing.
- To file a single issue (a follow-up, bug, idea or spike), use the `new-issue`
  skill. It interviews the user with `grill-me` until the what, why and how
  are agreed.
- To work an issue, use the `work-issue` skill: `start N`, build, then
  `finish` opens the PR.
- **Never commit to `main`. Merge only with `scripts/tracker.py merge N`.** CI
  doesn't run on PRs: `finish` runs `just check` and marks the commit
  `local-check`, and `merge` squash-merges once it has that, unless the PR
  touches a sensitive path (this file, `.claude/`, `.github/`, the tracker,
  the file-mutation guard, `photo_triage/files` or the safety tests). Those PRs
  get the `needs-human-review` label, and the user reviews and merges them. A
  hook blocks every other way of merging. See dev-environment §8 and §9.
- **A red `main` comes first.** CI runs on `main` after each merge, and a
  failure opens a `main-broken` issue, which `status` lists at the top. Fix it
  before anything else. After each merge, watch main's runs.
- Decisions mid-issue still go to the user, and so does anything to look at in
  the browser. Point them at the screenshots on UI PRs.
- Work that's outside the current issue goes in the PR's "Follow-ups" section,
  not into the branch.

## Keeping docs current

Update the docs in the same PR as the change, without being asked. Docs that
lag behind the code mislead the next session as well as the user.

- **`docs/dev-reference.md`, `README.md` and `CLAUDE.md`** describe how the
  project is built, run, tested and tracked. When a change affects any of
  that, update them. A new recipe, script, test, e2e spec, test-hook property,
  dev switch or folder is a reference update: make it without asking.
  `dev-reference.md` isn't a sensitive path, so a PR that only touches it
  merges on green CI. Mark finished items in its "Next steps" as done, with
  the date.
- **`docs/plan.md` is the spec, and changing it is a decision.** If the
  implementation needs to diverge from it, or the work answers a question in
  plan §12, propose the edit to the user and don't change the spec quietly.
  Once they agree, update the spec in the same PR.
- **`docs/dev-environment.md` records decisions:** where a tool comes from,
  what's pinned, the test strategy, the safety invariants, how CI and the
  workflow are designed. A change to how something is chosen, pinned, checked,
  protected or merged goes there, and it's the user's call, like a spec
  change, so ask first. Don't put a decision in the reference to dodge review.
- In a PR, list doc updates in the summary so the reviewer sees them.

## Debugging

- Logs are in `DATA_DIR/logs/<process>.log` (and stderr). `LOG_LEVEL=DEBUG` adds a
  line per job and per request, and the SQL. See dev-reference §2 "Logging".
- The worker has dev-only switches, listed in dev-reference §2 and not in plan §9:
  `just worker --once` runs every ready job and exits, `FAKE_NOW` sets its clock,
  and `WORKER_NOOP_STAGE=true` with `just worker noop N` queues test jobs.

## Looking at pages

Claude Code can see the frontend without a browser: `just shot /activity`
saves screenshots at desktop and phone widths, and Claude reads the PNGs. Use
it to troubleshoot a layout the user reports, and to check any frontend change
before opening its PR.

- **Setup, once per machine:** run `scripts/bootstrap.sh`. It installs
  Playwright's headless Chromium, and asks for your sudo password once to
  install the system libraries it needs. Then `just doctor` should report
  "Chromium installed" and "Chromium's system libraries present". After a
  Playwright upgrade in `pnpm-lock.yaml`, `just doctor` says to run the
  bootstrap again.
- **Taking screenshots:** `just shot PATH` needs nothing running. It starts a
  scratch copy of the app (empty folders, no `.env`, free ports), shoots and
  stops it. `--noop N` queues work so the Activity page has something to show,
  and `--click`/`--wait` reach states like "paused". For many shots, keep
  `just preview` running in another terminal (Claude runs it in the
  background) and `just shot` uses it. `just shot --help` lists the options.
- **On PRs:** a PR that changes how a page looks lists its screenshots under
  `## Screenshots` in the PR draft, as
  `![caption](.screenshots/scratch/NAME.png)`, and `finish` publishes them.
  Only scratch-stack screenshots can be published. The repo is public, and
  `just shot --base` against your own `just dev` can show real photos, so those
  stay local.

## Database

- **Index every table that's read regularly.** A query that runs routinely (an
  event-feed poll, a page load, a worker claim) gets an index that covers it, in
  the migration of the PR that adds the query. Check its plan with
  `EXPLAIN QUERY PLAN`.
- **Stop at indexes until real data shows a problem.** Counter tables, caches and
  denormalisation wait for evidence from the real library (`just dry-run-full`),
  not just a synthetic benchmark. If a target is met only narrowly, report the
  margin in the PR and leave it there.

## Checks

`just check` is the gate before a merge: pre-commit, lint, the file-mutation
guard, import contracts, pyright, tests, the frontend checks, the API types
contract, the migrations check and the audit. It's everything CI runs on
`main` except the image build. Run `just` to list all recipes. After changing an API
model or route, run `just api-types` and commit the regenerated types. Only `photo_triage.files` may move, delete or rewrite files
(dev-environment §7). The checks enforce this, so don't route around them.
