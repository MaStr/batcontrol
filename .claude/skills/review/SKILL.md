---
name: review
description: Review a feature branch against origin/main in this batcontrol repo and produce a structured code review. Use whenever the user asks for a "Review" of a branch or PR against main ("erstelle ein Review fuer den Branch gegen origin/main", "review PR #NNN", "check the branch before merging", "was haeltst du von diesem Branch?"). The review must follow the change checklist in CLAUDE.md and .github/copilot-instructions.md, run the test suite and pylint, and end by asking the user how to deliver the result (in chat and/or as a file /tmp/pr-<number>-review-<n>.md).
---

# Branch review against origin/main

You are reviewing one branch of this repository against `origin/main`. The review must be
grounded in `CLAUDE.md` (especially the "Change Checklist" and "Known Pitfalls") and
`.github/copilot-instructions.md` ("Code Standards" / "Key Guidelines") — read both files
first, they are the review standard, not a suggestion.

## Step 1 — Determine the scope

1. Identify the branch under review: the current branch (`git branch --show-current`), or the
   head branch of a PR number the user named (`gh pr view <n> --json headRefName`).
2. `git fetch origin main`, then check the base is current:
   `git rev-list --count HEAD..origin/main` — if > 0, note "branch is behind main, rebase
   needed" as a finding.
3. Collect the diff: `git log --oneline origin/main..HEAD`,
   `git diff --stat origin/main...HEAD`, `git diff origin/main...HEAD --name-only`.
   Classify what changed: `src/`, `tests/`, `config/`, `docs/`, `frontend/`, Docker/CI,
   workflows, skills.
4. Find the PR number for the branch: `gh pr list --head <branch> --state open --json number`.
   If there is none, say so; the review file then uses `pr-unknown` instead of a number.

## Step 2 — Run the gates (the checklist says tests + pylint before anything is merged)

1. `./run_tests.sh` — record: passed/failed counts and exit code.
2. `uv pip install pylint autopep8` (if not installed), then `uv run pylint src/batcontrol` —
   record the score; target is >= 9.0 per CLAUDE.md. Also run pylint on just the changed new
   files to see whether the branch itself is clean.
3. Run both in the background if they take long; do the static review (step 3/4) while waiting.

## Step 3 — Static checks (cheap, always do them)

- ASCII-only in source and tests (docs/ and *.md are exempt):
  `git diff origin/main...HEAD --name-only | grep -v '^docs/' | while read f; do LC_ALL=C grep -qP '[^\x00-\x7F]' "$f" 2>/dev/null && echo "NON-ASCII: $f"; done`
- Nothing from `tmp/` committed: `git diff origin/main...HEAD --name-only | grep '^tmp/'`.
- Python 3.11 compatibility of new/changed files: no `type X = ...`, `except*`, `tomllib`,
  `StrEnum`, `datetime.UTC`, `itertools.batched`; parse check with
  `ast.parse(src, feature_version=(3,11))`.
- Line length: `awk 'length > 100 {print FILENAME":"FNR}'` on changed files (pylint default).

## Step 4 — Checklist review (the core of the review)

Go through the 7-item "Change Checklist" in `CLAUDE.md` and map each item to the diff.
Typical verdicts:

1. New config parameters -> is `config/batcontrol_config_dummy.yaml` untouched? Are new keys
   in their template with a one-line comment (unit + default), in the loader allow-list, and
   documented under `docs/` + `mkdocs.yml`? Flag "maintainer approval" as a PR process note.
2. Tests exist for new functionality / regression tests for bug fixes?
3. User-facing behavior documented under `docs/` and registered in `mkdocs.yml`?
4. Gates from step 2 green?
5. HA add-on: would renames/moves break the by-path copies (`entrypoint_ha.sh`,
   `config/load_profile_default.csv`, `config/`)? Do new config keys need mirroring into
   `MaStr/batcontrol_ha_addon`?
6. Control-flow changes in `core.py` / `logic/default.py` / `logic/next.py` -> is there a
   matching `DecisionRecord` + `_REASON_EXPLANATIONS` entry + reason-code table update in
   `docs/development/decision-trace.md`? If those files are untouched, item 6 is N/A — say so.
7. New REST/MCP endpoints -> `web/` must stay GET-only; check the Pydantic model has units in
   numeric field descriptions, MCP tool, test, `API_PATHS` in `tests/batcontrol/web/conftest.py`,
   `docs/integrations/rest-api.md`, `frontend/src/lib/api.js`. If `web/` is untouched, N/A.

For large diffs (> ~2000 changed lines), parallelize the deep read with explore subagents:
one for `src/`, one for `tests/`, one for Docker/CI/config/docs wiring. Give each subagent
the checklist items relevant to its files and ask for findings with `file:line` + severity.

## Step 5 — Write the review

Structure (use the user's language for the report, usually German):

```
# Review: `<branch>` gegen `origin/main` (PR #<n>)
## Umfang            - commits, files, +/- lines, topic, base up-to-date?
## Checkliste        - table: item / requirement / verdict (OK, N/A mit Grund, finding)
## Weitere Pruefungen - gates (tests, pylint score), ASCII, py3.11, tmp/, Docker/CI, security
## Findings          - numbered, each with file:line, severity (high/medium/low/info), fix
## Empfehlung        - Approve / Changes requested, with one-line justification
```

Every finding gets `file:line`, a severity, and a concrete suggested change. If an area is
clean, say so in one line — explicit "clean" verdicts are what makes the review trustworthy.

## Step 6 — Ask the user how to deliver the result

Before finishing, ask with the question tool (header "Review-Output"):

- "Im Chat ausgeben" — print the full review in the conversation
- "Als Datei unter /tmp ablegen" — write it to `/tmp/pr-<number>-review-<n>.md`
- "Beides" (recommended) — print in chat AND write the file

For the file: `<number>` is the PR number from step 1 (`gh pr list --head <branch>`), `<n>` is
the next free counter — `ls /tmp/pr-<number>-review-*.md`, use max+1 (start at 1).
Use this exact filename pattern; the user hands these files to other agents.

Then deliver accordingly. If a file was written, state its path in chat.

## Notes

- Never modify the branch under review; the review is read-only (except the /tmp file).
- Do not run the branch's code against real inverters/MQTT — tests and static analysis only.
- If the diff is tiny (< 100 lines), do the whole review inline; subagents are for big diffs.
- Keep the review under ~150 lines in chat; the /tmp file can carry the full detail.
