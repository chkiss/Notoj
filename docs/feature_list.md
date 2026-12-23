# Core Product Philosophy

* Retrieval over organization
* Search-first workflow
* Capture and retrieval unified into one action
* Notes feel lightweight and disposable
* Plaintext/Markdown as durable long-term storage
* Offline-first
* Keyboard-centric
* Invisible persistence and synchronization
* Minimal cognitive overhead
* External-tool friendly (Vim, Syncthing, CLI)

---

# Tier 1 — Core Identity Features

## Unified Search/Create Interface

* `/` activates incremental search bar
* Live incremental filtering while typing
* Enter opens selected note, or creates a new note titled with the query when no results match
* Enter and `e` open a note at a configurable position: `first`, `title`, `last_edit` (where the last change was made, Vim's `.` mark: last in time, not lowest in the file), `cursor` (where you left it) or `end`. One setting each (`open_position`, `open_end_position`), defaulting to `cursor` and `end`
* An active search still outranks both and opens on the match; `end` outranks the search, so `e` always lands at the bottom
* `o` creates a blank new note directly (explicit shortcut, complementary to search-to-create)
* `n`/`N` step the preview to the next/previous match, which the preview opens on
* Matching tags are highlighted in the list's tags column, and shown as a `#tag` row atop the preview (`preview_tags`) — so a note that ranked on a tag says why
* `n`/`N` step onto tag hits wherever they're drawn (preview row or tags column), and opening one puts the cursor on the tag in the frontmatter, not on the title
* Markdown pipe tables draw realigned in the preview (`preview_align_tables`) — every row's walls in the same columns, vim-table-mode's `\tr` without rewriting the file
* ESC or Enter exits search mode
* Keyboard-only operation

## Instant Full-Text Search

* Live search updates on every keystroke
* Substring matching
* Query language: every term must match (each word narrows the list), `"quoted phrases"` matched contiguously across line breaks, `-excluded` terms, `a OR b` for either, and `#tag` / `tag:tag` scoped to the note's tags by prefix — mixable in one query
* A scoped term is marked only where it matched: `#work` highlights the tag, never the word in the body, and the pane, the list columns and `n`/`N` all count the same hits
* Fuzzy matching against title and tag words, punctuation ignored
* Typo tolerance: substitutions, deletions, insertions and adjacent transpositions, with the edit budget scaling with the length of the word
* A near-miss shows the word the note actually uses, muted to mark it a guess — and that corrected word is carried into Vim, so `n` and `hlsearch` find it there too
* `⇥`/`⇧⇥` cycle which term of a multi-word query `n`/`N` step through (all → each → all); the result list is untouched, so narrowing navigation never costs you the ranking
* The header names what the selected note matched, per term, with occurrence counts — including the terms that matched nothing (`matched: cat (3), food (0)`), each colored as it is in the panes
* Title weighting
* Result ranking by:

  * exact title match
  * partial title match
  * recency
  * body relevance
  * frequency/history

## Plain Filesystem Storage

* Notes stored as `.md` / `.txt`
* Filesystem is source of truth
* Human-readable and externally editable
* No proprietary storage format
* Kajeroj: subfolders that a marker file (`.notoj-kajero`) ties to a tag; notes are filed into and out of them by that tag, so one tag's notes can sync as their own folder ([`kajeroj.md`](kajeroj.md))

## Automatic Title/Filename Derivation

* First line inferred as title
* Slugified filename generation
* Safe rename semantics
* Filename conflict handling

## Autosave

* Continuous autosave
* Save on focus loss
* Crash-safe persistence
* No manual save flow

## Fast Startup and Interaction

* Near-instant launch
* Low-latency typing
* Immediate search responsiveness
* Optimized for rapid capture

## External File Awareness

* Detect:

  * external edits
  * renames
  * deletions
  * Syncthing updates
  * Vim edits
* Automatic reload/update

## Conflict Preservation

* Merge non-overlapping conflicting edits automatically, against the note's git history
* Leave overlapping edits as a conflict copy for vimdiff instead of guessing
* Preserve all user text
* Clear conflict naming

## Offline-First Operation

* Fully usable offline
* No cloud dependency
* Sync independent from core operation

---

# Tier 2 — Workflow-Critical Features

## Recent Notes

* Recently modified notes list
* Temporal navigation
* Fast return to active notes

## Session Persistence

* Restore selected note on launch

## Fast Note Switching

* Keyboard navigation between notes
* Quick-open behavior
* Recent-note toggle

## Lightweight Tagging

* Inline hashtags
* Searchable tags
* No dedicated taxonomy UI

## Revision History

* Per-note history
* Snapshot recovery
* Undo across sessions

## Deleted Note Recovery

* Trash system
* Restore support
* Delayed permanent deletion

## Similar/Duplicate Detection

* Similar-title detection
* Duplicate-content detection
* Optional surfacing of related notes

## Deep Keyboard Workflow

* Global shortcuts
* Command-driven navigation
* Minimal mouse dependence

---

# Tier 3 — Engineering-Critical Features

## Incremental Search Indexing

* Filesystem watcher
* Background indexing
* Incremental index updates
* Scales to large note collections

## Atomic File Writes

* Temp-write + rename strategy
* Corruption resistance
* Crash resilience

## Unicode Robustness

* UTF-8 correctness
* Safe filename normalization
* Cross-platform compatibility

## Stable Conflict Semantics

* Deterministic conflict handling
* Predictable naming and recovery

## Large Collection Performance

* Efficient handling of:

  * 10k+
  * 50k+
    notes
* Lazy loading
* Virtualized note lists

## Crash Recovery

* Buffer recovery
* Recovery journaling
* Unsaved-state preservation

---

# Tier 4 — Optional Features Compatible with the Philosophy

## Minimal Markdown Preview

* Lightweight preview mode
* No WYSIWYG editor
* No split-pane dependency

## Recipe Mode

* `R` reads a recipe note one step to a page (ch-UI's recipe mode, ported)
* Ingredient names colored in steps, times start a timer, scaling, ticking off
* Vim keys: j/k across lines and pages, ^f/^b, gg/G, counts, / with n/N, u/^r
  for ticks, Enter edits the note at the page
* Reads plain notes: no recipe schema, the note is never changed

## Task Awareness

* Checkbox detection
* Task-focused searches
* Incomplete-task filtering

## Saved Searches

* Persistent search filters
* Smart views without folders

## CLI Integration

* Terminal capture
* Scriptable search/open
* External workflow integration

## Encryption-at-Rest

* Optional encrypted storage
* Sync-compatible design

---

# Features Likely to Harm the Product

## Organizational Complexity

* Deep folder hierarchies
* Mandatory notebooks
* Heavy taxonomy systems

## Rich Text / WYSIWYG

* Rich formatting editors
* Proprietary document models

## Plugin Ecosystems

* Startup slowdown
* Workflow fragmentation
* Reliability degradation

## Database-Only Storage

* Hidden proprietary state
* Reduced portability
* Reduced inspectability

## Heavy PKM Features

* Graph views
* Wiki-link obsession
* Complex backlink systems

## Excessive Metadata

* Mandatory frontmatter
* Structured schemas
* Metadata-first workflows

