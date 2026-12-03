---
name: refile
description: Take any .md file (including leftover cards under the retired memory/_local/), run it through the core/config-file guard, propose a core category with the category classifier, then move the file after interactive confirmation and scan for docs that need reference updates. 觸發詞：refile, 歸檔, 手動歸檔, 重新歸位, 歸到應在的地方, 這檔案該放哪, atom 歸類, 移檔歸位, realm 歸檔, 把這個 md 歸位
user-invocable: true
when_to_use: Triggers - refile, file this note, where should this .md go, re-file, move to the atom tree, 觸發詞：refile, 歸檔, 手動歸檔, 重新歸位, 歸到應在的地方, 這檔案該放哪, atom 歸類, 移檔歸位, realm 歸檔, 把這個 md 歸位
metadata:
  pattern: pipeline
---

# Skill: refile (Pipeline)

> File **any `.md`** where it belongs: guards → interactive confirmation → move → doc-sync. Root-layer cards have two homes only: cross-project knowledge in `memory/<category>/`, your own notes in personal. `memory/_local/` is retired: leftover cards there get a core category proposal like any other file.
> All deterministic judgments live in [scripts/refile_classify.py](scripts/refile_classify.py). **This file only orchestrates the interaction; never re-judge the guards by eye.**

## Triggers

- The user runs `/memoryatoms:refile <path-to.md>`
- "Where should this `.md` go", "file this into the atom tree", "re-file this note" (原話例：「這個 `.md` 該放哪」「把這檔歸位／歸到 atom 樹」「幫我重新歸位這份筆記」)

## Iron rules

1. **Guard verdicts always come from the `verdict` of `refile_classify.py`** (logic over semantics; the LLM must not decide on its own whether a file is a core file).
2. `verdict=core_file` → **never move it**. Report the relations, then offer only two choices: abort / escalate to an architecture-level plan.
3. **Get explicit user confirmation before any move** (this skill is interactive, not automatic).
4. **Always run the doc-ref scan after a move** and list the human-facing docs that need syncing.

## Workflow

### Step 1: Get the target path
- **Action**: take `<path>` from the arguments; if missing, ask the user which `.md` to refile.
- **Done when**: you hold a concrete path string.

### Step 2: Classify (run the guard engine)
- **Action**: `python "${CLAUDE_SKILL_DIR}/scripts/refile_classify.py" classify "<path>"`
- **Done when**: exit 0 and the JSON contains a `verdict` field.
- **Branching**: follow the verdict table below; only `classify` proceeds to Step 3.

### Step 3: Move (**only when `verdict=classify` and the user has confirmed**)
- **Action**: pick the tool by `is_indexed_atom` / `looks_like_atom` / `proposed_realm` (see the move decision table).
- **Depends on**: the Step 2 JSON + user confirmation.
- **Done when**: the target is at its new location (index path updated, or the loose original removed).

### Step 4: Post-move doc-sync
- **Action**: `python "${CLAUDE_SKILL_DIR}/scripts/refile_classify.py" docrefs "<old rel path>"`
- If `hits` is non-empty, list the docs that need syncing and propose a reference fix for each (fix after user confirmation, or mark as a todo).
- **Done when**: every hit is listed with a proposed action.

## Verdict branching

| verdict | Action |
|---------|--------|
| `not_found` | Report that the file was not found, ask the user to confirm the path, and stop |
| `core_file` | **Do not move.** Summarize using `signals` + `index_doc_hits` + the atom's `Related`: "this is a core/config file of the atom memory system, role = X, related subsystems = Y/Z", then offer two choices: ① **abort** ② **escalate to an architecture-level change plan** (enter plan mode via EnterPlanMode). Stop |
| `classify` | Go to Step 3 (get confirmation first) |

## Move decision table (`verdict=classify`)

| Case | Action |
|------|--------|
| Leftover local card (`indexed_realm=local`), `proposed_realm=core` | `python "${CLAUDE_PLUGIN_ROOT}/tools/atom-set-realm.py" set <stem> --to-core --category "<proposed_category>"` (done live on the Python side, moves `.access.json` atomically) |
| Loose `.md` with `looks_like_atom=true`, `proposed_realm=core` | Read the content → create it with `atom_write` (`scope=global`, `domain="<proposed_category>"`; for feedback-* titles, domain = the failure topic without the `Failures/` prefix → `memory/Failures/<topic>/`) → confirm the location → delete the original loose file. Knowledge about the memory system itself goes to `domain=cc-memory/<subtopic>`; development history (decisions, numbers, narrative) goes to `_AIDocs/DevHistory/` instead of a card |
| Existing core atom (`indexed_realm=core`) | Leave it and say no move is needed. To move it to another category, use `python "${CLAUDE_PLUGIN_ROOT}/tools/atom-move.py" move <slug> --from memory/<old> --to memory/<new Lv1>[/<Lv2>]` |
| `proposed_realm=unsure` | No category in the closed list fits (`memory/_meta/taxonomy.json`): show the Lv1 list and let the user pick one; if none fits, do not create an atom |
| `proposed_realm=defer` | LLM unavailable or lexicon missing → **do not move**; tell the user to retry later, or ask them to name the category and then use the matching row above |
| `looks_like_atom=false` (TODO / transcript / prose) | **Do not put it in the atom tree** → suggest moving it to `memory/_staging/` or `_AIDocs/` (plain `mv`), with user confirmation |

- After any **create/move**, run `python "${CLAUDE_PLUGIN_ROOT}/tools/sync-memory-index.py" --write` to refresh the catalog.
- If the location `atom_write` reports differs from `proposed_category`, move it with `atom-move.py` as in the table.

## Anti-patterns

- ❌ Not running `refile_classify.py` and judging by eye whether a file is a core file
- ❌ Moving a `core_file` anyway (breaks the bootstrap/config chain)
- ❌ Moving a file without asking the user
- ❌ Skipping the doc-ref scan after the move, leaving dead references in docs
- ❌ Forcing a TODO/transcript into the atom tree

## Notes

- `proposed_category` is already a canonical `<Lv1>[/<Lv2>]` from the closed list (lexicon first, then the local LLM); use it as is.
- `Related` between atoms uses the **slug**, so moving a path does not break it; the only risk is **human-facing docs** that cite a path/filename, which the Step 4 scan catches.
- For the full picture of the engine and its four states (lex / llm / unsure / error), see `skills/refile/scripts/refile_classify.py` (shares `lib.atom_locations.classify_category` with the program writers).
