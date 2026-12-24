# notoj

A keyboard-driven terminal notes app: search, create, and browse plain
markdown files without leaving the terminal. Retrieval over organization,
plain files over databases, offline-first, friendly to Vim/Syncthing/CLI
workflows.

## Requirements

- Linux terminal, Python 3.8+ (stdlib only, no pip installs)
- `git` (snapshot history) and `vim` (editing, diffs, conflict resolution)
- Optional: Syncthing for multi-machine sync, an [OMDb API key](https://www.omdbapi.com/apikey.aspx)
  for rating tables, cron for the conflict sentinel

## Install

```bash
git clone https://github.com/chkiss/Notoj.git ~/Notoj
bash ~/Notoj/install.sh && source ~/.bashrc
```

`install.sh` is idempotent: clones or updates `~/Notoj`, symlinks `notoj`
into `~/.local/bin`, and adds it to `$PATH` in your bashrc/zshrc.

It then asks two questions, each answerable ahead of time with a flag.

**Auto-update, on by default.** notoj installs a `notoj()` shell function that
pulls this repo in the background on every launch, so you always run the newest
commit. The prompt defaults to yes and a non-interactive run (`curl | bash`)
takes it. So be clear on what that means: the app fetches and runs code from
this repository before each start. Decline with `--no-auto-update`, or by
answering `n`, at install time or any time after: re-running the installer with
the other answer switches it either way. With it off, update by hand with
`git -C ~/Notoj pull`. The symlink runs notoj perfectly well on its own; the
function exists only to pull first.

**Markdown handler.** It also offers to make notoj the default application for markdown files, so
double-clicking a `.md` in a file manager opens notoj in a terminal and
imports it (a file already in the notes directory is just selected). The
prompt only appears on interactive runs; pass `--md-handler` to enable it
non-interactively or `--no-md-handler` to never ask. It installs a desktop
entry at `~/.local/share/applications/notoj.desktop` and registers it with
`xdg-mime`: delete the file and re-run `xdg-mime default <your-editor>.desktop
text/markdown` to undo.

On first launch notoj prompts for your notes directory (created if missing,
saved to `~/.config/notoj/config`) and, if the directory is empty, offers
to import a Simplenote JSON export. Neither prompt appears again.

## Configuration files

| Path | Purpose |
|---|---|
| `~/.config/notoj/config` (or `$XDG_CONFIG_HOME/notoj/config`) | `notes_dir` plus optional editor, display, color and key-remap settings: see [`config.example`](config.example) |
| `~/.config/notoj/omdb_key` | OMDb API key for `scripts/update_ratings.py` (or env `OMDB_API_KEY`) |
| `NOTOJ_NOTES_DIR` (env) | Overrides the notes dir for the companion scripts |

`~/.config/notoj/config` is plain `key = value` lines (`#` comments); booleans
take `true/false/yes/no/on/off/1/0`. The main options:

| Key | Default | What it does |
|---|---|---|
| `notes_dir` | *(set on first run)* | Where notes live: required |
| `default_editor` | `vim` | Editor for opening/creating notes (`$NOTOJ_VIM` wins over it) |
| `tag_editor.<tag>` | *(none)* | Per-tag editor override, e.g. open `#arabic` notes in mlterm, `#hindi` in a GUI editor |
| `open_position` | `cursor` | Where **Enter** opens a note: `first` (line 1), `title`, `last_edit` (where your last change was made, as `g;`/`gi` mean it: change the bottom line then a middle one and this is the middle one), `cursor` (where you left the cursor, from Vim's `"` mark), `end` |
| `open_end_position` | `end` | Where **`e`** opens a note. Same five positions |
| `render_markdown` | `true` | Render light markdown in the preview pane (master switch) |
| `markdown_asterisk` | `true` | Style `*italic*` / `**bold**` |
| `markdown_underscore_italic` | `false` | Style `_italic_` (off leaves `snake_case` alone) |
| `markdown_underscore_bold` | `false` | Style `__bold__` (off leaves `__dunder__` alone) |
| `reshape_arabic` | `true` | Pre-shape Arabic-script text in the list and preview so it isn't isolated |
| `preview_wrap` | `true` | Word-wrap the preview body; off clips each line at the pane edge |
| `preview_tags` | `always` | Show a `#tag` row atop the preview when the search matched a tag: `always`, `narrow` (only when the list's tags column is hidden), `never` |
| `tab_in_search_in_tag_view` | `tags` | In a tag-filter view, whether Tab cycles `tags` or search `terms` (the other takes Shift-Tab) |
| `vim_search_scope` | `term` | With a term singled out, hand Vim just that `term` or the whole `query` (positioning by the term either way) |
| `preview_scroll` | `page` | Lines PgDn/PgUp scroll any preview pane: `page` (full pane height), or a line count; **Shift** halves the step (a smaller interval), **Ctrl** or **Alt** makes it one line (linewise) |
| `preview_select` | `true` | Drag with the left mouse button in the preview pane to copy the selected text — a soft-blue band follows the cursor live while you drag (Claude Code / VS Code style), and wrapped rows unwrap back into their source lines. Presses on the notes list are ignored; any keystroke cancels a selection; **Shift**-drag keeps native terminal selection working. Delivery: OSC 52 first, then wl-copy/xclip/xsel/pbcopy |
| `mouse_scroll` | `true` | Scroll with the mouse wheel or trackpad: over the notes list it scrolls the list (the selected note moves only when it would leave the screen), over the preview it scrolls the note |
| `selection_copy` | `text` | What a preview drag-select copies while markdown is rendered: `text` copies what the band covers as drawn, markers dropped (**alpha** copies as `alpha`); `markdown` adds back the markers of every run the drag wholly covers (`**alpha**`, a whole heading's `#`s), while a run the drag only cuts into still loses its markers |
| `osc52` | `true` | Let copy-to-clipboard use the OSC 52 escape sequence (works over SSH if the terminal permits it); off leaves only the local tools |
| `list_max_w` | `80` | Max width of the left list panel; extra width goes to the preview |
| `tag_display_order` | `freq` | Tag order for display: `freq`, `freq_asc`, `name`, `stored` |
| `hidden_tags` | *(none)* | Tags left out of the list, preview, `T` and `t` (still in the files and in search) |
| `hide_kajero_tag` | `true` | Run inside a kajero, hide its tag, which every note there carries |
| `undo.persist` | `true` | Keep the undo history across sessions |
| `tag_preview` | `true` | Dimmed ghost suffix at the tag prompt previewing what `Tab` would complete to |
| `recipe_tags` | `recipe` | Tags that make a note a recipe for `R` (comma- or space-separated); empty means any note |
| `recipe_zoom` | `true` | Zoom gnome-terminal in for recipe mode, and back out after |
| `recipe_columns` | `60` | Letters a line holds across the screen once zoomed |
| `recipe_width` | `64` | Widest a recipe page's text runs, in columns |
| `recipe_next_step` | `false` | Show the start of the next page under each recipe page |
| `color.<slot>` | *(none)* | Colors for `accent`, `date`, `tag`, `tag_inactive`, `tag_preview`, `preview`, `header`, `match`, `match_fuzzy`, `match_focus_fg`/`_bg`, `footer_bg`, `message_fg`/`_bg`, `recipe_ingredient`, plus the `date_gradient` |
| `key.<action>` | *(none)* | Remap any key, including the `g_` chords |

[`config.example`](config.example) documents every option in full.

## Using notoj

Run `notoj`. The screen is a note list with a preview pane; the footer always
shows the keys that matter in the current view, and `notoj --help` prints the
full keybinding reference. The essentials:

- `/` filters as you type; Enter opens the best match, or creates a new note
  titled with your query if nothing matches. The header says what the selected
  note actually matched and how often, `matched: cat (3), food (0)`, with a
  `~word` naming the spelling behind a near-miss, so a result never leaves you
  guessing why it's there. Matches are highlighted in
  magenta, and the preview pane opens on the first one rather than at the top
  of the note: the hit you're on is shown as a band, the rest as text, and
  `n`/`N` step through them (`o` creates a new note). Enter then opens the note
  in Vim *at that hit*, not back at the first one, with `n`/`N` carrying on
  from there (a quoted `"phrase"` is matched across line breaks too).
- **Query syntax.** Several words mean *all of them* — each word you add
  narrows the list. A quoted `"phrase"` is one term, matched contiguously
  (across a line break too), and mixes freely with plain words:
  `"cat food" vet`. A misspelled word still finds the note through the
  near-miss matching; a quoted phrase never does, since quoting asks for
  exactly that text. A leading `-` excludes — `recipe -draft`,
  `recipe -"cat food"` — and never matches fuzzily, so nothing disappears for
  a reason you can't see. (To search for text starting with a hyphen, quote
  it: `"-v"`.) A bare uppercase `OR` takes either side — `cat OR dog food` is
  (cat or dog) and food — while a lowercase "or" stays an ordinary searchable
  word. `#work` (or `tag:work`) matches the note's *tags* by prefix, instead
  of every note that happens to mention the word.
- With a multi-word query, `Tab`/`Shift-Tab` cycle which term `n`/`N` step
  through: all of them, then each one, then all again. The result list is
  untouched: retyping `/food` would rank a different set of notes, while this
  keeps the set and changes only what counts as a match, in the panes and in
  Vim.
- Views: `g t` trash, `g d` duplicates, `g r` resurface (open loops),
  `T` all tags, `t` notes sharing the selected note's tags, `b` backlinks
  (notes whose `[[wikilinks]]` or `[text](note.md)` links point at the
  selected note: the same links Vim's `gf` follows), `R` recipe mode (see
  below). ESC steps back.
- `h`/`m`/`l` jump to the top/middle/bottom of the visible page in any list;
  at the `#` tag prompt, `Tab` completes against the tags you already use
  (a dimmed ghost suffix previews what it would accept: `tag_preview`).
- `g h`/`H` diff or browse a note's git history; `u`/`Ctrl-r` undo/redo
  trashes, loop-closes, tag additions, and edits, and with `undo.persist`
  on (the default), across sessions too, prompting before it reaches into a
  previous session's changes; `?` shows the full key reference in-app.

### Importing a file

`notoj path/to/draft.md` copies that markdown file into the notes directory,
adopts it as a note, and opens with it selected. Adoption is the same pipeline
an incoming Syncthing file goes through: a BOM and CRLF endings are stripped,
missing frontmatter is filled in, the title comes from the first body line and
the file is renamed to match it, and inline `#hashtags` sync into `tags:`.
The note's `created`/`modified` come from the source file's mtime, so an old
draft keeps its real dates rather than looking like it was written today. The
original is left where it is (`--move` removes it once the copy is committed),
and an existing note is never overwritten: a clashing name imports as
`name (2).md`. Several files can be named at once; the first is selected.

Every import records its provenance in a footer line appended to the note:
`copied from /path/to/draft.md, original untouched`, or
`moved from /path/to/draft.md` under `--move`, without touching the
mtime-derived dates. A path that is already inside the notes directory is not
re-imported: notoj simply opens with that note selected, which makes
`notoj FILE.md` safe to register as the system handler for markdown files
(`install.sh` offers this, or forces it with `--md-handler`).

## Note format

Notes are markdown files with YAML frontmatter (`id`, `created`, `modified`,
`title`, `tags`). The contract external tools should know:

- Vim sessions notoj opens keep each note's undo history after Vim closes,
  in `~/.local/state/notoj/vim-undo` (never beside the note, where it would
  sync), so text lost to a reload can be undone later. A vimrc that already
  sets `undofile` is left alone.
- The first body line is the title, and the filename follows it: editing
  that line renames the file automatically.
- Retitling a note by editing the frontmatter `title:` and *not* the first
  line is caught rather than reverted. In Vim, `:w` asks whether to sync the
  first line to the new title, keep both, or cancel the write (set
  `NOTOJ_NO_TITLE_GUARD=1` to skip the prompt). A retitle arriving from
  another editor is detected on scan — the file is left exactly as written
  and the note lists under the typed title, marked with a red `!` in the
  list and counted in the header (`[2 retitle(s) — g!]`). `g !` walks the
  pending ones, offering the same choice for each.
- A note changed while notoj was closed is adopted at launch the way a
  rescan adopts one that changes while it runs: title from the first line,
  `modified:` from the file's date. Five or more at once are left as they
  are instead, with a warning and a count in the header
  (`[7 to fix — g?]`). `g ?` walks them: adopt each, adopt the rest, open
  it, or skip. The same walk lists any note with a `meetings:` line notoj
  can't read, which is named in a warning when it first appears.
- Inline `#hashtags` sync into the frontmatter `tags:` field on save.
  Fenced code blocks and `` `code` `` spans are exempt, so backtick a literal
  like `` `#B5B5B5` `` to keep it content. Add `notag: true` to the
  frontmatter to opt a whole note out (pasted configs, channel lists);
  in-app tagging with `#` still works there.
- `modified` and the file mtime are kept equal; scripts that edit notes
  should preserve both or notoj will treat the edit as new activity.

## Open loops (resurfacing)

Tag a note `#loop` and it appears in the resurface view (`g r`), the one left
untouched longest at the top. There you can snooze a week (`z`), schedule
precisely (`S`, e.g. `+2w`, `3mo`, `2026-12-01`, or a month, date or
weekday: `dec`, `dec 1`, `12/1`, `fri`), or close the loop
(`x`). Typing `#loop <when>` anywhere in a note's text schedules it from any
device; on save the relative horizon is pinned to an absolute date
(`#loop 3d` → `#loop 2026-06-12`), so re-saving never re-anchors it:
hand-edit that date to reschedule.

## Recipe mode

`R` on a recipe note (one tagged `#recipe`, or whatever `recipe_tags` names)
shows it the way you'd read it at the stove: one step to a page in big type,
with the ingredient names a step uses in periwinkle (`color.recipe_ingredient`)
and its times underlined. In gnome-terminal on X11 it zooms the terminal in
until a line across the screen holds about `recipe_columns` (60) letters, a
whole ingredient line, and zooms back out when you leave; a window that isn't
maximized fills the screen meanwhile and gets its old size back. It uses
gnome-terminal's own zoom over D-Bus, found through `xprop`, `xwininfo` and
`gdbus` (`wmctrl` too, to restore the size inside tmux). The zoom belongs to
the tab but the window's size is shared, so switching to another tab of the
window gives it back its old size, and switching back grows it again; inside
tmux this needs `set -g focus-events on` in `~/.tmux.conf`. In other terminals
the page is the terminal's own size. It
reads the same plain layout as ch-UI's recipe mode on the phone, with the same
rules, so a note that reads well in one reads well in the other: an
`INGREDIENTS` list (amount first on each line), ALL-CAPS group headings such as
`SPICES` that a step can name as a whole, and one numbered step per paragraph.

The keys follow notoj's and Vim's; `?` lists them.

- `j`/`k` go down and up: a line at a time on the ingredients, running onto
  the next or previous page at either end, and a page at a time on a step.
- `J`/`K`, `l`/`h`, `Ctrl-f`/`Ctrl-b`, `Ctrl-d`/`Ctrl-u`, `Space`/`⌫`, the
  arrows and PgDn/PgUp turn the page (on the ingredients too, without going
  line by line); a click on the left third goes back and anywhere
  else forward. `gg`/`G` go to the first or last page, `12G` to page 12, and a
  count repeats a move (`3j`, `2l`).
- `/` searches the recipe, jumping as you type; `n`/`N` go to the next or
  previous page holding the text.
- `i` opens the ingredients from any later step, and `i` (or turning past the
  list's end) goes back to that step.
- On the ingredients, `x` or a click ticks a line off, `u` takes the last tick
  back and `Ctrl-r` makes it again. Ticks last until notoj quits; the note is
  never changed.
- `Enter` opens the note in your editor on the page you're reading; quit the
  editor to come back to the same page.
- `f` follows the page's first link (shown in the accent color), `2f` the
  second: a `[[wikilink]]` or `[text](note.md)` link to another recipe opens it
  in recipe mode, and leaving it comes back here; a link to any other note
  opens it in your editor; a web address opens in the browser (`xdg-open`).
- `t` starts a timer from the page's first time, `2t` from the second, or click
  the time. The countdown shows top right. A second timer replaces the first
  only if you press again within 4 seconds. The timer keeps running after you
  leave recipe mode: the notes list shows the countdown at the right of its
  header, and quitting notoj while it runs asks first, since quitting stops it.
- At zero the alarm rings until you dismiss it: a flashing box covers notoj,
  wherever you are in it, until you press a key; the alarm-clock sound repeats
  every 2 seconds (`paplay`, for up to 30 minutes), even with notoj in a hidden
  tab; and the desktop notification (`notify-send`) is critical, so GNOME keeps
  it up until you close it.
- `s` scales the amounts 1× → 2× → 3× → ½×, in the list and in the steps; a
  count scales by it: `5s` for 5×, `1.5s` for 1½×. Times, temperatures, sizes
  and serving counts stay as written.
- The line under a step (two if needed) lists the amounts it uses but doesn't
  state; `a` shows them in full, group by group.
- A sync or edit that changes the note while it's open is picked up without
  losing your place. `ESC` steps back out of the amounts and the ingredients,
  then leaves; `q` and `R` go straight back to the notes list (`q` doesn't
  quit notoj here, as `:q` in a note doesn't).

## The notes directory, git, and sync

notoj maintains a git repo inside the notes directory and commits every
edit, create, trash, restore, and conflict resolution automatically. It also
keeps a few private files there (auto-gitignored): `.trash/` (trashed
notes), `.notoj_state` (cursor position), `.notoj_review.json` (loop
snoozes), plus editor swap files (`*.swp`, `*.swo`) and Syncthing conflict
copies (`*.sync-conflict-*`), which `git add -A` would otherwise commit on
every keystroke.

Syncing the `.md` files with Syncthing works out of the box: external edits
are detected, reloaded, and committed. A sync-conflict copy whose edits don't
overlap the note's is merged in automatically: the two bodies are three-way
merged against the note's git history, and the status bar says
`<note>: merged a sync conflict`. The rest are surfaced in the header (`c`
resolves them in vimdiff). Either way the conflict copy is committed to
history before it is deleted, so it's always recoverable via `git show`.
`auto_merge_conflicts=false` turns the automatic merge off.

### `.git` must not sync

Each machine commits independently, so syncing git internals corrupts the
repo. On launch notoj finds the enclosing Syncthing folder (the directory
holding `.stfolder`) and prepends a rule to its `.stignore`. The `.md` files
still sync; only git internals stay machine-local.

The rule goes at the folder root because Syncthing ignores `.stignore` in
subdirectories, and it goes first because Syncthing is first-match-wins. It
is written on every machine, since `.stignore` doesn't itself sync. A vault
outside a Syncthing folder gets nothing. `install.sh` can't do any of this,
since the notes directory is chosen on first launch.

### Kajeroj: syncing a subset of the notes

A *kajero* (Esperanto: notebook) is a folder in the vault that holds every
note carrying one tag. Use one to sync part of the vault to a machine that
should see only that part. Declare it with a marker file naming the tag:

```bash
mkdir ~/notes/work
echo 'tag = work' > ~/notes/work/.notoj-kajero
```

From then on the tag decides where a note lives. Tag a note `#work` and
notoj moves it into `work/`; remove the tag and it moves back out. The vault
still lists every note, kajero or not, and searching `#work` shows just that
kajero. Moves are reported on the status bar and committed.

Share `work/` as its own Syncthing folder, and on the other machine set
`notes_dir` to that folder. notoj running there sees only the kajero, and a
note created there gets the tag automatically, so it stays in the kajero.
Syncthing filters by path, so the other machine never receives the names of
notes outside the folder.

If the vault already sits inside a synced folder, notoj adds an ignore rule
for the kajero to that folder's `.stignore`, so the two Syncthing folders
never cover the same files. Devices that should keep receiving the kajero's
notes need the kajero folder shared with them as well.
[`docs/kajeroj.md`](docs/kajeroj.md) has the full rules.

### Repo maintenance

A failed `git gc` writes `.git/gc.log` and then refuses to retry while that
file exists, so one bad run disables repacking for good. Later commits pile
up loose and the repo grows while the notes barely change. Seven Syncthing
temp files left in `.git/objects/` cost one vault 45 MiB of loose objects
against a 3 MiB pack.

On launch notoj removes stray `.syncthing.*.tmp` files and deletes `gc.log`,
letting git's auto-gc resume, but only when every error in the log names
debris it removed. Any other gc failure is left alone.

To check a vault by hand:

```bash
git -C /path/to/notes count-objects -vH   # large `size:` vs `size-pack:` means gc is stalled
cat /path/to/notes/.git/gc.log            # absent is healthy
```

## Companion scripts

### `scripts/update_ratings.py`: rating tables

Maintains a sorted `## Ratings` table (between `ratings:start/end` markers,
idempotent) in `Books.md`, `Movies.md`, and `TV shows.md`, from the plain
`- ` bullets you keep under `##` headings in those notes. Films/shows are
rated via OMDb (RT % for films, IMDb /10 for shows); books get `?` to fill
in by hand. Existing table rows are the source of truth and are preserved.

```bash
python3 scripts/update_ratings.py            # refresh all three notes
python3 scripts/update_ratings.py --dry-run  # show changes without writing
python3 scripts/update_ratings.py PATH       # one note
python3 scripts/update_ratings.py --no-new   # re-sort only; don't add titles
```

Bullet conventions: `- Title   # comment` keeps the comment out of the title
(`# ignore` skips the line; use `# ` with a space so the comment isn't
hashtag-synced), and `- Label: A; B; C` is split into one bullet per title
on the next run.

### `scripts/conflict_sentinel.py`: sync conflicts beyond the notes dir

notoj's `c` only sees `.md` conflicts inside the notes folder. The sentinel
sweeps **every** Syncthing folder (read from
`~/.local/state/syncthing/config.xml`) for any `*.sync-conflict-*` file and
writes one report note: `⚠ Sync conflicts — <host>.md`, tagged
`#syncconflict`, with a unified diff per conflict. It rewrites the note
only when the conflict set changes and deletes it when everything is clean.
Run it hourly:

```
0 * * * * python3 ~/Notoj/scripts/conflict_sentinel.py
```

### `scripts/simplenote_convert_to_md.py`: Simplenote import

Converts a Simplenote JSON export into notoj's markdown format (deleted
notes land in `.trash/`). notoj offers this automatically on first launch
into an empty notes dir; standalone:

```bash
python3 scripts/simplenote_convert_to_md.py <export_dir> [output_dir]
```

## Development

Both suites are stdlib `unittest` and run straight from a clone, with nothing
to install.

```bash
python3 tests/test_notoj.py            # core app tests (798)
python3 tests/test_update_ratings.py   # rating-table tests (39)
```

Both run on every push and pull request (`.github/workflows/tests.yml`).

A tracked `pre-commit` hook runs them before every commit, so a red suite
can't reach the history. Enable it once per clone:

```bash
git config core.hooksPath scripts/hooks
```

It stops at the first failure, and `git commit --no-verify` skips it when you
mean to.

### Layout

| Path | What's in it |
| --- | --- |
| `notoj.py` | The application. One Python file, no dependencies beyond the stdlib. |
| `notoj` | The command. A few lines that start `notoj.py`, so Python can keep it compiled between launches. |
| `scripts/` | Standalone companions: rating tables, the sync-conflict sentinel, the Simplenote importer. |
| `tests/` | Both `unittest` suites. |
| `docs/` | [`feature_list.md`](docs/feature_list.md), the running list of what the app does; [`performance.md`](docs/performance.md), what the preview costs to draw and how to verify a change to it. |
| `install.sh` | Clone-and-symlink installer; see [Install](#install). |
| `config.example` | Every configuration option, documented in full. |
