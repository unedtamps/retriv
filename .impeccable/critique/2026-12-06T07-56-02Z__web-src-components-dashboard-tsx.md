---
target: Retriv frontend redesign (feat/redesign-obsidian-blue)
total_score: 19
max_score: 40
na_heuristics: 
p0_count: 1
p1_count: 3
target_identity: "file:/home/nedo/Projects/Porto/retriv/web/src/components/Dashboard.tsx"
target_fingerprint: "sha256:5b974067f09f64a12f204486b04d25df0181ff12b930d78fce12fd9679fdea6e"
target_path: /home/nedo/Projects/Porto/retriv/web/src/components/Dashboard.tsx
timestamp: 2026-12-06T07-56-02Z
slug: web-src-components-dashboard-tsx
---
Method: Assessment A isolated subagent (63681a1a-807a-4504-b56d-c328cfc43328) · Assessment B deterministic CLI fallback (subagent command blocked on approval; browser overlay skipped — no dev server running)

## Design Health Score

| # | Heuristic | Score | Key Issue |
|---|---|---:|---|
| 1 | Visibility of System Status | 2 | WorkspaceOverview renders phantom 0s while loading, mixes global total with paginated items on line 226, and Chat activeRun ignores other workspaces |
| 2 | Match System / Real World | 2 | Chat says "All workspaces (N)" above "Ask this workspace" / "Reading the workspace…"; raw internals leak (queue depth, run-XXXX, UUID Ref, tool call.name) |
| 3 | User Control and Freedom | 2 | Overview Recent runs and Recently answered rows are non-clickable dead ends; DocumentTable lacks "Clear filters"; textarea disabled while busy |
| 4 | Consistency and Standards | 1 | Half-migrated uppercase font-condensed headings vs tight sentence-case Inter; active filter chips strip border/radius via nav-link-active; inconsistent IDs & status chips |
| 5 | Error Prevention | 2 | Trash2 sits 4px beside RotateCcw (Reindex) in identical 28px icons and stays enabled during deleting; Enter send lacks IME isComposing guard |
| 6 | Recognition Rather Than Recall | 2 | Mobile hides breadcrumb completely; Chat collapses Sources by default behind opaque DOC-XXXX; Overview shows global chat history without workspace labeling |
| 7 | Flexibility and Efficiency | 2 | DocumentTable has no sorting/bulk actions; Chat input fixed rows=1 with no auto-grow; suggestion click doesn't focus/send |
| 8 | Aesthetic and Minimalist Design | 2 | Raw UUID column occupies Column 1 of DocumentTable; up to 5 bordered chips per row; specular shadow-card missing on Overview/Documents; generic dark splash LoginScreen |
| 9 | Error Recovery | 1 | Failed documents and runs show only a crimson badge with no failure reason or Retry CTA; Overview swallows documents.error and runsToday.error |
| 10 | Help and Documentation | 3 | Dedicated Help view and clear privacy microcopy; missing keyboard-shortcut hints and Reindex explanation |
| **Total** | | **19/40** | **Needs Significant Improvement (Half-Migrated Redesign)** |

## Design Specificity Verdict

**LLM assessment**: Retriv's core citation-to-page loop, multi-workspace scope boundary in AppShell, and human-in-the-loop document versioning feel genuinely authored for enterprise document intelligence. However, the Obsidian Precision redesign stopped halfway at the shell and tokens: Overview, Documents, Table, and Login still speak the old uppercase condensed "stamp" dialect, active filter chips lose their borders when clicked, dark mode's signature specular rim is missing outside Chat, and Chat's copy still contradicts its multi-workspace scope.

**Deterministic scan**: `impeccable detect --json web/src` exited 2 with 1 warning: `side-tab` (`border-left: 3px solid var(--color-accent)`) at `web/src/index.css:457` (`.retriv-md blockquote`). Partially a false positive since it targets Markdown blockquotes rather than a card, though toning it to a neutral `2px` hairline (`var(--color-line-strong)`) aligns better with Obsidian Precision. Zero other slop signatures detected. Live browser overlay skipped because no dev server was running / requested.

## Priority Issues

1. **[P0] Finish visual migration & fix broken active filter chips** — `WorkspaceDocumentsPage.tsx:182,356,366,380`, `WorkspaceOverview.tsx:188`, `LoginScreen.tsx:57,63,94,102`, `index.css:275-277,1010-1809`
2. **[P1] Fix silent errors, phantom zeros, and dead-end tables on Overview** — `WorkspaceOverview.tsx:113-176,213-234,288-372`
3. **[P1] Add failure diagnostics, harden delete safety, and fix scanability in DocumentTable** — `DocumentTable.tsx:108-110,159-185,246-325`
4. **[P1] Align Chat multi-workspace copy, expose cited sources, and upgrade composer ergonomics** — `AgentChatPage.tsx:16-20,109-110,147-170,259`, `ChatAnswerCard.tsx:143,200-206`, `index.css:988,1180`
5. **[P2] Keep mobile scope visible & prune filter/sidebar clutter** — `AppShell.tsx:222-250,588-597`, `WorkspaceDocumentsPage.tsx:22,352-401`
