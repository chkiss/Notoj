#!/usr/bin/env python3
import atexit
import base64
import collections
import ctypes
import calendar
import curses
import decimal
import difflib
import fcntl
import functools
import hashlib
import locale
import math
import os
import glob
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

try:
    import readline

    def _path_completer(text, state):
        expanded = os.path.expanduser(text)
        matches = sorted(glob.glob(expanded + "*"))
        matches = [m + os.sep if os.path.isdir(m) else m for m in matches]
        if text.startswith("~"):
            home = os.path.expanduser("~")
            matches = ["~" + m[len(home):] if m.startswith(home) else m for m in matches]
        try:
            return matches[state]
        except IndexError:
            return None

    readline.set_completer(_path_completer)
    readline.set_completer_delims(" \t\n")
    readline.parse_and_bind("tab: complete")
except ImportError:
    pass

VERSION = os.environ.get("NOTOJ_VERSION", "0.6.0")

# ----------------------------
# Config (~/.config/notoj/config) — simple `key = value` lines, # comments.
# ----------------------------

def _config_file():
    """Path of the config file: $XDG_CONFIG_HOME/notoj/config when that env
    var is set, else ~/.config/notoj/config."""
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(root, "notoj", "config")


CONFIG_FILE = _config_file()   # import-time snapshot; see _config_file()

_config_cache = None

CONFIG_COMMENT_RE = re.compile(r"\s+#(\s.*)?$")


def _read_config():
    """Parse the config file into a {key: value} dict (cached). Lines are
    `key = value`; blank lines and lines starting with `#` are ignored, and
    so is a trailing comment — a `#` after whitespace and followed by a space
    or the line's end, the way config.example annotates its settings. A `#`
    starting a word stays (`hidden_tags = #draft #inbox`)."""
    global _config_cache
    if _config_cache is None:
        _config_cache = {}
        try:
            with open(_config_file(), "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    _config_cache[k.strip()] = CONFIG_COMMENT_RE.sub(
                        "", v.strip()).strip()
        except FileNotFoundError:
            pass
    return _config_cache


def config_get(key, default=None):
    v = _read_config().get(key)
    return default if v is None else v


def config_bool(key, default=False):
    v = config_get(key)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


# --- Key-binding helpers ----------------------------------------------------
# Actions are named (see KEYMAP). A binding is a single key written as one
# character, a name (enter/tab/space/esc), or Ctrl-<letter>. Users rebind with
# `key.<action> = <key>`; this is a TRUE remap — the default stops triggering
# the action unless something is still bound to it.
_KEY_NAMED = {"enter": 10, "return": 10, "tab": 9, "space": 32,
              "esc": 27, "escape": 27}


def _label_to_keycode(label):
    """A key label / config value -> keycode, or None if not a single key."""
    s = (label or "").strip()
    low = s.lower()
    if low in _KEY_NAMED:
        return _KEY_NAMED[low]
    if low.startswith("ctrl-") and len(low) == 6:
        return ord(low[5].upper()) & 0x1f
    if len(s) == 1:
        return ord(s)
    return None


def _keycode_to_label(kc):
    """Keycode -> display label for the help screen."""
    special = {10: "Enter", 13: "Enter", 9: "Tab", 32: "Space", 27: "ESC"}
    if kc in special:
        return special[kc]
    if 1 <= kc <= 26:
        return "Ctrl-" + chr(kc + 96)
    if 32 < kc < 127:
        return chr(kc)
    return "?"


def action_keycode(action, default_label):
    """Effective keycode for an action: the `key.<action>` config override if
    it parses to a single key, else the action's default."""
    v = config_get("key." + action)
    if v:
        kc = _label_to_keycode(v)
        if kc is not None:
            return kc
    return _label_to_keycode(default_label)


# Two-key chord actions: default binding is two characters (prefix + suffix);
# remappable to a different 2-key chord via key.<action> = <two chars>.
CHORD_DEFAULTS = {"goto_top": "gg", "dups_view": "gd",
                  "trash_view": "gt", "resurface": "gr",
                  "hist_diff": "gh", "title_conflicts": "g!",
                  "fixes": "g?"}
CHORD_ACTIONS = set(CHORD_DEFAULTS)


def chord_binding(action):
    """The effective two-character chord for a chord action (spaces ignored;
    falls back to the default if the config value isn't exactly two keys)."""
    v = (config_get("key." + action) or "").replace(" ", "").strip()
    return v if len(v) == 2 else CHORD_DEFAULTS[action]


def build_chord_dispatch():
    """({(kc1, kc2): action}, {prefix_kc, …}) from the chord bindings."""
    chords = {}
    for action in CHORD_DEFAULTS:
        b = chord_binding(action)
        chords[(ord(b[0]), ord(b[1]))] = action
    return chords, {c1 for c1, _c2 in chords}


def action_label(action, default_label):
    """Effective key label for the help screens (chord actions show 'g t')."""
    if action in CHORD_ACTIONS:
        return " ".join(chord_binding(action))
    return _keycode_to_label(action_keycode(action, default_label))


def key_matches(k, kc):
    """True if keypress k triggers keycode kc (Enter accepts both CR and LF)."""
    if kc in (10, 13):
        return k in (10, 13)
    return k == kc


def build_key_dispatch():
    """{action: effective_keycode} for every remappable single-key KEYMAP row
    (chord actions are handled separately, via build_chord_dispatch)."""
    return {action: action_keycode(action, label)
            for _, entries in KEYMAP
            for action, label, _desc in entries
            if action and action not in CHORD_ACTIONS}


# Single source of truth for the key reference: renders both the --help text
# (build_help) and the in-app ? overlay (help_view), so they can't drift.
# Descriptions are single strings; rendering wraps them to the available
# width with the continuation lines indented under the description column.
# Each entry is (action, key, desc). `action` is a stable id for remappable
# single-key rows (the displayed key comes from the effective binding); None
# marks fixed rows (navigation, readline editing, 2-key chords) that aren't
# remappable in this pass.
KEYMAP = [
    ("Navigation", [
        (None, "j / ↓", "move down"),
        (None, "k / ↑", "move up"),
        ("goto_top", "g g", "jump to top"),
        (None, "G", "jump to bottom"),
        (None, "h / m / l", "jump to the top / middle / bottom of the visible page"),
        (None, "Ctrl-f/b", "page down / up"),
        (None, "Ctrl-d/u", "half-page down / up"),
        (None, "PgDn/PgUp", "scroll preview pane; Shift = half a page, "
              "Ctrl or Alt = one line"),
        (None, "ESC", "step back (prompt → filter → view)"),
    ]),
    ("Notes", [
        ("open", "Enter", "open note in Vim: at the match the preview is on "
              "when a search is active (n/N move it), else at the configured "
              "open_position (default: where you left the cursor)"),
        ("open_end", "e", "open note in Vim at the last line "
              "(open_end_position)"),
        ("new", "o", "create new blank note (o as in vim's open-a-new-line; "
              "n/N are the search-match keys)"),
        ("trash", "d", "trash selected note"),
        ("undo", "u", "undo last trash, loop-close (x), tag addition, or note edit"),
        ("redo", "Ctrl-r", "redo last undone action"),
    ]),
    ("Search", [
        ("search", "/", "enter search mode"),
        (None, "<type>", "filter notes live (any language — UTF-8 input is accepted)"),
        (None, "<a> <b>", "every term must match — each word narrows the list"),
        (None, '"phrase"', "quoted = strict phrase (contiguous, crosses whitespace)"),
        (None, "-<term>", "exclude the notes containing it (never fuzzy)"),
        (None, "<a> OR <b>", "either term (uppercase OR; lowercase 'or' is a word)"),
        (None, "#tag", "match the note's tags only, by prefix (also tag:tag)"),
        (None, "←/→", "move the edit cursor; Home/End jump to start/end"),
        (None, "Ctrl-a/e/b/f", "readline motion: start / end / back / forward"),
        (None, "Ctrl-w/u/k/d", "kill: prev word / to start / to end / char ahead"),
        (None, "Alt-b/f", "word motion: back / forward one word"),
        (None, "Alt-d/⌫", "delete word ahead / word behind"),
        (None, "Enter", "open match, or create new note titled with query"),
        ("match_next", "n", "jump the preview to the next search match (wraps); "
              "the preview already opens on the first one"),
        ("match_prev", "N", "jump the preview to the previous search match"),
        (None, "⇥ / ⇧⇥", "cycle which term of a multi-word query n/N steps "
              "through: all of them → each one → all again (Shift-Tab walks "
              "back). The result list doesn't change — only what counts as a "
              "match does, in the panes and in Vim. In a tag view Tab stays "
              "with the tags and this moves to Shift-Tab (tab_in_search_in_tag_view)"),
    ]),
    ("Sorting (applies in every view; shown in the header)", [
        ("sort", "s", "cycle sort: relevance (default) → title → created → modified"),
        ("sort_reverse", "r", "reverse sort order"),
    ]),
    ("Tags", [
        ("tag", "#", "add tags to the selected note (space-separated)"),
        (None, "Tab", "at the tag prompt, a dimmed preview shows the tag you "
              "would complete to as you type (most-used first); Tab accepts it "
              "and cycles the next match, Shift-Tab cycles back, Tab on an empty "
              "word browses them all. Disable with tag_preview=false."),
        ("tag_repeat", ".", "repeat the last change on the selected note — the tag "
              "addition, or the loop schedule (S) while resurfacing, whichever "
              "you made last"),
        ("tag_filter", "t", "filter to notes sharing the selected note's tags; Tab cycles "
              "the filter: all of them → each single tag"),
        ("tag_browse", "T", "browse all tags, most recently used first (Enter filters by "
              "the chosen tag; / searches; s cycles sort: recent → count → name)"),
    ]),
    ("Resurface (open loops)", [
        ("resurface", "g r", "toggle resurface view (notes tagged #loop, most stale first)"),
        ("snooze", "z", 'snooze loop a week (quick "not now")'),
        ("schedule", "S", "schedule loop (set when to resurface: +2w, 3mo, dec, 12/1, fri, 2026-12-01…); "
              ". repeats the last one down the queue"),
        ("loop_done", "x", "mark loop done (removes #loop tag)"),
        (None, "#loop 2w", "typed anywhere in a note's text schedules it as a loop; "
                     "relative horizons are pinned to a date on save "
                     "(#loop 2026-06-23)"),
    ]),
    ("Other views", [
        ("trash_view", "g t", "trash (u restores; editing a trashed note restores it)"),
        ("dups_view", "g d", "duplicates (notes sharing a title)"),
        ("title_conflicts", "g !", "resolve notes whose frontmatter title: was retitled by "
              "hand while the first line (which the title is normally derived from) was "
              "left alone — for each, sync the first line to the title, keep both, or "
              "open it. Such notes are marked with a red ! in the list and counted in "
              "the header"),
        ("fixes", "g ?", "walk the notes left to fix, counted in the header: notes "
              "changed while notoj was closed, which launch leaves unadopted when "
              "5 or more arrive at once (adopt each, adopt the rest, open it, or "
              "skip), and notes with a meetings: line notoj can't read"),
        ("recipe", "R", "recipe mode: the selected note one step to a page in big "
              "type (gnome-terminal zooms in), ingredient names colored, times as "
              "timers (t, 2t for the second, or click; the alarm rings until a "
              "key). Vim keys: j/k, J/K and h/l by page, ^f/^b, gg/G, counts, / "
              "with n/N, f follows a link; i for the ingredients and back, "
              "x or a click ticks one off (u/^r undo/redo), s to cycle "
              "1×/2×/3×/½× or 5s for 5×, a for the step's amounts, Enter edits "
              "at the page, ? lists the keys. Notes tagged #recipe "
              "(recipe_tags); q, R or ESC goes back to the notes"),
        ("backlinks", "b", "backlinks: notes linking to the selected one via [[wikilinks]] "
              "or [text](note.md) links (Enter jumps to the linking note; / searches)"),
        ("help", "?", "this key reference"),
    ]),
    ("Other", [
        ("hist_diff", "g h", "diff vs previous version (vimdiff)"),
        ("hist_browse", "H", "browse full history with diff preview (/ searches messages)"),
        ("conflict", "c", "resolve next Syncthing conflict (vimdiff)"),
        ("quit", "q", "quit"),
    ]),
]

HELP_KEY_W = 12   # description column starts at 4 (indent) + this


def wrap_help(text, width):
    """Wrap one help description to `width`.

    break_on_hyphens is off. With it on, textwrap splits a compound word at its
    hyphen to fill a line — "most-used" becomes "most-" / "used" in a narrow
    terminal and stays whole in a wide one — so the same reference is made of
    different WORDS at different widths. That breaks the contract the help
    screens are built on: `--help` and the in-app `?` overlay are two renderings
    of one KEYMAP, and resizing may re-break the lines but must never re-word
    them."""
    return textwrap.wrap(text, width, break_on_hyphens=False)


def build_help(width=None):
    """The --help text, rendered from KEYMAP; long descriptions wrap to the
    terminal width with continuation lines under the description column."""
    if width is None:
        width = shutil.get_terminal_size((80, 24)).columns
    desc_w = max(20, width - 4 - HELP_KEY_W)
    lines = [f"notoj {VERSION} — keyboard-driven terminal notes", "",
             "Usage: notoj [--help] [--version] [--move] [FILE.md ...]", ""]
    opt_w = 10
    for label, desc in (
        ("FILE.md", "copy the file into the notes dir, adopt it as a note "
                    "(frontmatter, title, tags), record where it was copied "
                    "from in a footer line, and start with it selected; a "
                    "file already in the notes dir is just selected; "
                    "repeatable, and the first one is the one selected"),
        ("--move", "remove each source file once its copy is committed"),
        ("--version", "print the notoj version and exit"),
    ):
        first, *rest = wrap_help(desc, max(20, width - 2 - opt_w))
        lines.append(f"  {label:<{opt_w}}{first}")
        lines.extend(f"  {'':<{opt_w}}{r}" for r in rest)
    lines += ["", "Keybindings:"]
    for section, entries in KEYMAP:
        lines.append(f"  {section}")
        for action, key, desc in entries:
            label = action_label(action, key) if action else key
            first, *rest = wrap_help(desc, desc_w)
            lines.append(f"    {label:<{HELP_KEY_W}}{first}")
            lines.extend(f"    {'':<{HELP_KEY_W}}{r}" for r in rest)
        lines.append("")
    lines.append("Notes live in the directory set in ~/.config/notoj/config.")
    return "\n".join(lines) + "\n"


HELP = build_help()

NOTES_DIR = ""
TRASH_DIR = ""
STATE_FILE = ""
REVIEW_FILE = ""
UNDO_LOG = ""        # local append-only undo journal; set in main()
SESSION_ID = ""      # "<pid>-<launch-ts>", stamped on each persisted action
STALE = object()     # undo/redo sentinel: the note changed under the action
TITLE_MAX = 72

# Open loops: notes tagged with this are surfaced in resurface mode (gr).
LOOP_TAG = "loop"
# Quick-snooze horizon, in days: "not this review, show me again soon." Unlike a
# spaced-repetition ladder this does NOT grow — an open loop's natural cadence is
# something only you know, so explicit scheduling (S) sets longer horizons.
SNOOZE_DAYS = 7

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

# Left-to-right mark, written ahead of the list's date columns so a terminal
# that does bidi (VTE) can't pull the date into an Arabic title's RTL run.
# Off by default on macOS: a terminal that gives the mark a column puts every
# cell after it one column right of where curses thinks it is, and where the
# row is written in one run (the tags reaching the divider) the divider moves.
def _bidi_mark():
    return "\u200e" if config_bool("bidi_marks", sys.platform != "darwin") else ""


LRM = _bidi_mark()

# ----------------------------
# Time utils
# ----------------------------

def fmt(ts):
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def ago(ts):
    if not ts:
        return "-"

    diff = int(datetime.now().timestamp() - float(ts))

    if diff < 60:
        return f"{diff}s"
    if diff < 3600:
        return f"{diff // 60}m"
    if diff < 86400:
        return f"{diff // 3600}h"

    days = diff // 86400
    if days < 90:
        return f"{days}d"

    months = days // 30
    if months < 24:
        return f"{months}mo"

    years, rem_months = divmod(months, 12)
    return f"{years}y{rem_months}mo" if rem_months else f"{years}y"


# ----------------------------
# Load notes
# ----------------------------

def yaml_scalar(value):
    if not value:
        return '""'
    need_quote = any(c in value for c in ':#{}[]|>&*!,')
    need_quote = need_quote or value[0] in '"\'%@`'
    need_quote = need_quote or value.lower() in ('true', 'false', 'yes', 'no', 'null', '~')
    if need_quote:
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return value


def slugify(title):
    # Replace characters that are illegal in filenames on Windows and on
    # Android/FAT/exFAT storage (sdcardfs) so notes sync to phones and copy to
    # USB drives without failing: < > : " / \ | ? * and ASCII control
    # characters (including NUL). Leaving any of these in a filename causes
    # Syncthing pulls to the phone to fail permanently.
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '-', title)
    # Collapse whitespace; drop a leading dot (hidden file) plus any leading
    # space it exposes; trim trailing spaces, dots and dashes (trailing dot and
    # space are also illegal/stripped on Windows & Android).
    safe = re.sub(r'\s+', ' ', safe).strip().lstrip('.').strip().rstrip(' .-')
    return safe or 'untitled'


def iso_to_ts(s):
    if not s:
        return 0.0
    # Fast path for the exact stamp notoj writes itself. strptime costs ~20us
    # and load() calls this twice per note, so on a big vault the general
    # parser is a measurable share of startup. Anything not of this exact
    # shape falls through to strptime unchanged.
    try:
        if (len(s) == 20 and s[4] == "-" and s[7] == "-" and s[10] == "T"
                and s[13] == ":" and s[16] == ":" and s[19] == "Z"):
            return float(calendar.timegm((
                int(s[0:4]), int(s[5:7]), int(s[8:10]),
                int(s[11:13]), int(s[14:16]), int(s[17:19]), 0, 0, 0)))
    except ValueError:
        pass
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _parse_flow_list(inner):
    """Parse the inside of a YAML flow sequence (e.g. 'a, b, "c, d"') into a
    list of strings, respecting quotes so commas inside a quoted item don't
    split it. Inside double quotes a backslash escapes the next character, so
    '"a \\"b\\" c"' stays one item. Blank items (a trailing comma) are dropped."""
    items = []
    buf = ""
    quote = None
    escaped = False
    for ch in inner:
        if quote:
            buf += ch
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            buf += ch
        elif ch == ",":
            items.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip() or items:
        items.append(buf)

    cleaned = []
    for it in items:
        it = it.strip()
        if not it:
            continue
        if len(it) >= 2 and it[0] == '"' and it[-1] == '"':
            it = it[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif len(it) >= 2 and it[0] == "'" and it[-1] == "'":
            it = it[1:-1].replace("''", "'")
        if it:
            cleaned.append(it)
    return cleaned


# A block-list item line. YAML lets the dash sit at any indent, including
# none (`tags:\n- a`), and other tools write it that way.
LIST_ITEM_RE = re.compile(r"\s*- ")


def parse_frontmatter(text):
    result = {}
    lines = text.splitlines()
    i = 0
    current_list_key = None

    while i < len(lines):
        line = lines[i]

        if current_list_key is not None and LIST_ITEM_RE.match(line):
            item = line.lstrip()[2:].strip()
            if len(item) >= 2 and item[0] == item[-1] == '"':
                item = item[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            elif len(item) >= 2 and item[0] == item[-1] == "'":
                item = item[1:-1].replace("''", "'")
            result[current_list_key].append(item)
            i += 1
            continue

        current_list_key = None

        if ":" not in line:
            i += 1
            continue

        key, _, raw = line.partition(":")
        key = key.strip()
        raw = raw.strip()

        if raw == "":
            result[key] = []
            current_list_key = key
        elif len(raw) >= 2 and raw[0] == "[" and raw[-1] == "]":
            result[key] = _parse_flow_list(raw[1:-1])
        else:
            if raw.startswith('"') and raw.endswith('"'):
                raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            result[key] = raw

        i += 1

    return result


def derive_title(body):
    """First non-empty line of the body, with a leading markdown heading
    marker (#, ##, ...) stripped, capped at TITLE_MAX."""
    for line in body.split("\n"):
        s = line.strip()
        if s:
            s = re.sub(r"^#{1,6}\s+", "", s)
            # rstrip so a cut that lands on whitespace can't leave a trailing
            # space — YAML strips it on read-back, which would otherwise make
            # title_changed perpetually true and rewrite the note every scan.
            return s[:TITLE_MAX].rstrip()
    return ""


def title_hand_edited(path, fm_title, derived):
    """Whether the frontmatter `title:` looks hand-edited away from the body's
    first line — the one case where adopting the derived title would silently
    throw away what the user typed.

    The title is normally derived from the first body line, so `title:` is
    notoj's own output and is never worth preserving. The exception is a note
    someone retitled by editing the frontmatter and not the first line: adopting
    the derived title there reverts their edit and renames the file back.

    With no pre-edit copy to compare against (an external editor's change
    arrives as a finished file), the durable signal is the *filename*: notoj
    names every note after the slug of the title it last adopted, so a `title:`
    that still slugifies to the file's stem is notoj's, while one that doesn't
    was typed by hand since. A collision suffix — " (2)", " (3)" — is stripped
    first, since unique_dest adds it without the title changing.

    An empty/absent `title:` is never a hand edit (that's an un-adopted file
    with a partial frontmatter block, which backfills normally). Measured
    against the author's 1244-note corpus this flags nothing that isn't one."""
    if not fm_title or not derived or derived == fm_title:
        return False
    stem = os.path.splitext(os.path.basename(path))[0]
    base = re.sub(r" \(\d+\)$", "", stem)
    return slugify(fm_title) not in (stem, base)


def title_differs(path, fm_title, derived):
    """Whether `derived` (the body's first line, from derive_title) should
    replace the note's `title:`. Not when it's empty or the same, not for a
    hand edit (title_hand_edited), and not when it is only `fm_title` cut at
    TITLE_MAX the way derive_title cuts: a title written whole past the cap
    would otherwise lose its tail on every adoption."""
    return (bool(derived) and derived != fm_title
            and fm_title[:TITLE_MAX].rstrip() != derived
            and not title_hand_edited(path, fm_title, derived))


def read_note_text(path):
    """A note's text, read the tolerant way: utf-8-sig drops a leading BOM if
    present, and CRLF/CR are normalized to LF. Returns None if unreadable.

    load(), load_md() and sync_hashtags() all need the same bytes, and used to
    open the file once each. This is the single read they share; the callers
    below take an optional `text` so an already-read note is not read again.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
    except Exception:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load_md(path, text=None):
    try:
        # ensure_canonical() persists BOM/CRLF normalization on disk during
        # adoption, but reading tolerantly here keeps a not-yet-canonicalized
        # file loadable too.
        if text is None:
            text = read_note_text(path)
        if text is None:
            return None

        if not text.startswith("---\n"):
            return None

        end = text.find("\n---\n", 4)
        if end == -1:
            return None

        meta = parse_frontmatter(text[4:end])
        body_start = end + 5
        body = text[body_start:]
        if body.startswith("\n"):
            body = body[1:]
            body_start += 1

        body_title = derive_title(body)
        fm_title = meta.get("title") or ""
        # A hand-edited title: outranks the first body line here, so the list,
        # search and preview show what the user typed rather than the line
        # their edit was about to be reverted to. normalize_external_note
        # leaves both the field and the filename alone in this state; the
        # flag is what the UI prompts on when the note is opened.
        conflict = title_hand_edited(path, fm_title, body_title)

        return {
            "path": path,
            "content": body,
            # File line the body starts on (0-based), so a position found in
            # `content` can be turned back into a line number in the file —
            # what lets Vim open on the match the preview was showing.
            "body_line": text.count("\n", 0, body_start),
            # The frontmatter as written, for the same reason: a match on a
            # tag has to be located in the file, and the tags may be a flow
            # list on one line or a block list spread over several.
            "fm_text": text[4:end],
            "title": (fm_title if conflict else body_title) or fm_title or "",
            # Set when title: was retitled by hand and the first body line was
            # not: the two disagree and neither has been clobbered yet.
            "title_conflict": conflict,
            "body_title": body_title,
            # title: and modified: as written, for load() to tell whether
            # adopting the note would change them (adoption_edits).
            "fm_title": fm_title,
            "fm_modified": meta.get("modified") or "",
            "tags": meta.get("tags") or [],
            "meetings": note_meetings(meta.get("meetings")),
            "meetings_bad": bad_meetings(meta.get("meetings")),
            "pin_with": note_names(meta.get("pin_with")),
            "system_tags": meta.get("system_tags") or [],
            "modificationDate": iso_to_ts(meta.get("modified")),
            "creationDate": iso_to_ts(meta.get("created")),
            "id": meta.get("id") or "",
            "version": meta.get("version"),
        }
    except Exception:
        return None


def ensure_canonical(path):
    """Rewrite an external file to canonical UTF-8: strip a leading BOM and
    convert CRLF/CR line endings to LF.

    Windows editors and some LLM/export pipelines emit a UTF-8 BOM or CRLF
    endings. Either one hides the frontmatter fence from every
    startswith("---\\n")/find("\\n---\\n") check — a leading BOM makes the file
    start with "\\ufeff---", and CRLF makes the first line "---\\r" — so the
    note is left unadopted or, worse, gets a second frontmatter block prepended.
    Running this first in the adoption pipeline makes every downstream parse see
    plain LF text. Preserves mtime so the cleanup never reads as a fresh edit.

    Returns the note's canonical text, rewritten or already clean, so a caller
    that is about to parse the note can use it instead of reading the file a
    second time. None when the file can't be read, isn't UTF-8 (left alone),
    or couldn't be rewritten — the caller then falls back to read_note_text."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return None

    had_bom = raw.startswith(b"\xef\xbb\xbf")
    body = raw[3:] if had_bom else raw
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None  # not UTF-8 — leave it alone rather than corrupt it
    if not had_bom and "\r" not in text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    try:
        st = os.stat(path)
        atomic_write(path, text)
        os.utime(path, (st.st_atime, st.st_mtime))
    except Exception:
        return None
    return text


def ensure_frontmatter(path):
    """Adopt an external .md file that has no frontmatter by prepending a
    minimal block, so it shows up in notoj. Files that already start with a
    frontmatter marker are left untouched."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return

    if text.startswith("---\n"):
        return

    try:
        ts_iso = datetime.fromtimestamp(
            os.path.getmtime(path), tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        ts_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    frontmatter = (
        f"---\n"
        f"id: {uuid.uuid4().hex}\n"
        f"created: {ts_iso}\n"
        f"modified: {ts_iso}\n"
        f"version: 1\n"
        f"tags: []\n"
        f"---\n"
    )
    try:
        st = os.stat(path)
        atomic_write(path, frontmatter + "\n" + text)
        # Keep the original mtime: created/modified above are derived from it,
        # and mtime == modified means adoption never reads as a fresh edit.
        os.utime(path, (st.st_atime, st.st_mtime))
    except Exception:
        pass


def ensure_id(path):
    """Guarantee a non-empty id: in the frontmatter (insert one if missing).

    Per-note state is keyed by id — loop snoozes in the review file — so notes
    with an empty id would silently share state. Preserves the file mtime so
    the insertion doesn't read as an edit."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return

    if not text.startswith("---\n"):
        return
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return

    meta = parse_frontmatter(text[4:fm_end])
    if meta.get("id"):
        return

    fm_lines = [
        line for line in text[4:fm_end].splitlines()
        if not (line.startswith("id:") and not line.split(":", 1)[1].strip())
    ]
    fm_lines.insert(0, f"id: {uuid.uuid4().hex}")
    try:
        st = os.stat(path)
        atomic_write(path, "---\n" + "\n".join(fm_lines) + text[fm_end:])
        os.utime(path, (st.st_atime, st.st_mtime))
    except Exception:
        pass


# ----------------------------
# Kajeroj — tag-filed subfolders (docs/kajeroj.md)
# ----------------------------

# A direct subfolder of the vault holding this file is a kajero: the home of
# every note carrying the tag the file names.
KAJERO_MARKER = ".notoj-kajero"


def kajero_tag(d):
    """The tag the kajero at `d` files, or None when `d` holds no marker. The
    marker is `key = value` lines like the config; a missing or empty `tag`
    falls back to the folder name, and a leading `#` is dropped."""
    try:
        with open(os.path.join(d, KAJERO_MARKER), "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    tag = ""
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == "tag":
            tag = v.strip().lstrip("#").strip()
    return tag or os.path.basename(os.path.normpath(d))


def kajeroj(root=None):
    """{folder path: tag} for every kajero directly under the vault `root`
    (default NOTES_DIR). Empty when the root is itself a kajero: notoj running
    inside one sees a plain vault, and a kajero inside a kajero is not one."""
    root = root or NOTES_DIR
    if not root or kajero_tag(root) is not None:
        return {}
    out = {}
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return out
    for e in entries:
        if e.name.startswith(".") or not e.is_dir():
            continue
        tag = kajero_tag(e.path)
        if tag is not None:
            out[e.path] = tag
    return out


def note_dirs(root=None):
    """Every folder holding notes: the vault root, then its kajeroj."""
    root = root or NOTES_DIR
    if not root:
        return []
    return [root] + list(kajeroj(root))


def note_files(root=None):
    """Paths of every *.md note file in the vault root and its kajeroj."""
    out = []
    for d in note_dirs(root):
        out.extend(glob.glob(os.path.join(d, "*.md")))
    return out


# Paths place_note() moved this session, old -> new, so a cursor still aimed
# at the old path lands on the note. And the status lines its moves left for
# the UI to show; the caller drains the list.
KAJERO_MOVED = {}
KAJERO_MSGS = []


def tag_in_history(note_id, tag):
    """Whether the note's last committed version carried `tag`. Found by its
    id in HEAD rather than by path, so a note renamed or moved since the
    commit is still recognised. False when there is no such version."""
    if not note_id:
        return False
    line = f"id: {note_id}"
    try:
        r = subprocess.run(
            ["git", "grep", "-z", "-F", "-e", line, "HEAD", "--", "*.md"],
            cwd=NOTES_DIR, capture_output=True, text=True)
    except OSError:
        return False
    # Hits come back as HEAD:<path>NUL<matched line>. git grep has no
    # whole-line flag, so the exact match is checked here.
    refs = []
    for hit in r.stdout.splitlines():
        ref, _, rest = hit.partition("\0")
        if rest == line:
            refs.append(ref)
    want = tag.lower()
    for ref in refs:
        try:
            shown = subprocess.run(["git", "show", ref], cwd=NOTES_DIR,
                                   capture_output=True, text=True)
        except OSError:
            return False
        text = shown.stdout
        end = text.find("\n---\n", 4) if text.startswith("---\n") else -1
        if end == -1:
            continue
        tags = parse_frontmatter(text[4:end]).get("tags") or []
        if isinstance(tags, str):
            tags = [tags]
        if any(t.lower() == want for t in tags):
            return True
    return False


def live_path(path):
    """Where a note recorded at `path` lives now, following this session's
    kajero moves. An action recorded before a move in an earlier session
    keeps its old path and fails as any action on a vanished note does,
    rather than guessing at a same-named file elsewhere."""
    seen = set()
    while path in KAJERO_MOVED and path not in seen:
        seen.add(path)
        path = KAJERO_MOVED[path]
    return path


def _kajero_move(path, dest_dir, msg):
    dest = unique_dest(os.path.basename(path), dest_dir)
    os.rename(path, dest)
    KAJERO_MOVED[path] = dest
    move_edit_mark(path, dest)
    KAJERO_MSGS.append(msg)
    return dest


_abs_dirs = {}


def _abs_dir(d):
    """os.path.abspath for a folder, remembered: load() places every note, and
    they all sit in the same few folders. A relative path is resolved each
    time, since its answer depends on the working directory."""
    if not os.path.isabs(d):
        return os.path.abspath(d)
    a = _abs_dirs.get(d)
    if a is None:
        a = _abs_dirs[d] = os.path.abspath(d)
    return a


def place_note(path, ks=None, n=None):
    """File a note into the folder its tags name, at the vault root. Returns
    (final path, whether anything changed). `ks` is kajeroj() and `n` the
    loaded note when the caller already has them, so a pass over every note
    lists the vault once and reads no note twice.

    A note tagged for one kajero moves into it. A note inside a kajero without
    its tag moves out when its last committed version had the tag (the tag was
    removed) and is tagged otherwise (a new arrival: written on a machine that
    sees only the kajero, or dropped into the folder by hand). A note tagged
    for two kajeroj stays put. Notes open in another notoj's editor are left
    for a later scan.

    Inside a kajero there is nowhere to move a note, so only the tagging
    half applies: a note without the tag gets it unless its history shows
    the tag was removed here, which the vault root acts on when it syncs."""
    ks = {_abs_dir(d): t for d, t in (kajeroj() if ks is None else ks).items()}
    if not ks:
        own = kajero_tag(NOTES_DIR) if NOTES_DIR else None
        if own is None:
            return path, False
        ks = {os.path.abspath(NOTES_DIR): own}
        if os.path.dirname(os.path.abspath(path)) not in ks:
            return path, False
    n = n or load_md(path)
    if not n:
        return path, False
    have = {t.lower() for t in n.get("tags") or []}
    wanted = [d for d, t in ks.items() if t.lower() in have]
    here = _abs_dir(os.path.dirname(path))
    stem = _stem(path)

    if len(wanted) > 1:
        names = ", ".join(os.path.basename(d) + "/" for d in wanted)
        KAJERO_MSGS.append(f"{stem}: tagged for {names}; left in place")
        return path, False
    if wanted and here == wanted[0]:
        return path, False
    if not wanted and here not in ks:
        return path, False
    if edit_locked(path):
        return path, False
    if wanted:
        name = os.path.basename(wanted[0])
        return _kajero_move(path, wanted[0],
                            f"{stem}: moved into {name}/"), True
    name = os.path.basename(here)
    if tag_in_history(n.get("id"), ks[here]):
        if here == os.path.abspath(NOTES_DIR):
            return path, False       # inside the kajero: the root moves it
        return _kajero_move(path, NOTES_DIR,
                            f"{stem}: moved out of {name}/"), True
    if not add_tags_keep_date(path, [ks[here]]):
        return path, False
    KAJERO_MSGS.append(f"{stem}: tagged #{ks[here]} (new in {name}/)")
    return path, True


def fm_housekeeping(fm_lines):
    """(has_created, has_modified, has_version) for a frontmatter block's
    lines: the housekeeping fields normalize_external_note backfills. A line
    scan, not a parse — load() asks this of every note at startup. Title is
    not one of them: normalize adopts a title from the body when there is
    one, and a note with no body has none to adopt, so testing for it would
    send that note through normalize on every launch."""
    return (any(l.startswith("created:") for l in fm_lines),
            any(l.startswith("modified:") for l in fm_lines),
            any(l.startswith("version:") for l in fm_lines))


def fm_incomplete(fm_text):
    """Whether a frontmatter block lacks a field normalize_external_note
    would backfill — the same test it makes, so a note that passes here is
    one it would leave alone."""
    return not all(fm_housekeeping(fm_text.splitlines()))


def load():
    notes = []
    pending = []   # indexes into notes of those adopting would edit
    ks = kajeroj()

    for f in note_files():
        if CONFLICT_RE.match(os.path.basename(f)):
            continue  # Syncthing conflict copy — handled by find_conflicts()/`c`, never adopted as a note
        # One read per note, reused by every step below. Each step that
        # rewrites the file drops it back to None so the next parse re-reads
        # rather than working from text that is now stale on disk. Those
        # rewrites are the rare adoption paths; the common case is a settled
        # note that is opened exactly once.
        text = ensure_canonical(f)
        if text is None:
            text = read_note_text(f)
        n = load_md(f, text)
        if n is None:
            ensure_frontmatter(f)
            text = None
            n = load_md(f)
        if n and not n.get("id"):
            ensure_id(f)
            text = None
            n = load_md(f)
        # A note that arrived with only part of a frontmatter block (a prep
        # note written with just its meetings:, while notoj wasn't running)
        # gets the rest now, as the rescan would have given it: created and
        # modified from the mtime, version 1, and title from the first line.
        # Without this it showed no dates and sorted as the oldest note.
        if n and fm_incomplete(n.get("fm_text") or ""):
            f = normalize_external_note(f) or f
            text = None
            n = load_md(f)
        if n:
            # Catch inline #hashtags on notes that predate this session: the
            # incremental rescan only normalizes files it sees appear or change
            # while running, so a note already on disk at startup is otherwise
            # loaded verbatim and never gets its body tags synced. Reload only
            # when the sync actually rewrote the file.
            if sync_hashtags_keep_date(f, text):
                n = load_md(f)
            f, placed = place_note(f, ks, n)
            if placed:
                n = load_md(f) or n
            if adoption_due(n):
                pending.append(len(notes))
            notes.append(n)

    # Notes changed outside notoj while it was closed: the rescan would have
    # adopted each as it arrived (title from the first line, modified from
    # the mtime). A few are adopted now the same way. ADOPT_AT_START or more
    # at once is a batch rewrite nobody watched happen, so those stay as they
    # are, flagged for the g? walk and a warning at launch.
    if len(pending) < ADOPT_AT_START:
        for i in pending:
            f = normalize_external_note(notes[i]["path"]) or notes[i]["path"]
            notes[i] = load_md(f) or notes[i]
    else:
        for i in pending:
            notes[i]["unadopted"] = adoption_due(notes[i])

    return notes


# Notes changed while notoj was closed that startup adopts on its own; at
# this many or more it leaves them all for the g? walk instead.
ADOPT_AT_START = 5


def adoption_due(n):
    """The edits adopting loaded note `n` would make (adoption_edits), {}
    when none. A note open in an editor counts as having none: the rescan
    defers those too, and adopting would rewrite the file under the editor."""
    path = n["path"]
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    edits = adoption_edits(path, n.get("fm_title") or "",
                           n.get("body_title") or "",
                           n.get("fm_modified") or "", mtime)
    return edits if edits and not edit_locked(path) else {}


# ----------------------------
# Helpers
# ----------------------------

def title(n):
    t = n.get("title") or ""
    if not t:
        c = (n.get("content") or "").strip()
        t = c.split("\n")[0] if c else ""
    return t or "(untitled)"


def content(n):
    return n.get("content") or ""


# Global tag-frequency map ({tag: count}) used to order each note's tags at
# display time. Refreshed by set_tag_freq() whenever the note set is (re)loaded,
# so the ordering self-maintains as counts drift — no per-note file edits.
TAG_FREQ = {}


def set_tag_freq(notes):
    """Recompute TAG_FREQ from the current note set."""
    freq = {}
    for n in notes:
        for t in n.get("tags") or []:
            freq[t] = freq.get(t, 0) + 1
    global TAG_FREQ
    TAG_FREQ = freq


def order_tags(tag_list):
    """Order a note's own tags for display per the `tag_display_order` config:
      freq      high -> low frequency (default)
      freq_asc  low -> high frequency
      name      alphabetical
      stored    leave as written in the file
    Ties always break alphabetically so the order is deterministic."""
    mode = config_get("tag_display_order", "freq")
    if mode == "stored":
        return list(tag_list)
    if mode == "name":
        return sorted(tag_list)
    if mode == "freq_asc":
        return sorted(tag_list, key=lambda t: (TAG_FREQ.get(t, 0), t))
    return sorted(tag_list, key=lambda t: (-TAG_FREQ.get(t, 0), t))


_hidden_cache = (None, None)


def hidden_tags():
    """Tags kept out of the display: the list's tags column, the preview's tag
    row, the tags view (T) and the shared-tags filter (t). Run inside a
    kajero, every note carries the kajero's tag, so that one is hidden unless
    `hide_kajero_tag` is off; `hidden_tags` names more, comma- or
    space-separated. The tags stay in the files, and search still matches
    them."""
    global _hidden_cache
    key = (NOTES_DIR, id(_read_config()))
    if _hidden_cache[0] != key:
        hidden = {t.lstrip("#") for t in
                  re.split(r"[,\s]+", config_get("hidden_tags", "")) if t.lstrip("#")}
        own = kajero_tag(NOTES_DIR) if NOTES_DIR else None
        if own and config_bool("hide_kajero_tag", True):
            hidden.add(own)
        _hidden_cache = (key, frozenset(hidden))
    return _hidden_cache[1]


def shown_tags(tag_list):
    """`tag_list` without the hidden tags, order kept."""
    hidden = hidden_tags()
    return [t for t in tag_list or [] if t not in hidden]


def tags(n):
    return " ".join(order_tags(shown_tags(n.get("tags"))))


def search_text(n):
    """(title, body, tags) lowercased for matching, cached on the note dict.

    Reloads build fresh dicts for changed files (and incremental_update keeps
    the old dicts for unchanged ones), so the cache never goes stale. Tags are
    joined unordered — display order is irrelevant to substring matching, and
    order_tags does a config lookup + sort per note."""
    c = n.get("_search_lc")
    if c is None:
        c = n["_search_lc"] = (title(n).lower(), content(n).lower(),
                               " ".join(n.get("tags") or []).lower())
    return c


# Words a query token can be measured against: letters, digits and the
# apostrophes inside them. Splitting on anything else keeps the punctuation
# that clings to real titles — "interview:", "(deprecated)", em dashes — from
# costing a near-miss its edit budget.
_WORD_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)


def search_words(n):
    """The note's title and tag words, lowercased and punctuation-stripped —
    the pool a mistyped query token is compared against. Cached on the note
    dict alongside search_text, since it's walked per keystroke."""
    c = n.get("_search_words")
    if c is None:
        t, _body, tag_str = search_text(n)
        c = n["_search_words"] = frozenset(_WORD_RE.findall(t)
                                           + _WORD_RE.findall(tag_str))
    return c


class _NearWords(dict):
    """{word: whether it is within `limit` edits of `tok`}, filled in as words
    are looked up. Titles and tags reuse the same words across the vault, so
    each distinct one is measured once per query token rather than once per
    note. It depends on nothing but the words, so it never goes stale."""

    def __init__(self, tok, limit):
        super().__init__()
        self.tok, self.limit = tok, limit

    def __missing__(self, word):
        near = self[word] = _edit_dist(self.tok, word, self.limit) <= self.limit
        return near


# A token per keystroke of the words being typed; 64 covers a long query.
_near_words = functools.lru_cache(maxsize=64)(_NearWords)


def fuzzy_words(n, tokens):
    """The note's own words that a query token nearly — but not exactly —
    matched: {token: [word, ...]}.

    These are the corrected spellings, and they're what makes an approximate
    hit usable rather than merely rankable. Highlighting them shows what the
    match was; adding them to the Vim pattern is what lets `n` and 'hlsearch'
    find anything at all when the literal query appears nowhere in the file.

    Words that already contain a token literally are left out — those are
    ordinary matches and the plain highlighting has them covered."""
    key = tuple(tok.key() if isinstance(tok, Term) else (tok, False)
                for tok in tokens)
    c = n.get("_fuzzy")
    if c is not None and c[0] == key:
        return c[1]
    out = {}
    if tokens:
        t, body, tag_str = search_text(n)
        for tok in tokens:
            # A quoted phrase is exact by definition, and a tag names
            # something that exists — correcting either would hand back
            # something other than what was asked for.
            if isinstance(tok, Term) and tok.strict():
                continue
            limit = fuzzy_threshold(tok)
            if not limit:
                continue
            known = _near_words(str(tok), limit)
            near = [w for w in search_words(n) if known[w]]
            # A token the note already contains isn't a near-miss — it's a
            # match, and the ordinary highlighting has it. Checked last
            # because it reads the whole body and few notes get this far.
            if not near or tok in t or tok in tag_str or tok in body:
                continue
            near = [w for w in near if not any(t2 in w for t2 in tokens)]
            if near:
                out[tok] = sorted(near)
    n["_fuzzy"] = (key, out)
    return out


# ----------------------------
# Sorting / filtering
# ----------------------------

def sort_notes(notes, key, rev):
    def k(n):
        if key == "title":
            return title(n).lower()

        if key == "created":
            return n.get("creationDate", 0)

        return n.get("modificationDate", 0)

    return sorted(notes, key=k, reverse=rev)



def _edit_dist(a, b, limit=1):
    """Damerau-Levenshtein distance between `a` and `b`, capped: a pair that
    can't come in at or under `limit` returns 99 without doing the work.

    Damerau, not plain Levenshtein, because a swap of adjacent letters is the
    single commonest typing error and plain Levenshtein scores it as two edits
    — with a threshold of one, "syncthign" could never find "syncthing"."""
    if abs(len(a) - len(b)) > limit:
        return 99
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)   # transposition
        # Every later row is >= this row's minimum, so once the whole row is
        # over budget the pair can't come back. Most candidate words fail on
        # their first or second row, and this runs across the whole corpus per
        # keystroke — without the bail, a raised threshold costs real latency.
        if min(cur) > limit:
            return 99
        prev2, prev = prev, cur
    return prev[-1]


def fuzzy_threshold(tok):
    """How many edits a query token is allowed, scaling with its length: a
    12-letter word mistyped in two places is still recognisably that word,
    while allowing two edits on a four-letter one would match half the corpus.
    0 means "no fuzzy matching" — too short to guess at."""
    n = len(tok)
    if n < 4:
        return 0
    return 1 + (n >= 8) + (n >= 12)


def save_cursor(path):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(path + "\n")
    except Exception:
        pass


def load_cursor():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def set_cursor_style(code):
    """Emit a DECSCUSR cursor-style escape (e.g. 1 = blinking block, 0 = reset).

    curses' curs_set(2) only requests "very visible", which is no-op-ish under
    tmux and renders steady under mosh. DECSCUSR sends an explicit blink request
    that tmux forwards and mosh honors, so the blink survives a mosh session.
    """
    try:
        sys.stdout.write("\033[%d q" % code)
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def set_term_title(text):
    """Set the terminal tab/window title. OSC 0 everywhere except GNU
    screen, which ignores it and wants its native ESC-k sequence; tmux
    relays OSC 0 to the outer terminal (and names the pane). The text is kept
    in set_term_title.last so launch() can put it back after a child program
    (Vim with 'title') renames the window."""
    set_term_title.last = text
    try:
        sys.stdout.write(_title_seq(text))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


set_term_title.last = None


def _title_seq(text):
    """The escape sequence that names a window on the running terminal."""
    if os.environ.get("TMUX"):
        return "\033]0;%s\007" % text
    if os.environ.get("STY") or \
            os.environ.get("TERM", "").startswith("screen"):
        return "\033k%s\033\\" % text
    return "\033]0;%s\007" % text


def _curs_set(vis):
    """curs_set that tolerates terminals without cursor-visibility support
    (vt100, some consoles raise ERR instead of hiding the cursor)."""
    try:
        curses.curs_set(vis)
    except curses.error:
        pass


def show_input_cursor(stdscr, col, row=0):
    """Park a blinking-block terminal cursor at the insertion point of a text
    field — the one routine behind the main filter bar, the modal "/" search,
    and the tag/schedule prompts, so every input shows its cursor the same
    way."""
    _curs_set(1)
    stdscr.move(row, col)
    stdscr.refresh()
    set_cursor_style(1)  # blinking block (DECSCUSR)


def hide_input_cursor(stdscr):
    """No text field active: hide the terminal cursor, restore its style."""
    _curs_set(0)
    set_cursor_style(0)  # restore terminal default
    stdscr.refresh()


def suspend_curses():
    """Leave curses to shell out (e.g. to $EDITOR).

    Resets the DECSCUSR cursor style before endwin() so the external program
    starts from a neutral cursor — curses' endwin() doesn't track the style we
    set in search mode, so without this a blinking block could leak into vim.
    Also drops our raw drag-motion request, so the child program owns the
    mouse; _drag_motion(True) puts it back afterwards.
    """
    set_cursor_style(0)
    _drag_motion(False)
    curses.endwin()


def _drag_motion(enable):
    """Request xterm button-drag motion reporting (mode 1002) directly.

    ncurses' own motion knob is all-motion mode 1003 — every hover of the
    pointer streams events, and some tmux/SSH chains in the delivery path
    don't forward 1003 sessions at all, which is exactly "clicks work but
    the selection band never follows". 1002 (motion only while a button is
    down) is near-universally supported, so we ask for it ourselves the same
    way set_cursor_style talks DECSCUSR past ncurses: ncurses decodes
    whatever mouse bytes arrive regardless of which mode it asked for, and
    its event filter passes them because the mask keeps REPORT_MOUSE_POSITION.
    """
    try:
        sys.stdout.write("\x1b[?1002%s" % ("h" if enable else "l"))
        sys.stdout.flush()
    except OSError:
        pass


def launch(cmd):
    """Run an interactive external command (the editor, vimdiff) after
    suspend_curses(). Returns True, or False if the program isn't installed —
    recording its name in launch.missing so the caller can report it on the
    status bar instead of crashing out of the TUI with the screen suspended.

    Either way the mouse is taken back from the child, and in a set order. A
    terminal keeps one tracking mode, the last one requested, and curses only
    re-sends its own (click-only 1000) when it resumes on the next refresh.
    Asking for drag motion (1002) before that resume let 1000 land last, so
    after any editor session drags stopped arriving and select-to-copy lit
    one cell. Resume first, then ask."""
    try:
        subprocess.call(cmd)
        return True
    except (FileNotFoundError, PermissionError) as e:
        launch.missing = f"{cmd[0]}: {e.strerror}" if cmd else "editor not found"
        return False
    finally:
        try:
            curses.doupdate()   # leave endwin: curses re-sends its mouse mode
        except curses.error:
            pass
        _drag_motion(True)   # then drag motion, so it is the mode that sticks
        # Vim with 'title' renames the window and leaves "Thanks for flying
        # Vim" on quit; the loop only re-sends the title when the selected
        # note changes, so every path back from a child restores it here.
        if set_term_title.last is not None:
            set_term_title(set_term_title.last)


launch.missing = None


def file_snapshot(directory):
    """Map of path -> (mtime, size). Size is included so writes that preserve
    mtime on purpose — tagging from the list keeps the modified date — are
    still detected and reloaded."""
    snap = {}
    for f in note_files(directory):
        if CONFLICT_RE.match(os.path.basename(f)):
            continue  # conflict copies must not enter the reload snapshot, or normalize_external_note would rename them
        try:
            st = os.stat(f)
            snap[f] = (st.st_mtime, st.st_size)
        except OSError:
            pass
    return snap


def mtime_iso(mtime):
    """A file mtime as the UTC timestamp notoj writes in `modified:`."""
    return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def adoption_edits(path, fm_title, body_title, fm_modified, mtime):
    """The title: and modified: edits normalize_external_note would make to
    a note, as {"title": (old, new), "modified": (old, new)} holding only the
    fields that change. load() asks this of every note at startup, from what
    load_md already parsed, to count the edits before making any."""
    edits = {}
    if title_differs(path, fm_title, body_title):
        edits["title"] = (fm_title, body_title)
    new_modified = mtime_iso(mtime)
    if new_modified != fm_modified:
        edits["modified"] = (fm_modified, new_modified)
    return edits


def normalize_external_note(path):
    """Fix stale title: and modified: frontmatter after an external edit.

    modified: is set from the file's mtime — the time of the edit on whatever
    device made it — not the adoption time here. The mtime is then restored
    after rewriting, which keeps mtime == modified: that way the rewrite
    itself never reads as yet another external change, locally or (once
    Syncthing has carried the mtime across) on any other device."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        mtime = os.path.getmtime(path)
    except Exception:
        return

    if not text.startswith("---\n"):
        return

    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return

    def restore_mtime(p):
        try:
            os.utime(p, (mtime, mtime))
        except OSError:
            pass

    meta = parse_frontmatter(text[4:fm_end])
    body = text[fm_end + 5:]
    if body.startswith("\n"):
        body = body[1:]

    new_title = derive_title(body)
    file_mtime_iso = mtime_iso(mtime)

    fm_lines = text[4:fm_end].splitlines()
    has_created, has_modified, has_version = fm_housekeeping(fm_lines)

    # A title: retitled by hand is left standing: adopting the derived title
    # would revert the edit and rename the file back under it. The note keeps
    # both values until the conflict is resolved — load_md flags it and the UI
    # prompts on open. Everything else (modified, backfill) proceeds normally.
    edits = adoption_edits(path, meta.get("title") or "", new_title,
                           meta.get("modified") or "", mtime)
    title_changed = "title" in edits
    modified_changed = "modified" in edits
    # Externally-produced files often arrive with only a partial frontmatter
    # block — e.g. an id/title/tags header and none of the housekeeping dates.
    # Backfill whatever is missing so the note sorts, dedupes, and resurfaces
    # like any other instead of carrying empty created/modified/version through
    # every load (which also left modified_changed permanently true, rewriting
    # the file on every scan).
    needs_backfill = not (has_created and has_modified and has_version)

    if not title_changed and not modified_changed and not needs_backfill:
        sync_hashtags(path)
        canonicalize_wikilinks(path)
        schedule_inline_loop(path)
        restore_mtime(path)
        return place_note(path)[0]

    title_lines = [l for l in fm_lines if l.startswith("title:")]
    # Collapsing keeps the LAST duplicate's text: parse_frontmatter assigns as
    # it goes, so that's the value this note already resolves to everywhere —
    # keeping the first would silently retitle it.
    keep_title = title_lines[-1] if title_lines else None

    new_yaml_lines = []
    title_written = False
    for line in fm_lines:
        if line.startswith("title:"):
            # Collapse any duplicate title lines to a single one; rewrite it
            # when the derived title changed, else keep the resolved value.
            if title_written:
                continue
            new_yaml_lines.append(
                f"title: {yaml_scalar(new_title)}" if title_changed
                else keep_title
            )
            title_written = True
        elif line.startswith("modified:"):
            new_yaml_lines.append(f"modified: {file_mtime_iso}")
        # NB: an existing version is deliberately left untouched here — the
        # editing device already incremented it (see check_rename); preserving
        # it on adoption keeps the edit count from being double-bumped on sync.
        else:
            new_yaml_lines.append(line)
            # Only for a block with no title: line of its own (see check_rename).
            if line.startswith("id:") and title_changed and not title_lines:
                new_yaml_lines.append(f"title: {yaml_scalar(new_title)}")
                title_written = True

    # Append any housekeeping field the external file never carried. created has
    # no better source than the same mtime; version starts at 1. (mtime is
    # restored below, so these inserts never read as a fresh edit on sync.)
    if not has_created:
        new_yaml_lines.append(f"created: {file_mtime_iso}")
    if not has_modified:
        new_yaml_lines.append(f"modified: {file_mtime_iso}")
    if not has_version:
        new_yaml_lines.append("version: 1")

    atomic_write(path, "---\n" + "\n".join(new_yaml_lines) + text[fm_end:])

    final_path = path
    if title_changed and new_title:
        new_stem = slugify(new_title)
        current_stem = os.path.splitext(os.path.basename(path))[0]
        if new_stem != current_stem:
            new_path = unique_dest(new_stem + ".md", os.path.dirname(path),
                                   keep=path)
            os.rename(path, new_path)
            final_path = new_path

    sync_hashtags(final_path)
    canonicalize_wikilinks(final_path)
    schedule_inline_loop(final_path)
    restore_mtime(final_path)
    return place_note(final_path)[0]


def incremental_update(notes, snap_old, snap_new):
    """Reload notes whose snapshot entry moved. A note another notoj instance
    has open in its editor is deferred, not adopted: normalizing it here would
    rewrite the file under that editor (Vim's W11 on its next :w). Its entry in
    `snap_new` is put back to the old value, and the paths are left in
    incremental_update.deferred for resnapshot(), so the change is picked up on
    the first scan after the editor closes."""
    deferred = {p for p in set(snap_old) | set(snap_new)
                if snap_old.get(p) != snap_new.get(p) and edit_locked(p)}
    incremental_update.deferred = deferred
    for p in deferred:
        if p in snap_old:
            snap_new[p] = snap_old[p]
        else:
            snap_new.pop(p, None)

    added_or_modified = {
        p for p, m in snap_new.items()
        if p not in snap_old or snap_old[p] != m
    }
    deleted = set(snap_old) - set(snap_new)

    if not added_or_modified and not deleted:
        return notes, False

    result = [n for n in notes if n["path"] not in deleted and n["path"] not in added_or_modified]
    for path in added_or_modified:
        ensure_canonical(path)
        ensure_frontmatter(path)
        ensure_id(path)
        final_path = normalize_external_note(path) or path
        n = load_md(final_path)
        if n:
            result.append(n)

    return result, True


incremental_update.deferred = set()


def resnapshot(snap_old):
    """Fresh snapshot after incremental_update changed something, with the
    paths it deferred held at their old entries so the next scan still sees
    them as changed."""
    snap = file_snapshot(NOTES_DIR)
    for p in incremental_update.deferred:
        if p in snap_old:
            snap[p] = snap_old[p]
        else:
            snap.pop(p, None)
    return snap


class Term(str):
    """One term of a search query: the lowercased text notes are matched and
    highlighted on.

    A str subclass, so everything downstream that finds, counts, compares or
    hands these to Vim keeps treating a term as the text it is. `phrase` marks
    a quoted term — matched contiguously, with any whitespace between its
    words, and never corrected for typos, because quoting asks for exactly
    that text. `neg` marks a `-term`, which excludes rather than requires.

    Terms joined by `OR` share a `group`: the query needs one of them, not all
    of them. Every other term gets a group of its own. `tag` marks a `#term` /
    `tag:term`, which is matched against the note's tags alone, by prefix."""

    phrase = False
    neg = False
    tag = False
    group = -1

    def __new__(cls, text, phrase=False, neg=False, tag=False, group=-1):
        t = str.__new__(cls, text)
        t.phrase = phrase
        t.neg = neg
        t.tag = tag
        t.group = group
        return t

    def strict(self):
        """Whether the term refuses typo correction — a quoted phrase (which
        asks for exact text) or a tag (which names something that exists)."""
        return self.phrase or self.tag

    def key(self):
        """What distinguishes this term from the same text typed unquoted —
        the part of a cache key a bare string would lose."""
        return (str(self), self.phrase, self.neg, self.tag)


# One query token: an optional leading "-" (exclude), an optional "#"/"tag:"
# (match tags only), then a quoted run (closed, or still being typed at the
# end of the query), else a run of non-space non-quote characters.
_QUERY_TOKEN_RE = re.compile(r'(-?)((?:tag:|#)?)("[^"]*(?:"|$)|[^\s"]+)')


def parse_query(q):
    """The query as a list of terms a note must match *all* of.

    Space-separated terms are an AND, the way every search box people already
    use behaves: adding a word narrows the list instead of widening it. A
    quoted "phrase" is one term, and can be mixed freely with plain ones, so
    `"cat food" vet` is a phrase AND a word. An unterminated quote is read as
    the phrase it is turning into, which keeps the live filter from lurching
    between two meanings on the keystroke that opens the quote. Empty quotes
    are dropped rather than made unmatchable — while typing, `""` is a term
    the user hasn't written yet.

    A leading `-` excludes: `recipe -draft` drops every note that says
    "draft". To search for text that starts with a hyphen, quote it (`"-v"`).

    A bare uppercase `OR` joins the terms either side of it into one
    alternative — `cat OR dog food` is (cat or dog) and food. Uppercase only,
    so the ordinary word "or" stays searchable, and quoting it (`"OR"`)
    searches for the word itself. An `OR` with nothing usable on one side —
    dangling at the end of a half-typed query, or next to an exclusion — is
    ignored rather than searched for, since typing it was plainly not a
    request to find the letters O and R.

    A `#tag` or `tag:tag` prefix matches the note's tags alone, by prefix, so
    `#work` finds the tag without dragging in every note that merely mentions
    the word."""
    terms = []
    join = False
    for m in _QUERY_TOKEN_RE.finditer(q or ""):
        neg, tag, raw = m.group(1) == "-", bool(m.group(2)), m.group(3)
        if raw == "OR" and not neg and not tag:
            join = bool(terms) and not terms[-1].neg
            continue
        if raw.startswith('"'):
            words = raw.strip('"').lower().split()
            if not words:
                continue
            term = Term(" ".join(words), phrase=True, neg=neg, tag=tag)
        else:
            term = Term(raw.lower(), neg=neg, tag=tag)
        term.group = terms[-1].group if (join and not neg) else len(terms)
        join = False
        terms.append(term)
    return terms


def query_clauses(terms):
    """(alternatives, exclusions) — the shape ranking needs: a list of OR
    groups, every one of which a note must satisfy, plus the terms that must
    be absent."""
    groups, negs = collections.OrderedDict(), []
    for term in terms:
        if term.neg:
            negs.append(term)
        else:
            groups.setdefault(term.group, []).append(term)
    return list(groups.values()), negs


@functools.lru_cache(maxsize=256)
def _phrase_re(text):
    """A phrase term as a regex: its words contiguous, with each gap matching
    any run of whitespace, so "cat food" still hits when the words straddle a
    line break. It stays a substring of the running text — "CAT foods" matches,
    while "food cat" and "catch the food" do not."""
    return re.compile(r"\s+".join(map(re.escape, text.split())))


def term_hits(n, term):
    """(in title, in tags, in body) for one term of a query — the three places
    a note can match, scored differently by rank_notes and reported separately
    by the header summary."""
    t, body, tag_str = search_text(n)
    if getattr(term, "tag", False):
        # Prefix, not substring: #work shouldn't answer for "homework". A tag
        # is a name the note already carries, so matching the start of it is
        # what makes the term usable while it's still being typed.
        return False, any(tg.lower().startswith(term)
                          for tg in (n.get("tags") or [])), False
    if getattr(term, "phrase", False):
        rx = _phrase_re(term)
        # Tags are single words joined for matching, so a phrase across two of
        # them would be an artefact of that join, not something in the note.
        return bool(rx.search(t)), False, bool(rx.search(body))
    return term in t, term in tag_str, term in body


def term_count(n, term, text):
    """How many times `term` occurs in one of a note's lowercased fields — a
    plain count, except that a phrase counts its whitespace-spanning matches."""
    if getattr(term, "phrase", False):
        return len(_phrase_re(term).findall(text))
    return text.count(term)


def rank_notes(notes, q):
    terms = parse_query(q)
    if not terms:
        return notes

    # Only unquoted terms the query actually asks for are offered to the typo
    # correction: a phrase is matched literally or not at all, and an
    # exclusion is strict on purpose — a fuzzy `-draft` would silently hide
    # notes that say "drift", with nothing on screen to explain the gap.
    words = [t for t in terms if not t.strict() and not t.neg]
    groups, negs = query_clauses(terms)
    q_lower = " ".join(t for t in terms if not t.neg)
    now = datetime.now().timestamp()
    results = []

    for n in notes:
        t, _body, _tag_str = search_text(n)

        if any(any(term_hits(n, term)) for term in negs):
            continue

        fz = fuzzy_words(n, words)
        score = 0
        matched_all = True

        for group in groups:
            hit = False
            for term in group:
                in_t, in_tag, in_body = term_hits(n, term)
                if in_t:
                    score += 100
                if in_tag:
                    score += 80
                if in_body:
                    score += 20
                if in_t or in_tag or in_body:
                    hit = True
                # Near-miss: a term that matched no word exactly but is one or
                # two edits from one the note actually uses. Scored below every
                # literal hit — a typo should surface the note, not outrank a
                # real one.
                elif term in fz:
                    score += 30
                    hit = True
            if not hit:
                matched_all = False
                break

        if not matched_all:
            continue

        if not q_lower:
            pass  # nothing but exclusions: no title to be closer or further to
        elif t == q_lower:
            score += 1000
        elif t.startswith(q_lower):
            score += 500
        elif q_lower in t:
            score += 200

        age = now - (n.get("modificationDate") or 0)
        if age < 7 * 86400:
            score += 15
        elif age < 30 * 86400:
            score += 5
        results.append((score, n))

    results.sort(key=lambda x: (-x[0], -(x[1].get("modificationDate") or 0)))
    return [n for _, n in results]


def search_subset(notes, q, *, preserve_order):
    """Notes matching `q`. With preserve_order, keep the input order (just
    filter — for views with a meaningful order like loops/dups); otherwise
    return rank_notes' relevance order. Empty query -> the list unchanged."""
    if not q.strip():
        return notes
    ranked = rank_notes(notes, q)
    if not preserve_order:
        return ranked
    keep = {id(n) for n in ranked}
    return [n for n in notes if id(n) in keep]


def order_notes(base, sort, rev, q, keep):
    """Order one view's list: filter by `q`, then apply the chosen `sort`.

    `sort == "relevance"` is the smart default — best matches first while
    searching, otherwise the view's own order (`keep`: the base order as-is,
    for loops/dups; else modified-newest-first for the plain notes/trash).
    The field sorts (title/created/modified) always apply, in every view."""
    if sort == "relevance":
        if q.strip():
            return search_subset(base, q, preserve_order=keep)
        return base if keep else sort_notes(base, "modified", True)
    matches = search_subset(base, q, preserve_order=True) if q.strip() else base
    return sort_notes(matches, sort, rev)


def frame_cache(store, key, compute):
    """Memoize one per-frame computation so holding j/k doesn't rebuild it.

    The list and modal-preview loops redraw on every keystroke with no input
    coalescing, so derived data keyed only by what the user actually changed —
    the search query while filtering, the selected row for a preview pane —
    must not be recomputed while merely scrolling. (Re-ranking every note, or
    re-filtering the whole set by tag, per j/k is what made search and the tag
    browser lag.) Recompute only when `key` differs from the previous frame;
    otherwise return the cached value. `store` is any dict that lives across
    frames (the loop's state); give each cached computation its own store."""
    if "key" not in store or store["key"] != key:
        store["key"] = key
        store["val"] = compute()
    return store["val"]


def sort_label(sort, rev, q, natural, keep):
    """Human label for the active sort, shown in every view's header. `natural`
    is what "relevance" means at rest for this view. Only the plain views rank
    by relevance while searching; keep-views (loops/dups) just filter and so
    retain their natural order, which the label reflects."""
    if sort == "relevance":
        return "relevance" if (q.strip() and not keep) else natural
    # Arrows rather than the triangles U+1F781/U+1F783: those are missing from
    # every font macOS ships, so the header showed a placeholder box there.
    return f"{sort} {'↓' if rev else '↑'}"


# ----------------------------
# Hashtag sync
# ----------------------------

HASHTAG_RE = re.compile(r'(?<![/\w])#([a-zA-Z][a-zA-Z0-9_-]*)')
STRAY_HASH_RE = re.compile(r'#(?![A-Za-z0-9])')
INLINE_CODE_RE = re.compile(r'`[^`]*`')


def notag(meta):
    """True if the note opts out of body->frontmatter hashtag sync, via a
    `notag: true` frontmatter line. For wholesale reference notes (pasted
    configs, IRC channel lists, hex colors) where every inline '#' is a
    literal, not a tag. Manual tagging (the # key) still works on them."""
    return str(meta.get("notag", "")).strip().lower() in ("true", "yes", "1")


FENCE_OPEN_RE = re.compile(r"(`{3,}|~{3,})")


def fence_line(stripped, fence):
    """(is this a fence line, the fence open after it) for a stripped line,
    given the fence open before it (None outside one). CommonMark's rule: a
    run of three or more backticks or tildes opens a fence, and only a line
    made of the same character, at least as many of them, closes it. So a
    ``` line inside a ~~~~ block is content, not the end of the block."""
    if fence is None:
        m = FENCE_OPEN_RE.match(stripped)
        return (True, m.group(1)) if m else (False, None)
    if (len(stripped) >= len(fence) and stripped[0] == fence[0]
            and stripped == stripped[0] * len(stripped)):
        return True, None
    return False, fence


def extract_hashtags(text):
    """Extract inline #hashtags, ignoring ASCII-art rows, fenced code blocks,
    and inline `code` spans (a #literal inside backticks is content, not a tag).

    A line is treated as art (and skipped) if it contains a "stray" '#': one not
    immediately followed by a letter or digit. Box-drawing / map rows such as
    "#w...gw...#", "#c#", "############" or "#g...#.#g.#" all have border '#'
    before spaces, dots, another '#' or end-of-line, so they are skipped. Clean
    lines keep working, including score/year tags like "#Worldle #144 1/6" or
    "#nye #2019 #bhangra" where the '#' is followed by a digit. Fenced ``` / ~~~
    code blocks are skipped entirely.

    Per-token filtering (keeping pattern-valid tags from lines that also have
    a stray '#') was considered and rejected: real art rows in the corpus
    yield pattern-valid matches, including multi-char ones like "gw" in
    "#g...#.#g.#...gw...#", so the whole line must be treated as art. The
    cost is that a real tag sharing a line with a stray '#' is dropped.
    """
    raw = []
    fence = None
    for line in text.splitlines():
        stripped = line.strip()
        hit, fence = fence_line(stripped, fence)
        if hit:
            continue
        if fence:
            continue
        # Only ~3% of lines in a real vault contain a '#' at all, and a line
        # without one can neither hold a tag nor a stray '#'. Skipping them
        # here is the difference between three regex passes over every line
        # in the vault and over the few that could match. Must stay BELOW the
        # fence bookkeeping above: a ``` line has no '#' and still toggles.
        if "#" not in line:
            continue
        # Drop inline code spans before the stray-'#' check, so backticking a
        # literal both untags it and stops it poisoning the rest of the line.
        line = INLINE_CODE_RE.sub("", line)
        if STRAY_HASH_RE.search(line):
            continue
        raw.extend(HASHTAG_RE.findall(line))
    return list(dict.fromkeys(raw))


def rewrite_tags_field(fm_text, tags):
    """The frontmatter body (text between the `---` fences) with its tags:
    block replaced by `tags` — a block list, `tags: []` when empty, appended
    at the end when the field was missing (e.g. an adopted external file).
    The single implementation behind every tags-field rewrite."""
    out = []
    skip_items = False
    has_field = False
    block = (["tags:"] + [f"  - {yaml_scalar(t)}" for t in tags]
             if tags else ["tags: []"])
    for line in fm_text.splitlines():
        if line.startswith("tags:"):
            has_field = True
            out.extend(block)
            skip_items = True
            continue
        if skip_items:
            if LIST_ITEM_RE.match(line):
                continue
            skip_items = False
        out.append(line)
    if not has_field:
        out.extend(block)
    return "\n".join(out)


def sync_hashtags(path, text=None):
    """Add any inline #hashtags found in the note body to the YAML tags field.

    `text` is the note as already read, to save re-opening it; omit it and the
    file is read here as before.

    Returns True if the file was rewritten (new tags adopted), else False."""
    if text is None:
        text = read_note_text(path)
    # Most notes have no '#' anywhere, so there is nothing to adopt and no need
    # to parse the frontmatter again to find that out.
    if text is None or "#" not in text:
        return False

    if not text.startswith("---\n"):
        return False
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return False

    meta = parse_frontmatter(text[4:fm_end])
    if notag(meta):
        return False

    existing = meta.get("tags") or []
    if isinstance(existing, str):
        existing = [existing] if existing else []

    body = text[fm_end + 5:]
    if body.startswith("\n"):
        body = body[1:]

    new_tags = [t for t in extract_hashtags(body) if t not in existing]
    if not new_tags:
        return False

    new_text = ("---\n" + rewrite_tags_field(text[4:fm_end], existing + new_tags)
                + text[fm_end:])
    try:
        atomic_write(path, new_text)
        return True
    except Exception:
        return False


def sync_hashtags_keep_date(path, text=None):
    """sync_hashtags, preserving the file's mtime so a newly-adopted inline tag
    doesn't read as a fresh edit — which would float the note in date-sorted
    views and later bump its `modified:` during normalization (same reasoning as
    add_tags_keep_date). Used by the initial load() to catch notes that already
    existed, with un-synced body hashtags, before notoj started: the incremental
    rescan only normalizes files that appear or change while running, so without
    this their body tags would never reach the YAML tags field. Returns True if
    the file changed."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    changed = sync_hashtags(path, text)
    if changed and mtime is not None:
        try:
            os.utime(path, (mtime, mtime))
        except OSError:
            pass
    return changed


def parse_tag_input(s):
    """Split a space-separated tag string into clean tag names.

    Tolerates a leading '#' on each token so "#work urgent" and
    "work urgent" behave the same."""
    return [t.lstrip("#") for t in s.split() if t.strip("#").strip()]


def tag_completions(prefix, freq=None):
    """Known tag names that extend `prefix` (case-insensitive, a leading '#'
    ignored), most-used first and alphabetical within a count. An empty prefix
    offers the whole vocabulary, so Tab on a blank prompt browses it."""
    freq = TAG_FREQ if freq is None else freq
    p = prefix.lstrip("#").lower()
    hits = [t for t in freq if t.lower().startswith(p)]
    return sorted(hits, key=lambda t: (-freq.get(t, 0), t))


def token_start(text, pos):
    """Where the whitespace-delimited token ending at `pos` begins."""
    start = pos
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    return start


def complete_token(text, pos, tag):
    """Replace the whitespace-delimited token ending at `pos` with `tag`,
    keeping the token's leading '#' if it had one. Returns (text, pos) with
    the cursor left after the completion so the next Tab can cycle."""
    start = token_start(text, pos)
    lead = "#" if text[start:pos].startswith("#") else ""
    head = text[:start] + lead + tag
    return head + text[pos:], len(head)


def tag_preview_suffix(text, pos, cands):
    """The dimmed 'ghost completion' suffix to append at the cursor when typing
    tags, or "" when there's nothing to suggest.

    Mirrors Tab's first candidate: the part of the best-match tag that follows
    the current token's text. Strips a leading '#' from the token (matching
    parse_tag_input) so a token typed as '#arab' completes against 'arabic'
    just like one typed as 'arab'. Returns "" when the token already exactly
    matches a tag (no suffix to offer) or when nothing matches the prefix."""
    if not cands:
        return ""
    start = token_start(text, pos)
    tok = text[start:pos]
    # Only preview on the in-progress token — not after a completed tag that
    # the user accepted and then kept typing; a trailing space ends the token.
    if not tok or tok[-1].isspace():
        return ""
    lead = "#" if tok.startswith("#") else ""
    bare = tok.lstrip("#").lower()
    if not bare:
        return ""
    # The first candidate is the same one Tab would accept first.
    for c in cands:
        if c.lower().startswith(bare):
            suffix = c[len(tok) - len(lead):]   # what's left after the token
            if suffix and not suffix[0].isspace():
                return suffix
            return ""
    return ""


def refresh_tag_preview(state, buf):
    """Recompute the dimmed completion suffix shown at the tag-prompt cursor
    (the "ghost" hint). Based on the first matching tag for the token currently
    being typed; cleared when tag_preview is off, no token is in progress, or
    nothing matches. Stored in state['_tag_preview'] for draw() to render."""
    if not config_bool("tag_preview", True):
        state["_tag_preview"] = ""
        return
    start = token_start(buf.text, buf.pos)
    cands = tag_completions(buf.text[start:buf.pos])
    state["_tag_preview"] = tag_preview_suffix(buf.text, buf.pos, cands)


def add_tags(path, new_tags):
    """Merge the given tag names into the note's YAML tags field.

    Returns the list of tags actually added (those not already present)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return []

    if not text.startswith("---\n"):
        return []
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return []

    meta = parse_frontmatter(text[4:fm_end])
    existing = meta.get("tags") or []
    if isinstance(existing, str):
        existing = [existing] if existing else []

    added = [t for t in new_tags if t and t not in existing]
    if not added:
        return []

    new_text = ("---\n" + rewrite_tags_field(text[4:fm_end], existing + added)
                + text[fm_end:])
    try:
        atomic_write(path, new_text)
    except Exception:
        return []
    return added


def add_tags_keep_date(path, new_tags):
    """add_tags, but keep the note's modified date: tagging from the list
    (#, ., redo) is metadata grooming, not an edit, so it must not float the
    note to the top of date-sorted views. Restoring the mtime keeps it equal
    to the frontmatter modified:, so the normalize pass leaves both alone."""
    try:
        mod_ts = os.path.getmtime(path)
    except OSError:
        mod_ts = None
    added = add_tags(path, new_tags)
    if added and mod_ts is not None:
        try:
            os.utime(path, (mod_ts, mod_ts))
        except OSError:
            pass
    return added


def _sub_outside_code(pattern, text):
    """re.sub(pattern, "", text), skipping fenced code blocks and inline
    `code` spans — the text extract_hashtags never reads as tags, so removing
    a tag must not touch it either."""
    out, fence = [], None
    for line in text.splitlines(keepends=True):
        hit, fence = fence_line(line.strip(), fence)
        if hit or fence:
            out.append(line)
            continue
        pos = 0
        for m in INLINE_CODE_RE.finditer(line):
            out.append(re.sub(pattern, "", line[pos:m.start()]))
            out.append(m.group())
            pos = m.end()
        out.append(re.sub(pattern, "", line[pos:]))
    return "".join(out)


def remove_tag(path, tag):
    """Remove a tag from a note: drop it from the YAML tags field and strip any
    matching inline #hashtag from the body (so sync_hashtags won't re-add it).

    Returns True if the file changed."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return False

    if not text.startswith("---\n"):
        return False
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return False

    meta = parse_frontmatter(text[4:fm_end])
    existing = meta.get("tags") or []
    if isinstance(existing, str):
        existing = [existing] if existing else []

    body = text[fm_end + 5:]
    pat = r'(?<![/\w])#' + re.escape(tag) + r'(?![\w-])'
    if tag == LOOP_TAG:
        # Also take a scheduled date pinned after the inline tag ("#loop
        # 2026-06-12", see schedule_inline_loop), so closing the loop doesn't
        # strand an orphaned date in the prose.
        pat += r'([ \t]+\d{4}-\d{2}-\d{2}(?![\w-]))?'
    body_stripped = _sub_outside_code(pat, body)

    new_tags = [t for t in existing if t != tag]
    if new_tags == existing and body_stripped == body:
        return False

    new_text = ("---\n" + rewrite_tags_field(text[4:fm_end], new_tags)
                + "\n---\n" + body_stripped)
    try:
        atomic_write(path, new_text)
    except Exception:
        return False
    return True


def remove_tags_frontmatter(path, tags):
    """Drop the given tags from a note's YAML tags field only; the body is
    left untouched (unlike remove_tag, which also strips matching inline
    #hashtags). For undoing a #-key addition, which never writes to the body.
    Returns True if the file changed."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return False
    if not text.startswith("---\n"):
        return False
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return False

    meta = parse_frontmatter(text[4:fm_end])
    existing = meta.get("tags") or []
    if isinstance(existing, str):
        existing = [existing] if existing else []
    drop = set(tags)
    new_tags = [t for t in existing if t not in drop]
    if new_tags == existing:
        return False

    new_text = ("---\n" + rewrite_tags_field(text[4:fm_end], new_tags)
                + text[fm_end:])
    try:
        atomic_write(path, new_text)
    except Exception:
        return False
    return True


def reopen_loop(path, mod_ts=None):
    """Undo a loop-close: re-add the #loop tag, keeping the original modified
    date (and file mtime) so the staleness clock is not reset."""
    if not os.path.exists(path):
        return False
    added = add_tags(path, [LOOP_TAG])
    if mod_ts:
        try:
            os.utime(path, (mod_ts, mod_ts))
        except OSError:
            pass
    return bool(added)


# ----------------------------
# Note links / backlinks (b view)
# ----------------------------

# The same link forms the embedded vimscript's NotojFollow makes gf follow:
# [[Note title]] wikilinks and [text](target) markdown links resolving to
# $NOTOJ_NOTES_DIR/<name>.md. This is the Python half of that feature.
WIKILINK_RE = re.compile(r'\[\[([^][]+)\]\]')
MDLINK_RE = re.compile(r'\[[^][]*\]\(([^()]+)\)')


def resolve_link_target(target):
    """Normalize a link target the way NotojFollow does: trim whitespace,
    strip surrounding <>, append .md when missing. Returns the note filename
    it points at, or None for external (URL-ish) or empty targets."""
    t = target.strip()
    if t.startswith("<") and t.endswith(">"):
        t = t[1:-1].strip()
    if not t or "://" in t:
        return None
    if not t.lower().endswith(".md"):
        t += ".md"
    return t


def line_link_targets(line):
    """Note filenames linked from one line ([[wikilinks]] + markdown links)."""
    out = []
    for rx in (WIKILINK_RE, MDLINK_RE):
        for m in rx.finditer(line):
            t = resolve_link_target(m.group(1))
            if t:
                out.append(t)
    return out


def extract_links(text):
    """Outgoing note links in a body, as .md filenames, deduped in order.
    Fenced code blocks are skipped, like hashtag extraction."""
    out = []
    fence = None
    for line in text.splitlines():
        stripped = line.strip()
        hit, fence = fence_line(stripped, fence)
        if hit:
            continue
        if fence:
            continue
        out.extend(line_link_targets(line))
    return list(dict.fromkeys(out))


def linking_lines(text, fname):
    """Lines of `text` that link to the note file `fname` (case-insensitive,
    so a hand-typed [[title]] doesn't miss on capitalization)."""
    fl = fname.lower()
    out = []
    fence = None
    for line in text.splitlines():
        stripped = line.strip()
        hit, fence = fence_line(stripped, fence)
        if hit:
            continue
        if fence:
            continue
        if any(t.lower() == fl for t in line_link_targets(line)):
            out.append(line)
    return out


def canonicalize_wikilinks(path):
    """Rewrite [[wikilink]] bracket text to the exact on-disk filename stem
    when it matches an existing note case-insensitively.

    notoj's own resolver is lenient — linking_lines matches case-insensitively,
    so a hand-typed [[twin dome device inventory]] follows fine here. But Markor
    (and other editors) resolve a wikilink by using the bracket text verbatim as
    the path, so only an exact match opens the note on the phone. Canonicalizing
    to the real filename makes every link portable without changing which note
    it points at. Dangling or unmatched links are left untouched — we never
    invent a target. Body only (the frontmatter carries no [[ ]] links); fenced
    code blocks are skipped, like hashtag sync. Returns True if anything changed;
    the caller restores mtime so the rewrite never reads as a fresh edit."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False

    # Confine the rewrite to the body — the frontmatter fence stays verbatim.
    head = ""
    body = text
    if text.startswith("---\n"):
        fm_end = text.find("\n---\n", 4)
        if fm_end != -1:
            head = text[:fm_end + 5]
            body = text[fm_end + 5:]

    # lowercase stem -> actual on-disk stem of every note that currently exists
    stems = {}
    for f in note_files():
        fn = os.path.basename(f)
        stems.setdefault(fn[:-3].lower(), fn[:-3])
    if not stems:
        return False

    def canon(m):
        inner = m.group(1)
        target = resolve_link_target(inner)  # '<inner>.md', or None if URL-ish
        if not target:
            return m.group(0)
        actual = stems.get(target[:-3].lower())
        if actual is None or actual == inner.strip():
            return m.group(0)
        return "[[" + actual + "]]"

    out_lines = []
    fence = None
    changed = False
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        hit, fence = fence_line(stripped, fence)
        if hit:
            out_lines.append(line)
            continue
        if fence:
            out_lines.append(line)
            continue
        new_line = WIKILINK_RE.sub(canon, line)
        if new_line != line:
            changed = True
        out_lines.append(new_line)

    if not changed:
        return False

    atomic_write(path, head + "".join(out_lines))
    return True


def find_backlinks(notes, note):
    """Notes whose body links to `note` (matched on its current filename),
    newest first."""
    fname = os.path.basename(note["path"]).lower()
    # A note that links here has the filename in its body, so a substring test
    # rules out nearly every note before the line-by-line link parse, which
    # over the whole vault takes over 100ms. The ".md" is left off since
    # wikilinks are. Not usable for a name with a sigma: lower() picks σ or ς
    # by what follows, so the same name can lowercase differently in the body.
    stem = fname[:-3]
    if "σ" in stem or "ς" in stem:
        stem = ""
    out = []
    for m in notes:
        if m["path"] == note["path"] or stem not in search_text(m)[1]:
            continue
        if any(l.lower() == fname for l in extract_links(content(m))):
            out.append(m)
    return sort_notes(out, "modified", True)


# ----------------------------
# Tag filtering (t / T views)
# ----------------------------

def tag_stats(notes):
    """Per-tag usage across `notes`: {tag: (count, last_ts)}, where last_ts is
    the newest modified date among the notes carrying the tag."""
    stats = {}
    for n in notes:
        ts = n.get("modificationDate") or 0
        for t in n.get("tags") or []:
            c, last = stats.get(t, (0, 0))
            stats[t] = (c + 1, max(last, ts))
    return stats


# Sort modes for the tags view (s cycles). "recent" is the default: tag
# counts rank your history, but the newest modified date among a tag's notes
# ranks what you're actually working on now.
TAG_SORTS = ["recent", "count", "name"]


def sort_tag_stats(stats, mode):
    """[(tag, count, last_ts)] in the chosen order, with deterministic
    tie-breaks (recent -> count -> name)."""
    items = [(t, c, last) for t, (c, last) in stats.items()]
    if mode == "count":
        items.sort(key=lambda x: (-x[1], x[0]))
    elif mode == "name":
        items.sort(key=lambda x: x[0])
    else:  # recent
        items.sort(key=lambda x: (-x[2], -x[1], x[0]))
    return items


def filter_by_tags(notes, active):
    """Notes carrying every tag in `active`, input order preserved.
    An empty `active` matches everything (no constraint)."""
    need = set(active)
    if not need:
        return list(notes)
    return [n for n in notes if need <= set(n.get("tags") or [])]


def tagf_active(tagf):
    """The tags a tag-filter state actually filters on: all of them while
    idx is -1, otherwise just the cycled-to tag."""
    if tagf["idx"] < 0:
        return list(tagf["tags"])
    return [tagf["tags"][tagf["idx"]]]


def tagf_label(tagf):
    """Header label for the tag filter: active tags plain, inactive in
    parens — '(#a) #b (#c)' when cycled to #b, '#a #b #c' for all."""
    if tagf["idx"] < 0:
        return " ".join("#" + t for t in tagf["tags"])
    return " ".join(
        "#" + t if i == tagf["idx"] else "(#" + t + ")"
        for i, t in enumerate(tagf["tags"])
    )


# ----------------------------
# Duplicate detection
# ----------------------------

def find_duplicates(notes):
    groups = collections.defaultdict(list)
    for n in notes:
        key = title(n).lower().strip()
        groups[key].append(n)
    result = []
    for key in sorted(groups):
        group = groups[key]
        if len(group) >= 2:
            result.extend(sorted(group, key=lambda n: n.get("modificationDate") or 0, reverse=True))
    return result


# ----------------------------
# Meeting pins
# ----------------------------
#
# A note's frontmatter can list the meetings it preps or logs:
#
#   meetings:
#     - 2026-10-16 10:15-11:00 -04:00
#
# date, start-end in 24-hour time, and the UTC offset (without one, local
# time). From five minutes before a meeting starts until an hour after it
# ends, the note is pinned to the top of the plain notes list in its default
# order and carries a » in the list's gutter: amber until the start, green
# from then on. A series note lists every meeting; whichever is in its
# window pins it.
#
# It can also name notes to bring along, by file name:
#
#   pin_with:
#     - AbbVie account
#
# While the note is pinned, those pin directly under it with a ›, in the
# same color: the context for the meeting (an account note, last week's
# occurrence of a series).

PIN_BEFORE = 5 * 60       # seconds a note is pinned before its meeting starts
PIN_AFTER = 60 * 60       # ...and after it ends
MEETING_MARK = "»"
COMPANION_MARK = "›"


def meeting_pins_on():
    """The `meeting_pins` setting: off means no pinning and no », while the
    notes keep their `meetings:` lines for when it's turned back on.
    Default: on."""
    return config_bool("meeting_pins", True)


_MEETING_RE = re.compile(
    r"\s*(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})(?::\d{2})?"
    r"\s*[-–]\s*(\d{1,2}):(\d{2})(?::\d{2})?"
    r"(?:\s*(Z)|\s+([+-])(\d{2}):?(\d{2}))?\s*$")


def parse_meeting(s):
    """(start_ts, end_ts) for one `meetings:` entry, or None if it doesn't
    parse. The documented form is `2026-10-16 10:15-11:00 -04:00`; a
    calendar export's `Z` for UTC and `:SS` on the times are taken too,
    since an entry that doesn't parse is dropped without a word. An end at
    or before the start runs past midnight into the next day."""
    m = _MEETING_RE.match(str(s or ""))
    if not m:
        return None
    y, mo, d, h1, m1, h2, m2, zulu, sign, oh, om = m.groups()
    tz = None
    if zulu:
        tz = timezone.utc
    elif sign:
        off = timedelta(hours=int(oh), minutes=int(om))
        tz = timezone(off if sign == "+" else -off)
    try:
        start = datetime(int(y), int(mo), int(d), int(h1), int(m1), tzinfo=tz)
        end = start.replace(hour=int(h2), minute=int(m2))
    except ValueError:
        return None
    if end <= start:
        end += timedelta(days=1)
    return start.timestamp(), end.timestamp()


def note_meetings(value):
    """The parsed meetings from a frontmatter `meetings:` value — a list, or
    a single entry written inline. Entries that don't parse are skipped."""
    items = value if isinstance(value, list) else [value] if value else []
    return [t for t in (parse_meeting(v) for v in items) if t]


def bad_meetings(value):
    """The entries in a frontmatter `meetings:` value that don't parse, as
    written. note_meetings drops them; these are what the g? walk and the
    warning name, since a note that should pin and doesn't gives no sign."""
    items = value if isinstance(value, list) else [value] if value else []
    return [str(v) for v in items if parse_meeting(v) is None]


def meeting_pin(n, now):
    """(start_ts, started) of the meeting holding `n` pinned at `now`, or None.
    With several in their window at once, the earliest start wins."""
    best = None
    for start, end in n.get("meetings") or ():
        if start - PIN_BEFORE <= now < end + PIN_AFTER:
            if best is None or start < best[0]:
                best = (start, now >= start)
    return best


def note_names(value):
    """The note names in a frontmatter `pin_with:` value — a list or one
    inline entry — as lowercase file stems. A [[wikilink]] or a trailing .md
    is accepted and stripped."""
    items = value if isinstance(value, list) else [value] if value else []
    out = []
    for v in items:
        s = str(v).strip() if v is not None else ""
        if s.startswith("[[") and s.endswith("]]"):
            s = s[2:-2].strip()
        if s.lower().endswith(".md"):
            s = s[:-3]
        if s:
            out.append(s.lower())
    return out


def pin_plan(notes, now):
    """The pinned notes among `notes`, in the order they lead the list:
    [(note, started, companion)]. Notes whose own meeting is on come by
    meeting start (ties keep list order), each followed by the notes its
    `pin_with:` names that are in `notes` too. A companion shows once, under
    the earliest meeting naming it, and never under a note that is pinned in
    its own right — that one keeps its own place."""
    own = sorted(((p[0], i, n, p[1]) for i, n in enumerate(notes)
                  if n.get("meetings")
                  for p in (meeting_pin(n, now),) if p),
                 key=lambda x: (x[0], x[1]))
    if not own:
        return []
    own_ids = {id(n) for _, _, n, _ in own}
    by_stem = {}
    if any(n.get("pin_with") for _, _, n, _ in own):
        for n in notes:
            by_stem.setdefault(_stem(n["path"]).lower(), []).append(n)
    plan, seen = [], set()
    for _, _, n, started in own:
        plan.append((n, started, False))
        seen.add(id(n))
        here = os.path.dirname(n["path"])
        for name in n.get("pin_with") or ():
            c = companion_for(by_stem.get(name) or (), here)
            if c is not None and id(c) not in seen and id(c) not in own_ids:
                plan.append((c, started, True))
                seen.add(id(c))
    return plan


def companion_for(candidates, here):
    """The note a `pin_with:` name means when several share its stem: the
    one in the meeting note's own folder `here` (a kajero keeps an account
    note beside its meetings), else the first in list order. None when
    there are none."""
    for c in candidates:
        if os.path.dirname(c["path"]) == here:
            return c
    return candidates[0] if candidates else None


def pin_order(notes, plan):
    """`notes` with the notes in `plan` (a pin_plan) moved to the front; the
    rest keep their order."""
    if not plan:
        return notes
    first = {id(n) for n, _, _ in plan}
    return [n for n, _, _ in plan] + [n for n in notes if id(n) not in first]


def plan_marks(plan):
    """{id(note): (started, companion)} for a pin_plan, for drawing each
    pinned note's » or ›."""
    return {id(n): (started, companion) for n, started, companion in plan}


def pin_meetings(notes, now):
    """`notes` with the pinned ones (pin_plan) moved to the front; the rest
    keep their order."""
    return pin_order(notes, pin_plan(notes, now))


def pin_marks(notes, now):
    """{id(note): (started, companion)} for the pinned notes among `notes`."""
    return plan_marks(pin_plan(notes, now))


# ----------------------------
# Resurface (open-loop review)
# ----------------------------

def load_review():
    """Snooze state for open loops, keyed by note id: {id: {"due": ts}}.
    Stored outside the notes (invisible persistence), gitignored."""
    try:
        with open(REVIEW_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_review(review):
    try:
        atomic_write(REVIEW_FILE, json.dumps(review, indent=0, sort_keys=True))
    except Exception:
        pass


def prune_review(review, notes, now=None):
    """Drop review entries that can no longer matter: the note is gone or no
    longer tagged #loop, or the snooze already expired (an expired entry and a
    missing one behave identically in find_loops). Keeps the review file from
    growing without bound. Mutates review; returns True if anything was
    removed."""
    if now is None:
        now = datetime.now().timestamp()
    live = {n.get("id") for n in notes if LOOP_TAG in (n.get("tags") or [])}
    stale = [k for k, v in review.items()
             if k not in live or not isinstance(v, dict) or v.get("due", 0) <= now]
    for k in stale:
        del review[k]
    return bool(stale)


def find_loops(notes, review, now=None):
    """Notes tagged #loop that are currently due (not snoozed into the future),
    most stale first so the longest-neglected loop surfaces at the top."""
    if now is None:
        now = datetime.now().timestamp()
    loops = []
    for n in notes:
        if LOOP_TAG not in (n.get("tags") or []):
            continue
        r = review.get(n.get("id"))
        if r and r.get("due", 0) > now:
            continue
        loops.append(n)
    loops.sort(key=lambda n: n.get("modificationDate") or 0)
    return loops


def snooze_loop(review, note_id, now=None):
    """Quick defer: push a loop out of view for a fixed short horizon. Mutates
    the review dict and returns the number of days snoozed."""
    if now is None:
        now = datetime.now().timestamp()
    schedule_loop(review, note_id, now + SNOOZE_DAYS * 86400)
    return SNOOZE_DAYS


def parse_when(s, now=None):
    """Parse a human horizon into a due timestamp, or None if unparseable.

    Accepts relative offsets (+10d, +2w, +3mo, +1y), bare day counts ("14"),
    absolute ISO dates ("2026-12-01"), a few keywords (today, tomorrow,
    next week/month/year, someday), and month names, US month/day and
    weekdays ("dec", "dec 1", "12/1", "fri") via parse_calendar_when."""
    if now is None:
        now = datetime.now().timestamp()
    s = s.strip().lower()
    if not s:
        return None

    keywords = {
        "today": 0, "tomorrow": 1,
        "week": 7, "next week": 7,
        "month": 30, "next month": 30,
        "quarter": 90,
        "year": 365, "next year": 365,
        "someday": 365,
    }
    if s in keywords:
        return now + keywords[s] * 86400

    m = re.fullmatch(r'\+?(\d+)\s*(d|day|days|w|wk|week|weeks|mo|mon|month|months|y|yr|year|years)?', s)
    if m:
        n = int(m.group(1))
        unit = (m.group(2) or "d")[0:2]
        if unit.startswith("w"):
            days = n * 7
        elif unit == "mo":   # all month spellings slice to "mo"
            days = n * 30
        elif unit.startswith("y"):
            days = n * 365
        else:
            days = n
        return now + days * 86400

    for fmt_str in ("%Y-%m-%d", "%Y/%m/%d", "%m-%d-%Y", "%m/%d/%Y"):
        try:
            # Local midnight, matching the local strftime that pins relative
            # horizons in schedule_inline_loop — UTC here would skew every
            # round-tripped date by the timezone offset.
            dt = datetime.strptime(s, fmt_str)
            return dt.timestamp()
        except ValueError:
            continue
    return parse_calendar_when(s, now)


def _name_index(full, abbr):
    """Map each case-folded spelling in a `calendar` name table to its index.
    Lookup is by prefix (see _match_name), so these are just the stems."""
    return [(i, {full[i].casefold(), abbr[i].casefold().rstrip(".")})
            for i in range(len(full)) if full[i]]


def _match_name(word, index):
    """The index whose name starts with `word` (at least three letters, so
    "ma" can't silently pick March over May), or None when nothing or more
    than one name matches. "dec", "decem" and "december" all hit December,
    and "sept" works because it's a prefix of the full name."""
    if len(word) < 3 or not word.isalpha():
        return None
    hits = {i for i, names in index if any(n.startswith(word) for n in names)}
    return hits.pop() if len(hits) == 1 else None


def parse_calendar_when(s, now):
    """Calendar dates the strict formats in parse_when miss: a month name
    ("december", "dec", "dec 1", "1 dec", "dec 1 2027"), a US month/day with
    an optional short year ("12/1", "12/1/27"), or a weekday ("fri",
    "next friday"). Month and weekday names come from the `calendar` module,
    so they follow the locale instead of a hardcoded list.

    A date with no year means its next occurrence, never today or the past:
    "dec" asked in December means next December. A bare month is its 1st.
    Returns local midnight, like the ISO formats, or None."""
    words = [w for w in re.split(r"[\s,/.-]+", s) if w]
    if not words:
        return None
    today = datetime.fromtimestamp(now).replace(
        hour=0, minute=0, second=0, microsecond=0)

    if words[0] == "next":
        words = words[1:]
    if len(words) == 1:
        wd = _match_name(words[0], _name_index(calendar.day_name, calendar.day_abbr))
        if wd is not None:
            ahead = (wd - today.weekday() - 1) % 7 + 1   # 1..7, never today
            return today.timestamp() + ahead * 86400

    month = day = year = None
    months = _name_index(calendar.month_name, calendar.month_abbr)
    nums = []
    for w in words:
        m = _match_name(w, months)
        if m is not None and month is None:
            month = m
        elif w.isdigit():
            nums.append(int(w))
        else:
            return None
    if month is None:
        if len(nums) not in (2, 3):     # bare numbers are the day counts above
            return None
        month, day, year = nums[0], nums[1], nums[2] if len(nums) == 3 else None
    elif len(nums) == 1 and nums[0] > 31:  # "dec 2027"
        year = nums[0]
    elif len(nums) == 1:
        day = nums[0]
    elif len(nums) == 2:
        day, year = nums
    elif nums:
        return None
    if year is not None and year < 100:
        year += 2000

    try:
        dt = datetime(year or today.year, month, day or 1)
        if year is None and dt <= today:
            dt = dt.replace(year=today.year + 1)
    except ValueError:                  # 2/30, month 13, Feb 29 rolled forward
        return None
    return dt.timestamp()


def schedule_loop(review, note_id, due_ts):
    """Set an explicit resurface date for a loop (mutates the review dict).

    Keeps the entry's "src" — the inline "#loop <date>" last applied — so the
    next save of the note sees that date as already applied and leaves this
    due date standing (see schedule_inline_loop)."""
    entry = {"due": due_ts}
    src = (review.get(note_id) or {}).get("src")
    if src:
        entry["src"] = src
    review[note_id] = entry


def repeatable(state):
    """What `.` would repeat right now: "sched", "tags", or None.

    Whichever change was made last is the one `.` repeats, as in vim — so
    triaging loops with S then reaching for `.` schedules, and tagging with #
    then reaching for `.` tags, without a mode to remember. A schedule only
    means anything against a loop being resurfaced, so outside that view `.`
    falls back to the last tag addition rather than scheduling a note that
    isn't in the queue."""
    if (state.get("_last_repeat") == "sched" and state.get("_last_sched")
            and state.get("review_mode")):
        return "sched"
    return "tags" if state.get("_last_tags") else None


def apply_schedule(state, note, when, record):
    """Schedule `note` to resurface at `when` (the raw prompt text, e.g. "2w"),
    recording the change so u/^R can walk back over it. Returns True when the
    text parsed and the schedule was set; False leaves everything untouched.

    Shared by the S prompt and by `.` repeating it, so a repeated schedule is
    undone exactly like a typed one."""
    due = parse_when(when)
    if due is None:
        return False
    nid = note["id"]
    before = state["_review"].get(nid)
    schedule_loop(state["_review"], nid, due)
    save_review(state["_review"])
    record({"kind": "defer", "id": nid, "path": note["path"],
            "before": before, "after": state["_review"][nid]})
    return True


# "#loop <when>" anywhere in a note body schedules it inline (see
# schedule_inline_loop). The lookahead keeps "#loops" etc. from matching.
LOOP_SPEC_RE = re.compile(r'(?<![/\w])#' + LOOP_TAG + r'(?![\w-])[ \t]+(\S+)')


def schedule_inline_loop(path):
    """Apply an inline "#loop <when>" horizon typed anywhere in a note (e.g.
    "#loop 3d", "#loop 2w", "#loop 2026-12-01"): set the loop's due date in
    the review file, and rewrite a relative horizon to the absolute date it
    resolved to ("#loop 3d" -> "#loop 2026-06-12") so later saves can't
    re-anchor it. An absolute date is re-applied only when it differs from
    the last one applied (the review entry's "src"), so in-app snoozes (z/S)
    survive ordinary re-saves; hand-editing the date reschedules. Fenced code
    and ASCII-art lines are skipped, like hashtag extraction; the first valid
    horizon wins. Returns True if the note body was rewritten."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return False

    if not text.startswith("---\n"):
        return False
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return False

    note_id = parse_frontmatter(text[4:fm_end]).get("id")
    if not note_id or not isinstance(note_id, str):
        return False

    head = text[:fm_end + 5]
    body_lines = text[fm_end + 5:].split("\n")

    fence = None
    for i, line in enumerate(body_lines):
        stripped = line.strip()
        hit, fence = fence_line(stripped, fence)
        if hit:
            continue
        if fence or STRAY_HASH_RE.search(line):
            continue
        m = LOOP_SPEC_RE.search(line)
        if not m:
            continue
        token = m.group(1).rstrip(".,;:!?)")   # tolerate trailing prose punctuation
        if not token or parse_when(token) is None:
            continue

        review = load_review()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
            # Absolute date: apply only when it changed (src guard).
            if (review.get(note_id) or {}).get("src") != token:
                review[note_id] = {"due": parse_when(token), "src": token}
                save_review(review)
            return False

        # Relative horizon: resolve to a calendar date once and pin that date
        # in the body. Due is canonicalized through the written date so a
        # reconstructed review file lands on the same timestamp.
        date_str = datetime.fromtimestamp(parse_when(token)).strftime("%Y-%m-%d")
        review[note_id] = {"due": parse_when(date_str), "src": date_str}
        save_review(review)

        start = m.start(1)
        body_lines[i] = line[:start] + date_str + line[start + len(token):]
        try:
            atomic_write(path, head + "\n".join(body_lines))
        except Exception:
            return False
        return True

    return False


# ----------------------------
# Atomic write helper
# ----------------------------

def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# ----------------------------
# Undo-stack persistence
# ----------------------------
#
# The undo/redo stacks survive across sessions via an append-only JSON-lines
# journal, local to this machine and keyed by notes dir. It must NEVER live in
# the synced notes tree: O_APPEND atomicity doesn't hold over Syncthing/NFS.
#
# Each line is one event — an action ("act"), an "undo"/"redo" navigation, or a
# "session" launch/quit marker. Replaying the events reconstructs the exact
# undo/redo state (an action clears redo; undo moves undo's top to redo; redo
# moves it back), so the live stacks and the journal never diverge.
#
# Appends are written as a single os.write of one newline-terminated line,
# which O_APPEND keeps atomic between concurrent writers. They take only a
# SHARED lock on a stable .lock file; the rare launch-time compaction (which
# rewrites the journal) takes it EXCLUSIVELY, so a rewrite can never race an
# append and lose it.

UNDO_LOG_CAP = 500   # live undo entries kept when the journal is compacted


def undo_log_path():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    key = hashlib.sha1(NOTES_DIR.encode("utf-8")).hexdigest()[:12]
    return os.path.join(base, "notoj", key, "undo.jsonl")


# ----------------------------
# Last-change position (open_position = last_edit)
# ----------------------------
#
# Where the last change to a note was MADE — Vim's `.` mark, the one `g;` and
# `gi` go to. Edit the last line of a note and then a line in the middle, and
# this is the middle line: it is the change made most recently in time, not the
# one furthest down the file. That distinction is why this can't be recovered
# from a diff of the before and after text, which only knows where the changes
# are, not what order they happened in.
#
# It can't be read out of viminfo either. Vim writes `.` and `^` to the file on
# exit, but does not restore them into a later session's buffer (tested on Vim
# 8.2: they come back 0), unlike the `"` mark that open_position=cursor rides
# on. So notoj asks the session that made the change: the sourced vimscript
# writes `line(".")`/`col(".")` for `.` to $NOTOJ_EDIT_MARK on VimLeavePre, and
# edit_in_editor reads it back and files it under the note's path.
#
# Only edits made through notoj leave a mark, and only ones that reached the
# disk are kept. A note edited on your phone, or in a non-Vim editor, has none
# and opens at its title instead.
#
# The map lives beside the undo journal (local to this machine, keyed by notes
# dir, never inside the synced tree) as a plain {path: [line, col]} JSON file.
# It is a convenience, not a record: any read or write failure costs the title
# fallback and nothing else.

EDIT_MARKS_CAP = 2000   # notes remembered before the oldest entries are dropped


def edit_marks_path():
    return os.path.join(os.path.dirname(undo_log_path()), "edit-marks.json")


def read_edit_mark_file(path):
    """The (line, col) a spawned Vim wrote to its $NOTOJ_EDIT_MARK file, or
    None when it wrote nothing (no change was made, or it isn't a Vim)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            parts = f.read().split()
    except OSError:
        return None
    try:
        line, col = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None
    return (line, max(1, col)) if line > 0 else None


def record_edit_mark(path, mark):
    """File `mark` — the (line, col) of the change this edit made last — as the
    note's last-change position. Silent on any failure: a missing mark only
    costs the title fallback."""
    if not mark:
        return
    marks = _read_edit_marks()
    marks.pop(path, None)          # re-insert so this note is the newest entry
    marks[path] = [mark[0], mark[1]]
    for stale in list(marks)[:-EDIT_MARKS_CAP]:
        del marks[stale]
    try:
        p = edit_marks_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(marks, f, separators=(",", ":"))
        os.replace(tmp, p)
    except (OSError, TypeError, ValueError):
        pass


def _read_edit_marks():
    try:
        with open(edit_marks_path(), "r", encoding="utf-8") as f:
            marks = json.load(f)
    except (OSError, ValueError):
        return {}
    return marks if isinstance(marks, dict) else {}


def move_edit_mark(old_path, new_path):
    """Follow a note's mark when the file is renamed (a retitle) or restored
    out of the trash, so the position isn't lost with the old name."""
    if old_path == new_path:
        return
    marks = _read_edit_marks()
    if old_path not in marks:
        return
    marks[new_path] = marks.pop(old_path)
    try:
        p = edit_marks_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(marks, f, separators=(",", ":"))
        os.replace(tmp, p)
    except (OSError, TypeError, ValueError):
        pass


def last_edit_mark(path):
    """(line, col) of the last change made to a note through notoj, or None."""
    v = _read_edit_marks().get(path)
    if isinstance(v, int):        # a line alone, from an older marks file
        v = [v, 1]
    if not isinstance(v, list) or len(v) != 2:
        return None
    line, col = v
    if not isinstance(line, int) or not isinstance(col, int) or line < 1:
        return None
    return (line, max(1, col))


def undo_persist_on():
    return bool(UNDO_LOG) and config_bool("undo.persist", True)


def _undo_lock(flag):
    """Take `flag` (LOCK_SH/LOCK_EX) on the journal's stable lock file. Returns
    the locked fd, or None when locking is unavailable."""
    try:
        lfd = os.open(UNDO_LOG + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(lfd, flag)
    except OSError:
        os.close(lfd)
        return None
    return lfd


def _undo_unlock(lfd):
    try:
        fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def log_event(rec):
    """Append one event to the undo journal (no-op when persistence is off)."""
    if not undo_persist_on():
        return
    line = (json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8")
    lfd = _undo_lock(fcntl.LOCK_SH)
    if lfd is None:
        return
    try:
        fd = os.open(UNDO_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)   # one write() == one atomic append under O_APPEND
        finally:
            os.close(fd)
    except OSError:
        pass
    finally:
        _undo_unlock(lfd)


def _read_undo_log():
    try:
        with open(UNDO_LOG, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return []
    recs = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            recs.append(json.loads(line))
        except ValueError:
            # A half-written trailing line from a crash mid-append: skip it.
            continue
    return recs


def replay_log(recs):
    """Reconstruct (undo, redo) stacks from journal events, mirroring the live
    record/undo/redo semantics."""
    undo, redo = [], []
    for rec in recs:
        t = rec.get("t")
        if t == "act":
            act = rec.get("act")
            if act:
                undo.append(act)
                redo.clear()
        elif t == "undo":
            if undo:
                redo.append(undo.pop())
        elif t == "redo":
            if redo:
                undo.append(redo.pop())
        # "session" markers carry no stack effect.
    return undo, redo


def load_undo():
    """Seed the undo/redo stacks from the journal — empty when persistence is
    off or no journal exists yet."""
    if not undo_persist_on():
        return [], []
    return replay_log(_read_undo_log())


def compact_log():
    """When the journal has grown large, rewrite it down to the last
    UNDO_LOG_CAP live undo entries. Exclusive-locked so no append races the
    rewrite. The persisted redo stack is dropped — a redo across a compaction
    isn't worth the event-ordering bookkeeping. Best called once at launch."""
    if not undo_persist_on():
        return
    lfd = _undo_lock(fcntl.LOCK_EX)
    if lfd is None:
        return
    try:
        recs = _read_undo_log()
        if len(recs) <= UNDO_LOG_CAP * 4:
            return
        undo, _redo = replay_log(recs)
        undo = undo[-UNDO_LOG_CAP:]
        lines = [json.dumps({"t": "act", "act": a}, separators=(",", ":"))
                 for a in undo]
        body = "\n".join(lines) + ("\n" if lines else "")
        tmp = UNDO_LOG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, UNDO_LOG)
    except OSError:
        pass
    finally:
        _undo_unlock(lfd)


def session_alive(sess):
    """True if `sess` ("<pid>-<ts>") names a process still running on this
    machine. Used only to word the cross-session prompt (a live other instance
    vs. a finished previous session); pid reuse can at worst mislabel the
    wording, never the action."""
    try:
        pid = int(str(sess).split("-", 1)[0])
    except (ValueError, AttributeError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ----------------------------
# Git snapshot helpers
# ----------------------------

GITIGNORE_ENTRIES = [
    ".trash/", ".notoj_state", ".new_*.md", ".notoj_review.json",
    # Editor scratch. Vim names its swap for "note.md" ".note.md.swp", which
    # `git add -A` picks up: binary, uncompressible, and rewritten on every
    # keystroke, so one abandoned session can add dozens of revisions.
    "*.swp", "*.swo",
    # Syncthing conflict copies. resolve_conflict() snapshots the copy it is
    # about to delete with `git add -f`, so ignoring them here costs nothing
    # and enforces what that function already assumes: conflict copies enter
    # history only as their own deliberate commit, never as part of a
    # routine snapshot.
    "*.sync-conflict-*",
]


def ensure_gitignore():
    """Make sure notoj's private files stay out of the snapshot history, even
    for note repos that were initialized before a given entry existed."""
    gitignore = os.path.join(NOTES_DIR, ".gitignore")
    try:
        existing = []
        if os.path.exists(gitignore):
            with open(gitignore, "r", encoding="utf-8") as f:
                existing = f.read().splitlines()
        missing = [e for e in GITIGNORE_ENTRIES if e not in existing]
        if not missing:
            return
        sep = "" if (not existing or existing[-1] == "") else "\n"
        with open(gitignore, "a", encoding="utf-8") as f:
            f.write(sep + "\n".join(missing) + "\n")
    except Exception:
        pass


def syncthing_folder_root():
    """The Syncthing folder containing the notes, or None.

    Syncthing marks every folder root with a `.stfolder` directory and reads
    `.stignore` only from there — a subdirectory's `.stignore` is not consulted.
    So the notes dir is usually the wrong place to write one: notes commonly
    live below the folder root, and a rule written beside them would be
    silently inert.
    """
    d = os.path.abspath(NOTES_DIR)
    while True:
        if os.path.exists(os.path.join(d, ".stfolder")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def ensure_stignore():
    """Keep the notes' `.git` out of Syncthing.

    Each machine commits independently, so syncing git internals corrupts the
    repo — and even after the rule is added, debris left behind can block `git
    gc` forever (see git_gc_unblock). The `.md` files still sync; only git
    internals stay machine-local.

    Syncthing is first-match-wins, so the rule is prepended: a broad include
    rule already in the file would otherwise claim `.git` first. `.stignore` is
    per-machine and does not itself sync, so this runs on every machine.

    A kajero opened as the vault gets the rule even before it is a Syncthing
    folder: it exists to be synced on its own, and Syncthing's first scan of a
    newly shared folder would otherwise carry off the repo before notoj saw
    the `.stfolder` appear.
    """
    root = syncthing_folder_root()
    if root is None and NOTES_DIR and kajero_tag(NOTES_DIR) is not None:
        root = NOTES_DIR
    if root is None:
        return False
    return _prepend_stignore(
        root, os.path.join(NOTES_DIR, ".git"),
        "// notoj keeps a machine-local git repo in the notes dir; syncing "
        "it corrupts\n// the repo. The .md files still sync; only git "
        "internals stay machine-local.\n")


def _prepend_stignore(root, path, comment):
    """Put an ignore rule for `path` at the top of the Syncthing folder
    `root`'s .stignore, after `comment`, unless the rule is already there.
    Returns True when the file was written."""
    rel = os.path.relpath(path, root)
    rule = "/" + rel.replace(os.sep, "/")
    stignore = os.path.join(root, ".stignore")
    try:
        existing = ""
        if os.path.exists(stignore):
            with open(stignore, "r", encoding="utf-8") as f:
                existing = f.read()
            if rule in existing.splitlines():
                return False
        with open(stignore, "w", encoding="utf-8") as f:
            f.write(comment + rule + "\n"
                    + ("\n" + existing if existing else ""))
    except OSError:
        return False
    return True


def ensure_kajero_stignore():
    """Keep a kajero that is its own Syncthing folder out of the folder that
    encloses the vault.

    Two Syncthing folders covering the same files fight over them, so once a
    kajero holds a `.stfolder` the enclosing folder must ignore it. Like the
    .git rule this is prepended (first match wins) and written on every
    machine, since .stignore does not sync. Returns the kajeroj it ignored.

    The kajero's own .stignore gets the .git rule too. There is no repo in
    it here, but a machine that runs notoj inside the kajero keeps one, and
    if that machine ever sends it, this one must not take it in."""
    done = []
    for k in kajeroj():
        if not os.path.exists(os.path.join(k, ".stfolder")):
            continue
        _prepend_stignore(
            k, os.path.join(k, ".git"),
            "// notoj keeps a machine-local git repo in the notes dir; syncing "
            "it corrupts\n// the repo. The .md files still sync; only git "
            "internals stay machine-local.\n")
        d = os.path.dirname(os.path.abspath(k))
        while not os.path.exists(os.path.join(d, ".stfolder")):
            parent = os.path.dirname(d)
            if parent == d:
                d = None
                break
            d = parent
        if d and _prepend_stignore(
                d, k,
                "// a notoj kajero synced as its own Syncthing folder; this "
                "folder must not\n// sync the same files too.\n"):
            done.append(k)
    return done


# A leftover Syncthing temp file inside .git/objects/, from a period when the
# repo was being synced. Read-only, not a git object, and invisible to
# everything except the one command that cares.
SYNC_DEBRIS_RE = re.compile(r"^\.syncthing\..*\.tmp$")


def _sync_debris(git_dir):
    """Paths of Syncthing temp files sitting in .git/objects/."""
    found = []
    objects = os.path.join(git_dir, "objects")
    try:
        for entry in os.listdir(objects):
            sub = os.path.join(objects, entry)
            if not os.path.isdir(sub):
                continue
            for fn in os.listdir(sub):
                if SYNC_DEBRIS_RE.match(fn):
                    found.append(os.path.join(sub, fn))
    except OSError:
        pass
    return found


def git_gc_unblock():
    """Clear a `git gc` failure caused solely by Syncthing debris.

    git repacks loose objects on its own, but a failed gc writes `.git/gc.log`
    and then *refuses to retry while that file exists* — reporting the old
    error instead of running. So a handful of stale temp files stop all
    maintenance permanently: every later commit piles up loose, and the repo
    grows without bound while the notes themselves barely change. Observed in
    the wild at 45 MiB of loose objects against a 3 MiB pack, from seven dead
    files that a `.stignore` rule had already stopped producing months earlier.

    Only clears the log when every error in it names debris we removed. A gc
    that failed for any other reason is left alone: that is real corruption,
    and hiding it would be worse than the disk it costs.
    """
    git_dir = os.path.join(NOTES_DIR, ".git")
    log = os.path.join(git_dir, "gc.log")
    if not os.path.exists(log):
        return False
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            complaints = [ln for ln in f.read().splitlines() if ln.strip()]
        debris = _sync_debris(git_dir)
        names = {os.path.basename(p) for p in debris}
        # Every complaint must name a file we are about to remove.
        for ln in complaints:
            if not any(n in ln for n in names):
                return False
        for p in debris:
            os.chmod(p, 0o644)   # git writes objects read-only
            os.remove(p)
        os.remove(log)
    except OSError:
        return False
    return True


def git_init():
    git_dir = os.path.join(NOTES_DIR, ".git")
    if not os.path.exists(git_dir):
        ensure_stignore()   # before the repo exists, so .git never syncs at all
        subprocess.run(["git", "init"], cwd=NOTES_DIR, capture_output=True)
        ensure_gitignore()
        subprocess.run(["git", "add", "-A"], cwd=NOTES_DIR, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init: notoj snapshot history"],
            cwd=NOTES_DIR, capture_output=True,
        )
    else:
        ensure_gitignore()
        ensure_stignore()
        git_gc_unblock()
    ensure_kajero_stignore()


def git_commit(msg):
    subprocess.run(["git", "add", "-A"], cwd=NOTES_DIR, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=NOTES_DIR, capture_output=True)


# ----------------------------
# History helpers
# ----------------------------

def _follow_log(path, limit=None):
    """The note's commits, newest first, following renames: one dict per
    commit with its hash, time, subject and the note's path AT that commit.
    Every retitle renames the file, so a commit before the last retitle
    holds the note under another name, and only that name finds it there."""
    rel = os.path.relpath(path, NOTES_DIR)
    argv = ["git", "log", "--follow", "--format=%x01%H\t%at\t%s", "--name-only"]
    if limit:
        argv.append(f"-n{limit}")
    r = subprocess.run(argv + ["--", rel], cwd=NOTES_DIR,
                       capture_output=True, text=True)
    commits = []
    for entry in r.stdout.split("\x01")[1:]:
        lines = [l for l in entry.splitlines() if l]
        if not lines or lines[0].count("\t") < 2:
            continue
        h, ts, msg = lines[0].split("\t", 2)
        commits.append({"hash": h, "ts": float(ts), "msg": msg,
                        "path": lines[1] if len(lines) > 1 else rel})
    return commits


def get_note_commits(path):
    return _follow_log(path)


def get_diff_lines(path, commit_hash, old_rel=None):
    """The diff from the note at `commit_hash` to the file now. `old_rel` is
    the note's path in that commit when it has been renamed since; naming
    both paths with -M diffs the content instead of showing a whole new file."""
    rel = os.path.relpath(path, NOTES_DIR)
    paths = [old_rel, rel] if old_rel and old_rel != rel else [rel]
    r = subprocess.run(
        ["git", "diff", "-M", commit_hash, "--", *paths],
        cwd=NOTES_DIR, capture_output=True, text=True
    )
    return r.stdout.splitlines()


def open_vimdiff_at(path, commit_hash, old_rel=None):
    rel = old_rel or os.path.relpath(path, NOTES_DIR)
    r = subprocess.run(
        ["git", "show", f"{commit_hash}:{rel}"],
        cwd=NOTES_DIR, capture_output=True, text=True
    )
    if r.returncode != 0:
        return
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(r.stdout)
        tmp = f.name
    try:
        suspend_curses()
        launch(["vimdiff", tmp, path])
    finally:
        os.unlink(tmp)


def open_hist_last(n):
    commits = _follow_log(n["path"], 2)
    if len(commits) < 2:
        return False
    open_vimdiff_at(n["path"], commits[1]["hash"], commits[1]["path"])
    return True


def count_note_commits(path):
    """How many commits touch this note (capped at 2): the h/H footer hint
    only needs "has an earlier version or not".

    The pathspec makes git diff every commit's tree until it finds the
    matches, which on a long-lived vault costs seconds — so this is never
    called on the input thread; _hist_launch runs it in a daemon thread and
    the main loop harvests via _hist_harvest."""
    rel = os.path.relpath(path, NOTES_DIR)
    r = subprocess.run(
        ["git", "log", "--follow", "-2", "--format=%H", "--", rel],
        cwd=NOTES_DIR, capture_output=True, text=True
    )
    return sum(1 for x in r.stdout.strip().splitlines() if x)


def _hist_launch(state):
    """Kick off one background commit-count fetch for the settled note.

    Runs from the idle tick. At most one fetch is ever in flight; the result
    lands in state["_hist_done"] and is picked up by _hist_harvest on a later
    loop pass. A stale fetch (the caches were cleared mid-flight) is discarded
    at harvest time via the generation counter."""
    if not state["_hist_dirty"] or state["_hist_fetching"] is not None:
        return
    p = state["_hist_path"]
    state["_hist_dirty"] = False
    if p is None:
        return
    if p in state["_hist_cache"]:
        state["_hist_count"] = state["_hist_cache"][p]
        return
    gen = state["_hist_gen"]
    state["_hist_fetching"] = (p, gen)
    threading.Thread(target=_hist_worker, args=(state, p, gen),
                     daemon=True).start()


def _hist_worker(state, path, gen):
    """Body of the background thread: run git, publish one result. Always
    appends exactly once, so the fetching slot can always be freed."""
    try:
        cnt = count_note_commits(path)
    except Exception:
        cnt = 0
    state["_hist_done"].append((path, gen, cnt))


def input_timeout_ms(state, rotating):
    """How long getch may wait for a key before the loop gets an ERR tick.

    These budgets ARE the scroll contract: nothing here ever waits on disk or
    a subprocess (TestScrollHotPath pins that), so every number below is just
    "how soon the loop wakes up to look at something".

    150ms  while a background commit-count fetch is in flight — wake soon
           enough that the h/H hint lands promptly when the fetch finishes.
    120ms  while a fetch is pending for the settled note — launches it soon
           after you stop moving, without firing mid-scroll.
    400ms  while pooled status messages rotate through the bar.
    2000ms plain idle — the external-change / conflict scan cadence.

    A live transient message caps the wait so it fades within ~a tenth of a
    second of its deadline rather than a full idle period later."""
    if state["_hist_fetching"] is not None:
        return 150
    if state["_hist_dirty"]:
        return 120
    budget = 400 if rotating else 2000
    if recipe_timer_ringing():
        budget = min(budget, 250)       # the alarm box flashes
    elif recipe_timer_left() is not None:
        budget = min(budget, 1000)      # a recipe timer's countdown in the header
    if state.get("_msg_pool") and state.get("_msg_until") is not None:
        remaining = state["_msg_until"] - time.monotonic()
        budget = max(100, min(budget, int(remaining * 1000) + 50))
    return budget


# How long a status message keeps the footer before fading back to the hints.
MSG_TTL = 3.0


def msgs_expired(state, now=None):
    """True when the live message pool has outlived its transient beat."""
    if not state.get("_msg_pool"):
        return False
    until = state.get("_msg_until")
    return until is not None and (now if now is not None
                                  else time.monotonic()) >= until


def _hist_harvest(state):
    """Collect finished background counts: fill the cache, free the fetching
    slot, and update the footer count if the user is still on that note.
    Results whose generation was invalidated mid-flight are dropped.

    The done-list is swapped out atomically rather than iterated in place, so
    a worker appending during harvest can't lose its result."""
    if not state["_hist_done"]:
        return
    done, state["_hist_done"] = state["_hist_done"], []
    for path, gen, cnt in done:
        if state["_hist_fetching"] == (path, gen):
            state["_hist_fetching"] = None
        if gen != state["_hist_gen"]:
            continue
        state["_hist_cache"][path] = cnt
        if path == state["_hist_path"]:
            state["_hist_count"] = cnt


MODAL_QUIT = object()
# Sentinel returned through a modal's on_key: the user pressed q — quit the
# whole app, like q everywhere else (ESC is the "back" key inside modals).


def modal_list(stdscr, view):
    """Run a modal list screen — the chrome shared by the history, tags,
    backlinks, and help views: erase, narrow-window bail, underlined header
    row, left list with the cursor row reversed, optional divider + right
    preview pane, footer band, and a blocking key loop speaking the shared
    nav vocabulary (nav_delta / clamp_list / gg).

    `view` is a dict of callbacks/settings:
      count()                            -> number of list rows
      header(w) / footer()               -> bar texts
      draw_row(scr, y, i, selected, lw)  -> draw row i at screen row y
      draw_preview(scr, x0, pw, ph, cur) -> right pane (omit for full-width)
      on_key(k, st) -> None to keep looping, or a 1-tuple (result,) to close
      on_move(st)                        -> selection changed (nav or gg)
      cur                                -> initial cursor index (default 0)
      search                             -> {"items": fn, "match": fn}: give
                                            the view a "/" filter (see below)
      preview_lines(sel)                 -> total line count of the preview
                                            for original index `sel`; when
                                            present the scaffold owns PgDn/
                                            PgUp preview scrolling (offset in
                                            st["p_off"], step from the
                                            preview_scroll config, reset on
                                            selection change, passed to
                                            draw_preview as its last arg)
      pending()                          -> True while the rows are still being
                                            loaded in the background; the view
                                            stays usable and redraws when they
                                            arrive (omit when they are ready)

    st is {"cur", "off", "page_h", "sel"}; on_key may move the cursor through
    it. st["sel"] is the selected index into the view's ORIGINAL list — equal
    to st["cur"] normally, mapped through the filter while a "/" search is
    narrowing the rows. Views index their data with st["sel"], never st["cur"].
    Returns the value from on_key's closing tuple.

    "/" search: when view["search"] is present, the scaffold owns the whole
    lifecycle — "/" opens an EditBuffer, printable keys narrow the rows live
    (match(item, lowercased_query) over items()), the header gains "/query
    (n)", bare ESC clears the filter (it never exits the view), and Enter is
    forwarded to on_key with st["sel"] valid so the view's select action
    works unchanged on a filtered list. Full readline editing comes with the
    buffer. Adding search to a view is one dict entry. Searchable views'
    draw_row receives the lowercased live query as an extra trailing arg
    ("" outside search) so rows can highlight the match."""
    st = {"cur": view.get("cur", 0), "off": 0, "page_h": 1, "sel": 0,
          "p_off": 0}
    on_key = view["on_key"]
    search = view.get("search")
    preview_lines = view.get("preview_lines")
    sq = None     # EditBuffer while the "/" filter is open, else None
    idx = None    # filtered positions into search["items"]() (None = no filter)

    def peek():
        # ESC follow-up byte for EditBuffer's Alt chords: a real Alt-key sends
        # ESC and the letter back-to-back, so it's already buffered; look with
        # a short window. The main loop resets the timeout each iteration.
        stdscr.timeout(25)
        nxt = stdscr.getch()
        stdscr.timeout(500)
        return nxt

    def count_f():
        return len(idx) if idx is not None else view["count"]()

    def orig(i):
        return idx[i] if idx is not None else i

    def refilter():
        nonlocal idx
        idx = filter_indices(search["items"](), search["match"], sq.text)
    eof_spins = 0
    # Tick twice a second rather than blocking: a resize is only guaranteed
    # to be noticed by the size poll below (SIGWINCH may surface as
    # KEY_RESIZE, as ERR, or not wake a blocked getch at all, depending on
    # the terminal). An idle tick stays inside the input wait below and
    # redraws nothing, so it costs ~0.
    stdscr.timeout(500)
    pending = view.get("pending")
    busy = False

    while True:
        # Rows still loading in the background: asked before the frame is
        # drawn, so a load that ends mid-frame is drawn by the next one. An
        # open filter was matching against rows that weren't there yet.
        if pending:
            was_busy, busy = busy, pending()
            if was_busy and not busy and sq is not None:
                refilter()

        # Pick up resizes even when the SIGWINCH surfaced as ERR instead of
        # KEY_RESIZE (tmux): poll the real size, like the main loop does —
        # otherwise getmaxyx() stays stale and nothing reflows until cells
        # happen to change. clear() forces a full repaint at the new size.
        try:
            ts = os.get_terminal_size()
            if (ts.lines, ts.columns) != stdscr.getmaxyx():
                curses.resizeterm(ts.lines, ts.columns)
                stdscr.clear()
                if sq is not None:
                    refilter()  # items() may rebuild for the new width (help)
        except (curses.error, OSError):
            pass

        stdscr.erase()
        h, w = stdscr.getmaxyx()

        # Same narrow-window bail as draw(): below this the pane widths go
        # nonsensical and addnstr would error out. Keys still reach on_key,
        # so the view's exit keys keep working while squeezed.
        narrow = h < 5 or w < MIN_W_ERROR
        if narrow:
            addnstr_w(stdscr, 0, 0, "window too narrow", max(1, w - 1))
        else:
            page_h = st["page_h"] = h - 2   # rows 1..h-2; footer bar at h-1
            n_rows = count_f()
            # Per-frame clamp: covers the initial cursor, on_key cursor
            # moves, shrinking lists, and terminal resizes in one place.
            clamp_list(st, n_rows, page_h)
            st["sel"] = orig(st["cur"]) if n_rows else 0
            list_w = min(38, w // 3) if view.get("draw_preview") else w - 1

            try:
                stdscr.hline(0, 0, ord(" ") | curses.A_UNDERLINE, w)
            except curses.error:
                pass
            head = view["header"](w)
            q_col = None
            q_x = None
            if sq is not None:
                # Query field starts after 'header  /'; columns by display
                # width so wide glyphs in the header (note titles) don't
                # skew the cursor or the accent overdraw.
                q_x = disp_width(head) + 3
                q_col = min(q_x + sq.pos, w - 2)
                head += f"  /{sq.text}  ({n_rows})"
            addnstr_w(stdscr, 0, 0, head, w - 1,
                      curses.A_BOLD | curses.A_UNDERLINE)
            if sq is not None and q_x < w - 1:
                # The query itself in the accent color, like the main
                # filter bar's value.
                addnstr_w(stdscr, 0, q_x, sq.text, w - 1 - q_x,
                          curses.color_pair(1)
                          | curses.A_BOLD | curses.A_UNDERLINE)

            ql = sq.text.lower() if sq is not None else ""
            for i in range(st["off"], min(n_rows, st["off"] + page_h)):
                if search is not None:
                    view["draw_row"](stdscr, i - st["off"] + 1, orig(i),
                                     i == st["cur"], list_w, ql)
                else:
                    view["draw_row"](stdscr, i - st["off"] + 1, orig(i),
                                     i == st["cur"], list_w)

            if view.get("draw_preview") and (idx is None or idx):
                for y in range(1, h - 1):
                    stdscr.addch(y, list_w, curses.ACS_VLINE)
                if preview_lines:
                    view["draw_preview"](stdscr, list_w + 1, w - list_w - 2,
                                         page_h, st["sel"], st["p_off"])
                else:
                    view["draw_preview"](stdscr, list_w + 1, w - list_w - 2,
                                         page_h, st["sel"])

            try:
                stdscr.hline(h - 1, 0, ord(" ") | footer_attr(), w)
            except curses.error:
                pass
            foot = ("type to filter  ⏎ select  ESC clear search"
                    if sq is not None else view["footer"]())
            addnstr_w(stdscr, h - 1, 0, foot, w - 1, footer_attr())

            if q_col is not None:
                show_input_cursor(stdscr, q_col)
            else:
                hide_input_cursor(stdscr)

        stdscr.refresh()

        # Wait for input here across idle ticks — a `continue` would rebuild
        # the whole frame, so the 2 Hz tick must not take that path. Only a
        # real key, a resize (KEY_RESIZE, or a size change after an ERR —
        # tmux surfaces SIGWINCH that way), or the dead-pty guard leaves
        # this wait.
        while True:
            if busy:
                stdscr.timeout(50)      # look again soon for the loaded rows
            t_wait = time.monotonic()
            k = stdscr.getch()
            if busy:
                stdscr.timeout(500)
            if k != -1:
                eof_spins = 0
                break
            if busy and not pending():
                break                   # loaded: redraw with the rows
            # A *dead* terminal (closed pty, dropped SSH) yields ERR
            # instantly, ignoring the timeout — which would busy-spin at
            # 100% CPU. A run of instant ERRs means the input is gone:
            # unwind; the main loop's matching guard then exits the app.
            if time.monotonic() - t_wait < 0.01:
                eof_spins += 1
                if eof_spins > 50:
                    return None
                continue
            eof_spins = 0
            try:
                ts = os.get_terminal_size()
                if (ts.lines, ts.columns) != stdscr.getmaxyx():
                    break          # resize surfaced as ERR: redraw
            except (curses.error, OSError):
                pass
        if k in (-1, curses.KEY_RESIZE):
            if k == curses.KEY_RESIZE and sq is not None:
                refilter()  # row list may rebuild at the new width (help)
            continue               # redraw at the new size

        # Scaffold "/" search: open on "/", then the EditBuffer sees every key
        # before nav/on_key — j/k are letters to type while filtering. Keys
        # the buffer doesn't own (Up/Down, PgUp/PgDn) fall through to nav so
        # the list (and any preview) stays driveable mid-search.
        if not narrow and search is not None:
            if sq is None:
                if k == ord("/"):
                    sq = EditBuffer()
                    refilter()
                    st["cur"] = st["off"] = 0
                    continue
            else:
                prev_sel = st["sel"]

                def moved_to_top():
                    # A filter change lands the cursor on a (possibly) new
                    # item; state-based previews (history's diff) reload via
                    # on_move, exactly as a nav move would.
                    st["cur"] = st["off"] = st["p_off"] = 0
                    st["sel"] = orig(0) if count_f() else 0
                    if st["sel"] != prev_sel and count_f() and view.get("on_move"):
                        view["on_move"](st)

                r = sq.handle_key(k, stdscr.getch, peek)
                if r == "cancel":       # bare ESC — clear filter, keep view
                    sq = None
                    idx = None
                    moved_to_top()
                    continue
                if r == "changed":
                    refilter()
                    moved_to_top()
                    continue
                if r == "moved":
                    continue
                if r == "submit":       # Enter — view's select, filtered-aware
                    if count_f():
                        st["sel"] = orig(st["cur"])
                        res = on_key(10, st)
                        if res is not None:
                            return res[0]
                    continue
                # r is None: not an editing key — fall through to nav below.

        # Scaffold preview scrolling: PgDn/PgUp page the preview pane (step
        # from the preview_scroll config), clamped to its content. Works
        # mid-search too — these keys fall through the EditBuffer above.
        if not narrow and preview_lines:
            d, mod = _page_key_info(k)
            if d:
                total = preview_lines(st["sel"]) if count_f() else 0
                step = _preview_scroll_step(mod, st["page_h"])
                if d > 0:
                    st["p_off"] = min(st["p_off"] + step,
                                      max(0, total - st["page_h"]))
                else:
                    st["p_off"] = max(0, st["p_off"] - step)
                continue

        # While the "/" filter is open, j/k/G/g/h/m/l are letters (the
        # EditBuffer consumed them above if printable); only non-typable nav
        # keys move.
        cap = sq is not None
        nav_ok = (NAV_KEYS - {ord("j"), ord("k"), ord("G")} - SCREEN_KEYS
                  if cap else NAV_KEYS)
        if not narrow and (k in nav_ok or (k == ord("g") and not cap)):
            prev = st["cur"]
            if k == ord("g"):
                k2 = stdscr.getch()
                if k2 == ord("g"):
                    st["cur"] = 0
                elif k2 != -1:
                    curses.ungetch(k2)  # not a chord: let it dispatch normally
            else:
                d = nav_delta(k, st["page_h"])
                if d == NAV_BOTTOM:
                    st["cur"] = count_f() - 1
                elif d == NAV_SCREEN:
                    st["cur"] = screen_target(k, st["off"], st["page_h"],
                                              count_f())
                else:
                    st["cur"] += d
            clamp_list(st, count_f(), st["page_h"])
            st["sel"] = orig(st["cur"]) if count_f() else 0
            if st["cur"] != prev:
                st["p_off"] = 0
                if view.get("on_move"):
                    view["on_move"](st)
        else:
            # While searching, only keys the EditBuffer declined get here —
            # function keys like PgUp/PgDn (hist diff scroll) work mid-filter.
            r = on_key(k, st)
            if r is not None:
                return r[0]


def hist_view(stdscr, n):
    # The log follows the note through every rename, which on a long history
    # takes most of a second. It runs in a thread so the screen comes up at
    # once and q works meanwhile; a quick one is waited for, so that a short
    # history opens complete and a note without one opens nothing.
    commits = []
    vs = {"diff": [], "loading": True}
    found = []

    def fetch():
        try:
            log = get_note_commits(n["path"])
            diff = (get_diff_lines(n["path"], log[0]["hash"], log[0]["path"])
                    if log else [])
            found.append((log, diff))
        except Exception:
            pass          # no result: the view says there is no history

    worker = threading.Thread(target=fetch, daemon=True)

    def pending():
        # Runs on the UI thread, which is the only one to touch commits/vs.
        if vs["loading"] and not worker.is_alive():
            vs["loading"] = False
            if found:
                commits.extend(found[0][0])
                vs["diff"] = found[0][1]
                prev.invalidate()
        return vs["loading"]

    def load_diff(cur):
        vs["diff"] = get_diff_lines(n["path"], commits[cur]["hash"],
                                    commits[cur]["path"])
        # The rows are keyed by the selected commit, but the diff behind a
        # given index can also change under a "/" refilter — drop them.
        prev.invalidate()

    prev = PreviewRows(lambda _sel: vs["diff"])

    def diff_attr(line):
        if line.startswith("+") and not line.startswith("+++"):
            return curses.color_pair(3)
        if line.startswith("-") and not line.startswith("---"):
            return curses.color_pair(2)
        if line.startswith("@@"):
            return curses.color_pair(4)
        return curses.A_NORMAL

    worker.start()
    worker.join(0.15)
    if not pending() and not commits:
        return

    def draw_row(scr, y, i, selected, list_w, q=""):
        c = commits[i]
        base = curses.A_REVERSE if selected else 0
        date_str = datetime.fromtimestamp(c["ts"]).strftime("%m-%d %H:%M")
        # Commit date through the same recency gradient as the notes list:
        # fresh edits warm, old ones fading to grey.
        addnstr_w(scr, y, 0, date_str, list_w - 1,
                  date_attr(c["ts"], datetime.now().timestamp()) | base)
        dw = disp_width(date_str) + 1
        if dw < list_w - 1:
            draw_line_highlighted(
                scr, y, dw, c["msg"], list_w - 1 - dw,
                curses.color_pair(1) | curses.A_BOLD | base,
                Hi([q] if q else [], match_attr() | base))

    def draw_preview(scr, x0, pw, ph, cur, off):
        diff = vs["diff"]
        if not diff:
            addnstr_w(scr, 1, x0,
                      "loading history…" if vs["loading"]
                      else "(no changes vs current)" if commits
                      else "(no history)", pw, curses.A_DIM)
            return
        for i, (line, src, _) in enumerate(prev.rows(cur, pw)[off:off + ph]):
            addnstr_w(scr, i + 1, x0, line, pw, diff_attr(diff[src]))

    def on_key(k, st):
        if k in [ord("q"), 27]:
            return (None,)
        if k in (10, 13) and commits:
            open_vimdiff_at(n["path"], commits[st["sel"]]["hash"],
                            commits[st["sel"]]["path"])
            stdscr.refresh()
        return None

    def match(c, ql):
        date_str = datetime.fromtimestamp(c["ts"]).strftime("%m-%d %H:%M")
        return ql in c["msg"].lower() or ql in date_str

    modal_list(stdscr, {
        "count": lambda: len(commits),
        "pending": pending,
        "search": {"items": lambda: commits, "match": match},
        # Rows, not source lines: with wrap on, a long diff line is several
        # rows and PgDn must page past all of them.
        "preview_lines": prev.count,
        "header": lambda w: f"history: {title(n)}",
        "footer": lambda: ("j/k select  / search  PgDn/PgUp scroll diff  "
                           "Shift=half  Ctrl/Alt=line  ⏎ vimdiff  q back"),
        "draw_row": draw_row,
        "draw_preview": draw_preview,
        "on_key": on_key,
        "on_move": lambda st: load_diff(st["sel"]),   # one git show per move
    })


def tags_view(stdscr, notes, focus=None, ui=None):
    """Full-screen browser of every tag (T): count, name, and how recently a
    note carrying it was touched. s cycles the sort (recent → count → name);
    recent is the default, and `ui` (a dict) persists the chosen mode across
    visits. `focus` preselects a tag (used when ESC from a tag filter jumps
    back here). Enter returns the chosen tag name (the caller filters the
    notes list on it); ESC returns None (back); q returns MODAL_QUIT."""
    hidden = hidden_tags()
    stats = {t: v for t, v in tag_stats(notes).items() if t not in hidden}
    if not stats:
        return None
    vs = {"mode_i": (ui or {}).get("mode_i", 0)}
    vs["items"] = sort_tag_stats(stats, TAG_SORTS[vs["mode_i"]])
    count_w = max((len(str(c)) for c, _ in stats.values()), default=1)
    cur0 = 0
    if focus is not None:
        for i, it in enumerate(vs["items"]):
            if it[0] == focus:
                cur0 = i
                break

    def draw_row(scr, y, i, selected, list_w, q=""):
        tag, count, last = vs["items"][i]
        base = curses.A_REVERSE if selected else 0
        draw_line_highlighted(
            scr, y, 0, f"{count:>{count_w}}  #{tag}  ({ago(last)})",
            list_w - 1, curses.color_pair(3) | base,
            Hi([q] if q else [], match_attr() | base))

    def tagged_for(sel):
        # Filtering every note by the selected tag is too costly to redo on
        # each j/k; it only changes when the selection does.
        sel_tag = vs["items"][sel][0]
        return frame_cache(
            vs.setdefault("_prev", {}), sel_tag,
            lambda: sort_notes(filter_by_tags(notes, [sel_tag]), "modified", True))

    prev = PreviewRows(lambda sel: [title(m) for m in tagged_for(sel)])

    def draw_preview(scr, x0, pw, ph, cur, off):
        # A miniature notes list: same title color and date recency gradient
        # as the main list, so the pane reads as "these notes".
        now_ts = datetime.now().timestamp()
        tagged = tagged_for(cur)
        for i, (t, src, last) in enumerate(prev.rows(cur, pw)[off:off + ph]):
            addnstr_w(scr, i + 1, x0, t, pw, curses.color_pair(1))
            # The date trails the title's *final* row, so a wrapped title
            # keeps its date instead of colliding with its continuation.
            tw = disp_width(t) + 2
            if last and tw < pw:
                ts = tagged[src].get("modificationDate")
                addnstr_w(scr, i + 1, x0 + tw, f"({ago(ts)})", pw - tw,
                          date_attr(ts, now_ts))

    def on_key(k, st):
        if k == 27:
            return (None,)
        if k == ord("q"):
            return (MODAL_QUIT,)
        if k == ord("s"):
            sel = vs["items"][st["sel"]][0] if vs["items"] else None
            vs["mode_i"] = (vs["mode_i"] + 1) % len(TAG_SORTS)
            if ui is not None:
                ui["mode_i"] = vs["mode_i"]
            vs["items"] = sort_tag_stats(stats, TAG_SORTS[vs["mode_i"]])
            prev.invalidate()   # the rows are keyed by index; the order moved
            # Keep the selection on the same tag across the re-sort; the
            # scaffold's per-frame clamp re-centers the scroll window.
            for i, it in enumerate(vs["items"]):
                if it[0] == sel:
                    st["cur"] = i
                    break
        elif k in (10, 13):
            if vs["items"]:
                return (vs["items"][st["sel"]][0],)
        return None

    return modal_list(stdscr, {
        "cur": cur0,
        "count": lambda: len(vs["items"]),
        "search": {"items": lambda: vs["items"],
                   "match": lambda it, ql: ql in it[0].lower()},
        "preview_lines": prev.count,
        "header": lambda w: (f"tags ({len(vs['items'])})  "
                             f"sort:{TAG_SORTS[vs['mode_i']]}"),
        "footer": lambda: ("j/k select  / search  s sort  "
                           "⏎ filter notes by tag  ESC back  q quit"),
        "draw_row": draw_row,
        "draw_preview": draw_preview,
        "on_key": on_key,
    })


def backlinks_view(stdscr, notes, note):
    """Notes linking to `note` (b): [[wikilinks]] and [text](target) links,
    the ones Vim's gf follows. The preview shows the referencing lines with
    the source title highlighted. Enter returns the chosen note's path (the
    caller jumps there); ESC returns None (back); q returns MODAL_QUIT."""
    links = find_backlinks(notes, note)
    fname = os.path.basename(note["path"])
    hi_token = title(note).lower()
    prev_cache = {}   # memoizes the preview scan across redraws (see frame_cache)

    def draw_row(scr, y, i, selected, list_w, q=""):
        m = links[i]
        attr = curses.color_pair(1)
        base = curses.A_REVERSE if selected else 0
        t = title(m)
        draw_line_highlighted(scr, y, 0, t, list_w - 1, attr | base,
                              Hi([q] if q else [], match_attr() | base))
        tw = disp_width(t) + 2
        if tw < list_w - 1:
            ts = m.get("modificationDate")
            addnstr_w(scr, y, tw, f"({ago(ts)})", list_w - 1 - tw,
                      date_attr(ts, datetime.now().timestamp()) | base)

    def hits_for(sel):
        # Scanning the source note for referencing lines only changes with the
        # selection, so cache it rather than re-scan on every scroll step.
        return frame_cache(prev_cache, sel,
                           lambda: linking_lines(content(links[sel]), fname))

    # Hits are stripped before wrapping: a referencing line is usually indented
    # body text, and keeping that indent would waste pane width on every row.
    prev = PreviewRows(lambda sel: [ln.strip() for ln in hits_for(sel)])

    def draw_preview(scr, x0, pw, ph, cur, off):
        if not links:
            addnstr_w(scr, 1, x0, "(no notes link to this one)", pw, curses.A_DIM)
            return
        for i, (line, _, _) in enumerate(prev.rows(cur, pw)[off:off + ph]):
            draw_line_highlighted(
                scr, i + 1, x0, line, pw, curses.color_pair(4),
                Hi([hi_token] if hi_token else [], match_attr()))

    def on_key(k, st):
        if k == 27:
            return (None,)
        if k == ord("q"):
            return (MODAL_QUIT,)
        if k in (10, 13) and links:
            return (links[st["sel"]]["path"],)
        return None

    return modal_list(stdscr, {
        "count": lambda: len(links),
        "search": {"items": lambda: links,
                   "match": lambda m, ql: ql in title(m).lower()},
        "preview_lines": lambda sel: prev.count(sel) if links else 0,
        "header": lambda w: f"backlinks: {title(note)} ({len(links)})",
        "footer": lambda: "j/k select  / search  ⏎ go to note  ESC back  q quit",
        "draw_row": draw_row,
        "draw_preview": draw_preview,
        "on_key": on_key,
    })


def help_rows(width):
    """KEYMAP flattened for the ? overlay: (kind, key, text) rows — section
    headers, key entries (wrapped to `width`, continuation lines carry an
    empty key), and blank separators between sections."""
    key_w = _help_key_w()
    desc_w = max(20, width - 2 - key_w - 1)
    rows = []
    for section, entries in KEYMAP:
        if rows:
            rows.append(("blank", "", ""))
        rows.append(("section", "", section))
        for action, key, desc in entries:
            label = action_label(action, key) if action else key
            for j, part in enumerate(wrap_help(desc, desc_w)):
                rows.append(("entry", label if j == 0 else "", part))
    rows.append(("blank", "", ""))
    for part in wrap_help("Key remapping and other configuration "
                          f"settings at {_config_file()}", max(20, width - 1)):
        rows.append(("section", "", part))
    return rows


def _help_key_w():
    """Width of the key column in the help screens, using effective bindings."""
    return max(disp_width(action_label(a, k) if a else k)
               for _, entries in KEYMAP for a, k, _ in entries) + 3


def help_view(stdscr):
    """In-app key reference (?): KEYMAP in a scrollable full-width overlay,
    keys colored apart from their meanings, descriptions wrapped to the live
    terminal width. Nav keys scroll, "/" searches the entries (key labels and
    descriptions; section headers drop out while filtering), ? toggles the
    overlay closed (ESC too), q quits. A trailer line points at the config
    file for remapping."""
    key_w = _help_key_w()
    vs = {"w": None, "rows": []}

    def rows_now():
        # Rebuilt whenever the width changes (count() runs every frame, so a
        # KEY_RESIZE rewraps before the next draw).
        w = stdscr.getmaxyx()[1]
        if w != vs["w"]:
            vs["w"] = w
            vs["rows"] = help_rows(w)
        return vs["rows"]

    def draw_row(scr, y, i, selected, list_w, q=""):
        rows = rows_now()
        if i >= len(rows):
            return
        kind, key, text = rows[i]
        if kind == "blank":
            return
        base = curses.A_REVERSE if selected else 0
        hi = Hi([q] if q else [], match_attr() | base)
        if kind == "section":
            addnstr_w(scr, y, 0, text, list_w - 1, curses.A_BOLD | base)
        else:
            # Pad the key field by display width so wide keys (←/→, ↑/↓, ⌫)
            # don't shove the description column out of alignment.
            key_field = key + " " * max(0, key_w - disp_width(key))
            draw_line_highlighted(scr, y, 2, key_field, max(1, list_w - 3),
                                  curses.color_pair(3) | base, hi)
            draw_line_highlighted(scr, y, 2 + key_w, text,
                                  max(1, list_w - 3 - key_w), base, hi)

    return modal_list(stdscr, {
        "count": lambda: len(rows_now()),
        "search": {"items": rows_now,
                   # Only key entries are searchable; section headers and
                   # blank separators drop out of a filtered list.
                   "match": lambda r, ql: r[0] == "entry" and (
                       ql in r[1].lower() or ql in r[2].lower())},
        "header": lambda w: "notoj keys",
        "footer": lambda: "j/k scroll  / search  ?/ESC close  q quit",
        "draw_row": draw_row,
        # q quits the app (like everywhere); the key that opened the overlay
        # ("?") toggles it closed, as does ESC. Enter is a no-op — it means
        # "select" in every other view, and there's nothing to select here.
        "on_key": lambda k, st: ((MODAL_QUIT,) if k == ord("q")
                                 else (None,) if k in (27, ord("?")) else None),
    })


# ----------------------------
# Recipe mode (R): a port of ch-UI's recipe mode (NotojFormat.recipeBlocks /
# ingredientBlocks / paginate and RecipeText, ~/src/Re-TUI …/notoj/). Keep
# the two in step: a change to how one reads a recipe goes into the other.
#
# Kotlin's \p{L} has no stdlib re spelling, so: a letter is [^\W\d_], a
# letter-or-digit [^\W_], anything else [\W_]. Ranges are (start, end) with
# end exclusive, where Kotlin's IntRange is inclusive.
# ----------------------------

RECIPE_LABEL_MAX = 40
_RL = r"[^\W\d_]"                       # a letter
_R_INGREDIENTS_RE = re.compile(
    r"\W*(?:ingredi" + _RL + r"*|(?:ال)?مقادير|(?:ال)?مكونات)", re.I)
_R_METHOD_RE = re.compile(
    r"\W*(?:cooking )?(?:instructions?|directions?|method|steps|preparation|procedure)", re.I)
_R_QUANTITY_RE = re.compile(
    r"^[\W_]*(?:[\d¼½¾⅓⅔⅛⅜⅝⅞]|(?:a few|few|a pinch|pinch|splash|tsp|tbsp|teaspoons?|tablespoons?|cups?)\b)", re.I)
_R_DATE_RE = re.compile(r"^\D*(?:19|20)\d\d-\d\d")
_R_STEP_NUMBER_RE = re.compile(r"^\d+[.)]\s")
_R_DURATION_LINE_RE = re.compile(
    r"^[\W_]*\d[\d\s–-]*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", re.I)
_R_SENTENCE_END_RE = re.compile(r"(?<=[^\d\s][.!?؟])\s+")


def recipe_line(raw):
    """One line of a recipe page: markdown markers removed, list bullets
    turned into •, task boxes into ☐/☑."""
    s = raw.strip()
    s = re.sub(r"^#{1,6}\s+", "", s)
    s = re.sub(r"^>\s?", "", s)
    s = re.sub(r"^[-*+]\s+\[ \]\s+", "☐ ", s)
    s = re.sub(r"^[-*+]\s+\[[xX]\]\s+", "☑ ", s)
    s = re.sub(r"^[-*+∙·]\s+", "• ", s)
    s = s.replace("\t", " ")
    s = WIKILINK_RE.sub(lambda m: m.group(1).rsplit("|", 1)[-1], s)
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"__(.+?)__", r"\1", s)
    s = re.sub(r"~~(.+?)~~", r"\1", s)
    s = re.sub(r"(?<![A-Za-z0-9_*])\*(?=\S)(.+?)(?<=\S)\*(?![A-Za-z0-9_*])", r"\1", s)
    return s.replace("`", "")


def _recipe_is_heading(raw, line):
    if re.match(r"#{1,6}\s", raw):
        return True
    if len(line) > RECIPE_LABEL_MAX or not line[0].isalpha():
        return False
    if sum(c.isupper() for c in line) >= 4 and not any(c.islower() for c in line):
        return True
    label = line.rstrip(" :")
    return bool(_R_INGREDIENTS_RE.fullmatch(label) or _R_METHOD_RE.fullmatch(label))


def _recipe_split_at_headings(lines):
    """A new block at each section heading inside a paragraph; blank lines go."""
    blocks = []
    for raw in lines:
        line = recipe_line(raw)
        if not line:
            continue
        if not blocks or _recipe_is_heading(raw.strip(), line):
            blocks.append([line])
        else:
            blocks[-1].append(line)
    return ["\n".join(b) for b in blocks]


def recipe_is_quantity(line):
    return bool(_R_QUANTITY_RE.search(line) and not _R_DATE_RE.search(line)
                and not _R_STEP_NUMBER_RE.search(line)
                and not _R_DURATION_LINE_RE.search(line))


def _recipe_mostly_quantities(block):
    lines = block.split("\n")
    q = sum(1 for l in lines if recipe_is_quantity(l))
    return len(lines) > 1 and (q * 2 >= len(lines) or q >= 4)


def recipe_blocks(body, title=""):
    """Recipe mode's blocks: one per paragraph or section, markdown markers
    removed. A repeat of the title is dropped, and a short one-line block
    ("Instructions") joins the next one. Quantities written one per
    paragraph stay together, apart from the step that follows them."""
    blocks = [b for block in re.split(r"\n[ \t]*\n", body.replace("\r\n", "\n"))
              for b in _recipe_split_at_headings(block.split("\n"))]
    if len(blocks) > 1 and blocks[0].lower() == recipe_line(title).lower():
        blocks.pop(0)
    pages = []
    pending = ""
    for i, block in enumerate(blocks):
        if (pending and "\n" in pending
                and recipe_is_quantity(pending.rsplit("\n", 1)[-1])
                and not recipe_is_quantity(block)):
            pages.append(pending)
            pending = ""
        joined = block if not pending else pending + "\n" + block
        is_label = "\n" not in block and len(block) <= RECIPE_LABEL_MAX
        if is_label and i < len(blocks) - 1:
            pending = joined
        else:
            pages.append(joined)
            pending = ""
    return pages


def _first_line(block):
    return block.split("\n", 1)[0].rstrip(" :")


def ingredient_blocks(blocks):
    """(first, last) of the blocks that list ingredients: from an
    "Ingredients" heading, else the first block of quantities, else the first
    plain list of short lines. None when the note has no such list."""
    def short_list(block):
        lines = block.split("\n")
        return len(lines) > 2 and all(
            len(l) <= RECIPE_LABEL_MAX and not l.endswith(".")
            and not _R_STEP_NUMBER_RE.search(l) for l in lines)
    start = next((i for i, b in enumerate(blocks)
                  if _R_INGREDIENTS_RE.fullmatch(_first_line(b))), -1)
    if start < 0:
        start = next((i for i, b in enumerate(blocks) if _recipe_mostly_quantities(b)), -1)
    if start < 0:
        start = next((i for i, b in enumerate(blocks)
                      if short_list(b) and not _R_METHOD_RE.fullmatch(_first_line(b))), -1)
    if start < 0:
        return None
    end = start
    while (end < len(blocks) - 1 and not _R_METHOD_RE.fullmatch(_first_line(blocks[end + 1]))
           and _recipe_mostly_quantities(blocks[end + 1])):
        end += 1
    return (start, end)


def list_blocks(blocks):
    """Every block that lists ingredients, a second recipe's further down too."""
    first = ingredient_blocks(blocks)
    if first is None:
        return []
    a, z = first
    return [i for i in range(len(blocks))
            if a <= i <= z or (i > z and (_recipe_mostly_quantities(blocks[i])
                                          or _R_INGREDIENTS_RE.fullmatch(_first_line(blocks[i]))))]


def _split_sentences(line):
    """Splits where a sentence ends and the next starts with a capital, an
    uncased letter (Arabic) or "(" — Kotlin's (?=[\\p{Lu}\\p{Lo}(])."""
    parts, start = [], 0
    for m in _R_SENTENCE_END_RE.finditer(line):
        nxt = line[m.end():m.end() + 1]
        if nxt and (nxt == "(" or nxt.isupper()
                    or (nxt.isalpha() and not nxt.islower() and not nxt.isupper())):
            parts.append(line[start:m.start()])
            start = m.end()
    parts.append(line[start:])
    return parts


def paginate(block, fits):
    """Breaks a block that `fits` rejects into pages at its line breaks; a
    single line still too long breaks between sentences."""
    if fits(block):
        return [block]
    pieces = []
    for line in block.split("\n"):
        parts = [line] if fits(line) else _split_sentences(line)
        pieces += [("\n" if i == 0 else " ", p) for i, p in enumerate(parts)]

    def join(page):
        return "".join(p[1] if i == 0 else p[0] + p[1] for i, p in enumerate(page))
    pages = []
    for piece in pieces:
        page = pages[-1] if pages else None
        # a label is never left on a page of its own
        label_only = (page is not None and len(pages) == 1 and len(page) == 1
                      and len(page[0][1]) <= RECIPE_LABEL_MAX)
        if page is not None and (label_only or fits(join(page + [piece]))):
            page.append(piece)
        else:
            pages.append([piece])
    # even out the last two pages, so a list doesn't end on one line
    if len(pages) > 1:
        last, prev = pages[-1], pages[-2]
        while len(prev) > len(last) + 1 and fits(join([prev[-1]] + last)):
            last.insert(0, prev.pop())
    return [join(p) for p in pages]


def has_recipe_tag(note_tags, setting):
    """recipe_tags: comma- or space-separated, '#' optional. Empty means
    every note is a recipe."""
    wanted = {t.strip().lstrip("#").lower() for t in re.split(r"[,\s]+", setting or "")}
    wanted.discard("")
    if not wanted:
        return True
    return any(t.lstrip("#").lower() in wanted for t in note_tags or [])


class RecipeIngredient:
    """One line of the ingredient list. `words` are the stems a step can
    mention it by, `group` the heading it sits under."""
    __slots__ = ("line", "block", "words", "has_amount", "group")

    def __init__(self, line, block, words, has_amount, group=None):
        self.line, self.block, self.words = line, block, words
        self.has_amount, self.group = has_amount, group


class RecipeGroup:
    """A heading in the list ("SPICE LOAD") a step can use for everything under it."""
    __slots__ = ("words",)

    def __init__(self, words):
        self.words = words


class RecipeMention:
    """A stretch of a step naming one ingredient, or all of a group."""
    __slots__ = ("start", "end", "uses", "group")

    def __init__(self, start, end, uses, group=None):
        self.start, self.end, self.uses, self.group = start, end, uses, group


_R_WORD_RE = re.compile(r"[^\W\d_](?:[^\W\d_]|['’\u0300-\u036f\u064b-\u065f\u0670])*")
_R_FRACTIONS = "¼½¾⅓⅔⅛⅜⅝⅞"
_R_NUMBER = (r"(?:\d+\s+\d+[/⁄]\d+|\d+[/⁄]\d+|\d+\s?[" + _R_FRACTIONS + r"]|["
             + _R_FRACTIONS + r"]|\d*\.\d+|\d+)")
_R_RANGE_SEP = r"\s*(?:-|–|to(?=\s))\s*"
_R_MEASURES = (r"cups?|tablespoons?|tbsps?|tbs|teaspoons?|tsps?|pounds?|lbs?|ounces?|oz|quarts?|pints?|gallons?|"
               r"grams?|g|kilograms?|kilos?|kg|millilit(?:er|re)s?|ml|lit(?:er|re)s?|l|dash(?:es)?")
_R_COUNTERS = (r"cloves?|cans?|jars?|cubes?|sticks?|bunch(?:es)?|sprigs?|packets?|pouches?|heads?|"
               r"slices?|pieces?|handfuls?")

# Describe an ingredient without naming it.
_R_DESCRIPTIONS = set((
    "a an the ea each of or and to with in into for from as such few some more plus other about optional taste garnish "
    "small medium large big extra heaping loosely packed generously generous good quality one normal regular tiny fresh freshly dry dried active "
    "instant quick ground coarse coarsely fine finely thin thinly thick roughly chopped diced sliced minced pressed crushed grated "
    "peeled drained rinsed soaked halved quartered squeezed juiced cooked canned frozen melted softened thawed toasted roasted warm "
    "lukewarm cold hot boiling kosher virgin unsalted salted low sodium neutral whole plain all purpose all-purpose unbleached granulated superfine "
    "white red green yellow black brown purple orange dark light sweet smoked spiced organic unsweetened natural style your my i choice "
    "only juice off on heat also here too well stir cover shredded minute hour second day week night overnight degree inch suggested "
    "ingredients ingredient combination divided ignored used use using until").split())

# Part of a name ("tomato paste"), but too vague to name the ingredient alone.
_R_VAGUE = set((
    "powder paste spice sauce seasoning extract leaf leave dough mixture load blend wheat meat mix cube clove stick stalk "
    "bulb piece ounce gram can jar packet head handful pinch splash drop few percent flake wedge strip peel zest "
    "flavoring color coloring topping quality purpose bottom top side half rest time").split())

_R_AMOUNT_RE = re.compile(r"^[\W_]*(?:optional\s*[—-]\s*)?" + _R_NUMBER
                          + r"(?:" + _R_RANGE_SEP + _R_NUMBER + r")?x?", re.I)
_R_UNIT_RE = re.compile(r"\b(?:" + _R_MEASURES + "|" + _R_COUNTERS + r")\b\.?", re.I)
_R_LABEL_RE = re.compile(
    r"\W*(?:ingredi" + _RL + r"*|marinade|toppings?|optional|for the .*|from .*|.*:)", re.I)


def recipe_is_label(line):
    """A heading or source line inside the list ("SPICE LOAD", "from Mom's
    cookbook"), not an ingredient."""
    if "://" in line or _R_LABEL_RE.fullmatch(line.strip()):
        return True
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)


# Different words that always mean the same thing in a recipe.
_R_SAME = {}
for _same in ("can canned tin tinned", "jar jarred", "dry dried", "fresh freshly", "chop chopped",
              "slice sliced", "dice diced", "mince minced", "grate grated", "crush crushed",
              "roast roasted", "toast toasted", "smoke smoked", "freeze frozen", "corn sweetcorn",
              "chili chilli chile chilly", "yogurt yoghurt", "chickpea garbanzo", "eggplant aubergine",
              "zucchini courgette", "shrimp prawn", "arugula rocket", "cornstarch cornflour",
              "molasses treacle"):
    _ws = _same.split()
    for _w in _ws:
        _R_SAME[_w] = _ws[0]
# Ways of preparing stay apart in stem(), because _R_DESCRIPTIONS lists them as written.
_R_KEEP = {k for k in _R_SAME
           if k.endswith("ed") or k in ("can", "tin", "jar", "dry", "fresh", "freshly", "frozen", "slice")}


def _recipe_base_stem(word):
    w = word.lower().replace("’", "'")
    if w.endswith("'s"):
        w = w[:-2]
    w = w.strip("'")
    if w == "leaves":
        return "leaf"
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and (w.endswith("oes") or w.endswith("ches") or w.endswith("shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and not w.endswith("us"):
        return w[:-1]
    return w


def recipe_stem(word):
    s = _recipe_base_stem(word)
    return s if s in _R_KEEP else _R_SAME.get(s, s)


def _recipe_kind(word):
    """"cans", "canned" and "tinned" are all "can"."""
    s = _recipe_base_stem(word)
    return _R_SAME.get(s, s)


_R_STEMMED_DESCRIPTIONS = {recipe_stem(w) for w in _R_DESCRIPTIONS}


def _rwords(text):
    return [m.group() for m in _R_WORD_RE.finditer(text)]


def _recipe_group_of(label):
    """"For the dal" names what is being made and "from …" a source: not groups."""
    if re.fullmatch(r"\W*(?:for|from|to)\s.*|.*://.*", label, re.I):
        return None
    words = [recipe_stem(w) for w in _rwords(re.sub(r"\([^)]*\)", "", label))]
    words = [w for w in words if w not in ("the", "a", "load", "all")]
    # the dough is what the list turns into, and later steps keep naming it
    if not words or len(words) > 3 or words == ["ingredient"] or words == ["dough"]:
        return None
    return RecipeGroup(words)


_R_NAME_CUT_RE = re.compile(
    r"\s[—–-]\s|\b(?:dissolved|brewed|such as|plus|cut into|stirred|to serve)\b|[;:]", re.I)


def recipe_ingredients(blocks, listed):
    """The ingredients on each line of the listed blocks. "Salt, pepper,
    garlic" without amounts is three."""
    out = []
    for b in listed:
        lines = blocks[b].split("\n")
        # "Mom", "pizza": a title above a list whose other lines start with amounts
        titled = (len(lines) > 1 and not recipe_is_label(lines[0])
                  and _R_AMOUNT_RE.match(lines[0]) is None and lines[0][:1].isalpha()
                  and _R_AMOUNT_RE.match(lines[1]) is not None)
        group = None
        for line in lines[1 if titled else 0:]:
            if recipe_is_label(line):
                group = _recipe_group_of(line)
                continue
            amount = _R_AMOUNT_RE.match(line)
            # a sentence among the ingredients is an instruction
            if amount is None and line[:1].isalpha() and (line.endswith(".") or len(line.split(" ")) > 6):
                continue
            name = re.sub(r"\([^)]*\)?", " ", line[amount.end() if amount else 0:])
            name = next((p for p in _R_NAME_CUT_RE.split(name)
                         if any(c.isalpha() for c in p) and p.strip().lower() != "optional"), "")
            if amount:
                names = [next((part for part in name.split(",")
                               if any(recipe_stem(w) not in _R_STEMMED_DESCRIPTIONS
                                      for w in _rwords(_R_UNIT_RE.sub(" ", part)))), name)]
            else:
                names = [p for p in re.split(r"[,&+]|\band\b", name) if p.strip()]
            for part in names:
                words = {s for s in (recipe_stem(w) for w in _rwords(_R_UNIT_RE.sub(" ", part)))
                         if len(s) > 1 and s not in _R_STEMMED_DESCRIPTIONS}
                # "5 cloves" is the spice, not a unit
                if not words:
                    words = {s for s in (recipe_stem(w) for w in _rwords(part)) if s == "clove"}
                if not words or all(w in _R_VAGUE and w != "clove" for w in words):
                    continue
                out.append(RecipeIngredient(line, b, words, amount is not None, group))
    return out


_R_ALL_RE = re.compile(
    r"\b(?:all (?:of )?(?:the )?|the )ingredients\b|\beverything (?:above|in the list)\b", re.I)

# Read as part of the name in front of it: "canned tomatoes", "cold milk".
_R_ADJECTIVES = set((
    "small medium large fresh freshly dry dried ground coarse coarsely fine finely thinly roughly chopped diced sliced "
    "minced pressed crushed grated shredded peeled drained rinsed soaked halved squeezed cooked canned tinned jarred frozen melted softened thawed toasted roasted warm "
    "lukewarm cold hot boiling kosher extra virgin unsalted salted whole plain white red green yellow black brown purple orange dark light sweet "
    "smoked organic unsweetened granulated bashed").split())
_R_COUNTER_RE = re.compile(_R_COUNTERS, re.I)


def recipe_mentions(text, block, ingredients):
    """Where a step in `block` names an ingredient. Of several that fit, the
    closest name wins, then the nearest list above."""
    if not ingredients:
        return []
    words = list(_R_WORD_RE.finditer(text))
    known = {w for i in ingredients for w in i.words}
    groups = []
    for i in ingredients:
        if i.group is not None and all(g is not i.group for g in groups):
            groups.append(i.group)
    found = []
    above = [i for i in ingredients if i.block < block]
    if above:
        for m in _R_ALL_RE.finditer(text):
            found.append(RecipeMention(m.start(), m.end(), above, m.group().lower()))

    def adjacent(left):
        gap = text[words[left].end():words[left + 1].start()]
        return not gap.strip() or gap == "-"

    i = 0
    while i < len(words):
        best_group = None
        for g in groups:
            n = len(g.words)
            if i + n <= len(words) and all(
                    recipe_stem(words[i + k].group()) == g.words[k] and (k == 0 or adjacent(i + k - 1))
                    for k in range(n)):
                if best_group is None or n > len(best_group.words):
                    best_group = g
        if best_group is not None:
            end = i + len(best_group.words) - 1
            frm = i
            while frm > 0 and words[frm - 1].group().lower() in ("all", "the", "all-purpose") and adjacent(frm - 1):
                frm -= 1
            if words[frm].group().lower() == "the":
                frm += 1
            name = text[words[i].start():words[end].end()].lower()
            found.append(RecipeMention(words[frm].start(), words[end].end(),
                                       [x for x in ingredients if x.group is best_group], name))
            i = end + 1
            continue
        if recipe_stem(words[i].group()) not in known:
            i += 1
            continue
        best, best_end, best_score = None, i, -1.0
        for cand in ingredients:
            end = i
            matched = set()
            while (end < len(words) and recipe_stem(words[end].group()) in cand.words
                   and (end == i or not text[words[end - 1].end():words[end].start()].strip())):
                matched.add(recipe_stem(words[end].group()))
                end += 1
            if not matched or (all(w in _R_VAGUE for w in matched) and matched != cand.words):
                continue
            # "canned tomatoes" is the line with the can, "fresh tomatoes" the fresh ones
            described = False
            if i > 0:
                k = _recipe_kind(words[i - 1].group())
                described = len(k) > 2 and any(_recipe_kind(w) == k for w in _rwords(cand.line))
            # "cinnamon sticks" is not the ground cinnamon
            shape = None
            if end < len(words) and _R_COUNTER_RE.fullmatch(words[end].group()) and adjacent(end - 1):
                shape = words[end].group()
            shaped = shape is not None and any(recipe_stem(w) == recipe_stem(shape) for w in _rwords(cand.line))
            score = (len(matched) * 10 + (2 if described else 0) + (2 if shaped else 0)
                     + len(matched) / len(cand.words)
                     + (0.001 * cand.block if cand.block <= block else -0.5))
            if score > best_score:
                best, best_end, best_score = cand, end, score
        if best is None:
            i += 1
            continue
        first = i
        while (first > 0 and words[first - 1].group().lower() in _R_ADJECTIVES and adjacent(first - 1)
               and not any(m.start <= words[first - 1].start() < m.end for m in found)):
            first -= 1
        # "black-eyed peas" is one name
        frm = words[first].start()
        while frm > 1 and text[frm - 1] == "-" and text[frm - 2].isalpha():
            frm -= 2
            while frm > 0 and text[frm - 1].isalpha():
                frm -= 1
        found.append(RecipeMention(frm, words[best_end - 1].end(), [best]))
        i = best_end
    return sorted(found, key=lambda m: m.start)


def _recipe_amount(ing):
    line = re.sub(r"^[\W_]*(?:optional\s*[—-]\s*)?", "", ing.line, flags=re.I)
    line = re.sub(r"\s*\([^)]*\)", "", line)
    line = re.split(r"\s[—–]\s|;| (?:dissolved|cut into|stirred|divided|to taste)\b", line)[0]
    # "1 large red, green or yellow bell pepper" runs on until it has named the thing
    parts = line.split(",")
    named = next((k for k, part in enumerate(parts)
                  if any(recipe_stem(w) in ing.words for w in _rwords(part))), -1)
    return ",".join(parts[:max(named, 0) + 1]).strip()


def recipe_amounts(text, mentions):
    """[(label, lines)]: how much of each ingredient a step uses, unless the
    step says so itself. A group is one entry: ("spices (7)", seven lines)."""
    groups, seen = [], set()
    for m in mentions:
        if m.group is not None and m.group not in seen:
            seen.add(m.group)
            groups.append(m)
    by_ing = []   # [(ingredient, [mentions])] in first-seen order, by identity
    for m in mentions:
        if m.group is None and m.uses[0].has_amount:
            for entry in by_ing:
                if entry[0] is m.uses[0]:
                    entry[1].append(m)
                    break
            else:
                by_ing.append((m.uses[0], [m]))
    said = re.compile(r"[\d" + _R_FRACTIONS + r"][^.;:\n]*$")
    single = []
    for ing, uses in by_ing:
        if any(said.search(text[max(0, u.start - 24):u.start]) for u in uses):
            continue
        a = _recipe_amount(ing)
        if a not in single:
            single.append(a)
    out = [(a, [a]) for a in single]
    for g in groups:
        lines = []
        for u in g.uses:
            a = _recipe_amount(u)
            if a not in lines:
                lines.append(a)
        out.append(("%s (%d)" % (g.group, len(lines)), lines))
    return out


def recipe_unused(blocks):
    """The ingredient lines no step uses, by name or through a group. Empty
    for a note without steps after its list."""
    listed = list_blocks(blocks)
    steps = [i for i in range(len(blocks)) if listed and i > listed[0] and i not in listed]
    if not steps:
        return []
    every = recipe_ingredients(blocks, listed)
    used = set()
    for i in steps:
        for m in recipe_mentions(blocks[i], i, every):
            used.update(id(u) for u in m.uses)
    out = []
    for ing in every:
        if id(ing) not in used and ing.line not in out:
            out.append(ing.line)
    return out


def recipe_check(body, title=""):
    """What `chui.sh recipes` says of one note: [] when it reads right."""
    blocks = recipe_blocks(body, title)
    listed = list_blocks(blocks)
    if not listed:
        return ["no ingredients list"]
    if listed[-1] == len(blocks) - 1 and len(listed) == len(blocks):
        return ["no steps"]
    return ["unused: " + l for l in recipe_unused(blocks)]


_R_TIME_RE = re.compile(
    r"(?<![^\W_])(?<![/.])(?:(" + _R_NUMBER + r")(?:" + _R_RANGE_SEP + _R_NUMBER
    + r")?|(half an|another|an|a|one))[\s-]?(h(?:ou)?rs?|h|min(?:ute)?s?|sec(?:ond)?s?)(?![^\W_])"
    r"(?:\s*(?:and\s+)?(\d+)\s*min(?:ute)?s?\b)?|(?<![^\W_])(\d+)h(\d{2})\b", re.I)


def recipe_durations(text):
    """[(start, end, seconds)] for each cooking time in a step. For
    "35-40 min" the time is the shorter one."""
    out = []
    for m in _R_TIME_RE.finditer(text):
        number, word, unit, extra, hours, minutes = (g or "" for g in m.groups())
        if hours:
            secs = (int(hours) * 60 + int(minutes)) * 60
        else:
            amount = recipe_value(number) if number else (0.5 if word.lower().startswith("half") else 1.0)
            per = {"h": 3600, "m": 60}.get(unit[0].lower(), 1)
            secs = int(amount * per) + (int(extra) if extra else 0) * 60
        if secs > 0:
            out.append((m.start(), m.end(), secs))
    return out


# ---- scaling

_R_MEASURED_RE = re.compile(
    # "6 tablespoons/90 ml" has two amounts, "1/2 cup" one
    r"(?<![^\W_])(?<!\.)(?<!\d[/⁄])(?:(" + _R_NUMBER + r")(" + _R_RANGE_SEP + r")(" + _R_NUMBER
    + r")|(" + _R_NUMBER + r")|(half an?|an?|one)(?=\s))([\s-]*)(" + _R_MEASURES + r")(?![^\W\d_])", re.I)
_R_COUNT_RE = re.compile(
    r"(?<![^\W_])(?<![/.°$])(?:(" + _R_NUMBER + r")(" + _R_RANGE_SEP + r")(" + _R_NUMBER + r")|("
    + _R_NUMBER + r"))(x?\s+)(?=((?:" + _RL + r"(?:" + _RL + r"|['’-])*\s+){0,3}" + _RL
    + r"(?:" + _RL + r"|['’])*))", re.I)
_R_LEADING_RE = re.compile(
    r"^([\W_]*(?:optional\s*[—-]\s*)?)(?:(" + _R_NUMBER + r")(" + _R_RANGE_SEP + r")(" + _R_NUMBER
    + r")|(" + _R_NUMBER + r"))(?![\d.)°%/:]|\s*(?:-\s*)?(?:inch(?:es)?(?!\s+(?:piece|stick|knob))|cm|"
    r"min(?:ute)?s?|hours?|sec(?:ond)?s?|degrees?|weeks?|days?)\b)", re.I)
# "1 (24 ounce) can", "2 cans (15 oz)": the size of one, which stays put while the count changes.
_R_PACKAGE_RE = re.compile(
    r"^[\W_]*" + _R_NUMBER + r"\s+(?:(?:cans?|tins?|jars?|bottles?|packets?|packages?|pouches|pouch|"
    r"box(?:es)?|bags?)\s+)?\([^)]*\)", re.I)
# "2 cans fava beans (15 oz ea)": also the size of one, anywhere in the line.
_R_EACH_RE = re.compile(r"\([^()]*\b(?:ea|each)\b[^()]*\)", re.I)
_R_FIXED_LINE_RE = re.compile(
    r"calories|per serving|^\W*(?:serv|prep|cook(?:ing)? time|makes\b|.*\b(?:portions|servings)\b)", re.I)
_R_FIXED_UNITS = {"inch", "cm", "degree", "second", "sec", "minute", "min", "hour", "hr", "day", "week"}
_R_GLYPHS = [(0.125, "⅛"), (0.25, "¼"), (1 / 3.0, "⅓"), (0.375, "⅜"), (0.5, "½"),
             (0.625, "⅝"), (2 / 3.0, "⅔"), (0.75, "¾"), (0.875, "⅞")]


def recipe_value(number):
    parts = re.sub("([" + _R_FRACTIONS + "])", r" \1", number.strip().replace("⁄", "/")).split()
    total = 0.0
    for p in parts:
        glyph = next((v for v, g in _R_GLYPHS if g == p), None)
        if glyph is not None:
            total += glyph
        elif "/" in p:
            a, b = p.split("/", 1)
            total += float(a) / max(float(b), 1.0)
        else:
            total += float(p)
    return total


def _recipe_format(value, original, metric=False):
    whole = math.floor(value + 0.01)
    rest = value - whole
    if abs(rest) < 0.02:
        return str(int(whole))
    if metric and value >= 10:
        return str(int(math.floor(value + 0.5)))
    if not metric and "." not in original:
        for v, g in _R_GLYPHS:
            if abs(v - rest) < 0.02:
                return (str(int(whole)) if whole > 0 else "") + g
    # half up, as Kotlin's String.format does: 0.625 is "0.63", where %.2f says "0.62"
    two = decimal.Decimal(value).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)
    return str(two).rstrip("0").rstrip(".")


def _recipe_plural(unit, amount):
    long_units = {"cup", "tablespoon", "teaspoon", "pound", "ounce", "quart", "pint", "gallon", "gram",
                  "kilogram", "kilo", "liter", "litre", "milliliter", "millilitre"}
    single = unit.lower()
    if single.endswith("s"):
        single = single[:-1]
    if single not in long_units:
        return unit
    ends_s = unit.lower().endswith("s")
    if amount > 1.01:
        return unit if ends_s else unit + "s"
    return unit[:-1] if ends_s else unit


def recipe_scale(block, is_list, factor, ingredients):
    """The text with its ingredient amounts multiplied. Times, temperatures,
    sizes and serving counts stay as written."""
    if factor == 1.0:
        return block
    known = {w for i in ingredients for w in i.words if w not in _R_VAGUE}
    return "\n".join(line if _R_FIXED_LINE_RE.search(line)
                     else _recipe_scale_line(line, is_list, factor, known)
                     for line in block.split("\n"))


def _recipe_scale_line(line, is_list, factor, known):
    edits = []
    fixed = [(m.start(), m.end()) for m in _R_EACH_RE.finditer(line)]
    if is_list:
        pm = _R_PACKAGE_RE.search(line)
        if pm:
            fixed.append((pm.start(), pm.end()))

    def is_fixed(pos):
        return any(a <= pos < b for a, b in fixed)

    def add(a, b, text):
        if not any(ea < b and a < eb for ea, eb, _ in edits):
            edits.append((a, b, text))
    fmt_, val = _recipe_format, recipe_value
    for m in _R_MEASURED_RE.finditer(line):
        if is_fixed(m.start()):
            continue
        g = [m.group(0)] + [x or "" for x in m.groups()]
        metric = bool(re.fullmatch(r"g|kg|ml|l|grams?|millilit.*", g[7], re.I))
        last = (val(g[3]) if g[3] else val(g[4]) if g[4]
                else 0.5 if g[5].lower().startswith("half") else 1.0) * factor
        if g[1]:
            amount = fmt_(val(g[1]) * factor, g[1], metric) + g[2] + fmt_(last, g[3], metric)
        else:
            amount = fmt_(last, g[4], metric)
        gap = g[6] or (" " if not g[4] and not g[1] else "")
        add(m.start(), m.end(), amount + gap + _recipe_plural(g[7], last))
    if is_list:
        m = _R_LEADING_RE.search(line)
        if m:
            g = [m.group(0)] + [x or "" for x in m.groups()]
            if g[2]:
                amount = fmt_(val(g[2]) * factor, g[2]) + g[3] + fmt_(val(g[4]) * factor, g[4])
            else:
                amount = fmt_(val(g[5]) * factor, g[5])
            add(m.start(), m.end(), g[1] + amount)
    else:
        for m in _R_COUNT_RE.finditer(line):
            if is_fixed(m.start()):
                continue
            # a bare number is an amount only right before an ingredient: "2 jalapeños"
            words = _rwords(m.group(6) or "")
            named = next((k for k, w in enumerate(words) if recipe_stem(w) in known), -1)
            before = words[:named] if named >= 0 else []
            if (named < 0 or recipe_stem(words[0]) in _R_FIXED_UNITS
                    or any(recipe_stem(w) not in _R_STEMMED_DESCRIPTIONS and not _R_COUNTER_RE.fullmatch(w)
                           for w in before)
                    or any(w.lower() in ("to", "in", "with", "into", "until", "and", "or", "the", "for")
                           for w in before)):
                continue
            g = [m.group(0)] + [x or "" for x in m.groups()]
            if g[1]:
                amount = fmt_(val(g[1]) * factor, g[1]) + g[2] + fmt_(val(g[3]) * factor, g[3])
            else:
                amount = fmt_(val(g[4]) * factor, g[4])
            add(m.start(), m.end(), amount + g[5])
    out = line
    for a, b, text in sorted(edits, key=lambda e: -e[0]):
        out = out[:a] + text + out[b:]
    return out


# ---- the recipe screen

RECIPE_FACTORS = (1.0, 2.0, 3.0, 0.5)
RECIPE_REPLACE_TIMER_S = 4.0

# What was ticked off, per note path, for the session: leaving recipe mode
# and coming back keeps it, as ch-UI does. The note is never changed.
_recipe_ticked = {}

# The one kitchen timer, as ch-UI has one. It outlives the recipe screen;
# a desktop notification marks the end even when notoj is elsewhere.
_recipe_timer = {"end": None, "title": "", "token": 0, "alerted": True,
                 "replace_until": 0.0}


def recipe_format_duration(secs):
    secs = max(0, int(math.ceil(secs)))
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def recipe_timer_left():
    """Seconds left on the timer, or None when none is running."""
    end = _recipe_timer["end"]
    if end is None:
        return None
    left = end - time.monotonic()
    return left if left > 0 else None


def recipe_timer_label():
    """The timer for the notes list's header: "⏲ 4:32 Mujaddara recipe"
    while it runs, "⏲ done: …" once it has ended unseen; else ""."""
    left = recipe_timer_left()
    name = _recipe_timer["title"]
    if len(name) > 24:
        name = name[:23] + "…"
    if left is not None:
        return "⏲ %s %s" % (recipe_format_duration(left), name)
    if recipe_timer_ringing():
        return "⏲ done: " + name
    return ""


def recipe_timer_ringing():
    """Whether the timer has ended and its alarm hasn't been dismissed: the
    alarm box covers notoj, and the sound repeats, until a key is pressed."""
    return (_recipe_timer["end"] is not None and not _recipe_timer["alerted"]
            and recipe_timer_left() is None)


def recipe_timer_dismiss():
    _recipe_timer["alerted"] = True


# how long the alarm sound repeats unanswered; the box stays until a key
RECIPE_ALARM_RING_S = 30 * 60
RECIPE_ALARM_SOUND = "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga"


def draw_timer_alarm(stdscr):
    """The alarm box over whatever notoj shows, flashing, until a key
    dismisses it."""
    if not recipe_timer_ringing():
        return
    h, w = stdscr.getmaxyx()
    lines = ["", "⏲  TIMER DONE", "", _recipe_timer["title"] or "recipe", "",
             "any key to dismiss", ""]
    box_w = min(w - 2, max(disp_width(l) for l in lines) + 10)
    box_h = min(h, len(lines) + 2)
    on = int(time.monotonic() * 2) % 2 == 0      # flashes twice a second
    attr = (curses.color_pair(14) | curses.A_BOLD | (curses.A_REVERSE if on else 0))
    try:
        win = stdscr.derwin(box_h, box_w, max(0, (h - box_h) // 2), max(0, (w - box_w) // 2))
        win.bkgd(" ", attr)
        win.erase()
        win.box()
        for i, l in enumerate(lines[:box_h - 2]):
            addnstr_w(win, 1 + i, max(1, (box_w - disp_width(l)) // 2), l, box_w - 2, attr)
    except curses.error:
        pass


def _recipe_alarm_ring(token):
    """The alarm sound, every 2 s until dismissed (or a new timer), even
    with notoj in a hidden tab; given up after RECIPE_ALARM_RING_S."""
    player = shutil.which("paplay") or shutil.which("canberra-gtk-play")
    give_up = time.monotonic() + RECIPE_ALARM_RING_S
    while token == _recipe_timer["token"] and recipe_timer_left() is not None:
        time.sleep(0.02)        # a Timer can fire a hair before the end
    while (token == _recipe_timer["token"] and recipe_timer_ringing()
           and time.monotonic() < give_up):
        try:
            if player and os.path.exists(RECIPE_ALARM_SOUND):
                arg = ["-f", RECIPE_ALARM_SOUND] if player.endswith("canberra-gtk-play") else [RECIPE_ALARM_SOUND]
                subprocess.run([player] + arg, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            else:
                sys.__stdout__.write("\a")
                sys.__stdout__.flush()
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        time.sleep(2)


def recipe_timer_quit_ok(stdscr):
    """q with a timer running asks first: quitting notoj stops the timer
    before it can notify. True to quit."""
    left = recipe_timer_left()
    if left is None:
        return True
    return confirm_screen(stdscr, [
        "A recipe timer is running: %s left (%s)." % (recipe_format_duration(left),
                                                      _recipe_timer["title"]),
        "",
        "Quitting notoj stops it, and nothing tells you when it ends.",
        "",
        "Enter/y: quit    ESC/n: keep notoj open",
    ])


def _recipe_timer_fired(token):
    """At zero: a critical notification (GNOME keeps it up until closed)
    and the alarm sound, repeating until the alarm is dismissed in notoj."""
    if token != _recipe_timer["token"]:
        return
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(["notify-send", "-a", "notoj", "-u", "critical", "-i", "alarm-symbolic",
                              "Timer done", _recipe_timer["title"] or "notoj"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            pass
    _recipe_alarm_ring(token)


def recipe_start_timer(secs, title, now=None):
    """Starts the timer and says so. A timer already running is replaced
    only by a second press within a few seconds, as on the phone."""
    now = time.monotonic() if now is None else now
    left = recipe_timer_left()
    if left is not None and now > _recipe_timer["replace_until"]:
        _recipe_timer["replace_until"] = now + RECIPE_REPLACE_TIMER_S
        return "timer running, %s left: again to replace it" % recipe_format_duration(left)
    _recipe_timer.update(end=now + secs, title=title, alerted=False, replace_until=0.0,
                         token=_recipe_timer["token"] + 1)
    t = threading.Timer(secs, _recipe_timer_fired, args=(_recipe_timer["token"],))
    t.daemon = True
    t.start()
    return "timer %s started" % recipe_format_duration(secs)


def recipe_wrap(text, width):
    """[(start, end)] offsets of each screen row of `text` wrapped at spaces
    to `width` columns (display width, so wide glyphs count double). A word
    wider than the row is cut."""
    cw = char_width
    rows = []
    width = max(1, width)
    base = 0

    def span(a, b):
        return sum(cw(c) for c in text[a:b])
    for line in text.split("\n"):
        row_start, row_end, has_word = base, base, False
        for m in re.finditer(r"\S+", line):
            ws, we = base + m.start(), base + m.end()
            if has_word and span(row_start, we) > width:
                rows.append((row_start, row_end))
                row_start, has_word = ws, False
            while not has_word and span(row_start, we) > width:
                cut, used = row_start, 0
                while cut < we and used + cw(text[cut]) <= width:
                    used += cw(text[cut])
                    cut += 1
                cut = max(cut, row_start + 1)
                if cut >= we:
                    break
                rows.append((row_start, cut))
                row_start = cut
            row_end, has_word = we, True
        rows.append((row_start, row_end if has_word else row_start))
        base += len(line) + 1
    return rows


def recipe_amount_lines(amounts, width):
    """The amounts under a step, on two lines when one is too short. What
    the second can't hold is left for drawing to clip."""
    text = "  ·  ".join(a[0] for a in amounts)
    rows = recipe_wrap(text, width)
    if len(rows) == 1:
        return [text]
    return [text[rows[0][0]:rows[0][1]], text[rows[1][0]:]]


def _recipe_cell_width(text):
    """Columns `text` takes on a terminal: char_width without its safety
    margin (an ambiguous é is one column, not two), for placing runs and
    reading clicks. Wrapping and clipping keep using the cautious width."""
    w = 0
    for ch in text:
        if unicodedata.combining(ch) or ord(ch) < 0x20:
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


# ---- zooming the terminal
#
# Recipe mode reads best in big type, and a program can't set the
# terminal's font size with an escape sequence. gnome-terminal does take
# its own zoom-in / zoom-out window actions over D-Bus, though, and X11
# names the D-Bus path of each window (_GTK_WINDOW_OBJECT_PATH). So on
# entry recipe mode zooms the window it runs in until a line holds about
# recipe_columns letters, and on leaving zooms back out. Elsewhere (other
# terminals, Wayland) the page is the terminal's own size.

RECIPE_ZOOM_STEP = 1.2      # what one gnome-terminal zoom-in multiplies the type by


def _recipe_cmd(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def recipe_zoom_steps(cols, win_width, screen_width, target):
    """Zoom-in steps that leave at least `target` columns across the
    screen, as many as that allows. A window that isn't maximized grows to
    the screen as it zooms, so columns are counted across the screen, from
    the window's width per column now."""
    if cols <= 0 or win_width <= 0 or screen_width <= 0 or target <= 0:
        return 0
    full = screen_width * cols / win_width
    n = 0
    while n < 12 and full / RECIPE_ZOOM_STEP ** (n + 1) >= target:
        n += 1
    return n


def gnome_terminal_window():
    """The gnome-terminal window notoj runs in, as {path, maximized, width,
    screen}: the active X11 window, since R was just pressed in it. None
    outside gnome-terminal on X11, or without xprop, xwininfo and gdbus."""
    if not os.environ.get("GNOME_TERMINAL_SCREEN") or not os.environ.get("DISPLAY"):
        return None
    if not all(shutil.which(t) for t in ("xprop", "xwininfo", "gdbus")):
        return None
    m = re.search(r"window id # (0x[0-9a-fA-F]+)", _recipe_cmd(["xprop", "-root", "_NET_ACTIVE_WINDOW"]))
    if not m:
        return None
    props = _recipe_cmd(["xprop", "-id", m.group(1), "_GTK_WINDOW_OBJECT_PATH", "_NET_WM_STATE"])
    path = re.search(r'"(/org/gnome/Terminal/window/\d+)"', props)
    info = _recipe_cmd(["xwininfo", "-id", m.group(1)])
    width = re.search(r"Width: (\d+)", info)
    height = re.search(r"Height: (\d+)", info)
    area = re.search(r"= \d+, \d+, (\d+), \d+", _recipe_cmd(["xprop", "-root", "_NET_WORKAREA"]))
    if not area:
        area = re.search(r"Width: (\d+)", _recipe_cmd(["xwininfo", "-root"]))
    if not (path and width and height and area):
        return None
    return {"path": path.group(1), "xid": m.group(1), "width": int(width.group(1)),
            "height": int(height.group(1)), "screen": int(area.group(1)),
            "maximized": "MAXIMIZED_HORZ" in props or "FULLSCREEN" in props}


def _recipe_zoom_action(path, action):
    _recipe_cmd(["gdbus", "call", "--session", "--dest", "org.gnome.Terminal", "--object-path",
                 path, "--method", "org.gtk.Actions.Activate", action, "[]", "{}"])


def recipe_zoom_in(target):
    """Zooms the terminal for recipe mode; what recipe_zoom_out needs to
    undo it, or None when it didn't zoom."""
    win = gnome_terminal_window()
    if not win:
        return None
    size = os.get_terminal_size()
    n = recipe_zoom_steps(size.columns, win["width"], win["screen"], target)
    if n <= 0:
        return None
    for _ in range(n):
        _recipe_zoom_action(win["path"], "zoom-in")
    win.update(n=n, rows=size.lines, cols=size.columns)
    if not win["maximized"]:
        # the size the zoom grew the window to, to grow it back to after a
        # trip to another tab (recipe_zoom_focus)
        _recipe_settle()
        info = _recipe_cmd(["xwininfo", "-id", win["xid"]])
        zw, zh = re.search(r"Width: (\d+)", info), re.search(r"Height: (\d+)", info)
        if zw and zh:
            win["zoomed"] = (int(zw.group(1)), int(zh.group(1)))
    return win


def _recipe_settle():
    """A zoom lands asynchronously: wait (at most 1.5 s) until the
    terminal's size stops changing."""
    last, still, deadline = None, 0, time.monotonic() + 1.5
    while time.monotonic() < deadline and still < 4:
        try:
            now = os.get_terminal_size()
        except OSError:
            break
        still = still + 1 if now == last else 0
        last = now
        time.sleep(0.05)


def _recipe_resize(zoom, width, height):
    _recipe_cmd(["wmctrl", "-ir", zoom["xid"], "-e", "0,-1,-1,%d,%d" % (width, height)])


def _recipe_restore(zoom, width, height, limit=1.5):
    """Sizes the window to width × height at once, and again whenever the
    terminal's own resize for a zoom that lands late undoes it; done when
    the size holds for two looks running (within a cell: the window snaps
    to whole rows and columns)."""
    def size():
        return re.findall(r"(?:Width|Height): (\d+)", _recipe_cmd(["xwininfo", "-id", zoom["xid"]]))
    # the zoom-out steps land one by one, ~50 ms apart: wait until the
    # window has left its zoomed size and keeps still for 60 ms
    zoomed = [str(v) for v in zoom.get("zoomed", ())]
    last, still, deadline = size(), 0, time.monotonic() + limit
    while still < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
        now = size()
        still = still + 1 if now == last and now != zoomed else 0
        last = now
    held = 0
    _recipe_resize(zoom, width, height)
    while held < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
        size = re.findall(r"(?:Width|Height): (\d+)", _recipe_cmd(["xwininfo", "-id", zoom["xid"]]))
        if len(size) == 2 and abs(int(size[0]) - width) <= 40 and abs(int(size[1]) - height) <= 40:
            held += 1
        else:
            held = 0
            _recipe_resize(zoom, width, height)


def recipe_zoom_focus(zoom, focused):
    """Focus reports while zoomed. The zoom is the tab's but the window's
    size is shared, so moving to another tab of the window gives the window
    its old size back, and coming back grows it again. Focus lost to
    another window (alt-tab) leaves it alone."""
    if not zoom or zoom["maximized"] or "zoomed" not in zoom or not shutil.which("wmctrl"):
        return
    if not focused:
        time.sleep(0.05)        # let the window manager name the new active window
        m = re.search(r"window id # (0x[0-9a-f]+)",
                      _recipe_cmd(["xprop", "-root", "_NET_ACTIVE_WINDOW"]))
        if not m or int(m.group(1), 16) != int(zoom["xid"], 16):
            return
        # gnome-terminal sizes the window to the new tab itself, just after
        # the focus moves; wait for that (at most 0.6 s), then size it back
        before = _recipe_cmd(["xwininfo", "-id", zoom["xid"]])
        size_of = lambda s: re.findall(r"(?:Width|Height): (\d+)", s)
        for _ in range(12):
            time.sleep(0.05)
            if size_of(_recipe_cmd(["xwininfo", "-id", zoom["xid"]])) != size_of(before):
                time.sleep(0.05)
                break
        _recipe_resize(zoom, zoom["width"], zoom["height"])
        zoom["shrunk"] = True
    elif zoom.get("shrunk"):
        _recipe_resize(zoom, *zoom["zoomed"])
        zoom["shrunk"] = False


def recipe_zoom_out(zoom):
    """Zooms back out. Zooming out keeps the zoomed window's grid in a
    smaller window, so a window that isn't maximized is then sized back:
    to its old pixel size with wmctrl, or else to its old rows and columns
    with XTWINOPS 8, which gnome-terminal honors but tmux swallows."""
    if not zoom:
        return
    for _ in range(zoom["n"]):
        _recipe_zoom_action(zoom["path"], "zoom-out")
    if zoom["maximized"]:
        return
    if shutil.which("wmctrl"):
        _recipe_restore(zoom, zoom["width"], zoom["height"])
        return
    _recipe_settle()
    try:
        os.write(sys.__stdout__.fileno(), ("\x1b[8;%d;%dt" % (zoom["rows"], zoom["cols"])).encode())
    except OSError:
        pass


def recipe_raw_links(body):
    """The note's [[wikilinks]] and [text](target) links as [(label, kind,
    target)]: the label as a recipe page shows it (recipe_line), kind "note"
    (target a note's file name) or "url". Images and labels under 3
    letters are left out."""
    out = []
    for m in WIKILINK_RE.finditer(body):
        name, _bar, label = m.group(1).partition("|")
        fname = resolve_link_target(name)
        if fname:
            out.append(((label or name).strip(), "note", fname))
    for m in re.finditer(r"(!?)\[([^\]]*)\]\(([^)]*)\)", body):
        if m.group(1):
            continue
        label, t = m.group(2).strip(), m.group(3).strip().strip("<>").strip()
        if "://" in t:
            out.append((label, "url", t))
        else:
            fname = resolve_link_target(t)
            if fname:
                out.append((label, "note", fname))
    return [l for l in dict.fromkeys(out) if len(l[0]) >= 3]


class RecipeScreen:
    """The state of recipe mode for one note, apart from curses: pages,
    where the reader is, the ingredients detour, scaling and ticks. The
    curses loop in recipe_view() only draws it and feeds it keys."""

    def __init__(self, note):
        self.note = note
        self.path = note.get("path", "")
        self.title = title(note)
        self.ticked = _recipe_ticked.setdefault(self.path, set())
        self.source = []
        self.blocks = []
        self.ingredients = None
        self.listed = []
        self.items = []
        self.factor = 1.0
        self.pages = []          # [(block, start, text)]
        self.index = 0
        self.place = (0, 0)      # (block, start): kept apart from index
        self.return_to = None    # (block, start) while the ingredients are open
        self.return_number = 0
        self.width = self.height = 0
        self.line_cur = 0       # cursor among the ticking lines of a list page
        self.scroll = 0          # rows scrolled on a page too long to fit
        self.show_amounts = False
        self.tick_undo = []      # u / Ctrl-r: the tick keys flipped, in order
        self.tick_redo = []
        self.set_body(content(note))

    def set_body(self, body):
        """Keeps the current page where it can, so a sync arriving
        mid-recipe doesn't lose your place."""
        blocks = recipe_blocks(body, self.title)
        self.raw_links = recipe_raw_links(body)
        if blocks == self.source:
            return
        self.source = blocks
        self.ingredients = ingredient_blocks(blocks)
        self.listed = list_blocks(blocks)
        if self.ingredients is None:
            self.return_to = None
        self.apply_scale()

    def apply_scale(self):
        names = recipe_ingredients(self.source, self.listed)
        self.blocks = [recipe_scale(b, i in self.listed, self.factor, names)
                       for i, b in enumerate(self.source)]
        self.items = recipe_ingredients(self.blocks, self.listed)
        self.lay_out()

    def scale_next(self):
        """s: 1× → 2× → 3× → ½× → 1×; from a typed factor, back to 1×."""
        if self.factor in RECIPE_FACTORS:
            self.factor = RECIPE_FACTORS[(RECIPE_FACTORS.index(self.factor) + 1) % len(RECIPE_FACTORS)]
        else:
            self.factor = 1.0
        self.apply_scale()

    def set_factor(self, factor):
        """5s: scale by a typed factor."""
        self.factor = float(factor)
        self.apply_scale()

    def factor_label(self):
        return _recipe_format(self.factor, "") + "×"

    def resize(self, width, height):
        if (width, height) != (self.width, self.height):
            self.width, self.height = width, height
            self.lay_out()

    def fits(self, text):
        return len(recipe_wrap(text, self.width)) <= self.height

    def lay_out(self):
        if self.width <= 0 or self.height <= 0:
            return
        pages = []
        for i, block in enumerate(self.blocks):
            end = 0
            for part in paginate(block, self.fits):
                start = block.find(part[:8], end)
                start = end if start < 0 else max(start, end)
                end = start + len(part)
                pages.append((i, start, part))
        self.pages = pages
        b, s = self.place
        self.index = max([k for k, p in enumerate(pages)
                          if p[0] < b or (p[0] == b and p[1] <= s)] or [0])
        self.page_changed()

    def page(self):
        return self.pages[self.index] if 0 <= self.index < len(self.pages) else None

    def page_changed(self):
        self.scroll = 0
        self.show_amounts = False
        lines = self.tick_lines()
        self.line_cur = min(self.line_cur, max(0, len(lines) - 1)) if lines else 0

    def in_list(self, block):
        return block in self.listed

    def in_ingredients(self, block):
        r = self.ingredients
        return r is not None and r[0] <= block <= r[1]

    def turn(self, delta):
        if not self.pages:
            return
        nxt = max(0, min(len(self.pages) - 1, self.index + delta))
        if self.return_to is not None and (nxt == self.index or not self.in_ingredients(self.pages[nxt][0])):
            if delta > 0:
                self.close_ingredients()
            return
        if nxt == self.index:
            return
        self.index = nxt
        self.place = self.pages[nxt][:2]
        self.line_cur = 0 if delta > 0 else 10 ** 6
        self.page_changed()

    def go(self, index):
        if self.pages and self.return_to is None:
            self.index = max(0, min(len(self.pages) - 1, index))
            self.place = self.pages[self.index][:2]
            self.line_cur = 0
            self.page_changed()

    def can_open_ingredients(self):
        p = self.page()
        return (p is not None and self.ingredients is not None and self.return_to is None
                and p[0] > self.ingredients[1])

    def open_ingredients(self):
        if not self.can_open_ingredients():
            return False
        self.return_to = self.place
        self.return_number = self.index + 1
        self.place = (self.ingredients[0], 0)
        self.line_cur = 0
        self.lay_out()
        return True

    def close_ingredients(self):
        if self.return_to is None:
            return False
        self.place = self.return_to
        self.return_to = None
        self.lay_out()
        return True

    def step_back(self):
        """ESC: out of the amounts, then the ingredients. False when neither
        was open, and recipe mode should close."""
        if self.show_amounts:
            self.show_amounts = False
            return True
        return self.close_ingredients()

    def count_label(self):
        if self.return_to is not None:
            ks = [k for k, p in enumerate(self.pages) if self.in_ingredients(p[0])]
            return "%d / %d" % (ks.index(self.index) + 1 if self.index in ks else 1, len(ks))
        return "%d / %d" % (self.index + 1, len(self.pages))

    # -- what is on a page

    def tick_lines(self):
        """[(start, end, key)] for each line of a list page that can be
        ticked off: its offsets in the page text, and the key it is ticked
        by, its block and its text in the note, so scaling keeps the ticks."""
        p = self.page()
        if p is None or not self.in_list(p[0]):
            return []
        block, start, text = p
        lines = self.source[block].split("\n")
        n = self.blocks[block][:min(start, len(self.blocks[block]))].count("\n")
        out, pos = [], 0
        for shown in text.split("\n"):
            original = lines[n] if n < len(lines) else None
            n += 1
            if original is not None and shown and not recipe_is_label(original):
                out.append((pos, pos + len(shown), "%d:%s" % (block, original)))
            pos += len(shown) + 1
        return out

    def toggle_tick(self, k=None):
        lines = self.tick_lines()
        if not lines:
            return False
        key = lines[self.line_cur if k is None else k][2]
        self._flip(key)
        self.tick_undo.append(key)
        self.tick_redo = []
        return True

    def _flip(self, key):
        if key in self.ticked:
            self.ticked.discard(key)
        else:
            self.ticked.add(key)

    def undo_tick(self, redo=False):
        """u / Ctrl-r: take back the last tick or untick, or make it again.
        The line it was, or None when there is nothing to undo."""
        src, dst = (self.tick_redo, self.tick_undo) if redo else (self.tick_undo, self.tick_redo)
        if not src:
            return None
        key = src.pop()
        self._flip(key)
        dst.append(key)
        return key.split(":", 1)[1]

    def move_cursor(self, delta):
        lines = self.tick_lines()
        if lines:
            self.line_cur = max(0, min(len(lines) - 1, self.line_cur + delta))

    def down(self):
        """j: a line down the ingredients, onto the next page past the last;
        on a step, the next page."""
        lines = self.tick_lines()
        if lines and self.line_cur < len(lines) - 1:
            self.line_cur += 1
        else:
            self.turn(1)

    def up(self):
        """k: a line up the ingredients, onto the page before past the first;
        on a step, the page before."""
        if self.tick_lines() and self.line_cur > 0:
            self.line_cur -= 1
        else:
            self.turn(-1)

    def find(self, query, step=1, include_current=False):
        """The next page (step -1: the one before) holding `query`, case
        ignored, wrapping around; None when no page does."""
        q = query.lower()
        if not q or not self.pages:
            return None
        n = len(self.pages)
        # n from the only page that holds it comes back round to it
        for i in range(0, n) if include_current else range(1, n + 1):
            k = (self.index + step * i) % n
            if q in self.pages[k][2].lower():
                return k
        return None

    def links(self):
        """The page's links in reading order, for f: [(start, end, kind,
        target)], kind "note" (a [[wikilink]] or a [text](note.md) link,
        target the note's file name) or "url" (target the address)."""
        p = self.page()
        if p is None:
            return []
        text, found = p[2], []
        # pages show a link by its label (recipe_line drops the markup), so
        # the note's links are found on the page by their labels
        for label, kind, target in self.raw_links:
            for m in re.finditer(re.escape(label), text):
                found.append((m.start(), m.end(), kind, target))
        for m in re.finditer(r"https?://[^\s<>()\[\]]+", text):
            url = m.group(0).rstrip(".,;:!?'\"")
            found.append((m.start(), m.start() + len(url), "url", url))
        out, upto = [], -1
        for a, b, kind, target in sorted(found, key=lambda f: (f[0], -f[1])):
            if a >= upto:           # overlaps go to the first, longest
                out.append((a, b, kind, target))
                upto = b
        return out

    def file_line(self, body_text):
        """The 1-based line of the note file the page starts on (for Enter,
        which opens the note there), found by the text of the page's first
        line in the note; None when it can't be placed."""
        p = self.page()
        if p is None:
            return None
        block, start, _text = p
        lines = self.source[block].split("\n")
        n = self.blocks[block][:min(start, len(self.blocks[block]))].count("\n")
        # the block's lines before this one, then this one: the first run of
        # them in order in the file is where the page is
        want = [s.strip() for s in lines[:min(n, len(lines) - 1) + 1]]
        file_lines = [s.strip() for s in body_text.split("\n")]
        for i in range(len(file_lines)):
            j, k = i, 0
            while j < len(file_lines) and k < len(want):
                if file_lines[j] == want[k]:
                    k += 1
                elif file_lines[j]:     # blank lines may part joined blocks
                    break
                j += 1
            if k == len(want):
                return j
        return None

    def mentions(self):
        p = self.page()
        if p is None or self.in_list(p[0]):
            return []
        return recipe_mentions(p[2], p[0], self.items)

    def durations(self):
        p = self.page()
        if p is None or self.in_list(p[0]):
            return []
        return recipe_durations(p[2])

    def amounts(self):
        """The amounts a step leaves out, for the line under it."""
        p = self.page()
        r = self.ingredients
        if p is None or r is None or p[0] <= r[1] or self.in_list(p[0]):
            return []
        return recipe_amounts(p[2], self.mentions())

    def next_text(self):
        if self.return_to is not None or self.index + 1 >= len(self.pages):
            return ""
        return self.pages[self.index + 1][2].replace("\n", " ")


def recipe_ingredient_attr():
    return curses.color_pair(14) | curses.A_BOLD


# the ? box: kept to 12 lines, so it fits the zoomed 16-row screen
RECIPE_KEYS = [
    ("j/k", "down/up: an ingredient line, else a page"),
    ("J/K l/h ^f/^b", "next/previous page (Space, ⌫, arrows)"),
    ("gg G 12G 3j", "first, last, 12th page; a count repeats"),
    ("f 2f", "follow the page's first (second) link"),
    ("/ n N", "search; next, previous match"),
    ("i", "the ingredients, and back to the step"),
    ("x u ^r", "tick an ingredient off; undo, redo"),
    ("t 2t", "timer from the page's first (second) time"),
    ("s 5s", "scale: cycle 1×/2×/3×/½×, or 5×"),
    ("a", "the step's amounts in full"),
    ("Enter", "edit the note at this page"),
    ("ESC  q R", "back; back to the notes"),
]


def recipe_view(stdscr, note, toggle_key=ord("R"), resume=None):
    """Recipe mode (R): the note one step to a page, the terminal zoomed so
    the type is big (see recipe_zoom_in). Vim-like keys (RECIPE_KEYS): j/k
    and h/l, ^f/^b, gg/G, counts, / with n/N, u/^r for ticks; i opens the
    ingredients from any later step and goes back to it; t (2t for the
    second) starts a timer; s cycles the scale and 5s scales 5×.

    Enter returns ("edit", line, resume): the caller opens the note in the
    editor on `line` and comes back with recipe_view(..., resume=resume),
    on the same page at the same scale. ESC steps back, then leaves; q and
    R leave at once, back to the notes list (q doesn't quit notoj here)."""
    zoom = None
    if config_bool("recipe_zoom", True):
        try:
            target = int(config_get("recipe_columns", "60") or 60)
        except ValueError:
            target = 60
        zoom = recipe_zoom_in(target)
    focus = bool(zoom and "zoomed" in zoom)
    if focus:
        _recipe_tty(b"\x1b[?1004h")     # report focus: tab switches resize the window
    try:
        return _recipe_loop(stdscr, note, toggle_key, resume, zoom)
    finally:
        if focus:
            _recipe_tty(b"\x1b[?1004l")
        recipe_zoom_out(zoom)


def _recipe_tty(seq):
    try:
        os.write(sys.__stdout__.fileno(), seq)
    except (OSError, ValueError, AttributeError):
        pass


def _recipe_loop(stdscr, note, toggle_key, resume=None, zoom=None):
    rs = RecipeScreen(note)
    query = ""          # the last / search, for n and N
    if resume:
        rs.factor, rs.place = resume["factor"], resume["place"]
        rs.tick_undo, rs.tick_redo = resume["undo"], resume["redo"]
        query = resume.get("query", "")
        rs.apply_scale()
    sq = None           # the / prompt while it's open (an EditBuffer)
    origin = None       # the page the / prompt was opened on
    show_help = False
    pending_g = False
    show_next = config_bool("recipe_next_step", False)
    try:
        max_w = int(config_get("recipe_width", "64") or 64)
    except ValueError:
        max_w = 64
    count = ""          # a typed count: 5s scales 5×, 2t starts the second time
    path = rs.path
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = None
    msg, msg_until = "", 0.0
    geom = {}
    press = getattr(curses, "BUTTON1_PRESSED", 0)
    clicked = getattr(curses, "BUTTON1_CLICKED", 0)
    stdscr.timeout(500)
    hide_input_cursor(stdscr)
    eof_spins = 0

    def say(text):
        nonlocal msg, msg_until
        msg, msg_until = text, time.monotonic() + 3

    def resume_state():
        """What coming back to this recipe needs (after Enter or f)."""
        return {"factor": rs.factor, "place": rs.place, "query": query,
                "undo": rs.tick_undo, "redo": rs.tick_redo}

    def start_timer(n):
        ds = rs.durations()
        if not ds:
            say("no time on this page")
        elif n >= len(ds):
            say("this page has %d time%s" % (len(ds), "" if len(ds) == 1 else "s"))
        else:
            say(recipe_start_timer(ds[n][2], rs.title))

    def draw():
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 8 or w < MIN_W_ERROR:
            addnstr_w(stdscr, 0, 0, "window too small", max(1, w - 1))
            return
        amounts_y = h - 2 - (1 if show_next else 0)
        top, bottom = 2, amounts_y - 1
        width = max(10, min(max_w, w - 4))
        x0 = (w - width) // 2
        rs.resize(width, bottom - top)
        geom.update(top=top, x0=x0, w=w, rows=[], voff=0)

        # header: title left; page, scale and timer right
        try:
            stdscr.hline(0, 0, ord(" ") | curses.A_UNDERLINE, w)
        except curses.error:
            pass
        right = [rs.count_label()]
        if rs.factor != 1.0:
            right.append(rs.factor_label())
        left_s = recipe_timer_left()
        if left_s is not None:
            right.append("⏲ " + recipe_format_duration(left_s))
        right_s = "  ".join(right)
        rw = disp_width(right_s)
        head = "recipe: " + rs.title
        if rs.return_to is not None:
            head = "ingredients (i: back to page %d)" % rs.return_number
        addnstr_w(stdscr, 0, 0, head, max(1, w - rw - 3), curses.A_BOLD | curses.A_UNDERLINE)
        addnstr_w(stdscr, 0, max(0, w - rw - 1), right_s, rw, curses.A_BOLD | curses.A_UNDERLINE)

        p = rs.page()
        if p is not None:
            text = p[2]
            avail = bottom - top
            # attribute per character: ingredients colored, times underlined,
            # ticked lines dim and struck through, the cursor line reversed
            attrs = [0] * len(text)
            strike = [False] * len(text)
            under = [False] * len(text)
            if rs.in_list(p[0]):
                for k, (a, b, key) in enumerate(rs.tick_lines()):
                    for c in range(a, b):
                        if key in rs.ticked:
                            attrs[c] |= curses.A_DIM
                            strike[c] = True
                        if k == rs.line_cur:
                            attrs[c] |= curses.A_REVERSE
            else:
                for m in rs.mentions():
                    for c in range(m.start, min(m.end, len(text))):
                        attrs[c] |= recipe_ingredient_attr()
                for a, b, _s in rs.durations():
                    for c in range(a, min(b, len(text))):
                        under[c] = True
            for a, b, _kind, _t in rs.links():      # f follows them
                for c in range(a, min(b, len(text))):
                    attrs[c] = (curses.color_pair(1) | curses.A_BOLD
                                | (attrs[c] & (curses.A_REVERSE | curses.A_DIM)))
            q = (sq.text if sq is not None else query).lower()
            if q and len(text.lower()) == len(text):
                low, at = text.lower(), 0
                while True:
                    at = low.find(q, at)
                    if at < 0:
                        break
                    for c in range(at, at + len(q)):
                        attrs[c] = match_attr()
                    at += len(q)
            draw_page(text, attrs, strike, under, top, avail, x0, width)

        amounts = rs.amounts()
        if amounts:
            # a second line goes in the blank row above, so pages don't move
            lines = recipe_amount_lines(amounts, width)
            for i, line in enumerate(lines):
                addnstr_w(stdscr, amounts_y - len(lines) + 1 + i, x0, line, width,
                          recipe_ingredient_attr())
        if show_next:
            nxt = rs.next_text()
            if nxt:
                addnstr_w(stdscr, h - 2, x0, "next: " + nxt, width, curses.A_DIM)
        draw_chrome(h, w, top, bottom, x0, width, p, amounts)
        draw_timer_alarm(stdscr)

    def draw_page(text, attrs, strike, under, top, avail, x0, width):
        """The page's text, centered top to bottom."""
        attrs = [a | (curses.A_UNDERLINE if u else 0) for a, u in zip(attrs, under)]
        rows = recipe_wrap(text, width)
        rs.scroll = max(0, min(rs.scroll, len(rows) - avail))
        voff = max(0, (avail - len(rows)) // 2)
        geom.update(rows=rows, voff=voff)
        for r, (a, b) in enumerate(rows[rs.scroll:rs.scroll + avail]):
            y, x = top + voff + r, x0
            c = a
            while c < b:
                run_end = c
                while run_end < b and attrs[run_end] == attrs[c] and strike[run_end] == strike[c]:
                    run_end += 1
                chunk = text[c:run_end]
                shown = "".join(ch + MD_STRIKE for ch in chunk) if strike[c] else chunk
                addnstr_w(stdscr, y, x, shown, max(0, x0 + width - x), attrs[c])
                # where the terminal put the cursor: char_width counts
                # an ambiguous é as two columns, the terminal as one
                try:
                    cy, cx = stdscr.getyx()
                except curses.error:
                    cy, cx = -1, 0
                x = cx if cy == y and cx > x else x + _recipe_cell_width(chunk)
                c = run_end
        if rs.scroll + avail < len(rows):
            addnstr_w(stdscr, top + avail - 1, x0 + width, "↓", 1, curses.A_DIM)

    def draw_chrome(h, w, top, bottom, x0, width, p, amounts):
        """The amounts panel over the page, and the footer."""
        if rs.show_amounts and amounts:
            full = []
            for label, lines in amounts:
                full += ([label] + ["  " + l for l in lines]) if len(lines) > 1 else lines
            box_h = min(len(full) + 2, bottom - top + 2)
            by = top + max(0, (bottom - top - box_h) // 2)
            try:
                win = stdscr.derwin(box_h, width + 2, by, x0 - 1)
                win.erase()
                win.attrset(recipe_ingredient_attr())
                win.box()
                win.attrset(0)
                for i, l in enumerate(full[:box_h - 2]):
                    addnstr_w(win, 1 + i, 2, l, width - 2, recipe_ingredient_attr())
            except curses.error:
                pass

        if show_help:
            key_w = max(disp_width(k) for k, _d in RECIPE_KEYS) + 2
            box_w = min(w - 2, key_w + max(disp_width(d) for _k, d in RECIPE_KEYS) + 4)
            box_h = min(h - 2, len(RECIPE_KEYS) + 2)
            try:
                win = stdscr.derwin(box_h, box_w, max(0, (h - box_h) // 2), max(0, (w - box_w) // 2))
                win.erase()
                win.box()
                for i, (keys, what) in enumerate(RECIPE_KEYS[:box_h - 2]):
                    addnstr_w(win, 1 + i, 2, keys, key_w, curses.color_pair(3))
                    addnstr_w(win, 1 + i, 2 + key_w, what, max(1, box_w - key_w - 3))
            except curses.error:
                pass

        try:
            stdscr.hline(h - 1, 0, ord(" ") | footer_attr(), w)
        except curses.error:
            pass
        if sq is not None:
            foot = "/" + sq.text
        elif count or pending_g:
            n = int(count) if count.isdigit() else 0
            if pending_g:
                foot = (count or "") + "g  g: first page  ESC: cancel"
            elif n:
                foot = "%s  j/k/h/l: move %d  G: page %d  s: scale %s×  t: time %d  ESC: cancel" % (
                    count, n, n, count, n)
            else:
                foot = "%s  s: scale %s×  ESC: cancel" % (count, count)
        elif msg and time.monotonic() < msg_until:
            foot = msg
        else:
            on_list = p is not None and rs.in_list(p[0])
            foot = fit_hints([
                (1, "j/k x tick" if on_list else "j/k page"),
                (2, "i ingredients" if rs.can_open_ingredients() else
                 "i back" if rs.return_to is not None else ""),
                (4, "u undo" if on_list and rs.tick_undo else ""),
                (3, "/ search"),
                (2, "? keys"),
                (3, ("t/2t timer" if len(rs.durations()) > 1 else "t timer") if rs.durations() else ""),
                (3, ("f/2f links" if len(rs.links()) > 1 else "f link") if rs.links() else ""),
                (3, "a amounts" if amounts else ""),
                (4, "s/5s scale" if rs.listed else ""),
                (1, "ESC back"),
            ], w - 1)
        addnstr_w(stdscr, h - 1, 0, foot, w - 1, footer_attr())

    def click(ey, ex):
        """A click on a time starts it, on an ingredient line ticks it; else
        the left third turns back and the rest forward."""
        p = rs.page()
        rows = geom.get("rows") or []
        r = ey - geom.get("top", 0) - geom.get("voff", 0) + rs.scroll
        x = geom.get("x0", 0)
        if p is not None and 0 <= r < len(rows) and ey >= geom.get("top", 0) and ex >= x:
            a, b = rows[r]
            col, at = x, None
            for c in range(a, b):
                cw = _recipe_cell_width(p[2][c])
                if col <= ex < col + cw:
                    at = c
                    break
                col += cw
            if at is not None:
                if rs.in_list(p[0]):
                    for k, (la, lb, _key) in enumerate(rs.tick_lines()):
                        if la <= at < lb:
                            rs.line_cur = k
                            rs.toggle_tick()
                            return
                else:
                    for da, db, secs in rs.durations():
                        if da <= at < db:
                            say(recipe_start_timer(secs, rs.title))
                            return
        rs.turn(-1 if ex < geom.get("w", 3) / 3 else 1)

    while True:
        try:
            ts = os.get_terminal_size()
            if (ts.lines, ts.columns) != stdscr.getmaxyx():
                curses.resizeterm(ts.lines, ts.columns)
                stdscr.clear()
        except (curses.error, OSError):
            pass
        # a sync or an edit elsewhere: read the note again, keep the place
        try:
            m = os.stat(path).st_mtime
            if mtime is not None and m != mtime:
                mtime = m
                with open(path, "r", encoding="utf-8") as f:
                    rs.set_body(_split_frontmatter(f.read())[1])
        except OSError:
            pass
        draw()
        stdscr.refresh()
        stdscr.timeout(250 if recipe_timer_ringing() else 500)   # the alarm box flashes
        t_wait = time.monotonic()
        k = stdscr.getch()
        if k == -1:
            # a dead terminal returns ERR at once; don't spin on it
            if time.monotonic() - t_wait < 0.01:
                eof_spins += 1
                if eof_spins > 50:
                    return None
            else:
                eof_spins = 0
            continue
        eof_spins = 0
        if k == curses.KEY_RESIZE:
            continue
        # focus reports, ESC [ I and ESC [ O: before ESC means anything else
        if k == 27:
            stdscr.timeout(0)
            n1 = stdscr.getch()
            n2 = stdscr.getch() if n1 == ord("[") else -1
            stdscr.timeout(500)
            if n1 == ord("[") and n2 in (ord("I"), ord("O")):
                recipe_zoom_focus(zoom, n2 == ord("I"))
                continue
            for b in (n2, n1):          # not a report: put the keys back
                if b != -1:
                    curses.ungetch(b)
        # a ringing timer: the first key only dismisses the alarm
        if k != curses.KEY_MOUSE and recipe_timer_ringing():
            recipe_timer_dismiss()
            continue
        # the / prompt: every key is the prompt's until Enter or ESC; each
        # change goes to the first page from here that holds the text
        if sq is not None:
            r = sq.handle_key(k, stdscr.getch)
            if r == "cancel":
                sq = None
                if origin is not None:
                    rs.go(origin)
            elif r == "submit":
                if sq.text:
                    query = sq.text
                    if rs.find(query, include_current=True) is None:
                        say("not in this recipe: " + query)
                sq = None
            elif r == "changed":
                at = rs.find(sq.text, include_current=True) if sq.text else None
                rs.go(at if at is not None else origin)
            continue
        if show_help:
            show_help = False
            if k in (27, ord("?"), ord("q")):
                continue
        # a count: 5s, 1.5s, 2t, 3j, 12G
        if ord("0") <= k <= ord("9") or (k == ord(".") and "." not in count):
            if len(count) < 6:
                count += chr(k)
            continue
        typed, count = count, ""
        g_was, pending_g = pending_g, False
        times = int(typed) if typed.isdigit() else 1
        if g_was:
            if k == ord("g"):
                rs.go(times - 1 if typed else 0)
            continue        # g then anything else: nothing, as in vim
        if k == ord("q"):           # back to the notes, as :q leaves a note
            return None
        if k == 27:
            if not typed and not rs.step_back():
                return None
        elif k == ord("g"):
            pending_g, count = True, typed
        elif k == ord("G"):
            rs.go(times - 1 if typed else len(rs.pages) - 1)
        elif k == ord("?"):
            show_help = True
        elif k in (10, 13, curses.KEY_ENTER):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    line = rs.file_line(f.read())
            except OSError:
                line = None
            return ("edit", line, resume_state())
        elif k == ord("f"):
            links = rs.links()
            n = int(typed) - 1 if typed.isdigit() else 0
            if not links:
                say("no link on this page")
            elif n >= len(links):
                say("this page has %d link%s" % (len(links), "" if len(links) == 1 else "s"))
            elif links[n][2] == "url":
                opener = shutil.which("xdg-open") or shutil.which("open")
                if not opener:
                    say("no xdg-open to open " + links[n][3])
                else:
                    try:
                        subprocess.Popen([opener, links[n][3]], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                        say("opened " + links[n][3])
                    except OSError as e:
                        say("couldn't open it: %s" % e)
            elif not any(os.path.basename(m).lower() == links[n][3].lower()
                         for m in note_files()):
                say("no note " + links[n][3][:-3])
            else:
                return ("follow", links[n][3], resume_state())
        elif k in (ord("J"), ord("K")):         # a page at a time, past single lines
            for _ in range(times):
                rs.turn(1 if k == ord("J") else -1)
        elif k == ord("/"):
            sq, origin = EditBuffer(), rs.index
        elif k in (ord("n"), ord("N")):
            if not query:
                say("no search yet: / to search")
            else:
                step = 1 if k == ord("n") else -1
                for _ in range(times):
                    at = rs.find(query, step)
                    if at is None:
                        say("not in this recipe: " + query)
                        break
                    if (at - rs.index) * step < 0:
                        say("search wrapped")
                    rs.go(at)
        elif k in (ord("u"), 18):          # u, Ctrl-r
            for _ in range(times):
                line_text = rs.undo_tick(redo=(k == 18))
                if line_text is None:
                    say("nothing to redo" if k == 18 else "nothing to undo")
                    break
                say(("redone: " if k == 18 else "undone: ") + line_text.strip())
        elif k == ord("s"):
            if not rs.listed:
                say("nothing to scale: no ingredients list")
            elif typed:
                try:
                    f = float(typed)
                except ValueError:
                    f = 0.0
                if 0 < f <= 100:
                    rs.set_factor(f)
                    say("scaled " + rs.factor_label())
                else:
                    say("scale by more than 0 and at most 100")
            else:
                rs.scale_next()
                say("scaled " + rs.factor_label())
        elif k == ord("t"):
            if typed and not typed.isdigit():
                say("t takes a whole number: 2t starts the second time")
            else:
                start_timer(int(typed) - 1 if typed else 0)
        elif key_matches(k, toggle_key):
            return None
        # Ctrl-f/d, Ctrl-b/u
        elif k in (curses.KEY_RIGHT, ord("l"), ord(" "), curses.KEY_NPAGE, 6, 4):
            for _ in range(times):
                rs.turn(1)
        elif k in (curses.KEY_LEFT, ord("h"), curses.KEY_PPAGE, curses.KEY_BACKSPACE, 127, 8, 2, 21):
            for _ in range(times):
                rs.turn(-1)
        elif k in (curses.KEY_DOWN, ord("j")):
            for _ in range(times):
                rs.down()
        elif k in (curses.KEY_UP, ord("k")):
            for _ in range(times):
                rs.up()
        elif k == ord("x"):
            if not rs.toggle_tick():
                say("x ticks off an ingredient: open the list with i")
        elif k == ord("i"):
            if not (rs.close_ingredients() or rs.open_ingredients()):
                say("no ingredients list" if rs.ingredients is None
                    else "the ingredients are the next pages")
        elif k == ord("a"):
            if rs.amounts():
                rs.show_amounts = not rs.show_amounts
        elif k == curses.KEY_MOUSE:
            try:
                _id, ex, ey, _z, bstate = curses.getmouse()
            except curses.error:
                continue
            # one action per click: the press where clicks are reported as
            # press + release, the click event where ncurses merges them
            if bstate & (press | clicked):
                if rs.show_amounts:
                    rs.show_amounts = False
                else:
                    click(ey, ex)


# ----------------------------
# Conflict detection / resolution
# ----------------------------

CONFLICT_RE = re.compile(r'^(.+)\.sync-conflict-[\d]+-[\d]+-[A-Z0-9]+(\.[^.]+)$')


def find_conflicts():
    """Return list of (original_path, conflict_path) pairs for Syncthing conflicts, oldest first.
    Scans NOTES_DIR recursively (including .trash) so conflicts in subdirectories aren't missed;
    skips .git and .stversions internals. The cron conflict sentinel covers other synced folders."""
    results = []
    for dirpath, dirnames, filenames in os.walk(NOTES_DIR):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".stversions")]
        for fn in filenames:
            if not fn.endswith(".md"):
                continue
            m = CONFLICT_RE.match(fn)
            if m:
                conflict = os.path.join(dirpath, fn)
                original = os.path.join(dirpath, m.group(1) + m.group(2))
                results.append((original, conflict))
    return sorted(results, key=lambda t: t[1])


def snapshot_conflict_copy(conflict):
    # Conflict files never enter the regular snapshot commits, so a copy that
    # is about to be deleted gets its own commit first; without it a bad merge
    # or an accidental :qa would lose that version forever. -f because copies
    # under .trash/ are gitignored.
    rel = os.path.relpath(conflict, NOTES_DIR)
    subprocess.run(["git", "add", "-f", "--", rel], cwd=NOTES_DIR, capture_output=True)
    subprocess.run(["git", "commit", "-m", f"conflict copy: {_stem(conflict)}"],
                   cwd=NOTES_DIR, capture_output=True)


# Auto-merge: most conflicts are two machines editing different parts of one
# note — a stale editor buffer saved over a newer synced copy, or two agents
# working in the same note minutes apart. Syncthing keeps the newer file and
# renames the other, so one side's edit silently drops out of the note. Here
# the two bodies are three-way merged against a version from the vault's own
# git history; only a clean merge is applied, and anything else stays for `c`.
#
# Choosing the base: Syncthing records no ancestry, so it's inferred. For each
# committed version V, d(V, ours) + d(V, theirs) counts the line changes the
# merge would replay. The true common ancestor O minimizes it — but so does
# every version along one side's own edit chain (O→A1→A2: going via A1 just
# moves A1's changes from one term to the other), and picking A1 would make
# the merge read A1's changes as deleted by the other side. O is the oldest of
# the tied versions, and anything older than O adds the O-era changes twice,
# so the oldest minimum is the base.
#
# The result must not depend on which machine merges it, or two notojs that
# both see the conflict would write different files and conflict again. Its
# frontmatter is the winner's, with modified: the later of the two and
# version: one past the higher, so every machine writes the same bytes.

AUTO_MERGE_HISTORY = 30   # committed versions considered as the merge base
_auto_merge_tried = {}    # conflict path -> (mtimes) of a pair that didn't merge


def _split_frontmatter(text):
    """(frontmatter block including its --- lines, body); ("", text) if none."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[:end + 5], text[end + 5:]
    return "", text


def _note_versions(path):
    """Texts of `path` in git history, newest first, following renames."""
    texts = []
    for c in _follow_log(path, AUTO_MERGE_HISTORY):
        s = subprocess.run(["git", "show", f"{c['hash']}:{c['path']}"],
                           cwd=NOTES_DIR, capture_output=True, text=True)
        if s.returncode == 0:
            texts.append(s.stdout)
    return texts


def _line_distance(a, b):
    """Lines removed plus lines added to turn `a` into `b`."""
    sm = difflib.SequenceMatcher(None, a.splitlines(), b.splitlines(),
                                 autojunk=False)
    return sum((i2 - i1) + (j2 - j1)
               for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")


def _merge_base(versions, ours, theirs):
    """The body to merge against: the oldest version with the least total
    distance to both sides (see the note above). None without history."""
    best, best_d = None, None
    for text in versions:   # newest first, so `<=` lets older ties win
        body = _split_frontmatter(text)[1]
        d = _line_distance(body, ours) + _line_distance(body, theirs)
        if best_d is None or d <= best_d:
            best, best_d = body, d
    return best


def _three_way(ours, base, theirs):
    """git merge-file of three bodies: the merged text, or None on overlap."""
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for name, body in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = os.path.join(d, name)
            with open(p, "w", encoding="utf-8") as f:
                f.write(body)
            paths.append(p)
        r = subprocess.run(["git", "merge-file", "-p", *paths],
                           capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _merged_frontmatter(fm_ours, meta_ours, meta_theirs):
    modified = max(meta_ours.get("modified") or "", meta_theirs.get("modified") or "")
    try:
        version = max(int(meta_ours.get("version") or 0),
                      int(meta_theirs.get("version") or 0)) + 1
    except ValueError:
        version = None
    if modified:
        fm_ours = re.sub(r"(?m)^modified:.*$", f"modified: {modified}", fm_ours, count=1)
    if version is not None:
        fm_ours = re.sub(r"(?m)^version:.*$", f"version: {version}", fm_ours, count=1)
    return fm_ours


def merge_conflict_texts(ours, theirs, versions):
    """The merged note text for a winner (`ours`) and its conflict copy
    (`theirs`), or None when it needs a person: the copies disagree on id or
    title, there's no history to merge against, or the edits overlap."""
    fm_o, body_o = _split_frontmatter(ours)
    fm_t, body_t = _split_frontmatter(theirs)
    meta_o = parse_frontmatter(fm_o[4:-5]) if fm_o else {}
    meta_t = parse_frontmatter(fm_t[4:-5]) if fm_t else {}
    if not fm_o or not fm_t:
        return None
    if meta_o.get("id") != meta_t.get("id") or meta_o.get("title") != meta_t.get("title"):
        return None
    if body_o == body_t:
        body = body_o
    else:
        base = _merge_base(versions, body_o, body_t)
        if base is None:
            return None
        body = _three_way(body_o, base, body_t)
        if body is None:
            return None
    return _merged_frontmatter(fm_o, meta_o, meta_t) + body


def auto_merge_conflicts():
    """Merge every conflict copy that merges cleanly into its note, commit
    each, and return the merged notes' stems. A pair that didn't merge is not
    retried until one of its files changes; `c` resolves it by hand."""
    if not config_bool("auto_merge_conflicts", True):
        return []
    merged = []
    for original, conflict in find_conflicts():
        try:
            key = (os.path.getmtime(original), os.path.getmtime(conflict))
        except OSError:
            continue   # no winner to merge into — `c` adopts the copy
        if _auto_merge_tried.get(conflict) == key or edit_locked(original):
            continue
        ours, theirs = read_note_text(original), read_note_text(conflict)
        text = (merge_conflict_texts(ours, theirs, _note_versions(original))
                if ours is not None and theirs is not None else None)
        if text is None:
            _auto_merge_tried[conflict] = key
            continue
        snapshot_conflict_copy(conflict)
        if text != ours:
            atomic_write(original, text)
            # mtime == the merged modified:, or the next scan's normalize pass
            # stamps modified: with this machine's merge time and the two
            # machines' merges stop being the same bytes.
            fm = _split_frontmatter(text)[0]
            ts = iso_to_ts(parse_frontmatter(fm[4:-5]).get("modified")) if fm else 0
            if ts:
                os.utime(original, (ts, ts))
        os.remove(conflict)
        rels = [os.path.relpath(p, NOTES_DIR) for p in (original, conflict)]
        subprocess.run(["git", "add", "-A", "--", *rels], cwd=NOTES_DIR, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"merge conflict: {_stem(original)}"],
                       cwd=NOTES_DIR, capture_output=True)
        merged.append(_stem(original))
    return merged


def resolve_conflict(original, conflict):
    # Snapshotted first because the copy is deleted below regardless of what
    # was (or wasn't) merged in vimdiff.
    snapshot_conflict_copy(conflict)
    suspend_curses()
    if os.path.exists(original):
        if not launch(["vimdiff", original, conflict]):
            return   # editor missing — leave both files for a later retry
    else:
        if not launch(vim_cmd() + [conflict]):
            return
        if os.path.exists(conflict):
            os.rename(conflict, original)
            conflict = None
    if conflict and os.path.exists(conflict):
        os.remove(conflict)
    stem = os.path.splitext(os.path.basename(original))[0]
    git_commit(f"resolve: {stem}")


# ----------------------------
# Actions
# ----------------------------

def check_rename(n):
    """After a content edit through notoj: bump the modified date, increment the
    version (edit counter), and rename the file if the first line changed.

    Version is incremented only here — on a local content save — so it stays a
    coherent edit count across devices: normalize_external_note preserves an
    incoming version (the editing device already bumped it), avoiding double
    counts when Syncthing delivers a change."""
    path = n["path"]
    if not os.path.exists(path):
        return

    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return

    if not text.startswith("---\n"):
        return

    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return

    meta = parse_frontmatter(text[4:fm_end])
    body = text[fm_end + 5:]
    if body.startswith("\n"):
        body = body[1:]

    new_first_line = derive_title(body)

    fm_title = meta.get("title") or ""
    # Same guard as normalize_external_note, for an edit made through notoj:
    # a title: the user retitled by hand survives instead of being reverted to
    # the first body line. The Vim layer catches this at :w and offers to sync
    # the two, so reaching here means Vim was opted out of (NOTOJ_NO_TITLE_GUARD,
    # a non-Vim default_editor) or the user chose to keep both values.
    title_changed = title_differs(path, fm_title, new_first_line)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    fm_lines = text[4:fm_end].splitlines()
    # Which title: lines the block already has decides whether the id: fallback
    # below is allowed to synthesize one. Deciding it up front (rather than from
    # `title_written` mid-loop) is the whole fix for the duplicate-title bug:
    # notoj writes id: before title:, so the fallback always reached the id:
    # line first, wrote a title there, and then wrote a second one when the loop
    # arrived at the real title: line.
    title_lines = [l for l in fm_lines if l.startswith("title:")]
    # A block that already carries duplicates collapses to one. Keep the LAST
    # one's text: parse_frontmatter assigns as it goes, so the last occurrence
    # is the value every reader already resolved this note to — collapsing to
    # the first would silently retitle the note.
    keep_title = title_lines[-1] if title_lines else None

    new_yaml_lines = []
    title_written = False
    for line in fm_lines:
        if line.startswith("title:"):
            if title_written:
                continue
            new_yaml_lines.append(
                f"title: {yaml_scalar(new_first_line)}" if title_changed
                else keep_title)
            title_written = True
        elif line.startswith("modified:"):
            new_yaml_lines.append(f"modified: {now_iso}")
        elif line.startswith("version:"):
            try:
                v = int(line.split(":", 1)[1].strip()) + 1
            except ValueError:
                v = 1
            new_yaml_lines.append(f"version: {v}")
        else:
            new_yaml_lines.append(line)
            # Only for a block with no title: line of its own — otherwise the
            # loop writes the real one when it gets to it.
            if line.startswith("id:") and title_changed and not title_lines:
                new_yaml_lines.append(f"title: {yaml_scalar(new_first_line)}")
                title_written = True

    new_text = "---\n" + "\n".join(new_yaml_lines) + text[fm_end:]

    if title_changed:
        new_stem = slugify(new_first_line)
        new_path = unique_dest(new_stem + ".md", os.path.dirname(path),
                               keep=path)
    else:
        new_path = path

    atomic_write(path, new_text)

    if new_path != path:
        os.rename(path, new_path)
    elif not title_hand_edited(path, fm_title, new_first_line):
        # The title didn't change, but the filename may still be stale — the
        # Vim guard's "sync first line to the new title" leaves the two fields
        # agreeing on a title the file isn't named after, and undo/redo can do
        # the same. Skipped while a conflict is unresolved, where the old name
        # is the signal that keeps the hand edit from being reverted.
        new_path = rename_to_title(path)

    sync_hashtags(new_path)
    schedule_inline_loop(new_path)
    return place_note(new_path)[0]


# Vimscript sourced into the Vim sessions notoj spawns. In markdown buffers it:
#   - makes gf follow [[wikilinks]] and [text](target) links to other notes in
#     $NOTOJ_NOTES_DIR, falling back to built-in gf otherwise;
#   - highlights [[wikilinks]] (notojWikiLink, linked to Underlined);
#   - exposes NotojOpenAtTitle() to open a note at its title line, and
#     NotojOpenAtLastPos() to reopen it where the last session left off.
# Embedded here (rather than shipped as a sibling file) so notoj stays a single
# self-contained program.
NOTOJ_VIM_SCRIPT = r"""
" The folders notes live in: the vault root, then each kajero (a direct
" subfolder holding .notoj-kajero) unless the root is itself a kajero.
function! s:NotojDirs() abort
  if empty($NOTOJ_NOTES_DIR)
    return []
  endif
  let l:dir = fnamemodify($NOTOJ_NOTES_DIR, ':p:h')
  if filereadable(l:dir . '/.notoj-kajero')
    return [l:dir]
  endif
  return [l:dir] + map(glob(l:dir . '/*/.notoj-kajero', 1, 1),
        \ 'fnamemodify(v:val, ":h")')
endfunction

function! s:NotojEdit(name) abort
  let l:dirs = s:NotojDirs()
  if empty(l:dirs)
    return 0
  endif
  let l:name = substitute(a:name, '^\s*\(.\{-}\)\s*$', '\1', '')
  let l:name = substitute(l:name, '^<\(.*\)>$', '\1', '')
  if empty(l:name)
    return 0
  endif
  if l:name !~? '\.md$'
    let l:name .= '.md'
  endif
  " The note where it exists; a name nothing matches opens at the root, as a
  " new note would be created there.
  let l:target = l:dirs[0] . '/' . l:name
  for l:d in l:dirs
    if filereadable(l:d . '/' . l:name)
      let l:target = l:d . '/' . l:name
      break
    endif
  endfor
  execute 'edit' fnameescape(l:target)
  return 1
endfunction

function! s:NotojSpan(line, cur, pat) abort
  let l:start = 0
  while l:start <= len(a:line)
    let l:m = matchstrpos(a:line, a:pat, l:start)
    if l:m[1] < 0
      return []
    endif
    if a:cur >= l:m[1] && a:cur < l:m[2]
      return l:m
    endif
    let l:start = l:m[2] > l:m[1] ? l:m[2] : l:m[1] + 1
  endwhile
  return []
endfunction

function! NotojFollow() abort
  let l:line = getline('.')
  let l:cur = col('.') - 1

  let l:m = s:NotojSpan(l:line, l:cur, '\[\[[^][]*\]\]')
  if !empty(l:m)
    let l:name = substitute(l:m[0], '^\[\[\(.*\)\]\]$', '\1', '')
    if s:NotojEdit(l:name)
      return
    endif
  endif

  let l:m = s:NotojSpan(l:line, l:cur, '\[[^][]*\]([^()]*)')
  if !empty(l:m)
    let l:name = substitute(l:m[0], '^\[[^][]*\](\(.*\))$', '\1', '')
    if s:NotojEdit(l:name)
      return
    endif
  endif

  silent! normal! gf
endfunction

" Line number of the title: first non-blank line after the frontmatter block.
function! s:NotojTitleLine() abort
  let l:last = line('$')
  let l:start = 1
  if getline(1) ==# '---'
    let l:i = 2
    while l:i <= l:last
      if getline(l:i) ==# '---'
        let l:start = l:i + 1
        break
      endif
      let l:i += 1
    endwhile
  endif
  let l:i = l:start
  while l:i <= l:last
    if getline(l:i) !~# '^\s*$'
      return l:i
    endif
    let l:i += 1
  endwhile
  return l:start
endfunction

" Put the cursor on the title line, and if the body fills the window, pin that
" line to the top so the frontmatter scrolls off screen.
function! NotojOpenAtTitle() abort
  let l:tl = s:NotojTitleLine()
  call cursor(l:tl, 1)
  if line('$') - l:tl + 1 >= winheight(0)
    let l:v = winsaveview()
    let l:v.topline = l:tl
    call winrestview(l:v)
  endif
endfunction

" Reopen the note where the last edit left the cursor. Vim records that per
" file in viminfo as the `"` mark, so this survives across notoj sessions and
" reboots. A note never opened before (or one whose mark is now past its end,
" after the tail was cut elsewhere) has nothing to restore, and falls back to
" the title line — as does a mark on line 1, which is both what Vim reports
" for a file it has no record of and, in a note, the frontmatter's `---`.
" zv opens any fold the mark landed inside.
function! NotojOpenAtLastPos() abort
  let l:l = line("'\"")
  if l:l > 1 && l:l <= line('$')
    execute "normal! g`\"zv"
    normal! zz
  else
    call NotojOpenAtTitle()
  endif
endfunction

" Open on a position notoj recorded earlier (the last-change mark). A line past
" the end — the note was cut shorter elsewhere since — falls back to the title
" rather than clamping to a line that no longer means anything.
function! NotojOpenAtLine(l, c) abort
  if a:l > 0 && a:l <= line('$')
    call cursor(a:l, a:c)
    normal! zvzz
  else
    call NotojOpenAtTitle()
  endif
endfunction

" Hand notoj back the `.` mark — where this session's last change was MADE,
" which is what `g;` and `gi` go to and what open_position=last_edit opens on.
" Vim saves that mark to viminfo but never restores it into a later session, so
" the session that made the change is the only one that can report it. Written
" on exit, and only when there was a change to report; notoj passes the file to
" write in $NOTOJ_EDIT_MARK and ignores it unless the note was also saved.
function! s:NotojWriteEditMark() abort
  if empty($NOTOJ_EDIT_MARK)
    return
  endif
  let l:l = line("'.")
  if l:l > 0
    silent! call writefile([l:l . ' ' . col("'.")], $NOTOJ_EDIT_MARK)
  endif
endfunction

if !empty($NOTOJ_EDIT_MARK)
  augroup NotojEditMark
    autocmd!
    autocmd VimLeavePre * call s:NotojWriteEditMark()
  augroup END
endif

" ---- persistent undo -------------------------------------------------------
" Keep each note's undo history after Vim closes, so text lost to a reload (L
" at Vim's "file changed" prompt, after another machine or an agent edited the
" note) can still be undone in a later session. The undo files go to notoj's
" local state folder, never beside the note: Vim's default undodir "." would
" put a .<name>.un~ in the notes folder and sync it to every machine. Left
" alone when the user's vimrc already turns undofile on. This script is
" sourced after the note was read, so its history is loaded by hand.
if !&undofile
  let s:undodir = (empty($XDG_STATE_HOME) ? expand('~/.local/state') : $XDG_STATE_HOME) . '/notoj/vim-undo'
  if !isdirectory(s:undodir)
    silent! call mkdir(s:undodir, 'p', 0700)
  endif
  if isdirectory(s:undodir)
    let &undodir = s:undodir
    set undofile
    if filereadable(undofile(expand('%:p')))
      silent! execute 'rundo' fnameescape(undofile(expand('%:p')))
    endif
  endif
endif

" ---- title-clobber guard -------------------------------------------------
" notoj derives a note's title from the first body line and writes it into the
" frontmatter, so retitling a note by editing `title:` alone is reverted on the
" next save — and the file renamed back under the old name. Vim is the one
" place that still holds both the before and the after, so the mismatch is
" caught here, at :w, while it can still be resolved without guessing.

" Line number of the frontmatter's first `title:` field, 0 if there is none.
function! s:NotojFmTitleLine() abort
  if getline(1) !=# '---'
    return 0
  endif
  let l:i = 2
  while l:i <= line('$')
    if getline(l:i) ==# '---'
      return 0
    endif
    if getline(l:i) =~# '^title:'
      return l:i
    endif
    let l:i += 1
  endwhile
  return 0
endfunction

" The `title:` value, unquoted the way parse_frontmatter unquotes it.
function! s:NotojFmTitle() abort
  let l:ln = s:NotojFmTitleLine()
  if l:ln == 0
    return ''
  endif
  let l:v = substitute(getline(l:ln), '^title:\s*', '', '')
  let l:v = substitute(l:v, '^\s*\(.\{-}\)\s*$', '\1', '')
  if l:v =~# '^".*"$'
    let l:v = substitute(l:v[1:-2], '\\\(["\\]\)', '\1', 'g')
  endif
  return l:v
endfunction

" The first body line as derived_title() sees it: heading marker stripped.
function! s:NotojDerived() abort
  let l:tl = s:NotojTitleLine()
  let l:s = substitute(getline(l:tl), '^\s*\(.\{-}\)\s*$', '\1', '')
  return substitute(l:s, '^#\{1,6}\s\+', '', '')
endfunction

" Record what the note looked like on entry, so the write can tell which of the
" two lines the user actually touched.
function! s:NotojSnapshot() abort
  let b:notoj_fm_title = s:NotojFmTitle()
  let b:notoj_derived = s:NotojDerived()
endfunction

function! s:NotojTitleGuard() abort
  if !empty($NOTOJ_NO_TITLE_GUARD) || !exists('b:notoj_fm_title')
    return
  endif
  let l:fm = s:NotojFmTitle()
  let l:derived = s:NotojDerived()
  " Only the case notoj would silently resolve against the user: they changed
  " title: and the two now disagree. A body-only edit (title: untouched) is the
  " normal path and adopts the new first line, as it always has.
  if l:fm ==# b:notoj_fm_title || l:fm ==# l:derived || empty(l:fm)
    return
  endif
  let l:choice = confirm(
        \ "notoj takes a note's title from its first line, so this title: edit"
        \ . " would be reverted on save.\n\n"
        \ . "  title:     " . l:fm . "\n"
        \ . "  first line: " . l:derived,
        \ "&Sync first line to the new title\n"
        \ . "&Keep both (leave first line alone)\n"
        \ . "&Cancel the write", 1, "Question")
  if l:choice == 1
    " Carry any heading marker the line already had, so syncing a '# Heading'
    " first line doesn't quietly demote it to plain text.
    let l:tl = s:NotojTitleLine()
    let l:pre = matchstr(getline(l:tl), '^\s*#\{1,6}\s\+')
    call setline(l:tl, l:pre . l:fm)
    call s:NotojSnapshot()
  elseif l:choice == 2
    " Both values stay as typed. notoj won't clobber either (title_hand_edited
    " detects the same mismatch from the filename) and shows the note as
    " conflicted until it's resolved there.
    call s:NotojSnapshot()
  else
    throw 'Notoj: write cancelled — title: and first line disagree'
  endif
endfunction
" --------------------------------------------------------------------------

function! s:NotojSetup() abort
  let l:dirs = s:NotojDirs()
  if !empty(l:dirs)
    let &l:path = join(map(copy(l:dirs), 'escape(v:val, " ,\\")'), ',')
  endif
  nnoremap <buffer> <silent> gf :call NotojFollow()<CR>
  if !exists('w:notoj_wikilink_match')
    let w:notoj_wikilink_match = matchadd('notojWikiLink', '\[\[[^][]*\]\]')
  endif
  " Guard notes only — a markdown file outside the notes dirs has no
  " frontmatter contract to protect.
  if index(l:dirs, expand('%:p:h')) >= 0
        \ && s:NotojFmTitleLine() > 0
    call s:NotojSnapshot()
    augroup notoj_title_guard
      autocmd! * <buffer>
      autocmd BufWritePre <buffer> call s:NotojTitleGuard()
    augroup END
  endif
endfunction

highlight default link notojWikiLink Underlined

augroup notoj_follow
  autocmd!
  autocmd FileType markdown call s:NotojSetup()
  autocmd ColorScheme * highlight default link notojWikiLink Underlined
augroup END

if &filetype ==# 'markdown'
  call s:NotojSetup()
endif
"""

_vim_helper_path = None


def load_tag_editors():
    """{tag: command} from `tag_editor.<tag> = <command>` config lines, letting
    a note open in a custom editor/terminal based on its tags. Example:

        tag_editor.arabic = mlvim

    opens any note tagged `arabic` in mlterm (where Arabic letters connect
    cursively — gnome-terminal/VTE can't, it locks every glyph to a fixed
    cell). The mapped command receives the usual vim args (sourced helper,
    cursor position, file path) appended, so it must be a vim launcher that
    forwards "$@" to vim."""
    editors = {}
    for key, val in _read_config().items():
        if key.startswith("tag_editor.") and val:
            tag = key[len("tag_editor."):].strip().lower()
            if tag:
                editors[tag] = val
    return editors


def is_vimlike(cmd):
    """Whether the editor command takes Vim's `-c` args. notoj appends Vim-only
    options (sourcing the gf helper, cursor placement, startinsert); a non-Vim
    editor (emacs/gedit/nano) would mistake those for filenames, so they're
    only added for Vim-family editors. mlvim matches via the substring."""
    if not cmd:
        return False
    base = os.path.basename(cmd[0]).lower()
    return "vim" in base or base in ("vi", "view", "ex", "nvi")


def vim_cmd(note=None):
    """Editor command for a spawned session, resolved in order: a `tag_editor`
    entry matching one of the note's tags (e.g. `arabic` -> `mlvim`), then
    $NOTOJ_VIM, then the `default_editor` config, then plain `vim`. shlex-split
    so multi-word commands work."""
    if note is not None:
        editors = load_tag_editors()
        if editors:
            for tag in (note.get("tags") or []):
                cmd = editors.get(str(tag).strip().lower())
                if cmd:
                    return shlex.split(cmd)
    return shlex.split(os.environ.get("NOTOJ_VIM", "").strip()
                       or config_get("default_editor", "").strip()
                       or "vim")


def vim_source_args():
    """Materialize the embedded notoj vimscript to a temp file (once per run)
    and return the -c args that source it, giving spawned Vim sessions
    note-link gf support.

    The file is rewritten whenever it has gone missing, not only on the first
    call: macOS purges $TMPDIR files left untouched for three days, so a notoj
    left open longer than that would otherwise hand Vim a path that no longer
    exists (E484, then E117 on NotojOpenAtLastPos)."""
    global _vim_helper_path
    if _vim_helper_path is None or not os.path.exists(_vim_helper_path):
        fd, path = tempfile.mkstemp(prefix="notoj-", suffix=".vim")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(NOTOJ_VIM_SCRIPT)
        _vim_helper_path = path
        atexit.register(lambda p=path: os.path.exists(p) and os.remove(p))
    esc = _vim_helper_path.replace("\\", "\\\\").replace(" ", "\\ ")
    return ["-c", "source " + esc]


def vim_search_scope():
    """What Vim is told to search when Tab has narrowed navigation to one term
    (`vim_search_scope`):

      term   (default) Vim gets that term alone, so its `n`/`N` cycle exactly
             what notoj's were cycling a keystroke ago.
      query  Vim gets the whole query — every term stays highlighted and
             reachable there — and the narrowed term only places the cursor.
    """
    v = (config_get("vim_search_scope", "term") or "term").strip().lower()
    return "query" if v == "query" else "term"


def selection_copy():
    """What a drag-select in the rendered preview copies (`selection_copy`):

      text      (default) what the band covers as drawn — markers dropped,
                so **alpha** copies as alpha.
      markdown  the same characters, plus the markers of every run the
                selection wholly covers, so a drag over all of **alpha**
                copies **alpha**; a run the drag only cuts into still
                copies without its markers.

    Only matters while render_markdown is on; with it off the preview shows
    the raw markdown and the copy is raw either way."""
    v = (config_get("selection_copy", "text") or "text").strip().lower()
    return "markdown" if v == "markdown" else "text"


def tab_cycles_terms_in_tag_view():
    """Whether Tab cycles search terms rather than tags inside a tag-filter
    view, where both could be cycled (`tab_in_search_in_tag_view`). Either way
    the other one is on Shift-Tab, so nothing is unreachable — this only picks
    which gets the unshifted key. Defaults to tags, the older meaning."""
    v = (config_get("tab_in_search_in_tag_view", "tags") or "tags").strip().lower()
    return v == "terms"


# Where a note opens. Both open keys — Enter and `e` — choose from this same
# set; only their defaults differ (Enter: cursor, `e`: end), which is the
# behavior each key already had.
#
#   first      file line 1, the frontmatter's opening ---
#   title      the title line (frontmatter skipped)
#   last_edit  where the last change was MADE — Vim's `.` mark, what `g;` and
#              `gi` go to. Edit the bottom line and then a middle one and this
#              is the middle one: last in time, not lowest in the file.
#   cursor     where the cursor was when the last session left (Vim's " mark)
#   end        the last line
OPEN_POSITIONS = ("first", "title", "last_edit", "cursor", "end")


def open_position(end=False):
    """The configured open position for a key: `open_end_position` for `e`
    (default `end`), `open_position` for Enter (default `cursor`). An
    unrecognized value falls back to that default rather than to a guess."""
    default = "end" if end else "cursor"
    key = "open_end_position" if end else "open_position"
    v = (config_get(key, default) or default).strip().lower()
    return v if v in OPEN_POSITIONS else default


def vim_term_pattern(terms, extra=()):
    """The Vim pattern for already-parsed terms — see vim_search_pattern."""
    lit = lambda s: s.replace("\\", "\\\\")
    alts = []
    for term in terms:
        if getattr(term, "phrase", False):
            # \_s (not \s) so the gap can span a line break, matching how the
            # phrase search reads the note's running text in rank_notes.
            alts.append(r"\_s\+".join(lit(w) for w in term.split()))
        else:
            alts.append(lit(term))
    alts += [lit(e) for e in extra if e]
    if not alts:
        return None
    return r"\c\V" + r"\|".join(alts)


def vim_search_pattern(q, extra=()):
    """Translate a notoj search query into a Vim search pattern, so opening a
    matched note can highlight the hits and drop the cursor on the first one.
    Mirrors rank_notes: a quoted phrase stays contiguous with any whitespace
    between its words (\\s\\+), while a token query ORs its terms so `n` cycles
    through every hit. Built in \\V ("very nomagic") so the typed text is taken
    literally — only backslashes need doubling — with a leading \\c for
    case-insensitivity. Returns None when there's nothing to search for.

    `extra` holds the words a token only *nearly* matched in this note — the
    corrected spellings. They're ORed in as alternatives because the typed
    query appears nowhere in such a file: without them Vim highlights nothing,
    `n` reports no matches, and the cursor falls back to the title. A quoted
    phrase is exact by definition, so it never yields corrections."""
    return vim_term_pattern(parse_query(q), extra)


def _vim_position_args(src, end, search, at=None, at_pat=None, pos=None,
                       mark=None):
    """The -c args that place the cursor (and, with an active search, highlight
    the matches) for a spawned Vim.

    `search` is always wired in with `let @/` rather than `/pat`/`+/pat`: notoj
    ranks fuzzily (edit distance, tag and substring hits), so a note can rank
    for a query it doesn't contain verbatim. `let @/` sets the pattern (so `n`
    and 'hlsearch' use *this* query, never a stale one) without the E486 that a
    failed `/pat` would raise.

    Positioning follows `pos` — one of OPEN_POSITIONS, defaulting to the config
    for whichever key was pressed (`end` selects `e`'s). The one thing that
    outranks it is an active search, which places the cursor on the match: on
    `at` (the 1-based file line, ordinal-on-that-line of the hit the preview was
    focused on, so opening at the 3rd hit enters Vim on the 3rd hit), else the
    first literal match via a quiet search(), falling back to `pos` when the
    note has no verbatim hit — it can rank fuzzily. `pos="end"` is the exception
    that outranks the search too: it's what `e` means, and `e` after a search
    still goes to the bottom.

    `mark` carries the note's remembered (line, col) last-change position for
    `pos="last_edit"`; `src` flags that the notoj vimscript (NotojOpenAtTitle,
    NotojOpenAtLastPos, NotojOpenAtLine) was sourced."""
    if pos is None:
        pos = open_position(end)
    args = []
    if search:
        args += ["-c", "let @/ = '%s'" % search.replace("'", "''"),
                 "-c", "set hlsearch"]
    if pos == "end":
        args += ["-c", "normal G"]
    elif search:
        # search() (unlike /pat or `normal n`) is silent when there's no match,
        # so a fuzzy-only hit won't beep or error — it just keeps the fallback.
        if at:
            line, ordinal = at
            # From the top of the target line, take the first match at or after
            # it, then step over the earlier hits on that same line. One -c
            # holding the loop, not one -c per step: Vim caps a command line at
            # ten -c arguments, so a line with a dozen hits would have blown
            # past it. 'W' (no wrap) means running out of matches just leaves
            # the cursor on the last one instead of looping back to the top of
            # the file.
            # Positioning normally goes by @/ itself. `at_pat` overrides it so
            # the cursor can be placed by a narrower pattern than the one
            # 'hlsearch' is lighting up — that's vim_search_scope=query, where
            # Vim shows every term but opens on the one Tab singled out.
            pat = ("'%s'" % at_pat.replace("'", "''")) if at_pat else "@/"
            args += ["-c", "silent! keepjumps call cursor(%d, 1) | "
                           "silent! call search(%s, 'cW') | "
                           "for _ in range(%d) | silent! call search(%s, 'W') "
                           "| endfor" % (line, pat, ordinal, pat)]
        else:
            # No verbatim hit to land on: fall back to where this key would
            # have opened without a search.
            fb = _vim_pos_call(src, pos, mark)
            jump = "silent! keepjumps call cursor(1, 1) | if search(@/, 'cw') == 0"
            jump += (" | %s | endif" % fb) if fb else " | endif"
            args += ["-c", jump]
    else:
        call = _vim_pos_call(src, pos, mark)
        if call:
            args += ["-c", call]
    return args


def _vim_pos_call(src, pos, mark):
    """The single Vim command that puts the cursor at `pos`, or "" when there's
    nothing to run (position 1,1 is where Vim already opens). Without the notoj
    vimscript sourced (`src`) the helper functions don't exist, so each position
    falls back to the closest built-in — and `title`, which is the vimscript's
    own idea, to none at all."""
    if pos == "first":
        return ""
    if pos == "cursor":
        # silent!: a note Vim has no viminfo entry for has no mark to restore.
        return "call NotojOpenAtLastPos()" if src else 'silent! normal! g`"'
    if pos == "last_edit":
        if mark:
            return ("call NotojOpenAtLine(%d, %d)" % mark if src else
                    "silent! keepjumps call cursor(%d, %d)" % mark)
        return "call NotojOpenAtTitle()" if src else ""
    return "call NotojOpenAtTitle()" if src else ""


# ----------------------------
# Edit locks: which notes another notoj has open in its editor
# ----------------------------
#
# Two notoj instances on one vault (an idle one in a tmux pane, a second
# started as `notoj FILE.md`) each scan for external changes. The one that
# launched the editor is blocked until it exits, but the other sees every :w
# as an external edit and normalizes the file — rewriting modified: under the
# open editor, which Vim then refuses to write over (W11). So the launching
# instance drops a lock naming the note and its pid, and incremental_update
# leaves a locked note alone until the lock goes. Locks live in the local state
# dir, never the synced tree: they describe processes on this machine only.

def edit_lock_dir():
    return os.path.join(os.path.dirname(undo_log_path()), "editing")


def _edit_lock_file(path):
    key = hashlib.sha1(os.path.realpath(path).encode("utf-8")).hexdigest()
    return os.path.join(edit_lock_dir(), key)


def take_edit_lock(path):
    """Mark `path` as open in this instance's editor. Returns the lock file to
    hand to release_edit_lock, or None when it couldn't be written — editing
    still goes ahead, just unprotected, as it did before locks existed."""
    lock = _edit_lock_file(path)
    try:
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w", encoding="utf-8") as f:
            f.write(f"{os.getpid()}\n{path}\n")
        return lock
    except OSError:
        return None


def release_edit_lock(lock):
    if lock:
        try:
            os.remove(lock)
        except OSError:
            pass


def _pid_is_notoj(pid):
    """Whether `pid` is a live notoj process. The command-line check keeps a
    lock left by a crashed instance from blocking its note forever once the
    pid is reused: read from /proc on Linux, from ps where there is no /proc
    (macOS). Only when neither can answer does any live pid count."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"notoj" in f.read()
    except FileNotFoundError:
        if os.path.isdir("/proc"):
            return False
    except OSError:
        return True
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                           capture_output=True, text=True)
    except OSError:
        return True
    return r.returncode == 0 and "notoj" in r.stdout


def edit_locked(path):
    """True while another live notoj has `path` open in its editor. A lock
    whose owner is gone is stale and removed on sight."""
    lock = _edit_lock_file(path)
    try:
        with open(lock, encoding="utf-8") as f:
            pid = int(f.readline().strip())
    except (OSError, ValueError):
        return False
    if pid != os.getpid() and _pid_is_notoj(pid):
        return True
    if pid != os.getpid():
        release_edit_lock(lock)
    return False


def edit_in_editor(n, end, search, at=None, at_pat=None, line=None):
    """Suspend curses and open the note in the configured editor, positioned
    by the key's configured position (`end` selects `e`'s) and `search`/`at`.
    True when the file was written (its mtime moved); a missing editor or a
    quit without writing is False. The one launch preamble behind open_note and
    edit_trash_note.

    A Vim session is also handed $NOTOJ_EDIT_MARK, a file to drop its `.` mark
    into on the way out; the mark is filed as this note's last-change position
    for open_position=last_edit, but only when the note reached the disk.

    `line` (1-based) opens on that line instead, whatever the key's
    position: recipe mode's Enter, on the page being read."""
    path = n["path"]
    try:
        mtime_before = os.path.getmtime(path)
    except OSError:
        mtime_before = None
    ed = vim_cmd(n)
    cmd = list(ed)
    mark_file = None
    if is_vimlike(ed):
        src = vim_source_args()
        if line:
            cmd += src + _vim_position_args(src, False, None, pos="last_edit", mark=(line, 1))
        else:
            cmd += src + _vim_position_args(src, end, search, at, at_pat,
                                            mark=last_edit_mark(path))
        fd, mark_file = tempfile.mkstemp(prefix="notoj-mark-")
        os.close(fd)
        os.environ["NOTOJ_EDIT_MARK"] = mark_file
    cmd.append(path)
    suspend_curses()
    try:
        launch(cmd)   # a missing editor leaves mtime unchanged → False
    finally:
        if mark_file:
            os.environ.pop("NOTOJ_EDIT_MARK", None)
    try:
        written = os.path.getmtime(path) != mtime_before
    except OSError:
        written = False
    if mark_file:
        if written:
            record_edit_mark(path, read_edit_mark_file(mark_file))
        try:
            os.remove(mark_file)
        except OSError:
            pass
    return written


def open_note(n, end=False, search=None, at=None, at_pat=None, line=None):
    path = n["path"]
    before = None
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                before = f.read()
        except Exception:
            before = None
    # Held through check_rename too: that is the last write to the file, and a
    # second notoj normalizing it in between would race it.
    lock = take_edit_lock(path)
    try:
        written = edit_in_editor(n, end, search, at, at_pat, line)
        final = (check_rename(n) or path) if written else path
    finally:
        release_edit_lock(lock)
    if written:
        move_edit_mark(path, final)
        git_commit(f"edit: {title(n)}")
        if before is not None and os.path.exists(final):
            try:
                with open(final, "r", encoding="utf-8") as f:
                    after = f.read()
            except Exception:
                after = None
            if after is not None and after != before:
                try:
                    mtime = os.path.getmtime(final)
                except OSError:
                    mtime = None
                return {"kind": "edit", "path": final, "before": before,
                        "after": after, "mtime": mtime}
    return None


def edit_trash_note(n, end=False, search=None, at=None, at_pat=None):
    """Open a trashed note in Vim. Any saved change restores the note from the
    trash into the notes dir (then the usual title-rename pipeline runs);
    quitting Vim without writing leaves it in the trash. Returns the restored
    path, or None when the note stayed trashed."""
    path = n["path"]
    if not os.path.exists(path):
        return None
    if not edit_in_editor(n, end, search, at, at_pat):
        return None
    restored = do_restore(path, os.path.join(NOTES_DIR, os.path.basename(path)))
    if not restored:
        return None
    final = check_rename({"path": restored}) or restored
    move_edit_mark(path, final)
    git_commit(f"edit: {title(n)}")
    return final



def _stem(path):
    return os.path.splitext(os.path.basename(path))[0]


def do_trash(path):
    """Move a note file into the trash, returning its trash path."""
    os.makedirs(TRASH_DIR, exist_ok=True)
    dest = unique_dest(os.path.basename(path), TRASH_DIR)
    os.rename(path, dest)
    git_commit(f"trash: {_stem(path)}")
    return dest


def do_restore(trash_path, orig_path):
    """Move a trashed file back, preferring its original path, returning the
    path it landed at."""
    if not os.path.exists(trash_path):
        return None
    dest = unique_dest(os.path.basename(orig_path),
                       os.path.dirname(orig_path) or NOTES_DIR)
    os.rename(trash_path, dest)
    git_commit(f"restore: {_stem(dest)}")
    return dest


def trash_note(n):
    return do_trash(n["path"])


def rename_to_title(path):
    """Rename a note file so its name matches its title's slug. Undo/redo of
    an edit rewrites the content from history, which can leave the filename
    carrying the other version's title; this re-syncs them. Returns the
    resulting path (the input path when the name already agrees).

    A note with an unresolved title conflict is left alone: there the filename
    is the only record of the title notoj last adopted, which is what
    title_hand_edited() reads to tell the hand edit from a body edit. Renaming
    it to the hand-typed title would erase that signal and let the next scan
    revert the edit — the exact thing the conflict is holding open."""
    n = load_md(path)
    if not n or n.get("title_conflict"):
        return path
    stem = slugify(title(n))
    d = os.path.dirname(path) or "."
    candidate = os.path.join(d, stem + ".md")
    i = 2
    while True:
        if os.path.abspath(candidate) == os.path.abspath(path):
            return path
        if not os.path.exists(candidate):
            break
        candidate = os.path.join(d, f"{stem} ({i}).md")
        i += 1
    os.rename(path, candidate)
    return candidate


# An external edit (another machine over Syncthing, Markor on the phone) bumps
# the file's mtime; notoj's own post-edit normalization preserves it (os.utime).
# So an mtime drift beyond a second means the note changed under a stored edit
# act — replaying it would clobber that newer content, so we skip instead. The
# guard errs toward skipping: a false skip just declines an undo, never
# overwrites. Edit acts only; trash/loop/tags/defer apply safely as-is.
STALE_EPS = 1.0   # seconds; absorbs the sub-second mtime truncation a normalize


def _edit_stale(act):
    if act.get("mtime") is None:
        return False
    try:
        return abs(os.path.getmtime(act["path"]) - act["mtime"]) > STALE_EPS
    except OSError:
        return True   # file gone — can't apply the edit


def undo_action(act, review=None):
    """Reverse a recorded destructive action (mutating act with live paths so a
    later redo stays consistent). Returns the path to focus afterward, or the
    STALE sentinel when an edit's note changed underneath it.

    `review` is the live resurface dict; it is required to undo a "defer" action
    — snooze (z) or schedule (S) — (other kinds ignore it)."""
    kind = act["kind"]
    if act.get("path"):
        act["path"] = live_path(act["path"])
    if kind == "defer":
        if review is not None:
            # Restore the prior resurface state: a missing "before" means the
            # loop had no review entry, so undo removes the one defer added.
            if act.get("before") is None:
                review.pop(act["id"], None)
            else:
                review[act["id"]] = act["before"]
            save_review(review)
        return act.get("path")
    if kind == "trash":
        restored = do_restore(act["trash"], act["orig"])
        if restored:
            act["orig"] = restored
        return restored
    if kind == "loop":
        if reopen_loop(act["path"], act.get("mod")):
            git_commit(f"reopen loop: {_stem(act['path'])}")
        return act["path"]
    if kind == "edit":
        if _edit_stale(act):
            return STALE
        atomic_write(act["path"], act["before"])
        act["path"] = place_note(rename_to_title(act["path"]))[0]
        try:
            act["mtime"] = os.path.getmtime(act["path"])
        except OSError:
            pass
        git_commit(f"undo edit: {_stem(act['path'])}")
        return act["path"]
    if kind == "tags":
        if remove_tags_frontmatter(act["path"], act["added"]):
            # Tagging bumped the modified date (via the normalize pass);
            # restore the original mtime so undo rolls that back too.
            if act.get("mod"):
                try:
                    os.utime(act["path"], (act["mod"], act["mod"]))
                except OSError:
                    pass
            # Filed before the commit: with the untagged version committed
            # first, a kajero would read the note as a new arrival and tag it
            # straight back.
            act["path"] = place_note(act["path"])[0]
            git_commit(f"untag: {_stem(act['path'])}")
        return act["path"]
    return None


def redo_action(act, review=None):
    """Re-apply a previously undone action. Returns the path to focus, or None
    when the action hides the note (a re-trash).

    `review` is the live resurface dict; it is required to redo a "defer" action
    — snooze (z) or schedule (S) — (other kinds ignore it)."""
    kind = act["kind"]
    if act.get("path"):
        act["path"] = live_path(act["path"])
    if kind == "defer":
        if review is not None:
            review[act["id"]] = act["after"]
            save_review(review)
        return act.get("path")
    if kind == "trash":
        # The note may have moved since the undo restored it: into a kajero
        # this session (followed), or renamed elsewhere (skipped, not crashed).
        act["orig"] = live_path(act["orig"])
        if not os.path.exists(act["orig"]):
            return STALE
        act["trash"] = do_trash(act["orig"])
        return None
    if kind == "loop":
        if remove_tag(act["path"], LOOP_TAG):
            git_commit(f"close loop: {_stem(act['path'])}")
        return act["path"]
    if kind == "edit":
        if _edit_stale(act):
            return STALE
        atomic_write(act["path"], act["after"])
        act["path"] = place_note(rename_to_title(act["path"]))[0]
        try:
            act["mtime"] = os.path.getmtime(act["path"])
        except OSError:
            pass
        git_commit(f"redo edit: {_stem(act['path'])}")
        return act["path"]
    if kind == "tags":
        if add_tags_keep_date(act["path"], act["added"]):
            act["path"] = place_note(act["path"])[0]
            git_commit(f"retag: {_stem(act['path'])}")
        return act["path"]
    return None


def load_trash():
    """Trashed notes: the vault's own trash plus each kajero's, which fills
    when notoj runs inside the kajero on another machine."""
    notes = []
    files = glob.glob(os.path.join(TRASH_DIR, "*.md"))
    for d in kajeroj():
        files.extend(glob.glob(os.path.join(d, ".trash", "*.md")))
    for f in files:
        n = load_md(f)
        if n:
            notes.append(n)
    return notes


def unique_dest(name, directory=None, keep=None):
    """A free path in `directory` (default NOTES_DIR) for a file called
    `name`, suffixing " (2)", " (3)", … on collision. `keep` is a path whose
    own existence is not a collision — the file being renamed, so a rename
    that lands on itself (e.g. a case-only title change on a case-insensitive
    filesystem) doesn't earn a suffix. Never overwrites an existing note.
    The one collision-suffix implementation — every rename/trash/restore/new
    path goes through here."""
    d = directory or NOTES_DIR
    keep = os.path.abspath(keep) if keep else None
    dest = os.path.join(d, name)
    stem, ext = os.path.splitext(name)
    i = 2
    while os.path.exists(dest) and os.path.abspath(dest) != keep:
        dest = os.path.join(d, f"{stem} ({i}){ext}")
        i += 1
    return dest


def restore_note(n):
    """Restore a trashed note into the vault root (the trash view's `u`) —
    the one collision-handling implementation lives in do_restore."""
    do_restore(n["path"], os.path.join(NOTES_DIR, os.path.basename(n["path"])))


def finalize_new_note(tmp_path):
    try:
        with open(tmp_path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None

    if not text.startswith("---\n"):
        os.unlink(tmp_path)
        return None

    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        os.unlink(tmp_path)
        return None

    body = text[fm_end + 5:]
    if body.startswith("\n"):
        body = body[1:]

    first_line = derive_title(body)

    if not first_line:
        os.unlink(tmp_path)
        return None

    # Rewrite frontmatter: insert title: after id:, update modified:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_yaml_lines = []
    for line in text[4:fm_end].splitlines():
        if line.startswith("modified:"):
            new_yaml_lines.append(f"modified: {now_iso}")
        else:
            new_yaml_lines.append(line)
            if line.startswith("id:"):
                new_yaml_lines.append(f"title: {yaml_scalar(first_line)}")

    new_text = "---\n" + "\n".join(new_yaml_lines) + text[fm_end:]

    dest = unique_dest(slugify(first_line) + ".md")

    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(new_text)
    os.rename(tmp_path, dest)
    sync_hashtags(dest)
    schedule_inline_loop(dest)
    dest = place_note(dest)[0]
    git_commit(f"add: {first_line}")
    return dest


IMPORT_EXTS = (".md", ".markdown")


def parse_import_args(argv):
    """Split argv into (files to import, move flag). Raises ValueError with a
    user-facing message if a flag is unknown or a file can't be imported — the
    caller reports it while there is still a terminal, before curses starts."""
    move, paths = False, []
    version = False
    for a in argv:
        if a == "--move":
            move = True
        elif a == "--version":
            version = True
        elif a.startswith("-") and a != "-":
            raise ValueError(f"unknown option: {a}")
        else:
            paths.append(os.path.abspath(os.path.expanduser(a)))

    if move and not paths:
        raise ValueError("--move needs a file to import")

    notes_dir = load_notes_dir()
    notes_dir = os.path.abspath(os.path.expanduser(notes_dir)) if notes_dir else ""
    vault = ({os.path.abspath(d) for d in note_dirs(notes_dir)}
             if notes_dir else set())
    for p in paths:
        if not os.path.isfile(p):
            raise ValueError(f"not a file: {p}")
        if os.path.splitext(p)[1].lower() not in IMPORT_EXTS:
            raise ValueError(f"not a markdown file: {p}")
        if move and os.path.dirname(p) in vault:
            # There is nothing to move — it is already where notes live.
            raise ValueError(f"--move: already a note: {p}")
    return paths, move, version


def append_origin_footer(dest, src, move):
    """Append a provenance line to the vault copy — where the note came from
    and what happened to the original — so an imported note records its source.
    Preserves mtime: created:/modified: are derived from it downstream, and the
    stamp must not read as a fresh external edit. Skipped (not fatal) if the
    file can't be read as UTF-8."""
    line = (f"moved from {src}" if move
            else f"copied from {src}, original untouched")
    try:
        with open(dest, "r", encoding="utf-8") as f:
            text = f.read()
        if text and not text.endswith("\n"):
            text += "\n"
        st = os.stat(dest)
        atomic_write(dest, f"{text}\n{line}\n")
        os.utime(dest, (st.st_atime, st.st_mtime))
    except Exception:
        pass


def import_file(src, move=False):
    """Copy an outside markdown file into the vault and adopt it: canonicalize
    encoding/line endings, stamp an origin footer, backfill frontmatter, derive
    the title and rename to its slug, sync body hashtags, commit. Returns the
    note's FINAL path (which is not the path it was copied to — adoption
    renames it), or None on failure.

    copy2 carries the source mtime across, so created:/modified: say when the
    file was really written rather than when it was imported — the same contract
    a note gets when it arrives in the notes dir over Syncthing. With move=True
    the original is removed once the vault copy is committed.

    The copy is always named .md: notes are found by that extension, and the
    title rename below only fires when the title differs from the file name,
    so a "Recipes.markdown" titled "Recipes" would otherwise never show up."""
    dest = unique_dest(_stem(src) + ".md")
    try:
        shutil.copy2(src, dest)
    except OSError:
        return None

    ensure_canonical(dest)
    append_origin_footer(dest, src, move)
    ensure_frontmatter(dest)
    ensure_id(dest)
    final = normalize_external_note(dest) or dest
    git_commit(f"import: {os.path.basename(final)}")

    if move:
        try:
            os.remove(src)
        except OSError:
            pass   # the copy is committed; a stuck original is not worth failing
    return final


def import_msgs(imported, failed):
    """Status-bar lines for a command-line import: what landed (by its adopted
    name, which the title rename may have changed) and what didn't."""
    msgs = []
    if len(imported) == 1:
        msgs.append(f"imported {os.path.basename(imported[0])}")
    elif imported:
        msgs.append(f"imported {len(imported)} files")
    msgs.extend(f"could not import {os.path.basename(s)}" for s in failed)
    return msgs


def new_note(title_text=""):
    """Open the editor on a fresh frontmatter stub — seeded with `title_text`
    as the first body line when given — and adopt the result into the vault."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = uuid.uuid4().hex
    frontmatter = (
        f"---\n"
        f"id: {key}\n"
        f"created: {now_iso}\n"
        f"modified: {now_iso}\n"
        f"version: 1\n"
        f"tags: []\n"
        f"---\n"
    )
    body = "\n" + (title_text + "\n\n" if title_text else "")
    tmp_path = os.path.join(NOTES_DIR, f".new_{key}.md")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(frontmatter + body)

    suspend_curses()
    ed = vim_cmd()
    cmd = list(ed)
    if is_vimlike(ed):
        cmd += vim_source_args() + ["-c", "normal G", "-c", "startinsert"]
    cmd.append(tmp_path)
    if not launch(cmd):
        try:
            os.remove(tmp_path)   # editor missing — don't leave a stub note
        except OSError:
            pass
        return None
    return finalize_new_note(tmp_path)


# ----------------------------
# UI helpers
# ----------------------------

# Explicit field sorts cycled by `s`. The default sort, "relevance", is the
# smart contextual order (best matches while searching, else each view's
# natural order); `s` steps out of it into these fields.
SORTS = ["title", "created", "modified"]

MIN_W_ERROR   = 20   # below this: show error, refuse to draw
MIN_PREVIEW_W = 20   # collapse preview when it would be narrower than this
try:
    LIST_MAX_W = int(config_get("list_max_w") or 80)  # cap list panel; rest -> preview
except ValueError:
    LIST_MAX_W = 80
# List columns: title (0, 28w) | 2sp | date (30, 16w) | 1sp | ago (47) | 2sp | tags
COL_DATE = 30
COL_AGO  = 47
SHOW_DATE_MIN = 38   # min list_w to start showing the modification date (col 30 + ~8)
SHOW_AGO_MIN  = 53   # min list_w to start showing the relative date     (col 47 + ~6)
# Tags have no fixed threshold: they appear as soon as one column fits past the
# (aligned) date+relative-date block — see draw().

TAG_PROMPT = "add tags (space-separated): "
SCHED_PROMPT = "resurface when (e.g. 2w, 3mo, dec, 12/1, fri, someday): "

TRASH_EDIT_NOTICE = [
    "This note is in the trash.",
    "",
    "Editing it restores it: saving any change in Vim moves the note",
    "out of the trash and back into your notes.",
    "Quitting Vim without saving (:q!) leaves it in the trash.",
    "",
    "Enter/y  edit (restore on save)      ESC/n  stay in the trash list",
]


def title_conflict_notice(n):
    """The interstitial for a note whose `title:` was retitled by hand while
    its first line was left alone — the edit notoj would otherwise revert."""
    return [
        "This note's title and first line disagree.",
        "",
        "notoj takes a note's title from its first line, so the frontmatter",
        "title below was going to be reverted. It has been kept as typed",
        "instead.",
        "",
        f"  title:      {n.get('title') or ''}",
        f"  first line: {n.get('body_title') or ''}",
        "",
        "s  rewrite the first line to match the title",
        "k  keep both for now (stays pending, listed in the header)",
        "e  edit the note as-is, changing neither",
    ]


def fix_list(notes):
    """The notes the g? walk offers: those launch left unadopted, and, while
    meeting pins are on, those with a meetings: line that doesn't parse."""
    pins = meeting_pins_on()
    return [n for n in notes
            if n.get("unadopted") or (pins and n.get("meetings_bad"))]


def fix_notice(n, left):
    """The g? walk's screen for one note: the edits adopting it would make
    when launch left it unadopted, the meetings: lines that don't parse, and
    the choices that apply. `left` counts the unadopted notes from this one
    on, for adopt-the-rest."""
    lines = [f"To fix: {title(n)}", ""]
    if n.get("unadopted"):
        lines += [
            "It changed while notoj was closed and wasn't adopted. Launch adopts",
            f"such notes as a rescan would, but not {ADOPT_AT_START} or more at once.",
            "Adopting it changes:",
            "",
        ]
        for field, (old, new) in n["unadopted"].items():
            lines.append(f"  {field}:  {old or '(none)'}  →  {new}")
        lines.append("")
    if n.get("meetings_bad"):
        lines += ["notoj can't read these meetings: lines, so it won't pin the note",
                  "for them:", ""]
        lines += [f"  - {e}" for e in n["meetings_bad"]]
        lines += ["", "Write each as  2026-10-16 10:15-11:00 -04:00  (the date, start and",
                  "end in 24-hour time, and the UTC offset).", ""]
    if n.get("unadopted"):
        lines += ["a  adopt this note",
                  f"r  adopt the rest ({left} left)",
                  "e  open it (saving it adopts it)"]
    else:
        lines.append("e  open it")
    return lines + ["s  skip it (stays listed in the header)"]


def choice_screen(stdscr, lines, keys):
    """Full-screen interstitial offering more than yes/no. `keys` maps a
    character to the value returned for it; ESC/q returns None. Same drawing
    and dead-terminal guard as confirm_screen, which stays the two-answer
    shorthand."""
    stdscr.timeout(-1)   # block for the answer; the main loop resets this
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    for i, line in enumerate(lines):
        if i + 1 >= h - 1:
            break
        addnstr_w(stdscr, i + 1, 2, line, max(1, w - 3),
                  curses.A_BOLD if i == 0 else curses.A_NORMAL)
    stdscr.refresh()
    eof_spins = 0
    while True:
        t_wait = time.monotonic()
        k = stdscr.getch()
        if k == -1:
            if time.monotonic() - t_wait < 0.01:
                eof_spins += 1
                if eof_spins > 50:
                    return None
            else:
                eof_spins = 0
            continue
        eof_spins = 0
        if k in (27, ord("q")):
            return None
        if 0 <= k < 0x110000:
            hit = keys.get(chr(k).lower())
            if hit is not None:
                return hit


def resolve_title_conflict(n):
    """Rewrite a conflicted note's first body line to match its hand-edited
    `title:`, which brings the two back into agreement so the normal
    derive-and-rename pipeline takes over from the user's title on the next
    save. Any heading marker on the line is preserved. Returns the note's new
    path on success, None when there was nothing to rewrite."""
    path = n["path"]
    text = read_note_text(path)
    if text is None or not text.startswith("---\n"):
        return None
    fm_end = text.find("\n---\n", 4)
    if fm_end == -1:
        return None

    new_title = (parse_frontmatter(text[4:fm_end]).get("title") or "").strip()
    if not new_title:
        return None

    head, body = text[:fm_end + 5], text[fm_end + 5:]
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if line.strip():
            marker = re.match(r"^\s*#{1,6}\s+", line)
            lines[i] = (marker.group(0) if marker else "") + new_title
            break
    else:
        return None

    atomic_write(path, head + "\n".join(lines))
    # The two now agree, so the conflict is over and the filename — still the
    # old title's slug — is free to catch up with what the user typed.
    return rename_to_title(path)


def confirm_screen(stdscr, lines):
    """Full-screen interstitial. Returns True to proceed (Enter / y), False to
    cancel (ESC / n / q)."""
    stdscr.timeout(-1)   # block for the answer; the main loop resets this
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    for i, line in enumerate(lines):
        if i + 1 >= h - 1:
            break
        addnstr_w(stdscr, i + 1, 2, line, max(1, w - 3),
                  curses.A_BOLD if i == 0 else curses.A_NORMAL)
    stdscr.refresh()
    eof_spins = 0
    while True:
        t_wait = time.monotonic()
        k = stdscr.getch()
        if k == -1:
            # Dead-terminal guard (see the main loop): a run of instant
            # ERRs means the input is gone — decline and unwind.
            if time.monotonic() - t_wait < 0.01:
                eof_spins += 1
                if eof_spins > 50:
                    return False
            else:
                eof_spins = 0
            continue
        eof_spins = 0
        if k in (10, 13, ord("y"), ord("Y")):
            return True
        if k in (27, ord("n"), ord("N"), ord("q")):
            return False



_footer_band = False   # set in init_colors when the terminal can tint the bar
_message_band = False  # set in init_colors when the status/alert bar can be tinted


_COLOR_NAMES = {"black": 0, "red": 1, "green": 2, "yellow": 3, "blue": 4,
                "magenta": 5, "cyan": 6, "white": 7, "default": -1, "none": -1}


def _color_value(v, default):
    """Resolve a color token — a name (red/green/…/default) or a 0-255 palette
    index — to a curses color number. Falls back to `default`."""
    if not v:
        return default
    v = v.strip().lower()
    if v in _COLOR_NAMES:
        return _COLOR_NAMES[v]
    if v.lstrip("-").isdigit():
        n = int(v)
        if -1 <= n < max(curses.COLORS, 16):
            return n
    return default


def _cfg_color(key, default):
    """Resolve a `color.*` config value to a curses color number."""
    return _color_value(config_get(key), default)


# Modified-date recency gradient: the date / relative-date columns fade from
# warm-bright (just edited) to dim grey (old). DATE_GRADIENT_SPANS are the
# bucket edges, ascending; DATE_GRADIENT_COLORS holds one MORE than the edges
# (the extra is the "older than the last edge" bucket). Both override via
# config (date_gradient / color.date_gradient); 256-color terminals only.
DATE_GRADIENT_SPANS = "1h,3h,6h,12h,1d,1w,1mo,1y"
DATE_GRADIENT_COLORS = "40,10,230,223,11,208,202,102,240"
DATE_RECENT_SECS = 3600     # fallback "recent" cut-off without a 256-color ramp

_date_gradient = None       # [(max_age_secs | None, attr), …] ascending; built in init_colors
_tag_inactive_pair = False  # pair 6 initialized (256-color terminals only)
_tag_preview_pair = False   # pair 7 initialized (256-color terminals only)
_match_focus_pair = False   # pair 8 initialized (256-color terminals only)
_selection_band = False     # pair 15 initialized (256-color terminals only)


def parse_span(s):
    """A recency-bucket duration in seconds, or None. Units: h(our), d(ay),
    w(eek), mo(nth)=30d, y(ear)=365d — e.g. '1h', '12h', '3d', '2w', '1mo'."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*'
                     r'(h|hr|hrs|hour|hours|d|day|days|w|wk|week|weeks'
                     r'|mo|mon|month|months|y|yr|year|years)\s*',
                     (s or "").lower())
    if not m:
        return None
    secs = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000, "y": 31536000}
    return float(m.group(1)) * secs[m.group(2)[0]]   # only 'month' starts with m


def init_colors():
    global _footer_band, _message_band, _date_gradient
    # Monochrome terminals (vt100, dumb consoles): start_color/use_default_
    # colors/init_pair raise instead of no-op'ing — curses.error generally,
    # ValueError ("Color number is greater than COLORS-1") where there is no
    # color support at all (COLORS == -1). Swallow both and keep building the
    # derived state — color_pair() still returns attributes, the terminal
    # just ignores the color bits.
    try:
        curses.start_color()
        curses.use_default_colors()
    except (curses.error, ValueError):
        pass

    def pair(no, fg, bg=-1):
        try:
            curses.init_pair(no, fg, bg)
        except (curses.error, ValueError):
            pass

    amber = 214 if curses.COLORS >= 256 else curses.COLOR_YELLOW
    accent = _cfg_color("color.accent", amber)
    # accent = titles, recent dates
    pair(1, accent)
    pair(2, _cfg_color("color.date", curses.COLOR_RED))
    pair(3, _cfg_color("color.tag", curses.COLOR_GREEN))
    pair(4, _cfg_color("color.preview", curses.COLOR_CYAN))

    # Search matches get the one hue nothing else in the UI claims. Amber is
    # titles and markdown headers, green is tags, red is dates, cyan is the
    # preview body — a match highlighted in any of those reads as that thing
    # rather than as a hit, which is exactly what a match inside a "# Heading"
    # line used to look like. Magenta is free here, survives the 8-color
    # fallback, and is what vim/less use for search.
    magenta = 205 if curses.COLORS >= 256 else curses.COLOR_MAGENTA
    match = _cfg_color("color.match", magenta)
    pair(5, match, -1)

    # The list's alert marker — today the "!" on a note whose frontmatter
    # title: and first line disagree. Red, the one hue that reads as "wrong"
    # rather than as a category: it shares the color with dates, but a single
    # glyph in a gutter of its own is never mistaken for one.
    pair(13, _cfg_color("color.alert", curses.COLOR_RED), -1)

    # Ingredient names in recipe mode's steps: periwinkle, the nearest the
    # palette has to the phone's #7BAFD4 (blue with 8 colors).
    pair(14, _cfg_color("color.recipe_ingredient",
                        110 if curses.COLORS >= 256 else curses.COLOR_BLUE), -1)

    # The » on a note a meeting has pinned: the accent (amber) until the
    # meeting starts, then green — the "just edited" end of the date gradient
    # — while it runs and for the hour after.
    pair(16, _cfg_color("color.meeting_soon", accent), -1)
    pair(17, _cfg_color("color.meeting_live",
                        40 if curses.COLORS >= 256 else curses.COLOR_GREEN), -1)

    # Approximate hits: the word the note actually uses where the query was a
    # near-miss ("syncthing" for a typed "syncthign"). Same hue as an exact
    # match — it IS the match — but muted, because the text on screen isn't
    # what was typed.
    pair(12, _cfg_color("color.match_fuzzy",
                                    175 if curses.COLORS >= 256
                                    else curses.COLOR_MAGENTA), -1)

    # Rendered markdown headers in the preview. Their own slot rather than
    # borrowing pair 1, so "# Heading" and a match inside it stay distinct and
    # either can be recolored on its own. A muted gold rather than the accent's
    # full-saturation amber: headers are bold too, so the accent glared on
    # every section line — and 214 is also the gradient's "just edited" date
    # bucket, which headers shouldn't be sharing a color with.
    muted_gold = 179 if curses.COLORS >= 256 else curses.COLOR_YELLOW
    pair(9, _cfg_color("color.header", muted_gold), -1)

    # Footer status bar: default fg over a gray band, distinct enough to read
    # as the screen's bottom edge so every row above it can hold content.
    if curses.COLORS >= 256:
        footer_bg = _cfg_color("color.footer_bg", 239)
        pair(10, -1, footer_bg)
        _footer_band = True

        # Status / alert message bar (cross-session undo prompts, stale-skip
        # notices). Default is the inverse of the title look — the accent and
        # footer-band colors swapped, so amber text on default becomes default
        # text on an amber band — a clear highlighted alert. Both ends override.
        msg_fg = _cfg_color("color.message_fg", footer_bg)
        msg_bg = _cfg_color("color.message_bg", accent)
        pair(11, msg_fg, msg_bg)
        _message_band = True

        # The in-focus match — the one n/N is sitting on — is the match color
        # worn as a band instead of as text, so the current hit reads as a
        # cursor among the other hits (Vim's CurSearch vs Search). Without 256
        # colors there's no second color to spend on it and match_focus_attr()
        # falls back to reverse video, which lands in the same place.
        pair(8, _cfg_color("color.match_focus_fg", 235),
                         _cfg_color("color.match_focus_bg", match))
        global _match_focus_pair
        _match_focus_pair = True

        # Modified-date recency gradient. One bucket per edge plus a final
        # "older" bucket, so len(colors) should be len(spans)+1; a short color
        # list reuses its last entry, a long one is truncated.
        spans = sorted({s for s in (parse_span(t) for t in
                        config_get("date_gradient", DATE_GRADIENT_SPANS).split(",")) if s})
        cols = [c for c in (c.strip() for c in
                config_get("color.date_gradient", DATE_GRADIENT_COLORS).split(",")) if c]
        if not cols:
            cols = DATE_GRADIENT_COLORS.split(",")
        gradient = []
        for i in range(len(spans) + 1):
            pair(20 + i, _color_value(cols[min(i, len(cols) - 1)], 240), -1)
            gradient.append((spans[i] if i < len(spans) else None,
                             curses.color_pair(20 + i)))
        _date_gradient = gradient

        # Inactive (parenthesised) tags in the tag-filter header: by default
        # the same dim grey the date gradient fades to for the oldest notes,
        # overridable via color.tag_inactive.
        pair(6, _cfg_color("color.tag_inactive",
                                       _color_value(cols[-1], 240)), -1)
        global _tag_inactive_pair
        _tag_inactive_pair = True

        # Tag-completion preview (the dimmed "ghost" suffix shown at the cursor
        # while typing in the tag prompt). Defaults to the same dim grey as the
        # inactive tags, overridable via color.tag_preview.
        pair(7, _cfg_color("color.tag_preview",
                                       _color_value(cols[-1], 240)), -1)
        global _tag_preview_pair
        _tag_preview_pair = True

        # Drag-select band (preview_select). A quiet editor-blue background
        # the selected text sits on — the way Claude Code / VS Code render a
        # selection — rather than reverse video, so it reads as "highlighted"
        # and not as inverted colors. Without 256 colors there's no spare blue
        # and selection_attr() falls back to A_REVERSE.
        pair(15, -1, _cfg_color("color.selection", 24))
        global _selection_band
        _selection_band = True


def selection_attr():
    """Attribute for the drag-select band: soft blue where the terminal has
    256 colors, reverse video otherwise."""
    if _selection_band:
        return curses.color_pair(15)
    return curses.A_REVERSE


def _setup_escdelay():
    """Bare-ESC latency vs Alt-chord reliability. ncurses waits this many
    milliseconds after an ESC byte to see whether a longer sequence follows:
    too short and an Alt chord over a slow SSH link splits into a bare ESC
    (clearing the filter) plus stray keys; too long and bare ESC feels laggy.
    The 25ms default suits local terminals; raise it via the `esc_delay`
    config (milliseconds) when chords misfire over remote links."""
    v = config_get("esc_delay", "25")
    try:
        ms = max(5, min(int(str(v).strip()), 2000))
    except ValueError:
        ms = 25
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(ms)


def footer_attr():
    """Attr for the footer bar (row h-1): gray band, or reverse video — the
    classic status-line look — without 256 colors."""
    if _footer_band:
        return curses.color_pair(10)
    return curses.A_REVERSE


def message_attr():
    """Attr for the status/alert message bar — an amber band with the inverse
    text by default (see init_colors), set via color.message_fg/_bg; reverse
    video without 256 colors so it still stands apart from the footer."""
    if _message_band:
        return curses.color_pair(11) | curses.A_BOLD
    return curses.A_REVERSE | curses.A_BOLD


def tag_inactive_attr():
    """Attr for tags present but not filtered on (the parenthesised ones in
    the tag-filter header): the configured grey on 256-color terminals, plain
    dim elsewhere."""
    if _tag_inactive_pair:
        return curses.color_pair(6)
    return curses.A_DIM


def tag_preview_attr():
    """Attr for the dimmed 'ghost completion' suffix at the tag prompt cursor,
    signaling it's a preview (not yet accepted). On 256-color terminals uses the
    configured color.tag_preview; otherwise plain dim so it reads as a hint."""
    if _tag_preview_pair:
        return curses.color_pair(7)
    return curses.A_DIM


def md_header_attr():
    """Attr for a rendered markdown header line in the preview. Its own slot
    (color.header) so headers can be told apart from both the title column and
    the search-match color; defaults to the accent, which is what they were
    always meant to be."""
    return curses.color_pair(9)


def match_attr():
    """Attr for a search match that isn't the one in focus."""
    return curses.color_pair(5) | curses.A_BOLD


def match_fuzzy_attr():
    """Attr for an approximate hit — the corrected word behind a near-miss."""
    return curses.color_pair(12)


ALERT_MARK = "!"
ALERT_GUTTER = 2          # marker + one space, carved out of the title column


def alert_attr():
    """Attr for the list's alert marker (see init_pair 13)."""
    return curses.color_pair(13) | curses.A_BOLD


def meeting_attr(started):
    """Attr for the » on a meeting-pinned note: pair 16 before the meeting
    starts, 17 once it has (see init_colors)."""
    return curses.color_pair(17 if started else 16) | curses.A_BOLD


def match_focus_attr():
    """Attr for the in-focus match (the one n/N has landed on): the match color
    as a band on 256-color terminals, reverse video everywhere else."""
    if _match_focus_pair:
        return curses.color_pair(8) | curses.A_BOLD
    return curses.color_pair(5) | curses.A_REVERSE | curses.A_BOLD


def date_attr(ts, now):
    """Curses attr for a modification timestamp, from the recency gradient
    (warm/bright = fresh → dim grey = old). Falls back to the binary
    accent/date colors where the 256-color gradient isn't available."""
    if not _date_gradient:
        recent = ts and (now - float(ts)) < DATE_RECENT_SECS
        return curses.color_pair(1) if recent else curses.color_pair(2)
    age = now - float(ts or 0)
    for thresh, attr in _date_gradient:
        if thresh is None or age < thresh:
            return attr
    return _date_gradient[-1][1]


def fit_hints(segments, width):
    """Build the footer from (priority, text) hint segments, joined by two
    spaces. When it doesn't fit, drop whole segments — highest priority
    number first, rightmost first within a tie — instead of letting the
    right edge truncate mid-hint. Empty texts are skipped."""
    segs = [(pri, txt) for pri, txt in segments if txt]
    while True:
        s = "  ".join(t for _, t in segs)
        if disp_width(s) <= width or len(segs) <= 1:
            return s
        worst = max(p for p, _ in segs)
        for i in range(len(segs) - 1, -1, -1):
            if segs[i][0] == worst:
                del segs[i]
                break


@functools.lru_cache(maxsize=None)
def char_width(ch):
    """Display columns a character occupies. Deliberately conservative: any
    glyph that *might* render double-width (CJK, fullwidth, ambiguous, arrows,
    symbols, emoji) counts as 2. A clipped string then never overflows its pane
    and wraps into the neighbouring column — which is what painted preview text
    over the left list. Over-truncating an accented line by a column at the far
    right edge is invisible; under-counting corrupts the screen.

    Memoized: this is a pure function of one character, and it is the busiest
    function in the program — wrapping one 90k-character note called it 2.5
    million times, 85% of that note's wrap cost. The cache is bounded by the
    distinct characters a vault actually uses, a few thousand at most."""
    if unicodedata.combining(ch):
        return 0
    o = ord(ch)
    if o < 0x20:
        return 0
    if o < 0x7f:                                        # ASCII printable
        return 1
    if unicodedata.east_asian_width(ch) in ("W", "F", "A"):
        return 2
    if o >= 0x2190:                                     # arrows / symbols / emoji
        return 2
    return 1


def disp_width(s):
    if s.isascii():            # fast path: plain ASCII is one column per char
        return len(s)
    # map() rather than a generator: one C-level loop over the string instead
    # of a Python frame per character, which is most of what the slow path
    # cost before. One non-ASCII character sends a whole line down it.
    return sum(map(char_width, s))


def clip_to_width(s, max_w):
    """Truncate s so its display width does not exceed max_w columns."""
    if max_w <= 0:
        return ""
    if s.isascii():            # fast path: ASCII is one column per char, so a
        return s[:max_w]       # character slice is already a column slice
    w = 0
    for i, ch in enumerate(s):
        w += char_width(ch)
        if w > max_w:
            return s[:i]
    return s


# --- Arabic-script display shaping ------------------------------------------
# Terminals shape contiguous runs, but curses writes cell-by-cell, so any
# Arabic-script text (Arabic, Urdu, Persian, Pashto, …) shows isolated. We
# pre-shape to presentation forms here (display-only; the file on disk is
# never touched). Ligatures OFF keeps it 1 char -> 1 form so column widths are
# unchanged. Bidi is left to the terminal (VTE).
#
# Arabic *script* (covers Urdu, Persian, Pashto, Sindhi, Uyghur, Kurdish…),
# the only script with Unicode presentation forms to swap to: Arabic, Arabic
# Supplement, Arabic Extended-A/B, and the two presentation-form blocks.
_ARABIC_BLOCKS = ((0x600, 0x6ff),      # Arabic
                  (0x750, 0x77f),      # Arabic Supplement
                  (0x870, 0x8ff),      # Arabic Extended-A/B
                  (0xfb50, 0xfdff),    # Presentation Forms-A
                  (0xfe70, 0xfeff))    # Presentation Forms-B
_ARABIC_SCRIPT = re.compile(
    "[%s]" % "".join("%s-%s" % (chr(lo), chr(hi))
                     for lo, hi in _ARABIC_BLOCKS))


@functools.lru_cache(maxsize=None)
def _arabic_reshaper():
    """The reshaper, or None when the package isn't installed. Imported when
    the first Arabic text is drawn: it pulls in fontTools, which added about
    70ms to every launch whether or not there was any Arabic to show."""
    try:
        import arabic_reshaper
        return arabic_reshaper.ArabicReshaper(configuration={
            'delete_harakat': False,
            'support_ligatures': False,
        })
    except Exception:
        return None


def _reshape(s):
    # Every drawn string comes through here, so both tests below are one
    # C-level pass: an ASCII string cannot hold Arabic script, and one
    # em dash or accent used to send the rest of the line through a
    # per-character scan looking for a block it never contained.
    if s.isascii() or not _ARABIC_SCRIPT.search(s):
        return s
    if not config_bool("reshape_arabic", True):
        return s
    reshaper = _arabic_reshaper()
    return reshaper.reshape(s) if reshaper else s


def addnstr_w(win, y, x, text, max_w, attr=0):
    """Display-width-aware addnstr: the single place every pane draws dynamic
    text through. Clips `text` to max_w *columns* (not characters) so wide
    glyphs (emoji, em-dash, CJK, arrows) can't overrun the budget and wrap into
    the neighbouring column, and swallows the edge-of-window curses error so
    callers don't each need their own try/except."""
    text = clip_to_width(text, max_w)
    if not text:
        return
    disp = _reshape(text)
    try:
        win.addnstr(y, x, disp, len(disp), attr)
    except curses.error:
        pass


def search_tokens(q):
    """The terms a query highlights on — parse_query's terms, so what's
    ranked is exactly what's highlighted, counted in the header and handed to
    Vim. Exclusions are left out: a `-term` is by definition absent from every
    note that survived it, so there is nothing to mark, count or step to."""
    return [t for t in parse_query(q) if not t.neg]


def tag_at(tag_text, pos):
    """The tag whose word covers character `pos` of a tags string ("#a #b" or
    "a b") — which tag a highlighted run belongs to."""
    start = tag_text.rfind(" ", 0, pos) + 1
    end = tag_text.find(" ", pos)
    return tag_text[start:end if end != -1 else len(tag_text)].lstrip("#")


def _tags_fm_lines(fm_lines):
    """Indices of the frontmatter lines that hold the `tags` value — the
    `tags:` line itself, plus the `  - item` lines under it when it's written
    as a block list rather than a flow list."""
    out, in_block = [], False
    for i, line in enumerate(fm_lines):
        if in_block and LIST_ITEM_RE.match(line):
            out.append(i)
            continue
        in_block = False
        if line.partition(":")[0].strip() == "tags":
            out.append(i)
            in_block = not line.partition(":")[2].strip()
    return out


def tag_file_position(note, tag, tokens):
    """(1-based file line, ordinal on that line) of `tag` in the note's
    frontmatter — where Vim should open when the search matched a tag, so the
    cursor lands on the tag itself instead of falling back to the title.

    The ordinal counts the query's own matches earlier on the line, because
    that's what Vim will be stepping over: the frontmatter key ("tags") can
    match the query too."""
    fm = note.get("fm_text") if note else None
    if not fm or not tag:
        return None
    lines = fm.split("\n")
    for i in _tags_fm_lines(lines):
        raw = lines[i]
        j = raw.lower().find(tag.lower())
        if j < 0:
            continue
        for k, (s, _e, _t) in enumerate(match_spans(raw, tokens, FIELD_TAGS)):
            if s >= j:
                # +1 for the opening "---" above the frontmatter, +1 for Vim's
                # 1-based lines.
                return (i + 2, k)
    return None


# Where a line of text came from, for terms that only match in one place.
FIELD_TITLE, FIELD_TAGS, FIELD_BODY = "title", "tags", "body"


def terms_for_field(tokens, field):
    """The terms that can match a line drawn from `field`.

    Only tag-scoped terms are picky: `#work` answers for the note's tags, so
    painting it on the word "work" in the body would claim a match the search
    never made. Everything else matches wherever it appears."""
    if not any(getattr(t, "tag", False) for t in tokens):
        return tokens
    return [t for t in tokens
            if not getattr(t, "tag", False) or field == FIELD_TAGS]


def match_spans(text, tokens, field=FIELD_BODY):
    """The (start, end, token) spans `text` matches on, leftmost first and
    non-overlapping — one definition of "the matches on this line", shared by
    both renderers and by the n/N navigation so the k-th match a renderer
    paints is the k-th match n/N counts.

    `field` says which part of the note the line came from, and is what keeps
    a tag-scoped term off the body. It has to be applied here, in the shared
    definition, rather than by each caller: a renderer that filtered on its
    own would paint a different set of hits from the one n/N steps through."""
    if not text or not tokens:
        return []
    tokens = terms_for_field(tokens, field)
    if not tokens:
        return []
    tl = text.lower()
    spans, pos = [], 0
    while pos < len(text):
        best = None
        for tok in tokens:
            if not tok:
                continue
            idx = tl.find(tok, pos)
            if idx != -1 and (best is None or idx < best[0]):
                best = (idx, tok)
        if best is None:
            break
        mi, tok = best
        spans.append((mi, mi + len(tok), tok))
        pos = mi + len(tok)
    return spans


_Hi = collections.namedtuple(
    "Hi", "tokens attr fuzzy fuzzy_attr focus focus_attr field")


class Hi(_Hi):
    """How to paint one line's search hits: the substrings to look for, and
    the attribute for a plain hit, for an approximate one, and for the hit in
    focus. `fuzzy` holds the corrected spellings — they're searched for
    literally like any other token, but drawn as the guesses they are.

    `field` is the part of the note the line came from, so a tag-scoped term
    is painted on the tags and nowhere else."""

    __slots__ = ()

    def __new__(cls, tokens, attr, fuzzy=(), fuzzy_attr=None,
                focus=None, focus_attr=None, field=FIELD_BODY):
        return _Hi.__new__(cls, tokens, attr, fuzzy, fuzzy_attr,
                           focus, focus_attr, field)

    def attr_for(self, k, tok):
        """The attribute for the k-th hit on the line, matched by `tok`."""
        if k == self.focus and self.focus_attr is not None:
            return self.focus_attr
        if self.fuzzy_attr is not None and tok in self.fuzzy:
            return self.fuzzy_attr
        return self.attr

    def at(self, focus):
        """The same spec with the focus moved (or cleared)."""
        return self._replace(focus=focus)


def active_term(state, tokens):
    """The single query term Tab has narrowed navigation to, or None while all
    of them are in play. Out-of-range indices read as "all", so a filter left
    over from a longer query can't outlive it."""
    i = (state or {}).get("qf", -1)
    return tokens[i] if 0 <= i < len(tokens) else None


def cycle_term(state, tokens, delta=1):
    """Step the term filter: all → first → … → last → all, the same cycle Tab
    walks in a tag-filter view. False when there's nothing to cycle."""
    n = len(tokens)
    if n < 2:
        state["qf"] = -1
        return False
    i = state.get("qf", -1)
    i = (i if -1 <= i < n else -1) + delta
    state["qf"] = -1 if i >= n else (n - 1 if i < -1 else i)
    return True


def note_terms(note, tokens, state=None):
    """(terms, corrections) for a note: the query terms in play — all of them,
    or the one Tab singled out — and the corrected spellings of whatever those
    terms only nearly matched here.

    Corrections are always worked out against the WHOLE query, so narrowing
    changes which terms are live and never what a term means."""
    fz = fuzzy_words(note, tokens) if note else {}
    term = active_term(state, tokens)
    keep = [term] if term is not None else list(tokens)
    return keep, sorted({w for t in keep for w in fz.get(t, ())})


def highlight_tokens(note, tokens, state=None):
    """The substrings to look for in a note: the query's live tokens plus the
    corrections behind any near-miss.

    Everything downstream — the highlighting, the n/N match list, the pattern
    handed to Vim — works off this one list, so an approximate hit is a hit
    everywhere or nowhere, and a narrowed term is narrowed everywhere."""
    if not note or not tokens:
        return list(tokens)
    keep, words = note_terms(note, tokens, state)
    return keep + words


# The header's "why is this note here" summary. One entry per query term, in
# the order typed: the term as typed, the text that actually matched, how many
# times that occurs in the note, and whether it's a correction rather than the
# term itself. `token` and `term` differ only for a correction — it's what ties
# an entry back to the term Tab can narrow to.
Matched = collections.namedtuple("Matched", "token term count fuzzy")

SUMMARY_PREFIX = "matched:"
# Prefixes a term the query only came close to. ASCII on purpose: the obvious
# "≈" (like "×" for the count) is an East-Asian *Ambiguous* character, which
# disp_width measures as two columns and the terminal draws as one — enough to
# put every term after it one column out when the header is recolored.
FUZZY_MARK = "~"


def match_summary(note, tokens):
    """What matched in `note`, per query term — the answer to "why is this in
    my results", which ranking alone never states.

    Counts every occurrence in the note (title, tags and body), not just the
    ones the preview can show, because the question is about the note and not
    about the pane. A term that matched nothing is reported with a count of
    zero: in a multi-word query that's the interesting one, since a note only
    has to match a single term to rank at all. A term that only came close
    reports the word the note really uses."""
    if not note or not tokens:
        return []
    t, body, tag_str = search_text(note)
    fz = fuzzy_words(note, tokens)
    out = []
    for tok in tokens:
        # A tag term is answered by the tags alone, so its count is too —
        # otherwise #work would report the word's hits in the body as its own.
        fields = (tag_str,) if getattr(tok, "tag", False) else (t, tag_str, body)
        n = sum(term_count(note, tok, f) for f in fields)
        if n:
            out.append(Matched(tok, tok, n, False))
            continue
        # No literal hit: report the nearest word the note does use, picking
        # the one it uses most.
        best = max((w for w in fz.get(tok, ())),
                   key=lambda w: t.count(w) + tag_str.count(w) + body.count(w),
                   default=None)
        if best is None:
            out.append(Matched(tok, tok, 0, False))
        else:
            out.append(Matched(tok, best,
                               t.count(best) + tag_str.count(best)
                               + body.count(best), True))
    return out


def match_summary_text(items):
    """(text, [(offset, length, item)]) for the header's match summary — the
    string plus where each term sits in it, so the terms can be recolored to
    the same palette they're highlighted with in the panes."""
    if not items:
        return "", []
    text = SUMMARY_PREFIX
    spans = []
    for i, it in enumerate(items):
        text += " " if i == 0 else ", "
        term = (FUZZY_MARK + it.term) if it.fuzzy else it.term
        spans.append((len(text), len(term), it))
        text += "%s (%d)" % (term, it.count)
    return text, spans


def hi_for(note, tokens, attr, focus=None, focus_attr=None, state=None,
           field=FIELD_BODY):
    """The Hi for a note's line: the query's live tokens, plus the corrected
    spelling of anything the query only nearly matched in THIS note — which is
    what makes a fuzzy hit visible instead of a result with nothing marked."""
    keep, words = note_terms(note, tokens, state)
    return Hi(keep + words, attr, frozenset(words),
              match_fuzzy_attr(), focus, focus_attr, field)


def draw_line_highlighted(stdscr, y, x, text, max_w, base_attr, hi):
    """Render text at (y, x), switching attribute on the hits `hi` describes.

    Column accounting is by display width, so wide glyphs (emoji, em-dash, CJK,
    arrows) advance the cursor by their true width and the line is clipped to
    max_w *columns* — it can't run past the pane and wrap into the next row."""
    text = clip_to_width(text, max_w)
    if not text:
        return
    spans = match_spans(text, hi.tokens, hi.field) if hi else []
    if not spans:
        addnstr_w(stdscr, y, x, text, max_w, base_attr)
        return
    pos = 0
    col = x
    rem = max_w                       # remaining budget, in display columns
    for k, (mi, me, tok) in enumerate(spans):
        if rem <= 0:
            break
        if mi > pos:
            seg = text[pos:mi]
            addnstr_w(stdscr, y, col, seg, rem, base_attr)
            w = disp_width(seg)
            col += w
            rem -= w
            pos = mi
            if rem <= 0:
                break
        seg = text[mi:me]
        addnstr_w(stdscr, y, col, seg, rem, hi.attr_for(k, tok))
        w = disp_width(seg)
        col += w
        rem -= w
        pos = me
    if pos < len(text) and rem > 0:
        addnstr_w(stdscr, y, col, text[pos:], rem, base_attr)


# --- Markdown preview styling -----------------------------------------------
# Light inline rendering for the preview pane (display-only — the file is never
# touched). Markers are dropped; the spanned text takes a curses attribute:
#   # Heading   -> bold + amber        **bold** / ***both***  -> bold (+italic)
#   *italic*    -> italic              `code`                 -> reverse video
#   ~~strike~~  -> combining overlay (real strikethrough; curses has no attr)
# Only asterisk emphasis is honored (not _underscores_) so snake_case and
# __dunder__ identifiers in code/text aren't accidentally styled. curses
# A_ITALIC is recent; fall back to underline where it's absent.
MD_ITALIC = getattr(curses, "A_ITALIC", curses.A_UNDERLINE)
MD_STRIKE = "̶"
MD_HEADER = re.compile(r"(#{1,6})\s+(.*)$")

_md_inline_re = None


def _md_inline_pattern():
    """Compiled inline-markdown regex, assembled from config (cached). Asterisk
    emphasis is on by default; underscore emphasis is off by default so
    snake_case (_) and __dunder__ (__) identifiers aren't accidentally styled.
    `code` and ~~strike~~ are always on (no false-positive risk)."""
    global _md_inline_re
    if _md_inline_re is None:
        ast = config_bool("markdown_asterisk", True)
        parts = [r"(?P<code>`[^`]+`)"]
        if ast:
            parts.append(r"(?P<bi>\*\*\*[^*]+?\*\*\*)")
            parts.append(r"(?P<b>\*\*[^*]+?\*\*)")
        if config_bool("markdown_underscore_bold", False):
            parts.append(r"(?P<bu>__[^_]+?__)")
        parts.append(r"(?P<s>~~[^~]+?~~)")
        if ast:
            parts.append(r"(?P<i>\*[^*\s][^*]*?\*)")
        if config_bool("markdown_underscore_italic", False):
            parts.append(r"(?P<iu>_[^_\s][^_]*?_)")
        _md_inline_re = re.compile("|".join(parts))
    return _md_inline_re


# Every character that can start inline markup. A line holding none of them
# carries no markup at all — the overwhelmingly common case — and skips the
# parse entirely. A compiled search beats a set intersection here: it is one
# C pass that stops at the first hit, instead of building a set of every
# character in the row.
_MD_MARKERS = re.compile(r"[*`~_#]")

# Marker widths per inline-regex group: how many characters of the match are
# opening and closing delimiter rather than content.
_MD_MARKER_WIDTH = {"bi": 3, "b": 2, "bu": 2, "s": 2, "i": 1, "iu": 1, "code": 1}


def _md_emphasis(masked, attrs, drop, strike):
    """Apply bold/italic/strike to the per-character `attrs`, `drop` and
    `strike` arrays of one source line, reading `masked` — the line with any
    code-span characters blanked out.

    Emphasis is OR-ed onto whatever the character already carries, so
    ``**bold `code` bold**`` comes out bold throughout with the code span also
    in reverse video. Blanking is what makes that work: the masked line holds
    no markers from inside the code span, so a `*` there can neither open an
    emphasis run nor break the one spanning it, and the `**` pair still finds
    its partner across the span. The unit is the whole source line, so a
    ``**bold**`` run split by word-wrap pairs like any other."""
    for mt in _md_inline_pattern().finditer(masked):
        g = mt.lastgroup
        w = _MD_MARKER_WIDTH[g]
        if g == "bi":
            a = curses.A_BOLD | MD_ITALIC
        elif g in ("b", "bu"):           # **bold** or __bold__
            a = curses.A_BOLD
        elif g == "s":
            a = 0
        elif g == "code":
            # Unreachable: `masked` holds no backticks at all, so the code
            # alternative can never fire here. Kept so a future regex change
            # cannot silently mis-attribute the group.
            a = curses.A_REVERSE
        else:                            # i (*italic*) or iu (_italic_)
            a = MD_ITALIC
        for k in range(mt.start(), mt.start() + w):
            drop[k] = True
        for k in range(mt.end() - w, mt.end()):
            drop[k] = True
        for k in range(mt.start() + w, mt.end() - w):
            attrs[k] |= a
            if g == "s":
                strike[k] = True


def _code_delims(line):
    """The character offsets, within one whole SOURCE line, of the backticks
    that actually delimit a ``` `code` ``` span. Pairing is greedy and
    left-to-right, matching the `[^`]+` alternative of the inline regex: a
    backtick opens a span only when a later backtick closes it with at least
    one character between them. Every other backtick — a lone one in prose, a
    ``` fence marker, the empty ```` `` ```` — is literal text and is drawn as
    itself.

    The unit is the source line rather than the wrapped row precisely because
    word-wrap can split a span: its opener and closer land on different rows,
    and only the joined line can see that they belong together."""
    delims = set()
    i = 0
    while True:
        a = line.find("`", i)
        if a < 0:
            return delims
        b = line.find("`", a + 1)
        if b < 0:
            return delims            # nothing left can close it: all literal
        if b == a + 1:               # `` — empty, not a span; retry from b
            i = b
            continue
        delims.add(a)
        delims.add(b)
        i = b + 1


@functools.lru_cache(maxsize=256)
def _md_line_arrays(line):
    """Per-character markup for one whole SOURCE line, as
    ``(attrs, drop, strike, header)``:

      attrs   the curses attribute to OR onto the base attribute
      drop    True where the character is a marker and isn't drawn
      strike  True where the character carries the strike overlay
      header  True when the line is a `# Heading` — the caller then paints
              the surviving characters in the header attribute instead of
              the body one

    Every kind of markup pairs over the line, never over a wrapped row, which
    is the only unit that can see both ends of a run split by word-wrap.

    Memoized because scrolling asks the same question over and over: a j moves
    the window by one row, so the other forty-odd rows on screen belong to
    source lines that were just parsed. The cache is small — a window's worth
    of lines is a couple of dozen. Callers only ever read or slice what comes
    back; nothing may mutate these lists in place."""
    n = len(line)
    attrs = [0] * n
    drop = [False] * n
    strike = [False] * n

    m = MD_HEADER.match(line)
    if m:
        # A header owns its line: the `#`s and the space after them are
        # dropped, and nothing inside is read as inline markup.
        for k in range(m.start(2)):
            drop[k] = True
        return (attrs, drop, strike, True)

    # Code first: it binds tighter than emphasis, and its content is opaque —
    # a marker character inside a span is text, not markup. Every backtick is
    # blanked too, delimiter or literal: the emphasis pass must not be able to
    # pair two blanked-out regions back into a `code` match through the gap.
    in_code = False
    masked = ["\0" if c == "`" else c for c in line]
    pos = 0
    for p in sorted(_code_delims(line)):
        for k in range(pos, p):
            if in_code:
                attrs[k] |= curses.A_REVERSE
                masked[k] = "\0"
        drop[p] = True                   # the delimiter backtick isn't drawn
        in_code = not in_code
        pos = p + 1
    for k in range(pos, n):
        if in_code:
            attrs[k] |= curses.A_REVERSE
            masked[k] = "\0"

    _md_emphasis("".join(masked), attrs, drop, strike)
    return (attrs, drop, strike, False)


def _md_runs(raw, base_attr, state=None):
    """One preview row as the ``(text, attr, struck)`` runs that paint it.

    `state` is this row's slice of the line-level markup — the
    ``(attrs, drop, strike, header)`` tuple row_md_states cut for it. Passing
    state=None treats `raw` as a complete line and reads its markup itself.

    `text` is the LOGICAL text: markers dropped, what the reader sees and what
    token search matches. `struck` says the run wears the strikethrough
    overlay, a combining character per character rather than a curses
    attribute — which is why it splits runs the way an attribute does, and why
    the overlay is woven in at paint time rather than carried around here.

    Runs, not an entry per character: emitting one tuple per character and
    grouping them afterwards was 60% of a preview frame, and the row almost
    never has more than a handful of runs in it. Both shortcuts below matter —
    a row with no markup, and a row wholly inside one run of it (every row of
    a wrapped **bold** sentence but the first and last), are the common
    cases."""
    if state is None:
        if not _MD_MARKERS.search(raw):
            return [(raw, base_attr, False)] if raw else []
        attrs, drop, strike, header = _md_line_arrays(raw)
    else:
        attrs, drop, strike, header = state
    n = len(raw)
    if not n:
        return []
    base = (md_header_attr() | curses.A_BOLD) if header else base_attr
    # any()/count() are C loops over the arrays; the per-character walk below
    # only runs for a row that genuinely changes attribute partway across.
    if not any(drop) and not any(strike) and attrs.count(attrs[0]) == n:
        return [(raw, base | attrs[0], False)]

    runs = []
    k = 0
    while k < n:
        if drop[k]:
            k += 1
            continue
        a, s = attrs[k], strike[k]
        start = k
        k += 1
        while k < n and not drop[k] and attrs[k] == a and strike[k] == s:
            k += 1
        attr = base | a
        # Dropped markers between two stretches that paint identically leave
        # them adjacent (``**a** **b**`` around a shared attribute), so fold
        # them into one write rather than two.
        if runs and runs[-1][1] == attr and runs[-1][2] == s:
            runs[-1] = (runs[-1][0] + raw[start:k], attr, s)
        else:
            runs.append((raw[start:k], attr, s))
    return runs


def _md_logical(raw, state=None):
    """The marker-stripped text of one row — what the reader sees, and so what
    token search must match against for the count to agree with the drawing.

    The same answer as joining the text of _md_runs,
    without building an entry per character: the match list runs over every
    row of the note each time the note or the query changes, and on a long
    note that per-character churn was most of the cost. A row with no markup
    is its own logical text and is returned untouched."""
    if state is None:
        if not _MD_MARKERS.search(raw):
            return raw
        drop = _md_line_arrays(raw)[1]
    else:
        drop = state[1]
    if not any(drop):
        return raw
    return "".join([c for k, c in enumerate(raw) if not drop[k]])


def _rejoin_wrapped(texts):
    """The source line that wrapped into `texts`, plus, per row, the
    ``(offset, pad)`` that locates it in that line: `offset` is where the
    row's content starts in the line, and `pad` how many leading characters
    of the ROW are indentation the wrap handed back rather than line content.

    A plain join isn't the line. wrap_to_width eats the space it wraps at and
    re-indents every continuation row, so the space goes back in and the
    repeated indent comes out — otherwise the markup would be read against
    text the note doesn't contain, and `*` next to a space is the one thing
    the inline regex judges by its neighbours. A word too long for a row is
    broken without eating a space, and the space put back at that seam is the
    one place the reconstruction differs from the line. It falls inside a
    single unbroken word, so it almost never changes what pairs: over the
    vault, 3 lines of 68,331 render differently wrapped than unwrapped, all of
    them a long path or a run of asterisks in a pane under 40 columns."""
    first = texts[0]
    indent = first[:len(first) - len(first.lstrip())]
    out = [first]
    spans = [(0, 0)]
    pos = len(first)
    for t in texts[1:]:
        pad = len(indent) if indent and t.startswith(indent) else 0
        out.append(" ")
        spans.append((pos + 1, pad))
        out.append(t[pad:])
        pos += 1 + len(t) - pad
    return ("".join(out), spans)


def row_md_states(rows, lo=0, hi=None):
    """Per-row markup state for wrapped `rows` of (text, src) pairs — a dict
    keyed by row index, covering [lo, hi). Each value is the row's slice of
    its source line's ``(attrs, drop, strike, header)`` arrays, or None for a
    row that is a whole source line on its own and can be parsed by itself.

    Every kind of markup — a code span, a `**bold**` run, a `~~strike~~`, a
    heading — is read over the whole source line and only then cut up per row,
    so a run split by word-wrap still renders on both sides of the split
    instead of leaving its markers on show. Rows carrying no marker character
    at all, the overwhelming majority, skip the join entirely.

    The rows of one source line are contiguous, so only the source lines
    overlapping the window are scanned: the window is widened to their
    boundaries and nothing outside is touched, which keeps the scroll hot path
    proportional to the visible rows rather than to the length of the note."""
    n = len(rows)
    hi = n if hi is None else min(hi, n)
    lo = max(0, min(lo, n))
    if lo >= hi:
        return {}
    while lo > 0 and rows[lo - 1][1] == rows[lo][1]:
        lo -= 1
    while hi < n and rows[hi][1] == rows[hi - 1][1]:
        hi += 1
    states = {}
    i = lo
    while i < hi:
        src = rows[i][1]
        j = i
        while j < n and rows[j][1] == src:
            j += 1
        # An unwrapped line needs no line-level pass — it IS the line — and a
        # line with no marker character on it has nothing to read.
        if j - i > 1 and any(_MD_MARKERS.search(rows[k][0])
                             for k in range(i, j)):
            texts = [rows[k][0] for k in range(i, j)]
            line, spans = _rejoin_wrapped(texts)
            attrs, drop, strike, header = _md_line_arrays(line)
            for k, (off, pad) in zip(range(i, j), spans):
                end = off + len(texts[k - i]) - pad
                # The indent a continuation row was given back isn't in the
                # source line; it takes the attribute of the text it precedes,
                # so a run spanning the wrap paints across it.
                lead = attrs[off] if off < end else 0
                states[k] = ([lead] * pad + attrs[off:end],
                             [False] * pad + drop[off:end],
                             [False] * pad + strike[off:end],
                             header)
        else:
            for k in range(i, j):
                states[k] = None
        i = j
    return states


def _hit_runs(runs, hi):
    """`runs` re-cut so the search hits in them carry the hit attribute.

    A hit wins over the markdown attribute wherever the two overlap, so a run
    is split at every span edge that falls inside it, and a span that straddles
    two runs colors the part of each that it covers — it keeps the markdown
    only in the sense that both halves stay separate writes.

    Matched against the logical (marker-stripped) text, which is what the
    reader sees, so a hit inside **bold** or a `# Heading` is found where it
    looks like it is.

    Runs and spans are both in logical order and match_spans returns spans
    leftmost-first and non-overlapping, which is what lets this walk the two
    lists once between them. Overlapping spans would need the later one to
    repaint characters the earlier one already emitted."""
    spans = match_spans("".join([r[0] for r in runs]), hi.tokens, hi.field)
    if not spans:
        return runs
    out = []
    pos = 0                      # logical offset where the current run starts
    si = 0
    for text, attr, struck in runs:
        end = pos + len(text)
        cut = pos                # logical offset of the first char not emitted
        while si < len(spans) and spans[si][0] < end:
            s, e, tok = spans[si]
            hot = hi.attr_for(si, tok)
            s, e = max(s, pos), min(e, end)
            if s > cut:
                out.append((text[cut - pos:s - pos], attr, struck))
            if e > s:
                out.append((text[s - pos:e - pos], hot, struck))
            cut = e
            if spans[si][1] <= end:
                si += 1
            else:
                break            # this span runs on into the next run
        if cut < end:
            out.append((text[cut - pos:], attr, struck))
        pos = end
    return out


def draw_markdown_line(stdscr, y, x, raw, max_w, base_attr, hi, md_state=None):
    """Like draw_line_highlighted but renders inline markdown; search hits
    still win, overriding the markdown attribute on the matched run.
    `md_state` is this row's slice of the markup read across its whole source
    line, from row_md_states; None treats `raw` as a complete line."""
    runs = _md_runs(raw, base_attr, md_state)
    if hi and hi.tokens:
        runs = _hit_runs(runs, hi)
    col, rem = x, max_w
    for text, attr, struck in runs:
        if rem <= 0:
            return
        if struck:
            text = "".join([c + MD_STRIKE for c in text])
        addnstr_w(stdscr, y, col, text, rem, attr)
        # The width of the whole run, clipped or not: a run that overruns the
        # pane leaves rem <= 0 and ends the line, which is what clipping means.
        w = disp_width(text)
        col += w
        rem -= w


# ----------------------------
# List navigation (shared by the main list, tags view, and history view)
# ----------------------------

# Sentinel nav_delta result: G — jump to the last item. (gg is a chord and
# stays decoded per surface; only the resulting jump-to-top is trivial.)
NAV_BOTTOM = "bottom"

# Sentinel nav_delta result: h/m/l — jump within the visible page. The target
# depends on the scroll window, which nav_delta can't see, so surfaces resolve
# it through screen_target().
NAV_SCREEN = "screen"

# The vim-style within-page jumps: high / middle / low.
SCREEN_KEYS = {ord("h"), ord("m"), ord("l")}

# Every key nav_delta understands; surfaces gate their nav branch on this.
NAV_KEYS = {ord("j"), ord("k"), ord("G"),
            curses.KEY_DOWN, curses.KEY_UP,
            4, 21, 6, 2} | SCREEN_KEYS   # Ctrl-d, Ctrl-u, Ctrl-f, Ctrl-b


def typed_char_getch(getch, k):
    """The text a printable keypress contributes to an input field, or None if
    `k` isn't printable. getch() delivers a multibyte UTF-8 character one byte
    at a time, so a lead byte (0xC0..0xF7) pulls its continuation bytes and the
    whole codepoint is decoded — that's what lets Arabic, accents and emoji be
    typed into the search / tag / schedule fields. `getch` is a zero-arg
    callable so EditBuffer (and tests) can supply input without a screen."""
    if 32 <= k <= 126:
        return chr(k)
    if 0xC0 <= k <= 0xF7:
        extra = 1 + (k >= 0xE0) + (k >= 0xF0)   # bytes that follow the lead
        buf = bytes([k] + [getch() & 0xFF for _ in range(extra)])
        try:
            return buf.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


def word_boundary(s, pos, forward):
    """Index of the next word boundary from `pos` in `s`, readline-style: skip
    any run of whitespace, then a run of word characters. `forward` scans right,
    otherwise left. Used by Ctrl-W (delete previous word) and, later, the
    Alt-b / Alt-f word motions."""
    i = pos
    if forward:
        n = len(s)
        while i < n and s[i].isspace():
            i += 1
        while i < n and not s[i].isspace():
            i += 1
    else:
        while i > 0 and s[i - 1].isspace():
            i -= 1
        while i > 0 and not s[i - 1].isspace():
            i -= 1
    return i


class EditBuffer:
    """One readline-style single-line text field for every input in the app —
    the note search, the modal views' "/" filter, and the tag / schedule
    prompts — so editing behaves identically everywhere and a new input is a
    few lines, not a re-implementation.

    State is `text` plus an insertion cursor `pos`. handle_key(k, getch, peek)
    consumes one keypress and returns:
      "submit"   Enter
      "cancel"   bare ESC (no Meta follow-up)
      "changed"  text mutated (callers re-filter / reset their list)
      "moved"    only the cursor moved
      None       key not ours (caller decides: nav, mode keys, ...)

    `getch` is a zero-arg callable supplying the bytes after a UTF-8 lead;
    `peek` (defaults to getch) supplies the ESC follow-up byte and should
    return -1 when nothing is pending — curses callers wrap a short
    timeout around stdscr.getch, tests feed lists. Curses-free by design."""

    def __init__(self, text=""):
        self.text = text
        self.pos = len(text)

    def handle_key(self, k, getch, peek=None):
        q, p = self.text, self.pos

        if k == 27:  # ESC — bare ESC cancels; ESC+letter is a Meta (Alt) chord.
            nxt = (peek or getch)()
            if nxt in (ord("b"), ord("B")):        # Alt-b — back one word
                self.pos = word_boundary(q, p, forward=False)
                return "moved"
            if nxt in (ord("f"), ord("F")):        # Alt-f — forward one word
                self.pos = word_boundary(q, p, forward=True)
                return "moved"
            if nxt in (ord("d"), ord("D")):        # Alt-d — delete word ahead
                end = word_boundary(q, p, forward=True)
                if end > p:
                    self.text = q[:p] + q[end:]
                    return "changed"
                return "moved"
            if nxt in (curses.KEY_BACKSPACE, 127, 8):  # Alt-⌫ — delete word back
                start = word_boundary(q, p, forward=False)
                if start < p:
                    self.text = q[:start] + q[p:]
                    self.pos = start
                    return "changed"
                return "moved"
            # Nothing followed (-1) = bare ESC. A stray non-Meta key is
            # dropped; ESC's cancel takes precedence.
            return "cancel"

        if k in (10, 13):
            return "submit"

        if k in (curses.KEY_LEFT, 2):              # ← / Ctrl-b
            self.pos = max(0, p - 1)
            return "moved"
        if k in (curses.KEY_RIGHT, 6):             # → / Ctrl-f
            self.pos = min(len(q), p + 1)
            return "moved"
        if k in (curses.KEY_HOME, 1):              # Home / Ctrl-a
            self.pos = 0
            return "moved"
        if k in (curses.KEY_END, 5):               # End / Ctrl-e
            self.pos = len(q)
            return "moved"

        if k in (curses.KEY_BACKSPACE, 127, 8):    # ⌫ — delete char before cursor
            if p > 0:
                self.text = q[:p - 1] + q[p:]
                self.pos = p - 1
                return "changed"
            return "moved"
        if k == 4:                                 # Ctrl-d — delete char under cursor
            if p < len(q):
                self.text = q[:p] + q[p + 1:]
                return "changed"
            return "moved"
        if k == 23:                                # Ctrl-w — delete word back
            start = word_boundary(q, p, forward=False)
            if start < p:
                self.text = q[:start] + q[p:]
                self.pos = start
                return "changed"
            return "moved"
        if k == 21:                                # Ctrl-u — delete to line start
            if p > 0:
                self.text = q[p:]
                self.pos = 0
                return "changed"
            return "moved"
        if k == 11:                                # Ctrl-k — delete to line end
            if p < len(q):
                self.text = q[:p]
                return "changed"
            return "moved"

        ch = typed_char_getch(getch, k)
        if ch:
            self.text = q[:p] + ch + q[p:]
            self.pos = p + len(ch)
            return "changed"
        return None


def filter_indices(items, match, q):
    """Positions in `items` whose element matches the lowercased query — the
    index map behind every "/" list filter, so a filtered cursor position
    can always be traced back to the original item. Empty query = identity."""
    ql = q.lower()
    if not ql:
        return list(range(len(items)))
    return [i for i, it in enumerate(items) if match(it, ql)]


def preview_geometry(w):
    """Split a terminal w columns wide into (show_preview, list_w, mid,
    preview_w). Shared by the drawing code and the scroll keys so both agree
    on how wide the preview pane is."""
    if (w - w // 2 - 5) >= MIN_PREVIEW_W:
        list_w = min(w // 2 - 2, LIST_MAX_W)
        mid = list_w + 2
        # Preview runs from mid+1 to the last column (w-1): no right margin,
        # mirroring the list starting flush at column 0 on the left.
        return True, list_w, mid, w - (mid + 1)
    return False, w - 1, None, 0


def wrap_to_width(line, width):
    """Greedy word wrap into rows at most `width` COLUMNS wide, continuation
    rows keeping the line's indentation. Measured with disp_width, the same
    ruler the drawing code uses — textwrap counts characters, so one "→" (an
    East-Asian-Ambiguous glyph, two columns here) would push a row past the
    pane and cost it its last character. A word too long for a row is broken.

    The candidate's width is accumulated from the word widths rather than
    re-measured: disp_width sums char_width over every character, so
    disp_width(cur + " " + word) is always disp_width(cur) + 1 +
    disp_width(word), and re-walking the whole prefix per word made long
    lines quadratic — seconds to preview a note with one huge line.

    disp_width's own ASCII fast path is inlined at the three points this loop
    measures, because the call was the cost: an ASCII word's width IS its
    length, and this is the busiest loop in the program. A realigned table row
    is mostly padding, and `split(" ")` hands one empty word per padding
    column, so a table-heavy note pays this loop hundreds of times per line."""
    indent = line[:len(line) - len(line.lstrip())]
    avail = width - (len(indent) if indent.isascii() else disp_width(indent))
    if avail < 1:
        indent, avail = "", width
    rows, cur, cur_w = [], "", 0
    for word in line[len(indent):].split(" "):
        word_w = len(word) if word.isascii() else disp_width(word)
        cand_w = word_w if not cur else cur_w + 1 + word_w
        if cand_w <= avail:
            cur = word if not cur else cur + " " + word
            cur_w = cand_w
            continue
        if cur:
            rows.append(cur)
            cur, cur_w = "", 0
        while word_w > avail:
            head = (word[:avail] if word.isascii()
                    else clip_to_width(word, avail))
            if not head:
                break
            rows.append(head)
            word = word[len(head):]
            word_w = len(word) if word.isascii() else disp_width(word)
        cur, cur_w = word, word_w
    rows.append(cur)
    return [indent + r for r in rows]


# Wrapped rows for the notes most recently previewed, keyed by the text and
# the pane width. Every keypress redraws the preview, and PgDn measures it a
# second time to clamp the scroll; wrapping a long note on each of those is
# what made scrolling lag. The rows are computed when you land on a note and
# reused until the note, its text, or the pane width changes. Callers must
# treat the list as read-only.
_PREVIEW_ROWS = collections.OrderedDict()
# Deep enough that j/k backtracking over the last screenfuls never re-pays a
# cold wrap (a big note can cost hundreds of ms to wrap the first time).
_PREVIEW_ROWS_MAX = 32


def wrap_preview_rows(lines, width):
    """Source lines as the rows a preview pane draws: tabs expanded, then
    wrapped to `width` when the `preview_wrap` config is on (the default) and
    left to clip at the pane edge when it is off.

    Each row is (text, src_i, last) — the index of the line it came from, and
    whether it is that line's final row. Carrying the index rather than a
    finished string is what lets every preview keep its own painting while
    sharing one wrap: the history diff maps src_i to its +/- color so a
    wrapped line stays green across continuations, and the tag pane uses
    `last` to park a note's date after its final row. This is the single
    place that consults preview_wrap; previews that wrap by hand drift out of
    step with it, which is exactly how the history diff lost wrapping."""
    wrap = width > 0 and config_bool("preview_wrap", True)
    out = []
    for i, line in enumerate(lines):
        line = line.expandtabs(4)
        parts = (wrap_to_width(line, width)
                 if wrap and disp_width(line) > width else [line])
        out.extend((p, i, j == len(parts) - 1) for j, p in enumerate(parts))
    return out


class PreviewRows:
    """Per-view wrap cache for the modal previews (history diff, tag notes,
    backlink hits). `source(key)` yields the lines for a selection; rows()
    wraps them and holds the result until the selection or the pane width
    changes — every keypress redraws the pane and PgDn measures it again, so
    re-wrapping per call is what made the notes preview lag before it was
    memoized. Callers must treat the returned list as read-only.

    The notes pane keeps its own global cache (_PREVIEW_ROWS) instead: it is
    keyed by note text rather than by a selection index, so it survives moving
    away from a note and back."""

    def __init__(self, source):
        self._source = source
        self._key = self._width = self._rows = None

    def rows(self, key, width):
        if self._rows is not None and (self._key, self._width) == (key, width):
            return self._rows
        self._key, self._width = key, width
        self._rows = wrap_preview_rows(self._source(key), width)
        return self._rows

    def count(self, key):
        # PgDn clamps against drawn rows. Before the pane has drawn at this
        # key there is no width to wrap to, so fall back to the source count.
        if self._rows is not None and self._key == key:
            return len(self._rows)
        return len(self._source(key))

    def invalidate(self):
        self._key = self._width = self._rows = None


# --- \tr for the preview ------------------------------------------------------
# vim-table-mode realigns the table under the cursor so every row's pipes stand
# in the same columns; notes written raggedly (cells edited, rows appended) read
# as a jagged mess in the preview. The pane draws the realigned shape instead —
# display-only, exactly like the markdown styling: the file is never rewritten.

_TABLE_ROW = re.compile(r"^(\s*)\|(.*)\|\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")          # \| is an escaped pipe, not a wall
_DELIM_CELL = re.compile(r":?(-+):?$")


def _cell_logical(s):
    """A table cell as it will DRAW under markdown rendering — emphasis
    markers dropped, content kept. Columns are measured on this rather than on
    the raw text so `**bold**` doesn't pad its column four spaces wider than
    what actually appears, which would tilt every wall after it. Mirrors the
    inline branch of _md_entries (a fragment can't be a # heading)."""
    if not _MD_MARKERS.search(s):     # most cells are plain text: nothing to drop
        return s
    pos, out = 0, []
    for mt in _md_inline_pattern().finditer(s):
        out.append(s[pos:mt.start()])
        g, m = mt.lastgroup, mt.group()
        out.append(m[3:-3] if g == "bi" else
                   m[2:-2] if g in ("b", "bu", "s") else
                   m[1:-1])
        pos = mt.end()
    out.append(s[pos:])
    return "".join(out)


def align_table_lines(lines, logical=True):
    """Source lines with every pipe-table block redrawn column-aligned.

    A block is a maximal run of 2+ lines that each strip to `|…|`; within it,
    cells are padded so each column is as wide as its widest cell (measured in
    display columns — CJK counts two), a GFM delimiter row (`|---|:-:|`) is
    rebuilt to those widths with its colons kept, and each line's leading
    indent survives. Ragged rows keep their own column count. Returns the list
    unchanged when nothing qualifies."""
    out = list(lines)
    i, n = 0, len(lines)
    while i < n:
        if _TABLE_ROW.match(lines[i]):
            j = i
            while j < n and _TABLE_ROW.match(lines[j]):
                j += 1
            if j - i >= 2:
                out[i:j] = _align_table_block(lines[i:j], logical)
            i = j
        else:
            i += 1
    return out


def _align_table_block(block, logical):
    """One `|…|` block, realigned; see align_table_lines."""
    rows, delims = [], set()
    for k, line in enumerate(block):
        m = _TABLE_ROW.match(line)
        cells = [c.strip() for c in _CELL_SPLIT.split(m.group(2))]
        rows.append((m.group(1), cells))
        if all(_DELIM_CELL.match(c) for c in cells):
            delims.add(k)

    if len(delims) == len(rows):          # all dashes and no header: not a table
        return block

    def dw(cell):
        return disp_width(_cell_logical(cell) if logical else cell)

    widths = {}
    for k, (_ind, cells) in enumerate(rows):
        if k not in delims:
            for c, cell in enumerate(cells):
                widths[c] = max(widths.get(c, 0), dw(cell))

    def padded(k, cell):
        return cell + " " * max(0, widths[k] - dw(cell))

    def dashes(k, cell):
        l, r = cell.startswith(":"), cell.endswith(":")
        w = max(widths.get(k, 0), len(cell))   # never shorter than written
        return ":" * l + "-" * max(1, w - int(l) - int(r)) + ":" * r

    out = []
    for k, (ind, cells) in enumerate(rows):
        if k in delims:
            cols = [dashes(c, cells[c]) if c < len(cells) else ""
                    for c in range(len(widths))]
        else:
            cols = [padded(c, cell) for c, cell in enumerate(cells)]
        out.append(ind + "|" + "|".join(f" {c} " for c in cols) + "|")
    return out


def preview_source_rows(text, width):
    """A note's text as (row, source line index) pairs — the rows the preview
    pane draws, each tagged with the line of `text` it came from. With
    `preview_wrap` on (the default) a line wider than the pane continues on the
    next row, keeping its indentation; with it off each source line is one row
    and the overflow is clipped at the pane edge.

    The source index is what lets a position on screen be turned back into a
    position in the note — which row 12 of a wrapped preview can't say on its
    own, and which is how opening in Vim lands on the right line.

    Memoized per (text, width) — see _PREVIEW_ROWS. The returned list is
    shared with the cache: read it, never mutate it."""
    wrap = width > 0 and config_bool("preview_wrap", True)

    # hash() over the note body is O(1) after CPython caches it on the str,
    # which the note dict holds for as long as the note is loaded. Compare the
    # text as well, so a hash collision serves the wrong note's rows. The
    # no-wrap rows are width-independent; key them as width 0.
    key = (hash(text), len(text), width if wrap else 0)
    hit = _PREVIEW_ROWS.get(key)
    if hit is not None and hit[0] == text:
        _PREVIEW_ROWS.move_to_end(key)
        return hit[1]

    # Shares wrap_preview_rows with the modal previews so one config knob and
    # one wrap rule serve every pane; the `last` flag is for the panes that
    # park something after a line's final row, which this one doesn't.
    lines = text.split("\n")
    if config_bool("preview_align_tables", True):
        # \tr before wrapping: realigned walls only stay put if the padding is
        # in place while the wrap measures the line. Alignment depends on the
        # text and config alone, never on width, so the cache key below holds.
        lines = align_table_lines(lines, config_bool("render_markdown", True))
    rows = [(r[0], r[1]) for r in wrap_preview_rows(lines,
                                                    width if wrap else 0)]
    _PREVIEW_ROWS[key] = (text, rows)
    if len(_PREVIEW_ROWS) > _PREVIEW_ROWS_MAX:
        _PREVIEW_ROWS.popitem(last=False)
    return rows


PREVIEW_TAGS_DEFAULT = "always"


def preview_tag_row(note, tokens, state):
    """The note's tags as a row to prepend to the preview when the query
    matched one of them, else None.

    Tags live in the frontmatter, which never reaches `content` — so a note
    that ranked purely on a tag arrived as a result with nothing on screen
    explaining why ("Welcome to Nottingham" for a `notoj` query). This is that
    explanation, in the pane you're already looking at.

    `preview_tags`: always (default), narrow — only when the list panel is too
    tight to be showing its tags column, so the row appears exactly when the
    other copy of the tags has gone — or never."""
    if note is None or not tokens:
        return None
    mode = (config_get("preview_tags", PREVIEW_TAGS_DEFAULT)
            or PREVIEW_TAGS_DEFAULT).strip().lower()
    if mode == "never" or (mode == "narrow" and state.get("_tags_col_shown")):
        return None
    tg = tags(note)
    if not tg:
        return None
    # Written as #hashtags, the way the tag prompt and the tags view show
    # them, so the row reads as tags rather than as a line of the note.
    row = " ".join("#" + t for t in tg.split())
    lc = row.lower()
    return row if any(tok in lc for tok in tokens) else None


def preview_rows(note, tokens, width, state):
    """The preview pane's rows as (text, source line) pairs, the tag row (if
    any) first with a source of None — it isn't in the note's text, so nothing
    downstream should try to map it back there. One definition shared by the
    drawing, the scroll clamp and the match list, so all three agree on what
    row 0 is."""
    if note is None:
        return []
    body = preview_source_rows(content(note), width)
    tg = preview_tag_row(note, tokens, state)
    if not tg:
        return body      # the cached list itself: read it, never mutate it
    return [(r[0], None) for r in wrap_preview_rows([tg], width)] + list(body)


def selection_col_offset(line, col):
    """Char index of display column `col` in `line` — the same ruler the
    drawing and wrapping use, so wide glyphs count two columns. Reuses
    clip_to_width: truncating to `col` columns keeps exactly the characters
    left of that column."""
    if col <= 0:
        return 0
    return len(clip_to_width(line, col))


def selection_text(rows, r1, c1, r2, c2):
    """The text a drag over preview `rows` selects.

    Rows are (text, source line index) pairs as preview_rows produces; r/c
    are 0-based pane-relative row and column bounds (any corner order). Rows
    sharing one source line are ONE wrapped note line, so their pieces are
    unwrapped — stripped and joined with single spaces — while crossing into
    a new source line emits a newline. The tag row's source is None and is
    copied literally like any other line."""
    if not rows:
        return ""
    if r1 > r2:                 # normalize rows; each edge keeps its own
        r1, r2, c1, c2 = r2, r1, c2, c1   # corner column (leftward drags)
    r1 = max(0, min(r1, len(rows) - 1))
    r2 = max(0, min(r2, len(rows) - 1))

    groups = []          # one string per source line spanned
    parts = []           # row pieces of the current source line
    cur_src = object()   # never equal to None or any int
    for r in range(r1, r2 + 1):
        text, src = rows[r]
        w_full = disp_width(text)
        if r == r1 == r2:
            a, b = min(c1, c2), max(c1, c2) + 1
        elif r == r1:
            a, b = c1, w_full
        elif r == r2:
            a, b = 0, c2 + 1
        else:
            a, b = 0, w_full
        a, b = max(a, 0), min(b, w_full)
        piece = (text[selection_col_offset(text, a):
                      selection_col_offset(text, b)] if b > a else "").strip()
        if src != cur_src:
            if parts:
                groups.append(" ".join(p for p in parts if p))
            parts = []
            cur_src = src
        parts.append(piece)
    if parts:
        groups.append(" ".join(p for p in parts if p))
    return "\n".join(groups)


def _md_marker_runs(line):
    """Every markup run in one whole SOURCE line, as ``(markers, cs, ce)``:
    the indices of the characters the preview drops for it, and the
    [cs, ce) range of the content they wrap. The same pairing _md_line_arrays
    draws with — a heading prefix, code spans, then emphasis over the line
    with code blanked out — so what this calls a run is what the reader saw
    styled as one."""
    m = MD_HEADER.match(line)
    if m:
        return [(tuple(range(m.start(2))), m.start(2), len(line))]
    runs = []
    delims = sorted(_code_delims(line))
    masked = ["\0" if c == "`" else c for c in line]
    for a, b in zip(delims[0::2], delims[1::2]):
        runs.append(((a, b), a + 1, b))
        for k in range(a + 1, b):
            masked[k] = "\0"
    for mt in _md_inline_pattern().finditer("".join(masked)):
        w = _MD_MARKER_WIDTH[mt.lastgroup]
        s, e = mt.start(), mt.end()
        runs.append((tuple(range(s, s + w)) + tuple(range(e - w, e)),
                     s + w, e - w))
    return runs


def _md_copy_slice(line, lo, hi, drop):
    """line[lo..hi] as markdown: the characters drawn there, plus the markers
    of every run whose content lies wholly inside the selection — including
    an opener just before `lo` or a closer just after `hi`. A run the
    selection only cuts into loses its markers, so a part-selection never
    carries an unpaired `**`."""
    keep = set()
    for markers, cs, ce in _md_marker_runs(line):
        if lo <= cs and ce - 1 <= hi:
            keep.update(markers)
    first = min([lo] + [k for k in keep if k < lo])
    last = max([hi] + [k for k in keep if k > hi])
    return "".join(line[k] for k in range(first, last + 1)
                   if k in keep or (lo <= k <= hi and not drop[k]))


def selection_markdown(rows, r1, c1, r2, c2):
    """The text a drag over rendered preview `rows` selects, as markdown —
    selection_copy=markdown. Takes the same arguments as selection_text, but
    `rows` must be every preview row with r/c indexing into them, because a
    wrapped source line can start above the visible window and its markers
    pair over the whole line.

    Screen columns are walked over what the preview draws (markers dropped),
    so the drag picks exactly the characters the band covers; each source
    line then gives back its selected stretch with the markers of runs the
    selection wholly covers (see _md_copy_slice). The tag row (src None) is
    drawn literally and copied literally."""
    if not rows:
        return ""
    if r1 > r2:
        r1, r2, c1, c2 = r2, r1, c2, c1
    r1 = max(0, min(r1, len(rows) - 1))
    r2 = max(0, min(r2, len(rows) - 1))

    groups = []    # [line, drop, lo, hi] per source line spanned, in order
    r = r1
    while r <= r2:
        src = rows[r][1]
        g0 = r
        while g0 > 0 and src is not None and rows[g0 - 1][1] == src:
            g0 -= 1
        g1 = r + 1
        while g1 < len(rows) and src is not None and rows[g1][1] == src:
            g1 += 1
        texts = [rows[k][0] for k in range(g0, g1)]
        if len(texts) == 1:
            line, spans = texts[0], [(0, 0)]
        else:
            line, spans = _rejoin_wrapped(texts)
        drop = (_md_line_arrays(line)[1] if src is not None
                else [False] * len(line))
        lo = hi = None
        for k in range(max(g0, r1), min(g1, r2 + 1)):
            text = rows[k][0]
            off, pad = spans[k - g0]
            if k == r1 == r2:
                a, b = min(c1, c2), max(c1, c2) + 1
            elif k == r1:
                a, b = c1, 1 << 30
            elif k == r2:
                a, b = 0, c2 + 1
            else:
                a, b = 0, 1 << 30
            col = 0
            for t, ch in enumerate(text):
                idx = off + t - pad if t >= pad else None
                if idx is not None and drop[idx]:
                    continue                  # a marker: no cell on screen
                if a <= col < b and idx is not None:
                    lo = idx if lo is None else min(lo, idx)
                    hi = idx if hi is None else max(hi, idx)
                col += char_width(ch)
        groups.append(_md_copy_slice(line, lo, hi, drop).strip()
                      if lo is not None else "")
        r = g1
    return "\n".join(groups)


CLIPBOARD_TOOLS = (("wl-copy", ("wl-copy",)),
                   ("xclip", ("xclip", "-silent", "-selection", "clipboard")),
                   ("xsel", ("xsel", "--clipboard", "--input")),
                   ("pbcopy", ("pbcopy",)))


def copy_to_clipboard(text):
    """Hand `text` to whatever clipboard exists: the first installed native
    tool first (wl-copy/xclip/xsel/pbcopy), then OSC 52 as a fallback for
    SSH or headless environments where no local tool exists.  Returns the
    tool's name, "terminal", or None."""
    if not text:
        return None
    for name, argv in CLIPBOARD_TOOLS:
        if shutil.which(name):
            try:
                p = subprocess.run(argv, input=text.encode("utf-8"),
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                if p.returncode == 0:
                    return name
            except OSError:
                continue
    if config_bool("osc52", True):
        try:
            seq = ("\033]52;c;%s\033\\"
                   % base64.b64encode(text.encode("utf-8")).decode())
            fd = os.open("/dev/tty", os.O_WRONLY | os.O_NOCTTY)
            try:
                os.write(fd, seq.encode("utf-8"))
            finally:
                os.close(fd)
            return "terminal"
        except (OSError, ValueError):
            pass
    return None


def _enable_mouse_select():
    """Turn on mouse reporting for drag-select, per config.

    Two layers: ncurses gets button events plus REPORT_MOUSE_POSITION (so its
    filter passes motion through), and _drag_motion(True) then asks the
    terminal directly for mode-1002 drag motion — ncurses' own knob is
    all-motion 1003, which some tmux/SSH chains don't forward, and pure
    hover noise it brings is skipped at the loop anyway. Returns True if
    events will arrive as KEY_MOUSE.

    With mouse_scroll on, the wheel buttons (4 and 5) join the mask too, so a
    trackpad or wheel scroll arrives as KEY_MOUSE and mouse_wheel_event sends
    it to whichever pane the pointer is over."""
    select = config_bool("preview_select", True)
    wheel = config_bool("mouse_scroll", True)
    if not (select or wheel):
        return False
    mm = getattr(curses, "mousemask", None)
    if mm is None or not hasattr(curses, "KEY_MOUSE"):
        return False
    mask = 0
    if select:
        mask |= (getattr(curses, "BUTTON1_PRESSED", 0)
                 | getattr(curses, "BUTTON1_RELEASED", 0)
                 | getattr(curses, "BUTTON_SHIFT", 0)
                 | getattr(curses, "REPORT_MOUSE_POSITION", 0))
    if wheel:
        mask |= _wheel_bits()[0] | _wheel_bits()[1]
    if not mask:
        return False
    try:
        ok = bool(mm(mask))
    except curses.error:
        return False
    # No click wait: with ncurses' default 166 ms click interval, a press
    # followed by drag motion inside that window never arrives as
    # BUTTON1_PRESSED (seen in Apple Terminal), so the drag never starts and
    # the band and copy are lost. notoj tells clicks from drags itself.
    try:
        curses.mouseinterval(0)
    except (curses.error, AttributeError):
        pass
    return ok


WHEEL_LIST_STEP = 1      # list rows one wheel/trackpad tick scrolls
WHEEL_PREVIEW_STEP = 2   # preview rows one wheel/trackpad tick scrolls


def _wheel_bits():
    """(up, down) bstate bits for a wheel tick: ncurses reports scroll-up as
    button 4 and scroll-down as button 5. Either is 0 on a curses build that
    lacks it (BUTTON5 needs the ncurses 6 mouse ABI)."""
    return (getattr(curses, "BUTTON4_PRESSED", 0),
            getattr(curses, "BUTTON5_PRESSED", 0))


def mouse_wheel_event(state, ev, filtered, w, h):
    """Scroll the pane under the pointer for one wheel/trackpad KEY_MOUSE
    event. Returns False if `ev` isn't a wheel tick, so the caller passes it
    on to drag-select.

    Over the preview (x past the divider) the note scrolls, clamped to its
    end as PgDn is. Over the list, or anywhere when the preview is hidden, the
    list's viewport scrolls and the selected note stays put; it moves only
    when it would leave the screen, onto the nearest visible row, and then
    the preview starts again from the top as it does for j/k. A tick during a
    live drag is swallowed, so the band stays where the text was."""
    _, ex, ey, _, bstate = ev
    up, down = _wheel_bits()
    if up and bstate & up:
        d = -1
    elif down and bstate & down:
        d = 1
    else:
        return False
    if state.get("_sel") is not None:
        return True
    show, list_w, mid, pw = preview_geometry(w)
    if show and ex > mid:
        cur = state["cur"]
        note = filtered[cur] if 0 <= cur < len(filtered) else None
        step = d * WHEEL_PREVIEW_STEP
        state["p_scroll"] = max(0, min(preview_max_scroll(note, state, w, h),
                                       state["p_scroll"] + step))
        return True
    page = max(1, h - 2)
    n = len(filtered)
    state["off"] = max(0, min(state["off"] + d * WHEEL_LIST_STEP,
                              max(0, n - page)))
    old = state["cur"]
    state["cur"] = max(state["off"], min(old, state["off"] + page - 1))
    state["cur"] = max(0, min(state["cur"], max(0, n - 1)))
    if state["cur"] != old:
        state["p_scroll"] = 0
    return True


def paint_selection(stdscr, sel, mid, pw, h):
    """The live drag band over the finished preview cells.

    chgat is attribute-only — no cell text moves — so painting it every
    frame during a drag is as cheap as any other repaint. Clamped to the
    pane; rows outside the body (1..h-2) are ignored."""
    (y1, x1), (y2, x2) = sorted((sel["a"], sel["b"]))
    attr = selection_attr()
    for y in range(max(y1, 1), min(y2, h - 2) + 1):
        a = x1 if y == y1 else mid + 1
        b = x2 + 1 if y == y2 else mid + pw + 1
        a, b = max(a, mid + 1), min(b, mid + pw + 1)
        if b > a:
            try:
                stdscr.chgat(y, a, b - a, attr)
            except curses.error:
                pass


def mouse_select_event(state, ev, note, tokens, w, h):
    """Fold one KEY_MOUSE event into the drag-select state.

    State transitions are edge-driven, keyed off whether a drag is already
    live rather than off any single event's bits — several encoders deliver
    drag motion with the button-press bit set beside REPORT_MOUSE_POSITION,
    and honoring that bit mid-drag re-anchors the selection every wiggle
    (the band pinned to one cell; releases copied one character).

    A press inside the preview anchors when no drag is live (presses on the
    list stay untouched); while live, any further event moves the free edge;
    a release extracts and copies. Returns (message, repaint): repaint False
    means nothing on screen changed (hover noise with no selection live),
    letting the loop skip its draw instead of redrawing on every wiggle.
    `ev` is what curses.getmouse() returns: (id, x, y, z, bstate)."""
    _, ex, ey, _, bstate = ev
    press = getattr(curses, "BUTTON1_PRESSED", 0)
    rel = getattr(curses, "BUTTON1_RELEASED", 0)
    show, list_w, mid, pw = preview_geometry(w)

    sel = state.get("_sel")

    # Release ends a drag before anything else can look at the event.
    if sel is not None and bstate & rel:
        state["_sel"] = None
        ay, ax = sel["a"]
        if (ay, ax) == (ey, ex):
            return None, True         # a plain click selects nothing
        rows_all = preview_rows(note, tokens, pw, state)
        start = state["p_scroll"]
        end = start + (h - 2)
        window = rows_all[start:end]
        render_md = config_bool("render_markdown", True)
        if render_md and selection_copy() == "markdown" and window:
            # Rows stay clamped to the visible window, as selection_text
            # clamps them; only the markup pairing reads past its edges.
            last = start + len(window) - 1
            clamp = lambda y: max(start, min(start + y - 1, last))
            text = selection_markdown(rows_all,
                                      clamp(ay), ax - (mid + 1),
                                      clamp(ey), ex - (mid + 1))
        else:
            if render_md:
                # Columns on screen index the text as DRAWN, markers dropped
                # (`**`, backticks, a heading's `# `). Slicing the raw row by
                # them copied the markers and lost as many characters off the
                # end, so read each row the way the preview paints it: the
                # same line-level markup states, so a run split by wrap drops
                # its markers on both rows. The tag row (src None) is drawn
                # literally.
                states = row_md_states(rows_all, start, end)
                window = [(_md_logical(t, states.get(start + i))
                           if src is not None else t, src)
                          for i, (t, src) in enumerate(window)]
            text = selection_text(window,
                                  ay - 1, ax - (mid + 1),
                                  ey - 1, ex - (mid + 1))
        if not text.strip():
            return None, True         # a blank drag: nothing to say
        how = copy_to_clipboard(text)
        if how is None:
            return ("no clipboard found"
                    " (installed none of wl-copy/xclip/xsel/pbcopy)"), True
        n = text.count("\n") + 1
        return ("copied %d line%s via %s" % (n, "" if n == 1 else "s",
                                             how)), True

    # Press starts a drag only when none is live.
    if bstate & press and sel is None:
        state["_sel"] = {"a": (ey, ex), "b": (ey, ex)} \
            if show and ex > mid else None
        return None, True

    # While live, every further event drags — however its bits describe it.
    if sel is not None:
        sel["b"] = (ey, ex)           # the band follows the cursor live
        return None, True

    return None, False


def preview_scroll_step(page_h):
    """Lines PgDn/PgUp move a preview pane, from the `preview_scroll` config:
    "page" (default) scrolls a full pane height; a positive integer scrolls
    that many lines. One knob for every preview — notes body, history diff,
    tag / backlink previews.

    Modifiers on the keypress scale the step down: Shift halves it (a smaller
    interval), Ctrl or Alt makes it one line (linewise).  See _page_key_info
    for the detection and preview_scroll_key / the modal_list scroll for the
    call sites."""
    v = (config_get("preview_scroll", "page") or "page").strip().lower()
    if v.isdigit() and int(v) > 0:
        return int(v)
    return max(1, page_h)


# Synthetic keycodes for modifier chords the running terminfo doesn't describe
# (screen*, linux console, putty, ...): _install_page_key_fallbacks binds the
# xterm-style byte sequences to codes here, and _page_key_info classifies from
# this table. ncurses allocates its own dynamic keycodes sequentially just
# above KEY_MAX (511) and real-world counts stay far below 2000, so these
# never collide.
_EXTRA_PAGE_KEYS = {}


def _page_key_binder():
    """A define_key(seq, code) callable operating on the ncurses instance the
    curses module is using, or None if it can't be reached.

    CPython's curses module has never exposed ncurses' define_key(), so this
    goes through ctypes — loading the very libncurses* mapped into this
    process (found via /proc/self/maps), which shares the parser state the
    running session reads getch() from. Any failure returns None and the
    caller simply skips the fallback."""
    try:
        with open("/proc/self/maps", "r", encoding="utf-8") as f:
            for line in f:
                if "libncurses" not in line:
                    continue
                path = line.split()[-1]
                if not path.startswith("/"):
                    continue
                lib = ctypes.CDLL(path)
                fn = getattr(lib, "define_key", None)
                if fn is not None:
                    fn.argtypes = [ctypes.c_char_p, ctypes.c_int]
                    fn.restype = ctypes.c_int
                    return fn
    except (OSError, ValueError):
        pass
    return None


def _install_page_key_fallbacks():
    """Bind xterm-style modifier chords for TERMs whose terminfo lacks them.

    Most emulators still SEND \\E[6;3~ etc. for Alt+PgDn even when TERM is
    screen-256color or another entry without the extended caps — without this
    shim those chords reach the app as raw bytes and the leading ESC fires
    "step back" (clearing a search, leaving a view). Only caps missing from
    terminfo are bound, so entries that already define kNXT3 & co. are left
    untouched. Called once after curses setup; no-op where the binder or
    tigetstr is unavailable."""
    tigetstr = getattr(curses, "tigetstr", None)
    binder = _page_key_binder()
    if tigetstr is None or binder is None:
        return
    chords = (
        ("kNXT",  b"\x1b[6;2~", 1, "half"),      # Shift+PgDn
        ("kPRV",  b"\x1b[5;2~", -1, "half"),     # Shift+PgUp
        ("kNXT3", b"\x1b[6;3~", 1, "linewise"),  # Alt+PgDn
        ("kPRV3", b"\x1b[5;3~", -1, "linewise"), # Alt+PgUp
        ("kNXT5", b"\x1b[6;5~", 1, "linewise"),  # Ctrl+PgDn
        ("kPRV5", b"\x1b[5;5~", -1, "linewise"), # Ctrl+PgUp
    )
    code = 2000
    for cap, seq, d, mod in chords:
        try:
            if tigetstr(cap):
                continue          # terminfo already parses this chord
            if binder(seq, code) != 0:
                continue          # bind failed; leave the key unbound
            _EXTRA_PAGE_KEYS[code] = (d, mod)
        except (curses.error, OSError):
            pass
        code += 1


def _page_key_info(k):
    """Classify a PgDn/PgUp-family keypress as (dir, mod).

    dir is +1 (PgDn family), -1 (PgUp family) or 0 (not a page key); mod is
    None (plain), "half" (Shift involved) or "linewise" (Ctrl or Alt
    involved).  Plain keys are checked by keycode; modifier variants arrive
    under different keycodes per terminal, so they are identified from the
    ncurses keyname: the standard Shift names (KEY_SNEXT / KEY_SPREVIOUS) and
    the extended terminfo capabilities kNXT / kPRV with an optional xterm
    modifier digit (2=Shift 3=Alt 4=Shift+Alt 5=Ctrl 6=Shift+Ctrl 7=Ctrl+Alt)
    — e.g. Alt+PgDn on xterm-256color arrives as keyname b"kNXT3".  Keycodes
    for the extended caps are assigned dynamically, so the name is the only
    stable handle; codes bound by _install_page_key_fallbacks are classified
    from _EXTRA_PAGE_KEYS."""
    if k in _EXTRA_PAGE_KEYS:
        return _EXTRA_PAGE_KEYS[k]
    if k == curses.KEY_NPAGE:
        return (1, None)
    if k == curses.KEY_PPAGE:
        return (-1, None)
    snext = getattr(curses, "KEY_SNEXT", None)
    if snext is not None and k == snext:
        return (1, "half")
    sprev = getattr(curses, "KEY_SPREVIOUS", None)
    if sprev is not None and k == sprev:
        return (-1, "half")
    try:
        name = curses.keyname(k)
    except curses.error:
        return (0, None)
    if not name:
        return (0, None)
    n = name.upper()
    if n.startswith(b"KEY_"):
        n = n[4:]
    if n == b"SNEXT":
        return (1, "half")
    if n == b"SPREVIOUS":
        return (-1, "half")
    m = re.fullmatch(rb"K(NXT|PRV)([2-9])?", n)
    if m:
        # Bare kNXT/kPRV is modifier 2 (Shift); any Ctrl/Alt in the mix wins.
        mod = "half" if m.group(2) in (None, b"2") else "linewise"
        return (1 if m.group(1) == b"NXT" else -1, mod)
    return (0, None)


def _preview_scroll_step(mod, page_h):
    """The line step for a preview scroll given a _page_key_info modifier:
    plain -> the configured step; Shift -> half (min 1); Ctrl/Alt -> 1
    (linewise)."""
    base = preview_scroll_step(page_h)
    if mod == "half":
        return max(1, base // 2)
    if mod == "linewise":
        return 1
    return base


def preview_max_scroll(note, state, w, h):
    """Highest p_scroll that still shows content — the pane's row count minus
    one screenful, floored at 0. Shared by every PgDn on the notes list (search
    mode included) so the pane stops at the end of the note instead of
    scrolling into blank space. Counted in drawn rows, pane height h - 2, and
    it counts the tag row when there is one."""
    if note is None:
        return 0
    preview_w = preview_geometry(w)[3]
    rows = preview_rows(note, search_tokens(state.get("q", "")),
                        preview_w, state)
    return max(0, len(rows) - (h - 2))


def preview_scroll_key(k, state, note, w, h):
    """Apply a PgDn/PgUp keypress to state["p_scroll"], clamped to the note.
    True if the key was a page key (plain or with Shift/Ctrl/Alt) and was
    consumed.  Modifiers scale the step: Shift halves it, Ctrl or Alt makes it
    one line (linewise)."""
    d, mod = _page_key_info(k)
    if not d:
        return False
    step = _preview_scroll_step(mod, h - 2)
    if d > 0:
        state["p_scroll"] = min(preview_max_scroll(note, state, w, h),
                                state["p_scroll"] + step)
        return True
    state["p_scroll"] = max(0, state["p_scroll"] - step)
    return True


# One navigable search hit. `row`/`ord` place it on screen — the ordinal is
# what the renderers count matches by, so the entry the navigation is on and
# the run drawn in the focus color are the same run; row None means the hit
# isn't in the preview pane at all but in the list's tags column. `src`/
# `src_ord` place the same hit in the note's text (which a wrapped row can't
# give on its own), so opening in Vim lands on it; src is None for a hit that
# isn't in the body. `tag` names the tag a hit belongs to, for the hits that
# are tags — that's how they're located in the frontmatter.
Match = collections.namedtuple("Match", "row ord src src_ord tag")


# logical_rows results, keyed by the identity of the row list. Each entry holds
# the list itself, so its id can't be reused while the entry is alive.
_LOGICAL_ROWS = collections.OrderedDict()
_LOGICAL_ROWS_MAX = 8


def logical_rows(rows):
    """Each row's text with its markdown markers dropped, the way it is drawn.
    The tag row (src None) is drawn literally, so it is kept as it is.

    Reading the markup of a whole note is most of what a match list costs, and
    it doesn't depend on the query, so typing a longer query over the same
    note reuses it. preview_source_rows hands back the same list for the same
    text and width, which is what makes identity a usable key; a pane with a
    tag row is a new list every time and isn't kept."""
    hit = _LOGICAL_ROWS.get(id(rows))
    if hit is not None:
        _LOGICAL_ROWS.move_to_end(id(rows))
        return hit[1]
    states = row_md_states(rows)
    out = [raw if src is None else _md_logical(raw, states[i])
           for i, (raw, src) in enumerate(rows)]
    if rows and rows[0][1] is not None:
        _LOGICAL_ROWS[id(rows)] = (rows, out)
        if len(_LOGICAL_ROWS) > _LOGICAL_ROWS_MAX:
            _LOGICAL_ROWS.popitem(last=False)
    return out


def preview_match_list(rows, tokens, render_md):
    """Every token match in a pane's rows — as produced by preview_rows — in
    reading order."""
    if not tokens or not rows:
        return []
    out = []
    per_src = {}                  # src line -> matches counted so far on it
    # Match the logical (marker-stripped) text when markdown is rendered, so
    # the counting agrees with draw_markdown_line.
    lines = logical_rows(rows) if render_md else [r[0] for r in rows]
    for i, (line, (_raw, src)) in enumerate(zip(lines, rows)):
        spans = match_spans(line, tokens,
                            FIELD_BODY if src is not None else FIELD_TAGS)
        seen = per_src.get(src, 0)
        out.extend(Match(i, j, src, seen + j,
                         tag_at(line, s) if src is None else None)
                   for j, (s, _e, _t) in enumerate(spans))
        per_src[src] = seen + len(spans)
    return out


def column_tag_matches(note, tokens):
    """Hits on the note's tags as shown in the list's tags column, for when the
    preview isn't carrying a tag row. A tag is a real match wherever it's
    drawn, so n/N steps through these too — and lands the highlight on the
    column instead of the pane."""
    tg = tags(note) if note else ""
    if not tg or not tokens:
        return []
    return [Match(None, j, None, None, tag_at(tg, s))
            for j, (s, _e, _t) in enumerate(match_spans(tg, tokens, FIELD_TAGS))]


def reveal_preview_row(row, state, note, w, h):
    """The p_scroll that brings preview `row` into view, moving the pane as
    little as it can and keeping a line of context above the row. A hit that
    isn't in the pane (row None — the tags column) leaves the scroll alone."""
    top = state["p_scroll"]
    if row is None or top <= row < top + (h - 2):
        return top
    return max(0, min(preview_max_scroll(note, state, w, h), row - 1))


def sync_preview_matches(state, note, tokens, w, h):
    """Keep the preview's match list, focus index and scroll in step with the
    selected note and the live query; returns the list.

    Recomputed only when the note, the query, the pane width or the tag row
    changes — which is also when the focus resets to the first match and the
    pane snaps to it, so a search result opens on its first occurrence instead
    of at line 1. The cache key deliberately excludes p_scroll, so PgDn/PgUp
    scroll freely afterwards without the pane snapping back."""
    preview_w = preview_geometry(w)[3]
    render_md = config_bool("render_markdown", True)
    tag_row = preview_tag_row(note, tokens, state)
    key = (note["path"] if note else None, tuple(tokens), preview_w,
           render_md, tag_row, state.get("_tags_col_shown"))
    if state.get("_match_key") != key:
        state["_match_key"] = key
        ms = preview_match_list(
            preview_rows(note, tokens, preview_w, state), tokens, render_md)
        if not tag_row and state.get("_tags_col_shown"):
            # The tags aren't in the pane but they are on the row, so the hit
            # is still visible and still worth stepping onto. Tags come first
            # for the same reason they're drawn above the body: they're the
            # note's frontmatter.
            ms = column_tag_matches(note, tokens) + ms
        state["_matches"] = ms
        state["m_idx"] = 0
        if ms:
            state["p_scroll"] = reveal_preview_row(ms[0].row, state, note, w, h)
    return state["_matches"]


def match_step(state, note, tokens, w, h, delta):
    """Move the in-focus match by `delta` (n forward, N back), wrapping at the
    ends, and scroll the preview to it. False when there's nothing to step."""
    ms = sync_preview_matches(state, note, tokens, w, h)
    if not ms:
        return False
    state["m_idx"] = (state.get("m_idx", 0) + delta) % len(ms)
    state["p_scroll"] = reveal_preview_row(ms[state["m_idx"]].row,
                                           state, note, w, h)
    return True


def focused_match(state):
    """The in-focus Match, or None when there isn't one."""
    ms = state.get("_matches") or []
    i = state.get("m_idx", 0)
    return ms[i] if 0 <= i < len(ms) else None


def vim_match_position(state, note, tokens):
    """(file line, ordinal-on-that-line) for the match the preview is focused
    on — where Vim should open the note, so stepping to the 3rd hit and hitting
    Enter enters the file on the 3rd hit. A hit on a tag resolves to the
    frontmatter line the tag is written on, not the title. None when nothing is
    focused, when the match list belongs to a different note, or when the note
    carries no body offset (an unparsed file) — each of which leaves the plain
    jump-to-the-first-match positioning in place."""
    if not note or (state.get("_match_key") or (None,))[0] != note.get("path"):
        return None
    m = focused_match(state)
    if m is None:
        return None
    if m.tag:
        return tag_file_position(note, m.tag, tokens)
    body_line = note.get("body_line")
    if m.src is None or body_line is None:
        return None
    return (body_line + m.src + 1, m.src_ord)


def nav_delta(k, page_h):
    """Decode a list-motion key into a cursor delta (or NAV_BOTTOM, or None
    for non-motion keys). One decoder for every list surface, so a new
    motion key lands everywhere at once: j/k/arrows one row, Ctrl-d/u half a
    page, Ctrl-f/b a full page minus one row of overlap, G the bottom,
    h/m/l a jump inside the visible page (resolved by screen_target)."""
    if k in SCREEN_KEYS:
        return NAV_SCREEN
    if k in (ord("j"), curses.KEY_DOWN):
        return 1
    if k in (ord("k"), curses.KEY_UP):
        return -1
    if k == 4:    # Ctrl-d
        return max(1, page_h // 2)
    if k == 21:   # Ctrl-u
        return -max(1, page_h // 2)
    if k == 6:    # Ctrl-f
        return max(1, page_h - 1)
    if k == 2:    # Ctrl-b
        return -max(1, page_h - 1)
    if k == ord("G"):
        return NAV_BOTTOM
    return None


def screen_target(k, off, page_h, n_items):
    """Row index for an h/m/l jump: the first, middle, or last item currently
    on screen, given the scroll offset `off` and the page height. Short pages
    (fewer items than rows) measure from the real last item, so l lands on it
    rather than on empty space."""
    last = min(off + page_h, n_items) - 1
    if last < off:
        return off
    if k == ord("h"):
        return off
    if k == ord("l"):
        return last
    return (off + last) // 2


def clamp_list(state, n_items, page_h):
    """Clamp state["cur"] to the list bounds and scroll state["off"] so the
    cursor stays on screen."""
    state["cur"] = max(0, min(state["cur"], max(0, n_items - 1)))
    if state["cur"] < state["off"]:
        state["off"] = state["cur"]
    elif state["cur"] >= state["off"] + page_h:
        state["off"] = state["cur"] - page_h + 1


def clamp_scroll(state, filtered, height):
    # rows 1..h-2 hold notes; the footer bar sits at h-1
    clamp_list(state, len(filtered), height - 2)


# ----------------------------
# Drawing
# ----------------------------

MSG_ROTATE_SECS = 1.6   # how long each pooled status message shows before the
                        # one-line bar rotates to the next (only when rotating)
MSG_JOIN = "  ·  "      # separator when the whole pool fits on one line


def pool_msg(state, width=None):
    """Render the status bar from its message pool. When the messages all fit
    on the line they are shown whole, joined on one row with no counter. Only
    when that would overflow `width` do they fall back to cycling one at a time
    with an (i/n) prefix (rotation happens on the idle tick) — so nothing is
    ever truncated or wrapped off the line. A lone message always shows bare."""
    pool = state.get("_msg_pool") or []
    if not pool:
        return None
    if len(pool) == 1:
        return pool[0]
    joined = MSG_JOIN.join(pool)
    if width is None or disp_width(joined) <= width:
        return joined
    i = state.get("_msg_idx", 0) % len(pool)
    return f"({i + 1}/{len(pool)}) {pool[i]}"


def draw(stdscr, notes, state):
    stdscr.erase()

    h, w = stdscr.getmaxyx()

    if h < 3 or w < MIN_W_ERROR:
        addnstr_w(stdscr, 0, 0, "window too narrow", w)
        stdscr.refresh()
        return

    show_preview, list_w, mid, preview_w = preview_geometry(w)

    show_date = list_w >= SHOW_DATE_MIN
    show_ago  = list_w >= SHOW_AGO_MIN

    conflicts = state.get("_conflicts", [])   # scanned on the idle tick, not per frame
    conflict_badge = f" | [{len(conflicts)} conflict(s)]" if conflicts else ""
    dup_badge = f" | [{len(state['_dups'])} dup(s) — gd]" if state.get("_dups") else ""
    loop_badge = f" | [{state['_loops_due']} loop(s) due — gr]" if state.get("_loops_due") else ""
    tc = state.get("_title_conflicts") or []
    title_badge = f" | [{len(tc)} retitle(s) — g!]" if tc else ""
    fx = state.get("_fixes") or []
    fix_badge = f" | [{len(fx)} to fix — g?]" if fx else ""
    # The "filter:" field only shows while you're actually searching — same in
    # every view (notes / trash / duplicates / loops).
    filt = f" | filter:{state['q']}" if (state["q"] or state.get("search_mode")) else ""

    # …and right behind it, what that filter actually matched in the selected
    # note. It rides with the filter into every view, and sits ahead of the
    # sort and the badges so it's the last thing a narrowing terminal drops.
    tokens = search_tokens(state["q"])
    cur_note = notes[state["cur"]] if 0 <= state["cur"] < len(notes) else None
    # Built from the whole query even when Tab has narrowed navigation: the
    # summary is the note's answer, and the terms it isn't stepping through
    # right now are greyed rather than dropped.
    summary, summary_spans = match_summary_text(match_summary(cur_note, tokens))
    live = active_term(state, tokens)
    if summary:
        filt += " | " + summary
    if state.get("tag_mode"):
        header = f"{TAG_PROMPT}{state['tag_input']}"
    elif state.get("sched_mode"):
        header = f"{SCHED_PROMPT}{state['sched_input']}"
    elif state.get("trash_mode"):
        sort = sort_label(state["sort"], state["rev"], state["q"], "modified ↓", False)
        header = f"trash ({len(notes)} notes){filt} | sort:{sort}{conflict_badge}"
    elif state.get("dup_mode") is not None:
        sort = sort_label(state["sort"], state["rev"], state["q"], "grouped", True)
        header = f"duplicates ({len(notes)} notes){filt} | sort:{sort}{conflict_badge}"
    elif state.get("review_mode"):
        sort = sort_label(state["sort"], state["rev"], state["q"], "most stale first", True)
        header = f"resurface ({len(notes)} loop(s) due){filt} | sort:{sort}{conflict_badge}"
    elif state.get("tagf") is not None:
        sort = sort_label(state["sort"], state["rev"], state["q"], "modified ↓", False)
        header = f"tagged {tagf_label(state['tagf'])} ({len(notes)} notes){filt} | sort:{sort}{conflict_badge}"
    else:
        sort = sort_label(state["sort"], state["rev"], state["q"], "modified ↓", False)
        header = f"notes{filt} | sort:{sort}{conflict_badge}{dup_badge}{loop_badge}{title_badge}{fix_badge}"

    # Header rule: underline the top row edge to edge. Unlike the content rows
    # (whose mixed colors made a row-wide underline look patchy), everything
    # here is the default color, so the underline reads as one continuous line.
    try:
        stdscr.hline(0, 0, ord(" ") | curses.A_UNDERLINE, w)
    except curses.error:
        pass
    addnstr_w(stdscr, 0, 0, header, w - 1, curses.A_UNDERLINE)
    timer = recipe_timer_label()
    if timer and disp_width(timer) < w // 2:
        # a recipe timer still counting after recipe mode was left
        tw = disp_width(timer)
        addnstr_w(stdscr, 0, w - tw - 1, timer, tw,
                  recipe_ingredient_attr() | curses.A_UNDERLINE)

    if state.get("tag_mode"):
        # Dimmed "ghost" suffix: the first tag completing what was just typed,
        # shown as a preview so Tab is no longer blind. Drawn after the header
        # (which ends in the real tag_input) so the cursor sits at the end of the
        # actual text; the preview is purely visual and dismissed on Enter/ESC.
        preview = state.get("_tag_preview", "")
        if preview and config_bool("tag_preview", True):
            x0 = disp_width(header)
            if x0 < w - 1:
                addnstr_w(stdscr, 0, x0, preview, w - 1 - x0,
                          tag_preview_attr() | curses.A_UNDERLINE)

    if state["q"] or state.get("search_mode"):
        # The live filter value in the accent color, same as the modal "/"
        # searches, so the two filter fields read as one feature.
        anchor = header.find("filter:")
        if anchor >= 0 and state["q"]:
            q_x = disp_width(header[:anchor + len("filter:")])
            if q_x < w - 1:
                addnstr_w(stdscr, 0, q_x, state["q"], w - 1 - q_x,
                          curses.color_pair(1) | curses.A_UNDERLINE)

    if summary:
        # Recolor each matched term to the palette it's highlighted with in
        # the panes: the match color, the muted one for a correction, and the
        # inactive grey for a term that found nothing — or, once Tab has
        # narrowed the navigation, for every term it isn't stepping through.
        anchor = header.find(summary)
        for off, ln, it in (summary_spans if anchor >= 0 else []):
            x = disp_width(header[:anchor + off])
            if x >= w - 1:
                break
            dropped = live is not None and it.token != live
            if not it.count or dropped:
                attr = tag_inactive_attr()
            elif it.fuzzy:
                attr = match_fuzzy_attr()
            else:
                attr = match_attr()
            addnstr_w(stdscr, 0, x, summary[off:off + ln], w - 1 - x,
                      attr | curses.A_UNDERLINE)

    if state.get("tagf") is not None:
        # Recolor the header's tag tokens so they read like the tags column:
        # tags being filtered on in the tag color, the parenthesised
        # (present-but-inactive) ones in the dim inactive grey.
        tf = state["tagf"]
        col = disp_width("tagged ")
        for i, t in enumerate(tf["tags"]):
            active = tf["idx"] < 0 or i == tf["idx"]
            tok = "#" + t if active else "(#" + t + ")"
            attr = curses.color_pair(3) if active else tag_inactive_attr()
            if col >= w - 1:
                break
            addnstr_w(stdscr, 0, col, tok, w - 1 - col,
                      attr | curses.A_UNDERLINE)
            col += disp_width(tok) + 1

    visible = notes[state["off"]:state["off"] + h - 2]

    # Alert gutter: two columns carved off the front of the title column for a
    # red "!" on notes whose frontmatter title: and first line disagree. Taken
    # from the title column rather than added to the row, so the date, age and
    # tag columns stay where they are. Keyed off the whole view and not just
    # the rows on screen, so titles don't jog sideways as you scroll past the
    # flagged one — and absent entirely (costing nothing) when the view has
    # none, which is the normal case. A meeting-pinned note's » shares it;
    # the main loop works the marks out with the list, once per change.
    now_ts = datetime.now().timestamp()
    marks = state.get("_pin_marks") or {}
    gutter = ALERT_GUTTER if marks or any(
        n.get("title_conflict") for n in notes) else 0

    # When sorted by creation date, the date and (age) columns track
    # creationDate instead of modificationDate — forward and reverse alike, with
    # the same format and recency color.
    date_field = "creationDate" if state.get("sort") == "created" else "modificationDate"

    # Tags align in one column, 2 spaces past the widest date+relative-date
    # among the rows on screen (not the whole list), and appear as soon as a
    # single column of them fits.
    ago_strs = [f"({ago(n.get(date_field))})" for n in visible]
    if show_ago:
        block_end = COL_AGO + max((len(a) for a in ago_strs), default=0)
    else:
        block_end = COL_DATE + 16   # date only (16-char timestamp)
    tag_col = block_end + 2
    # Whether this width leaves room for the tags column at all — what
    # `preview_tags = narrow` keys off, so the preview's tag row appears
    # exactly when the list's copy of the tags has been squeezed out.
    state["_tags_col_shown"] = bool(show_date and tag_col < list_w)

    # Resolve the match list before anything is painted: both panes ask which
    # hit is in focus, and the left one is drawn first. On a new note or a
    # changed query this also snaps the preview to the first match, which is
    # what makes a result open on its first occurrence.
    sync_preview_matches(state, cur_note,
                         highlight_tokens(cur_note, tokens, state), w, h)

    # ----------------------------
    # LEFT PANE
    # ----------------------------

    for i, n in enumerate(visible):
        y = i + 1

        attr_title = curses.color_pair(1)
        attr_date = date_attr(n.get(date_field), now_ts)
        attr_tag = curses.color_pair(3)

        selected = (i == state["cur"] - state["off"])
        if selected:
            attr_title |= curses.A_REVERSE

        t = title(n)
        tg = tags(n)

        # Per row, because the corrected spelling behind a near-miss is a
        # property of the note, not of the query: two rows can have ranked for
        # the same typo through different words of their own.
        row_hi = hi_for(n, tokens,
                        match_attr() | (curses.A_REVERSE if selected else 0),
                        state=state, field=FIELD_TITLE)
        title_w = min(28, list_w)
        # Fill the whole title column with the row's attribute first so the
        # focus highlight always spans the full column, regardless of any
        # drift between computed and actual on-screen glyph width (e.g.
        # Unicode "Ambiguous"-width characters like em dash).
        try:
            stdscr.addnstr(y, 0, " " * title_w, title_w, attr_title)
        except curses.error:
            pass
        # The marker sits in the band the fill above already painted, so on the
        # selected row it inverts with the rest of the row instead of punching
        # a hole in the highlight.
        mark = marks.get(id(n))
        if gutter and n.get("title_conflict"):
            addnstr_w(stdscr, y, 0, ALERT_MARK, gutter,
                      alert_attr() | (curses.A_REVERSE if selected else 0))
        elif mark:
            started, companion = mark
            addnstr_w(stdscr, y, 0, COMPANION_MARK if companion else MEETING_MARK,
                      gutter,
                      meeting_attr(started) | (curses.A_REVERSE if selected else 0))
        t_clip = clip_to_width(t, title_w - gutter)
        draw_line_highlighted(stdscr, y, gutter, t_clip, title_w - gutter,
                              attr_title, row_hi)

        if show_date:
            m = fmt(n.get(date_field))
            # The LRM's own character is added to the budget so the zero-width
            # mark doesn't clip the last char.
            stdscr.addnstr(y, COL_DATE, LRM + m, min(len(LRM) + len(m), list_w - COL_DATE), attr_date)

        if show_ago:
            ago_str = ago_strs[i]
            stdscr.addnstr(y, COL_AGO, LRM + ago_str, min(len(LRM) + len(ago_str), list_w - COL_AGO), attr_date)

        if show_date and tg and tag_col < list_w:
            # Highlighted like the title: a tag is a first-class way to match,
            # and an unmarked one leaves a result with no visible reason for
            # being in the list. On the selected row it also carries the focus
            # band when n/N has stepped onto a tag that the preview isn't
            # showing — the hit has to be visible wherever it lives.
            fm = focused_match(state) if selected else None
            tag_hi = Hi(row_hi.tokens, match_attr(), row_hi.fuzzy,
                        match_fuzzy_attr(),
                        fm.ord if fm is not None and fm.row is None else None,
                        match_focus_attr(), FIELD_TAGS)
            draw_line_highlighted(stdscr, y, tag_col, tg, list_w - tag_col,
                                  attr_tag, tag_hi)

    # ----------------------------
    # RIGHT PANE (preview)
    # ----------------------------

    if show_preview:
        for y in range(1, h - 1):
            stdscr.addch(y, mid, curses.ACS_VLINE)

        cur_idx = state["cur"]

        if 0 <= cur_idx < len(notes):
            cur = notes[cur_idx]

            cur_tokens = highlight_tokens(cur, tokens, state)
            rows = preview_rows(cur, cur_tokens, preview_w, state)
            fm = focused_match(state)
            focus_row, focus_ord = (fm.row, fm.ord) if fm else (None, None)
            body_hi = hi_for(cur, tokens, match_attr(),
                             focus_attr=match_focus_attr(), state=state)

            start = state["p_scroll"]
            end = start + h - 2
            render_md = config_bool("render_markdown", True)
            # Only the visible window is scanned — see row_md_states.
            md_states = (row_md_states(rows, start, end) if render_md
                         else None)

            for i, (line, src) in enumerate(rows[start:end]):
                if i >= h - 2:
                    break

                # rows from preview_rows are already tab-expanded and
                # newline-free. The tag row (src None) is drawn literally, in
                # the tag color — it's frontmatter, not note text, so neither
                # the markdown renderer nor the body color applies to it.
                if render_md and src is not None:
                    draw_markdown_line(
                        stdscr, i + 1, mid + 1, line, preview_w,
                        curses.color_pair(4),
                        body_hi.at(focus_ord if start + i == focus_row else None),
                        md_states[start + i],
                    )
                else:
                    hi = body_hi.at(
                        focus_ord if start + i == focus_row else None)
                    if src is None:
                        # The tag row is the note's tags, so a tag-scoped term
                        # paints here — and only here.
                        hi = hi._replace(field=FIELD_TAGS)
                    draw_line_highlighted(
                        stdscr, i + 1, mid + 1, line, preview_w,
                        curses.color_pair(3 if src is None else 4), hi)

            # The live drag-select band goes on last, attribute-only over the
            # finished cells — see paint_selection.
            sel = state.get("_sel")
            if sel:
                paint_selection(stdscr, sel, mid, preview_w, h)

    # Footer hints as (priority, text) segments: lower number = survives
    # longer as the terminal narrows. ⏎/e are one segment (e = open at end).
    hc = state.get("_hist_count", 0)
    if state.get("trash_mode"):
        segments = [
            (2, "gt exit trash"), (3, "/ search"),
            (2, "⏎/e edit (saving restores)"), (2, "u restore"),
            (4, "ESC clear/exit"), (1, "q quit"),
        ]
    elif state.get("dup_mode") is not None:
        segments = [
            (2, "gd exit dups"), (3, "/ search"), (2, "⏎/e open"),
            (3, "d trash"), (4, "ESC clear/exit"), (1, "q quit"),
        ]
    elif state.get("review_mode"):
        # The S and # hints name whichever one `.` is currently pointed at, so
        # the repeat is never a guess about what was done last.
        rep = repeatable(state)
        segments = [
            (4, "ESC clear/exit"), (5, "/ search"), (3, "⏎/e open"),
            (2, "z snooze"),
            (2, "S/. schedule" if rep == "sched" else "S schedule"),
            (2, "x done"),
            (7, "#/. tag" if rep == "tags" else ""),
            (3, "d trash"), (6, "u/^R undo"), (1, "q quit"),
        ]
    elif state.get("tagf") is not None:
        many = len(state["tagf"]["tags"]) > 1
        # Both cycles can be live here; name whichever key each one is on so
        # the tab_in_search_in_tag_view setting need not be remembered.
        terms_key = "⇥" if tab_cycles_terms_in_tag_view() else "⇧⇥"
        tags_key = "⇧⇥" if tab_cycles_terms_in_tag_view() else "⇥"
        segments = [
            (2, f"{tags_key} cycle tag" if many else ""),
            (2, f"{terms_key} term:{live or 'all'}"
                if len(tokens) > 1 else ""),
            (3, "/ search"),
            (2, "⏎/e open"), (4, "t refilter"), (5, "# tag"),
            (4, "d trash"), (3, "ESC clear/exit"), (1, "q quit"),
        ]
    else:
        # Match counter: only while a query is live, and it outranks most hints
        # — it's the one segment that says where n/N will land next.
        ms = state.get("_matches") or []
        m_hint = (f"n/N match {state.get('m_idx', 0) + 1}/{len(ms)}"
                  if ms and tokens else "")
        # …and, for a multi-term query, which term those matches are of. The
        # color change in the header says it too, but only if you were looking.
        t_hint = (("⇥ term:" + (live or "all")) if len(tokens) > 1 else "")
        segments = [
            (2, m_hint), (2, t_hint),
            (3, f"{action_label('new', 'o')} new"), (2, "/ search"),
            (7, "s/r sort"), (2, "⏎/e open"),
            (5, "#/. tag" if state.get("_last_tags") else "# tag"),
            (6, "t/T tags"), (10, "b backlinks"), (4, "d trash"),
            (10, "gt trash-view"), (8, "u/^R undo"),
            (9, "h/H hist" if hc >= 2 else ""),
            (2, "c conflicts" if conflicts else ""),
            (2, "g! retitles" if tc else ""),
            (2, "g? fixes" if state.get("_fixes") else ""),
            (3, "? help"), (1, "q quit"),
        ]
    footer = fit_hints(segments, w - 1)

    # Footer as a full-width status bar: the tinted strip marks the bottom
    # edge, so no content row above needs sacrificing to a separator.
    try:
        stdscr.hline(h - 1, 0, ord(" ") | footer_attr(), w)
    except curses.error:
        pass
    addnstr_w(stdscr, h - 1, 0, footer, w - 1, footer_attr())

    # A transient prompt/warning (cross-session undo, stale-skip) takes over the
    # footer row in amber until the next keystroke resolves or dismisses it.
    msg = pool_msg(state, w - 1)
    if msg:
        attr = message_attr()
        try:
            stdscr.hline(h - 1, 0, ord(" ") | attr, w)
        except curses.error:
            pass
        addnstr_w(stdscr, h - 1, 0, msg, w - 1, attr)

    if state["search_mode"] or state.get("tag_mode") or state.get("sched_mode"):
        def buf_pos(key):
            # Insertion-cursor column within a prompt's text: the EditBuffer's
            # pos when its text is current, else end-of-text (buffer not yet
            # created, or the mirror was reset elsewhere).
            buf = state.get("_buf_" + key)
            ok = buf is not None and buf.text == state[key]
            return buf.pos if ok else len(state[key])

        if state.get("tag_mode"):
            cursor_col = min(len(TAG_PROMPT) + buf_pos("tag_input"), w - 1)
        elif state.get("sched_mode"):
            cursor_col = min(len(SCHED_PROMPT) + buf_pos("sched_input"), w - 1)
        else:
            # Place the cursor right after the query in the live "filter:" field,
            # wherever it sits in this view's header (notes / trash / dup / loops).
            anchor = header.find("filter:")
            base_col = anchor + len("filter:") if anchor >= 0 else 0
            q_pos = min(state.get("q_pos", len(state["q"])), len(state["q"]))
            cursor_col = min(base_col + q_pos, w - 1)
        show_input_cursor(stdscr, cursor_col)
    else:
        hide_input_cursor(stdscr)


# ----------------------------
# Main loop
# ----------------------------

def run(stdscr, imports=(), move=False):
    git_init()

    # Adopt any files named on the command line before the first load(), so
    # they come up as ordinary notes. Paths were validated in main(); a
    # failure here is a copy that lost a race, and is reported in the bar.
    # A path already inside the vault (notoj is the .md handler, so a note can
    # arrive this way) is not re-imported — it is just the one to select.
    imported, failed = [], []
    focus = None
    vault = {os.path.abspath(d) for d in note_dirs()}
    for src in imports:
        if os.path.dirname(src) in vault:
            focus = focus or src
            continue
        final = import_file(src, move)
        (imported if final else failed).append(final or src)
        if final and not focus:
            focus = final

    _curs_set(0)
    set_term_title("notoj")
    init_colors()
    _setup_escdelay()
    KEY = build_key_dispatch()   # {action: keycode}, with config rebindings
    CHORDS, CHORD_PREFIXES = build_chord_dispatch()   # 2-key chords (gg/gt/…)
    stdscr.timeout(2000)
    _install_page_key_fallbacks()
    mouse_ok = _enable_mouse_select()
    if mouse_ok:
        _drag_motion(True)

    # Restore the undo/redo stacks from previous sessions, trimming the journal
    # first if it has grown large, then mark this session's start.
    compact_log()
    _undo0, _redo0 = load_undo()
    log_event({"t": "session", "ev": "launch", "sess": SESSION_ID})

    state = {
        "cur": 0,
        "off": 0,
        "p_scroll": 0,
        "q": "",
        "q_pos": 0,             # insertion-cursor index into q while searching
        "qf": -1,               # term n/N is narrowed to (Tab); -1 = all of them
        "sort": "relevance",
        "rev": True,
        "search_mode": False,
        "tag_mode": False,
        "tag_input": "",
        "_tag_preview": "",
        "_last_tags": "",
        "_last_sched": "",
        # Which of the two `.` repeats: the more recent of the pair wins.
        "_last_repeat": "",
        "dup_mode": None,
        "_dups": [],
        "trash_mode": False,
        "_trash": None,         # cached trash listing; None = reload on next draw
        "_trash_gen": 0,        # bumped per reload — the cache-key marker for _trash
        "review_mode": False,
        "tagf": None,           # tag-filter view: {"tags": [...], "idx": -1|i}
        "_tags_ui": {"mode_i": 0},   # tags view sort mode, kept across visits
        "sched_mode": False,
        "sched_input": "",
        "_review": load_review(),
        "_loops_due": 0,
        "_undo": _undo0,
        "_redo": _redo0,
        # One-line amber status bar. Distinct messages for the current action
        # are pooled (deduped) and rotated through the single line with an
        # (i/n) counter rather than truncated or wrapped — see pool_msg().
        "_msg_pool": [],
        "_msg_idx": 0,
        "_msg_rot": 0.0,        # monotonic time of the last rotation
        "_msg_until": None,     # monotonic deadline; the pool fades after it
        "_xsess_armed": None,   # ("undo"|"redo", sess) while a cross-session prompt waits
        "_hist_path": None,
        "_hist_count": 0,
        "_hist_dirty": False,
        "_hist_cache": {},      # path -> commit count (lazy; cleared on change)
        "_hist_fetching": None, # (path, gen) while a background count runs
        "_hist_done": [],       # finished background counts, see _hist_harvest
        "_hist_gen": 0,         # bumped with the cache so stale fetches drop
        "_sel": None,           # drag-select: {"a": (y, x), "b": (y, x)}
        "_conflicts": [],
        "_title_conflicts": [],
        "_fixes": [],
        "_filter_cache": {},    # memoized rank/filter, rebuilt only on real input change
    }

    notes = load()
    set_tag_freq(notes)
    snap = file_snapshot(NOTES_DIR)
    if prune_review(state["_review"], notes):
        save_review(state["_review"])
    state["_dups"] = find_duplicates(notes)
    state["_loops_due"] = len(find_loops(notes, state["_review"]))
    state["_conflicts"] = find_conflicts()
    state["_title_conflicts"] = [n for n in notes if n.get("title_conflict")]
    state["_fixes"] = fix_list(notes)

    saved = load_cursor()
    if saved:
        state["_restore_path"] = saved

    # A file named on the command line wins over the saved cursor: you asked
    # for it, so it is what the preview should be showing.
    if focus:
        state["_restore_path"] = focus
    if imported or failed:
        state["_msg_pool"] = import_msgs(imported, failed)
        state["_msg_rot"] = time.monotonic()
        state["_msg_until"] = time.monotonic() + MSG_TTL
    unadopted = sum(1 for n in state["_fixes"] if n.get("unadopted"))
    if unadopted:
        # Held until a key rather than faded: it's the one notice that this
        # launch left notes alone.
        state["_msg_pool"].append(
            f"{unadopted} notes changed while notoj was closed "
            "and weren't adopted — g? to review")
        state["_msg_rot"] = time.monotonic()
        state["_msg_until"] = None
    # meetings: lines that don't parse, already named in a warning; set
    # here so launch names each one once (warn_bad_meetings).
    state["_mtg_bad"] = set()

    def refresh_notes():
        nonlocal notes, snap
        new_snap = file_snapshot(NOTES_DIR)
        notes, changed = incremental_update(notes, snap, new_snap)
        # incremental_update may rename files (title normalization), so after
        # a change re-snapshot — like the idle scan does — rather than keeping
        # pre-rename paths that would be reprocessed on the next tick.
        snap = resnapshot(snap) if changed else new_snap
        set_tag_freq(notes)
        state["_trash"] = None
        recount_badges()
        # Inline "#loop <when>" scheduling writes the review file from inside
        # the update pipeline, so reload it rather than trust the in-memory copy.
        state["_review"] = load_review()
        state["_loops_due"] = len(find_loops(notes, state["_review"]))
        state["_conflicts"] = find_conflicts()
        state["_hist_cache"].clear()   # commit counts may have changed
        state["_hist_gen"] += 1        # any in-flight count is now stale

    def recount_badges():
        """The header's note lists, after a reload swapped in a new notes
        list. Both reloads (refresh_notes and the idle-tick scan) call this,
        so a list added later can't be refreshed by one and missed by the
        other, as the retitles once were by the idle tick."""
        state["_dups"] = find_duplicates(notes)
        if state["dup_mode"] is not None:
            state["dup_mode"] = state["_dups"]
        # Pending hand-retitles. Surfaced every scan rather than only when the
        # note is opened: a conflict on a note you don't happen to open would
        # otherwise sit unresolved (and unmentioned) indefinitely.
        state["_title_conflicts"] = [n for n in notes if n.get("title_conflict")]
        state["_fixes"] = fix_list(notes)
        warn_bad_meetings()

    def push_msg(*texts):
        """Add status line(s) to the bar's pool for the current action, deduped.
        Several distinct messages share the one line and rotate (see pool_msg)
        rather than overwrite each other or overflow — so a long prompt is split
        into parts that cycle, never truncated. The pool is transient: it fades
        back to the hint bar after MSG_TTL (the idle tick expires it, and
        input_timeout_ms wakes the loop near the deadline)."""
        for text in texts:
            if text and text not in state["_msg_pool"]:
                state["_msg_pool"].append(text)
        now = time.monotonic()
        state["_msg_rot"] = now      # show the new message a full beat
        state["_msg_until"] = now + MSG_TTL

    def clear_msgs():
        state["_msg_pool"] = []
        state["_msg_idx"] = 0
        state["_msg_until"] = None

    def warn_bad_meetings():
        """Name each meetings: line that doesn't parse, once, when it first
        shows up (at launch or as a note arrives), held until a key: a note
        that should pin and doesn't gives no other sign."""
        bad = {(n["path"], e): n for n in state["_fixes"]
               for e in n.get("meetings_bad") or ()}
        new = [(e, n) for (p, e), n in bad.items() if (p, e) not in state["_mtg_bad"]]
        state["_mtg_bad"] = set(bad)
        if new:
            push_msg(*(f"can't read meetings: line \"{e}\" in {title(n)} — g? to review"
                       for e, n in new))
            state["_msg_until"] = None

    warn_bad_meetings()

    def record(act):
        """Push a fresh destructive action onto the undo stack; a new action
        invalidates the redo stack (standard undo/redo semantics) and is
        journaled so it survives across sessions."""
        if act:
            act["sess"] = SESSION_ID
            state["_undo"].append(act)
            state["_redo"] = []
            log_event({"t": "act", "sess": SESSION_ID, "act": act})

    def undo_step():
        """Apply the top undo act. A stale note (changed underneath an edit) is
        skipped with a message, leaving the stacks untouched."""
        act = state["_undo"][-1]
        focus = undo_action(act, state["_review"])
        if focus is STALE:
            push_msg("undo skipped — note changed elsewhere since this edit")
            return
        state["_undo"].pop()
        state["_redo"].append(act)
        log_event({"t": "undo", "sess": SESSION_ID})
        refresh_notes()
        if focus:
            state["_restore_path"] = focus
        state["p_scroll"] = 0

    def redo_step():
        act = state["_redo"][-1]
        focus = redo_action(act, state["_review"])
        if focus is STALE:
            push_msg("redo skipped — note changed or moved elsewhere since")
            return
        state["_redo"].pop()
        state["_undo"].append(act)
        log_event({"t": "redo", "sess": SESSION_ID})
        refresh_notes()
        if focus:
            state["_restore_path"] = focus
        state["p_scroll"] = 0

    def xsess_arm(direction, sess):
        """Arm the cross-session confirmation and pool its message. The prompt is
        pushed as two parts — the situation and the controls — so on a narrow
        terminal they rotate through the bar instead of the single long line
        being clipped. Worded by whether the other session is a still-running
        instance or a finished previous one."""
        state["_xsess_armed"] = (direction, sess)
        clear_msgs()
        if session_alive(sess):
            push_msg(f"next change is from another running notoj — {direction} "
                     f"it anyway?",
                     "y to confirm, any other key cancels")
        else:
            push_msg(f"already at the oldest change of this session — {direction} "
                     f"from a previous session?",
                     "y/u to continue, any other key cancels")

    def xsess_step(direction):
        if direction == "undo" and state["_undo"]:
            undo_step()
        elif direction == "redo" and state["_redo"]:
            redo_step()

    def open_selected(note, end=False):
        """Open `note` in Vim. An active search query is carried into Vim so the
        matches are highlighted and the cursor lands on the one the preview was
        showing — step to the 3rd hit with n/N and Vim opens on the 3rd hit,
        with `n` carrying on from there. A note that ranked on a near-miss
        carries the corrected word into Vim as well, so an approximate hit is
        highlighted and reachable there too. Trashed notes first get an
        interstitial saying that saving any change restores them from the
        trash."""
        toks = search_tokens(state["q"])
        fz = fuzzy_words(note, toks) if note else {}
        term = active_term(state, toks)
        at_pat = None
        if term is None:
            search = vim_search_pattern(
                state["q"], sorted({w for ws in fz.values() for w in ws}))
        else:
            # Tab has narrowed navigation to one term. Under the default
            # vim_search_scope=term Vim gets that term alone, so its n/N cycle
            # is the one just being used; under =query it gets the whole query
            # and the narrower pattern only places the cursor.
            term_pat = vim_term_pattern([term], fz.get(term, ()))
            if vim_search_scope() == "query":
                search = vim_search_pattern(
                    state["q"], sorted({w for ws in fz.values() for w in ws}))
                at_pat = term_pat
            else:
                search = term_pat
        at = vim_match_position(state, note,
                                highlight_tokens(note, toks, state))
        if state["trash_mode"]:
            if confirm_screen(stdscr, TRASH_EDIT_NOTICE):
                restored = edit_trash_note(note, end=end, search=search,
                                           at=at, at_pat=at_pat)
                refresh_notes()
                state["_hist_path"] = None
                if restored:
                    state["_restore_path"] = restored
        else:
            # A title: retitled by hand outside notoj (Obsidian, a phone, a
            # sync) reaches here unresolved — the scan deliberately left both
            # values standing rather than reverting the edit. Settle it now,
            # while the note is in front of the user.
            if note.get("title_conflict"):
                pick = choice_screen(stdscr, title_conflict_notice(note),
                                     {"s": "sync", "k": "keep", "e": "edit"})
                if pick is None:
                    return
                if pick == "sync":
                    resolved = resolve_title_conflict(note)
                    if resolved:
                        # Syncing renames the file to the new title, so pick the
                        # note back up by its new path, not the stale one.
                        refresh_notes()
                        note = next((m for m in notes
                                     if m["path"] == resolved), note)
            record(open_note(note, end=end, search=search, at=at,
                             at_pat=at_pat))
            refresh_notes()
            state["_hist_path"] = None
            state["_restore_path"] = note["path"]

    last_scan = time.monotonic()   # throttles the external-change / conflict scan
    SCAN_EVERY = 2.0

    def esc_peek():
        # ESC follow-up byte for EditBuffer's Alt chords: a real Alt-key sends
        # ESC and the letter back-to-back, so it's already buffered after
        # set_escdelay; look with a short window (the loop resets the timeout
        # each iteration).
        stdscr.timeout(25)
        return stdscr.getch()

    def prompt_buf(state, key):
        # The EditBuffer behind a prompt (search / tag / schedule), stored in
        # state and re-created whenever the mirrored text was reset elsewhere,
        # so external `state[key] = ""` resets keep working unchanged.
        buf = state.get("_buf_" + key)
        if buf is None or buf.text != state[key]:
            buf = state["_buf_" + key] = EditBuffer(state[key])
        return buf

    while True:
        # Pick up terminal resizes live: ncurses won't refresh getmaxyx() on
        # its own between key presses, so poll the real size and resize when it
        # changes. This makes the list reflow (more/fewer columns) immediately.
        try:
            ts = os.get_terminal_size()
            if (ts.lines, ts.columns) != stdscr.getmaxyx():
                curses.resizeterm(ts.lines, ts.columns)
                stdscr.clear()  # force a full repaint (avoid stale cells on grow)
        except (curses.error, OSError):
            pass

        # Visible list = base(mode) -> filter by query -> order. Every view
        # flows through the same order_notes() so search and sort compose the
        # same way everywhere. `keep` = the view has its own order that the
        # "relevance" sort should preserve (loops staleness, dup grouping);
        # `natural` is how that order is labelled in the header.
        q = state["q"]
        # Resolve the lazily-loaded trash list up front so its identity is
        # stable in the cache key below (rather than flipping None->list mid-key).
        if state["trash_mode"] and state["_trash"] is None:
            state["_trash"] = load_trash()
            state["_trash_gen"] += 1

        # Which notes a meeting pins right now, and whether each has started.
        # Part of the key below, so the list reorders when a pin window opens
        # or closes — the idle tick runs this loop even with no key pressed.
        # Only notes with meetings are walked, and that list is rebuilt only
        # when a reload swaps in a new notes list. Pins apply to the plain
        # notes list in its default order with no search: everywhere else
        # the key is empty, so a window opening there neither reorders the
        # view nor recomputes it, and no » is drawn.
        now = time.time()
        pins_apply = (state["sort"] == "relevance" and not q.strip()
                      and not (state["trash_mode"] or state["dup_mode"] is not None
                               or state["review_mode"] or state["tagf"] is not None))
        # With meeting_pins off nothing is walked, so nothing pins.
        if state.get("_mtg_src") is not notes:
            state["_mtg_src"] = notes
            state["_mtg_notes"] = ([n for n in notes if n.get("meetings")]
                                   if meeting_pins_on() else [])
        pin_key = tuple((id(n), p[1]) for n in state["_mtg_notes"]
                        for p in (meeting_pin(n, now),) if p) if pins_apply else ()
        # A pin opening or closing moves rows under the cursor; keep it on the
        # note it was on rather than on whatever slid into its row.
        if (state.get("_pin_key", pin_key) != pin_key
                and "_restore_path" not in state):
            prev = state["_filter_cache"].get("val") or []
            if 0 <= state["cur"] < len(prev):
                state["_restore_path"] = prev[state["cur"]]["path"]
        state["_pin_key"] = pin_key

        def compute_filtered():
            if state["trash_mode"]:
                base, keep = state["_trash"], False
            elif state["dup_mode"] is not None:
                base, keep = state["dup_mode"], True
            elif state["review_mode"]:
                base, keep = find_loops(notes, state["_review"]), True
            elif state["tagf"] is not None:
                base, keep = filter_by_tags(notes, tagf_active(state["tagf"])), False
            else:
                base, keep = notes, False
            ordered = order_notes(base, state["sort"], state["rev"], q, keep)
            # The pinned notes' » and › are worked out here, with the order,
            # once per list change: draw() runs on every keystroke and only
            # reads them.
            plan = pin_plan(ordered, now) if pin_key else []
            state["_pin_marks"] = plan_marks(plan)
            return pin_order(ordered, plan)

        # Rank/filter only when an input that affects the list changes — not on
        # every j/k. id(notes) flips exactly when an incremental reload swaps in
        # a fresh list (it returns the same object when nothing changed), so it
        # is a free generation marker; the rest are the mode, sort and query.
        filter_key = (
            id(notes), state["sort"], state["rev"], q,
            # A generation counter, not id(_trash): the old list is freed
            # (set to None) before the new one is allocated, so id() could
            # collide and serve a stale frame.
            state["trash_mode"], state["_trash_gen"],
            id(state["dup_mode"]), state["review_mode"], id(state["_review"]),
            tuple(tagf_active(state["tagf"])) if state["tagf"] is not None else None,
            pin_key,
        )
        filtered = frame_cache(state["_filter_cache"], filter_key, compute_filtered)

        # Restore cursor to a specific note after external reload
        restore_path = state.pop("_restore_path", None)
        restore_path = live_path(restore_path)
        # Whatever filed notes into or out of a kajero since the last frame
        # (a rescan, an edit, a new note) says so on the bar, and is committed
        # now: the history is what tells a removed tag from a new arrival.
        if KAJERO_MSGS:
            push_msg(*KAJERO_MSGS)
            KAJERO_MSGS.clear()
            git_commit("file: kajero placement")
        if restore_path is not None:
            for i, n in enumerate(filtered):
                if n["path"] == restore_path:
                    state["cur"] = i
                    break
            else:
                state["cur"] = 0

        h, w = stdscr.getmaxyx()
        clamp_scroll(state, filtered, h)

        # An editor/vimdiff launch failed because the program isn't installed:
        # surface it on the bar (the launch was swallowed, not crashed). Checked
        # here, before the draw, so it shows even when the triggering handler
        # ended in `continue` (e.g. creating a note from the search box).
        if launch.missing:
            push_msg(f"can't launch {launch.missing} — check default_editor / tag_editor")
            launch.missing = None

        # The status bar only rotates when its pooled messages can't all fit on
        # one line at the current width; when they fit they're shown whole and
        # statically (no rotation, no fast-poll).
        _pool = state["_msg_pool"]
        rotating = len(_pool) > 1 and disp_width(MSG_JOIN.join(_pool)) > (w - 1)

        # History (the "h/H hist" hint) is a ~100ms `git log --follow`, so don't
        # run it while moving — it would stall j/k. Use the cached count if we
        # have it; otherwise show no hint yet and compute it once we settle (an
        # idle tick below).
        cur_path = filtered[state["cur"]]["path"] if 0 <= state["cur"] < len(filtered) else None
        if cur_path != state["_hist_path"]:
            state["_hist_path"] = cur_path
            set_term_title("notoj: %s" % title(filtered[state["cur"]])
                           if cur_path is not None else "notoj")
            if cur_path in state["_hist_cache"]:
                state["_hist_count"] = state["_hist_cache"][cur_path]
                state["_hist_dirty"] = False
            else:
                state["_hist_count"] = 0
                state["_hist_dirty"] = cur_path is not None

        # A pure-hover mouse event changed nothing on screen; redrawing on
        # every wiggle would burn CPU for nothing (they arrive continuously
        # while the cursor moves over the window).
        if not state.pop("_skip_frame", False):
            draw(stdscr, filtered, state)
        draw_timer_alarm(stdscr)    # a recipe timer that ended: over everything

        # Poll quickly while a background history fetch is pending or in
        # flight (so the h/H hint appears soon after you stop) or while
        # several status messages are rotating through the bar; otherwise
        # idle at the slow scan cadence. Budgets and their reasoning live in
        # input_timeout_ms.
        stdscr.timeout(input_timeout_ms(state, rotating))
        t_wait = time.monotonic()
        k = stdscr.getch()

        # Pick up finished background commit counts before anything else, so
        # the footer shows the fresh count and the fetch slot frees up.
        _hist_harvest(state)

        # Dead-terminal guard: when the pty/SSH session dies, getch returns
        # ERR instantly instead of honoring the timeout, which would busy-
        # spin at 100% CPU with no UI attached. A genuine timeout takes
        # >=120ms; a run of instant ERRs means the input is gone — exit.
        if k == -1 and time.monotonic() - t_wait < 0.01:
            state["_eof_spins"] = state.get("_eof_spins", 0) + 1
            if state["_eof_spins"] > 50:
                if 0 <= state["cur"] < len(filtered):
                    save_cursor(filtered[state["cur"]]["path"])
                break
        else:
            state["_eof_spins"] = 0

        # A ringing recipe timer: the first key only dismisses the alarm.
        if k not in (-1, curses.KEY_RESIZE, curses.KEY_MOUSE) and recipe_timer_ringing():
            recipe_timer_dismiss()
            continue

        # Cross-session undo/redo prompt is armed: this keystroke either
        # confirms (y, or pressing the same undo/redo key again) or cancels
        # (anything else). Either way it is consumed here.
        if state["_xsess_armed"] is not None and k != -1:
            direction, _sess = state["_xsess_armed"]
            state["_xsess_armed"] = None
            clear_msgs()
            if k in (ord("y"), ord("Y")) or key_matches(k, KEY[direction]):
                xsess_step(direction)
            continue

        # Any real keystroke starts a new action: clear the pooled messages
        # from the previous one before this key runs (the armed-prompt case
        # above already returned). A keystroke also drops any live drag
        # selection — ESC cancels a select the same way as anything else.
        if k != -1 and k != getattr(curses, "KEY_MOUSE", -1):
            clear_msgs()
            state["_sel"] = None

        # ----------------------------
        # Quit
        # ----------------------------

        if k == -1:
            # Transient messages fade back to the hint bar once their beat is
            # up (input_timeout_ms wakes the loop near the deadline).
            if msgs_expired(state):
                clear_msgs()

            # Rotate the status bar to the next pooled message once its beat
            # elapses, wrapping around (only while it can't be shown whole).
            if rotating and time.monotonic() - state["_msg_rot"] >= MSG_ROTATE_SECS:
                state["_msg_idx"] = (state["_msg_idx"] + 1) % len(state["_msg_pool"])
                state["_msg_rot"] = time.monotonic()

            # Settled on a note: hand its history count to a background
            # thread. It used to run right here, blocking the loop — with the
            # sync-commit history grown long, that froze input for seconds
            # after every pause in scrolling.
            if state["_hist_dirty"]:
                _hist_launch(state)

            # Scan for external changes / Syncthing conflicts at most every 2s
            # (the adaptive timeout can fire this branch as often as 120ms).
            if time.monotonic() - last_scan >= SCAN_EVERY:
                last_scan = time.monotonic()
                state["_trash"] = None   # pick up external trash changes too
                # The vault or a kajero may have become a Syncthing folder
                # since launch; its .git rule and any overlap with an
                # enclosing folder should not outlive a scan.
                ensure_stignore()
                ensure_kajero_stignore()
                # Before the snapshot, so a merged note reloads this tick.
                for stem in auto_merge_conflicts():
                    push_msg(f"{stem}: merged a sync conflict")
                new_snap = file_snapshot(NOTES_DIR)
                notes, changed = incremental_update(notes, snap, new_snap)
                state["_conflicts"] = find_conflicts()
                if changed:
                    snap = resnapshot(snap)
                    recount_badges()
                    state["_review"] = load_review()   # inline scheduling may have written it
                    state["_hist_cache"].clear()
                    cur_path = filtered[state["cur"]]["path"] if 0 <= state["cur"] < len(filtered) else None
                    state["_restore_path"] = cur_path
                    git_commit("sync: external changes")
                # Recompute the due-loop badge on every idle tick, not just on
                # file changes: in a long tmux session a loop can come due
                # purely by time passing.
                state["_loops_due"] = len(find_loops(notes, state["_review"]))

        # ----------------------------
        # Tag prompt mode (intercepts all keys while active)
        # ----------------------------

        elif state["tag_mode"]:
            buf = prompt_buf(state, "tag_input")

            if k in (9, curses.KEY_BTAB):   # Tab / Shift-Tab — cycle tag names
                # A run of Tabs cycles one candidate list; any other key ends
                # the run (the stored text/pos no longer match the buffer), so
                # the next Tab starts a fresh completion from what you typed.
                comp = state.get("_tag_comp")
                if not (comp and comp["text"] == buf.text
                        and comp["pos"] == buf.pos):
                    start = token_start(buf.text, buf.pos)
                    comp = {"cands": tag_completions(buf.text[start:buf.pos]),
                            "i": -1, "text": buf.text, "pos": buf.pos}
                if comp["cands"]:
                    comp["i"] = ((comp["i"] + (1 if k == 9 else -1))
                                 % len(comp["cands"]))
                    buf.text, buf.pos = complete_token(
                        buf.text, buf.pos, comp["cands"][comp["i"]])
                    comp["text"], comp["pos"] = buf.text, buf.pos
                    state["tag_input"] = buf.text
                    refresh_tag_preview(state, buf)
                else:
                    push_msg("no tag matches")
                state["_tag_comp"] = comp
                continue

            r = buf.handle_key(k, stdscr.getch, esc_peek)
            state["tag_input"] = buf.text
            refresh_tag_preview(state, buf)

            if r == "cancel":
                state["tag_mode"] = False
                state["tag_input"] = ""
                state["_tag_preview"] = ""

            elif r == "submit":
                if filtered and 0 <= state["cur"] < len(filtered):
                    note = filtered[state["cur"]]
                    new_tags = parse_tag_input(state["tag_input"])
                    mod_ts = note.get("modificationDate")
                    added = add_tags_keep_date(note["path"], new_tags) if new_tags else []
                    if added:
                        record({"kind": "tags", "path": note["path"],
                                "added": added, "mod": mod_ts})
                        state["_last_tags"] = state["tag_input"].strip()
                        state["_last_repeat"] = "tags"
                        git_commit(f"tag: {_stem(note['path'])}")
                        refresh_notes()
                        state["_restore_path"] = note["path"]
                state["tag_mode"] = False
                state["tag_input"] = ""
                state["_tag_preview"] = ""

            continue

        # ----------------------------
        # Schedule prompt mode (intercepts all keys while active)
        # ----------------------------

        elif state["sched_mode"]:
            buf = prompt_buf(state, "sched_input")
            r = buf.handle_key(k, stdscr.getch, esc_peek)
            state["sched_input"] = buf.text

            if r == "cancel":
                state["sched_mode"] = False
                state["sched_input"] = ""

            elif r == "submit":
                if filtered and 0 <= state["cur"] < len(filtered):
                    note = filtered[state["cur"]]
                    if apply_schedule(state, note, state["sched_input"], record):
                        state["_last_sched"] = state["sched_input"].strip()
                        state["_last_repeat"] = "sched"
                        refresh_notes()
                state["sched_mode"] = False
                state["sched_input"] = ""

            continue

        # ----------------------------
        # Mouse drag-select (preview pane)
        # ----------------------------

        elif mouse_ok and k == curses.KEY_MOUSE:
            try:
                ev = curses.getmouse()
            except curses.error:
                continue
            if mouse_wheel_event(state, ev, filtered, w, h):
                continue
            cur_note = (filtered[state["cur"]]
                        if 0 <= state["cur"] < len(filtered) else None)
            msg, repaint = mouse_select_event(state, ev, cur_note,
                                              search_tokens(state.get("q", "")),
                                              w, h)
            if msg:
                # A copy result replaces whatever the bar showed — copy
                # notifications are one-at-a-time, never a stack.
                clear_msgs()
                push_msg(msg)
            if not repaint:
                # Hover noise with nothing selected: skip the redraw this
                # event would otherwise trigger (they arrive continuously
                # while the mouse moves over the window).
                state["_skip_frame"] = True

        # ----------------------------
        # Quit
        # ----------------------------

        elif key_matches(k, KEY["quit"]) and not state["search_mode"]:
            if not recipe_timer_quit_ok(stdscr):
                continue
            if 0 <= state["cur"] < len(filtered):
                save_cursor(filtered[state["cur"]]["path"])
            break

        # ----------------------------
        # Open note
        # ----------------------------

        elif key_matches(k, KEY["open"]) and filtered and not state["search_mode"]:
            open_selected(filtered[state["cur"]])

        elif key_matches(k, KEY["open_end"]) and filtered and not state["search_mode"]:
            open_selected(filtered[state["cur"]], end=True)

        # ----------------------------
        # Incremental search mode
        # ----------------------------

        elif k == 27 and not state["search_mode"] and (state["q"] or state["dup_mode"] is not None or state["trash_mode"] or state["review_mode"] or state["tagf"] is not None):
            cur_path = filtered[state["cur"]]["path"] if 0 <= state["cur"] < len(filtered) else None
            if state["q"]:
                # First ESC: clear the search filter, stay in the current view
                # and fall back to its natural order (relevance with no query).
                state["q"] = ""
                state["qf"] = -1
                state["sort"] = "relevance"
                if cur_path:
                    state["_restore_path"] = cur_path
            else:
                # Second ESC: leave the duplicates / trash / resurface /
                # tag-filter view for the notes list. (Trash paths don't exist
                # there, so don't try to keep the cursor on one.) A tag filter
                # entered from the tags view goes back there instead, with the
                # cursor on the tag it came from.
                was_trash = state["trash_mode"]
                reopen_focus = None
                if state["tagf"] is not None and state["tagf"].get("from_T"):
                    reopen_focus = state["tagf"]["tags"][0]
                state["dup_mode"] = None
                state["trash_mode"] = False
                state["review_mode"] = False
                state["tagf"] = None
                state["sort"] = "relevance"
                if cur_path and not was_trash:
                    state["_restore_path"] = cur_path
                if reopen_focus is not None:
                    sel = tags_view(stdscr, notes, focus=reopen_focus,
                                    ui=state["_tags_ui"])
                    if sel is MODAL_QUIT:
                        if not recipe_timer_quit_ok(stdscr):
                            continue
                        if cur_path:
                            save_cursor(cur_path)
                        break
                    if sel:
                        state["tagf"] = {"tags": [sel], "idx": -1, "from_T": True}
                        state.pop("_restore_path", None)
            state["cur"] = 0
            state["off"] = 0
            state["p_scroll"] = 0

        elif state["search_mode"]:
            # All editing lives in EditBuffer (the one editor shared with the
            # modal "/" filters and the tag/schedule prompts); this branch
            # only handles what's search-specific — list-cursor moves and the
            # open-or-create Enter. state["q"]/["q_pos"] stay the source of
            # truth for the rest of the app (draw, order_notes, external
            # resets), mirrored from the buffer after each key. Sync in first,
            # in case q was reset elsewhere since the last keypress.
            buf = prompt_buf(state, "q")

            if k == curses.KEY_DOWN:
                state["cur"] += 1
                state["p_scroll"] = 0
                continue
            if k == curses.KEY_UP:
                state["cur"] -= 1
                state["p_scroll"] = 0
                continue
            if _page_key_info(k)[0]:
                # Same preview paging as the main list — the EditBuffer has no
                # use for the page keys, so scrolling stays available while
                # you're still typing the query.
                cur_note = (filtered[state["cur"]]
                            if 0 <= state["cur"] < len(filtered) else None)
                preview_scroll_key(k, state, cur_note, w, h)
                continue

            r = buf.handle_key(k, stdscr.getch, esc_peek)
            state["q"] = buf.text
            state["q_pos"] = buf.pos

            if r == "cancel":
                state["search_mode"] = False
            elif r == "changed":
                state["cur"] = 0
                state["off"] = 0
                state["qf"] = -1        # a new query starts on all its terms
            elif r == "submit":
                state["search_mode"] = False
                if filtered:
                    open_selected(filtered[state["cur"]])
                elif state["q"].strip() and not (
                        state["review_mode"] or state["dup_mode"] is not None
                        or state["trash_mode"] or state["tagf"] is not None):
                    # "no match -> create a note from the query" only makes
                    # sense in the plain notes view, not while filtering a
                    # loops / duplicates / trash subset.
                    dest = new_note(state["q"].strip())
                    refresh_notes()
                    state["q"] = ""
                    state["qf"] = -1
                    state["q_pos"] = 0
                    state["cur"] = 0
                    state["off"] = 0
                    state["p_scroll"] = 0
                    if dest:
                        state["_restore_path"] = dest

            continue

        # ----------------------------
        # Enter search mode
        # ----------------------------

        elif key_matches(k, KEY["search"]):
            # `/` filters the current view (notes, trash, duplicates, or loops);
            # it no longer drops you out of the special views. Searching selects
            # the relevance sort (best matches first) until you pick another.
            state["search_mode"] = True
            state["q"] = ""
            state["qf"] = -1
            state["q_pos"] = 0
            state["cur"] = 0
            state["off"] = 0
            state["sort"] = "relevance"

        # ----------------------------
        # Navigation
        # ----------------------------

        elif k in NAV_KEYS:
            d = nav_delta(k, h - 2)
            if d == NAV_BOTTOM:
                state["cur"] = len(filtered) - 1
            elif d == NAV_SCREEN:
                state["cur"] = screen_target(k, state["off"], h - 2,
                                             len(filtered))
            else:
                state["cur"] += d
            state["p_scroll"] = 0
            clamp_scroll(state, filtered, h)

        elif k in CHORD_PREFIXES:
            stdscr.timeout(1000)   # fixed window for the chord's second key
            nxt = stdscr.getch()   # (the loop resets the timeout next iteration)
            act = CHORDS.get((k, nxt))

            if act == "goto_top":
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                clamp_scroll(state, filtered, h)

            elif act == "dups_view":
                if state["dup_mode"] is not None:
                    state["dup_mode"] = None
                elif state["_dups"]:
                    state["dup_mode"] = state["_dups"]
                state["tagf"] = None
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                state["sort"] = "relevance"

            elif act == "title_conflicts":
                # Walk every pending hand-retitle in one pass, so they're
                # cleared from wherever you are rather than one-at-a-time as
                # each note happens to be opened. ESC/q stops the walk and
                # leaves the rest pending.
                pending = list(state.get("_title_conflicts") or [])
                if not pending:
                    push_msg("no retitled notes to resolve")
                for note in pending:
                    # Each resolution rewrites and renames, so re-read the note
                    # by path rather than trusting the pre-walk snapshot.
                    cur = load_md(note["path"])
                    if not cur or not cur.get("title_conflict"):
                        continue
                    pick = choice_screen(stdscr, title_conflict_notice(cur),
                                         {"s": "sync", "k": "keep", "e": "edit"})
                    if pick is None:
                        break
                    if pick == "sync":
                        resolve_title_conflict(cur)
                    elif pick == "edit":
                        record(open_note(cur))
                refresh_notes()
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0

            elif act == "fixes":
                # Walk the notes left to fix (fix_list). r adopts the rest of
                # the unadopted ones without asking, while a note with only a
                # bad meetings: line still asks; ESC/q stops and leaves them
                # listed.
                pending = list(state.get("_fixes") or [])
                if not pending:
                    push_msg("no notes to fix")
                adopted, adopt_all = set(), False
                for i, note in enumerate(pending):
                    if not (adopt_all and note.get("unadopted")):
                        keys = {"e": "edit", "s": "skip"}
                        if note.get("unadopted"):
                            keys.update(a="adopt", r="all")
                        left = sum(1 for n in pending[i:] if n.get("unadopted"))
                        pick = choice_screen(stdscr, fix_notice(note, left), keys)
                        if pick is None:
                            break
                        if pick == "edit":
                            record(open_note(note))
                        if pick not in ("adopt", "all"):
                            continue
                        adopt_all = adopt_all or pick == "all"
                    if not edit_locked(note["path"]):
                        adopted.add(normalize_external_note(note["path"])
                                    or note["path"])
                refresh_notes()
                # A note whose only edit was modified: keeps its size and its
                # mtime, so the rescan above can't see it change; reload those.
                notes = [(load_md(n["path"]) or n)
                         if n.get("unadopted") and n["path"] in adopted else n
                         for n in notes]
                state["_fixes"] = fix_list(notes)
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0

            elif act == "trash_view":
                state["trash_mode"] = not state["trash_mode"]
                state["_trash"] = None
                state["dup_mode"] = None
                state["review_mode"] = False
                state["tagf"] = None
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                state["sort"] = "relevance"

            elif act == "hist_diff":
                if filtered:
                    if not open_hist_last(filtered[state["cur"]]):
                        push_msg("no earlier version of this note")
                    refresh_notes()

            elif act == "resurface":
                state["review_mode"] = not state["review_mode"]
                state["dup_mode"] = None
                state["trash_mode"] = False
                state["tagf"] = None
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                state["sort"] = "relevance"

        # ----------------------------
        # Preview scrolling
        # ----------------------------

        elif _page_key_info(k)[0]:
            cur_note = (filtered[state["cur"]]
                        if 0 <= state["cur"] < len(filtered) else None)
            preview_scroll_key(k, state, cur_note, w, h)

        # ----------------------------
        # Trash note
        # ----------------------------

        elif key_matches(k, KEY["trash"]) and filtered and not state["trash_mode"]:
            cur = state["cur"]
            note = filtered[cur]
            orig = note["path"]
            dest = trash_note(note)
            record({"kind": "trash", "orig": orig, "trash": dest})
            refresh_notes()
            state["cur"] = cur
            state["p_scroll"] = 0

        # ----------------------------
        # Resurface actions: snooze / mark done
        # ----------------------------

        elif key_matches(k, KEY["snooze"]) and state["review_mode"] and filtered:
            note = filtered[state["cur"]]
            nid = note["id"]
            before = state["_review"].get(nid)
            snooze_loop(state["_review"], nid)
            save_review(state["_review"])
            record({"kind": "defer", "id": nid, "path": note["path"],
                    "before": before, "after": state["_review"][nid]})
            refresh_notes()
            state["p_scroll"] = 0

        elif key_matches(k, KEY["schedule"]) and state["review_mode"] and filtered:
            state["sched_mode"] = True
            state["sched_input"] = ""

        elif key_matches(k, KEY["loop_done"]) and state["review_mode"] and filtered:
            note = filtered[state["cur"]]
            mod_ts = note.get("modificationDate")
            if remove_tag(note["path"], LOOP_TAG):
                git_commit(f"close loop: {title(note)}")
                record({"kind": "loop", "path": note["path"], "mod": mod_ts})
                refresh_notes()
            state["p_scroll"] = 0

        # ----------------------------
        # Tag note ( # to enter tags, . to repeat the last change )
        # ----------------------------

        elif key_matches(k, KEY["tag"]) and filtered and not state["trash_mode"]:
            state["tag_mode"] = True
            state["tag_input"] = ""
            state["_tag_comp"] = None
            state["_tag_preview"] = ""

        elif key_matches(k, KEY["tag_repeat"]) and filtered and repeatable(state) \
                and not state["trash_mode"]:
            note = filtered[state["cur"]]
            if repeatable(state) == "sched":
                # No _restore_path here, matching the S prompt: the note has
                # just left the due queue, so the cursor should fall onto the
                # next loop rather than chase the one already dealt with.
                if apply_schedule(state, note, state["_last_sched"], record):
                    refresh_notes()
            else:
                new_tags = parse_tag_input(state["_last_tags"])
                mod_ts = note.get("modificationDate")
                added = add_tags_keep_date(note["path"], new_tags) if new_tags else []
                if added:
                    record({"kind": "tags", "path": note["path"],
                            "added": added, "mod": mod_ts})
                    git_commit(f"tag: {_stem(note['path'])}")
                    refresh_notes()
                    state["_restore_path"] = note["path"]
                    state["p_scroll"] = 0

        # ----------------------------
        # Tag filter ( t = notes sharing the selected note's tags, ⇥ cycles
        # all -> each single tag; T = browse all tags )
        # ----------------------------

        elif key_matches(k, KEY["tag_filter"]) and filtered and not state["trash_mode"]:
            note = filtered[state["cur"]]
            ntags = shown_tags(note.get("tags"))
            if ntags:
                state["tagf"] = {"tags": ntags, "idx": -1}
                state["dup_mode"] = None
                state["review_mode"] = False
                state["sort"] = "relevance"
                state["q"] = ""
                state["qf"] = -1
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                # The source note matches its own tag set, so keep it selected.
                state["_restore_path"] = note["path"]

        elif k in (9, curses.KEY_BTAB):
            # Tab cycles a filter: which tag the view is narrowed to, or which
            # search term n/N steps through — the same all → each → all walk.
            # Where both are available, tab_in_search_in_tag_view says which
            # gets the unshifted key and the other takes Shift-Tab.
            terms = search_tokens(state["q"])
            in_tagf = state["tagf"] is not None
            tags_first = in_tagf and not tab_cycles_terms_in_tag_view()
            wants_tags = in_tagf and ((k == 9) == tags_first)
            if wants_tags:
                tf = state["tagf"]
                tf["idx"] = tf["idx"] + 1 if tf["idx"] + 1 < len(tf["tags"]) else -1
                cur_path = filtered[state["cur"]]["path"] if 0 <= state["cur"] < len(filtered) else None
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                if cur_path:
                    state["_restore_path"] = cur_path   # keep selection if it still matches
            elif not cycle_term(state, terms, 1 if k == 9 else -1):
                push_msg("one search term — nothing to cycle" if terms
                         else "no search — / first")

        elif key_matches(k, KEY["help"]):
            if help_view(stdscr) is MODAL_QUIT and recipe_timer_quit_ok(stdscr):
                if filtered and 0 <= state["cur"] < len(filtered):
                    save_cursor(filtered[state["cur"]]["path"])
                break

        elif key_matches(k, KEY["recipe"]) and filtered and not state["trash_mode"]:
            note = filtered[state["cur"]]
            setting = config_get("recipe_tags", "recipe")
            if not has_recipe_tag(note.get("tags"), setting):
                wanted = " ".join("#" + t.lstrip("#") for t in re.split(r"[,\s]+", setting) if t)
                push_msg("recipe mode is for notes tagged " + wanted + " (recipe_tags)")
            else:
                r = recipe_view(stdscr, note, KEY["recipe"])
                # Enter: edit the note on the page being read, then back
                # into recipe mode on the same page
                # f on a link: a recipe opens in recipe mode, and leaving it
                # comes back here; another note opens in the editor
                back = []       # (note, resume) of the recipes f left
                while isinstance(r, tuple) or (r is None and back):
                    if r is None:
                        note, resume = back.pop()
                    elif r[0] == "edit":
                        _e, line, resume = r
                        act = open_note(note, line=line)
                        record(act)
                        refresh_notes()
                        at_path = act["path"] if act else note["path"]   # a new title renames it
                        note = next((m for m in notes if m["path"] == at_path), note)
                    else:
                        _f, fname, resume = r
                        target = next((m for m in notes
                                       if os.path.basename(m["path"]).lower() == fname.lower()), None)
                        if target is not None and has_recipe_tag(target.get("tags"), setting):
                            back.append((note, resume))
                            note, resume = target, None
                        elif target is not None:
                            record(open_note(target))
                            refresh_notes()
                    state["_restore_path"] = note["path"]
                    r = recipe_view(stdscr, note, KEY["recipe"], resume=resume)
                if r is MODAL_QUIT:
                    save_cursor(note["path"])
                    break

        elif key_matches(k, KEY["backlinks"]) and filtered and not state["trash_mode"]:
            sel = backlinks_view(stdscr, notes, filtered[state["cur"]])
            if sel is MODAL_QUIT:
                if not recipe_timer_quit_ok(stdscr):
                    continue
                if 0 <= state["cur"] < len(filtered):
                    save_cursor(filtered[state["cur"]]["path"])
                break
            if sel:
                # Jump to the chosen note in the plain notes list (it may not
                # be visible in the current view/filter).
                state["dup_mode"] = None
                state["review_mode"] = False
                state["trash_mode"] = False
                state["tagf"] = None
                state["q"] = ""
                state["qf"] = -1
                state["sort"] = "relevance"
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0
                state["_restore_path"] = sel

        elif key_matches(k, KEY["tag_browse"]) and not state["trash_mode"]:
            sel = tags_view(stdscr, notes, ui=state["_tags_ui"])
            if sel is MODAL_QUIT:
                if not recipe_timer_quit_ok(stdscr):
                    continue
                if filtered and 0 <= state["cur"] < len(filtered):
                    save_cursor(filtered[state["cur"]]["path"])
                break
            if sel:
                # from_T: ESC from this filter goes back to the tags view
                # (cursor on the tag) rather than to the notes list.
                state["tagf"] = {"tags": [sel], "idx": -1, "from_T": True}
                state["dup_mode"] = None
                state["review_mode"] = False
                state["sort"] = "relevance"
                state["q"] = ""
                state["qf"] = -1
                state["cur"] = 0
                state["off"] = 0
                state["p_scroll"] = 0

        # ----------------------------
        # Sort mode
        # ----------------------------

        elif key_matches(k, KEY["sort"]):
            if state["sort"] in SORTS:
                idx = SORTS.index(state["sort"])
                state["sort"] = SORTS[(idx + 1) % len(SORTS)]
            else:  # leaving the default "relevance" sort
                state["sort"] = SORTS[0]

        # reverse sort
        elif key_matches(k, KEY["sort_reverse"]):
            state["rev"] = not state["rev"]

        # undo: reverse most-recent recorded action (trash, loop-close, edit,
        # tag, or defer — snooze/schedule)
        elif key_matches(k, KEY["undo"]):
            if state["trash_mode"] and filtered and 0 <= state["cur"] < len(filtered):
                restore_note(filtered[state["cur"]])
                refresh_notes()
                state["cur"] = max(0, state["cur"] - 1)
            elif state["_undo"]:
                nxt = state["_undo"][-1]
                foreign = nxt.get("sess") and nxt["sess"] != SESSION_ID
                # _xsess_armed is always None here — an armed keystroke is
                # consumed (and disarmed) by the prompt block before dispatch.
                if foreign:
                    xsess_arm("undo", nxt["sess"])
                else:
                    undo_step()
            elif not state["trash_mode"]:
                push_msg("nothing to undo")

        # redo: re-apply most-recently-undone action (Ctrl-R by default)
        elif key_matches(k, KEY["redo"]):
            if state["_redo"]:
                nxt = state["_redo"][-1]
                foreign = nxt.get("sess") and nxt["sess"] != SESSION_ID
                if foreign:
                    xsess_arm("redo", nxt["sess"])
                else:
                    redo_step()
            else:
                push_msg("nothing to redo")

        # next / previous search match in the preview pane (n/N, as in Vim —
        # which is also what n/N do once Enter opens the note there)
        elif key_matches(k, KEY["match_next"]) or key_matches(k, KEY["match_prev"]):
            cur_note = filtered[state["cur"]] if 0 <= state["cur"] < len(filtered) else None
            step = 1 if key_matches(k, KEY["match_next"]) else -1
            toks = highlight_tokens(cur_note, search_tokens(state["q"]), state)
            if not match_step(state, cur_note, toks, w, h, step):
                push_msg("no matches to step through" if state["q"]
                         else "no search — / first")

        # new note
        elif key_matches(k, KEY["new"]):
            dest = new_note()
            refresh_notes()
            state["cur"] = 0
            state["off"] = 0
            state["p_scroll"] = 0
            if dest:
                state["_restore_path"] = dest

        # resolve conflict
        elif key_matches(k, KEY["conflict"]):
            conflicts = find_conflicts()
            if conflicts:
                original, conflict = conflicts[0]
                resolve_conflict(original, conflict)
                refresh_notes()
            else:
                push_msg("no conflicts to resolve")

        # history
        elif key_matches(k, KEY["hist_browse"]) and filtered:
            hist_view(stdscr, filtered[state["cur"]])
            refresh_notes()


def load_notes_dir():
    v = config_get("notes_dir")
    return os.path.expanduser(v) if v else None


def save_notes_dir(path):
    global _config_cache
    os.makedirs(os.path.dirname(_config_file()), exist_ok=True)
    # Preserve any other config lines (e.g. tag_editor.* rules); only replace
    # the notes_dir line.
    lines = []
    try:
        with open(_config_file(), "r", encoding="utf-8") as f:
            lines = [ln for ln in f if not ln.strip().startswith("notes_dir=")]
    except FileNotFoundError:
        pass
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"notes_dir={path}\n")
    with open(_config_file(), "w", encoding="utf-8") as f:
        f.writelines(lines)
    _config_cache = None   # written file differs from any cached parse


def prompt_notes_dir(current=None):
    default = current or os.path.expanduser("~/notes")
    if current:
        print(f"notoj: notes directory not found: {current}")
    else:
        print("notoj: no notes directory configured.")
    while True:
        print(f"Notes directory [{default}]: ", end="", flush=True)
        ans = input().strip()
        path = os.path.expanduser(ans if ans else default)
        if os.path.isdir(path):
            return path
        print(f"  '{path}' does not exist. Create it? [y/N] ", end="", flush=True)
        if input().strip().lower() == "y":
            os.makedirs(path)
            return path


def offer_simplenote_import(notes_dir):
    if glob.glob(os.path.join(notes_dir, "*.md")):
        return

    script = os.path.join(SCRIPT_DIR, "scripts", "simplenote_convert_to_md.py")
    if not os.path.exists(script):
        return

    print("Notes directory is empty. Import from a Simplenote export? [y/N] ", end="", flush=True)
    if input().strip().lower() != "y":
        return

    print("Path to Simplenote export directory: ", end="", flush=True)
    export_dir = os.path.expanduser(input().strip())
    if not os.path.isdir(export_dir):
        print(f"  '{export_dir}' not found, skipping import.")
        return

    subprocess.run([sys.executable, script, export_dir, notes_dir])


def _launch_ui(run, *args):
    """Start curses with the two failure modes handled: a missing TERM gets
    a workable default (cron/systemd/containers often have none), and a
    terminal whose terminfo can't be loaded exits with a one-line message
    instead of a setupterm traceback."""
    if not os.environ.get("TERM"):
        os.environ["TERM"] = "xterm-256color"
    try:
        curses.wrapper(run, *args)
    except curses.error as e:
        sys.stderr.write("notoj: can't start a UI on TERM=%s: %s\n"
                         % (os.environ.get("TERM", ""), e))
        sys.exit(2)


def main():
    global NOTES_DIR, TRASH_DIR, STATE_FILE, REVIEW_FILE, UNDO_LOG, SESSION_ID

    # Honor the user's locale so curses decodes/encodes UTF-8: without this,
    # multibyte input (Arabic, accents, emoji) and output are mishandled.
    locale.setlocale(locale.LC_ALL, "")

    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(HELP)
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        print(f"notoj {VERSION}")
        sys.exit(0)

    # Validate CLI imports up here, while there is still a terminal to print an
    # error to — the copy itself happens inside run(), once git is initialized.
    try:
        imports, move, _ = parse_import_args(sys.argv[1:])
    except ValueError as e:
        print(f"notoj: {e}", file=sys.stderr)
        sys.exit(2)

    saved = load_notes_dir()
    if saved and os.path.isdir(saved):
        NOTES_DIR = saved
    else:
        NOTES_DIR = prompt_notes_dir(saved)
        save_notes_dir(NOTES_DIR)

    TRASH_DIR = os.path.join(NOTES_DIR, ".trash")
    STATE_FILE = os.path.join(NOTES_DIR, ".notoj_state")
    REVIEW_FILE = os.path.join(NOTES_DIR, ".notoj_review.json")
    os.environ["NOTOJ_NOTES_DIR"] = NOTES_DIR

    # Undo journal: local to this machine (NEVER the synced tree), keyed by
    # notes dir; session id stamps each persisted action with its origin.
    UNDO_LOG = undo_log_path()
    SESSION_ID = f"{os.getpid()}-{int(time.time())}"
    if config_bool("undo.persist", True):
        try:
            os.makedirs(os.path.dirname(UNDO_LOG), exist_ok=True)
        except OSError:
            pass

    offer_simplenote_import(NOTES_DIR)

    try:
        _launch_ui(run, imports, move)
    finally:
        set_cursor_style(0)  # don't leave a blinking block in the shell
        _drag_motion(False)  # don't leave drag-motion reporting enabled
        set_term_title("")   # give the title back to the shell
        log_event({"t": "session", "ev": "quit", "sess": SESSION_ID})


if __name__ == "__main__":
    main()
