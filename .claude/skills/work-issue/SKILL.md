---
name: work-issue
description: Implement one GitHub issue end to end on its own branch, open a PR, and merge it once `just check` passes (or hand it to the user if it touches a sensitive path). Use when the user asks to work on the next issue, a specific issue number, or to address review feedback on an open PR.
---

# Work an issue

One issue, one branch, one PR. `scripts/tracker.py` handles the git and GitHub
mechanics. **Never commit to `main`**, and merge only with
`scripts/tracker.py merge N`. It merges once `finish` has run `just check` on
the PR's head, unless the PR touches a sensitive path; those PRs go to the user
(dev-environment §8, §9).

## 1. Pick the issue

Run `scripts/tracker.py status`.

- If it lists a **main-broken** issue, take that first, whatever else is
  ready: CI failed on `main`. Read the run it links (`gh run view RUN
  --log-failed`). The issue has no milestone, so `start` refuses it: branch
  with `git switch -c N-fix-main --no-track origin/main`, fix it, and `finish`
  and `merge` as usual. The issue also closes itself once that workflow
  passes on `main`.
- If the user named an issue, use it.
- If an issue is **In progress** and its branch exists locally, resume it.
- Otherwise take the lowest-numbered **Ready** issue in the current phase.

Tell the user which issue you're taking. If the phase has no issues, use the
`plan-phase` skill instead.

## 2. Start

Run `scripts/tracker.py start N`. It branches from an up-to-date `origin/main`,
assigns the issue and prints its body. If it refuses because a dependency is
still open, tell the user and don't pass `--force` unless they say so.

Read every spec section the issue cites in full, and the safety invariants in
`docs/dev-environment.md` §7 if the work touches files, metadata or deletion.

## 3. Build

- Stay within the issue. If you find needed work outside it, note it for the PR
  under "Follow-ups" and don't do it. If the spec and the issue disagree, or the
  spec is silent on something that matters, stop and ask.
- Write tests alongside the code at the levels in dev-environment §6 (what each
  layer covers is in dev-reference §3). Each acceptance criterion should map to
  something that checks it.
- Update the docs the change affects, as `CLAUDE.md` describes under "Keeping docs
  current". A new recipe, test or switch goes in `docs/dev-reference.md`, which
  merges on green. A changed decision (`docs/dev-environment.md`) or spec edit
  (`docs/plan.md`) is the user's call: propose it, and make it only once they
  agree. Those files aren't gated, so the PR still merges itself; say in the
  summary what was agreed.
- Commit in logical steps with clear messages. Run `just check` before
  finishing. `finish` runs it again and refuses to continue if it fails.

## 4. Verify each acceptance criterion

Go through the issue's criteria one by one and confirm each against the work:
run the test or command, or do the manual check. If a criterion can't be met as
written, tell the user. Don't quietly reinterpret it.

## 5. Finish

Write `.drafts/pr-N.md` with these sections:

- `## Summary`: what changed and why, plus anything surprising.
- `## Verification`: one bullet per acceptance criterion saying how it was
  checked (test name, command, or manual step and result).
- `## Screenshots` (if the PR changes how a page looks): one
  `![caption](.screenshots/scratch/NAME.png)` per screenshot, taken with
  `just shot` at both widths, of each page and state the change affects. Look
  at them yourself before finishing. `finish` publishes them (CLAUDE.md,
  "Looking at pages").
- `## Follow-ups` (if any): work found but not done. Offer to file issues for these
  with the `new-issue` skill.
- `## Notes for review` (optional): where to look first, risky spots, and
  decisions the reviewer might question.

Run `scripts/tracker.py finish .drafts/pr-N.md`. It runs `just check`,
pushes, marks the commit `local-check`, and opens the PR. The branch needn't
be up to date with `origin/main`. The PR
gets the issue's acceptance criteria as a checklist for the reviewer, plus
`Closes #N`. If the PR already exists, `finish` updates its body instead.

Then run `scripts/tracker.py merge N` with the PR number. CI doesn't run on
PRs, except the model tier on PRs that touch the ML adapters; `merge` waits
for that one. If it refuses because the PR conflicts with `main`, rebase,
resolve, and run `finish` again.

- If it merges, CI runs on `main`. Watch it in the background (`gh run list
  --branch main`) and carry on with the next issue. If a run fails, a
  `main-broken` issue opens: stop and fix that first. Mention the merged PR in the next
  progress update. If the PR changed a page, tell the user there's something
  to look at, with the screenshots' PR link.
- If it refuses because of sensitive paths, it has labelled the PR
  `needs-human-review`. Give the user the link. Don't build anything on top of
  that branch until they've merged it.

## Review feedback

When the user leaves comments, read them with `scripts/tracker.py feedback N`
(or with no number, for the current branch's PR). It prints the reviews, the
conversation and every inline thread, with its file, line and whether it's
resolved or outdated. Address them on the same branch
and update `.drafts/pr-N.md` if the summary changed, then run `finish` again.

## After a merge

`start` always branches from `origin/main`, so a stale local `main` doesn't
matter. Once the PR is merged you can tidy up with
`git switch main && git pull --ff-only` and `git branch -d <branch>`.
