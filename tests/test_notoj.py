"""Tests for notoj — pure-logic and filesystem functions."""

import contextlib
import json
import shlex
import importlib.machinery
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Import notoj as a module without running __main__
# ---------------------------------------------------------------------------

# Stub curses before loading so the module-level import doesn't fail in
# headless environments.
curses_stub = types.ModuleType("curses")
curses_stub.error = Exception
curses_stub.KEY_DOWN = 258
curses_stub.KEY_UP = 259
curses_stub.KEY_NPAGE = 338
curses_stub.KEY_PPAGE = 339
curses_stub.KEY_BACKSPACE = 263
curses_stub.KEY_LEFT = 260
curses_stub.KEY_RIGHT = 261
curses_stub.KEY_HOME = 262
curses_stub.KEY_END = 360
# Video-attribute constants referenced at module load (and inside draw code).
for _i, _attr in enumerate(("A_NORMAL", "A_BOLD", "A_UNDERLINE", "A_REVERSE",
                            "A_DIM", "A_ITALIC")):
    setattr(curses_stub, _attr, 1 << _i)
curses_stub.color_pair = lambda n: n << 8   # distinct int per pair, for | attrs
curses_stub.keyname = lambda k: _keyname_stub(k)
curses_stub.KEY_SNEXT = 396
curses_stub.KEY_SPREVIOUS = 398
# Mouse bits (real ncurses values) for the drag-select code paths.
curses_stub.KEY_MOUSE = 631
curses_stub.BUTTON1_RELEASED = 0x001
curses_stub.BUTTON1_PRESSED = 0x002
curses_stub.REPORT_MOUSE_POSITION = 0x08000000
curses_stub.BUTTON4_PRESSED = 0x010000     # wheel up
curses_stub.BUTTON5_PRESSED = 0x200000     # wheel down
curses_stub.doupdate = lambda: None
# Extended terminfo capability keys: ncurses assigns their keycodes
# dynamically (they differ per TERM), so tests pick arbitrary codes and rely
# on the keyname, exactly as the app does. Names mirror what real ncurses
# reports on xterm-256color / tmux-256color for the modifier chords.
curses_stub.KEY_KNXT = 548                 # Shift+PgDn via extended cap
curses_stub.KEY_KNXT3 = 549                # Alt+Next/PgDn
curses_stub.KEY_KNXT5 = 551                # Ctrl+Next/PgDn
curses_stub.KEY_KPRV3 = 554                # Alt+Prev/PgUp
curses_stub.KEY_KPRV5 = 556                # Ctrl+Prev/PgUp
sys.modules.setdefault("curses", curses_stub)


def _keyname_stub(k):
    """bytes keyname mirroring real ncurses: standard keys carry the KEY_
    prefix, extended terminfo capabilities use their cap name (b'kNXT3'),
    printables are the single byte itself."""
    names = {
        curses_stub.KEY_NPAGE: b"KEY_NPAGE",
        curses_stub.KEY_PPAGE: b"KEY_PPAGE",
        curses_stub.KEY_SNEXT: b"KEY_SNEXT",
        curses_stub.KEY_SPREVIOUS: b"KEY_SPREVIOUS",
        curses_stub.KEY_KNXT: b"kNXT",
        curses_stub.KEY_KNXT3: b"kNXT3",
        curses_stub.KEY_KNXT5: b"kNXT5",
        curses_stub.KEY_KPRV3: b"kPRV3",
        curses_stub.KEY_KPRV5: b"kPRV5",
    }
    if k in names:
        return names[k]
    if 32 < k < 127:                      # printable ASCII
        return bytes((k,))
    return str(k).encode("ascii")

# Color-setup surface used by init_colors (benign defaults; the monochrome
# tests override these per-test to inject failures).
curses_stub.COLORS = 256
curses_stub.start_color = lambda: None
curses_stub.use_default_colors = lambda: None
curses_stub.init_pair = lambda n, fg, bg: None
for _i, _cname in enumerate(("COLOR_BLACK", "COLOR_RED", "COLOR_GREEN",
                             "COLOR_YELLOW", "COLOR_BLUE", "COLOR_MAGENTA",
                             "COLOR_CYAN", "COLOR_WHITE")):
    setattr(curses_stub, _cname, _i)

_here = os.path.dirname(os.path.abspath(__file__))
_root = os.path.dirname(_here)
_notoj_path = os.path.join(_root, "notoj.py")
loader = importlib.machinery.SourceFileLoader("notoj", _notoj_path)
notoj = types.ModuleType("notoj")
notoj.__file__ = _notoj_path
loader.exec_module(notoj)

# Helpers to make a minimal note dict.
def make_note(title="", content="", tags=None, modified=0.0, created=0.0, path="/tmp/test.md"):
    return {
        "path": path,
        "title": title,
        "content": content,
        "tags": tags or [],
        "system_tags": [],
        "modificationDate": modified,
        "creationDate": created,
        "id": "test-id",
        "version": "1",
    }


def body_lines(text, width):
    """Just the row text of preview_source_rows, for the tests that care about
    what a note wraps to and not about which source line each row came from."""
    return [r[0] for r in notoj.preview_source_rows(text, width)]


def md_entries(raw, base_attr, state=None):
    """Per-character ``(logical, drawn, attr)`` view of one preview row.

    The app renders in runs — one write per stretch of row that looks the same
    — because grouping per-character entries was most of a frame. These tests
    are mostly about what happens to a particular character, so they read that
    view back out of the runs here; doing so also asserts that the runs spell
    the row correctly."""
    return [(c, c + notoj.MD_STRIKE if struck else c, attr)
            for text, attr, struck in notoj._md_runs(raw, base_attr, state)
            for c in text]


# ---------------------------------------------------------------------------
# yaml_scalar
# ---------------------------------------------------------------------------

class TestYamlScalar(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(notoj.yaml_scalar(""), '""')

    def test_plain_string(self):
        self.assertEqual(notoj.yaml_scalar("hello"), "hello")

    def test_colon_triggers_quote(self):
        result = notoj.yaml_scalar("http://example.com")
        self.assertTrue(result.startswith('"') and result.endswith('"'))

    def test_hash_triggers_quote(self):
        result = notoj.yaml_scalar("foo#bar")
        self.assertTrue(result.startswith('"') and result.endswith('"'))

    def test_yaml_booleans_quoted(self):
        for kw in ("true", "false", "yes", "no", "null", "~"):
            with self.subTest(kw=kw):
                result = notoj.yaml_scalar(kw)
                self.assertTrue(result.startswith('"'), f"{kw!r} not quoted")

    def test_yaml_booleans_case_insensitive(self):
        for kw in ("True", "FALSE", "YES", "Null"):
            with self.subTest(kw=kw):
                result = notoj.yaml_scalar(kw)
                self.assertTrue(result.startswith('"'), f"{kw!r} not quoted")

    def test_leading_single_quote(self):
        result = notoj.yaml_scalar("'foo")
        self.assertTrue(result.startswith('"'))

    def test_leading_percent(self):
        result = notoj.yaml_scalar("%TAG")
        self.assertTrue(result.startswith('"'))

    def test_backslash_and_quote_escaped(self):
        # Colon triggers quoting; embedded quote must be escaped.
        result = notoj.yaml_scalar('note: say "hi"')
        self.assertTrue(result.startswith('"') and result.endswith('"'))
        self.assertIn('\\"hi\\"', result)

    def test_backslash_escaped(self):
        # Colon triggers quoting; embedded backslash must be escaped.
        result = notoj.yaml_scalar("path: a\\b")
        self.assertTrue(result.startswith('"') and result.endswith('"'))
        self.assertIn("\\\\", result)

    def test_normal_no_quotes(self):
        for s in ("hello world", "dentist", "my note", "A little bit on myself"):
            with self.subTest(s=s):
                result = notoj.yaml_scalar(s)
                self.assertFalse(result.startswith('"'), f"{s!r} should not be quoted")


# ---------------------------------------------------------------------------
# slugify
# ---------------------------------------------------------------------------

class TestSlugify(unittest.TestCase):
    def test_slash_becomes_dash(self):
        # "gifts/presents" → "gifts-presents"
        self.assertEqual(notoj.slugify("gifts/presents"), "gifts-presents")

    def test_backslash_becomes_dash(self):
        self.assertEqual(notoj.slugify("a\\b"), "a-b")

    def test_colon_becomes_dash(self):
        self.assertEqual(notoj.slugify("a:b"), "a-b")

    def test_null_byte_becomes_dash(self):
        self.assertEqual(notoj.slugify("a\x00b"), "a-b")

    def test_leading_dot_stripped(self):
        self.assertEqual(notoj.slugify(".hidden"), "hidden")

    def test_trailing_dash_stripped(self):
        # A title that ends with a slash becomes a trailing dash which gets stripped.
        result = notoj.slugify("note/")
        self.assertFalse(result.endswith("-"), f"Trailing dash not stripped: {result!r}")

    def test_multiple_spaces_collapsed(self):
        self.assertEqual(notoj.slugify("a  b   c"), "a b c")

    def test_empty_returns_untitled(self):
        self.assertEqual(notoj.slugify(""), "untitled")

    def test_only_slashes_returns_untitled(self):
        self.assertEqual(notoj.slugify("///"), "untitled")

    def test_url_title(self):
        # Long URL-like title should be preserved (no stripping beyond /, \, :, \0)
        result = notoj.slugify("https://example.com/path")
        self.assertIn("example.com", result)

    def test_arabic_title_preserved(self):
        result = notoj.slugify("سكرابل")
        self.assertEqual(result, "سكرابل")

    def test_comma_and_hyphen_preserved(self):
        # "10-1, 4-10" → "10-1, 4-10" (no stripping of commas, hyphens, spaces)
        self.assertEqual(notoj.slugify("10-1, 4-10"), "10-1, 4-10")

    def test_question_mark_becomes_dash(self):
        # "?" is illegal on Android/FAT storage; a trailing one is stripped.
        self.assertEqual(notoj.slugify("Why tech?"), "Why tech")
        self.assertEqual(notoj.slugify("a?b"), "a-b")

    def test_double_quote_becomes_dash(self):
        # '"' is illegal on Android/Windows storage.
        self.assertEqual(notoj.slugify('say "hi" there'), "say -hi- there")

    def test_windows_android_illegal_chars_become_dash(self):
        # < > | * are all rejected by Android/FAT filesystems.
        for ch in "<>|*":
            self.assertEqual(notoj.slugify(f"a{ch}b"), "a-b",
                             f"char {ch!r} not sanitized")

    def test_control_char_becomes_dash(self):
        # Tabs/newlines collapse via \s; other control chars must still go.
        self.assertEqual(notoj.slugify("a\x07b"), "a-b")

    def test_trailing_dot_stripped(self):
        # Trailing dots are illegal on Windows and stripped by Android.
        result = notoj.slugify("note.")
        self.assertFalse(result.endswith("."), f"Trailing dot not stripped: {result!r}")
        self.assertEqual(result, "note")

    def test_only_illegal_chars_returns_untitled(self):
        self.assertEqual(notoj.slugify('???'), "untitled")


# ---------------------------------------------------------------------------
# derive_title
# ---------------------------------------------------------------------------

class TestDeriveTitle(unittest.TestCase):
    def test_plain_first_line(self):
        self.assertEqual(notoj.derive_title("Hello world\nbody"), "Hello world")

    def test_strips_h1_marker(self):
        self.assertEqual(notoj.derive_title("# Hello world\n"), "Hello world")

    def test_strips_deeper_heading(self):
        self.assertEqual(notoj.derive_title("### Sub heading"), "Sub heading")

    def test_skips_leading_blank_lines(self):
        self.assertEqual(notoj.derive_title("\n\n# Title\n"), "Title")

    def test_hash_without_space_kept(self):
        # Not an ATX heading (no space) — leave it alone.
        self.assertEqual(notoj.derive_title("#hashtag"), "#hashtag")

    def test_empty_body(self):
        self.assertEqual(notoj.derive_title(""), "")

    def test_capped_at_title_max(self):
        long = "# " + "x" * 200
        self.assertEqual(len(notoj.derive_title(long)), notoj.TITLE_MAX)


# ---------------------------------------------------------------------------
# iso_to_ts
# ---------------------------------------------------------------------------

class TestIsoToTs(unittest.TestCase):
    def test_valid_iso(self):
        ts = notoj.iso_to_ts("2013-10-08T13:08:43Z")
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        self.assertEqual(dt.year, 2013)
        self.assertEqual(dt.month, 10)
        self.assertEqual(dt.day, 8)

    def test_empty_string(self):
        self.assertEqual(notoj.iso_to_ts(""), 0.0)

    def test_none(self):
        self.assertEqual(notoj.iso_to_ts(None), 0.0)

    def test_invalid_format(self):
        self.assertEqual(notoj.iso_to_ts("not-a-date"), 0.0)

    def test_partial_iso(self):
        self.assertEqual(notoj.iso_to_ts("2013-10-08"), 0.0)


# ---------------------------------------------------------------------------
# parse_frontmatter
# ---------------------------------------------------------------------------

class TestParseFrontmatter(unittest.TestCase):
    def _parse(self, text):
        return notoj.parse_frontmatter(text)

    def test_simple_key_value(self):
        fm = "id: abc123\ncreated: 2013-10-08T13:08:43Z\n"
        result = self._parse(fm)
        self.assertEqual(result["id"], "abc123")
        self.assertEqual(result["created"], "2013-10-08T13:08:43Z")

    def test_empty_list_bracket(self):
        result = self._parse("tags: []\n")
        self.assertEqual(result["tags"], [])

    def test_empty_list_block(self):
        result = self._parse("tags:\n")
        self.assertEqual(result["tags"], [])

    def test_unindented_and_quoted_block_items(self):
        # Other tools write the dash flush left, and may single-quote items.
        result = self._parse("tags:\n- foo\n- 'bar baz'\n- \"qux\"\nid: x\n")
        self.assertEqual(result["tags"], ["foo", "bar baz", "qux"])
        self.assertEqual(result["id"], "x")

    def test_list_with_items(self):
        fm = "tags:\n  - foo\n  - bar\n"
        result = self._parse(fm)
        self.assertEqual(result["tags"], ["foo", "bar"])

    def test_inline_flow_list_single(self):
        result = self._parse("tags: [travel]\n")
        self.assertEqual(result["tags"], ["travel"])

    def test_inline_flow_list_multiple(self):
        result = self._parse("tags: [travel, work, urgent]\n")
        self.assertEqual(result["tags"], ["travel", "work", "urgent"])

    def test_inline_flow_list_extra_spaces(self):
        result = self._parse("tags: [ a ,  b ]\n")
        self.assertEqual(result["tags"], ["a", "b"])

    def test_inline_flow_list_trailing_comma(self):
        result = self._parse("tags: [foo, ]\n")
        self.assertEqual(result["tags"], ["foo"])

    def test_inline_flow_list_quoted_comma(self):
        result = self._parse('tags: ["a, b", c]\n')
        self.assertEqual(result["tags"], ["a, b", "c"])

    def test_inline_flow_list_escaped_quote(self):
        # A backslash-escaped quote inside a double-quoted item must not
        # close the quote early and split the item at its comma.
        result = notoj.parse_frontmatter(
            'tags: [plain, "he said \\"hi\\", really", \'single\']')
        self.assertEqual(result["tags"],
                         ["plain", 'he said "hi", really', "single"])

    def test_inline_flow_list_empty(self):
        result = self._parse("tags: [ ]\n")
        self.assertEqual(result["tags"], [])

    def test_quoted_value(self):
        fm = 'title: "10-1, 4-10"\n'
        result = self._parse(fm)
        self.assertEqual(result["title"], "10-1, 4-10")

    def test_quoted_value_with_escaped_quote(self):
        fm = 'title: "say \\"hello\\""\n'
        result = self._parse(fm)
        self.assertEqual(result["title"], 'say "hello"')

    def test_quoted_value_with_escaped_backslash(self):
        fm = 'title: "a\\\\b"\n'
        result = self._parse(fm)
        self.assertEqual(result["title"], "a\\b")

    def test_line_without_colon_skipped(self):
        result = self._parse("justtext\nid: abc\n")
        self.assertNotIn("justtext", result)
        self.assertEqual(result["id"], "abc")

    def test_system_tags_list(self):
        fm = "system_tags:\n  - markdown\n"
        result = self._parse(fm)
        self.assertEqual(result["system_tags"], ["markdown"])

    def test_version_string(self):
        result = self._parse("version: 3\n")
        self.assertEqual(result["version"], "3")

    def test_uuid_style_id(self):
        result = self._parse("id: 07f37aab-cfd6-49ae-b85e-36f7d79419ed\n")
        self.assertEqual(result["id"], "07f37aab-cfd6-49ae-b85e-36f7d79419ed")

    def test_base64_style_id(self):
        result = self._parse("id: agtzaW1wbGUtbm90ZXINCxIETm90ZRia5L8GDA\n")
        self.assertEqual(result["id"], "agtzaW1wbGUtbm90ZXINCxIETm90ZRia5L8GDA")

    def test_title_with_colon_in_value(self):
        # When the raw value after "title:" still has a colon, only partition on first
        fm = "title: foo: bar\n"
        result = self._parse(fm)
        self.assertEqual(result["title"], "foo: bar")


# ---------------------------------------------------------------------------
# load_md
# ---------------------------------------------------------------------------

class TestLoadMd(unittest.TestCase):
    def _write(self, tmp_dir, name, content):
        path = os.path.join(tmp_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    @contextlib.contextmanager
    def _notes_dir(self, d):
        """Point notoj's module-global NOTES_DIR at a temp dir for the block.

        Renames resolve their destination through unique_dest(), which falls
        back to NOTES_DIR — empty at import, so a test that renames a note
        without this writes the result into the repo working tree."""
        old = notoj.NOTES_DIR
        notoj.NOTES_DIR = d
        try:
            yield
        finally:
            notoj.NOTES_DIR = old

    def test_valid_note(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2026-05-10T07:17:33Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "My note title\n"
                "\n"
                "Body text.\n"
            ))
            n = notoj.load_md(path)
            self.assertIsNotNone(n)
            self.assertEqual(n["title"], "My note title")
            self.assertEqual(n["id"], "abc")
            self.assertGreater(n["modificationDate"], 0)
            # 7 frontmatter lines + the blank line after them: the body's
            # first line is file line 9, i.e. index 8.
            self.assertEqual(n["body_line"], 8)
            self.assertEqual(n["content"].split("\n")[0], "My note title")

    def test_no_frontmatter_delimiter(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", "Just plain text\n")
            self.assertIsNone(notoj.load_md(path))

    def test_unclosed_frontmatter(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", "---\nid: abc\n")
            self.assertIsNone(notoj.load_md(path))

    def test_loads_with_utf8_bom(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bom.md")
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(
                    "---\n"
                    "id: abc\n"
                    "title: BOM note\n"
                    "modified: 2026-05-10T07:17:33Z\n"
                    "---\n"
                    "\n"
                    "BOM note\n"
                )
            n = notoj.load_md(path)
            self.assertIsNotNone(n)
            self.assertEqual(n["title"], "BOM note")
            self.assertEqual(n["id"], "abc")

    def test_loads_with_crlf_line_endings(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "crlf.md")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(
                    "---\r\n"
                    "id: abc\r\n"
                    "title: CRLF note\r\n"
                    "modified: 2026-05-10T07:17:33Z\r\n"
                    "---\r\n"
                    "\r\n"
                    "CRLF note\r\n"
                )
            n = notoj.load_md(path)
            self.assertIsNotNone(n)
            self.assertEqual(n["title"], "CRLF note")
            self.assertEqual(n["id"], "abc")

    def test_title_from_frontmatter_when_body_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", (
                "---\n"
                "id: abc\n"
                "title: Fallback Title\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
            ))
            n = notoj.load_md(path)
            self.assertIsNotNone(n)
            self.assertEqual(n["title"], "Fallback Title")

    def test_body_title_overrides_frontmatter(self):
        # The filename is the slug of the title notoj last adopted, so this is
        # a plain body edit: the first line moved on, title: has not been
        # touched, and the derived title wins as it always has.
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "Old Title.md", (
                "---\n"
                "id: abc\n"
                "title: Old Title\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "New Title\n"
            ))
            n = notoj.load_md(path)
            self.assertEqual(n["title"], "New Title")
            self.assertFalse(n["title_conflict"])

    def _retitled_note(self, d, name="Old Title.md"):
        """A note retitled by hand: title: says one thing, the first body line
        (and so the filename notoj derived from it) still says the old one."""
        return self._write(d, name, (
            "---\n"
            "id: abc\n"
            "title: Hand Typed Title\n"
            "created: 2013-10-08T13:08:43Z\n"
            "modified: 2013-10-08T13:08:43Z\n"
            "version: 1\n"
            "tags: []\n"
            "---\n"
            "\n"
            "Old Title\n"
            "\n"
            "body text\n"
        ))

    def test_hand_edited_title_is_flagged_and_wins(self):
        with tempfile.TemporaryDirectory() as d:
            n = notoj.load_md(self._retitled_note(d))
            self.assertTrue(n["title_conflict"])
            # The typed title is what the list and search show, not the line
            # the edit was about to be reverted to.
            self.assertEqual(n["title"], "Hand Typed Title")
            self.assertEqual(n["body_title"], "Old Title")

    def test_collision_suffix_is_not_a_hand_edit(self):
        # unique_dest appends " (2)" without the title changing, so the stem
        # comparison has to look past it.
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "Old Title (2).md", (
                "---\n"
                "id: abc\n"
                "title: Old Title\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "New Title\n"
            ))
            n = notoj.load_md(path)
            self.assertFalse(n["title_conflict"])
            self.assertEqual(n["title"], "New Title")

    def test_missing_title_field_is_not_a_hand_edit(self):
        # An externally-produced file with no title: at all backfills normally.
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "whatever.md", (
                "---\n"
                "id: abc\n"
                "tags: []\n"
                "---\n"
                "\n"
                "Real Title\n"
            ))
            n = notoj.load_md(path)
            self.assertFalse(n["title_conflict"])
            self.assertEqual(n["title"], "Real Title")

    def test_normalize_external_note_preserves_hand_edited_title(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._retitled_note(d)
            with self._notes_dir(d):
                out = notoj.normalize_external_note(path)
            # Neither reverted nor renamed out from under the user.
            self.assertEqual(os.path.basename(out), "Old Title.md")
            text = open(out, encoding="utf-8").read()
            self.assertIn("title: Hand Typed Title", text)
            self.assertIn("\nOld Title\n", text)

    def test_resolve_title_conflict_rewrites_first_line_and_renames(self):
        with tempfile.TemporaryDirectory() as d:
            n = notoj.load_md(self._retitled_note(d))
            out = notoj.resolve_title_conflict(n)
            # Syncing settles the conflict *and* lets the filename catch up.
            self.assertEqual(os.path.basename(out), "Hand Typed Title.md")
            after = notoj.load_md(out)
            self.assertFalse(after["title_conflict"])
            self.assertEqual(after["body_title"], "Hand Typed Title")
            self.assertIn("body text", after["content"])

    def _title_lines(self, path):
        text = open(path, encoding="utf-8").read()
        fm = text[4:text.find("\n---\n", 4)].splitlines()
        return [l for l in fm if l.startswith("title:")]

    def test_check_rename_writes_exactly_one_title_line(self):
        # Regression: notoj writes id: before title:, and the "note has no
        # title yet" fallback keyed off the id: line fired before the loop
        # reached the real title: line — so every retitle left two of them.
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "Old Title.md", (
                "---\n"
                "id: abc\n"
                "title: Old Title\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "New Title\n"
            ))
            with self._notes_dir(d):
                out = notoj.check_rename(notoj.load_md(path))
            self.assertEqual(self._title_lines(out), ["title: New Title"])

    def test_check_rename_still_inserts_a_missing_title(self):
        # The fallback the duplicate fix narrowed must keep working for a note
        # whose frontmatter genuinely carries no title: line.
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "x.md", (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "Real Title\n"
            ))
            with self._notes_dir(d):
                out = notoj.check_rename(notoj.load_md(path))
            self.assertEqual(self._title_lines(out), ["title: Real Title"])

    def test_duplicate_title_lines_collapse_to_the_resolved_value(self):
        # parse_frontmatter assigns as it goes, so the LAST duplicate is the
        # value the note already reads as; collapsing to the first would
        # silently retitle it.
        for fn in (notoj.check_rename, notoj.normalize_external_note):
            with self.subTest(fn=fn.__name__), tempfile.TemporaryDirectory() as d:
                path = self._write(d, "dup.md", (
                    "---\n"
                    "id: abc\n"
                    "title: Stale Duplicate\n"
                    "title: Real Body Title\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2013-10-08T13:08:43Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "Real Body Title\n"
                ))
                self.assertEqual(notoj.load_md(path)["title"], "Real Body Title")
                with self._notes_dir(d):
                    out = (fn(notoj.load_md(path)) if fn is notoj.check_rename
                           else fn(path))
                self.assertEqual(self._title_lines(out), ["title: Real Body Title"])

    def test_rename_to_title_leaves_a_conflicted_note_alone(self):
        # The filename is the only record of the last adopted title, which is
        # what tells a hand edit from a body edit — renaming would erase it.
        with tempfile.TemporaryDirectory() as d:
            path = self._retitled_note(d)
            self.assertEqual(notoj.rename_to_title(path), path)
            self.assertTrue(notoj.load_md(path)["title_conflict"])

    def test_resolve_title_conflict_keeps_heading_marker(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "Old Title.md", (
                "---\n"
                "id: abc\n"
                "title: Hand Typed Title\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "## Old Title\n"
            ))
            out = notoj.resolve_title_conflict(notoj.load_md(path))
            self.assertIn("## Hand Typed Title",
                          open(out, encoding="utf-8").read())

    def test_unicode_body(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "arabic.md", (
                "---\n"
                "id: abc\n"
                "title: سكرابل\n"
                "created: 2022-08-04T20:19:48Z\n"
                "modified: 2022-08-04T21:04:04Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "سكرابل\n"
            ))
            n = notoj.load_md(path)
            self.assertIsNotNone(n)
            self.assertEqual(n["title"], "سكرابل")

    def test_tags_list_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags:\n"
                "  - work\n"
                "  - urgent\n"
                "---\n"
                "\n"
                "Tagged note\n"
            ))
            n = notoj.load_md(path)
            self.assertEqual(n["tags"], ["work", "urgent"])

    def test_nonexistent_file(self):
        self.assertIsNone(notoj.load_md("/nonexistent/path.md"))

    def test_title_truncated_to_max(self):
        long_title = "A" * 100
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "note.md", (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                + long_title + "\n"
            ))
            n = notoj.load_md(path)
            self.assertEqual(len(n["title"]), notoj.TITLE_MAX)


# ---------------------------------------------------------------------------
# fmt / ago
# ---------------------------------------------------------------------------

class TestFmt(unittest.TestCase):
    def test_none_returns_dash(self):
        self.assertEqual(notoj.fmt(None), "-")

    def test_zero_returns_dash(self):
        # 0 is falsy
        self.assertEqual(notoj.fmt(0), "-")

    def test_valid_timestamp(self):
        ts = datetime(2026, 5, 10, 7, 17, 33, tzinfo=timezone.utc).timestamp()
        result = notoj.fmt(ts)
        self.assertRegex(result, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")

    def test_string_timestamp(self):
        # Use midday UTC so local-timezone conversion stays within the same year.
        ts = str(datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        result = notoj.fmt(ts)
        self.assertIn("2026", result)


class TestAgo(unittest.TestCase):
    def _ts(self, seconds_ago):
        return datetime.now().timestamp() - seconds_ago

    def test_none_returns_dash(self):
        self.assertEqual(notoj.ago(None), "-")

    def test_zero_returns_dash(self):
        self.assertEqual(notoj.ago(0), "-")

    def test_seconds(self):
        result = notoj.ago(self._ts(30))
        self.assertRegex(result, r"^\d+s$")

    def test_minutes(self):
        result = notoj.ago(self._ts(90))
        self.assertRegex(result, r"^\d+m$")

    def test_hours(self):
        result = notoj.ago(self._ts(7200))
        self.assertRegex(result, r"^\d+h$")

    def test_days(self):
        result = notoj.ago(self._ts(5 * 86400))
        self.assertRegex(result, r"^\d+d$")

    def test_months(self):
        # 100 days > 90-day threshold → months format ("mo", distinct from minutes' "m")
        result = notoj.ago(self._ts(100 * 86400))
        self.assertRegex(result, r"^\d+mo$")

    def test_years_exact(self):
        # 3 years = 36 months = 0 remainder → no trailing "m"
        result = notoj.ago(self._ts(365 * 86400 * 3))
        self.assertRegex(result, r"^\d+y$")

    def test_years_with_months(self):
        # 2.5 years → 2y6mo (30 months ÷ 12 = 2 rem 6)
        result = notoj.ago(self._ts(int(2.5 * 365 * 86400)))
        self.assertRegex(result, r"^\d+y\d+mo$")

    def test_boundary_90_days(self):
        # Just under 90 days → days; just over → months
        under = notoj.ago(self._ts(89 * 86400))
        over = notoj.ago(self._ts(91 * 86400))
        self.assertRegex(under, r"^\d+d$")
        self.assertRegex(over, r"^\d+mo$")

    def test_minutes_and_months_distinguishable(self):
        # 4 minutes and 4 months must not both render as "4m".
        self.assertEqual(notoj.ago(self._ts(4 * 60)), "4m")
        self.assertEqual(notoj.ago(self._ts(4 * 30 * 86400 + 3600)), "4mo")


# ---------------------------------------------------------------------------
# _edit_dist
# ---------------------------------------------------------------------------

class TestEditDist(unittest.TestCase):
    def test_identical(self):
        self.assertEqual(notoj.edit_dist("hello", "hello") if hasattr(notoj, "edit_dist") else notoj._edit_dist("hello", "hello"), 0)

    def _ed(self, a, b):
        return notoj._edit_dist(a, b)

    def test_identical(self):
        self.assertEqual(self._ed("hello", "hello"), 0)

    def test_one_insertion(self):
        self.assertEqual(self._ed("cat", "cats"), 1)

    def test_one_deletion(self):
        self.assertEqual(self._ed("cats", "cat"), 1)

    def test_one_substitution(self):
        self.assertEqual(self._ed("cat", "bat"), 1)

    def test_length_diff_gt_2_returns_99(self):
        self.assertEqual(self._ed("a", "abcde"), 99)

    def test_empty_strings(self):
        self.assertEqual(self._ed("", ""), 0)

    def test_one_empty(self):
        # Length diff of 3 → 99
        self.assertEqual(self._ed("", "abc"), 99)

    def test_two_length_diff_allowed(self):
        # "cat" vs "ca" — diff is 1, should not be 99
        self.assertNotEqual(self._ed("cat", "ca"), 99)


# ---------------------------------------------------------------------------
# sort_notes
# ---------------------------------------------------------------------------

class TestSortNotes(unittest.TestCase):
    def setUp(self):
        now = datetime.now().timestamp()
        self.notes = [
            make_note(title="Zebra", modified=now - 300, created=now - 600, path="/a.md"),
            make_note(title="Apple", modified=now - 100, created=now - 200, path="/b.md"),
            make_note(title="Mango", modified=now - 200, created=now - 400, path="/c.md"),
        ]

    def test_sort_by_title(self):
        result = notoj.sort_notes(self.notes, "title", False)
        titles = [n["title"] for n in result]
        self.assertEqual(titles, ["Apple", "Mango", "Zebra"])

    def test_sort_by_title_reversed(self):
        result = notoj.sort_notes(self.notes, "title", True)
        titles = [n["title"] for n in result]
        self.assertEqual(titles, ["Zebra", "Mango", "Apple"])

    def test_sort_by_modified_desc(self):
        result = notoj.sort_notes(self.notes, "modified", True)
        # Most recently modified first (least seconds ago)
        self.assertEqual(result[0]["title"], "Apple")

    def test_sort_by_created_asc(self):
        # Zebra: created=now-600 (oldest → smallest ts → first ascending)
        # Mango: created=now-400
        # Apple: created=now-200 (most recent)
        result = notoj.sort_notes(self.notes, "created", False)
        self.assertEqual(result[0]["title"], "Zebra")


# ---------------------------------------------------------------------------
# rank_notes / search
# ---------------------------------------------------------------------------

class TestRankNotes(unittest.TestCase):
    def setUp(self):
        now = datetime.now().timestamp()
        self.notes = [
            make_note(title="dentist", content="dentist\nright on country club", modified=now - 86400, path="/dentist.md"),
            make_note(title="gifts/presents", content="gifts/presents\nideas", modified=now - 3600, path="/gifts.md"),
            make_note(title="Hummus recipe", content="Hummus recipe\nchickpeas", modified=now - 86400 * 10, path="/hummus.md"),
            make_note(title="raspberry pi guide", content="raspberry pi guide\nssh setup", modified=now - 86400 * 5, tags=["tech"], path="/pi.md"),
        ]

    def test_empty_query_returns_all(self):
        result = notoj.rank_notes(self.notes, "")
        self.assertEqual(len(result), len(self.notes))

    def test_whitespace_query_returns_all(self):
        result = notoj.rank_notes(self.notes, "   ")
        self.assertEqual(len(result), len(self.notes))

    def test_exact_title_match_ranks_first(self):
        result = notoj.rank_notes(self.notes, "dentist")
        self.assertEqual(result[0]["title"], "dentist")

    def test_partial_title_match(self):
        result = notoj.rank_notes(self.notes, "hummus")
        self.assertEqual(result[0]["title"], "Hummus recipe")

    def test_no_match_returns_empty(self):
        result = notoj.rank_notes(self.notes, "xyzzy")
        self.assertEqual(result, [])

    def test_body_match(self):
        result = notoj.rank_notes(self.notes, "chickpeas")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "Hummus recipe")

    def test_tag_match(self):
        result = notoj.rank_notes(self.notes, "tech")
        self.assertEqual(result[0]["title"], "raspberry pi guide")

    def test_quoted_phrase_search(self):
        result = notoj.rank_notes(self.notes, '"raspberry pi"')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "raspberry pi guide")

    def test_quoted_phrase_no_partial(self):
        # "country club" should match body of dentist, not others
        result = notoj.rank_notes(self.notes, '"country club"')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "dentist")

    def test_quoted_phrase_sorted_by_modified(self):
        # Phrase results must come back newest-first, not in input (load) order.
        now = datetime.now().timestamp()
        notes = [
            make_note(title="older", content="alpha beta", modified=now - 1000, path="/o.md"),
            make_note(title="newer", content="alpha beta", modified=now - 10, path="/n.md"),
        ]
        result = notoj.rank_notes(notes, '"alpha beta"')
        self.assertEqual([n["title"] for n in result], ["newer", "older"])

    def test_quoted_phrase_crosses_whitespace(self):
        # The space in the query matches any whitespace run, incl. a newline.
        now = datetime.now().timestamp()
        notes = [
            make_note(title="t", content="buy cat\nfood today", modified=now, path="/a.md"),
            make_note(title="t", content="buy cat    food today", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, '"cat food"')
        self.assertEqual(len(result), 2)

    def test_quoted_phrase_matches_into_word(self):
        # Substring into a word still counts: "CAT foods" matches "cat food".
        now = datetime.now().timestamp()
        notes = [make_note(title="CAT foods", content="x", modified=now, path="/a.md")]
        result = notoj.rank_notes(notes, '"cat food"')
        self.assertEqual(len(result), 1)

    def test_quoted_phrase_reorder_and_extra_words_excluded(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="t", content="food cat", modified=now, path="/a.md"),
            make_note(title="t", content="catch the food", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, '"cat food"')
        self.assertEqual(result, [])

    def test_quoted_empty_phrase_is_not_a_term(self):
        # Mid-typing, '""' is a term the user hasn't written yet: it drops out
        # rather than becoming a term nothing can match.
        result = notoj.rank_notes(self.notes, '""')
        self.assertEqual(len(result), len(self.notes))

    def test_terms_are_anded(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="both", content="cat food", modified=now, path="/a.md"),
            make_note(title="one", content="cat only", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "cat food")
        self.assertEqual([n["title"] for n in result], ["both"])

    def test_phrase_mixed_with_a_plain_term(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="cat food\nvet visit", modified=now, path="/a.md"),
            make_note(title="b", content="cat food only", modified=now, path="/b.md"),
            make_note(title="c", content="food cat vet", modified=now, path="/c.md"),
        ]
        result = notoj.rank_notes(notes, '"cat food" vet')
        self.assertEqual([n["title"] for n in result], ["a"])

    def test_unterminated_quote_reads_as_a_phrase(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="cat food", modified=now, path="/a.md"),
            make_note(title="b", content="food cat", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, '"cat food')
        self.assertEqual([n["title"] for n in result], ["a"])

    def test_excluded_term_drops_the_note(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="recipe draft", modified=now, path="/a.md"),
            make_note(title="b", content="recipe final", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "recipe -draft")
        self.assertEqual([n["title"] for n in result], ["b"])

    def test_excluded_phrase(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="recipe with cat\nfood", modified=now, path="/a.md"),
            make_note(title="b", content="recipe food cat", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, 'recipe -"cat food"')
        self.assertEqual([n["title"] for n in result], ["b"])

    def test_exclusion_is_never_fuzzy(self):
        # A fuzzy exclude would hide "drift" notes with nothing on screen to
        # say why, so -draft drops only literal "draft".
        now = datetime.now().timestamp()
        notes = [make_note(title="drift recipe", content="x", modified=now, path="/a.md")]
        self.assertEqual(len(notoj.rank_notes(notes, "recipe -draft")), 1)

    def test_exclusion_is_not_highlighted(self):
        self.assertEqual(list(notoj.search_tokens("recipe -draft")), ["recipe"])

    def test_exclusions_only_filter_and_keep_the_rest(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="draft", modified=now, path="/a.md"),
            make_note(title="b", content="final", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "-draft")
        self.assertEqual([n["title"] for n in result], ["b"])

    def test_hyphen_text_can_be_quoted(self):
        now = datetime.now().timestamp()
        notes = [make_note(title="flags", content="use -v for verbose",
                           modified=now, path="/a.md")]
        self.assertEqual(len(notoj.rank_notes(notes, '"-v"')), 1)

    def test_or_takes_either_term(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="cat food", modified=now, path="/a.md"),
            make_note(title="b", content="dog food", modified=now, path="/b.md"),
            make_note(title="c", content="bird food", modified=now, path="/c.md"),
        ]
        result = notoj.rank_notes(notes, "cat OR dog food")
        self.assertEqual(sorted(n["title"] for n in result), ["a", "b"])

    def test_lowercase_or_is_an_ordinary_word(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="cat or dog", modified=now, path="/a.md"),
            make_note(title="b", content="cat dog", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "cat or dog")
        self.assertEqual([n["title"] for n in result], ["a"])

    def test_quoted_or_searches_for_the_word(self):
        self.assertEqual(list(notoj.parse_query('"OR"')), ["or"])

    def test_dangling_or_is_ignored(self):
        # Half-typed "cat OR" must not start searching for the letters O and R.
        self.assertEqual(list(notoj.parse_query("cat OR")), ["cat"])
        self.assertEqual(list(notoj.parse_query("OR cat")), ["cat"])

    def test_or_next_to_an_exclusion_is_ignored(self):
        terms = notoj.parse_query("-draft OR cat")
        self.assertEqual([(str(t), t.neg) for t in terms],
                         [("draft", True), ("cat", False)])
        self.assertNotEqual(terms[0].group, terms[1].group)

    def test_or_groups_only_the_terms_it_joins(self):
        groups, negs = notoj.query_clauses(notoj.parse_query("cat OR dog food"))
        self.assertEqual([[str(t) for t in g] for g in groups],
                         [["cat", "dog"], ["food"]])
        self.assertEqual(negs, [])

    def test_tag_term_matches_tags_only(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="x", tags=["work"], modified=now, path="/a.md"),
            make_note(title="b", content="work notes", modified=now, path="/b.md"),
        ]
        for q in ("#work", "tag:work"):
            with self.subTest(q=q):
                result = notoj.rank_notes(notes, q)
                self.assertEqual([n["title"] for n in result], ["a"])

    def test_tag_term_matches_by_prefix_not_substring(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="x", tags=["workout"], modified=now, path="/a.md"),
            make_note(title="b", content="x", tags=["homework"], modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "#work")
        self.assertEqual([n["title"] for n in result], ["a"])

    def test_tag_term_combines_with_a_plain_term(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="hummus", tags=["food"], modified=now, path="/a.md"),
            make_note(title="b", content="hummus", tags=["work"], modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "#food hummus")
        self.assertEqual([n["title"] for n in result], ["a"])

    def test_tag_term_can_be_excluded(self):
        now = datetime.now().timestamp()
        notes = [
            make_note(title="a", content="x", tags=["draft"], modified=now, path="/a.md"),
            make_note(title="b", content="x", tags=["final"], modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "-#draft")
        self.assertEqual([n["title"] for n in result], ["b"])

    def test_tag_term_is_never_fuzzy(self):
        now = datetime.now().timestamp()
        notes = [make_note(title="a", content="x", tags=["syncthing"],
                           modified=now, path="/a.md")]
        self.assertEqual(notoj.rank_notes(notes, "#syncthign"), [])

    def test_bare_hash_is_still_ordinary_text(self):
        now = datetime.now().timestamp()
        notes = [make_note(title="a", content="issue # 3", modified=now, path="/a.md")]
        self.assertEqual(len(notoj.rank_notes(notes, "#")), 1)

    def test_a_typo_in_one_term_still_narrows_by_the_other(self):
        # Fuzzy keeps a misspelled term from dropping the note, but the other
        # term still has to match.
        now = datetime.now().timestamp()
        notes = [
            make_note(title="hummus recipe", content="chickpeas", modified=now, path="/a.md"),
            make_note(title="hummus notes", content="nothing here", modified=now, path="/b.md"),
        ]
        result = notoj.rank_notes(notes, "humms chickpeas")
        self.assertEqual([n["title"] for n in result], ["hummus recipe"])

    def test_recency_bonus(self):
        # gifts was modified 1h ago (within 7d), dentist 1d ago — both match "ideas" is only in gifts
        result = notoj.rank_notes(self.notes, "gifts")
        self.assertEqual(result[0]["title"], "gifts/presents")

    def test_case_insensitive(self):
        result = notoj.rank_notes(self.notes, "HUMMUS")
        self.assertEqual(result[0]["title"], "Hummus recipe")

    def test_fuzzy_match(self):
        # "humms" is 1 edit from "hummus" (length diff = 1, within threshold)
        result = notoj.rank_notes(self.notes, "humms")
        # Should find Hummus recipe via fuzzy title match
        self.assertGreater(len(result), 0)
        self.assertEqual(result[0]["title"], "Hummus recipe")


# ---------------------------------------------------------------------------
# typed_char_getch — printable-key decoding, incl. multibyte UTF-8 reassembly
# ---------------------------------------------------------------------------

def typed(k, queued=()):
    """typed_char_getch fed by a queue of ints, as a curses getch would."""
    q = list(queued)
    return notoj.typed_char_getch(lambda: q.pop(0), k)


class TestTypedChar(unittest.TestCase):
    def test_ascii_printable(self):
        self.assertEqual(typed(ord("a")), "a")
        self.assertEqual(typed(ord(" ")), " ")

    def test_control_and_special_keys_rejected(self):
        for k in (10, 13, 27, 9, 127, curses_stub.KEY_BACKSPACE):
            self.assertIsNone(typed(k))

    def test_two_byte_arabic(self):
        # "ب" U+0628 -> 0xD8 0xA8: lead byte arrives via k, continuation via getch.
        ch = "ب"
        lead, cont = ch.encode("utf-8")
        self.assertEqual(typed(lead, [cont]), ch)

    def test_three_byte(self):
        # "あ" U+3042 -> three bytes; two follow the lead.
        ch = "あ"
        b = ch.encode("utf-8")
        self.assertEqual(typed(b[0], list(b[1:])), ch)

    def test_four_byte_emoji(self):
        ch = "\U0001f600"  # 😀
        b = ch.encode("utf-8")
        self.assertEqual(typed(b[0], list(b[1:])), ch)

    def test_invalid_sequence_returns_none(self):
        # Lead byte expecting a continuation, fed a bogus one -> decode fails.
        self.assertIsNone(typed(0xD8, [0x00]))


class TestWordBoundary(unittest.TestCase):
    def test_back_from_end(self):
        # "delete previous word" target: start of the word left of the cursor.
        s = "hello world"
        self.assertEqual(notoj.word_boundary(s, len(s), forward=False), 6)

    def test_back_skips_trailing_space(self):
        s = "hello world   "
        self.assertEqual(notoj.word_boundary(s, len(s), forward=False), 6)

    def test_back_from_start_is_zero(self):
        self.assertEqual(notoj.word_boundary("abc", 0, forward=False), 0)

    def test_back_mid_word(self):
        # Cursor inside "world" (after "wor") rubs out back to the word start.
        self.assertEqual(notoj.word_boundary("hello world", 9, forward=False), 6)

    def test_forward_from_start(self):
        self.assertEqual(notoj.word_boundary("hello world", 0, forward=True), 5)

    def test_forward_skips_leading_space(self):
        self.assertEqual(notoj.word_boundary("  hello", 0, forward=True), 7)

    def test_forward_from_end_is_len(self):
        s = "abc"
        self.assertEqual(notoj.word_boundary(s, len(s), forward=True), len(s))


# ---------------------------------------------------------------------------
# EditBuffer — the one readline field behind every text input
# ---------------------------------------------------------------------------

def _feed(queued=()):
    """Zero-arg getch stand-in: queued ints in order, then -1 (idle)."""
    q = list(queued)
    return lambda: q.pop(0) if q else -1


class TestEditBuffer(unittest.TestCase):
    def buf(self, text, pos=None):
        b = notoj.EditBuffer(text)
        if pos is not None:
            b.pos = pos
        return b

    def test_insert_ascii(self):
        b = self.buf("")
        self.assertEqual(b.handle_key(ord("h"), _feed()), "changed")
        self.assertEqual(b.handle_key(ord("i"), _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("hi", 2))

    def test_insert_mid_string(self):
        b = self.buf("hd", pos=1)
        b.handle_key(ord("a"), _feed())
        self.assertEqual((b.text, b.pos), ("had", 2))

    def test_insert_utf8_multibyte(self):
        ch = "ب"
        lead, cont = ch.encode("utf-8")
        b = self.buf("")
        self.assertEqual(b.handle_key(lead, _feed([cont])), "changed")
        self.assertEqual(b.text, ch)

    def test_backspace_mid_string(self):
        b = self.buf("abc", pos=2)
        self.assertEqual(b.handle_key(127, _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("ac", 1))

    def test_backspace_at_start_moves_only(self):
        b = self.buf("abc", pos=0)
        self.assertEqual(b.handle_key(127, _feed()), "moved")
        self.assertEqual(b.text, "abc")

    def test_ctrl_d_deletes_under_cursor(self):
        b = self.buf("abc", pos=1)
        self.assertEqual(b.handle_key(4, _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("ac", 1))

    def test_ctrl_w_deletes_word_back(self):
        b = self.buf("hello world")
        self.assertEqual(b.handle_key(23, _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("hello ", 6))

    def test_ctrl_u_deletes_to_start(self):
        b = self.buf("hello world", pos=6)
        self.assertEqual(b.handle_key(21, _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("world", 0))

    def test_ctrl_k_deletes_to_end(self):
        b = self.buf("hello world", pos=5)
        self.assertEqual(b.handle_key(11, _feed()), "changed")
        self.assertEqual((b.text, b.pos), ("hello", 5))

    def test_cursor_motions(self):
        b = self.buf("abc")
        b.handle_key(curses_stub.KEY_LEFT, _feed())
        self.assertEqual(b.pos, 2)
        b.handle_key(1, _feed())      # Ctrl-a / Home
        self.assertEqual(b.pos, 0)
        b.handle_key(6, _feed())      # Ctrl-f / →
        self.assertEqual(b.pos, 1)
        b.handle_key(5, _feed())      # Ctrl-e / End
        self.assertEqual(b.pos, 3)

    def test_alt_b_f_word_motions(self):
        b = self.buf("hello world")
        self.assertEqual(b.handle_key(27, _feed(), peek=_feed([ord("b")])), "moved")
        self.assertEqual(b.pos, 6)
        self.assertEqual(b.handle_key(27, _feed(), peek=_feed([ord("f")])), "moved")
        self.assertEqual(b.pos, 11)

    def test_alt_d_deletes_word_ahead(self):
        b = self.buf("hello world", pos=6)
        self.assertEqual(b.handle_key(27, _feed(), peek=_feed([ord("d")])), "changed")
        self.assertEqual(b.text, "hello ")

    def test_alt_backspace_deletes_word_back(self):
        b = self.buf("hello world")
        self.assertEqual(b.handle_key(27, _feed(), peek=_feed([127])), "changed")
        self.assertEqual((b.text, b.pos), ("hello ", 6))

    def test_bare_esc_cancels(self):
        b = self.buf("abc")
        self.assertEqual(b.handle_key(27, _feed(), peek=_feed()), "cancel")

    def test_enter_submits(self):
        self.assertEqual(self.buf("abc").handle_key(10, _feed()), "submit")
        self.assertEqual(self.buf("abc").handle_key(13, _feed()), "submit")

    def test_unconsumed_key_returns_none(self):
        # Up/Down aren't editing keys: the caller navigates its list on them.
        b = self.buf("abc")
        self.assertIsNone(b.handle_key(curses_stub.KEY_UP, _feed()))
        self.assertIsNone(b.handle_key(curses_stub.KEY_DOWN, _feed()))
        self.assertEqual(b.text, "abc")


class TestFilterIndices(unittest.TestCase):
    ITEMS = ["alpha", "beta", "alphabet", "gamma"]

    @staticmethod
    def match(it, ql):
        return ql in it.lower()

    def test_empty_query_is_identity(self):
        self.assertEqual(notoj.filter_indices(self.ITEMS, self.match, ""),
                         [0, 1, 2, 3])

    def test_filtered_positions_map_to_originals(self):
        idx = notoj.filter_indices(self.ITEMS, self.match, "alpha")
        self.assertEqual(idx, [0, 2])
        self.assertEqual([self.ITEMS[i] for i in idx], ["alpha", "alphabet"])

    def test_case_insensitive(self):
        self.assertEqual(notoj.filter_indices(self.ITEMS, self.match, "BETA"), [1])

    def test_no_match_empty(self):
        self.assertEqual(notoj.filter_indices(self.ITEMS, self.match, "zzz"), [])


# ---------------------------------------------------------------------------
# search_subset — filter that composes with any view's ordering
# ---------------------------------------------------------------------------

class TestSearchSubset(unittest.TestCase):
    def setUp(self):
        # A deliberately non-relevance order (e.g. loops "most stale first").
        self.notes = [
            make_note(title="zeta report", path="/z.md"),
            make_note(title="alpha report", path="/a.md"),
            make_note(title="gamma notes", path="/g.md"),
        ]

    def test_empty_query_returns_list_unchanged(self):
        self.assertIs(notoj.search_subset(self.notes, "", preserve_order=True),
                      self.notes)
        self.assertIs(notoj.search_subset(self.notes, "  ", preserve_order=False),
                      self.notes)

    def test_filters_to_matches(self):
        out = notoj.search_subset(self.notes, "report", preserve_order=True)
        self.assertEqual([n["title"] for n in out],
                         ["zeta report", "alpha report"])

    def test_preserve_order_keeps_input_order(self):
        # "report" matches zeta and alpha; input order (zeta before alpha) is
        # kept rather than reordered by relevance.
        out = notoj.search_subset(self.notes, "report", preserve_order=True)
        self.assertEqual([n["path"] for n in out], ["/z.md", "/a.md"])

    def test_relevance_order_when_not_preserving(self):
        # "alpha report" is an exact title match -> ranks ahead of "zeta report".
        out = notoj.search_subset(self.notes, "alpha report", preserve_order=False)
        self.assertEqual(out[0]["title"], "alpha report")

    def test_no_match_is_empty(self):
        self.assertEqual(
            notoj.search_subset(self.notes, "xyzzy", preserve_order=True), [])


# ---------------------------------------------------------------------------
# order_notes / sort_label — the unified per-view ordering
# ---------------------------------------------------------------------------

class TestOrderNotes(unittest.TestCase):
    def setUp(self):
        # Base in a deliberate non-modified order (e.g. loops most-stale-first).
        self.base = [
            make_note(title="beta", modified=300, created=1, path="/b.md"),
            make_note(title="alpha", modified=100, created=3, path="/a.md"),
            make_note(title="gamma", modified=200, created=2, path="/g.md"),
        ]

    def _titles(self, lst):
        return [n["title"] for n in lst]

    def test_relevance_no_query_keep_preserves_base_order(self):
        # loops/dups (keep=True): "relevance" at rest leaves the base order.
        out = notoj.order_notes(self.base, "relevance", True, "", keep=True)
        self.assertEqual(self._titles(out), ["beta", "alpha", "gamma"])

    def test_relevance_no_query_nonkeep_is_modified_desc(self):
        # notes/trash (keep=False): "relevance" at rest = modified, newest first.
        out = notoj.order_notes(self.base, "relevance", True, "", keep=False)
        self.assertEqual(self._titles(out), ["beta", "gamma", "alpha"])

    def test_relevance_with_query_filters(self):
        out = notoj.order_notes(self.base, "relevance", True, "alpha", keep=False)
        self.assertEqual(self._titles(out), ["alpha"])

    def test_relevance_query_keep_preserves_order(self):
        # keep=True keeps the base order among matches (no relevance reshuffle).
        out = notoj.order_notes(self.base, "relevance", True, "a", keep=True)
        # "beta"/"alpha"/"gamma" all contain "a"; base order is retained.
        self.assertEqual(self._titles(out), ["beta", "alpha", "gamma"])

    def test_field_sort_applies_in_any_view(self):
        out = notoj.order_notes(self.base, "title", False, "", keep=True)
        self.assertEqual(self._titles(out), ["alpha", "beta", "gamma"])

    def test_field_sort_filters_then_sorts(self):
        out = notoj.order_notes(self.base, "created", False, "a", keep=False)
        # matches all three; sorted by created ascending: beta(1),gamma(2),alpha(3)
        self.assertEqual(self._titles(out), ["beta", "gamma", "alpha"])


class TestSortLabel(unittest.TestCase):
    def test_relevance_at_rest_shows_natural(self):
        self.assertEqual(
            notoj.sort_label("relevance", True, "", "most stale first", False),
            "most stale first")

    def test_relevance_while_searching_plain_view(self):
        self.assertEqual(
            notoj.sort_label("relevance", True, "budget", "modified ↓", False),
            "relevance")

    def test_relevance_while_searching_keep_view_stays_natural(self):
        # loops/dups filter rather than rerank, so the label stays natural.
        self.assertEqual(
            notoj.sort_label("relevance", True, "budget", "most stale first", True),
            "most stale first")

    def test_field_sort_shows_arrow(self):
        self.assertEqual(notoj.sort_label("title", False, "", "x", False), "title ↑")
        self.assertEqual(notoj.sort_label("modified", True, "", "x", True), "modified ↓")

    def test_bidi_marks_default_off_on_macos_only(self):
        """A terminal that gives U+200E a column shifts the rest of the row,
        divider included; macOS terminals do, VTE doesn't."""
        with unittest.mock.patch.object(notoj, "_read_config", return_value={}):
            with unittest.mock.patch.object(notoj.sys, "platform", "darwin"):
                self.assertEqual(notoj._bidi_mark(), "")
            with unittest.mock.patch.object(notoj.sys, "platform", "linux"):
                self.assertEqual(notoj._bidi_mark(), "‎")
        with unittest.mock.patch.object(notoj, "_read_config",
                                        return_value={"bidi_marks": "true"}):
            with unittest.mock.patch.object(notoj.sys, "platform", "darwin"):
                self.assertEqual(notoj._bidi_mark(), "‎")

    def test_the_ui_draws_no_glyph_outside_the_bmp(self):
        """Astral-plane symbols (U+1F781 and the like) are missing from the
        fonts macOS ships and draw as a placeholder box there. Emoji in a
        comment would be harmless, but none is needed, so the whole source
        is held to it."""
        with open(_notoj_path, encoding="utf-8") as f:
            src = f.read()
        astral = sorted({f"U+{ord(c):X}" for c in src if ord(c) > 0xFFFF})
        self.assertEqual(astral, [])


# ---------------------------------------------------------------------------
# extract_hashtags
# ---------------------------------------------------------------------------

class TestExtractHashtags(unittest.TestCase):
    def test_simple_hashtag(self):
        self.assertEqual(notoj.extract_hashtags("hello #world"), ["world"])

    def test_hashtag_at_start(self):
        self.assertEqual(notoj.extract_hashtags("#listoj"), ["listoj"])

    def test_multiple_hashtags(self):
        result = notoj.extract_hashtags("note #foo and #bar")
        self.assertIn("foo", result)
        self.assertIn("bar", result)

    def test_no_digit_start(self):
        # #1 should NOT be captured (pattern requires [a-zA-Z] start)
        result = notoj.extract_hashtags("note #1 and #2")
        self.assertEqual(result, [])

    def test_url_fragment_not_captured(self):
        # A # preceded by / should NOT be captured
        result = notoj.extract_hashtags("https://example.com/path#section")
        self.assertEqual(result, [])

    def test_word_preceded_hash_not_captured(self):
        # #preceded by word char should not be captured
        result = notoj.extract_hashtags("foo#bar")
        self.assertEqual(result, [])

    def test_hashtag_with_underscore_and_dash(self):
        result = notoj.extract_hashtags("#my_tag-name")
        self.assertEqual(result, ["my_tag-name"])

    def test_deduplication(self):
        result = notoj.extract_hashtags("#foo text #foo again")
        self.assertEqual(result.count("foo"), 1)

    def test_order_preserved(self):
        result = notoj.extract_hashtags("#a text #b text #c")
        self.assertEqual(result, ["a", "b", "c"])

    def test_empty_string(self):
        self.assertEqual(notoj.extract_hashtags(""), [])

    def test_code_comment_hash_not_captured(self):
        # "# comment" — starts with space before hash, hash at start of line
        # This should be captured since there's no word char before it.
        result = notoj.extract_hashtags("    # comment")
        # "#" followed by space — no match since tag must start with [a-zA-Z]
        # "# comment" has space after #, so no match
        self.assertEqual(result, [])

    def test_ascii_art_wall_not_captured(self):
        # Solid walls / box rows contain stray border '#' and must be ignored.
        self.assertEqual(notoj.extract_hashtags("############"), [])
        self.assertEqual(notoj.extract_hashtags("#      #c#"), [])
        self.assertEqual(notoj.extract_hashtags("########D###"), [])

    def test_bordered_map_row_not_captured(self):
        # Bordered rows like "#w...gw...#" have a trailing border '#' (stray).
        self.assertEqual(notoj.extract_hashtags("#w...gw.....gw...#"), [])
        self.assertEqual(notoj.extract_hashtags("   1 #w...gw...#"), [])
        # Trailing margin annotation after the closing border.
        self.assertEqual(notoj.extract_hashtags("#g...#.#g.#...gw...#  ╮"), [])

    def test_score_and_year_tags_kept(self):
        # '#' followed by a digit (score/year) is not stray and must not drop
        # the real word-tags on the same line.
        self.assertEqual(
            notoj.extract_hashtags("#Worldle #144 1/6 (100%)"), ["Worldle"])
        self.assertEqual(
            notoj.extract_hashtags("#nye #2019 #bhangra"), ["nye", "bhangra"])

    def test_fenced_code_block_skipped(self):
        text = "real #tag\n```\n#define FOO 1\n#include <x>\n```\n#after"
        self.assertEqual(notoj.extract_hashtags(text), ["tag", "after"])

    def test_backtick_line_inside_tilde_fence_does_not_close_it(self):
        """A pasted template's ``` block inside a ~~~~ block: its footer stays
        inside the outer fence (the "Work skill copies" note picked up
        #account this way)."""
        text = ("#real\n~~~~\n# Customer\n```\n# Call\n```\n"
                "Footer: #arlyn #account\n~~~~\n#after")
        self.assertEqual(notoj.extract_hashtags(text), ["real", "after"])

    def test_fence_closes_only_on_same_char_and_length(self):
        text = "````\n```\n#inside\n````\n#out"
        self.assertEqual(notoj.extract_hashtags(text), ["out"])
        text = "~~~\n~~~ not a close\n#inside\n~~~~\n#out"
        self.assertEqual(notoj.extract_hashtags(text), ["out"])

    def test_fence_line_helper(self):
        self.assertEqual(notoj.fence_line("```python", None), (True, "```"))
        self.assertEqual(notoj.fence_line("text", None), (False, None))
        self.assertEqual(notoj.fence_line("```", "~~~~"), (False, "~~~~"))
        self.assertEqual(notoj.fence_line("~~~", "~~~~"), (False, "~~~~"))
        self.assertEqual(notoj.fence_line("~~~~~", "~~~~"), (True, None))

    def test_inline_code_span_skipped(self):
        self.assertEqual(notoj.extract_hashtags("color is `#B5B5B5` here"), [])
        self.assertEqual(
            notoj.extract_hashtags("set `#LidSwitchIgnoreInhibited` in conf"), [])

    def test_tag_outside_code_span_kept(self):
        self.assertEqual(
            notoj.extract_hashtags("`#sidebar-header` css fix #linux"), ["linux"])

    def test_code_span_with_stray_hash_does_not_poison_line(self):
        # A stray '#' inside backticks no longer marks the whole line as art.
        self.assertEqual(
            notoj.extract_hashtags("`# comment` about #bash"), ["bash"])

    def test_unclosed_backtick_left_alone(self):
        self.assertEqual(notoj.extract_hashtags("a stray ` and #tag"), ["tag"])


# ---------------------------------------------------------------------------
# find_duplicates
# ---------------------------------------------------------------------------

class TestFindDuplicates(unittest.TestCase):
    def test_no_duplicates(self):
        notes = [
            make_note(title="Alpha", path="/a.md"),
            make_note(title="Beta", path="/b.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(result, [])

    def test_two_same_title(self):
        notes = [
            make_note(title="dentist", modified=100.0, path="/a.md"),
            make_note(title="dentist", modified=200.0, path="/b.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(len(result), 2)

    def test_case_insensitive_match(self):
        notes = [
            make_note(title="Dentist", modified=100.0, path="/a.md"),
            make_note(title="dentist", modified=200.0, path="/b.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(len(result), 2)

    def test_most_recent_first_in_group(self):
        notes = [
            make_note(title="dentist", modified=100.0, path="/a.md"),
            make_note(title="dentist", modified=200.0, path="/b.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(result[0]["modificationDate"], 200.0)

    def test_three_duplicates(self):
        notes = [
            make_note(title="note", modified=100.0, path="/a.md"),
            make_note(title="note", modified=200.0, path="/b.md"),
            make_note(title="note", modified=300.0, path="/c.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(len(result), 3)

    def test_mixed_duplicates_and_unique(self):
        notes = [
            make_note(title="dup", modified=100.0, path="/a.md"),
            make_note(title="dup", modified=200.0, path="/b.md"),
            make_note(title="unique", modified=300.0, path="/c.md"),
        ]
        result = notoj.find_duplicates(notes)
        self.assertEqual(len(result), 2)
        titles = [n["title"] for n in result]
        self.assertNotIn("unique", titles)


# ---------------------------------------------------------------------------
# atomic_write
# ---------------------------------------------------------------------------

class TestAtomicWrite(unittest.TestCase):
    def test_writes_content(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "test.md")
            notoj.atomic_write(path, "hello world")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "hello world")

    def test_overwrites_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "test.md")
            with open(path, "w") as f:
                f.write("old content")
            notoj.atomic_write(path, "new content")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "new content")

    def test_no_tmp_file_left_behind(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "test.md")
            notoj.atomic_write(path, "data")
            self.assertFalse(os.path.exists(path + ".tmp"))

    def test_unicode_content(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "test.md")
            notoj.atomic_write(path, "سكرابل")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "سكرابل")


# ---------------------------------------------------------------------------
# sync_hashtags
# ---------------------------------------------------------------------------

class TestSyncHashtags(unittest.TestCase):
    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_adds_new_hashtag(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "My note with #newtag\n"
            ))
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("newtag", text)

    def test_does_not_duplicate_existing_tag(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags:\n"
                "  - existing\n"
                "---\n"
                "\n"
                "Note with #existing tag\n"
            ))
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertEqual(text.count("existing"), 2)  # once in tags, once in body

    def test_adds_tags_field_when_missing(self):
        # A note without any tags: field (e.g. an adopted external file) must
        # gain one — before the fix the rewrite was a byte-identical no-op
        # that still reported "changed", re-syncing the note on every launch.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "---\n"
                "\n"
                "My note with #newtag\n"
            ))
            self.assertTrue(notoj.sync_hashtags(path))
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("tags:\n  - newtag\n", text)
            # Adopted: a second sync sees nothing new to do.
            self.assertFalse(notoj.sync_hashtags(path))

    def test_no_hashtags_no_change(self):
        content = (
            "---\n"
            "id: abc\n"
            "created: 2013-10-08T13:08:43Z\n"
            "modified: 2013-10-08T13:08:43Z\n"
            "version: 1\n"
            "tags: []\n"
            "---\n"
            "\n"
            "No hashtags here.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, content)
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                result = f.read()
            self.assertEqual(result, content)

    def test_url_hash_not_added_as_tag(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "See https://example.com/page#section for details.\n"
            ))
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn("  - section", text)

    def test_no_frontmatter_skipped_gracefully(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, "just plain text #tag")
            notoj.sync_hashtags(path)  # should not raise

    def test_adds_multiple_new_hashtags(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                "Note with #alpha and #beta tags\n"
            ))
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("alpha", text)
            self.assertIn("beta", text)

    def test_notag_note_not_synced(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            original = (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "notag: true\n"
                "tags: []\n"
                "---\n"
                "\n"
                "channel list: #acehelp #passthepopcorn\n"
            )
            self._write(path, original)
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), original)

    def test_notag_keeps_manual_tags(self):
        # notag stops the body sweep; tags already in frontmatter stay put.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, (
                "---\n"
                "id: abc\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "notag: true\n"
                "tags:\n"
                "  - reference\n"
                "---\n"
                "\n"
                "config uses #LidSwitchIgnoreInhibited\n"
            ))
            notoj.sync_hashtags(path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("  - reference", text)
            self.assertNotIn("LidSwitchIgnoreInhibited\n---", text.split("---")[1])


class TestAddTagsKeepDate(unittest.TestCase):
    def _note(self, d):
        path = os.path.join(d, "note.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                "---\nid: abc\ncreated: 2020-01-01T00:00:00Z\n"
                "modified: 2020-01-01T00:00:00Z\nversion: 1\ntags: []\n---\n\nSome note\n"
            )
        os.utime(path, (1_000_000, 1_000_000))
        return path

    def test_preserves_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d)
            added = notoj.add_tags_keep_date(p, ["work"])
            self.assertEqual(added, ["work"])
            self.assertIn("  - work", open(p, encoding="utf-8").read())
            self.assertEqual(os.path.getmtime(p), 1_000_000)

    def test_noop_add_leaves_file_alone(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d)
            notoj.add_tags(p, ["work"])
            os.utime(p, (1_000_000, 1_000_000))
            self.assertEqual(notoj.add_tags_keep_date(p, ["work"]), [])
            self.assertEqual(os.path.getmtime(p), 1_000_000)


class TestRemoveTagsFrontmatter(unittest.TestCase):
    def _note(self, d, tags, body="Some note with `#sidebar-header` inline\n"):
        path = os.path.join(d, "note.md")
        tag_block = "tags:\n" + "".join(f"  - {t}\n" for t in tags) if tags else "tags: []\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                "---\nid: abc\ncreated: 2020-01-01T00:00:00Z\n"
                "modified: 2020-01-01T00:00:00Z\nversion: 1\n"
                + tag_block + "---\n\n" + body
            )
        return path

    def test_removes_only_given_tags(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d, ["a", "b", "c"])
            self.assertTrue(notoj.remove_tags_frontmatter(p, ["b"]))
            text = open(p, encoding="utf-8").read()
            self.assertIn("  - a", text)
            self.assertNotIn("  - b", text)
            self.assertIn("  - c", text)

    def test_empties_to_flow_list(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d, ["only"])
            self.assertTrue(notoj.remove_tags_frontmatter(p, ["only"]))
            self.assertIn("tags: []", open(p, encoding="utf-8").read())

    def test_body_untouched(self):
        # Unlike remove_tag, inline occurrences in the body must survive.
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d, ["sidebar-header"], body="css fix #sidebar-header\n")
            self.assertTrue(notoj.remove_tags_frontmatter(p, ["sidebar-header"]))
            text = open(p, encoding="utf-8").read()
            self.assertIn("css fix #sidebar-header", text)
            self.assertNotIn("  - sidebar-header", text)

    def test_noop_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._note(d, ["a"])
            before = open(p, encoding="utf-8").read()
            self.assertFalse(notoj.remove_tags_frontmatter(p, ["zzz"]))
            self.assertEqual(open(p, encoding="utf-8").read(), before)


class TestNotagFlag(unittest.TestCase):
    def test_true_variants(self):
        for v in ("true", "True", "TRUE", "yes", "1", " true "):
            self.assertTrue(notoj.notag({"notag": v}), v)

    def test_absent_or_false(self):
        for meta in ({}, {"notag": "false"}, {"notag": ""}, {"notag": "no"}):
            self.assertFalse(notoj.notag(meta), meta)


# ---------------------------------------------------------------------------
# parse_tag_input
# ---------------------------------------------------------------------------

class TestTagCompletion(unittest.TestCase):
    FREQ = {"work": 10, "worklog": 3, "workshop": 3, "wine": 1}

    def test_ranked_by_frequency_then_name(self):
        self.assertEqual(notoj.tag_completions("wor", self.FREQ),
                         ["work", "worklog", "workshop"])

    def test_case_insensitive_and_hash_tolerant(self):
        self.assertEqual(notoj.tag_completions("#WORKS", self.FREQ),
                         ["workshop"])

    def test_empty_prefix_offers_everything(self):
        self.assertEqual(notoj.tag_completions("", self.FREQ),
                         ["work", "worklog", "workshop", "wine"])

    def test_no_match(self):
        self.assertEqual(notoj.tag_completions("zz", self.FREQ), [])

    def test_token_start(self):
        self.assertEqual(notoj.token_start("work ur", 7), 5)
        self.assertEqual(notoj.token_start("work ", 5), 5)
        self.assertEqual(notoj.token_start("work", 4), 0)

    def test_preview_suffix_completes_first_candidate(self):
        cands = notoj.tag_completions("wor", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("wor", 3, cands), "k")

    def test_preview_suffix_hash_leading_tok(self):
        cands = notoj.tag_completions("#wor", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("#wor", 4, cands), "k")

    def test_preview_suffix_exact_match_no_suffix(self):
        cands = notoj.tag_completions("work", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("work", 4, cands), "")

    def test_preview_suffix_no_match(self):
        cands = notoj.tag_completions("zz", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("zz", 2, cands), "")

    def test_preview_suffix_empty_token(self):
        cands = notoj.tag_completions("", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("", 0, cands), "")

    def test_preview_suffix_only_suggests_extending_prefix(self):
        # A token that isn't a prefix of any tag yields no suffix; the first
        # match for the actual prefix is still surfaced.
        cands = notoj.tag_completions("wo", self.FREQ)
        self.assertEqual(notoj.tag_preview_suffix("wo", 2, cands), "rk")

    def test_complete_token_replaces_last_word(self):
        self.assertEqual(notoj.complete_token("work ur", 7, "urgent"),
                         ("work urgent", 11))

    def test_complete_token_keeps_hash_and_tail(self):
        self.assertEqual(notoj.complete_token("#wo done", 3, "work"),
                         ("#work done", 5))

    def test_cycling_replaces_the_previous_completion(self):
        text, pos = notoj.complete_token("wor", 3, "work")
        self.assertEqual(notoj.complete_token(text, pos, "worklog"),
                         ("worklog", 7))


class TestTagPreviewRefresh(unittest.TestCase):
    FREQ = {"work": 10, "worklog": 3, "wine": 1}

    def setUp(self):
        # refresh_tag_preview() consults config_bool(), so save/restore the
        # config cache and inject the module-level tag frequency it reads.
        self._cache = notoj._config_cache
        notoj._config_cache = {}
        self._freq = notoj.TAG_FREQ
        notoj.TAG_FREQ = self.FREQ

    def tearDown(self):
        notoj._config_cache = self._cache
        notoj.TAG_FREQ = self._freq

    def _buf(self, text):
        return notoj.EditBuffer(text)

    def test_preview_suggests_first_match(self):
        buf = self._buf("wor")
        st = {}
        notoj.refresh_tag_preview(st, buf)
        self.assertEqual(st.get("_tag_preview"), "k")

    def test_no_suffix_on_exact_match(self):
        buf = self._buf("work")
        st = {}
        notoj.refresh_tag_preview(st, buf)
        self.assertEqual(st.get("_tag_preview"), "")

    def test_preview_empty_when_tag_preview_disabled(self):
        notoj._config_cache = {"tag_preview": "false"}
        buf = self._buf("wor")
        st = {}
        notoj.refresh_tag_preview(st, buf)
        self.assertEqual(st.get("_tag_preview"), "")

    def test_preview_empty_after_space(self):
        # A completed token followed by a space: no in-progress token to extend.
        buf = self._buf("work ")
        st = {}
        notoj.refresh_tag_preview(st, buf)
        self.assertEqual(st.get("_tag_preview"), "")


class TestParseTagInput(unittest.TestCase):
    def test_space_separated(self):
        self.assertEqual(notoj.parse_tag_input("work urgent"), ["work", "urgent"])

    def test_strips_leading_hash(self):
        self.assertEqual(notoj.parse_tag_input("#work #urgent"), ["work", "urgent"])

    def test_mixed_hash_and_plain(self):
        self.assertEqual(notoj.parse_tag_input("#work urgent"), ["work", "urgent"])

    def test_collapses_extra_whitespace(self):
        self.assertEqual(notoj.parse_tag_input("  a   b  "), ["a", "b"])

    def test_empty_string(self):
        self.assertEqual(notoj.parse_tag_input(""), [])

    def test_whitespace_only(self):
        self.assertEqual(notoj.parse_tag_input("   "), [])

    def test_bare_hashes_dropped(self):
        self.assertEqual(notoj.parse_tag_input("# ## a"), ["a"])

    def test_multiple_leading_hashes_stripped(self):
        self.assertEqual(notoj.parse_tag_input("##tag"), ["tag"])


# ---------------------------------------------------------------------------
# add_tags
# ---------------------------------------------------------------------------

class TestAddTags(unittest.TestCase):
    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def _note(self, tags_block="tags: []\n", body="Body text\n"):
        return (
            "---\n"
            "id: abc\n"
            "created: 2013-10-08T13:08:43Z\n"
            "modified: 2013-10-08T13:08:43Z\n"
            "version: 1\n"
            f"{tags_block}"
            "---\n"
            "\n"
            f"{body}"
        )

    def test_adds_to_unindented_block_list(self):
        # The old items are kept and rewritten into the one block, not left
        # dangling below it.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(tags_block="tags:\n- work\n- todo\n"))
            self.assertEqual(notoj.add_tags(path, ["new"]), ["new"])
            text = open(path, encoding="utf-8").read()
            self.assertIn("tags:\n  - work\n  - todo\n  - new\n---\n", text)

    def test_adds_to_empty_tags(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note())
            added = notoj.add_tags(path, ["work", "urgent"])
            self.assertEqual(added, ["work", "urgent"])
            text = open(path, encoding="utf-8").read()
            self.assertIn("  - work", text)
            self.assertIn("  - urgent", text)

    def test_merges_with_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(tags_block="tags:\n  - existing\n"))
            added = notoj.add_tags(path, ["new"])
            self.assertEqual(added, ["new"])
            text = open(path, encoding="utf-8").read()
            self.assertIn("  - existing", text)
            self.assertIn("  - new", text)

    def test_skips_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(tags_block="tags:\n  - work\n"))
            added = notoj.add_tags(path, ["work"])
            self.assertEqual(added, [])
            # File unchanged: tag appears exactly once.
            text = open(path, encoding="utf-8").read()
            self.assertEqual(text.count("  - work"), 1)

    def test_partial_duplicate_adds_only_new(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(tags_block="tags:\n  - work\n"))
            added = notoj.add_tags(path, ["work", "fresh"])
            self.assertEqual(added, ["fresh"])

    def test_body_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(body="Important body.\nSecond line.\n"))
            notoj.add_tags(path, ["x"])
            text = open(path, encoding="utf-8").read()
            self.assertIn("Important body.\nSecond line.", text)

    def test_creates_tags_field_when_absent(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, self._note(tags_block=""))
            added = notoj.add_tags(path, ["x"])
            self.assertEqual(added, ["x"])
            text = open(path, encoding="utf-8").read()
            self.assertIn("tags:", text)
            self.assertIn("  - x", text)

    def test_no_frontmatter_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            self._write(path, "just plain text\n")
            self.assertEqual(notoj.add_tags(path, ["x"]), [])

    def test_missing_file_returns_empty(self):
        self.assertEqual(notoj.add_tags("/no/such/file.md", ["x"]), [])

    def test_empty_tag_list_no_change(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            content = self._note()
            self._write(path, content)
            self.assertEqual(notoj.add_tags(path, []), [])
            self.assertEqual(open(path, encoding="utf-8").read(), content)


# ---------------------------------------------------------------------------
# file_snapshot + incremental_update
# ---------------------------------------------------------------------------

class TestFileSnapshot(unittest.TestCase):
    def test_captures_md_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w") as f:
                f.write("test")
            snap = notoj.file_snapshot(d)
            self.assertIn(path, snap)

    def test_ignores_non_md_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.txt")
            with open(path, "w") as f:
                f.write("test")
            snap = notoj.file_snapshot(d)
            self.assertNotIn(path, snap)


class TestIncrementalUpdate(unittest.TestCase):
    def _make_note_file(self, d, name, title):
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                "---\n"
                f"id: {name}\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                "tags: []\n"
                "---\n"
                "\n"
                f"{title}\n"
            )
        return path

    def test_mtime_preserving_write_detected(self):
        # add_tags_keep_date restores the mtime after writing; the snapshot
        # must still see the change (via size) so the UI reloads the note.
        with tempfile.TemporaryDirectory() as d:
            self._old = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = self._make_note_file(d, "a.md", "Alpha")
                os.utime(p, (1_000_000, 1_000_000))
                snap = notoj.file_snapshot(d)
                notes = [notoj.load_md(p)]
                notoj.add_tags_keep_date(p, ["work"])
                new_snap = notoj.file_snapshot(d)
                self.assertNotEqual(snap, new_snap)
                result, changed = notoj.incremental_update(notes, snap, new_snap)
                self.assertTrue(changed)
                self.assertEqual(result[0]["tags"], ["work"])
            finally:
                notoj.NOTES_DIR = self._old

    def test_no_changes_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            old_mod = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = self._make_note_file(d, "a.md", "Alpha")
                n = notoj.load_md(path)
                snap = {path: os.path.getmtime(path)}
                notes = [n]
                result, changed = notoj.incremental_update(notes, snap, snap)
                self.assertFalse(changed)
            finally:
                notoj.NOTES_DIR = old_mod

    def test_new_file_detected(self):
        with tempfile.TemporaryDirectory() as d:
            old_mod = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                snap_old = {}
                path = self._make_note_file(d, "a.md", "Alpha")
                snap_new = {path: os.path.getmtime(path)}
                result, changed = notoj.incremental_update([], snap_old, snap_new)
                self.assertTrue(changed)
                self.assertEqual(len(result), 1)
            finally:
                notoj.NOTES_DIR = old_mod

    def test_deleted_file_removed(self):
        with tempfile.TemporaryDirectory() as d:
            old_mod = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = self._make_note_file(d, "a.md", "Alpha")
                n = notoj.load_md(path)
                snap_old = {path: os.path.getmtime(path)}
                os.unlink(path)
                snap_new = {}
                result, changed = notoj.incremental_update([n], snap_old, snap_new)
                self.assertTrue(changed)
                self.assertEqual(result, [])
            finally:
                notoj.NOTES_DIR = old_mod


class TestEditLock(unittest.TestCase):
    """A note another notoj has open in its editor must not be normalized
    under it — that rewrite is what made Vim raise W11 on the next :w."""

    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._notes = os.path.join(self._d, "notes")
        os.makedirs(self._notes)
        self._locks = os.path.join(self._d, "locks")
        self._saved = notoj.NOTES_DIR, notoj.edit_lock_dir
        notoj.NOTES_DIR = self._notes
        notoj.edit_lock_dir = lambda: self._locks

    def tearDown(self):
        notoj.NOTES_DIR, notoj.edit_lock_dir = self._saved
        shutil.rmtree(self._d)

    def _note(self):
        path = os.path.join(self._notes, "Alpha.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("---\nid: a1\ntitle: Alpha\ncreated: 2013-10-08T13:08:43Z\n"
                    "modified: 2013-10-08T13:08:43Z\nversion: 1\ntags: []\n---\n\nAlpha\n")
        os.utime(path, (1_000_000, 1_000_000))
        return path

    def _lock_as(self, path, pid):
        lock = notoj._edit_lock_file(path)
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w") as f:
            f.write(f"{pid}\n{path}\n")
        return lock

    def _edit(self, path):
        with open(path, "a", encoding="utf-8") as f:
            f.write("more\n")

    def test_locked_note_is_deferred_untouched_then_adopted(self):
        path = self._note()
        notes = [notoj.load_md(path)]
        snap = notoj.file_snapshot(self._notes)
        lock = self._lock_as(path, 999999)
        self._edit(path)
        on_disk = open(path, encoding="utf-8").read()
        with unittest.mock.patch.object(notoj, "_pid_is_notoj", return_value=True):
            new_snap = notoj.file_snapshot(self._notes)
            notes, changed = notoj.incremental_update(notes, snap, new_snap)
        self.assertFalse(changed)
        self.assertEqual(open(path, encoding="utf-8").read(), on_disk)
        self.assertEqual(new_snap[path], snap[path])   # still reads as changed
        self.assertEqual(len(notes), 1)                # the note stays listed
        notoj.release_edit_lock(lock)
        notes, changed = notoj.incremental_update(notes, snap, notoj.file_snapshot(self._notes))
        self.assertTrue(changed)
        self.assertNotIn("modified: 2013", open(path, encoding="utf-8").read())

    def test_resnapshot_holds_deferred_paths_back(self):
        path = self._note()
        other = os.path.join(self._notes, "Beta.md")
        snap = notoj.file_snapshot(self._notes)
        self._lock_as(path, 999999)
        self._edit(path)
        with open(other, "w", encoding="utf-8") as f:
            f.write("---\nid: b1\ntitle: Beta\nversion: 1\ntags: []\n---\n\nBeta\n")
        with unittest.mock.patch.object(notoj, "_pid_is_notoj", return_value=True):
            notes, changed = notoj.incremental_update(
                [notoj.load_md(path)], snap, notoj.file_snapshot(self._notes))
            self.assertTrue(changed)                   # Beta was adopted
            snap2 = notoj.resnapshot(snap)
        self.assertEqual(snap2[path], snap[path])
        self.assertIn(other, snap2)

    def test_stale_lock_is_ignored_and_removed(self):
        path = self._note()
        lock = self._lock_as(path, 999999)
        with unittest.mock.patch.object(notoj, "_pid_is_notoj", return_value=False):
            self.assertFalse(notoj.edit_locked(path))
        self.assertFalse(os.path.exists(lock))

    def test_own_lock_does_not_block(self):
        path = self._note()
        self._lock_as(path, os.getpid())
        self.assertFalse(notoj.edit_locked(path))

    def test_reused_pid_of_another_program_is_not_notoj(self):
        # A crashed notoj's pid now belongs to something else. On macOS there
        # is no /proc, and any live pid used to count, locking the note.
        # Wait for the child to finish starting: until its exec lands it is
        # still a fork of this test runner, whose command line names notoj
        # ("python3 -m unittest tests.test_notoj"). sh prints only once it
        # has exec'd, and then becomes sleep: neither names notoj.
        p = subprocess.Popen(["sh", "-c", "echo ready; exec sleep 30"],
                             stdout=subprocess.PIPE)
        try:
            self.assertEqual(b"ready\n", p.stdout.readline())
            self.assertFalse(notoj._pid_is_notoj(p.pid))
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_open_note_holds_lock_while_editing(self):
        path = self._note()
        n = notoj.load_md(path)
        seen = []

        def fake_editor(*a, **k):
            seen.append(os.path.exists(notoj._edit_lock_file(path)))
            return False

        with unittest.mock.patch.object(notoj, "edit_in_editor", fake_editor):
            notoj.open_note(n)
        self.assertEqual(seen, [True])
        self.assertFalse(os.path.exists(notoj._edit_lock_file(path)))


# ---------------------------------------------------------------------------
# clamp_scroll
# ---------------------------------------------------------------------------

class TestClampScroll(unittest.TestCase):
    def _state(self, cur=0, off=0):
        return {"cur": cur, "off": off}

    def _notes(self, n):
        return [make_note(path=f"/{i}.md") for i in range(n)]

    def test_cursor_clamped_to_max(self):
        state = self._state(cur=10)
        notes = self._notes(3)
        notoj.clamp_scroll(state, notes, 20)
        self.assertEqual(state["cur"], 2)

    def test_cursor_clamped_to_zero(self):
        state = self._state(cur=-5)
        notes = self._notes(5)
        notoj.clamp_scroll(state, notes, 20)
        self.assertEqual(state["cur"], 0)

    def test_offset_moves_down_when_cursor_below_page(self):
        # height=10, page_h=8 (rows 1..h-2). cursor at 8, off=0 → off moves to 1
        state = self._state(cur=8, off=0)
        notes = self._notes(20)
        notoj.clamp_scroll(state, notes, 10)
        self.assertGreater(state["off"], 0)
        self.assertLessEqual(state["cur"], state["off"] + (10 - 2) - 1)

    def test_offset_moves_up_when_cursor_above_window(self):
        state = self._state(cur=2, off=5)
        notes = self._notes(20)
        notoj.clamp_scroll(state, notes, 10)
        self.assertLessEqual(state["off"], state["cur"])

    def test_empty_list(self):
        state = self._state(cur=5, off=3)
        notoj.clamp_scroll(state, [], 20)
        self.assertEqual(state["cur"], 0)

    def test_cursor_stays_in_view(self):
        state = self._state(cur=3, off=3)
        notes = self._notes(10)
        notoj.clamp_scroll(state, notes, 10)
        page_h = 10 - 2
        self.assertGreaterEqual(state["cur"], state["off"])
        self.assertLess(state["cur"], state["off"] + page_h)


# ---------------------------------------------------------------------------
# find_conflicts
# ---------------------------------------------------------------------------

class TestFindConflicts(unittest.TestCase):
    def test_no_conflicts(self):
        with tempfile.TemporaryDirectory() as d:
            notoj.NOTES_DIR = d
            with open(os.path.join(d, "normal.md"), "w") as f:
                f.write("")
            result = notoj.find_conflicts()
            self.assertEqual(result, [])

    def test_detects_conflict_file(self):
        with tempfile.TemporaryDirectory() as d:
            notoj.NOTES_DIR = d
            conflict = os.path.join(d, "note.sync-conflict-20260101-120000-ABCD1234.md")
            with open(conflict, "w") as f:
                f.write("")
            result = notoj.find_conflicts()
            self.assertEqual(len(result), 1)
            original, conflict_path = result[0]
            self.assertEqual(os.path.basename(original), "note.md")
            self.assertEqual(conflict_path, conflict)

    def test_multiple_conflicts_sorted(self):
        with tempfile.TemporaryDirectory() as d:
            notoj.NOTES_DIR = d
            c1 = os.path.join(d, "a.sync-conflict-20260101-110000-AAAA1111.md")
            c2 = os.path.join(d, "b.sync-conflict-20260101-120000-BBBB2222.md")
            for p in [c1, c2]:
                with open(p, "w") as f:
                    f.write("")
            result = notoj.find_conflicts()
            self.assertEqual(len(result), 2)
            # oldest first (sorted by filename)
            self.assertIn("a.sync-conflict", result[0][1])

    def test_non_md_conflict_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            notoj.NOTES_DIR = d
            conflict = os.path.join(d, "note.sync-conflict-20260101-120000-ABCD1234.txt")
            with open(conflict, "w") as f:
                f.write("")
            result = notoj.find_conflicts()
            self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# normalize_external_note
# ---------------------------------------------------------------------------

class TestNormalizeExternalNote(unittest.TestCase):
    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_updates_modified_date(self):
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "my-note.md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    "title: my note\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2000-01-01T00:00:00Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "my note\n"
                ))
                notoj.normalize_external_note(path)
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                self.assertNotIn("2000-01-01", text)
            finally:
                notoj.NOTES_DIR = old_notes

    def test_renames_file_when_title_changes(self):
        # Use a title with "/" so slugify converts it to "-", making the rename visible.
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "old-title.md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    "title: old/title\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2000-01-01T00:00:00Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "new/title\n"
                ))
                result_path = notoj.normalize_external_note(path)
                self.assertFalse(os.path.exists(path))
                self.assertTrue(os.path.exists(result_path))
                # slugify("new/title") → "new-title"
                self.assertIn("new-title", os.path.basename(result_path))
            finally:
                notoj.NOTES_DIR = old_notes

    def test_title_past_the_cap_keeps_its_tail(self):
        # derive_title cuts the first line at TITLE_MAX, so a title written
        # whole past the cap differs from it — adopting that cut would trim
        # the title and rename the file.
        long = "x" * notoj.TITLE_MAX + ")"
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, long + ".md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    f"title: {long}\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2000-01-01T00:00:00Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    f"{long}\n"
                ))
                result_path = notoj.normalize_external_note(path)
                self.assertEqual(result_path, path)
                with open(path, encoding="utf-8") as f:
                    self.assertIn(f"title: {long}\n", f.read())
            finally:
                notoj.NOTES_DIR = old_notes

    def test_no_change_when_title_matches(self):
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "my-note.md")
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                content = (
                    "---\n"
                    "id: abc\n"
                    "title: my note\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    f"modified: {now_iso}\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "my note\n"
                )
                self._write(path, content)
                # Touch mtime to match modified: field so no change is needed.
                # The file's mtime and the modified field will differ, so it will update;
                # but at least the file should still exist and title unchanged.
                notoj.normalize_external_note(path)
                self.assertTrue(os.path.exists(path))
            finally:
                notoj.NOTES_DIR = old_notes

    def test_no_frontmatter_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "plain.md")
                self._write(path, "just plain text")
                notoj.normalize_external_note(path)  # should not raise
                self.assertTrue(os.path.exists(path))
            finally:
                notoj.NOTES_DIR = old_notes

    def test_backfills_missing_housekeeping_fields(self):
        # An externally-produced note with a partial frontmatter (id/title/tags
        # but no created/modified/version) should have the missing fields
        # filled in so it loads with a real modified date.
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "craigslist-post.md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    "title: Craigslist Post\n"
                    "tags:\n"
                    "  - inventory\n"
                    "---\n"
                    "\n"
                    "# Craigslist Post\n"
                    "\n"
                    "Body with a --- horizontal rule.\n"
                ))
                notoj.normalize_external_note(path)
                n = notoj.load_md(path)
                self.assertIsNotNone(n)
                self.assertGreater(n["modificationDate"], 0)
                self.assertGreater(n["creationDate"], 0)
                self.assertEqual(n["version"], "1")
                # The body's --- rule must survive — only the real frontmatter
                # fence is touched.
                self.assertIn("horizontal rule", n["content"])
                self.assertEqual(n["tags"], ["inventory"])
            finally:
                notoj.NOTES_DIR = old_notes

    def test_canonical_strips_bom_and_crlf_preserving_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "external.md")
            with open(path, "wb") as f:
                f.write(
                    b"\xef\xbb\xbf"  # UTF-8 BOM
                    b"---\r\n"
                    b"id: abc\r\n"
                    b"title: External\r\n"
                    b"---\r\n"
                    b"\r\n"
                    b"External\r\n"
                )
            os.utime(path, (1_000_000_000, 1_000_000_000))
            notoj.ensure_canonical(path)
            with open(path, "rb") as f:
                raw = f.read()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r", raw)
            self.assertTrue(raw.startswith(b"---\n"))
            # mtime preserved so the cleanup doesn't read as a fresh edit.
            self.assertEqual(int(os.path.getmtime(path)), 1_000_000_000)

    def test_canonical_no_rewrite_when_already_clean(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "clean.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write("---\nid: abc\ntitle: Clean\n---\n\nClean\n")
            before = os.stat(path).st_mtime_ns
            notoj.ensure_canonical(path)
            # Untouched file: same mtime (no rewrite).
            self.assertEqual(os.stat(path).st_mtime_ns, before)

    def test_canonical_then_adopt_does_not_double_front(self):
        # A BOM+CRLF file with a partial frontmatter must be canonicalized and
        # backfilled — never given a second frontmatter block.
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "post.md")
                with open(path, "wb") as f:
                    f.write(
                        b"\xef\xbb\xbf"
                        b"---\r\n"
                        b"id: abc\r\n"
                        b"title: Post\r\n"
                        b"tags: []\r\n"
                        b"---\r\n"
                        b"\r\n"
                        b"Post\r\n"
                    )
                notoj.ensure_canonical(path)
                notoj.ensure_frontmatter(path)  # must be a no-op now
                notoj.normalize_external_note(path)
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                self.assertEqual(text.count("\n---\n"), 1)  # single fence
                n = notoj.load_md(path)
                self.assertIsNotNone(n)
                self.assertEqual(n["title"], "Post")
                self.assertGreater(n["modificationDate"], 0)
            finally:
                notoj.NOTES_DIR = old_notes

    def test_backfill_is_idempotent(self):
        # After backfilling, a second pass must make no further changes — i.e.
        # the file is no longer rewritten on every scan.
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                path = os.path.join(d, "post.md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    "title: Post\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "Post\n"
                ))
                notoj.normalize_external_note(path)
                with open(path, encoding="utf-8") as f:
                    first = f.read()
                notoj.normalize_external_note(path)
                with open(path, encoding="utf-8") as f:
                    second = f.read()
                self.assertEqual(first, second)
            finally:
                notoj.NOTES_DIR = old_notes

    def test_rename_collision_handled(self):
        """When the new filename already exists, should number it."""
        # Use "/" in titles so slugify produces a predictable "-" slug.
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                # Pre-create the destination slug "new-title.md"
                dest = os.path.join(d, "new-title.md")
                self._write(dest, (
                    "---\n"
                    "id: other\n"
                    "title: new/title\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2000-01-01T00:00:00Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "new/title\n"
                ))
                path = os.path.join(d, "old-title.md")
                self._write(path, (
                    "---\n"
                    "id: abc\n"
                    "title: old/title\n"
                    "created: 2013-10-08T13:08:43Z\n"
                    "modified: 2000-01-01T00:00:00Z\n"
                    "version: 1\n"
                    "tags: []\n"
                    "---\n"
                    "\n"
                    "new/title\n"
                ))
                result_path = notoj.normalize_external_note(path)
                # "new-title.md" is taken so should produce "new-title (2).md"
                self.assertTrue(os.path.exists(dest))  # original untouched
                self.assertIn("(2)", os.path.basename(result_path))
            finally:
                notoj.NOTES_DIR = old_notes


# ---------------------------------------------------------------------------
# title / content / tags helpers
# ---------------------------------------------------------------------------

class TestNoteHelpers(unittest.TestCase):
    def test_title_from_field(self):
        n = make_note(title="My Title")
        self.assertEqual(notoj.title(n), "My Title")

    def test_title_fallback_to_content(self):
        n = make_note(title="", content="First line\nSecond line")
        self.assertEqual(notoj.title(n), "First line")

    def test_title_untitled_when_empty(self):
        n = make_note(title="", content="")
        self.assertEqual(notoj.title(n), "(untitled)")

    def test_title_untitled_when_whitespace_content(self):
        n = make_note(title="", content="   \n   ")
        self.assertEqual(notoj.title(n), "(untitled)")

    def test_content_returns_body(self):
        n = make_note(content="body text")
        self.assertEqual(notoj.content(n), "body text")

    def test_content_empty(self):
        n = make_note(content="")
        self.assertEqual(notoj.content(n), "")

    def test_tags_joined(self):
        # tags() applies the configured display order (default: frequency
        # high->low, ties alphabetical). With no frequency data loaded both
        # tags rank equal, so the alphabetical tie-break decides.
        n = make_note(tags=["foo", "bar"])
        notoj.TAG_FREQ = {}
        self.assertEqual(notoj.tags(n), "bar foo")

    def test_tags_ordered_by_frequency(self):
        n = make_note(tags=["rare", "common"])
        notoj.TAG_FREQ = {"common": 50, "rare": 2}
        try:
            self.assertEqual(notoj.tags(n), "common rare")
        finally:
            notoj.TAG_FREQ = {}

    def test_tags_empty(self):
        n = make_note(tags=[])
        self.assertEqual(notoj.tags(n), "")


# ---------------------------------------------------------------------------
# Resurface: find_loops / snooze / schedule / parse_when / remove_tag
# ---------------------------------------------------------------------------

class TestFindLoops(unittest.TestCase):
    def _loop(self, nid, modified, tags=("loop",)):
        return make_note(title=nid, tags=list(tags), modified=modified, path=f"/tmp/{nid}.md")

    def test_only_loop_tagged_surface(self):
        now = 1_000_000.0
        looped = make_note(title="a", tags=["loop"], modified=now - 100, path="/tmp/a.md")
        other = make_note(title="b", tags=["inventory"], modified=now, path="/tmp/b.md")
        looped["id"], other["id"] = "a", "b"
        loops = notoj.find_loops([looped, other], {}, now=now)
        self.assertEqual([n["id"] for n in loops], ["a"])

    def test_most_stale_first(self):
        now = 1_000_000.0
        n_old = make_note(title="old", tags=["loop"], modified=now - 9999, path="/tmp/old.md")
        n_new = make_note(title="new", tags=["loop"], modified=now - 10, path="/tmp/new.md")
        n_old["id"], n_new["id"] = "old", "new"
        loops = notoj.find_loops([n_new, n_old], {}, now=now)
        self.assertEqual([n["id"] for n in loops], ["old", "new"])

    def test_snoozed_into_future_excluded(self):
        now = 1_000_000.0
        n = make_note(title="x", tags=["loop"], modified=now - 50, path="/tmp/x.md")
        n["id"] = "x"
        review = {"x": {"due": now + 86400}}
        self.assertEqual(notoj.find_loops([n], review, now=now), [])

    def test_due_in_past_included(self):
        now = 1_000_000.0
        n = make_note(title="x", tags=["loop"], modified=now - 50, path="/tmp/x.md")
        n["id"] = "x"
        review = {"x": {"due": now - 10}}
        self.assertEqual(len(notoj.find_loops([n], review, now=now)), 1)


class TestMeetingPins(unittest.TestCase):
    # 2026-10-16 10:15-11:00 at -04:00, as epoch seconds.
    START = datetime(2026, 10, 16, 14, 15, tzinfo=timezone.utc).timestamp()
    END = START + 45 * 60

    def note(self, *meetings, path="/v/n.md"):
        n = make_note(path=path)
        n["meetings"] = [notoj.parse_meeting(m) for m in meetings]
        return n

    def test_parses_the_written_forms(self):
        want = (self.START, self.END)
        for s in ("2026-10-16 10:15-11:00 -04:00", "2026-10-16 10:15–11:00 -0400",
                  "  2026-10-16 10:15 - 11:00 -04:00 "):
            self.assertEqual(notoj.parse_meeting(s), want, s)

    def test_takes_a_calendar_exports_z_and_seconds(self):
        want = (self.START, self.END)
        for s in ("2026-10-16 14:15-15:00 Z", "2026-10-16 14:15-15:00Z",
                  "2026-10-16 10:15:00-11:00:00 -04:00",
                  "2026-10-16 14:15:00-15:00:00 Z"):
            self.assertEqual(notoj.parse_meeting(s), want, s)

    def test_rejects_what_isnt_a_meeting(self):
        for s in ("", None, "tomorrow", "2026-10-16", "2026-02-30 10:00-11:00",
                  "2026-10-16 25:00-26:00"):
            self.assertIsNone(notoj.parse_meeting(s), s)

    def test_end_before_start_runs_past_midnight(self):
        start, end = notoj.parse_meeting("2026-10-16 23:30-00:30 -04:00")
        self.assertEqual(end - start, 3600)

    def test_no_offset_means_local_time(self):
        start, _ = notoj.parse_meeting("2026-10-16 10:15-11:00")
        self.assertEqual(start, datetime(2026, 10, 16, 10, 15).timestamp())

    def test_load_md_reads_a_list_or_one_inline_entry(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.md")
            for block in ("meetings:\n  - 2026-10-16 10:15-11:00 -04:00\n  - junk\n",
                          'meetings: "2026-10-16 10:15-11:00 -04:00"\n'):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(f"---\nid: m\n{block}tags: []\n---\n\nM\n")
                self.assertEqual(notoj.load_md(p)["meetings"],
                                 [(self.START, self.END)], block)

    def test_window_runs_five_minutes_before_to_an_hour_after_the_end(self):
        n = self.note("2026-10-16 10:15-11:00 -04:00")
        pin = lambda t: notoj.meeting_pin(n, t)
        self.assertIsNone(pin(self.START - 5 * 60 - 1))
        self.assertEqual(pin(self.START - 5 * 60), (self.START, False))  # amber
        self.assertEqual(pin(self.START), (self.START, True))            # green
        self.assertEqual(pin(self.END + 3600 - 1), (self.START, True))
        self.assertIsNone(pin(self.END + 3600))

    def test_series_note_pins_on_whichever_meeting_is_on(self):
        n = self.note("2026-10-09 10:15-11:00 -04:00", "2026-10-16 10:15-11:00 -04:00")
        self.assertEqual(notoj.meeting_pin(n, self.START + 60), (self.START, True))
        self.assertIsNone(notoj.meeting_pin(n, self.START + 3 * 86400))

    def test_pinned_notes_lead_earliest_first_and_the_rest_keep_order(self):
        a = make_note(path="/v/a.md")
        later = self.note("2026-10-16 10:30-11:00 -04:00", path="/v/later.md")
        b = make_note(path="/v/b.md")
        sooner = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/sooner.md")
        # 10:35: both are on. At 10:16 the 10:30 one isn't pinned yet.
        out = notoj.pin_meetings([a, later, b, sooner], self.START + 20 * 60)
        self.assertEqual([n["path"] for n in out],
                         ["/v/sooner.md", "/v/later.md", "/v/a.md", "/v/b.md"])
        out = notoj.pin_meetings([a, later, b, sooner], self.START + 60)
        self.assertEqual([n["path"] for n in out],
                         ["/v/sooner.md", "/v/a.md", "/v/later.md", "/v/b.md"])

    def test_pin_with_names_are_normalized(self):
        self.assertEqual(
            notoj.note_names(["AbbVie account", "[[Product sync 2026-10-09]]",
                              "Planning.md", "  ", None]),
            ["abbvie account", "product sync 2026-10-09", "planning"])
        self.assertEqual(notoj.note_names("AbbVie account"), ["abbvie account"])
        self.assertEqual(notoj.note_names(None), [])

    def test_load_md_reads_pin_with(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.md")
            with open(p, "w", encoding="utf-8") as f:
                f.write("---\nid: m\npin_with:\n  - AbbVie account\ntags: []\n---\n\nM\n")
            self.assertEqual(notoj.load_md(p)["pin_with"], ["abbvie account"])

    def test_companions_pin_under_their_meeting(self):
        acct = make_note(path="/v/AbbVie account.md")
        other = make_note(path="/v/Other.md")
        mtg = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/AbbVie readout.md")
        mtg["pin_with"] = ["abbvie account", "no such note"]   # a miss is skipped
        out = notoj.pin_meetings([other, acct, mtg], self.START - 60)
        self.assertEqual([n["path"] for n in out],
                         ["/v/AbbVie readout.md", "/v/AbbVie account.md", "/v/Other.md"])
        marks = notoj.pin_marks([other, acct, mtg], self.START - 60)
        self.assertEqual(marks, {id(mtg): (False, False), id(acct): (False, True)})
        self.assertIsNone(notoj.pin_marks([acct], self.START - 60).get(id(acct)))

    def test_a_shared_companion_shows_once_under_the_earliest_meeting(self):
        acct = make_note(path="/v/Acme account.md")
        first = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/first.md")
        second = self.note("2026-10-16 10:30-11:00 -04:00", path="/v/second.md")
        for m in (first, second):
            m["pin_with"] = ["acme account"]
        out = notoj.pin_meetings([acct, second, first], self.START + 20 * 60)
        self.assertEqual([n["path"] for n in out],
                         ["/v/first.md", "/v/Acme account.md", "/v/second.md"])

    def test_a_shared_stem_resolves_to_the_meeting_notes_own_folder(self):
        # Two notes named Standup in different kajeroj: the meeting note's
        # own folder wins, whatever order the notes came in. With no note
        # in that folder, the first in list order is taken, every time.
        a = make_note(path="/v/clients/Standup.md")
        b = make_note(path="/v/internal/Standup.md")
        mtg = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/internal/Sync.md")
        mtg["pin_with"] = ["standup"]
        for order in ([a, b, mtg], [b, a, mtg]):
            plan = notoj.pin_plan(order, self.START)
            self.assertEqual([n["path"] for n, _, _ in plan],
                             ["/v/internal/Sync.md", "/v/internal/Standup.md"])
        far = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/other/Sync.md")
        far["pin_with"] = ["standup"]
        plan = notoj.pin_plan([b, a, far], self.START)
        self.assertEqual([n["path"] for n, _, _ in plan],
                         ["/v/other/Sync.md", "/v/internal/Standup.md"])

    def test_a_companion_with_its_own_meeting_keeps_its_own_place(self):
        later = self.note("2026-10-16 10:30-11:00 -04:00", path="/v/later.md")
        first = self.note("2026-10-16 10:15-11:00 -04:00", path="/v/first.md")
        first["pin_with"] = ["later"]
        plan = notoj.pin_plan([later, first], self.START + 20 * 60)
        self.assertEqual([(n["path"], c) for n, _, c in plan],
                         [("/v/first.md", False), ("/v/later.md", False)])

    def test_setting_defaults_on_and_turns_off(self):
        saved = notoj._config_cache
        self.addCleanup(setattr, notoj, "_config_cache", saved)
        notoj._config_cache = {}
        self.assertTrue(notoj.meeting_pins_on())
        for v in ("false", "off", "no", "0"):
            notoj._config_cache = {"meeting_pins": v}
            self.assertFalse(notoj.meeting_pins_on(), v)

    def test_nothing_pinned_returns_the_list_itself(self):
        notes = [make_note(path="/v/a.md"), self.note("2026-10-09 10:15-11:00 -04:00")]
        self.assertIs(notoj.pin_meetings(notes, self.START), notes)


class TestLoadCompletesPartialFrontmatter(unittest.TestCase):
    """A note on disk at startup with only part of a frontmatter block (a
    prep note written with just meetings:, while notoj wasn't running) gets
    the rest, as the rescan gives a note that arrives while notoj runs."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self._old = notoj.NOTES_DIR, notoj.REVIEW_FILE
        notoj.NOTES_DIR = self.d
        notoj.REVIEW_FILE = os.path.join(self.d, ".notoj_review.json")
        self.addCleanup(lambda: setattr(notoj, "NOTES_DIR", self._old[0])
                        or setattr(notoj, "REVIEW_FILE", self._old[1]))

    def test_meetings_only_block_is_completed_and_keeps_its_date(self):
        p = os.path.join(self.d, "Acme kickoff 2026-10-20.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write("---\nmeetings:\n  - 2026-10-20 10:00-10:30 -04:00\n---\n\n"
                    "Acme kickoff 2026-10-20\n\nprep\n")
        os.utime(p, (1_791_000_000, 1_791_000_000))
        [n] = notoj.load()
        self.assertEqual(n["title"], "Acme kickoff 2026-10-20")
        self.assertEqual(n["modificationDate"], 1_791_000_000)
        self.assertEqual(n["creationDate"], 1_791_000_000)
        self.assertEqual(n["version"], "1")
        self.assertTrue(n["id"])
        self.assertEqual(len(n["meetings"]), 1)
        self.assertEqual(int(os.path.getmtime(n["path"])), 1_791_000_000)

    def test_an_untitled_note_is_left_alone(self):
        # A new, empty note has no title: line and no body to derive one
        # from. That isn't incomplete: normalize would change nothing, so
        # load() must not send it through normalize on every launch.
        p = os.path.join(self.d, "Untitled.md")
        text = ("---\nid: u\ncreated: 2026-10-01T00:00:00Z\n"
                "modified: 2026-10-01T00:00:00Z\nversion: 1\ntags: []\n---\n\n")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        os.utime(p, (OCT_1, OCT_1))
        with unittest.mock.patch.object(notoj, "normalize_external_note") as norm:
            notoj.load()
        norm.assert_not_called()

    def test_a_complete_block_is_not_rewritten(self):
        p = os.path.join(self.d, "Done.md")
        text = ("---\nid: d\ntitle: Done\ncreated: 2026-10-01T00:00:00Z\n"
                "modified: 2026-10-01T00:00:00Z\nversion: 3\ntags: []\n---\n\nDone\n")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        os.utime(p, (OCT_1, OCT_1))
        with unittest.mock.patch.object(notoj, "normalize_external_note") as norm:
            notoj.load()
        norm.assert_not_called()
        self.assertEqual(open(p, encoding="utf-8").read(), text)


# 2026-10-01T00:00:00Z, the modified: the startup-load fixtures carry.
OCT_1 = 1_790_812_800


class TestLoadAdoptsAFewChangedNotes(unittest.TestCase):
    """Notes changed while notoj was closed: startup adopts fewer than
    ADOPT_AT_START as the rescan would, and leaves a bigger batch unadopted
    for the g? walk."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self._old = notoj.NOTES_DIR, notoj.REVIEW_FILE
        notoj.NOTES_DIR = self.d
        notoj.REVIEW_FILE = os.path.join(self.d, ".notoj_review.json")
        self.addCleanup(lambda: setattr(notoj, "NOTES_DIR", self._old[0])
                        or setattr(notoj, "REVIEW_FILE", self._old[1]))

    def write(self, name, title, mtime=OCT_1 + 3600):
        # Complete block, dated OCT_1; the file's mtime an hour later, as an
        # edit made elsewhere leaves it.
        p = os.path.join(self.d, name + ".md")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"---\nid: {name}\ntitle: {name}\ncreated: 2026-10-01T00:00:00Z\n"
                    f"modified: 2026-10-01T00:00:00Z\nversion: 2\ntags: []\n---\n\n"
                    f"{title}\n")
        os.utime(p, (mtime, mtime))
        return p

    def test_a_few_are_adopted(self):
        for i in range(notoj.ADOPT_AT_START - 2):
            self.write(f"n{i}", f"n{i}")
        self.write("old", "new title", mtime=OCT_1)   # one under the threshold
        notes = {n["id"]: n for n in notoj.load()}
        self.assertEqual(notes["n0"]["modificationDate"], OCT_1 + 3600)
        self.assertEqual(notes["old"]["title"], "new title")
        self.assertEqual(os.path.basename(notes["old"]["path"]), "new title.md")
        self.assertFalse(any(n.get("unadopted") for n in notes.values()))
        self.assertEqual(int(os.path.getmtime(notes["n0"]["path"])), OCT_1 + 3600)

    def test_a_batch_is_left_and_flagged(self):
        paths = [self.write(f"n{i}", f"n{i}") for i in range(notoj.ADOPT_AT_START)]
        before = [open(p, encoding="utf-8").read() for p in paths]
        notes = notoj.load()
        self.assertEqual([open(p, encoding="utf-8").read() for p in paths], before)
        self.assertEqual(len(notoj.fix_list(notes)), notoj.ADOPT_AT_START)
        self.assertEqual(notes[0]["unadopted"]["modified"],
                         ("2026-10-01T00:00:00Z", "2026-10-01T01:00:00Z"))

    def test_a_note_open_in_an_editor_is_not_counted(self):
        paths = [self.write(f"n{i}", f"n{i}") for i in range(notoj.ADOPT_AT_START)]
        with unittest.mock.patch.object(notoj, "edit_locked",
                                        side_effect=lambda p: p == paths[0]):
            notes = {n["path"]: n for n in notoj.load()}
        self.assertFalse(notes[paths[0]].get("unadopted"))
        self.assertEqual(notes[paths[1]]["modificationDate"], OCT_1 + 3600)

    def test_notice_shows_the_edits(self):
        n = make_note(title="A", path="/v/A.md")
        n["unadopted"] = {"title": ("", "A"), "modified": ("x", "y")}
        text = "\n".join(notoj.fix_notice(n, 7))
        self.assertIn("title:  (none)  →  A", text)
        self.assertIn("modified:  x  →  y", text)
        self.assertIn("r  adopt the rest (7 left)", text)
        self.assertNotIn("meetings:", text)


class TestBadMeetings(unittest.TestCase):
    """A meetings: line that doesn't parse is kept, as written, for the g?
    walk and the warning, instead of vanishing."""

    def test_unparsed_entries_are_kept_as_written(self):
        self.assertEqual(notoj.bad_meetings(["2026-10-16 10:15-11:00 -04:00",
                                             "2026-10-16 10:15am", "tomorrow"]),
                         ["2026-10-16 10:15am", "tomorrow"])
        self.assertEqual(notoj.bad_meetings("2026-10-16 10:15-11:00Z"), [])
        self.assertEqual(notoj.bad_meetings(None), [])

    def test_load_md_carries_them(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "M.md")
            with open(p, "w", encoding="utf-8") as f:
                f.write("---\nid: m\ntitle: M\nmeetings:\n  - 2026-10-16 10:15 EDT\n"
                        "  - 2026-10-16 12:00-12:30 -04:00\n---\n\nM\n")
            n = notoj.load_md(p)
        self.assertEqual(n["meetings_bad"], ["2026-10-16 10:15 EDT"])
        self.assertEqual(len(n["meetings"]), 1)

    def test_listed_to_fix_only_while_pins_are_on(self):
        saved = notoj._config_cache
        self.addCleanup(setattr, notoj, "_config_cache", saved)
        n = make_note(path="/v/M.md")
        n["meetings_bad"] = ["tomorrow"]
        notoj._config_cache = {}
        self.assertEqual(notoj.fix_list([n, make_note(path="/v/x.md")]), [n])
        notoj._config_cache = {"meeting_pins": "false"}
        self.assertEqual(notoj.fix_list([n]), [])

    def test_notice_names_the_lines_and_offers_no_adopt(self):
        n = make_note(title="M", path="/v/M.md")
        n["meetings_bad"] = ["2026-10-16 10:15am"]
        text = "\n".join(notoj.fix_notice(n, 0))
        self.assertIn("  - 2026-10-16 10:15am", text)
        self.assertIn("e  open it", text)
        self.assertNotIn("adopt", text)


class TestSnoozeLoop(unittest.TestCase):
    def test_fixed_horizon_does_not_grow(self):
        now = 1_000_000.0
        review = {}
        d1 = notoj.snooze_loop(review, "x", now=now)
        # snooze again from the new "now" — still the same fixed horizon
        d2 = notoj.snooze_loop(review, "x", now=now + 1)
        self.assertEqual(d1, notoj.SNOOZE_DAYS)
        self.assertEqual(d2, notoj.SNOOZE_DAYS)

    def test_sets_due(self):
        now = 1_000_000.0
        review = {}
        notoj.snooze_loop(review, "x", now=now)
        self.assertEqual(review["x"]["due"], now + notoj.SNOOZE_DAYS * 86400)


class TestParseWhen(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0

    def test_relative_days(self):
        self.assertEqual(notoj.parse_when("+10d", self.now), self.now + 10 * 86400)

    def test_bare_number_is_days(self):
        self.assertEqual(notoj.parse_when("14", self.now), self.now + 14 * 86400)

    def test_weeks(self):
        self.assertEqual(notoj.parse_when("2w", self.now), self.now + 14 * 86400)

    def test_months(self):
        self.assertEqual(notoj.parse_when("3mo", self.now), self.now + 90 * 86400)

    def test_years(self):
        self.assertEqual(notoj.parse_when("1y", self.now), self.now + 365 * 86400)

    def test_keyword_tomorrow(self):
        self.assertEqual(notoj.parse_when("tomorrow", self.now), self.now + 86400)

    def test_keyword_someday(self):
        self.assertEqual(notoj.parse_when("someday", self.now), self.now + 365 * 86400)

    def test_iso_date(self):
        ts = notoj.parse_when("2026-12-01", self.now)
        self.assertEqual(
            datetime.fromtimestamp(ts).strftime("%Y-%m-%d"), "2026-12-01"
        )

    def test_garbage_returns_none(self):
        self.assertIsNone(notoj.parse_when("whenever-ish", self.now))

    def test_empty_returns_none(self):
        self.assertIsNone(notoj.parse_when("", self.now))


class TestParseCalendarWhen(unittest.TestCase):
    """Month names, US month/day and weekdays, from Friday 2026-10-02."""

    def setUp(self):
        self.now = datetime(2026, 10, 2, 15, 30).timestamp()

    def when(self, s):
        ts = notoj.parse_when(s, self.now)
        return None if ts is None else datetime.fromtimestamp(ts).strftime("%Y-%m-%d")

    def test_month_name_spellings(self):
        for s in ("december", "Dec", "decem", "next december"):
            self.assertEqual(self.when(s), "2026-12-01", s)

    def test_sept_is_a_prefix(self):
        self.assertEqual(self.when("sept"), "2027-09-01")

    def test_month_and_day_either_order(self):
        for s in ("dec 1", "1 dec", "Dec 1,", "december 15"):
            self.assertEqual(self.when(s)[:7], "2026-12", s)
        self.assertEqual(self.when("dec 15"), "2026-12-15")

    def test_month_with_year(self):
        self.assertEqual(self.when("dec 1 2027"), "2027-12-01")
        self.assertEqual(self.when("dec 2027"), "2027-12-01")

    def test_us_numeric(self):
        self.assertEqual(self.when("12/1"), "2026-12-01")
        self.assertEqual(self.when("12/1/27"), "2027-12-01")

    def test_past_or_today_rolls_to_next_year(self):
        self.assertEqual(self.when("oct"), "2027-10-01")   # this month's 1st is past
        self.assertEqual(self.when("10/2"), "2027-10-02")  # today
        self.assertEqual(self.when("3/1"), "2027-03-01")

    def test_weekday_is_next_occurrence(self):
        self.assertEqual(self.when("mon"), "2026-10-05")
        self.assertEqual(self.when("next friday"), "2026-10-09")  # never today
        self.assertEqual(self.when("fri"), "2026-10-09")

    def test_ambiguous_or_invalid_is_none(self):
        for s in ("ma", "ju", "2/30", "13/1", "dec 1 2 3", "dec banana", "next"):
            self.assertIsNone(notoj.parse_when(s, self.now), s)

    def test_bare_number_still_days(self):
        self.assertEqual(notoj.parse_when("12", self.now), self.now + 12 * 86400)


class TestScheduleLoop(unittest.TestCase):
    def test_sets_explicit_due(self):
        review = {}
        notoj.schedule_loop(review, "x", 123456.0)
        self.assertEqual(review["x"]["due"], 123456.0)


class TestApplySchedule(unittest.TestCase):
    """apply_schedule is what both S and `.` call, so a repeated schedule is
    recorded — and therefore undone — exactly like a typed one."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self._old = notoj.REVIEW_FILE
        notoj.REVIEW_FILE = os.path.join(self.dir.name, ".notoj_review.json")
        self.acts = []
        self.note = {"id": "n1", "path": "/x/n1.md"}

    def tearDown(self):
        notoj.REVIEW_FILE = self._old
        self.dir.cleanup()

    def test_sets_due_records_and_persists(self):
        state = {"_review": {}}
        self.assertTrue(
            notoj.apply_schedule(state, self.note, "2w", self.acts.append))
        due = state["_review"]["n1"]["due"]
        self.assertAlmostEqual(due, notoj.parse_when("2w"), delta=5)
        self.assertEqual(notoj.load_review()["n1"]["due"], due)
        self.assertEqual(len(self.acts), 1)
        self.assertEqual(self.acts[0]["kind"], "defer")
        self.assertIsNone(self.acts[0]["before"])
        self.assertEqual(self.acts[0]["path"], "/x/n1.md")

    def test_unparseable_when_changes_nothing(self):
        state = {"_review": {}}
        self.assertFalse(
            notoj.apply_schedule(state, self.note, "whenever-ish",
                                 self.acts.append))
        self.assertEqual(state["_review"], {})
        self.assertEqual(self.acts, [])

    def test_repeat_is_undone_like_a_typed_one(self):
        # Schedule twice, as `.` down a queue would; undo must restore the
        # prior entry rather than deleting it.
        state = {"_review": {}}
        notoj.apply_schedule(state, self.note, "2w", self.acts.append)
        first = dict(state["_review"]["n1"])
        notoj.apply_schedule(state, self.note, "1y", self.acts.append)
        self.assertNotEqual(state["_review"]["n1"], first)
        notoj.undo_action(self.acts[-1], state["_review"])
        self.assertEqual(state["_review"]["n1"], first)


class TestRepeatLastChange(unittest.TestCase):
    """`.` repeats whichever change was made last — the tag addition or the
    loop schedule — rather than being pinned to one of them by mode."""

    def test_nothing_to_repeat(self):
        self.assertIsNone(notoj.repeatable({}))

    def test_tags_only(self):
        self.assertEqual(
            notoj.repeatable({"_last_tags": "todo", "_last_repeat": "tags"}),
            "tags")

    def test_schedule_while_resurfacing(self):
        self.assertEqual(
            notoj.repeatable({"_last_sched": "2w", "_last_repeat": "sched",
                              "review_mode": True}),
            "sched")

    def test_most_recent_wins_in_either_direction(self):
        base = {"_last_tags": "todo", "_last_sched": "2w", "review_mode": True}
        self.assertEqual(notoj.repeatable({**base, "_last_repeat": "sched"}),
                         "sched")
        # Tagging in the resurface view puts `.` back on the tag.
        self.assertEqual(notoj.repeatable({**base, "_last_repeat": "tags"}),
                         "tags")

    def test_schedule_does_not_leak_out_of_the_resurface_view(self):
        # A schedule only means anything against a loop in the queue, so
        # outside it `.` falls back to the tag — or to nothing at all.
        self.assertEqual(
            notoj.repeatable({"_last_sched": "2w", "_last_repeat": "sched",
                              "_last_tags": "todo", "review_mode": False}),
            "tags")
        self.assertIsNone(
            notoj.repeatable({"_last_sched": "2w", "_last_repeat": "sched",
                              "review_mode": False}))


class TestReviewRoundTrip(unittest.TestCase):
    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as d:
            old = notoj.REVIEW_FILE
            notoj.REVIEW_FILE = os.path.join(d, ".notoj_review.json")
            try:
                notoj.save_review({"x": {"due": 5.0}})
                self.assertEqual(notoj.load_review(), {"x": {"due": 5.0}})
            finally:
                notoj.REVIEW_FILE = old

    def test_load_missing_returns_empty(self):
        old = notoj.REVIEW_FILE
        notoj.REVIEW_FILE = "/no/such/review.json"
        try:
            self.assertEqual(notoj.load_review(), {})
        finally:
            notoj.REVIEW_FILE = old


class TestRemoveTag(unittest.TestCase):
    def _note(self, tags_block="tags:\n  - loop\n", body="Find a tax CPA #loop\n"):
        return (
            "---\n"
            "id: abc\n"
            "created: 2013-10-08T13:08:43Z\n"
            "modified: 2013-10-08T13:08:43Z\n"
            "version: 1\n"
            f"{tags_block}"
            "---\n"
            "\n"
            f"{body}"
        )

    def test_removes_frontmatter_and_inline(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note())
            self.assertTrue(notoj.remove_tag(path, "loop"))
            text = open(path, encoding="utf-8").read()
            self.assertNotIn("- loop", text)
            self.assertNotIn("#loop", text)
            self.assertIn("Find a tax CPA", text)

    def test_leaves_code_alone(self):
        # Code is never read as a tag, so closing the loop mustn't edit it.
        body = ("Find a tax CPA #loop 2026-06-12\n"
                "Type `#loop 2w` to schedule.\n"
                "```\n#loop 3d\n```\n")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note(body=body))
            self.assertTrue(notoj.remove_tag(path, "loop"))
            text = open(path, encoding="utf-8").read()
            self.assertNotIn("2026-06-12", text)       # prose tag + date go
            self.assertIn("Type `#loop 2w` to schedule.\n", text)
            self.assertIn("```\n#loop 3d\n```\n", text)

    def test_keeps_other_tags(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note(tags_block="tags:\n  - loop\n  - debt\n"))
            notoj.remove_tag(path, "loop")
            text = open(path, encoding="utf-8").read()
            self.assertIn("  - debt", text)
            self.assertNotIn("  - loop", text)

    def test_absent_tag_no_change(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            content = self._note(tags_block="tags:\n  - debt\n", body="No loop here.\n")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.assertFalse(notoj.remove_tag(path, "loop"))
            self.assertEqual(open(path, encoding="utf-8").read(), content)

    def test_does_not_strip_loophole(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note(body="Mind the #loophole and #loop\n"))
            notoj.remove_tag(path, "loop")
            text = open(path, encoding="utf-8").read()
            self.assertIn("#loophole", text)
            self.assertNotIn("and #loop\n", text)

    def test_close_then_reopen_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note(tags_block="tags:\n  - loop\n", body="Renew passport\n"))
            self.assertTrue(notoj.remove_tag(path, "loop"))
            self.assertNotIn("- loop", open(path, encoding="utf-8").read())
            self.assertTrue(notoj.reopen_loop(path))
            self.assertIn("  - loop", open(path, encoding="utf-8").read())

    def test_reopen_preserves_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "note.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._note(tags_block="tags: []\n", body="Body\n"))
            notoj.reopen_loop(path, mod_ts=1_000_000.0)
            self.assertEqual(int(os.path.getmtime(path)), 1_000_000)

    def test_reopen_missing_file(self):
        self.assertFalse(notoj.reopen_loop("/no/such/file.md"))


class TestUndoRedoActions(unittest.TestCase):
    """undo_action / redo_action over every tracked action kind
    (trash, loop, edit, tags, defer)."""

    def _setdirs(self, d):
        self._old = (notoj.NOTES_DIR, notoj.TRASH_DIR)
        notoj.NOTES_DIR = d
        notoj.TRASH_DIR = os.path.join(d, ".trash")

    def _restore(self):
        notoj.NOTES_DIR, notoj.TRASH_DIR = self._old

    def _loopnote(self, path, body="Renew passport #loop\n"):
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                "---\nid: abc\ncreated: 2020-01-01T00:00:00Z\n"
                "modified: 2020-01-01T00:00:00Z\nversion: 1\ntags:\n  - loop\n---\n\n"
                + body
            )

    def test_edit_undo_redo(self):
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                # An edit changed the title before→after, so on disk the
                # post-edit file is after.md (check_rename renamed it).
                p_before = os.path.join(d, "before.md")
                p_after = os.path.join(d, "after.md")
                A = "---\nid: a\n---\n\nbefore\n"
                B = "---\nid: a\n---\n\nafter\n"
                with open(p_after, "w", encoding="utf-8") as f:
                    f.write(B)
                act = {"kind": "edit", "path": p_after, "before": A, "after": B}
                # Undo restores the old content AND the matching filename.
                self.assertEqual(notoj.undo_action(act), p_before)
                self.assertEqual(open(p_before, encoding="utf-8").read(), A)
                self.assertFalse(os.path.exists(p_after))
                # Redo brings back both the new content and filename.
                self.assertEqual(notoj.redo_action(act), p_after)
                self.assertEqual(open(p_after, encoding="utf-8").read(), B)
                self.assertFalse(os.path.exists(p_before))
            finally:
                self._restore()

    def test_loop_undo_redo(self):
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                p = os.path.join(d, "note.md")
                self._loopnote(p)
                notoj.remove_tag(p, "loop")  # simulate the x that produced the record
                act = {"kind": "loop", "path": p, "mod": 1_000_000.0}
                notoj.undo_action(act)
                self.assertIn("  - loop", open(p, encoding="utf-8").read())
                notoj.redo_action(act)
                self.assertNotIn("  - loop", open(p, encoding="utf-8").read())
            finally:
                self._restore()

    def test_tags_undo_redo(self):
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                p = os.path.join(d, "note.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(
                        "---\nid: abc\ncreated: 2020-01-01T00:00:00Z\n"
                        "modified: 2020-01-01T00:00:00Z\nversion: 1\n"
                        "tags:\n  - keep\n---\n\nSome note\n"
                    )
                added = notoj.add_tags(p, ["work", "idea"])
                self.assertEqual(added, ["work", "idea"])
                act = {"kind": "tags", "path": p, "added": added, "mod": 1_000_000.0}
                # Undo drops only the added tags and restores the mtime.
                self.assertEqual(notoj.undo_action(act), p)
                text = open(p, encoding="utf-8").read()
                self.assertIn("  - keep", text)
                self.assertNotIn("  - work", text)
                self.assertNotIn("  - idea", text)
                self.assertEqual(os.path.getmtime(p), 1_000_000.0)
                # Redo re-adds them.
                self.assertEqual(notoj.redo_action(act), p)
                text = open(p, encoding="utf-8").read()
                self.assertIn("  - work", text)
                self.assertIn("  - idea", text)
            finally:
                self._restore()

    def test_trash_undo_redo(self):
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                p = os.path.join(d, "note.md")
                self._loopnote(p)
                dest = notoj.do_trash(p)
                self.assertFalse(os.path.exists(p))
                self.assertTrue(os.path.exists(dest))
                act = {"kind": "trash", "orig": p, "trash": dest}
                focus = notoj.undo_action(act)  # restore
                self.assertEqual(focus, p)
                self.assertTrue(os.path.exists(p))
                self.assertIsNone(notoj.redo_action(act))  # re-trash hides note
                self.assertFalse(os.path.exists(p))
                self.assertTrue(os.path.exists(act["trash"]))
            finally:
                self._restore()

    def test_trash_redo_skips_a_note_that_moved(self):
        # Restored, then renamed elsewhere before the redo: skipped, not a
        # FileNotFoundError out of the main loop.
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                p = os.path.join(d, "note.md")
                self._loopnote(p)
                act = {"kind": "trash", "orig": p, "trash": notoj.do_trash(p)}
                notoj.undo_action(act)
                os.rename(p, os.path.join(d, "retitled.md"))
                self.assertIs(notoj.redo_action(act), notoj.STALE)
            finally:
                self._restore()

    def test_defer_undo_redo(self):
        # "defer" backs both snooze (z) and schedule (S): they only differ in
        # how the due date is computed, so one undo path covers both.
        with tempfile.TemporaryDirectory() as d:
            old = notoj.REVIEW_FILE
            notoj.REVIEW_FILE = os.path.join(d, ".notoj_review.json")
            try:
                now = 1_000_000.0
                # Snooze a loop with no prior review entry: undo removes the
                # entry entirely (the loop falls back to "due"); redo re-snoozes
                # and persists.
                review = {}
                notoj.snooze_loop(review, "n1", now=now)
                after = dict(review["n1"])
                act = {"kind": "defer", "id": "n1", "path": "/x/n1.md",
                       "before": None, "after": after}
                self.assertEqual(notoj.undo_action(act, review), "/x/n1.md")
                self.assertNotIn("n1", review)
                self.assertEqual(notoj.redo_action(act, review), "/x/n1.md")
                self.assertEqual(review["n1"], after)
                self.assertEqual(notoj.load_review()["n1"], after)

                # Schedule (S) a loop that was already snoozed: the new due date
                # overwrites the old entry, and undo restores the original
                # rather than deleting it.
                prior = {"due": now + 7 * 86400}
                review2 = {"n2": dict(prior)}
                before = dict(review2["n2"])
                notoj.schedule_loop(review2, "n2", now + 99 * 86400)
                act2 = {"kind": "defer", "id": "n2", "path": "/x/n2.md",
                        "before": before, "after": dict(review2["n2"])}
                notoj.undo_action(act2, review2)
                self.assertEqual(review2["n2"], prior)
            finally:
                notoj.REVIEW_FILE = old

    def test_do_restore_dedupes_when_original_taken(self):
        with tempfile.TemporaryDirectory() as d:
            self._setdirs(d)
            try:
                p = os.path.join(d, "note.md")
                self._loopnote(p)
                dest = notoj.do_trash(p)
                self._loopnote(p)  # a new note now occupies the original name
                restored = notoj.do_restore(dest, p)
                self.assertNotEqual(restored, p)
                self.assertTrue(os.path.exists(restored))
                self.assertTrue(os.path.exists(p))
            finally:
                self._restore()


class TestVersionIncrement(unittest.TestCase):
    """version is an edit counter: bumped on local content save (check_rename),
    preserved on adopting an external/synced edit (normalize_external_note)."""

    def _note(self, version="5", title="Foo", body="Foo\nbody\n", modified="2020-01-01T00:00:00Z"):
        return (
            "---\nid: abc\n"
            f"title: {title}\n"
            "created: 2013-10-08T13:08:43Z\n"
            f"modified: {modified}\n"
            f"version: {version}\n"
            "tags: []\n---\n\n" + body
        )

    def test_check_rename_increments(self):
        with tempfile.TemporaryDirectory() as d:
            old = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "Foo.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(self._note(version="5"))
                notoj.check_rename({"path": p})
                self.assertEqual(notoj.load_md(p)["version"], "6")
            finally:
                notoj.NOTES_DIR = old

    def test_check_rename_increments_successively(self):
        with tempfile.TemporaryDirectory() as d:
            old = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "Foo.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(self._note(version="5"))
                notoj.check_rename({"path": p})
                notoj.check_rename({"path": p})
                self.assertEqual(notoj.load_md(p)["version"], "7")
            finally:
                notoj.NOTES_DIR = old

    def test_check_rename_non_numeric_resets_to_one(self):
        with tempfile.TemporaryDirectory() as d:
            old = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "Foo.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(self._note(version="abc"))
                notoj.check_rename({"path": p})
                self.assertEqual(notoj.load_md(p)["version"], "1")
            finally:
                notoj.NOTES_DIR = old

    def test_normalize_preserves_version(self):
        with tempfile.TemporaryDirectory() as d:
            old = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "Foo.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(self._note(version="5", modified="2000-01-01T00:00:00Z"))
                os.utime(p, None)  # bump mtime so normalize sees a change to adopt
                notoj.normalize_external_note(p)
                text = open(p, encoding="utf-8").read()
                self.assertIn("version: 5", text)
                self.assertNotIn("2000-01-01", text)  # modified did update
            finally:
                notoj.NOTES_DIR = old


# ---------------------------------------------------------------------------
# ensure_id
# ---------------------------------------------------------------------------

class TestEnsureId(unittest.TestCase):
    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_inserts_missing_id(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "n.md")
            self._write(p, "---\ntitle: foo\ntags: []\n---\n\nfoo\n")
            old_mtime = os.path.getmtime(p) - 5000
            os.utime(p, (old_mtime, old_mtime))
            notoj.ensure_id(p)
            n = notoj.load_md(p)
            self.assertTrue(n["id"])
            # mtime preserved so the insertion doesn't read as an edit
            self.assertAlmostEqual(os.path.getmtime(p), old_mtime, places=3)

    def test_replaces_empty_id_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "n.md")
            self._write(p, "---\nid:\ntitle: foo\ntags: []\n---\n\nfoo\n")
            notoj.ensure_id(p)
            text = open(p, encoding="utf-8").read()
            self.assertEqual(text.count("\nid:"), 1)  # old empty id: line is gone
            self.assertTrue(notoj.load_md(p)["id"])

    def test_keeps_existing_id(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "n.md")
            body = "---\nid: abc123\ntitle: foo\ntags: []\n---\n\nfoo\n"
            self._write(p, body)
            notoj.ensure_id(p)
            self.assertEqual(open(p, encoding="utf-8").read(), body)


# ---------------------------------------------------------------------------
# rename_to_title
# ---------------------------------------------------------------------------

class TestRenameToTitle(unittest.TestCase):
    def _write_note(self, d, fname, title_text):
        p = os.path.join(d, fname)
        with open(p, "w", encoding="utf-8") as f:
            f.write(
                "---\nid: abc\n"
                f"title: {title_text}\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2020-01-01T00:00:00Z\n"
                "version: 1\ntags: []\n---\n\n"
                f"{title_text}\n"
            )
        return p

    def test_already_matching_name_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_note(d, "foo.md", "foo")
            self.assertEqual(notoj.rename_to_title(p), p)

    def test_renames_to_slug(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_note(d, "stale-name.md", "fresh title")
            result = notoj.rename_to_title(p)
            self.assertFalse(os.path.exists(p))
            self.assertEqual(os.path.basename(result), "fresh title.md")

    def test_collision_gets_numbered(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_note(d, "foo.md", "other note")
            p = self._write_note(d, "stale.md", "foo")
            result = notoj.rename_to_title(p)
            self.assertEqual(os.path.basename(result), "foo (2).md")

    def test_numbered_variant_of_own_slug_stays_put(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_note(d, "foo.md", "foo")
            p = self._write_note(d, "foo (2).md", "foo")
            self.assertEqual(notoj.rename_to_title(p), p)


# ---------------------------------------------------------------------------
# prune_review
# ---------------------------------------------------------------------------

class TestPruneReview(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0
        loop = make_note(title="loop note", tags=["loop"], path="/l.md")
        loop["id"] = "live"
        plain = make_note(title="plain", tags=[], path="/p.md")
        plain["id"] = "untagged"
        self.notes = [loop, plain]

    def test_keeps_future_snooze_on_live_loop(self):
        review = {"live": {"due": self.now + 100}}
        self.assertFalse(notoj.prune_review(review, self.notes, self.now))
        self.assertIn("live", review)

    def test_drops_expired_snooze(self):
        review = {"live": {"due": self.now - 100}}
        self.assertTrue(notoj.prune_review(review, self.notes, self.now))
        self.assertEqual(review, {})

    def test_drops_untagged_and_missing_notes(self):
        review = {
            "untagged": {"due": self.now + 100},
            "gone": {"due": self.now + 100},
        }
        self.assertTrue(notoj.prune_review(review, self.notes, self.now))
        self.assertEqual(review, {})

    def test_drops_malformed_entries(self):
        review = {"live": "not-a-dict"}
        self.assertTrue(notoj.prune_review(review, self.notes, self.now))
        self.assertEqual(review, {})


# ---------------------------------------------------------------------------
# normalize_external_note: modified comes from the file mtime, mtime preserved
# ---------------------------------------------------------------------------

class TestNormalizeUsesEditTime(unittest.TestCase):
    def test_modified_set_to_file_mtime_not_now(self):
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "my-note.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(
                        "---\nid: abc\ntitle: my note\n"
                        "created: 2013-10-08T13:08:43Z\n"
                        "modified: 2000-01-01T00:00:00Z\n"
                        "version: 1\ntags: []\n---\n\nmy note\n"
                    )
                # Pretend the external edit happened a day ago.
                edit_ts = datetime.now().timestamp() - 86400
                os.utime(p, (edit_ts, edit_ts))
                edit_iso = datetime.fromtimestamp(edit_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                notoj.normalize_external_note(p)
                text = open(p, encoding="utf-8").read()
                self.assertIn(f"modified: {edit_iso}", text)
                # And the mtime is restored, so mtime == modified stays stable.
                self.assertAlmostEqual(os.path.getmtime(p), edit_ts, places=3)
            finally:
                notoj.NOTES_DIR = old_notes

    def test_second_pass_is_a_noop(self):
        with tempfile.TemporaryDirectory() as d:
            old_notes = notoj.NOTES_DIR
            notoj.NOTES_DIR = d
            try:
                p = os.path.join(d, "my-note.md")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(
                        "---\nid: abc\ntitle: my note\n"
                        "created: 2013-10-08T13:08:43Z\n"
                        "modified: 2000-01-01T00:00:00Z\n"
                        "version: 1\ntags: []\n---\n\nmy note\n"
                    )
                edit_ts = datetime.now().timestamp() - 86400
                os.utime(p, (edit_ts, edit_ts))
                notoj.normalize_external_note(p)
                first = open(p, encoding="utf-8").read()
                first_mtime = os.path.getmtime(p)
                notoj.normalize_external_note(p)
                self.assertEqual(open(p, encoding="utf-8").read(), first)
                self.assertAlmostEqual(os.path.getmtime(p), first_mtime, places=3)
            finally:
                notoj.NOTES_DIR = old_notes


# ---------------------------------------------------------------------------
# ensure_frontmatter preserves the file mtime
# ---------------------------------------------------------------------------

class TestEnsureFrontmatterMtime(unittest.TestCase):
    def test_adoption_preserves_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "plain.md")
            with open(p, "w", encoding="utf-8") as f:
                f.write("just some text\n")
            old_ts = datetime.now().timestamp() - 50000
            os.utime(p, (old_ts, old_ts))
            notoj.ensure_frontmatter(p)
            n = notoj.load_md(p)
            self.assertIsNotNone(n)
            self.assertAlmostEqual(os.path.getmtime(p), old_ts, places=3)
            # created/modified reflect the original mtime, not adoption time
            self.assertAlmostEqual(n["modificationDate"], old_ts, delta=1.0)


# ---------------------------------------------------------------------------
# schedule_inline_loop ("#loop <when>" typed in a note body)
# ---------------------------------------------------------------------------

class TestScheduleInlineLoop(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self._old_review = notoj.REVIEW_FILE
        notoj.REVIEW_FILE = os.path.join(self.dir, ".notoj_review.json")

    def tearDown(self):
        notoj.REVIEW_FILE = self._old_review
        self._tmp.cleanup()

    def _note(self, body, note_id="abc"):
        p = os.path.join(self.dir, "n.md")
        id_line = f"id: {note_id}\n" if note_id else ""
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"---\n{id_line}title: t\ntags: []\n---\n\n{body}")
        return p

    def _body(self, p):
        text = open(p, encoding="utf-8").read()
        return text[text.find("\n---\n", 4) + 5:]

    def test_relative_horizon_pinned_to_date(self):
        p = self._note("call the bank #loop 3d soon\n")
        expected = datetime.fromtimestamp(
            notoj.parse_when("3d")).strftime("%Y-%m-%d")
        self.assertTrue(notoj.schedule_inline_loop(p))
        self.assertIn(f"#loop {expected} soon", self._body(p))
        review = notoj.load_review()
        self.assertEqual(review["abc"]["src"], expected)
        self.assertEqual(review["abc"]["due"], notoj.parse_when(expected))

    def test_absolute_date_applied_once_so_snooze_survives(self):
        p = self._note("renew passport #loop 2030-01-15\n")
        self.assertFalse(notoj.schedule_inline_loop(p))  # no body rewrite
        review = notoj.load_review()
        self.assertEqual(review["abc"]["src"], "2030-01-15")
        # Snooze in-app (different due), then an ordinary re-save runs the
        # scheduler again: the snooze must NOT be clobbered (src unchanged).
        snoozed = notoj.parse_when("2030-01-15") + 7 * 86400
        review["abc"]["due"] = snoozed
        notoj.save_review(review)
        notoj.schedule_inline_loop(p)
        self.assertEqual(notoj.load_review()["abc"]["due"], snoozed)

    def test_real_snooze_and_schedule_survive_resave(self):
        # The z and S paths replace the entry, so they must carry "src" over
        # themselves; the test above only edits "due" in place.
        p = self._note("renew passport #loop 2030-01-15\n")
        notoj.schedule_inline_loop(p)
        for defer in (lambda r: notoj.snooze_loop(r, "abc"),
                      lambda r: notoj.schedule_loop(r, "abc", 2_000_000_000.0)):
            review = notoj.load_review()
            defer(review)
            notoj.save_review(review)
            due = review["abc"]["due"]
            notoj.schedule_inline_loop(p)   # an ordinary re-save
            self.assertEqual(notoj.load_review()["abc"]["due"], due)

    def test_hand_edited_date_reschedules(self):
        p = self._note("renew passport #loop 2030-01-15\n")
        notoj.schedule_inline_loop(p)
        p2 = self._note("renew passport #loop 2030-06-01\n")
        notoj.schedule_inline_loop(p2)
        review = notoj.load_review()
        self.assertEqual(review["abc"]["src"], "2030-06-01")
        self.assertEqual(review["abc"]["due"], notoj.parse_when("2030-06-01"))

    def test_trailing_punctuation_tolerated(self):
        p = self._note("ping Sam #loop 2w.\n")
        expected = datetime.fromtimestamp(
            notoj.parse_when("2w")).strftime("%Y-%m-%d")
        self.assertTrue(notoj.schedule_inline_loop(p))
        self.assertIn(f"#loop {expected}.", self._body(p))

    def test_unparseable_token_ignored(self):
        p = self._note("#loop cleanup ideas\n")
        self.assertFalse(notoj.schedule_inline_loop(p))
        self.assertEqual(notoj.load_review(), {})
        self.assertIn("#loop cleanup ideas", self._body(p))

    def test_bare_loop_tag_ignored(self):
        p = self._note("just an open loop #loop\n")
        self.assertFalse(notoj.schedule_inline_loop(p))
        self.assertEqual(notoj.load_review(), {})

    def test_fenced_code_ignored(self):
        p = self._note("```\n#loop 3d\n```\n")
        self.assertFalse(notoj.schedule_inline_loop(p))
        self.assertEqual(notoj.load_review(), {})

    def test_other_tag_prefix_not_matched(self):
        p = self._note("#loops 3d is not a horizon\n")
        self.assertFalse(notoj.schedule_inline_loop(p))
        self.assertEqual(notoj.load_review(), {})

    def test_first_valid_horizon_wins(self):
        p = self._note("#loop 3d\nlater also #loop 9d\n")
        notoj.schedule_inline_loop(p)
        expected = datetime.fromtimestamp(
            notoj.parse_when("3d")).strftime("%Y-%m-%d")
        self.assertEqual(notoj.load_review()["abc"]["src"], expected)
        self.assertIn("#loop 9d", self._body(p))  # second left as text

    def test_note_without_id_ignored(self):
        p = self._note("#loop 3d\n", note_id=None)
        self.assertFalse(notoj.schedule_inline_loop(p))
        self.assertEqual(notoj.load_review(), {})

    def test_remove_tag_strips_pinned_date(self):
        p = self._note("call the bank #loop 2026-06-12 soon\n")
        self.assertTrue(notoj.remove_tag(p, "loop"))
        body = self._body(p)
        self.assertNotIn("#loop", body)
        self.assertNotIn("2026-06-12", body)
        self.assertIn("call the bank", body)
        self.assertIn("soon", body)


# ---------------------------------------------------------------------------
# nav_delta / clamp_list (shared list navigation)
# ---------------------------------------------------------------------------

class TestNavDelta(unittest.TestCase):
    def test_single_row(self):
        for k in (ord("j"), curses_stub.KEY_DOWN):
            self.assertEqual(notoj.nav_delta(k, 20), 1)
        for k in (ord("k"), curses_stub.KEY_UP):
            self.assertEqual(notoj.nav_delta(k, 20), -1)

    def test_half_page(self):
        self.assertEqual(notoj.nav_delta(4, 20), 10)    # Ctrl-d
        self.assertEqual(notoj.nav_delta(21, 20), -10)  # Ctrl-u

    def test_full_page_minus_overlap(self):
        self.assertEqual(notoj.nav_delta(6, 20), 19)    # Ctrl-f
        self.assertEqual(notoj.nav_delta(2, 20), -19)   # Ctrl-b

    def test_bottom(self):
        self.assertEqual(notoj.nav_delta(ord("G"), 20), notoj.NAV_BOTTOM)

    def test_non_motion_key(self):
        self.assertIsNone(notoj.nav_delta(ord("x"), 20))

    def test_tiny_page_floors_at_one(self):
        self.assertEqual(notoj.nav_delta(4, 1), 1)
        self.assertEqual(notoj.nav_delta(6, 1), 1)
        self.assertEqual(notoj.nav_delta(21, 0), -1)

    def test_nav_keys_match_decoder(self):
        for k in notoj.NAV_KEYS:
            self.assertIsNotNone(notoj.nav_delta(k, 20), k)


class TestScreenTarget(unittest.TestCase):
    def test_decoder_returns_screen_sentinel(self):
        for k in "hml":
            self.assertEqual(notoj.nav_delta(ord(k), 20), notoj.NAV_SCREEN)

    def test_full_page(self):
        # 100 items, 10 rows showing, scrolled to items 30..39
        self.assertEqual(notoj.screen_target(ord("h"), 30, 10, 100), 30)
        self.assertEqual(notoj.screen_target(ord("m"), 30, 10, 100), 34)
        self.assertEqual(notoj.screen_target(ord("l"), 30, 10, 100), 39)

    def test_short_page_measures_from_last_item(self):
        # only 3 items on a 10-row page: l lands on the last, not on blank space
        self.assertEqual(notoj.screen_target(ord("l"), 0, 10, 3), 2)
        self.assertEqual(notoj.screen_target(ord("m"), 0, 10, 3), 1)

    def test_empty_list(self):
        self.assertEqual(notoj.screen_target(ord("l"), 0, 10, 0), 0)


class TestClampList(unittest.TestCase):
    def test_clamps_cursor_to_bounds(self):
        st = {"cur": 99, "off": 0}
        notoj.clamp_list(st, 10, 5)
        self.assertEqual(st["cur"], 9)
        st = {"cur": -3, "off": 0}
        notoj.clamp_list(st, 10, 5)
        self.assertEqual(st["cur"], 0)

    def test_scrolls_down_to_keep_cursor_visible(self):
        st = {"cur": 9, "off": 0}
        notoj.clamp_list(st, 10, 5)
        self.assertEqual(st["off"], 5)

    def test_scrolls_up_to_keep_cursor_visible(self):
        st = {"cur": 2, "off": 6}
        notoj.clamp_list(st, 10, 5)
        self.assertEqual(st["off"], 2)

    def test_empty_list(self):
        st = {"cur": 4, "off": 3}
        notoj.clamp_list(st, 0, 5)
        self.assertEqual(st["cur"], 0)
        self.assertEqual(st["off"], 0)


# ---------------------------------------------------------------------------
# fit_hints (footer bar)
# ---------------------------------------------------------------------------

class TestFitHints(unittest.TestCase):
    SEGS = [(3, "s/r sort"), (2, "/ search"), (2, "⮐/e open"), (1, "q quit")]

    def test_fits_all_when_wide(self):
        self.assertEqual(notoj.fit_hints(self.SEGS, 200),
                         "s/r sort  / search  ⮐/e open  q quit")

    def test_drops_worst_priority_first(self):
        out = notoj.fit_hints(self.SEGS, 30)
        self.assertNotIn("sort", out)
        self.assertIn("q quit", out)

    def test_ties_drop_rightmost_first(self):
        out = notoj.fit_hints(self.SEGS, 25)
        # both priority-2 segments can't fit; ⮐/e open (rightmost) goes first
        self.assertIn("/ search", out)
        self.assertNotIn("open", out)

    def test_always_keeps_last_segment(self):
        self.assertEqual(notoj.fit_hints(self.SEGS, 3), "q quit")

    def test_skips_empty_texts(self):
        self.assertEqual(notoj.fit_hints([(1, "a b"), (2, ""), (1, "c d")], 80),
                         "a b  c d")


# ---------------------------------------------------------------------------
# tag_counts / filter_by_tags / tagf helpers (t and T views)
# ---------------------------------------------------------------------------

class TestTagStats(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(notoj.tag_stats([]), {})

    def test_no_tags(self):
        self.assertEqual(notoj.tag_stats([make_note("a"), make_note("b")]), {})

    def test_counts_and_latest_modified(self):
        notes = [
            make_note("a", tags=["work", "idea"], modified=100),
            make_note("b", tags=["work"], modified=300),
            make_note("c", tags=["idea", "work"], modified=200),
        ]
        self.assertEqual(notoj.tag_stats(notes),
                         {"work": (3, 300), "idea": (2, 200)})

    def test_missing_tags_field(self):
        n = make_note("a")
        n["tags"] = None
        self.assertEqual(notoj.tag_stats([n]), {})


class TestSortTagStats(unittest.TestCase):
    STATS = {"old-heavy": (10, 100), "fresh": (2, 900), "mid": (2, 500)}

    def test_recent_default_newest_first(self):
        items = notoj.sort_tag_stats(self.STATS, "recent")
        self.assertEqual([t for t, _, _ in items], ["fresh", "mid", "old-heavy"])

    def test_count_most_used_first(self):
        items = notoj.sort_tag_stats(self.STATS, "count")
        self.assertEqual([t for t, _, _ in items], ["old-heavy", "fresh", "mid"])

    def test_name_alphabetical(self):
        items = notoj.sort_tag_stats(self.STATS, "name")
        self.assertEqual([t for t, _, _ in items], ["fresh", "mid", "old-heavy"])

    def test_recent_ties_break_on_count_then_name(self):
        stats = {"b": (1, 500), "a": (1, 500), "big": (9, 500)}
        items = notoj.sort_tag_stats(stats, "recent")
        self.assertEqual([t for t, _, _ in items], ["big", "a", "b"])


class TestFilterByTags(unittest.TestCase):
    def setUp(self):
        self.a = make_note("a", tags=["work", "idea"])
        self.b = make_note("b", tags=["work"])
        self.c = make_note("c", tags=[])
        self.notes = [self.a, self.b, self.c]

    def test_single_tag(self):
        self.assertEqual(notoj.filter_by_tags(self.notes, ["work"]), [self.a, self.b])

    def test_all_tags_anded(self):
        self.assertEqual(notoj.filter_by_tags(self.notes, ["work", "idea"]), [self.a])

    def test_empty_active_matches_all(self):
        self.assertEqual(notoj.filter_by_tags(self.notes, []), self.notes)

    def test_no_match(self):
        self.assertEqual(notoj.filter_by_tags(self.notes, ["nope"]), [])

    def test_preserves_input_order(self):
        self.assertEqual(notoj.filter_by_tags([self.b, self.a], ["work"]), [self.b, self.a])


class TestTagfHelpers(unittest.TestCase):
    def test_active_all(self):
        tf = {"tags": ["a", "b", "c"], "idx": -1}
        self.assertEqual(notoj.tagf_active(tf), ["a", "b", "c"])

    def test_active_single(self):
        tf = {"tags": ["a", "b", "c"], "idx": 1}
        self.assertEqual(notoj.tagf_active(tf), ["b"])

    def test_label_all(self):
        tf = {"tags": ["a", "b"], "idx": -1}
        self.assertEqual(notoj.tagf_label(tf), "#a #b")

    def test_label_single_parenthesizes_inactive(self):
        tf = {"tags": ["a", "b", "c"], "idx": 1}
        self.assertEqual(notoj.tagf_label(tf), "(#a) #b (#c)")

    def test_cycle_wraps_to_all(self):
        # Mirrors the Tab handler: -1 -> 0 -> ... -> len-1 -> -1
        tf = {"tags": ["a", "b"], "idx": -1}
        seen = []
        for _ in range(4):
            tf["idx"] = tf["idx"] + 1 if tf["idx"] + 1 < len(tf["tags"]) else -1
            seen.append(tf["idx"])
        self.assertEqual(seen, [0, 1, -1, 0])


# ---------------------------------------------------------------------------
# KEYMAP / build_help / help_rows (? overlay and --help)
# ---------------------------------------------------------------------------

class TestKeymap(unittest.TestCase):
    def test_structure(self):
        for section, entries in notoj.KEYMAP:
            self.assertTrue(section)
            self.assertTrue(entries)
            for _action, key, desc in entries:
                self.assertTrue(key, (section, desc))
                self.assertTrue(desc, (section, key))

    def test_build_help_covers_every_key_and_section(self):
        # Wrapping splits descriptions across lines, but never reorders
        # words — compare whitespace-normalized.
        flat = " ".join(notoj.build_help(width=80).split())
        for section, entries in notoj.KEYMAP:
            self.assertIn(" ".join(section.split()), flat)
            for _action, key, desc in entries:
                self.assertIn(key, flat)
                self.assertIn(" ".join(desc.split()), flat)

    def test_build_help_is_the_help_constant(self):
        self.assertEqual(notoj.HELP, notoj.build_help())

    def test_wraps_to_width(self):
        for width in (60, 80, 120):
            for line in notoj.build_help(width=width).splitlines():
                self.assertLessEqual(len(line), width, (width, line))

    def test_continuation_lines_indent_under_description(self):
        # The long ESC description must wrap onto unkeyed lines aligned to
        # the description column (4 + HELP_KEY_W spaces).
        text = notoj.build_help(width=80)
        lines = text.splitlines()
        b_i = next(i for i, l in enumerate(lines)
                   if l.startswith("    b           backlinks:"))
        indent = " " * (4 + notoj.HELP_KEY_W)
        nxt = lines[b_i + 1]
        self.assertTrue(nxt.startswith(indent) and nxt[len(indent)] != " ",
                        f"expected wrapped continuation, got: {nxt!r}")

    def test_help_rows_flatten_and_wrap(self):
        rows = notoj.help_rows(80)
        kinds = [r[0] for r in rows]
        # KEYMAP sections plus the config-pointer trailer (section-styled,
        # may wrap to several rows on narrow widths).
        self.assertGreaterEqual(kinds.count("section"), len(notoj.KEYMAP) + 1)
        self.assertEqual(kinds.count("blank"), len(notoj.KEYMAP))
        # the trailer names the config file
        self.assertIn(notoj.CONFIG_FILE,
                      " ".join(r[2] for r in rows if r[0] == "section"))
        # continuation rows exist and carry an empty key
        self.assertTrue(any(r[0] == "entry" and r[1] == "" for r in rows))
        # every entry row's text is non-empty
        self.assertTrue(all(r[2] for r in rows if r[0] == "entry"))
        # narrower width -> more wrapped rows
        self.assertGreater(len(notoj.help_rows(50)), len(rows))

    @staticmethod
    def _words(rows):
        return " ".join(r[2] for r in rows if r[0] == "entry").split()

    def test_resizing_rebreaks_lines_but_never_rewords(self):
        # `--help` and the in-app `?` are two renderings of one KEYMAP, so a
        # narrower terminal may move the line breaks but must not change the
        # words. textwrap's break_on_hyphens used to violate this: "most-used"
        # split into "most-" / "used" below a certain width and not above it.
        #
        # From 45 columns up. Below that the description column is pinned at
        # its 20-column floor, and a word longer than the column (the longest
        # here is "(tab_in_search_in_tag_view)", 27) has to break somewhere.
        ref = self._words(notoj.help_rows(80))
        for w in range(45, 200, 7):
            self.assertEqual(self._words(notoj.help_rows(w)), ref, w)

    def test_build_help_rewords_no_more_than_the_overlay(self):
        ref = " ".join(notoj.build_help(80).split())
        for w in range(60, 200, 11):
            self.assertEqual(" ".join(notoj.build_help(w).split()), ref, w)

    def test_wrap_help_keeps_a_compound_word_whole(self):
        self.assertEqual(notoj.wrap_help("pick the most-used tag first", 20),
                         ["pick the most-used", "tag first"])

    def test_wrap_help_still_breaks_a_word_wider_than_the_column(self):
        # Nowhere to put it otherwise; breaking beats overflowing the pane.
        self.assertEqual(notoj.wrap_help("a supercalifragilistic word", 10),
                         ["a supercal", "ifragilist", "ic word"])


# ---------------------------------------------------------------------------
# Note links / backlinks (b view)
# ---------------------------------------------------------------------------

class TestResolveLinkTarget(unittest.TestCase):
    def test_appends_md(self):
        self.assertEqual(notoj.resolve_link_target("My note"), "My note.md")

    def test_keeps_existing_md(self):
        self.assertEqual(notoj.resolve_link_target("My note.md"), "My note.md")
        self.assertEqual(notoj.resolve_link_target("UPPER.MD"), "UPPER.MD")

    def test_strips_angle_brackets_and_whitespace(self):
        self.assertEqual(notoj.resolve_link_target(" <My note> "), "My note.md")

    def test_rejects_urls_and_empty(self):
        self.assertIsNone(notoj.resolve_link_target("https://example.com/x"))
        self.assertIsNone(notoj.resolve_link_target("ftp://host/file"))
        self.assertIsNone(notoj.resolve_link_target("  "))
        self.assertIsNone(notoj.resolve_link_target("<>"))


class TestExtractLinks(unittest.TestCase):
    def test_wikilink(self):
        self.assertEqual(notoj.extract_links("see [[Other note]] for more"),
                         ["Other note.md"])

    def test_markdown_link(self):
        self.assertEqual(notoj.extract_links("see [that](Other note.md) too"),
                         ["Other note.md"])

    def test_image_and_url_links_ignored(self):
        self.assertEqual(notoj.extract_links("[site](https://example.com)"), [])

    def test_dedup_in_order(self):
        text = "[[B]] then [[A]] then [x](B.md)"
        self.assertEqual(notoj.extract_links(text), ["B.md", "A.md"])

    def test_fenced_code_skipped(self):
        text = "[[Real]]\n```\n[[fake]]\n```\n[[Also real]]"
        self.assertEqual(notoj.extract_links(text), ["Real.md", "Also real.md"])

    def test_multiple_on_one_line(self):
        self.assertEqual(notoj.extract_links("[[A]] and [b](B)"), ["A.md", "B.md"])


class TestLinkingLines(unittest.TestCase):
    def test_finds_matching_lines_case_insensitive(self):
        text = "intro\nsee [[my note]] here\nnothing\n[x](My Note.md) again\n"
        self.assertEqual(notoj.linking_lines(text, "My note.md"),
                         ["see [[my note]] here", "[x](My Note.md) again"])

    def test_other_links_do_not_match(self):
        self.assertEqual(notoj.linking_lines("see [[Other]]", "My note.md"), [])


class TestFindBacklinks(unittest.TestCase):
    def test_backlinks_by_filename_newest_first(self):
        target = make_note("My note", path="/n/My note.md")
        a = make_note("A", content="see [[My note]]", path="/n/A.md", modified=100)
        b = make_note("B", content="[x](My note.md)", path="/n/B.md", modified=300)
        c = make_note("C", content="no links", path="/n/C.md", modified=200)
        out = notoj.find_backlinks([target, a, b, c], target)
        self.assertEqual([n["path"] for n in out], ["/n/B.md", "/n/A.md"])

    def test_self_link_excluded(self):
        target = make_note("My note", content="[[My note]]", path="/n/My note.md")
        self.assertEqual(notoj.find_backlinks([target], target), [])

    def test_only_bodies_naming_the_target_are_parsed(self):
        target = make_note("My note", path="/n/My note.md")
        a = make_note("A", content="see [[MY NOTE]]", path="/n/A.md")
        b = make_note("B", content="[[Other]]", path="/n/B.md")
        parsed, real = [], notoj.extract_links
        with unittest.mock.patch.object(
                notoj, "extract_links",
                lambda text: (parsed.append(text), real(text))[1]):
            out = notoj.find_backlinks([target, a, b], target)
        self.assertEqual([n["path"] for n in out], ["/n/A.md"])
        self.assertEqual(parsed, ["see [[MY NOTE]]"])

    def test_a_name_ending_in_sigma_still_matches(self):
        # lower() turns a word-final capital sigma into ς and any other into
        # σ, and "]]" ends the word where ".md" doesn't.
        target = make_note("ΟΔΟΣ", path="/n/ΟΔΟΣ.md")
        a = make_note("A", content="[[ΟΔΟΣ]]", path="/n/A.md")
        self.assertEqual([n["path"] for n in
                          notoj.find_backlinks([target, a], target)], ["/n/A.md"])


class VimSearchPatternTests(unittest.TestCase):
    def test_empty_query_is_none(self):
        self.assertIsNone(notoj.vim_search_pattern(""))
        self.assertIsNone(notoj.vim_search_pattern("   "))
        self.assertIsNone(notoj.vim_search_pattern(None))

    def test_tokens_are_ored_case_insensitive_literal(self):
        self.assertEqual(notoj.vim_search_pattern("cat food"), r"\c\Vcat\|food")
        self.assertEqual(notoj.vim_search_pattern("foo"), r"\c\Vfoo")

    def test_quoted_phrase_spans_whitespace_across_lines(self):
        # \_s (not \s) so the gap can straddle a line break, like the search.
        self.assertEqual(notoj.vim_search_pattern('"cat food"'), r"\c\Vcat\_s\+food")
        self.assertEqual(
            notoj.vim_search_pattern('"a  b   c"'), r"\c\Va\_s\+b\_s\+c"
        )

    def test_near_miss_words_are_ored_in(self):
        # Without this the pattern matches nothing in the file at all.
        self.assertEqual(notoj.vim_search_pattern("syncthign", ["syncthing"]),
                         r"\c\Vsyncthign\|syncthing")

    def test_a_quoted_phrase_yields_no_corrections(self):
        # Quoting asks for exactly that text; a guess would betray it, so the
        # phrase never produces an `extra` to OR in.
        note = make_note(title="cats and food", content="x")
        self.assertEqual(notoj.fuzzy_words(note, notoj.parse_query('"cat food"')), {})

    def test_a_phrase_and_a_plain_term_are_ored_for_navigation(self):
        # The result list ANDs them; inside the file, n/N should step through
        # every hit of either.
        self.assertEqual(notoj.vim_search_pattern('"cat food" vet'),
                         r"\c\Vcat\_s\+food\|vet")

    def test_backslash_is_escaped_for_very_nomagic(self):
        self.assertEqual(notoj.vim_search_pattern(r"back\slash"), r"\c\Vback\\slash")

    def test_position_args_set_pattern_then_jump(self):
        # The pattern goes in via `let @/` (never a failing /pat that would
        # leave a stale register), and the cursor jumps via the quiet search().
        args = notoj._vim_position_args(src=True, end=False, search=r"\c\Vfoo",
                                        pos="title")
        self.assertEqual(args[:4], ["-c", r"let @/ = '\c\Vfoo'", "-c", "set hlsearch"])
        self.assertIn("search(@/, 'cw')", args[-1])
        self.assertIn("NotojOpenAtTitle", args[-1])  # fallback when no hit

    def test_position_args_at_end_only_highlight(self):
        args = notoj._vim_position_args(src=True, end=True, search=r"\c\Vfoo")
        self.assertEqual(
            args, ["-c", r"let @/ = '\c\Vfoo'", "-c", "set hlsearch", "-c", "normal G"]
        )
        self.assertFalse(any("search(@/" in a for a in args))

    def test_position_args_title(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="title"),
            ["-c", "call NotojOpenAtTitle()"],
        )

    def test_position_args_cursor_is_enters_default(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="cursor"),
            ["-c", "call NotojOpenAtLastPos()"],
        )

    def test_position_args_first_leaves_vim_where_it_opens(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="first"),
            [],
        )

    def test_position_args_end_goes_to_the_last_line(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="end"),
            ["-c", "normal G"],
        )

    def test_position_args_last_edit_uses_the_remembered_mark(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="last_edit", mark=(12, 4)),
            ["-c", "call NotojOpenAtLine(12, 4)"],
        )

    def test_last_edit_with_nothing_remembered_falls_back_to_title(self):
        self.assertEqual(
            notoj._vim_position_args(src=True, end=False, search=None,
                                     pos="last_edit", mark=None),
            ["-c", "call NotojOpenAtTitle()"],
        )

    def test_position_args_without_helper_uses_builtins(self):
        # No vimscript sourced: the helper functions don't exist, so `cursor`
        # restores the mark directly and `title` has nothing to fall back to.
        self.assertEqual(
            notoj._vim_position_args(src=False, end=False, search=None,
                                     pos="cursor"),
            ["-c", 'silent! normal! g`"'],
        )
        self.assertEqual(
            notoj._vim_position_args(src=False, end=False, search=None,
                                     pos="last_edit", mark=(7, 3)),
            ["-c", "silent! keepjumps call cursor(7, 3)"],
        )
        self.assertEqual(
            notoj._vim_position_args(src=False, end=False, search=None,
                                     pos="title"),
            [],
        )

    def test_a_search_hit_outranks_the_configured_position(self):
        for pos in ("first", "title", "last_edit", "cursor"):
            args = notoj._vim_position_args(src=True, end=False,
                                            search=r"\c\Vfoo", pos=pos,
                                            mark=(9, 1))
            self.assertIn("search(@/, 'cw')", args[-1], pos)

    def test_end_outranks_a_search_hit(self):
        # `e` after a search still goes to the bottom — that is what the key
        # is for; the pattern is still wired in for n/N.
        args = notoj._vim_position_args(src=True, end=False,
                                        search=r"\c\Vfoo", pos="end")
        self.assertEqual(args[-2:], ["-c", "normal G"])

    def test_no_verbatim_hit_falls_back_to_the_configured_position(self):
        args = notoj._vim_position_args(src=True, end=False,
                                        search=r"\c\Vfoo", pos="cursor")
        self.assertIn("call NotojOpenAtLastPos()", args[-1])
        args = notoj._vim_position_args(src=True, end=False,
                                        search=r"\c\Vfoo", pos="last_edit",
                                        mark=(9, 1))
        self.assertIn("call NotojOpenAtLine(9, 1)", args[-1])
        args = notoj._vim_position_args(src=True, end=False,
                                        search=r"\c\Vfoo", pos="first")
        self.assertTrue(args[-1].endswith("== 0 | endif"), args[-1])

    def test_open_position_defaults_and_validation(self):
        saved = notoj._config_cache
        try:
            notoj._config_cache = {}
            self.assertEqual(notoj.open_position(), "cursor")
            self.assertEqual(notoj.open_position(end=True), "end")
            notoj._config_cache = {"open_position": "Title",
                                   "open_end_position": "last_edit"}
            self.assertEqual(notoj.open_position(), "title")
            self.assertEqual(notoj.open_position(end=True), "last_edit")
            # An unrecognized value falls back to that key's default.
            notoj._config_cache = {"open_position": "middle",
                                   "open_end_position": "middle"}
            self.assertEqual(notoj.open_position(), "cursor")
            self.assertEqual(notoj.open_position(end=True), "end")
        finally:
            notoj._config_cache = saved

    def test_position_args_quotes_escaped_for_let(self):
        args = notoj._vim_position_args(src=False, end=True, search=r"\c\Vit's")
        self.assertIn(r"let @/ = '\c\Vit''s'", args)


class LastChangeMarkTests(unittest.TestCase):
    """The last-change position notoj files away for open_position=last_edit:
    the (line, col) a spawned Vim reports for its `.` mark."""

    @contextlib.contextmanager
    def _state(self):
        d = tempfile.mkdtemp()
        saved, saved_dir = os.environ.get("XDG_STATE_HOME"), notoj.NOTES_DIR
        try:
            os.environ["XDG_STATE_HOME"] = d
            notoj.NOTES_DIR = os.path.join(d, "notes")
            yield d
        finally:
            notoj.NOTES_DIR = saved_dir
            if saved is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = saved
            shutil.rmtree(d, ignore_errors=True)

    def _mark_file(self, d, text):
        p = os.path.join(d, "mark")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_reads_what_vim_wrote(self):
        with self._state() as d:
            self.assertEqual(
                notoj.read_edit_mark_file(self._mark_file(d, "12 4\n")), (12, 4))
            # Vim reports column 0 for an empty line; a cursor() call wants 1.
            self.assertEqual(
                notoj.read_edit_mark_file(self._mark_file(d, "12 0\n")), (12, 1))

    def test_nothing_to_read_is_not_an_error(self):
        with self._state() as d:
            # Quit with no change made: the file is created but never written.
            self.assertIsNone(notoj.read_edit_mark_file(self._mark_file(d, "")))
            self.assertIsNone(notoj.read_edit_mark_file(self._mark_file(d, "0 0")))
            self.assertIsNone(notoj.read_edit_mark_file(self._mark_file(d, "junk")))
            self.assertIsNone(notoj.read_edit_mark_file(os.path.join(d, "gone")))

    def test_record_then_read_back(self):
        with self._state():
            self.assertIsNone(notoj.last_edit_mark("/n/a.md"))
            notoj.record_edit_mark("/n/a.md", (3, 5))
            self.assertEqual(notoj.last_edit_mark("/n/a.md"), (3, 5))
            # A later edit replaces the earlier position outright.
            notoj.record_edit_mark("/n/a.md", (9, 1))
            self.assertEqual(notoj.last_edit_mark("/n/a.md"), (9, 1))
            # Nothing to record leaves the standing mark alone.
            notoj.record_edit_mark("/n/a.md", None)
            self.assertEqual(notoj.last_edit_mark("/n/a.md"), (9, 1))

    def test_a_rename_carries_the_mark_with_it(self):
        with self._state():
            notoj.record_edit_mark("/n/old.md", (4, 2))
            notoj.move_edit_mark("/n/old.md", "/n/new.md")
            self.assertEqual(notoj.last_edit_mark("/n/new.md"), (4, 2))
            self.assertIsNone(notoj.last_edit_mark("/n/old.md"))

    def test_a_bare_line_from_an_older_marks_file_still_reads(self):
        with self._state():
            notoj.record_edit_mark("/n/a.md", (1, 1))
            marks = notoj._read_edit_marks()
            marks["/n/a.md"] = 6            # the shape an older notoj wrote
            with open(notoj.edit_marks_path(), "w", encoding="utf-8") as f:
                json.dump(marks, f)
            self.assertEqual(notoj.last_edit_mark("/n/a.md"), (6, 1))

    def test_a_corrupt_map_is_ignored_not_fatal(self):
        with self._state():
            p = notoj.edit_marks_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write("{not json")
            self.assertIsNone(notoj.last_edit_mark("/n/a.md"))
            notoj.record_edit_mark("/n/a.md", (1, 1))   # overwrites it
            self.assertEqual(notoj.last_edit_mark("/n/a.md"), (1, 1))

    def test_the_map_is_capped(self):
        with self._state():
            saved = notoj.EDIT_MARKS_CAP
            notoj.EDIT_MARKS_CAP = 3
            try:
                for i in range(5):
                    notoj.record_edit_mark("/n/%d.md" % i, (i + 1, 1))
                self.assertIsNone(notoj.last_edit_mark("/n/0.md"))
                self.assertIsNone(notoj.last_edit_mark("/n/1.md"))
                self.assertEqual(notoj.last_edit_mark("/n/4.md"), (5, 1))
            finally:
                notoj.EDIT_MARKS_CAP = saved


class EditInEditorMarkPlumbingTests(unittest.TestCase):
    """edit_in_editor hands the editor a $NOTOJ_EDIT_MARK file and files what
    it finds there — but only when the note actually reached the disk."""

    def _run(self, write, mark_text):
        """Run edit_in_editor against a stub editor named `vim` (so it counts
        as vim-family) that records the mark path it was handed, optionally
        writes a mark, and optionally changes the note."""
        d = tempfile.mkdtemp()
        saved_env = os.environ.get("XDG_STATE_HOME")
        saved_dir = notoj.NOTES_DIR
        saved_vim = os.environ.get("NOTOJ_VIM")
        saved_suspend = notoj.suspend_curses
        try:
            os.environ["XDG_STATE_HOME"] = d
            notoj.NOTES_DIR = os.path.join(d, "notes")
            os.makedirs(notoj.NOTES_DIR)
            note = os.path.join(notoj.NOTES_DIR, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write("a\nb\n")
            # The note is the LAST argument; everything before it is notoj's
            # -c positioning args, which this stub ignores the way a non-Vim
            # editor would.
            script = ['#!/bin/sh',
                      'for a in "$@"; do :; done',
                      'printf "%s" "$NOTOJ_EDIT_MARK" > "$a.markpath"']
            if mark_text:
                script.append('printf %s > "$NOTOJ_EDIT_MARK"'
                              % shlex.quote(mark_text))
            if write:
                script.append('echo edited >> "$a"')
            stub = os.path.join(d, "vim")
            with open(stub, "w", encoding="utf-8") as f:
                f.write("\n".join(script) + "\n")
            os.chmod(stub, 0o755)
            os.environ["NOTOJ_VIM"] = stub
            notoj.suspend_curses = lambda: None
            os.utime(note, (0, 0))   # so a write is visible as an mtime change
            written = notoj.edit_in_editor({"path": note, "tags": []},
                                           False, None)
            with open(note + ".markpath", encoding="utf-8") as f:
                mark_path = f.read()
            return written, mark_path, notoj.last_edit_mark(note)
        finally:
            notoj.suspend_curses = saved_suspend
            notoj.NOTES_DIR = saved_dir
            os.environ.pop("NOTOJ_VIM", None)
            if saved_vim is not None:
                os.environ["NOTOJ_VIM"] = saved_vim
            if saved_env is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = saved_env
            shutil.rmtree(d, ignore_errors=True)

    def test_a_saved_edit_files_the_mark(self):
        written, mark_path, mark = self._run(write=True, mark_text="4 2")
        self.assertTrue(written)
        self.assertTrue(mark_path)                  # the editor was given one
        self.assertEqual(mark, (4, 2))

    def test_a_quit_without_writing_files_nothing(self):
        written, _mark_path, mark = self._run(write=False, mark_text="4 2")
        self.assertFalse(written)
        self.assertIsNone(mark)

    def test_the_env_var_does_not_outlive_the_launch(self):
        self._run(write=True, mark_text="4 2")
        self.assertNotIn("NOTOJ_EDIT_MARK", os.environ)


class VimHelperFileTests(unittest.TestCase):
    """The sourced helper .vim lives in $TMPDIR, which macOS purges after three
    days untouched; a long-running notoj must rewrite it rather than keep
    pointing Vim at a deleted file."""

    def setUp(self):
        self._saved = notoj._vim_helper_path
        notoj._vim_helper_path = None

    def tearDown(self):
        p = notoj._vim_helper_path
        if p and os.path.exists(p):
            os.remove(p)
        notoj._vim_helper_path = self._saved

    def test_reuses_the_file_while_it_exists(self):
        notoj.vim_source_args()
        first = notoj._vim_helper_path
        notoj.vim_source_args()
        self.assertEqual(first, notoj._vim_helper_path)

    def test_rewrites_the_file_once_it_is_purged(self):
        notoj.vim_source_args()
        os.remove(notoj._vim_helper_path)
        args = notoj.vim_source_args()
        self.assertTrue(os.path.exists(notoj._vim_helper_path))
        with open(notoj._vim_helper_path, encoding="utf-8") as f:
            self.assertIn("NotojOpenAtLastPos", f.read())
        self.assertIn(notoj._vim_helper_path.replace(" ", "\\ "), args[-1])


@unittest.skipUnless(
    shutil.which("vim"), "vim not installed"
)
class VimEditMarkCaptureTests(unittest.TestCase):
    """Drive a real Vim through an edit and read back the mark it leaves.

    The case that decides the semantics: change the LAST line of a note, then a
    line in the middle. The middle line is the change made most recently — what
    `g;` and `gi` go to — even though the other one is further down the file.
    """

    def _edit(self, keys, body="l1\nl2\nl3\nl4\nl5\nl6\n"):
        d = tempfile.mkdtemp()
        try:
            note = os.path.join(d, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write(body)
            mark = os.path.join(d, "mark")
            open(mark, "w").close()
            helper = os.path.join(d, "notoj.vim")
            with open(helper, "w", encoding="utf-8") as f:
                f.write(notoj.NOTOJ_VIM_SCRIPT)
            env = dict(os.environ, NOTOJ_EDIT_MARK=mark)
            subprocess.run(["vim", "-N", "-u", "NONE", "-i", "NONE",
                            "-c", "source " + helper] + keys + [note],
                           env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return notoj.read_edit_mark_file(mark)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_the_last_change_wins_over_the_lowest_one(self):
        mark = self._edit(["-c", "call cursor(6, 1)", "-c", "normal Axx",
                           "-c", "call cursor(3, 1)", "-c", "normal Ayy",
                           "-c", "wq"])
        self.assertEqual(mark[0], 3)

    def test_editing_downward_reports_the_lower_line(self):
        mark = self._edit(["-c", "call cursor(3, 1)", "-c", "normal Ayy",
                           "-c", "call cursor(6, 1)", "-c", "normal Axx",
                           "-c", "wq"])
        self.assertEqual(mark[0], 6)

    def test_a_deletion_counts_as_a_change(self):
        mark = self._edit(["-c", "call cursor(2, 1)", "-c", "normal dd",
                           "-c", "wq"])
        self.assertEqual(mark[0], 2)

    def test_reading_without_changing_leaves_no_mark(self):
        # Moving around and quitting is not an edit, so nothing is reported and
        # the note keeps whatever position it already had.
        self.assertIsNone(self._edit(["-c", "call cursor(5, 1)", "-c", "qa!"]))


@unittest.skipUnless(
    shutil.which("vim"), "vim not installed"
)
class VimOpenPositionIntegrationTests(unittest.TestCase):
    """Drive a real Vim twice over one viminfo file: `cursor` must land back
    where the previous session left off (falling back to the title line for a
    note it has no record of), and every other position must land on its own
    line."""

    BODY = "---\nid: x\ntitle: t\n---\nThe title line\nb\nc\nd\ne\nf\n"

    def _open(self, note, viminfo, args, leave_on=None):
        out = note + ".pos"
        # Record where the open landed BEFORE moving away, so the recorded
        # line is the one notoj's args chose, not the one we then left behind.
        cmds = list(args) + ["-c", 'call writefile([line(".")], "%s")' % out]
        if leave_on:
            cmds += ["-c", "call cursor(%d, 1)" % leave_on]
        cmds += ["-c", "qa!"]
        subprocess.run(["vim", "-N", "-u", "NONE", "-i", viminfo] + cmds + [note],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        with open(out, encoding="utf-8") as f:
            return int(f.read().strip())

    def _helper(self, d):
        path = os.path.join(d, "notoj.vim")
        with open(path, "w", encoding="utf-8") as f:
            f.write(notoj.NOTOJ_VIM_SCRIPT)
        return ["-c", "source " + path]

    def test_cursor_returns_to_the_last_cursor_position(self):
        d = tempfile.mkdtemp()
        try:
            note = os.path.join(d, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write(self.BODY)
            viminfo = os.path.join(d, "viminfo")
            src = self._helper(d)
            args = src + notoj._vim_position_args(src=src, end=False,
                                                  search=None, pos="cursor")
            # First visit: nothing remembered yet -> the title line (5), and we
            # leave the cursor down on line 8.
            self.assertEqual(self._open(note, viminfo, args, leave_on=8), 5)
            # Second visit: back to line 8.
            self.assertEqual(self._open(note, viminfo, args), 8)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_every_other_position_lands_on_its_own_line(self):
        d = tempfile.mkdtemp()
        try:
            note = os.path.join(d, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write(self.BODY)          # 10 lines, title on 5
            viminfo = os.path.join(d, "viminfo")
            src = self._helper(d)
            for pos, kwargs, want in (("first", {}, 1),
                                      ("title", {}, 5),
                                      ("end", {}, 10),
                                      ("last_edit", {"mark": (7, 1)}, 7),
                                      # a remembered line past the end (the
                                      # note was cut shorter since) -> title
                                      ("last_edit", {"mark": (99, 1)}, 5)):
                args = src + notoj._vim_position_args(src=src, end=False,
                                                      search=None, pos=pos,
                                                      **kwargs)
                self.assertEqual(self._open(note, viminfo, args), want,
                                 (pos, kwargs))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_title_always_opens_at_the_title(self):
        d = tempfile.mkdtemp()
        try:
            note = os.path.join(d, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write(self.BODY)
            viminfo = os.path.join(d, "viminfo")
            src = self._helper(d)
            args = src + notoj._vim_position_args(src=src, end=False,
                                                  search=None, pos="title")
            self.assertEqual(self._open(note, viminfo, args, leave_on=8), 5)
            self.assertEqual(self._open(note, viminfo, args), 5)
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(shutil.which("vim"), "vim not installed")
class VimPersistentUndoTests(unittest.TestCase):
    """notoj's helper keeps undo history across Vim sessions, in its own state
    folder rather than beside the (synced) note."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.notes = os.path.join(self.d, "notes")
        self.state = os.path.join(self.d, "state")
        os.makedirs(self.notes)
        self.note = os.path.join(self.notes, "note.md")
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("first\n")
        self.helper = os.path.join(self.d, "notoj.vim")
        with open(self.helper, "w", encoding="utf-8") as f:
            f.write(notoj.NOTOJ_VIM_SCRIPT)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _vim(self, *cmds, vimrc="NONE"):
        args = ["vim", "-N", "-u", vimrc, "-i", "NONE", "-n",
                "-c", "source " + self.helper]
        for c in cmds:
            args += ["-c", c]
        subprocess.run(args + ["-c", "qa!", self.note],
                       env=dict(os.environ, XDG_STATE_HOME=self.state),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=20)

    def _text(self):
        with open(self.note, encoding="utf-8") as f:
            return f.read()

    def test_a_later_session_can_undo_an_earlier_edit(self):
        self._vim("call setline(1, 'second')", "w")
        self.assertEqual(self._text(), "second\n")
        self._vim("undo", "w")
        self.assertEqual(self._text(), "first\n")

    def test_undo_files_stay_out_of_the_notes_folder(self):
        self._vim("call setline(1, 'second')", "w")
        self.assertEqual(os.listdir(self.notes), ["note.md"])
        self.assertTrue(os.listdir(os.path.join(self.state, "notoj", "vim-undo")))

    def test_a_vimrc_that_sets_undofile_is_left_alone(self):
        vimrc = os.path.join(self.d, "vimrc")
        own = os.path.join(self.d, "own-undo")
        os.makedirs(own)
        with open(vimrc, "w", encoding="utf-8") as f:
            f.write("set undofile\nlet &undodir = '%s'\n" % own)
        self._vim("call setline(1, 'second')", "w", vimrc=vimrc)
        self.assertTrue(os.listdir(own))
        self.assertFalse(os.path.exists(os.path.join(self.state, "notoj")))


@unittest.skipUnless(
    shutil.which("vim"), "vim not installed"
)
class VimSearchIntegrationTests(unittest.TestCase):
    """Drive a real (headless) Vim with notoj's own args and read back @/ and the
    cursor — guarding against the regression where a fuzzily-ranked note with no
    literal hit left `n` searching a stale pattern."""

    def _run(self, body, search, end=False, at=None):
        d = tempfile.mkdtemp()
        try:
            note = os.path.join(d, "note.md")
            with open(note, "w", encoding="utf-8") as f:
                f.write(body)
            out = os.path.join(d, "out")
            # -i NONE: never touch (or read) the user's real ~/.viminfo, so the
            # search register starts empty and the test can't pollute it.
            args = (["vim", "-N", "-u", "NONE", "-i", "NONE"]
                    + notoj._vim_position_args(src=False, end=end, search=search,
                                               at=at)
                    + ["-c", 'call writefile([@/, line("."), col(".")], "%s")' % out,
                       "-c", "qa!", note])
            subprocess.run(args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(out, encoding="utf-8") as f:
                reg, line, col = f.read().splitlines()
            return reg, int(line), int(col)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_register_set_and_cursor_on_first_match(self):
        body = "alpha\nbeta economics here\ngamma\n"
        pat = notoj.vim_search_pattern("economics")
        reg, line, _ = self._run(body, pat)
        self.assertEqual(reg, pat)        # @/ is our pattern, ready for `n`
        self.assertEqual(line, 2)         # landed on the match

    def test_no_literal_hit_keeps_real_pattern_no_stale(self):
        # The note ranked for "economics" but contains only "economic" — exactly
        # the fuzzy case that used to fall back to a stale viminfo pattern.
        body = "alpha\neconomic theory\ngamma\n"
        pat = notoj.vim_search_pattern("economics")
        reg, line, _ = self._run(body, pat)
        self.assertEqual(reg, pat)        # `n` would report *this* pattern, not junk
        self.assertEqual(line, 1)         # title fallback (no NotojOpenAtTitle here)

    def test_at_opens_on_the_focused_match_not_the_first(self):
        # Stepping the preview to the 3rd hit (line 4) must enter Vim there,
        # not back at the first one.
        body = "foo\nbar\nfoo\nfoo tail\n"
        pat = notoj.vim_search_pattern("foo")
        reg, line, col = self._run(body, pat, at=(4, 0))
        self.assertEqual(reg, pat)        # `n` carries on from here
        self.assertEqual((line, col), (4, 1))

    def test_at_steps_over_earlier_hits_on_the_same_line(self):
        body = "intro\nfoo and foo and foo\n"
        pat = notoj.vim_search_pattern("foo")
        _, line, col = self._run(body, pat, at=(2, 2))
        self.assertEqual((line, col), (2, 17))   # the third "foo" on that line

    def test_at_past_the_last_hit_stops_at_the_last_one(self):
        # 'W' means no wrap: an ordinal that overshoots leaves the cursor on the
        # final match rather than looping back to the top of the file.
        body = "intro\nfoo and foo\n"
        pat = notoj.vim_search_pattern("foo")
        _, line, col = self._run(body, pat, at=(2, 9))
        self.assertEqual((line, col), (2, 9))

    def test_a_typo_query_highlights_the_word_the_note_actually_uses(self):
        # The regression this exists for: ranking matched "syncthing" from a
        # typed "syncthign", but the pattern handed to Vim was the typo, so
        # hlsearch lit nothing, `n` reported no matches, and the cursor fell
        # back to line 1. With the correction ORed in, it all works.
        body = "alpha\nthe syncthing mesh\ngamma\n"
        typo = notoj.vim_search_pattern("syncthign")
        _, line, _ = self._run(body, typo)
        self.assertEqual(line, 1)                     # nothing found: fallback

        fixed = notoj.vim_search_pattern("syncthign", ["syncthing"])
        reg, line, col = self._run(body, fixed)
        self.assertEqual(reg, fixed)
        self.assertEqual((line, col), (2, 5))         # on the corrected word

    def test_phrase_matches_across_a_line_break(self):
        body = "intro\nthe cat\nfood bowl\n"
        pat = notoj.vim_search_pattern('"cat food"')
        reg, line, _ = self._run(body, pat)
        self.assertEqual(reg, pat)
        self.assertEqual(line, 2)         # line holding the start of the phrase


class TestUndoPersistence(unittest.TestCase):
    def setUp(self):
        self._saved_log = notoj.UNDO_LOG
        self._saved_sess = notoj.SESSION_ID
        self._d = tempfile.mkdtemp()
        notoj.UNDO_LOG = os.path.join(self._d, "undo.jsonl")
        notoj.SESSION_ID = "111-1000"

    def tearDown(self):
        notoj.UNDO_LOG = self._saved_log
        notoj.SESSION_ID = self._saved_sess
        shutil.rmtree(self._d, ignore_errors=True)

    def _act(self, name, sess="111-1000"):
        return {"kind": "edit", "path": f"/n/{name}.md",
                "before": "a", "after": "b", "sess": sess}

    def test_replay_reconstructs_stacks(self):
        a, b = self._act("a"), self._act("b")
        recs = [
            {"t": "session", "ev": "launch"},
            {"t": "act", "act": a},
            {"t": "act", "act": b},
            {"t": "undo"},                 # b -> redo
        ]
        undo, redo = notoj.replay_log(recs)
        self.assertEqual(undo, [a])
        self.assertEqual(redo, [b])

    def test_action_clears_redo(self):
        a, b, c = self._act("a"), self._act("b"), self._act("c")
        recs = [{"t": "act", "act": a}, {"t": "act", "act": b},
                {"t": "undo"}, {"t": "act", "act": c}]
        undo, redo = notoj.replay_log(recs)
        self.assertEqual(undo, [a, c])
        self.assertEqual(redo, [])         # the new action invalidated redo

    def test_journal_roundtrip(self):
        a, b = self._act("a"), self._act("b")
        notoj.log_event({"t": "act", "act": a})
        notoj.log_event({"t": "act", "act": b})
        notoj.log_event({"t": "undo"})
        undo, redo = notoj.load_undo()
        self.assertEqual(undo, [a])
        self.assertEqual(redo, [b])

    def test_persist_off_when_no_log(self):
        notoj.UNDO_LOG = ""
        self.assertFalse(notoj.undo_persist_on())
        notoj.log_event({"t": "act", "act": self._act("a")})   # no-op, no crash
        self.assertEqual(notoj.load_undo(), ([], []))

    def test_torn_trailing_line_ignored(self):
        notoj.log_event({"t": "act", "act": self._act("a")})
        with open(notoj.UNDO_LOG, "a", encoding="utf-8") as f:
            f.write('{"t": "act", "act": {"kin')   # crash mid-append, no newline
        undo, _redo = notoj.load_undo()
        self.assertEqual(len(undo), 1)             # the good line still loads

    def test_compact_trims_to_cap(self):
        old_cap = notoj.UNDO_LOG_CAP
        notoj.UNDO_LOG_CAP = 5
        try:
            for i in range(40):
                notoj.log_event({"t": "act", "act": self._act(str(i))})
            with open(notoj.UNDO_LOG) as fh:
                before_lines = len(fh.read().splitlines())
            notoj.compact_log()
            with open(notoj.UNDO_LOG) as fh:
                after_lines = len(fh.read().splitlines())
            self.assertLess(after_lines, before_lines)
            undo, redo = notoj.load_undo()
            self.assertEqual(len(undo), 5)
            self.assertEqual(undo[-1]["path"], "/n/39.md")   # newest survives
            self.assertEqual(redo, [])
        finally:
            notoj.UNDO_LOG_CAP = old_cap

    def test_edit_stale_guard(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", dir=self._d,
                                         delete=False) as f:
            p = f.name
            f.write("hi")
        os.utime(p, (1000.0, 1000.0))
        fresh = {"kind": "edit", "path": p, "mtime": 1000.0}
        self.assertFalse(notoj._edit_stale(fresh))        # mtime matches
        os.utime(p, (5000.0, 5000.0))                     # external edit
        self.assertTrue(notoj._edit_stale(fresh))
        gone = {"kind": "edit", "path": p + ".nope", "mtime": 1000.0}
        self.assertTrue(notoj._edit_stale(gone))          # missing file
        no_mtime = {"kind": "edit", "path": p}            # legacy act, no stamp
        self.assertFalse(notoj._edit_stale(no_mtime))

    def test_session_alive(self):
        self.assertTrue(notoj.session_alive(f"{os.getpid()}-1000"))
        self.assertFalse(notoj.session_alive("999999999-1000"))
        self.assertFalse(notoj.session_alive("garbage"))


class TestPoolMsg(unittest.TestCase):
    def test_empty(self):
        self.assertIsNone(notoj.pool_msg({"_msg_pool": [], "_msg_idx": 0}))
        self.assertIsNone(notoj.pool_msg({}))

    def test_single_message_is_bare(self):
        self.assertEqual(notoj.pool_msg({"_msg_pool": ["hello"], "_msg_idx": 0}),
                         "hello")

    def test_joined_whole_when_it_fits(self):
        pool = ["one", "two", "three"]
        # Plenty of width: shown whole on one line, joined, no counter.
        self.assertEqual(notoj.pool_msg({"_msg_pool": pool, "_msg_idx": 0}, 80),
                         "one" + notoj.MSG_JOIN + "two" + notoj.MSG_JOIN + "three")
        # No width given: also whole (the loop passes a width; this is a guard).
        self.assertNotIn("(1/3)", notoj.pool_msg({"_msg_pool": pool, "_msg_idx": 0}))

    def test_rotates_with_counter_when_too_narrow(self):
        pool = ["one", "two", "three"]
        # Width too small for the joined form: fall back to (i/n) rotation.
        self.assertEqual(notoj.pool_msg({"_msg_pool": pool, "_msg_idx": 0}, 8),
                         "(1/3) one")
        self.assertEqual(notoj.pool_msg({"_msg_pool": pool, "_msg_idx": 2}, 8),
                         "(3/3) three")

    def test_idx_wraps(self):
        pool = ["a", "b"]
        # idx past the end wraps via modulo (rotation never indexes out of range)
        self.assertEqual(notoj.pool_msg({"_msg_pool": pool, "_msg_idx": 3}, 1),
                         "(2/2) b")


class TestParseImportArgs(unittest.TestCase):
    def setUp(self):
        self._old = notoj.load_notes_dir
        notoj.load_notes_dir = lambda: None
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.md = os.path.join(self.d, "a.md")
        with open(self.md, "w") as f:
            f.write("# a\n")

    def tearDown(self):
        notoj.load_notes_dir = self._old

    def test_no_args(self):
        self.assertEqual(notoj.parse_import_args([]), ([], False, False))

    def test_file_is_absolutized(self):
        paths, move, version = notoj.parse_import_args([self.md])
        self.assertEqual((paths, move), ([self.md], False))

    def test_move_flag_and_several_files(self):
        b = os.path.join(self.d, "b.markdown")
        with open(b, "w") as f:
            f.write("# b\n")
        paths, move, version = notoj.parse_import_args([self.md, "--move", b])
        self.assertEqual((paths, move), ([self.md, b], True))

    def test_version_flag(self):
        paths, move, version = notoj.parse_import_args(["--version"])
        self.assertEqual((paths, move, version), ([], False, True))

    def test_unknown_option(self):
        with self.assertRaises(ValueError):
            notoj.parse_import_args(["--nope"])

    def test_move_without_file(self):
        with self.assertRaises(ValueError):
            notoj.parse_import_args(["--move"])

    def test_missing_file(self):
        with self.assertRaises(ValueError):
            notoj.parse_import_args([os.path.join(self.d, "gone.md")])

    def test_non_markdown_file(self):
        p = os.path.join(self.d, "a.txt")
        with open(p, "w") as f:
            f.write("x")
        with self.assertRaises(ValueError):
            notoj.parse_import_args([p])

    def test_file_already_in_the_notes_dir_is_accepted(self):
        # notoj is the .md handler, so an existing note can arrive as an
        # argument — run() selects it instead of re-importing.
        notoj.load_notes_dir = lambda: self.d
        paths, move, version = notoj.parse_import_args([self.md])
        self.assertEqual((paths, move), ([self.md], False))

    def test_move_of_a_file_already_in_the_notes_dir_is_an_error(self):
        notoj.load_notes_dir = lambda: self.d
        with self.assertRaises(ValueError):
            notoj.parse_import_args(["--move", self.md])


class TestImportFile(unittest.TestCase):
    def setUp(self):
        self._old_dir, self._old_commit = notoj.NOTES_DIR, notoj.git_commit
        self.vault = tempfile.mkdtemp()
        self.src_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.vault, True)
        self.addCleanup(shutil.rmtree, self.src_dir, True)
        notoj.NOTES_DIR = self.vault
        self.commits = []
        notoj.git_commit = self.commits.append

    def tearDown(self):
        notoj.NOTES_DIR, notoj.git_commit = self._old_dir, self._old_commit

    def _src(self, name="draft.md", data=b"# my draft\n\nbody #tagged\n", mtime=1_551_693_600):
        p = os.path.join(self.src_dir, name)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (mtime, mtime))
        return p

    def test_adopts_and_renames_to_title_slug(self):
        final = notoj.import_file(self._src())
        self.assertEqual(os.path.basename(final), "my draft.md")
        n = notoj.load_md(final)
        self.assertEqual(n["title"], "my draft")
        self.assertEqual(n["tags"], ["tagged"])   # body hashtag synced
        self.assertEqual(self.commits, ["import: my draft.md"])

    def test_markdown_extension_lands_as_md(self):
        # Title matches the stem, so no title rename would fix the extension.
        final = notoj.import_file(self._src("Recipes.markdown", b"Recipes\n\nsoup\n"))
        self.assertEqual(os.path.basename(final), "Recipes.md")
        self.assertIn(final, notoj.note_files())

    def test_source_mtime_becomes_created_and_modified(self):
        final = notoj.import_file(self._src())
        text = open(final, encoding="utf-8").read()
        self.assertIn("created: 2019-03-04T10:00:00Z", text)
        self.assertIn("modified: 2019-03-04T10:00:00Z", text)
        # mtime == modified:, so the import never reads as a fresh external edit
        self.assertEqual(int(os.path.getmtime(final)), 1_551_693_600)

    def test_bom_and_crlf_are_canonicalized(self):
        src = self._src(data="﻿# my draft\r\n\r\nbody\r\n".encode())
        text = open(notoj.import_file(src), encoding="utf-8").read()
        self.assertTrue(text.startswith("---\n"))
        self.assertNotIn("\r", text)

    def test_source_is_left_alone_by_default(self):
        src = self._src()
        notoj.import_file(src)
        self.assertTrue(os.path.exists(src))

    def test_move_removes_the_source(self):
        src = self._src()
        notoj.import_file(src, move=True)
        self.assertFalse(os.path.exists(src))

    def test_copy_stamps_an_origin_footer(self):
        src = self._src()
        text = open(notoj.import_file(src), encoding="utf-8").read()
        self.assertTrue(text.endswith(f"\ncopied from {src}, original untouched\n"))

    def test_move_stamps_a_moved_footer(self):
        src = self._src()
        text = open(notoj.import_file(src, move=True), encoding="utf-8").read()
        self.assertTrue(text.endswith(f"\nmoved from {src}\n"))
        self.assertNotIn("original untouched", text)

    def test_footer_keeps_the_source_mtime(self):
        # The footer stamp must not read as a fresh external edit:
        # mtime == modified: still holds after the append.
        final = notoj.import_file(self._src())
        self.assertEqual(int(os.path.getmtime(final)), 1_551_693_600)
        self.assertIn("modified: 2019-03-04T10:00:00Z",
                      open(final, encoding="utf-8").read())

    def test_footer_on_a_body_without_trailing_newline(self):
        src = self._src(data=b"# my draft\n\nno final newline")
        text = open(notoj.import_file(src), encoding="utf-8").read()
        self.assertIn("no final newline\n\ncopied from ", text)

    def test_collision_never_overwrites(self):
        first = notoj.import_file(self._src())
        second = notoj.import_file(self._src())
        self.assertNotEqual(first, second)
        self.assertEqual(os.path.basename(second), "my draft (2).md")
        self.assertEqual(len(os.listdir(self.vault)), 2)

    def test_unreadable_source_returns_none(self):
        self.assertIsNone(notoj.import_file(os.path.join(self.src_dir, "gone.md")))


class TestImportMsgs(unittest.TestCase):
    def test_one_import_names_its_adopted_file(self):
        self.assertEqual(notoj.import_msgs(["/v/my draft.md"], []),
                         ["imported my draft.md"])

    def test_several_imports_are_counted(self):
        self.assertEqual(notoj.import_msgs(["/v/a.md", "/v/b.md"], []),
                         ["imported 2 files"])

    def test_failures_are_reported(self):
        self.assertEqual(notoj.import_msgs([], ["/s/x.md"]),
                         ["could not import x.md"])

    def test_nothing_to_say(self):
        self.assertEqual(notoj.import_msgs([], []), [])


class TestPreviewRowWrapping(unittest.TestCase):
    """What the preview pane's rows look like, whatever the note. These ran
    through preview_body_lines until nothing in the app painted rows without
    their source line any more; they read preview_source_rows directly now."""

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    body = staticmethod(body_lines)

    def test_wraps_by_default(self):
        self.assertEqual(self.body("aaa bbb ccc", 7), ["aaa bbb", "ccc"])

    def test_wrap_keeps_indent_on_continuation(self):
        self.assertEqual(self.body("  aaa bbb ccc", 9),
                         ["  aaa bbb", "  ccc"])

    def test_short_lines_and_blanks_pass_through(self):
        self.assertEqual(self.body("one\n\ntwo", 20), ["one", "", "two"])

    def test_long_word_is_broken(self):
        self.assertEqual(self.body("abcdefgh", 3), ["abc", "def", "gh"])

    def test_tabs_expand_before_wrapping(self):
        self.assertEqual(self.body("\tab", 20), ["    ab"])

    def test_rows_never_exceed_the_pane_in_columns(self):
        # "→" is two columns to disp_width; a character-counting wrapper would
        # emit a row one column too wide and the draw would clip its last char.
        for row in self.body("aa → bb → cc → dd", 6):
            self.assertLessEqual(notoj.disp_width(row), 6, row)

    def test_off_leaves_source_lines_whole(self):
        notoj._config_cache = {"preview_wrap": "false"}
        self.assertEqual(self.body("aaa bbb ccc", 7), ["aaa bbb ccc"])

    def test_zero_width_pane_never_wraps(self):
        self.assertEqual(self.body("aaa bbb", 0), ["aaa bbb"])


class TestSharedPreviewWrap(unittest.TestCase):
    """The modal previews (history diff, tag notes, backlinks) wrap through
    the same wrap_preview_rows as the notes pane. The history diff once wrapped
    by hand and silently stopped honouring preview_wrap; these lock in the
    contract that lets every pane share one implementation."""

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    def test_rows_carry_source_index_and_last_flag(self):
        # The diff paints a continuation row with its source line's color, so
        # a wrapped "+" line must still report the index of that "+" line.
        rows = notoj.wrap_preview_rows(["+aaa bbb", "-c"], 4)
        self.assertEqual(rows, [("+aaa", 0, False), ("bbb", 0, True),
                                ("-c", 1, True)])

    def test_off_leaves_lines_whole(self):
        notoj._config_cache = {"preview_wrap": "false"}
        self.assertEqual(notoj.wrap_preview_rows(["aaa bbb ccc"], 7),
                         [("aaa bbb ccc", 0, True)])

    def test_tabs_expand(self):
        self.assertEqual(notoj.wrap_preview_rows(["\tab"], 20),
                         [("    ab", 0, True)])

    def test_cache_rewraps_when_width_or_selection_changes(self):
        calls = []

        def source(key):
            calls.append(key)
            return ["aaa bbb ccc"]

        p = notoj.PreviewRows(source)
        self.assertEqual(len(p.rows(0, 7)), 2)
        p.rows(0, 7)                      # same key and width: cached
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(p.rows(0, 40)), 1)   # resize re-wraps
        p.rows(1, 40)                             # new selection re-wraps
        self.assertEqual(len(calls), 3)

    def test_count_is_wrapped_rows_so_pgdn_pages_past_them(self):
        p = notoj.PreviewRows(lambda key: ["aaa bbb ccc"])
        # Before any draw there is no width; the source count is the fallback.
        self.assertEqual(p.count(0), 1)
        p.rows(0, 7)
        self.assertEqual(p.count(0), 2)
        # A different selection than the cached one falls back rather than
        # reporting the wrong note's row count.
        self.assertEqual(p.count(1), 1)

    def test_invalidate_drops_stale_rows(self):
        lines = ["aaa bbb ccc"]
        p = notoj.PreviewRows(lambda key: lines)
        p.rows(0, 7)
        lines[:] = ["x"]                  # e.g. history reloading its diff
        self.assertEqual(len(p.rows(0, 7)), 2, "stale rows expected pre-drop")
        p.invalidate()
        self.assertEqual(p.rows(0, 7), [("x", 0, True)])


class TestPreviewScrollSpeed(unittest.TestCase):
    """Scrolling redraws the same note over and over. Wrapping it once per
    keypress made a long note lag; the rows for a note are computed when you
    land on it and reused until the note, the pane width, or the text change."""

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    def _note(self, tag, n_lines=2000):
        # Unique text per test so no other test's cache entry can answer.
        return "\n".join("%s lorem ipsum dolor sit amet consectetur elit %d"
                         % (tag, i) for i in range(n_lines))

    def _counting_wrap(self):
        calls = []
        real = notoj.wrap_to_width

        def spy(line, width):
            calls.append(line)
            return real(line, width)
        return calls, spy

    def test_redrawing_one_note_wraps_it_once(self):
        text = self._note("redraw")
        calls, spy = self._counting_wrap()
        with unittest.mock.patch.object(notoj, "wrap_to_width", spy):
            first = body_lines(text, 40)
            after_first = len(calls)
            for _ in range(30):
                body_lines(text, 40)
        self.assertGreater(after_first, 0, "the note should wrap at least once")
        self.assertEqual(len(calls), after_first,
                         "30 redraws re-wrapped the note instead of reusing it")
        self.assertEqual(body_lines(text, 40), first)

    def test_pgdn_clamp_reuses_the_drawn_rows(self):
        # draw() renders the rows, then KEY_NPAGE asks how many there are.
        text = self._note("pgdn")
        calls, spy = self._counting_wrap()
        with unittest.mock.patch.object(notoj, "wrap_to_width", spy):
            body_lines(text, 40)
            after_draw = len(calls)
            len(body_lines(text, 40))
        self.assertEqual(len(calls), after_draw,
                         "the PgDn clamp wrapped the note a second time")

    def test_resizing_the_pane_rewraps(self):
        text = self._note("resize")
        wide = body_lines(text, 60)
        narrow = body_lines(text, 30)
        self.assertNotEqual(wide, narrow)
        self.assertEqual(body_lines(text, 60), wide)

    def test_edited_text_is_not_served_from_cache(self):
        text = self._note("edited")
        before = body_lines(text, 40)
        after = body_lines(text + "\nappended line", 40)
        self.assertEqual(after[:len(before)], before)
        self.assertEqual(after[-1], "appended line")

    def test_scrolling_a_long_note_stays_responsive(self):
        # A keypress redraws the preview; PgDn also measures it. Budget the
        # whole round trip against one cold wrap, so the assertion tracks the
        # machine rather than a hard-coded millisecond count.
        # preview_source_rows, not body_lines: the app re-reads the cached
        # rows on a redraw and never rebuilds a list from them, so timing the
        # helper would be timing the test.
        text = self._note("responsive", n_lines=3000)
        t0 = time.perf_counter()
        notoj.preview_source_rows(text, 60)          # landing on the note
        cold = time.perf_counter() - t0

        t0 = time.perf_counter()
        for _ in range(50):                          # 25 PgDn presses
            notoj.preview_source_rows(text, 60)
            len(notoj.preview_source_rows(text, 60))
        warm = time.perf_counter() - t0
        self.assertLess(warm, cold,
                        "50 scroll redraws cost more than one cold wrap")


class TestPreviewGeometry(unittest.TestCase):
    def test_narrow_terminal_collapses_preview(self):
        show, list_w, mid, pw = notoj.preview_geometry(40)
        self.assertFalse(show)
        self.assertEqual((list_w, mid, pw), (39, None, 0))

    def test_wide_terminal_splits(self):
        show, list_w, mid, pw = notoj.preview_geometry(100)
        self.assertTrue(show)
        self.assertEqual(mid, list_w + 2)
        self.assertEqual(pw, 100 - (mid + 1))

    def test_list_panel_capped(self):
        self.assertLessEqual(notoj.preview_geometry(400)[1], notoj.LIST_MAX_W)


class TestPreviewScrollModifiers(unittest.TestCase):
    """PgDn/PgUp behave as before; Shift halves the step, Ctrl or Alt makes it
    one line (linewise).  Detection mirrors what real ncurses delivers: the
    KEY_-prefixed standard names and the extended terminfo cap names
    (b'kNXT3' = Alt+PgDn on xterm-256color / tmux-256color), whose keycodes
    are assigned dynamically per TERM."""

    PLAIN     = curses_stub.KEY_NPAGE          # 338
    REVERSE   = curses_stub.KEY_PPAGE          # 339
    SHIFT     = curses_stub.KEY_SNEXT          # 396  (Shift+Next/PgDn)
    SHIFT_R   = curses_stub.KEY_SPREVIOUS      # 398  (Shift+Prev/PgUp)
    ALT       = curses_stub.KEY_KNXT3          # b'kNXT3'
    ALT_R     = curses_stub.KEY_KPRV3          # b'kPRV3'
    CTRL      = curses_stub.KEY_KNXT5          # b'kNXT5'
    SHIFT_EXT = curses_stub.KEY_KNXT           # bare kNXT = modifier 2 (Shift)

    def _page_h(self):
        return 20

    # ---- plain keys: unchanged behaviour ----

    def test_plain_pgdn_steps_a_full_page(self):
        self.assertEqual(notoj._preview_scroll_step(None, self._page_h()),
                         self._page_h())

    def test_plain_pgup_steps_back_a_full_page(self):
        self.assertEqual(notoj._preview_scroll_step(None, self._page_h()),
                         self._page_h())

    # ---- shift: half the step, minimum 1 ----

    def test_shift_pgdn_halves_an_even_page(self):
        self.assertEqual(notoj._preview_scroll_step("half", 20), 10)

    def test_shift_pgup_halves_an_even_page(self):
        d, mod = notoj._page_key_info(self.SHIFT_R)
        self.assertEqual((d, mod), (-1, "half"))
        self.assertEqual(notoj._preview_scroll_step(mod, 20), 10)

    def test_shift_halves_an_odd_page(self):
        self.assertEqual(notoj._preview_scroll_step("half", 15), 7)

    def test_shift_mins_out_at_one_for_a_short_page(self):
        self.assertEqual(notoj._preview_scroll_step("half", 1), 1)

    def test_shift_on_a_two_line_page_is_one(self):
        self.assertEqual(notoj._preview_scroll_step("half", 2), 1)

    # ---- _page_key_info: classification of every real delivery form ----

    def test_info_plain_pgdn(self):
        self.assertEqual(notoj._page_key_info(self.PLAIN), (1, None))

    def test_info_plain_pgup(self):
        self.assertEqual(notoj._page_key_info(self.REVERSE), (-1, None))

    def test_info_shift_pgdn_via_standard_keycode(self):
        self.assertEqual(notoj._page_key_info(self.SHIFT), (1, "half"))

    def test_info_shift_pgup_via_standard_keycode(self):
        self.assertEqual(notoj._page_key_info(self.SHIFT_R), (-1, "half"))

    def test_info_alt_pgdn_is_linewise_down(self):
        self.assertEqual(notoj._page_key_info(self.ALT), (1, "linewise"))

    def test_info_alt_pgup_is_linewise_up(self):
        self.assertEqual(notoj._page_key_info(self.ALT_R), (-1, "linewise"))

    def test_info_ctrl_pgdn_is_linewise_down(self):
        self.assertEqual(notoj._page_key_info(self.CTRL), (1, "linewise"))

    def test_info_bare_extended_cap_is_shift_half(self):
        self.assertEqual(notoj._page_key_info(self.SHIFT_EXT), (1, "half"))

    def test_info_zero_for_a_printable_char(self):
        self.assertEqual(notoj._page_key_info(ord("a")), (0, None))

    def test_info_zero_for_nav_keys(self):
        for k in (curses_stub.KEY_DOWN, curses_stub.KEY_UP,
                  curses_stub.KEY_HOME, ord("j"), ord("k")):
            self.assertEqual(notoj._page_key_info(k), (0, None),
                             f"{k} should not be a page key")

    def test_info_zero_for_an_unnamed_number_key(self):
        # getch can hand back raw numbers with no special name at all.
        self.assertEqual(notoj._page_key_info(999), (0, None))

    # ---- preview_scroll_key consumes modifier chords without touching the
    # note when it declines them ----

    def test_preview_scroll_key_ignores_non_page_keys(self):
        self.assertFalse(notoj.preview_scroll_key(ord("j"), {}, None, 80, 24))
        self.assertFalse(notoj.preview_scroll_key(self.ALT + 1000, {}, None,
                                                  80, 24))


class TestPageKeyFallbacks(unittest.TestCase):
    """TERMs whose terminfo lacks the extended caps (screen*, linux console,
    putty) get the xterm-style chord sequences bound to synthetic keycodes at
    startup (via a ctypes define_key), classified through _EXTRA_PAGE_KEYS."""

    def setUp(self):
        self.caps = {}          # cap -> bytes it "resolves" to, if any
        self.defined = {}       # seq -> keycode the binder was called with
        self.rc = 0             # binder return code (0 = OK)
        self._orig_tigetstr = getattr(curses_stub, "tigetstr", None)
        self._orig_binder = notoj._page_key_binder
        curses_stub.tigetstr = lambda cap: self.caps.get(cap)

        def fake_binder():
            def bind(seq, code):
                if self.rc == 0:
                    self.defined[seq] = code
                return self.rc
            return bind
        notoj._page_key_binder = fake_binder
        notoj._EXTRA_PAGE_KEYS.clear()
        self.addCleanup(notoj._EXTRA_PAGE_KEYS.clear)
        self.addCleanup(setattr, notoj, "_page_key_binder", self._orig_binder)

    def tearDown(self):
        if self._orig_tigetstr is None:
            curses_stub.__dict__.pop("tigetstr", None)
        else:
            setattr(curses_stub, "tigetstr", self._orig_tigetstr)

    def _install(self):
        notoj._install_page_key_fallbacks()

    def test_missing_caps_bind_all_six_chords(self):
        self._install()
        self.assertEqual(len(self.defined), 6)
        self.assertEqual(len(notoj._EXTRA_PAGE_KEYS), 6)
        for seq in (b"\x1b[6;2~", b"\x1b[5;2~", b"\x1b[6;3~",
                    b"\x1b[5;3~", b"\x1b[6;5~", b"\x1b[5;5~"):
            self.assertIn(seq, self.defined)

    def test_bound_codes_classify_through_the_table(self):
        self._install()
        by_dir_mod = {}
        for code, (d, mod) in notoj._EXTRA_PAGE_KEYS.items():
            by_dir_mod[(d, mod)] = code
        self.assertEqual(notoj._page_key_info(by_dir_mod[(1, "linewise")]),
                         (1, "linewise"))
        self.assertEqual(notoj._page_key_info(by_dir_mod[(-1, "linewise")]),
                         (-1, "linewise"))
        self.assertEqual(notoj._page_key_info(by_dir_mod[(1, "half")]),
                         (1, "half"))

    def test_caps_present_in_terminfo_are_not_rebound(self):
        self.caps = {"kNXT3": b"\x1b[6;3~", "kPRV3": b"\x1b[5;3~"}
        self._install()
        self.assertNotIn(b"\x1b[6;3~", self.defined)
        self.assertNotIn(b"\x1b[5;3~", self.defined)
        self.assertEqual(len(self.defined), 4)

    def test_failed_bind_is_skipped(self):
        self.rc = -1             # ERR
        self._install()
        self.assertEqual(self.defined, {})
        self.assertEqual(notoj._EXTRA_PAGE_KEYS, {})

    def test_noop_without_a_binder(self):
        notoj._page_key_binder = lambda: None
        self._install()
        self.assertEqual(self.defined, {})
        self.assertEqual(notoj._EXTRA_PAGE_KEYS, {})


class TestLaunchTermHandling(unittest.TestCase):
    """A missing TERM gets a workable default; a terminal curses can't
    initialize exits with a friendly message instead of a raw traceback."""

    def setUp(self):
        self._orig_wrapper = getattr(notoj.curses, "wrapper", None)
        self.calls = []
        self.addCleanup(self._restore)

    def _restore(self):
        if self._orig_wrapper is None:
            notoj.curses.__dict__.pop("wrapper", None)
        else:
            notoj.curses.wrapper = self._orig_wrapper

    def _set_env(self, key, val):
        saved = os.environ.get(key)
        os.environ[key] = val
        self.addCleanup(lambda: os.environ.pop(key, None)
                        if saved is None else os.environ.__setitem__(key,
                                                                     saved))

    def test_unset_term_defaults_to_xterm_256color(self):
        saved = os.environ.pop("TERM", None)
        self.addCleanup(lambda: os.environ.pop("TERM", None)
                        if saved is None
                        else os.environ.__setitem__("TERM", saved))
        notoj.curses.wrapper = (
            lambda *a: self.calls.append(os.environ.get("TERM")))
        notoj._launch_ui(lambda *a: None)
        self.assertEqual(self.calls, ["xterm-256color"])

    def test_existing_term_is_kept(self):
        self._set_env("TERM", "screen-256color")
        notoj.curses.wrapper = (
            lambda *a: self.calls.append(os.environ.get("TERM")))
        notoj._launch_ui(lambda *a: None)
        self.assertEqual(self.calls, ["screen-256color"])

    def test_unstartable_terminal_exits_2_with_a_message(self):
        import io
        import contextlib
        self._set_env("TERM", "nosuchterm")
        notoj.curses.wrapper = (
            lambda *a: (_ for _ in ()).throw(
                Exception("setupterm: could not find terminal")))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                notoj._launch_ui(lambda *a: None)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("could not find terminal", err.getvalue())
        self.assertIn("nosuchterm", err.getvalue())


class TestCursSetTolerance(unittest.TestCase):
    """Terminals without cursor-visibility support (vt100, some consoles)
    raise from curs_set; the app must tolerate that everywhere."""

    def setUp(self):
        self._orig = getattr(notoj.curses, "curs_set", None)
        self.addCleanup(self._restore)

    def _restore(self):
        if self._orig is None:
            notoj.curses.__dict__.pop("curs_set", None)
        else:
            notoj.curses.curs_set = self._orig

    def test_error_is_swallowed(self):
        def boom(v):
            raise Exception("curs_set() returned ERR")
        notoj.curses.curs_set = boom
        notoj._curs_set(0)
        notoj._curs_set(1)

    def test_visibility_passes_through(self):
        seen = []
        notoj.curses.curs_set = seen.append
        notoj._curs_set(2)
        self.assertEqual(seen, [2])


class TestInitColorsMonochrome(unittest.TestCase):
    """init_colors degrades on terminals without color support instead of
    dying mid-startup; the derived draw state is still built."""

    def test_survives_start_color_failure(self):
        orig = notoj.curses.start_color
        def boom():
            raise ValueError("setupterm: colors unsupported")
        notoj.curses.start_color = boom
        self.addCleanup(setattr, notoj.curses, "start_color", orig)
        notoj.init_colors()
        self.assertTrue(notoj._footer_band)

    def test_survives_init_pair_failure(self):
        orig = notoj.curses.init_pair
        def boom(n, fg, bg=-1):
            raise ValueError("Color number is greater than COLORS-1")
        notoj.curses.init_pair = boom
        self.addCleanup(setattr, notoj.curses, "init_pair", orig)
        notoj.init_colors()
        self.assertIsNotNone(notoj._date_gradient)


class TestConfigPathXDG(unittest.TestCase):
    """The config file honors $XDG_CONFIG_HOME, like the undo log honors
    $XDG_STATE_HOME."""

    def setUp(self):
        self._cache = notoj._config_cache
        self.addCleanup(setattr, notoj, "_config_cache", self._cache)

    def _set_xdg(self, val):
        saved = os.environ.get("XDG_CONFIG_HOME")
        if val is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = val
        self.addCleanup(lambda: os.environ.pop("XDG_CONFIG_HOME", None)
                        if saved is None
                        else os.environ.__setitem__("XDG_CONFIG_HOME", saved))

    def test_xdg_config_home_wins(self):
        self._set_xdg("/tmp/opencode/xdg")
        self.assertEqual(notoj._config_file(),
                         "/tmp/opencode/xdg/notoj/config")

    def test_falls_back_to_dot_config(self):
        self._set_xdg(None)
        self.assertEqual(notoj._config_file(),
                         os.path.join(os.path.expanduser("~"), ".config",
                                      "notoj", "config"))

    def test_read_config_picks_up_xdg_location(self):
        import tempfile
        root = tempfile.mkdtemp(prefix="notoj-xdg-")
        cfg_dir = os.path.join(root, "notoj")
        os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config"), "w",
                  encoding="utf-8") as f:
            f.write("esc_delay = 60\n")
        self._set_xdg(root)
        notoj._config_cache = None
        self.assertEqual(notoj.config_get("esc_delay"), "60")

    def test_trailing_comments_are_dropped_but_hash_words_kept(self):
        import tempfile
        root = tempfile.mkdtemp(prefix="notoj-xdg-")
        os.makedirs(os.path.join(root, "notoj"))
        with open(os.path.join(root, "notoj", "config"), "w",
                  encoding="utf-8") as f:
            # The shape config.example annotates its settings with.
            f.write("color.accent    = 214      # titles, recent dates\n"
                    "open_position = title #\n"
                    "hidden_tags = #draft #inbox\n"
                    "key.tag = #\n")
        self._set_xdg(root)
        notoj._config_cache = None
        self.assertEqual(notoj.config_get("color.accent"), "214")
        self.assertEqual(notoj.config_get("open_position"), "title")
        self.assertEqual(notoj.config_get("hidden_tags"), "#draft #inbox")
        self.assertEqual(notoj.config_get("key.tag"), "#")


class TestEscDelayConfig(unittest.TestCase):
    """The `esc_delay` knob controls set_escdelay — bare-ESC latency vs
    Alt-chord reliability over slow links. Invalid values fall back to the
    default; sane bounds are enforced."""

    def setUp(self):
        self.seen = []
        self._orig_set = getattr(notoj.curses, "set_escdelay", None)
        notoj.curses.set_escdelay = self.seen.append
        self.addCleanup(self._restore)
        self._cache = notoj._config_cache
        self.addCleanup(setattr, notoj, "_config_cache", self._cache)

    def _restore(self):
        if self._orig_set is None:
            notoj.curses.__dict__.pop("set_escdelay", None)
        else:
            notoj.curses.set_escdelay = self._orig_set

    def _with_cfg(self, val):
        notoj._config_cache = {} if val is None else {"esc_delay": val}

    def test_default_is_25(self):
        self._with_cfg(None)
        notoj._setup_escdelay()
        self.assertEqual(self.seen, [25])

    def test_config_value_used(self):
        self._with_cfg("60")
        notoj._setup_escdelay()
        self.assertEqual(self.seen, [60])

    def test_invalid_value_falls_back_to_default(self):
        self._with_cfg("abc")
        notoj._setup_escdelay()
        self.assertEqual(self.seen, [25])

    def test_clamped_at_five_milliseconds(self):
        self._with_cfg("0")
        notoj._setup_escdelay()
        self.assertEqual(self.seen, [5])

    def test_clamped_at_two_seconds(self):
        self._with_cfg("99999")
        notoj._setup_escdelay()
        self.assertEqual(self.seen, [2000])

    def test_noop_without_set_escdelay_support(self):
        del notoj.curses.set_escdelay
        self._with_cfg("60")
        notoj._setup_escdelay()          # must not raise


class TestTitleSequence(unittest.TestCase):
    """GNU screen ignores OSC 0 and wants its own ESC-k title sequence;
    tmux relays OSC 0 to the outer terminal just fine."""

    ENV_KEYS = ("TMUX", "STY", "TERM")

    def _seq(self, **env):
        saved = {k: os.environ.get(k) for k in self.ENV_KEYS}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        for k in self.ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(env)
        return notoj._title_seq("nt")

    def test_plain_terminal_gets_osc0(self):
        self.assertEqual(self._seq(TERM="xterm-256color"), "\033]0;nt\007")

    def test_screen_gets_its_native_sequence(self):
        self.assertEqual(self._seq(TERM="screen-256color"),
                         "\033knt\033\\")

    def test_sty_implies_screen_even_on_an_xterm_term(self):
        self.assertEqual(self._seq(TERM="xterm-256color", STY="1234.pts-0"),
                         "\033knt\033\\")

    def test_tmux_relays_osc0_even_over_a_screen_term(self):
        self.assertEqual(self._seq(TERM="screen",
                                   TMUX="/tmp/tmux-0/default,1,0"),
                         "\033]0;nt\007")


class TestLauncher(unittest.TestCase):
    def test_a_symlink_from_anywhere_starts_the_app(self):
        # install.sh puts a symlink on PATH, and notoj.py has to be found from
        # there even when the working directory holds a notoj.py of its own.
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "notoj")
            os.symlink(os.path.join(_root, "notoj"), link)
            with open(os.path.join(d, "notoj.py"), "w") as f:
                f.write("raise SystemExit('wrong notoj.py')\n")
            r = subprocess.run([link, "--version"], cwd=d,
                               capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout, r.stderr),
                         (0, f"notoj {notoj.VERSION}\n", ""))


class TestArabicReshaperLoadsLate(unittest.TestCase):
    def setUp(self):
        notoj._arabic_reshaper.cache_clear()
        self.addCleanup(notoj._arabic_reshaper.cache_clear)

    def test_only_arabic_text_asks_for_the_reshaper(self):
        with unittest.mock.patch.object(notoj, "_arabic_reshaper") as asked:
            for s in ("plain", "em — dash", "naïve"):
                self.assertEqual(notoj._reshape(s), s)
            asked.assert_not_called()
            asked.return_value.reshape.return_value = "shaped"
            self.assertEqual(notoj._reshape("سلام"), "shaped")

    def test_without_the_package_the_text_is_left_alone(self):
        with unittest.mock.patch.dict(sys.modules, {"arabic_reshaper": None}):
            self.assertEqual(notoj._reshape("سلام"), "سلام")


class TestFooterGlyphCoverage(unittest.TestCase):
    """⮐ (U+2B90) has no glyph in common Linux mono fonts — it renders as
    tofu in footers. ⏎ (U+23CE) is covered by DejaVu & friends."""

    def test_source_has_no_enter_tofu_glyph(self):
        with open(_notoj_path, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("\u2b90", src)
        self.assertIn("\u23ce", src)


class TestMarkdownHeaderColor(unittest.TestCase):
    def test_header_does_not_inherit_the_preview_color(self):
        # Regression: curses packs the pair number into the attribute, so the
        # preview body's pair 4 OR-ed with the accent's pair 1 came out as
        # pair 5 — the search-match slot — and every "# Heading" wore whatever
        # color.match was set to.
        cp = curses_stub.color_pair
        attr = md_entries("# Head", cp(4))[0][2]
        self.assertEqual(attr, cp(9) | curses_stub.A_BOLD)
        self.assertNotEqual(attr & ~curses_stub.A_BOLD, cp(5))

    def test_header_marker_is_dropped(self):
        self.assertEqual("".join(e[0] for e in md_entries("## Head", 0)),
                         "Head")


class TestVimMatchPosition(unittest.TestCase):
    """Where Vim opens: the match the preview was focused on, not the first."""

    FM = "id: abc\ntitle: t\ntags: [alpha, notoj]\n"

    def note(self, path="/n/a.md", body_line=4):
        return {"path": path, "content": "x", "body_line": body_line,
                "fm_text": self.FM}

    def state(self, matches, idx, path="/n/a.md"):
        return {"_matches": matches, "m_idx": idx,
                "_match_key": (path, ("foo",), 40, True)}

    def pos(self, st, note=None, tokens=("foo",)):
        return notoj.vim_match_position(st, self.note() if note is None
                                        else note, list(tokens))

    def test_body_offset_is_added_to_the_source_line(self):
        # Body line 2 of a note whose body starts on file line 4 is file line 7
        # (both 0-based until the +1 for Vim's 1-based lines).
        st = self.state([notoj.Match(0, 0, 0, 0, None),
                         notoj.Match(3, 0, 2, 0, None)], 1)
        self.assertEqual(self.pos(st), (7, 0))

    def test_ordinal_within_the_line_is_carried(self):
        st = self.state([notoj.Match(0, 0, 0, 0, None),
                         notoj.Match(0, 1, 0, 1, None)], 1)
        self.assertEqual(self.pos(st, self.note(body_line=0)), (1, 1))

    def test_a_tag_hit_lands_on_the_frontmatter_tags_line(self):
        # Not the title: the tag is the thing that matched, so that's where
        # the cursor goes. "tags: [alpha, notoj]" is frontmatter line 2, so
        # file line 4 with the opening --- above it.
        st = self.state([notoj.Match(0, 0, None, 0, "notoj")], 0)
        self.assertEqual(self.pos(st, tokens=["notoj"]), (4, 0))

    def test_a_tag_hit_counts_earlier_matches_on_that_line(self):
        # A query matching the key as well as the tag: Vim will stop on "tags"
        # first, so the ordinal has to step past it.
        st = self.state([notoj.Match(0, 0, None, 0, "alpha")], 0)
        self.assertEqual(self.pos(st, tokens=["a"]), (4, 1))

    def test_a_tag_hit_in_a_block_list(self):
        note = self.note()
        note["fm_text"] = "id: abc\ntags:\n  - alpha\n  - notoj\n"
        st = self.state([notoj.Match(0, 0, None, 0, "notoj")], 0)
        self.assertEqual(self.pos(st, note, ["notoj"]), (5, 0))

    def test_a_tag_hit_with_no_frontmatter_recorded(self):
        note = {"path": "/n/a.md", "body_line": 4}
        st = self.state([notoj.Match(0, 0, None, 0, "notoj")], 0)
        self.assertIsNone(self.pos(st, note, ["notoj"]))

    def test_no_matches_is_none(self):
        self.assertIsNone(self.pos(self.state([], 0)))

    def test_match_list_for_another_note_is_ignored(self):
        st = self.state([notoj.Match(0, 0, 0, 0, None)], 0, path="/n/other.md")
        self.assertIsNone(self.pos(st))

    def test_note_without_a_body_offset_is_none(self):
        # An unparsed note falls back to the old jump-to-the-first-match.
        st = self.state([notoj.Match(0, 0, 0, 0, None)], 0)
        self.assertIsNone(self.pos(st, {"path": "/n/a.md"}))

    def test_no_note(self):
        self.assertIsNone(self.pos(self.state([], 0), False))


class TestSearchTokens(unittest.TestCase):
    def test_splits_on_whitespace(self):
        self.assertEqual(notoj.search_tokens("Foo BAR"), ["foo", "bar"])

    def test_quoted_phrase_is_one_token(self):
        self.assertEqual(notoj.search_tokens('"foo bar"'), ["foo bar"])

    def test_empty(self):
        self.assertEqual(notoj.search_tokens("  "), [])
        self.assertEqual(notoj.search_tokens(None), [])


class TestEditDistance(unittest.TestCase):
    def test_substitution_deletion_insertion(self):
        self.assertEqual(notoj._edit_dist("notoj", "notoi"), 1)
        self.assertEqual(notoj._edit_dist("notoj", "noto"), 1)
        self.assertEqual(notoj._edit_dist("notoj", "notooj"), 1)

    def test_transposition_is_one_edit(self):
        # Damerau, not plain Levenshtein: swapping two adjacent letters is the
        # commonest typo there is, and Levenshtein charges two for it — which
        # put every transposition out of reach of a threshold of one.
        self.assertEqual(notoj._edit_dist("notoj", "ntooj"), 1)
        self.assertEqual(notoj._edit_dist("syncthing", "syncthign"), 1)

    def test_over_budget_pairs_are_rejected_cheaply(self):
        self.assertEqual(notoj._edit_dist("notoj", "nottingham"), 99)
        self.assertEqual(notoj._edit_dist("abcd", "wxyz"), 99)

    def test_limit_raises_what_counts(self):
        self.assertEqual(notoj._edit_dist("syncthing", "sinctring", 2), 2)
        self.assertEqual(notoj._edit_dist("syncthing", "sinctring", 1), 99)

    def test_identical(self):
        self.assertEqual(notoj._edit_dist("notoj", "notoj"), 0)


class TestFuzzyThreshold(unittest.TestCase):
    def test_scales_with_length(self):
        self.assertEqual(notoj.fuzzy_threshold("abc"), 0)      # too short to guess
        self.assertEqual(notoj.fuzzy_threshold("abcd"), 1)
        self.assertEqual(notoj.fuzzy_threshold("abcdefg"), 1)
        self.assertEqual(notoj.fuzzy_threshold("abcdefgh"), 2)
        self.assertEqual(notoj.fuzzy_threshold("abcdefghijkl"), 3)


class TestFuzzyWords(unittest.TestCase):
    def note(self, title="Syncthing setup", content="body", tags=None):
        return make_note(title=title, content=content, tags=tags or ["infra"])

    def test_finds_the_word_behind_a_typo(self):
        self.assertEqual(notoj.fuzzy_words(self.note(), ["syncthign"]),
                         {"syncthign": ["syncthing"]})

    def test_a_literal_hit_is_not_a_near_miss(self):
        # "setup" is right there; nothing to correct.
        self.assertEqual(notoj.fuzzy_words(self.note(), ["setup"]), {})

    def test_words_containing_a_token_are_left_out(self):
        # "sync" matches "syncthing" as a substring already, so the ordinary
        # highlighting covers it — offering it as a correction would paint the
        # whole word as a guess.
        self.assertEqual(notoj.fuzzy_words(self.note(), ["sync"]), {})

    def test_tags_are_in_the_pool(self):
        self.assertEqual(notoj.fuzzy_words(self.note(tags=["notoj"]),
                                           ["notoi"]),
                         {"notoi": ["notoj"]})

    def test_punctuation_does_not_eat_the_edit_budget(self):
        # The title word is "(deprecated)"; a typo of the word itself should
        # still find it, which it can't if the brackets count as edits.
        n = self.note(title="Old plan (deprecated)")
        self.assertEqual(notoj.fuzzy_words(n, ["depracated"]),
                         {"depracated": ["deprecated"]})

    def test_short_tokens_are_never_fuzzy(self):
        self.assertEqual(notoj.fuzzy_words(self.note(title="cat"), ["car"]), {})

    def test_result_is_cached_per_query(self):
        n = self.note()
        first = notoj.fuzzy_words(n, ["syncthign"])
        self.assertIs(notoj.fuzzy_words(n, ["syncthign"]), first)
        self.assertEqual(notoj.fuzzy_words(n, ["setup"]), {})   # key changed

    def test_a_word_many_notes_share_is_measured_once(self):
        notoj._near_words.cache_clear()
        measured, real = [], notoj._edit_dist
        with unittest.mock.patch.object(
                notoj, "_edit_dist",
                lambda a, b, limit=1: (measured.append(b), real(a, b, limit))[1]):
            for _ in range(5):
                self.assertEqual(
                    notoj.fuzzy_words(self.note(), ["syncthign"]),
                    {"syncthign": ["syncthing"]})
        self.assertEqual(sorted(measured), ["infra", "setup", "syncthing"])


class TestHighlightTokens(unittest.TestCase):
    def test_adds_the_corrected_word(self):
        n = make_note(title="Syncthing setup", content="x")
        self.assertEqual(notoj.highlight_tokens(n, ["syncthign"]),
                         ["syncthign", "syncthing"])

    def test_plain_query_is_unchanged(self):
        n = make_note(title="Syncthing setup", content="x")
        self.assertEqual(notoj.highlight_tokens(n, ["setup"]), ["setup"])

    def test_no_note(self):
        self.assertEqual(notoj.highlight_tokens(None, ["a"]), ["a"])


class TestMatchSummary(unittest.TestCase):
    """The header's "why is this note in my results" line."""

    def note(self, title="Syncthing setup", content="the syncthing mesh",
             tags=("infra",)):
        return make_note(title=title, content=content, tags=list(tags))

    def test_counts_every_occurrence_in_the_note(self):
        # title + body: the question is about the note, not about what the
        # preview pane happens to be showing.
        self.assertEqual(notoj.match_summary(self.note(), ["syncthing"]),
                         [notoj.Matched("syncthing", "syncthing", 2, False)])

    def test_tags_count(self):
        n = self.note(title="t", content="c", tags=["notoj"])
        self.assertEqual(notoj.match_summary(n, ["notoj"]),
                         [notoj.Matched("notoj", "notoj", 1, False)])

    def test_a_term_that_matched_nothing_is_reported_as_zero(self):
        # A note only has to match one term to rank, so in a multi-word query
        # the zero is the informative half.
        self.assertEqual(
            notoj.match_summary(self.note(), ["syncthing", "zzzznope"]),
            [notoj.Matched("syncthing", "syncthing", 2, False),
             notoj.Matched("zzzznope", "zzzznope", 0, False)])

    def test_a_near_miss_reports_the_word_the_note_really_uses(self):
        self.assertEqual(notoj.match_summary(self.note(), ["syncthign"]),
                         [notoj.Matched("syncthign", "syncthing", 2, True)])

    def test_terms_stay_in_the_order_typed(self):
        got = notoj.match_summary(self.note(), ["setup", "syncthing"])
        self.assertEqual([m.term for m in got], ["setup", "syncthing"])

    def test_no_note_or_no_query(self):
        self.assertEqual(notoj.match_summary(None, ["a"]), [])
        self.assertEqual(notoj.match_summary(self.note(), []), [])


class TestMatchSummaryText(unittest.TestCase):
    def test_renders_terms_and_counts(self):
        text, _ = notoj.match_summary_text(
            [notoj.Matched("cat", "cat", 3, False),
             notoj.Matched("food", "food", 0, False)])
        self.assertEqual(text, "matched: cat (3), food (0)")

    def test_a_correction_is_marked(self):
        text, _ = notoj.match_summary_text([notoj.Matched("syncthign", "syncthing", 3, True)])
        self.assertEqual(text, "matched: ~syncthing (3)")

    def test_spans_point_at_the_terms(self):
        text, spans = notoj.match_summary_text(
            [notoj.Matched("cat", "cat", 3, False),
             notoj.Matched("fud", "food", 1, True)])
        self.assertEqual([text[o:o + n] for o, n, _ in spans],
                         ["cat", "~food"])

    def test_format_characters_are_all_single_width(self):
        # Regression: "×" for the count and "≈" for the mark are East-Asian
        # Ambiguous — disp_width says two columns, the terminal draws one, and
        # every term after the first gets recolored a column out of place.
        text, _ = notoj.match_summary_text(
            [notoj.Matched("a", "a", 1, True),
             notoj.Matched("b", "b", 0, False)])
        self.assertEqual(notoj.disp_width(text), len(text))

    def test_empty(self):
        self.assertEqual(notoj.match_summary_text([]), ("", []))


class TestTermFilter(unittest.TestCase):
    """Tab narrows which query term n/N steps through, without touching the
    result list — the thing retyping the query can't do."""

    TOKENS = ["cat", "food", "bowl"]

    def test_all_terms_by_default(self):
        self.assertIsNone(notoj.active_term({}, self.TOKENS))
        self.assertIsNone(notoj.active_term({"qf": -1}, self.TOKENS))

    def test_cycle_walks_all_then_each_then_all(self):
        st = {}
        seen = []
        for _ in range(5):
            notoj.cycle_term(st, self.TOKENS)
            seen.append(notoj.active_term(st, self.TOKENS))
        self.assertEqual(seen, ["cat", "food", "bowl", None, "cat"])

    def test_shift_tab_walks_back(self):
        st = {}
        notoj.cycle_term(st, self.TOKENS, -1)
        self.assertEqual(notoj.active_term(st, self.TOKENS), "bowl")

    def test_single_term_query_has_nothing_to_cycle(self):
        st = {}
        self.assertFalse(notoj.cycle_term(st, ["cat"]))
        self.assertIsNone(notoj.active_term(st, ["cat"]))

    def test_a_stale_index_reads_as_all(self):
        # The filter outlives the keystroke that set it; a shorter query must
        # not inherit it.
        self.assertIsNone(notoj.active_term({"qf": 2}, ["cat"]))

    def test_narrowing_narrows_the_tokens_everywhere(self):
        n = make_note(title="cat food", content="a bowl of food")
        st = {"qf": 1}
        self.assertEqual(notoj.highlight_tokens(n, self.TOKENS, st), ["food"])
        self.assertEqual(notoj.highlight_tokens(n, self.TOKENS, {}),
                         self.TOKENS)

    def test_corrections_are_worked_out_against_the_whole_query(self):
        # "syncthing" is only a near-miss of "syncthign"; narrowing to it must
        # still offer the same correction, and narrowing away must drop it.
        n = make_note(title="Syncthing setup", content="x")
        toks = ["syncthign", "setup"]
        self.assertEqual(notoj.highlight_tokens(n, toks, {"qf": 0}),
                         ["syncthign", "syncthing"])
        self.assertEqual(notoj.highlight_tokens(n, toks, {"qf": 1}), ["setup"])


class TestTabAndVimScopeConfig(unittest.TestCase):
    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    def test_vim_scope_defaults_to_the_narrowed_term(self):
        self.assertEqual(notoj.vim_search_scope(), "term")

    def test_vim_scope_query(self):
        notoj._config_cache = {"vim_search_scope": "query"}
        self.assertEqual(notoj.vim_search_scope(), "query")

    def test_vim_scope_junk_falls_back(self):
        notoj._config_cache = {"vim_search_scope": "sideways"}
        self.assertEqual(notoj.vim_search_scope(), "term")

    def test_tab_in_search_in_tag_view_defaults_to_tags(self):
        self.assertFalse(notoj.tab_cycles_terms_in_tag_view())

    def test_tab_in_search_in_tag_view_terms(self):
        notoj._config_cache = {"tab_in_search_in_tag_view": "terms"}
        self.assertTrue(notoj.tab_cycles_terms_in_tag_view())

    def test_at_pat_positions_by_a_narrower_pattern(self):
        # vim_search_scope=query: @/ keeps the whole query so everything stays
        # highlighted, while the cursor is placed by the one term.
        args = notoj._vim_position_args(False, False, r"\c\Vcat\|food",
                                        at=(4, 1), at_pat=r"\c\Vfood")
        jump = args[-1]
        self.assertIn(r"search('\c\Vfood', 'cW')", jump)
        self.assertNotIn("search(@/", jump)

    def test_without_at_pat_it_positions_by_the_register(self):
        args = notoj._vim_position_args(False, False, r"\c\Vcat", at=(4, 0))
        self.assertIn("search(@/, 'cW')", args[-1])


class TestHiSpec(unittest.TestCase):
    def test_focus_beats_fuzzy_beats_plain(self):
        hi = notoj.Hi(["a", "bb"], attr=1, fuzzy=frozenset(["bb"]),
                      fuzzy_attr=2, focus=1, focus_attr=4)
        self.assertEqual(hi.attr_for(0, "a"), 1)      # plain
        self.assertEqual(hi.attr_for(2, "bb"), 2)     # approximate
        self.assertEqual(hi.attr_for(1, "bb"), 4)     # in focus, whatever it is

    def test_at_moves_the_focus(self):
        hi = notoj.Hi(["a"], attr=1, focus=None, focus_attr=4)
        self.assertEqual(hi.at(0).attr_for(0, "a"), 4)
        self.assertEqual(hi.at(None).attr_for(0, "a"), 1)


class TestMatchSpans(unittest.TestCase):
    def test_leftmost_first_and_case_insensitive(self):
        self.assertEqual(notoj.match_spans("a Foo b foo", ["foo"]),
                         [(2, 5, "foo"), (8, 11, "foo")])

    def test_multiple_tokens_interleave_in_reading_order(self):
        # Each span carries the token that produced it, so a caller can tell a
        # literal hit from an approximate one.
        self.assertEqual(notoj.match_spans("bar foo bar", ["foo", "bar"]),
                         [(0, 3, "bar"), (4, 7, "foo"), (8, 11, "bar")])

    def test_non_overlapping(self):
        # "aa" in "aaa" matches once; the scan resumes past the first hit
        # rather than sliding one character, so the count can't run away.
        self.assertEqual(notoj.match_spans("aaa", ["aa"]), [(0, 2, "aa")])

    def test_no_tokens_or_no_text(self):
        self.assertEqual(notoj.match_spans("abc", []), [])
        self.assertEqual(notoj.match_spans("", ["a"]), [])

    def test_a_tag_term_paints_the_tags_and_nothing_else(self):
        # #work answers for the note's tags, so marking the word in the body
        # would claim a match the search never made.
        toks = notoj.parse_query("#work")
        self.assertEqual(notoj.match_spans("work notes", toks, notoj.FIELD_BODY), [])
        self.assertEqual(notoj.match_spans("work notes", toks, notoj.FIELD_TITLE), [])
        self.assertEqual(notoj.match_spans("#work", toks, notoj.FIELD_TAGS),
                         [(1, 5, "work")])

    def test_a_plain_term_still_paints_every_field(self):
        toks = notoj.parse_query("work")
        for field in (notoj.FIELD_BODY, notoj.FIELD_TITLE, notoj.FIELD_TAGS):
            with self.subTest(field=field):
                self.assertEqual(notoj.match_spans("work", toks, field),
                                 [(0, 4, "work")])

    def test_a_plain_term_beside_a_tag_term_is_unaffected(self):
        # Scoping one term must not narrow the others.
        toks = notoj.parse_query("#work hummus")
        self.assertEqual(notoj.match_spans("hummus work", toks, notoj.FIELD_BODY),
                         [(0, 6, "hummus")])

    def test_field_defaults_to_body(self):
        toks = notoj.parse_query("#work")
        self.assertEqual(notoj.match_spans("work", toks), [])

    def test_hi_carries_the_field_to_the_renderer(self):
        # The renderers paint through Hi, so the scope has to travel on it —
        # a renderer that filtered on its own would drift from what n/N counts.
        note = make_note(title="t", content="x", tags=["work"])
        toks = notoj.parse_query("#work")
        self.assertEqual(notoj.hi_for(note, toks, 0).field, notoj.FIELD_BODY)
        self.assertEqual(
            notoj.hi_for(note, toks, 0, field=notoj.FIELD_TAGS).field,
            notoj.FIELD_TAGS)
        # ...and survives the focus move the preview does per row.
        self.assertEqual(
            notoj.hi_for(note, toks, 0, field=notoj.FIELD_TAGS).at(2).field,
            notoj.FIELD_TAGS)


class TestPreviewMatchList(unittest.TestCase):
    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    def rows(self, text, width=40):
        return notoj.preview_source_rows(text, width)

    def test_rows_and_ordinals_in_reading_order(self):
        text = "foo bar\nbaz\nfoo foo"
        self.assertEqual(
            notoj.preview_match_list(self.rows(text), ["foo"], False),
            [notoj.Match(0, 0, 0, 0, None), notoj.Match(2, 0, 2, 0, None),
             notoj.Match(2, 1, 2, 1, None)])

    def test_logical_text_is_what_the_drawing_paints(self):
        # The match list counts hits on _md_logical; the pane paints
        # _md_runs. If the two ever disagree, the count and n/N drift
        # away from what is on screen — so they must agree character for
        # character, unwrapped and wrapped alike.
        lines = ["**bold** and `code` and *it* and ~~struck~~ and plain",
                 "## a heading",
                 "- **a bullet whose bold lead is long enough to wrap** tail",
                 "a lone * and a lone ` neither of which pairs",
                 "no markup at all on this line"]
        for line in lines:
            self.assertEqual(
                notoj._md_logical(line),
                "".join(e[0] for e in md_entries(line, 0)),
                "logical text diverged from the drawing for %r" % line)
        for width in (12, 20, 30):
            for line in lines:
                rows = [(r[0], r[1])
                        for r in notoj.wrap_preview_rows([line], width)]
                states = notoj.row_md_states(rows)
                for i, (row, _src) in enumerate(rows):
                    self.assertEqual(
                        notoj._md_logical(row, states[i]),
                        "".join(e[0] for e in
                                md_entries(row, 0, states[i])),
                        "logical text diverged at width %d on %r"
                        % (width, row))

    def test_wrapped_line_keeps_one_source_line(self):
        # Two rows on screen, one source line: the source ordinals run 0,1 —
        # they're what Vim is told to step over, and Vim doesn't wrap.
        notoj._config_cache = {"preview_wrap": "true"}
        got = notoj.preview_match_list(self.rows("foo aaaa foo", 8),
                                       ["foo"], False)
        self.assertEqual([m.row for m in got], [0, 1])      # two screen rows
        self.assertEqual([(m.src, m.src_ord) for m in got], [(0, 0), (0, 1)])

    def test_markdown_matches_the_stripped_text(self):
        # The marker characters aren't on screen, so a hit spanning them is not
        # a hit the reader can see: "**fo**o" reads as "foo".
        self.assertEqual(
            notoj.preview_match_list(self.rows("**fo**o"), ["foo"], True),
            [notoj.Match(0, 0, 0, 0, None)])
        self.assertEqual(
            notoj.preview_match_list(self.rows("**fo**o"), ["foo"], False), [])

    def test_heading_hit_is_found(self):
        self.assertEqual(
            notoj.preview_match_list(self.rows("# Foo notes"), ["foo"], True),
            [notoj.Match(0, 0, 0, 0, None)])

    def test_no_query_no_matches(self):
        self.assertEqual(
            notoj.preview_match_list(self.rows("foo"), [], True), [])

    def test_tag_row_is_matched_literally_and_names_its_tag(self):
        # src None marks the row as not being in the note's *body*; the tag
        # name is what locates it in the frontmatter instead.
        rows = [("#notoj #notes", None)] + self.rows("body")
        got = notoj.preview_match_list(rows, ["notoj"], True)
        self.assertEqual(got, [notoj.Match(0, 0, None, 0, "notoj")])

    def test_tag_row_hit_on_the_second_tag_names_that_tag(self):
        rows = [("#alpha #notoj", None)]
        got = notoj.preview_match_list(rows, ["notoj"], True)
        self.assertEqual(got[0].tag, "notoj")

    def test_a_tag_term_is_counted_on_the_tag_row_only(self):
        # n/N must step through exactly the hits the panes paint: with #notoj
        # scoped to the tags, the word in the body is not one of them.
        rows = [("#notoj #notes", None)] + self.rows("notoj in the body")
        got = notoj.preview_match_list(rows, notoj.parse_query("#notoj"), True)
        self.assertEqual(got, [notoj.Match(0, 0, None, 0, "notoj")])

    def test_the_same_term_unscoped_is_counted_everywhere(self):
        rows = [("#notoj #notes", None)] + self.rows("notoj in the body")
        got = notoj.preview_match_list(rows, notoj.parse_query("notoj"), True)
        self.assertEqual([(m.row, m.tag) for m in got],
                         [(0, "notoj"), (1, None)])


class TestPreviewAlignTables(unittest.TestCase):
    """vim-table-mode's \\tr, drawn in the preview: pipe tables realign so
    every row's walls stand in the same columns — display-only."""

    def setUp(self):
        self._cache = notoj._config_cache
        self._rows = notoj._PREVIEW_ROWS.copy()
        notoj._config_cache = {}
        notoj._PREVIEW_ROWS.clear()

    def tearDown(self):
        notoj._config_cache = self._cache
        notoj._PREVIEW_ROWS.clear()
        notoj._PREVIEW_ROWS.update(self._rows)

    def align(self, text, **cfg):
        notoj._config_cache = {k: v for k, v in cfg.items()}
        return notoj.align_table_lines(text.split("\n"), True)

    def test_ragged_rows_pad_to_the_widest_cell(self):
        got = self.align("| a | bb |\n| ccc | d |")
        self.assertEqual(got, ["| a   | bb |", "| ccc | d  |"])

    def test_delimiter_rebuilds_to_the_column_width_keeping_colons(self):
        got = self.align("| Name | Age |\n|---|:-:|\n| Bob | 7 |")
        self.assertEqual(got, ["| Name | Age |",
                               "| ---- | :-: |",
                               "| Bob  | 7   |"])

    def test_delimiter_never_shrinks_below_what_was_written(self):
        # A short header leaves the column narrower than |---|; the wall row
        # keeps its length rather than collapsing to | - |.
        got = self.align("| A |\n|---|\n| B |")
        self.assertEqual(got, ["| A |", "| --- |", "| B |"])

    def test_leading_indent_survives(self):
        got = self.align("text\n\n  | a | bbb |\n  | cc | b |")
        self.assertEqual(got, ["text", "",
                               "  | a  | bbb |", "  | cc | b   |"])

    def test_lone_pipe_line_and_plain_text_are_untouched(self):
        text = "intro\n| a | b |\noutro"
        self.assertEqual(self.align(text), text.split("\n"))

    def test_ragged_column_counts_keep_their_own_cells(self):
        got = self.align("| a | bb |\n| ccc |")
        self.assertEqual(got, ["| a   | bb |", "| ccc |"])

    def test_escaped_pipe_stays_one_cell(self):
        got = self.align("| a \\| b | ccc |")
        self.assertEqual(got, ["| a \\| b | ccc |"])

    def test_wide_glyphs_count_two_columns(self):
        got = self.align("| 幅 | x |\n| a | yy |")
        self.assertEqual(got, ["| 幅 | x  |", "| a  | yy |"])

    def test_emphasis_markers_do_not_widen_a_column(self):
        # **ab** draws as ab; padding measures what paints, so the walls of
        # both rows land on the same columns.
        got = self.align("**ab**\n\n| **ab** | cdef |\n| x | y |")
        self.assertEqual(got, ["**ab**", "",
                               "| **ab** | cdef |", "| x  | y    |"])

    def test_all_dash_block_is_not_a_table(self):
        text = "|---|\n|--|"
        self.assertEqual(self.align(text), text.split("\n"))

    def test_config_off_leaves_tables_ragged(self):
        notoj._config_cache = {"preview_align_tables": "false"}
        rows = notoj.preview_source_rows("| a | bb |\n| ccc | d |", 40)
        self.assertEqual([r[0] for r in rows],
                         ["| a | bb |", "| ccc | d |"])

    def test_preview_rows_carry_realigned_lines_with_source_intact(self):
        rows = notoj.preview_source_rows("head\n| a | bb |\n| ccc | d |", 40)
        self.assertEqual([r[0] for r in rows],
                         ["head", "| a   | bb |", "| ccc | d  |"])
        self.assertEqual([r[1] for r in rows], [0, 1, 2])

    def test_render_markdown_off_measures_raw_text(self):
        # Without markdown rendering the markers themselves draw, so they
        # count toward the width again.
        notoj._config_cache = {"render_markdown": "false"}
        lines = notoj.align_table_lines(["| **ab** | x |", "| y | zz |"], False)
        self.assertEqual(lines, ["| **ab** | x  |", "| y      | zz |"])


class TestPreviewTagRow(unittest.TestCase):
    """Tags live in the frontmatter, never in `content` — so a note that
    ranked purely on a tag needs the pane to say so."""

    def setUp(self):
        self._cache = notoj._config_cache
        self._freq = notoj.TAG_FREQ
        notoj._config_cache = {}
        notoj.TAG_FREQ = {}
        self.note = make_note(title="Welcome to Nottingham", content="body",
                              tags=["notoj", "travel"])

    def tearDown(self):
        notoj._config_cache = self._cache
        notoj.TAG_FREQ = self._freq

    def row(self, tokens, state=None):
        return notoj.preview_tag_row(self.note, tokens, state or {})

    def test_shown_when_a_tag_matches(self):
        self.assertIn("#notoj", self.row(["notoj"]))

    def test_not_shown_when_nothing_matches_the_tags(self):
        self.assertIsNone(self.row(["body"]))

    def test_not_shown_without_a_query(self):
        self.assertIsNone(self.row([]))

    def test_not_shown_for_an_untagged_note(self):
        self.note = make_note(title="t", content="notoj", tags=[])
        self.assertIsNone(self.row(["notoj"]))

    def test_default_is_always(self):
        # Shipped default: the row shows regardless of how wide the list is.
        self.assertIsNotNone(self.row(["notoj"], {"_tags_col_shown": True}))

    def test_narrow_defers_to_the_visible_tags_column(self):
        notoj._config_cache = {"preview_tags": "narrow"}
        self.assertIsNone(self.row(["notoj"], {"_tags_col_shown": True}))
        self.assertIsNotNone(self.row(["notoj"], {"_tags_col_shown": False}))

    def test_never(self):
        notoj._config_cache = {"preview_tags": "never"}
        self.assertIsNone(self.row(["notoj"], {"_tags_col_shown": False}))

    def test_rows_prepend_it_with_no_source_line(self):
        rows = notoj.preview_rows(self.note, ["notoj"], 40, {})
        self.assertEqual(rows[0][1], None)
        self.assertIn("#notoj", rows[0][0])
        self.assertEqual(rows[1], ("body", 0))

    def test_rows_without_a_tag_hit_are_the_body_alone(self):
        self.assertEqual(notoj.preview_rows(self.note, ["body"], 40, {}),
                         [("body", 0)])

    def test_column_matches_name_their_tag_and_have_no_row(self):
        # row None = "not in the preview pane"; the focus band goes on the
        # list's tags column instead.
        got = notoj.column_tag_matches(self.note, ["notoj"])
        self.assertEqual(got, [notoj.Match(None, 0, None, None, "notoj")])

    def test_column_matches_none_without_a_hit(self):
        self.assertEqual(notoj.column_tag_matches(self.note, ["zzz"]), [])

    def test_tag_hit_is_navigable_from_the_column_alone(self):
        # preview_tags=narrow + a visible tags column: the pane has no tag row,
        # but n/N must still be able to step onto the tag.
        notoj._config_cache = {"preview_tags": "narrow"}
        st = {"p_scroll": 0, "_tags_col_shown": True, "q": "notoj"}
        ms = notoj.sync_preview_matches(st, self.note, ["notoj"], 100, 12)
        self.assertEqual([m.tag for m in ms], ["notoj"])
        self.assertIsNone(ms[0].row)
        self.assertEqual(st["p_scroll"], 0)       # nothing in the pane to reveal

    def test_tag_hit_is_not_doubled_when_the_pane_shows_it(self):
        notoj._config_cache = {"preview_tags": "always"}
        st = {"p_scroll": 0, "_tags_col_shown": True, "q": "notoj"}
        ms = notoj.sync_preview_matches(st, self.note, ["notoj"], 100, 12)
        self.assertEqual([(m.row, m.tag) for m in ms], [(0, "notoj")])


class TestPreviewMatchNavigation(unittest.TestCase):
    """n/N stepping and the open-on-first-match snap."""

    W, H = 100, 12          # pane height is H - 2 = 10 rows

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {"render_markdown": "false", "preview_wrap": "false"}
        # One match on row 0 and one far below the fold, so the scroll is
        # forced to move for the second.
        body = "\n".join(["foo"] + ["x"] * 30 + ["foo"])
        self.note = {"path": "/n/a.md", "content": body}
        self.state = {"p_scroll": 0}

    def tearDown(self):
        notoj._config_cache = self._cache

    def sync(self):
        return notoj.sync_preview_matches(self.state, self.note, ["foo"],
                                          self.W, self.H)

    def test_first_match_is_focused(self):
        self.assertEqual(len(self.sync()), 2)
        self.assertEqual(self.state["m_idx"], 0)
        self.assertEqual(notoj.focused_match(self.state)[:2], (0, 0))

    def test_opens_scrolled_to_the_first_match(self):
        self.state["p_scroll"] = 99
        deep = {"path": "/n/b.md", "content": "\n".join(["x"] * 20 + ["foo"])}
        self.note = deep
        self.sync()
        # Row 20, wanting one line of context above it — but the pane stops at
        # the end of the note, so it clamps to the last screenful.
        self.assertEqual(self.state["p_scroll"], 11)

    def test_n_steps_forward_and_scrolls(self):
        self.sync()
        self.assertTrue(notoj.match_step(self.state, self.note, ["foo"],
                                         self.W, self.H, 1))
        self.assertEqual(self.state["m_idx"], 1)
        self.assertEqual(notoj.focused_match(self.state)[:2], (31, 0))
        self.assertEqual(self.state["p_scroll"], 22)   # clamped to the last page

    def test_n_wraps_back_to_the_first(self):
        self.sync()
        for _ in range(2):
            notoj.match_step(self.state, self.note, ["foo"], self.W, self.H, 1)
        self.assertEqual(self.state["m_idx"], 0)
        self.assertEqual(self.state["p_scroll"], 0)

    def test_N_wraps_backwards_from_the_first(self):
        self.sync()
        notoj.match_step(self.state, self.note, ["foo"], self.W, self.H, -1)
        self.assertEqual(self.state["m_idx"], 1)

    def test_no_matches_is_declined(self):
        self.assertFalse(notoj.match_step(self.state, self.note, ["zzz"],
                                          self.W, self.H, 1))

    def test_no_note_is_declined(self):
        self.assertFalse(notoj.match_step(self.state, None, ["foo"],
                                          self.W, self.H, 1))

    def test_paging_does_not_snap_back(self):
        # p_scroll is not part of the cache key, so a PgDn survives the next
        # frame's sync — only a new note or query re-snaps the pane.
        self.sync()
        self.state["p_scroll"] = 5
        self.sync()
        self.assertEqual(self.state["p_scroll"], 5)

    def test_changing_the_query_re_snaps(self):
        self.sync()
        self.state["p_scroll"] = 5
        notoj.sync_preview_matches(self.state, self.note, ["x"],
                                   self.W, self.H)
        self.assertEqual(self.state["m_idx"], 0)
        # The first "x" is row 1, above the scrolled-to line — back up to it.
        self.assertEqual(self.state["p_scroll"], 0)


class TestLaunch(unittest.TestCase):
    def setUp(self):
        notoj.launch.missing = None

    def test_success_returns_true_and_clears_nothing(self):
        self.assertTrue(notoj.launch(["true"]))
        self.assertIsNone(notoj.launch.missing)

    def test_missing_program_returns_false_and_records_name(self):
        self.assertFalse(notoj.launch(["notoj-no-such-editor-xyz"]))
        self.assertIn("notoj-no-such-editor-xyz", notoj.launch.missing)

    def test_drag_motion_is_requested_after_curses_resumes(self):
        # The terminal keeps the last tracking mode asked for, and curses
        # re-sends click-only 1000 when it resumes. Drag motion (1002) must
        # come after that, or select-to-copy lights one cell after any edit.
        # Also on a missing editor, since suspend_curses turned 1002 off.
        for cmd in (["true"], ["notoj-no-such-editor-xyz"]):
            order = []
            with unittest.mock.patch.object(
                    notoj.curses, "doupdate", lambda: order.append("resume")), \
                 unittest.mock.patch.object(
                     notoj, "_drag_motion", lambda on: order.append(("drag", on))):
                notoj.launch(cmd)
            self.assertEqual(order, ["resume", ("drag", True)], cmd)

    def test_title_is_put_back_after_the_child(self):
        # Vim with 'title' renames the window. Paths into Vim other than
        # opening a note (vimdiff from H or g h, conflicts, an abandoned new
        # note) don't change the selection, so launch() restores the title.
        saved = notoj.set_term_title.last
        self.addCleanup(setattr, notoj.set_term_title, "last", saved)
        for cmd in (["true"], ["notoj-no-such-editor-xyz"]):
            written = []
            with unittest.mock.patch.object(notoj.sys, "stdout") as out:
                out.write.side_effect = written.append
                notoj.set_term_title("notoj: A")
                written.clear()
                notoj.launch(cmd)
            self.assertIn(notoj._title_seq("notoj: A"), written, cmd)

    def test_nonzero_exit_is_not_a_launch_failure(self):
        # The program ran (exit 1); that's the editor's business, not a missing
        # binary — launch reports success so no false "can't launch" message.
        self.assertTrue(notoj.launch(["false"]))
        self.assertIsNone(notoj.launch.missing)


class TestParseSpan(unittest.TestCase):
    def test_units(self):
        self.assertEqual(notoj.parse_span("1h"), 3600)
        self.assertEqual(notoj.parse_span("12h"), 12 * 3600)
        self.assertEqual(notoj.parse_span("1d"), 86400)
        self.assertEqual(notoj.parse_span("1w"), 7 * 86400)
        self.assertEqual(notoj.parse_span("1mo"), 30 * 86400)
        self.assertEqual(notoj.parse_span("1y"), 365 * 86400)

    def test_spellings_and_whitespace(self):
        self.assertEqual(notoj.parse_span(" 3 days "), 3 * 86400)
        self.assertEqual(notoj.parse_span("2weeks"), 14 * 86400)
        self.assertEqual(notoj.parse_span("6 hours"), 6 * 3600)

    def test_default_spans_all_parse_and_ascend(self):
        secs = [notoj.parse_span(t) for t in notoj.DATE_GRADIENT_SPANS.split(",")]
        self.assertNotIn(None, secs)
        self.assertEqual(secs, sorted(secs))
        # one more default color than there are edges (the "older" bucket)
        self.assertEqual(len(notoj.DATE_GRADIENT_COLORS.split(",")), len(secs) + 1)

    def test_bad_input(self):
        for bad in ("", "abc", "5", "1m", "h"):   # bare number / minutes / unitless
            self.assertIsNone(notoj.parse_span(bad))


class TestDateAttr(unittest.TestCase):
    def test_picks_bucket_by_age(self):
        # sentinel attrs so we can assert which bucket was chosen
        notoj._date_gradient = [(3600, "fresh"), (86400, "day"), (None, "old")]
        try:
            now = 1_000_000.0
            self.assertEqual(notoj.date_attr(now - 60, now), "fresh")     # 1 min
            self.assertEqual(notoj.date_attr(now - 7200, now), "day")     # 2 h
            self.assertEqual(notoj.date_attr(now - 200000, now), "old")   # >1 day
            self.assertEqual(notoj.date_attr(0, now), "old")             # undated
        finally:
            notoj._date_gradient = None

    def test_fallback_without_gradient(self):
        notoj._date_gradient = None
        now = 1_000_000.0
        self.assertEqual(notoj.date_attr(now - 60, now), curses_stub.color_pair(1))
        self.assertEqual(notoj.date_attr(now - 99999, now), curses_stub.color_pair(2))


class TestSingleReadLoadPath(unittest.TestCase):
    """load() reads each note once and hands the text down. These guard the
    seams that created: a fast path that must agree with the slow one, and
    parsers that must actually use the text they are given."""

    NOTE = ("---\nid: abc\ncreated: 2013-10-08T13:08:43Z\n"
            "modified: 2020-02-29T00:00:00Z\ntitle: T\ntags: []\n---\n\nBody\n")

    def test_iso_fast_path_agrees_with_strptime(self):
        # The shapes the fast path claims, including a leap day and the epoch.
        for stamp in ("2013-10-08T13:08:43Z", "2020-02-29T00:00:00Z",
                      "1970-01-01T00:00:00Z", "2026-12-31T23:59:59Z"):
            expected = datetime.strptime(
                stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            self.assertEqual(notoj.iso_to_ts(stamp), expected, stamp)

    def test_iso_rejects_lookalikes_of_the_right_length(self):
        # 20 characters but not the shape: must not be misread as a date.
        for stamp in ("2013-10-08T13:08:43X", "2013/10/08T13:08:43Z",
                      "20xx-10-08T13:08:43Z"):
            self.assertEqual(notoj.iso_to_ts(stamp), 0.0, stamp)

    def test_load_md_given_text_matches_reading_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.NOTE)
            self.assertEqual(notoj.load_md(path), notoj.load_md(path, self.NOTE))

    def test_load_md_uses_the_text_it_is_given(self):
        # If the parameter were ignored this would return the file's title.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.NOTE)
            handed = self.NOTE.replace("Body", "Handed in")
            self.assertEqual(notoj.load_md(path, handed)["content"].strip(),
                             "Handed in")

    def test_read_note_text_normalizes_bom_and_crlf(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.md")
            with open(path, "wb") as f:
                f.write("\ufeff---\r\nid: a\r\n---\r\n\r\nBody\r\n".encode("utf-8"))
            text = notoj.read_note_text(path)
            self.assertFalse(text.startswith("\ufeff"))
            self.assertNotIn("\r", text)

    def test_read_note_text_returns_none_when_unreadable(self):
        self.assertIsNone(notoj.read_note_text("/nonexistent/nope.md"))

    def test_sync_hashtags_uses_the_text_it_is_given(self):
        # The file on disk has no inline tag; the text handed in does. The tag
        # from the text is the one that must be adopted.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.NOTE)
            self.assertTrue(
                notoj.sync_hashtags(path, self.NOTE.replace("Body", "Body #fromtext")))
            self.assertIn("fromtext", notoj.load_md(path)["tags"])

    def test_ensure_canonical_returns_text_rewritten_or_not(self):
        with tempfile.TemporaryDirectory() as d:
            clean = os.path.join(d, "clean.md")
            with open(clean, "w", encoding="utf-8") as f:
                f.write(self.NOTE)
            mtime = os.path.getmtime(clean)
            # Already clean: the text comes back (load() needs no second
            # read) and the file is untouched.
            self.assertEqual(notoj.ensure_canonical(clean), self.NOTE)
            self.assertEqual(os.path.getmtime(clean), mtime)

            latin = os.path.join(d, "latin.md")
            with open(latin, "wb") as f:
                f.write("caf\xe9\n".encode("latin-1"))
            self.assertIsNone(notoj.ensure_canonical(latin))   # not UTF-8

            crlf = os.path.join(d, "crlf.md")
            with open(crlf, "wb") as f:
                f.write(self.NOTE.replace("\n", "\r\n").encode("utf-8"))
            returned = notoj.ensure_canonical(crlf)
            self.assertIsNotNone(returned)
            self.assertNotIn("\r", returned)
            with open(crlf, encoding="utf-8") as f:      # and it matches disk
                self.assertEqual(returned, f.read())


# ---------------------------------------------------------------------------
# Background commit-count fetch (the h/H hint must never block the loop)
# ---------------------------------------------------------------------------

def _hist_state(path=None):
    """A minimal state dict with the keys the hist machinery touches."""
    return {"_hist_path": path, "_hist_count": 0, "_hist_dirty": False,
            "_hist_cache": {}, "_hist_fetching": None, "_hist_done": [],
            "_hist_gen": 0}


class TestCountNoteCommits(unittest.TestCase):
    def test_counts_hash_lines_from_git(self):
        saved = notoj.NOTES_DIR
        notoj.NOTES_DIR = "/vault"
        try:
            fake = unittest.mock.Mock(return_value=types.SimpleNamespace(
                stdout="abc123\ndef456\n\n"))
            with unittest.mock.patch.object(notoj.subprocess, "run", fake):
                self.assertEqual(notoj.count_note_commits("/vault/a.md"), 2)
            argv = fake.call_args[0][0]
            self.assertEqual(argv[-1], "a.md")          # path relative to vault
            self.assertIn("--follow", argv)
        finally:
            notoj.NOTES_DIR = saved

    def test_failure_counts_zero(self):
        with unittest.mock.patch.object(
                notoj.subprocess, "run",
                unittest.mock.Mock(side_effect=OSError("no git"))):
            state = _hist_state()
            notoj._hist_worker(state, "/vault/a.md", 0)
        self.assertEqual(state["_hist_done"], [("/vault/a.md", 0, 0)])


class TestOpenHistLast(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self._old = notoj.NOTES_DIR
        notoj.NOTES_DIR = self.d
        _git(self.d, "init", "-q")
        _git(self.d, "config", "user.name", "t")
        _git(self.d, "config", "user.email", "t@t")

    def tearDown(self):
        notoj.NOTES_DIR = self._old
        self.tmp.cleanup()

    def commit(self, name, text, msg):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            f.write(text)
        _git(self.d, "add", "-A")
        _git(self.d, "commit", "-q", "-m", msg)

    def test_two_versions_diffs_and_reports_success(self):
        self.commit("a.md", "a\n\none\n", "one")
        h1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.d,
                            capture_output=True, text=True).stdout.strip()
        self.commit("a.md", "a\n\ntwo\n", "two")
        opened = []
        with unittest.mock.patch.object(
                notoj, "open_vimdiff_at",
                lambda path, h, old: opened.append((path, h, old))):
            ok = notoj.open_hist_last({"path": os.path.join(self.d, "a.md")})
        self.assertTrue(ok)
        self.assertEqual(opened, [(os.path.join(self.d, "a.md"), h1, "a.md")])

    def test_single_version_reports_failure_without_opening(self):
        self.commit("a.md", "a\n", "one")
        with unittest.mock.patch.object(notoj, "open_vimdiff_at") as opened:
            self.assertFalse(notoj.open_hist_last(
                {"path": os.path.join(self.d, "a.md")}))
            opened.assert_not_called()

    def test_history_follows_a_retitle(self):
        # Every retitle renames the file. The commit before it holds the note
        # under its old name, so that is the name to show and diff against.
        self.commit("Old.md", "Old\n\nline a\nline b\nline c\n", "one")
        os.rename(os.path.join(self.d, "Old.md"), os.path.join(self.d, "New.md"))
        self.commit("New.md", "New\n\nline a\nline b\nline c\n", "retitle")
        new = os.path.join(self.d, "New.md")
        commits = notoj.get_note_commits(new)
        self.assertEqual([c["path"] for c in commits], ["New.md", "Old.md"])
        diff = notoj.get_diff_lines(new, commits[1]["hash"], commits[1]["path"])
        self.assertIn("-Old", diff)
        self.assertIn("+New", diff)
        self.assertNotIn("new file mode 100644", diff)
        shown = []
        with unittest.mock.patch.object(notoj, "launch", shown.append), \
             unittest.mock.patch.object(notoj, "suspend_curses", lambda: None):
            notoj.open_vimdiff_at(new, commits[1]["hash"], commits[1]["path"])
        self.assertEqual(len(shown), 1)   # git show found the old name


class TestHistViewLoading(unittest.TestCase):
    """H opens before the git log is in, and fills in when it arrives."""

    COMMITS = [{"hash": "h1", "ts": 0.0, "msg": "edit: newest", "path": "a.md"},
               {"hash": "h0", "ts": 0.0, "msg": "add: oldest", "path": "a.md"}]

    class Screen:
        """Enough of a curses window for modal_list; `script` is called for
        each getch with the text drawn since the last erase."""

        def __init__(self, script):
            self.script, self.text, self.reads = script, [], 0

        def erase(self):
            self.text = []

        def getmaxyx(self):
            return (24, 100)

        def addnstr(self, y, x, s, n, *attr):
            self.text.append(s[:n])

        def getch(self):
            time.sleep(0.01)
            self.reads += 1
            if self.reads > 500:
                raise AssertionError("the view never got where it was going")
            # Joined bare: a highlighted match is drawn in several pieces.
            return self.script("".join(self.text))

        def __getattr__(self, name):
            return lambda *a, **kw: None

    def run_view(self, log, script):
        size = os.terminal_size((100, 24))
        with unittest.mock.patch.object(notoj, "get_note_commits", log), \
             unittest.mock.patch.object(notoj, "get_diff_lines",
                                        lambda *a: ["+a new line"]), \
             unittest.mock.patch.object(notoj.os, "get_terminal_size",
                                        lambda *a: size), \
             unittest.mock.patch.object(notoj.curses, "ACS_VLINE", 0, create=True), \
             unittest.mock.patch.object(notoj.curses, "KEY_RESIZE", 410, create=True), \
             unittest.mock.patch.object(notoj.curses, "curs_set",
                                        lambda *a: None, create=True):
            notoj.hist_view(self.Screen(script), make_note("A", path="/v/a.md"))

    def test_a_slow_log_shows_loading_then_the_commits(self):
        gate, frames = threading.Event(), []
        self.addCleanup(gate.set)

        def log(path):
            gate.wait(10)
            return self.COMMITS

        def script(text):
            frames.append(text)
            if "loading history" in text:
                gate.set()
                return -1
            return ord("q")

        self.run_view(log, script)
        self.assertIn("loading history", frames[0])
        self.assertIn("edit: newest", frames[-1])
        self.assertIn("+a new line", frames[-1])

    def test_keys_work_while_it_loads(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        keys = [10, ord("j"), ord("q")]
        self.run_view(lambda path: gate.wait(10) and [],
                      lambda text: keys.pop(0))
        self.assertEqual(keys, [])           # Enter and j were harmless, q left
        self.assertFalse(gate.is_set())

    def test_a_filter_opened_while_loading_applies_to_the_commits(self):
        gate, frames = threading.Event(), []
        self.addCleanup(gate.set)
        keys = [ord("/"), ord("o"), ord("l")]
        leave = [27, -1, ord("q")]          # ESC clears the filter, q leaves
        filtered = []

        def script(text):
            frames.append(text)
            if keys:
                return keys.pop(0)
            gate.set()
            if "add: oldest" in text or leave != [27, -1, ord("q")]:
                filtered.append(text)
                return leave.pop(0)
            return -1

        self.run_view(lambda path: gate.wait(10) and self.COMMITS, script)
        self.assertIn("add: oldest", filtered[0])
        self.assertNotIn("edit: newest", filtered[0])

    def test_no_history_opens_nothing(self):
        def script(text):
            self.fail("the view opened")
        self.run_view(lambda path: [], script)


class TestHistLaunch(unittest.TestCase):
    def test_noop_when_not_dirty(self):
        state = _hist_state("/vault/a.md")
        notoj._hist_launch(state)
        self.assertIsNone(state["_hist_fetching"])

    def test_serves_from_cache_without_a_thread(self):
        state = _hist_state("/vault/a.md")
        state["_hist_cache"]["/vault/a.md"] = 2
        state["_hist_dirty"] = True
        notoj._hist_launch(state)
        self.assertEqual(state["_hist_count"], 2)
        self.assertFalse(state["_hist_dirty"])
        self.assertIsNone(state["_hist_fetching"])

    def test_one_flight_at_a_time(self):
        # While one fetch is in flight another may be pending: it stays dirty
        # and launches on a later idle tick, after the slot frees.
        state = _hist_state("/vault/a.md")
        state["_hist_dirty"] = True
        state["_hist_fetching"] = ("/vault/other.md", 0)
        notoj._hist_launch(state)
        self.assertTrue(state["_hist_dirty"])
        self.assertEqual(state["_hist_fetching"], ("/vault/other.md", 0))

    def test_launches_a_background_fetch(self):
        state = _hist_state("/vault/a.md")
        state["_hist_dirty"] = True
        with unittest.mock.patch.object(notoj, "count_note_commits",
                                        unittest.mock.Mock(return_value=3)) as m:
            notoj._hist_launch(state)
            self.assertEqual(state["_hist_fetching"], ("/vault/a.md", 0))
            deadline = time.monotonic() + 5
            while state["_hist_fetching"] is not None and \
                    time.monotonic() < deadline:
                time.sleep(0.005)
            notoj._hist_harvest(state)
        m.assert_called_once_with("/vault/a.md")
        self.assertEqual(state["_hist_cache"]["/vault/a.md"], 3)
        self.assertEqual(state["_hist_count"], 3)


class TestHistHarvest(unittest.TestCase):
    def test_updates_count_only_for_the_current_note(self):
        state = _hist_state("/vault/still-here.md")
        state["_hist_cache"]["/vault/moved-on.md"] = None   # prove overwrite
        state["_hist_done"].append(("/vault/moved-on.md", 0, 4))
        notoj._hist_harvest(state)
        self.assertEqual(state["_hist_count"], 0)
        self.assertEqual(state["_hist_cache"]["/vault/moved-on.md"], 4)

    def test_fills_cache_and_footer_for_the_current_note(self):
        state = _hist_state("/vault/a.md")
        state["_hist_fetching"] = ("/vault/a.md", 0)
        state["_hist_done"].append(("/vault/a.md", 0, 2))
        notoj._hist_harvest(state)
        self.assertEqual(state["_hist_cache"]["/vault/a.md"], 2)
        self.assertEqual(state["_hist_count"], 2)
        self.assertIsNone(state["_hist_fetching"])
        self.assertEqual(state["_hist_done"], [])

    def test_drops_results_stale_to_a_cache_clear(self):
        # refresh_notes bumps _hist_gen when it clears the cache; a count for
        # an older generation says nothing about the note's present history.
        state = _hist_state("/vault/a.md")
        state["_hist_gen"] = 1
        state["_hist_fetching"] = ("/vault/a.md", 0)
        state["_hist_done"].append(("/vault/a.md", 0, 2))
        notoj._hist_harvest(state)
        self.assertNotIn("/vault/a.md", state["_hist_cache"])
        self.assertEqual(state["_hist_count"], 0)
        self.assertIsNone(state["_hist_fetching"])   # slot freed either way


# ---------------------------------------------------------------------------
# wrap_to_width stays linear: re-measuring every candidate prefix per word
# made one huge line cost seconds (and scrolling meant wrapping those lines)
# ---------------------------------------------------------------------------

class TestWrapToWidthSpeed(unittest.TestCase):
    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    REF = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do "
           "eiusmod tempor incididunt ut labore")

    def _reference(self, line, width):
        """The pre-optimization algorithm, kept honest here so the fast one
        can be diffed against it row for row."""
        indent = line[:len(line) - len(line.lstrip())]
        avail = width - notoj.disp_width(indent)
        if avail < 1:
            indent, avail = "", width
        rows, cur = [], ""
        for word in line[len(indent):].split(" "):
            cand = word if not cur else cur + " " + word
            if notoj.disp_width(cand) <= avail:
                cur = cand
                continue
            if cur:
                rows.append(cur)
                cur = ""
            while notoj.disp_width(word) > avail:
                head = notoj.clip_to_width(word, avail)
                if not head:
                    break
                rows.append(head)
                word = word[len(head):]
            cur = word
        rows.append(cur)
        return [indent + r for r in rows]

    def test_matches_the_reference_on_assorted_lines(self):
        cases = [
            "",
            "short",
            "   indented words stay indented across rows",
            "a  double   space run",
            "trailing space ",
            "supercalifragilisticexpialidocious" * 5,
            "mixed ascii and wide glyphs → ✓ ✓ and اَلْعَرَبِيَّة",
            "curly “quotes” and em—dashes " * 40,
            "\ttab\tseparated\twords after an indent",
        ]
        for line in cases:
            for width in (10, 39, 60, 200):
                self.assertEqual(notoj.wrap_to_width(line, width),
                                 self._reference(line, width),
                                 "line=%r width=%d" % (line[:40], width))

    def test_quadrupling_a_line_does_not_square_the_cost(self):
        # Non-ASCII forces per-character measuring; under the old prefix
        # re-measuring, 4x the text cost ~16x the time. Linear costs stay
        # near 4x, so anything past that means it went quadratic again.
        base = " ".join("wörld-%d" % i for i in range(3000))
        t0 = time.perf_counter()
        notoj.wrap_to_width(base, 60)
        small = time.perf_counter() - t0
        t0 = time.perf_counter()
        notoj.wrap_to_width(base * 4 + " tail", 60)
        big = time.perf_counter() - t0
        self.assertLess(big, max(small * 12, 0.05),
                        "wrap cost grew superlinearly with line length")


class TestWrapKeepsCodeSpansIntact(unittest.TestCase):
    """A wrap may split an inline backtick code span across rows, but the
    preview pairs backticks over the whole source line (row_md_states →
    _md_runs), so every row of a split span still paints as code and
    the prose between two spans never turns up in reverse video — while a
    backtick that never finds a partner stays literal text."""

    def test_long_path_span_and_prose_between_two_spans(self):
        # The exact note that surfaced the bug: a long file-path span followed
        # by an "Original filename:" span. At no wrap width may the prose
        # between them end up inside a code run, and the long span — which
        # straddles rows — must still render as code on every one of its rows.
        line = ("Scan filed as `inputs/Tantes Jeanine et Bernadette/1983 Sciamsi "
                "Charlotte final illness and death - circular letters by Jeanine & "
                "Bernadette (26 Feb & 27 Nov 1983).pdf`. Original filename: "
                "`Stories about Maman`.")
        base = curses_stub.color_pair(4)
        for width in (40, 60, 70, 80, 100, 120, 200):
            # Render the wrapped rows the way the preview does: threading the
            # in-code-span state across the rows of each source line.
            pairs = [(r[0], r[1]) for r in notoj.wrap_preview_rows([line], width)]
            states = notoj.row_md_states(pairs)
            all_runs = []
            for i, (row, src) in enumerate(pairs):
                runs, last, cur = [], None, ""
                for _log, draw, attr in md_entries(row, base, states[i]):
                    if attr != last:
                        if cur:
                            runs.append((last & curses_stub.A_REVERSE, cur))
                        cur = ""
                        last = attr
                    cur += draw
                if cur:
                    runs.append((last & curses_stub.A_REVERSE, cur))
                all_runs.append(runs)
            # The prose between the two spans must not be code.
            for runs in all_runs:
                for is_code, text in runs:
                    if is_code:
                        self.assertNotIn("Original filename", text,
                                         "prose rendered as code at width %d"
                                         % width)
            # The long path span's content must render as code on the rows it
            # occupies (it spans every wrap width in play).
            code_text = "".join(t for runs in all_runs
                                for is_code, t in runs if is_code)
            self.assertIn("inputs/Tantes Jeanine", code_text,
                          "long span not rendered as code at width %d" % width)
            self.assertIn("1983).pdf", code_text,
                          "long span tail not rendered as code at width %d"
                          % width)

    def _runs(self, line, base=0):
        """(is_code, text) runs for one complete line, as drawn."""
        runs, last, cur = [], None, ""
        for _log, draw, attr in md_entries(line, base):
            if attr != last:
                if cur:
                    runs.append((bool(last & curses_stub.A_REVERSE), cur))
                cur = ""
                last = attr
            cur += draw
        if cur:
            runs.append((bool(last & curses_stub.A_REVERSE), cur))
        return runs

    def test_unpaired_backtick_stays_literal(self):
        # A backtick with no partner on its source line is prose, not the
        # opener of a span that swallows the rest of the line. The vault has
        # 75 such lines; threading the state through every backtick regardless
        # of pairing used to paint all of them in reverse video.
        for line in ("press the ` key to continue",
                     "cost is 100` and rising"):
            self.assertEqual(self._runs(line), [(False, line)],
                             "lone backtick opened a span: %r" % line)
        # A paired span followed by a stray backtick: the span renders, the
        # tail after the stray one does not, and the stray one is still drawn.
        mixed = "a `real` span then a stray ` tail"
        runs = self._runs(mixed)
        self.assertIn((True, "real"), runs)
        for is_code, text in runs:
            if is_code:
                self.assertNotIn("tail", text)
        self.assertIn("`", "".join(t for _c, t in runs),
                      "literal backtick was eaten as a delimiter")

    def test_fence_line_is_not_a_code_run(self):
        # ``` fence markers are three backticks — an odd count, which the
        # toggle-per-backtick reading turned into a reverse-video run with the
        # backticks swallowed. 16 notes in the vault open fenced blocks.
        for fence in ("```", "```python", "~~~ not a fence ```"):
            for is_code, _text in self._runs(fence):
                self.assertFalse(is_code, "fence rendered as code: %r" % fence)
            self.assertEqual("".join(t for _c, t in self._runs(fence)), fence,
                             "fence backticks were eaten: %r" % fence)

    def test_empty_span_is_literal(self):
        # `` has nothing between its backticks, so the inline regex never
        # matched it; it must still draw as two literal backticks.
        self.assertEqual(self._runs("an empty span `` here"),
                         [(False, "an empty span `` here")])

    def test_emphasis_survives_a_code_span_inside_it(self):
        # Resolving code spans first must not cost the emphasis wrapped around
        # them: 114 lines in the vault are **bold with `code` inside**, and
        # they must render bold throughout, with the code span in reverse
        # video and neither the ** nor the backticks drawn as text.
        line = "- **`deploy.sh` deletes backups.** It uses `--delete`"
        entries = md_entries(line, 0)
        drawn = "".join(d for _l, d, _a in entries)
        self.assertNotIn("*", drawn, "bold markers drawn as text")
        self.assertNotIn("`", drawn, "code delimiters drawn as text")
        bold = "".join(l for l, _d, a in entries if a & curses_stub.A_BOLD)
        code = "".join(l for l, _d, a in entries if a & curses_stub.A_REVERSE)
        self.assertEqual(bold, "deploy.sh deletes backups.",
                         "bold lost across the code span it contains")
        self.assertEqual(code, "deploy.sh--delete")
        # The span inside the bold run carries both attributes at once.
        both = [l for l, _d, a in entries
                if a & curses_stub.A_BOLD and a & curses_stub.A_REVERSE]
        self.assertEqual("".join(both), "deploy.sh")

    def test_marker_inside_a_code_span_is_literal(self):
        # Code binds tighter than emphasis, so a marker character inside a
        # span is text and cannot open a run that eats the rest of the line.
        entries = md_entries("use `a * b` then plain", 0)
        self.assertEqual("".join(d for _l, d, _a in entries),
                         "use a * b then plain")
        for _l, _d, a in entries:
            self.assertFalse(a & curses_stub.A_BOLD)

    def test_states_scan_only_the_visible_window(self):
        # row_md_states widens to source-line boundaries and no further, so
        # the scroll hot path does not pay for the whole note on every frame.
        rows = [("row %d with a `span` in it" % i, i // 3) for i in range(5000)]
        states = notoj.row_md_states(rows, 3000, 3040)
        self.assertLess(len(states), 60,
                        "whole note scanned for a 40-row window")
        self.assertTrue(all(k in states for k in range(3000, 3040)),
                        "visible rows missing from the state map")
        # Windowed and full scans must agree wherever they overlap.
        full = notoj.row_md_states(rows)
        for k in range(3000, 3040):
            self.assertEqual(states[k], full[k])

    def _drawn(self, rows, mask=None):
        """(drawn text, text carrying `mask`) across wrapped `rows`, rendered
        the way the preview does — with the markup read over each whole
        source line."""
        states = notoj.row_md_states(rows)
        drawn, marked = "", ""
        for i, (row, _src) in enumerate(rows):
            for log, draw, attr in md_entries(row, 0, states[i]):
                drawn += draw
                if mask is not None and attr & mask:
                    marked += log
        return drawn, marked

    def test_span_split_across_rows_of_a_wrapped_line(self):
        # The wrap case the fix exists for, stated directly: an opener on one
        # row and its closer on a later row of the SAME source line still pair.
        _drawn, code = self._drawn([("start `open", 7), ("close` end", 7)],
                                   curses_stub.A_REVERSE)
        self.assertEqual(code, "openclose", "span did not flow to next row")
        # A new source line resets the state even if the prior one ended open.
        drawn, code = self._drawn([("start `unclosed", 7), ("next line", 8)],
                                  curses_stub.A_REVERSE)
        self.assertEqual(code, "", "unpaired backtick opened a span")
        self.assertIn("`", drawn, "literal backtick was eaten")


class TestWrapKeepsEmphasisIntact(unittest.TestCase):
    """Emphasis pairs over the whole source line too, not per wrapped row: a
    `**bold**` run whose opener and closer land on different rows renders bold
    across the split, instead of showing its asterisks as text and no bold at
    all."""

    _drawn = TestWrapKeepsCodeSpansIntact._drawn

    def test_bold_split_across_rows(self):
        # The note that surfaced it: a long **bold** lead sentence that wraps.
        line = ("**This note carries only what is still OWED — an action, an "
                "ask, a decision, a price, an address.** Findings do **not** "
                "belong here.")
        for width in (30, 45, 60, 72, 90, 120):
            rows = [(r[0], r[1])
                    for r in notoj.wrap_preview_rows([line], width)]
            drawn, bold = self._drawn(rows, curses_stub.A_BOLD)
            # The space a wrap consumes isn't drawn, so compare on the text
            # with whitespace stripped out.
            squeeze = lambda s: "".join(s.split())
            bold, drawn = squeeze(bold), squeeze(drawn)
            self.assertNotIn("*", drawn,
                             "bold markers drawn as text at width %d" % width)
            self.assertIn(squeeze("still OWED"), bold,
                          "head of the split run not bold at width %d" % width)
            self.assertIn(squeeze("a price, an address."), bold,
                          "tail of the split run not bold at width %d" % width)
            self.assertIn("not", bold)
            self.assertNotIn("Findings", bold,
                             "bold leaked past its closer at width %d" % width)

    def test_strike_split_across_rows(self):
        rows = [("~~a struck run that", 3), (" wraps here~~ and stops", 3)]
        states = notoj.row_md_states(rows)
        struck = "".join(
            log for i, (row, _s) in enumerate(rows)
            for log, draw, _a in md_entries(row, 0, states[i])
            if len(draw) > 1)
        self.assertEqual(struck, "a struck run that wraps here")

    def test_heading_wrapped_stays_a_heading(self):
        # A header owns its whole source line, continuation rows included: the
        # `#` markers are dropped and every row draws in the header attribute.
        rows = [("## A heading long enough", 4), (" that it wraps", 4)]
        drawn, header = self._drawn(rows, curses_stub.A_BOLD)
        self.assertEqual(drawn, "A heading long enough that it wraps")
        self.assertEqual(header, drawn,
                         "continuation row of a heading lost the header attr")

    def test_marker_that_never_pairs_stays_literal(self):
        # An asterisk with no partner anywhere on the source line is prose,
        # exactly as it is on an unwrapped line.
        drawn, bold = self._drawn([("2 * 3 is six and", 1), (" 4 * 5 is", 1)],
                                  curses_stub.A_BOLD)
        self.assertEqual(drawn, "2 * 3 is six and 4 * 5 is")
        self.assertEqual(bold, "")

    def test_indent_is_not_read_as_line_content(self):
        # A wrapped list item gets its indent back on every continuation row,
        # and the wrap eats the space it broke at. Reading the markup off a
        # plain join would judge `*` markers against neighbours the note does
        # not have, so the rejoin puts the space back and takes the indent out.
        line = ("  - **A bullet whose bold lead runs on** and then some tail "
                "prose that carries *an italic* too.")
        for width in (28, 40, 55, 80):
            rows = [(r[0], r[1])
                    for r in notoj.wrap_preview_rows([line], width)]
            self.assertGreater(len(rows), 1)
            drawn, bold = self._drawn(rows, curses_stub.A_BOLD)
            self.assertNotIn("*", drawn,
                             "markers drawn as text at width %d" % width)
            self.assertIn("boldleadrunson", "".join(bold.split()),
                          "bold lost across the wrap at width %d" % width)
            self.assertNotIn("tail", bold)

    def test_rejoin_puts_the_source_line_back(self):
        line = "  - **a bullet that is long enough to wrap more than once** ok"
        rows = [r[0] for r in notoj.wrap_preview_rows([line], 30)]
        self.assertGreater(len(rows), 2)
        rejoined, spans = notoj._rejoin_wrapped(rows)
        self.assertEqual(rejoined, line)
        # Each row's content sits where its span says it does.
        for text, (off, pad) in zip(rows, spans):
            self.assertEqual(rejoined[off:off + len(text) - pad], text[pad:])

    def test_wrapped_renders_the_same_as_unwrapped(self):
        # The invariant behind the whole change: wrapping is a display
        # decision and must not change what markup a line has. Compared with
        # the spaces the wrap consumes taken out of both sides.
        lines = [
            "**bold** then `code` then *italic* and ~~struck~~ text to wrap",
            "- **A bullet with `a code span` inside its bold lead** and tail",
            "## A heading long enough that it has to wrap somewhere",
            "a lone * asterisk and a lone ` backtick, neither of them paired",
            "**bold with `a long code span inside it` that also wraps** end",
            "~~a struck run long enough to cross more than one row boundary~~",
        ]
        for line in lines:
            want = [(l, d, a) for l, d, a in md_entries(line, 7)
                    if not l.isspace()]
            for width in (20, 30, 45, 60, 80):
                rows = [(r[0], r[1])
                        for r in notoj.wrap_preview_rows([line], width)]
                states = notoj.row_md_states(rows)
                got = [(l, d, a)
                       for i, (row, _s) in enumerate(rows)
                       for l, d, a in md_entries(row, 7, states[i])
                       if not l.isspace()]
                self.assertEqual(got, want,
                                 "wrapping at %d changed the markup of %r"
                                 % (width, line))

    def test_emphasis_does_not_pair_across_source_lines(self):
        # Two different source lines, each with one stray marker: they must
        # not join into a run across the boundary.
        drawn, bold = self._drawn([("**unclosed bold", 1), ("next line**", 2)],
                                  curses_stub.A_BOLD)
        self.assertEqual(drawn, "**unclosed boldnext line**")
        self.assertEqual(bold, "")


class TestMarkdownRuns(unittest.TestCase):
    """The preview paints a row as runs — one write per stretch that looks the
    same. A row that looks uniform must come out as ONE run: fragmenting it
    would put the per-character cost back where the runs were meant to remove
    it, and that is invisible to any test that only checks what is drawn."""

    # A color pair, so the markdown attributes OR-ed onto it stay visible in
    # the assertions — a base of 7 already carries curses' A_BOLD bit.
    BASE = curses_stub.color_pair(4)
    BOLD = curses_stub.color_pair(4) | curses_stub.A_BOLD

    def test_a_plain_row_is_a_single_run(self):
        runs = notoj._md_runs("nothing marked up on this row", self.BASE)
        self.assertEqual(
            runs, [("nothing marked up on this row", self.BASE, False)])

    def test_a_row_inside_a_wrapped_bold_run_is_a_single_run(self):
        # Every row of a wrapped **bold** sentence except the first and last
        # is uniformly bold with no markers on it — the hot case while
        # scrolling a marked-up note.
        rows = [("**bold text that", 1), ("wraps over three", 1),
                ("rows in total**", 1)]
        states = notoj.row_md_states(rows)
        middle = notoj._md_runs(rows[1][0], self.BASE, states[1])
        self.assertEqual(middle, [("wraps over three", self.BOLD, False)])

    def test_an_empty_row_paints_nothing(self):
        self.assertEqual(notoj._md_runs("", self.BASE), [])

    def test_strike_splits_a_run_even_at_the_same_attribute(self):
        # ~~strike~~ is a combining overlay, not a curses attribute, so it
        # cannot share a run with unstruck text that happens to match it.
        runs = notoj._md_runs("plain ~~struck~~ plain", self.BASE)
        self.assertEqual(runs, [("plain ", self.BASE, False),
                                ("struck", self.BASE, True),
                                (" plain", self.BASE, False)])

    def test_stretches_that_paint_alike_are_folded_into_one_write(self):
        # The dropped markers between them left them adjacent.
        self.assertEqual(notoj._md_runs("**a****b**", self.BASE),
                         [("ab", self.BOLD, False)])

    def _hits(self, raw, tokens):
        hi = notoj.Hi(tokens, attr=99, focus=None, focus_attr=98)
        return notoj._hit_runs(notoj._md_runs(raw, self.BASE), hi)

    def test_a_hit_splits_the_run_it_lands_in(self):
        self.assertEqual(self._hits("find the word here", ["word"]),
                         [("find the ", self.BASE, False), ("word", 99, False),
                          (" here", self.BASE, False)])

    def test_a_hit_wins_over_the_markdown_attribute(self):
        runs = self._hits("say **bold** now", ["bold"])
        self.assertEqual(runs, [("say ", self.BASE, False),
                                ("bold", 99, False),
                                (" now", self.BASE, False)])

    def test_a_hit_straddling_two_runs_colors_both_parts(self):
        # "aabb" spans the end of the bold run and the start of the plain one;
        # both halves take the hit attribute, in two writes.
        runs = self._hits("**xaa**bby", ["aabb"])
        self.assertEqual(runs, [("x", self.BOLD, False), ("aa", 99, False),
                                ("bb", 99, False), ("y", self.BASE, False)])

    def test_hits_are_counted_on_the_marker_stripped_text(self):
        # The markers are not on screen, so a token made of them cannot hit.
        runs = self._hits("**bold**", ["**"])
        self.assertEqual(runs, [("bold", self.BOLD, False)])

    def test_runs_without_hits_are_returned_untouched(self):
        runs = notoj._md_runs("no hit here", self.BASE)
        hi = notoj.Hi(["zzz"], attr=99, focus=None, focus_attr=98)
        self.assertIs(notoj._hit_runs(runs, hi), runs)


# ---------------------------------------------------------------------------
# Scroll hot path — the contract that keeps j/k and PgDn seamless. Every
# slowdown Notoj has ever had was one of these invariants quietly broken by a
# new feature: re-ranking per frame, re-wrapping per keypress, or git/files
# polled on the input thread. If one of these tests fails right after a
# change, the change did it.
# ---------------------------------------------------------------------------

class IOMustNotHappen(AssertionError):
    pass


def _forbid_io():
    """Patch every poll surface the loop could reach to explode on use.

    Returns (calls, restore): `calls` records any attempt, so tests can
    assert both "nothing happened" and say what did."""
    calls = []

    def boom(name):
        def inner(*a, **kw):
            calls.append(name)
            raise IOMustNotHappen(f"{name} ran on the scroll path")
        return inner

    saved = {
        "run": notoj.subprocess.run,
        "snapshot": notoj.file_snapshot,
        "conflicts": notoj.find_conflicts,
        "loops": notoj.find_loops,
        "dups": notoj.find_duplicates,
        "review": notoj.load_review,
    }
    notoj.subprocess.run = boom("subprocess.run")
    notoj.file_snapshot = boom("file_snapshot")
    notoj.find_conflicts = boom("find_conflicts")
    notoj.find_loops = boom("find_loops")
    notoj.find_duplicates = boom("find_duplicates")
    notoj.load_review = boom("load_review")

    def restore():
        notoj.subprocess.run = saved["run"]
        notoj.file_snapshot = saved["snapshot"]
        notoj.find_conflicts = saved["conflicts"]
        notoj.find_loops = saved["loops"]
        notoj.find_duplicates = saved["dups"]
        notoj.load_review = saved["review"]

    return calls, restore


class TestScrollHotPath(unittest.TestCase):
    """One j press = nav math + clamp + redraw from cached rows; settling may
    only START a background fetch, never run one."""

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    @staticmethod
    def _press_j(state, filtered, h):
        """Exactly what the main loop does for an unbound-to-nothing j:
        nav_delta, cursor move, p_scroll reset, clamp, then the draw-side
        preview prep and the PgDn geometry check."""
        d = notoj.nav_delta(ord("j"), h - 2)
        state["cur"] += d
        state["p_scroll"] = 0
        notoj.clamp_scroll(state, filtered, h)

    def _preview_prep(self, note, tokens, pw, state, h):
        rows = notoj.preview_rows(note, tokens, pw, state)
        notoj.preview_max_scroll(note, state, 120, h)
        return rows

    def test_scrolling_touches_neither_git_nor_the_filesystem(self):
        notes = [make_note(path=f"/v/n{i}.md", content=f"body {i} words here")
                 for i in range(10)]
        state = {"cur": 0, "off": 0, "p_scroll": 0}
        note = notes[0]
        tokens = []
        self._preview_prep(note, tokens, 40, state, 30)   # land + first draw

        calls, restore = _forbid_io()
        try:
            for _ in range(25):                            # a burst of j/k/j/k
                self._press_j(state, notes, 30)
                self._preview_prep(notes[state["cur"]], tokens, 40, state, 30)
                self._press_j_k(state)                     # and back up again
                self._preview_prep(notes[state["cur"]], tokens, 40, state, 30)
        finally:
            restore()
        self.assertEqual(calls, [])

    def _press_j_k(self, state):
        state["cur"] -= 1                                  # k
        state["p_scroll"] = 0
        # (clamp runs next frame in the real loop; nothing IO-ish either way)

    def test_backtracking_over_a_screenful_hits_the_wrap_cache(self):
        # The row LRU must be deep enough that j/k backtracking over recent
        # notes never re-pays a cold wrap. Shrinking _PREVIEW_ROWS_MAX back
        # toward "a handful" fails this.
        texts = ["note %d %s" % (i, "lorem ipsum dolor sit amet " * 50)
                 for i in range(20)]
        for t in texts:
            body_lines(t, 40)                # walk down
        calls, spy = [], notoj.wrap_to_width
        try:
            notoj.wrap_to_width = lambda *a, **kw: (
                calls.append(1), spy(*a, **kw))[1]
            for t in reversed(texts):                      # walk back up
                body_lines(t, 40)
        finally:
            notoj.wrap_to_width = spy
        self.assertEqual(calls, [],
                         "backtracking re-wrapped notes it recently wrapped")

    def test_scrolling_reparses_only_the_newly_exposed_line(self):
        # A j moves the preview window by one row, so all but one of the
        # source lines on screen were parsed for the previous frame. Re-
        # reading the whole window every frame is what made scrolling a
        # markup-heavy note cost four times what it does now.
        text = "\n".join(
            "- **bold %d** with `code %d` and enough words after it to wrap"
            % (i, i) for i in range(120))
        note = make_note(path="/v/long.md", content=text)
        state = {"cur": 0, "off": 0, "p_scroll": 0}
        rows = notoj.preview_rows(note, [], 40, state)

        notoj._md_line_arrays.cache_clear()
        notoj.row_md_states(rows, 0, 40)
        cold = notoj._md_line_arrays.cache_info().misses
        self.assertGreater(cold, 1, "nothing was parsed for the first frame")
        notoj.row_md_states(rows, 1, 41)             # one j
        stepped = notoj._md_line_arrays.cache_info().misses - cold
        self.assertLessEqual(stepped, 1,
                             "a one-row scroll re-parsed %d source lines"
                             % stepped)

    def test_a_longer_query_does_not_reread_the_note_markup(self):
        text = "\n".join("- **bold %d** and `code`" % i for i in range(300))
        note = make_note(path="/v/long.md", content=text)
        rows = notoj.preview_rows(note, [], 60, {})
        first = notoj.preview_match_list(rows, ["bo"], True)
        with unittest.mock.patch.object(notoj, "row_md_states") as reread:
            again = notoj.preview_match_list(
                notoj.preview_rows(note, [], 60, {}), ["bold"], True)
            reread.assert_not_called()
        self.assertEqual(len(first), 300)
        self.assertEqual(first, again)

    def test_an_edited_note_gets_fresh_matches(self):
        def matches(text):
            rows = notoj.preview_rows(
                make_note(path="/v/e.md", content=text), [], 60, {})
            return len(notoj.preview_match_list(rows, ["cat"], True))
        self.assertEqual(matches("**cat** one"), 1)
        self.assertEqual(matches("**cat** one\n*cat* two"), 2)

    def test_settling_starts_a_fetch_without_waiting_for_it(self):
        state = _hist_state("/vault/slow.md")
        state["_hist_dirty"] = True
        started = threading.Event()
        release = threading.Event()

        def slow_count(path):
            started.set()
            release.wait(10)
            return 1

        with unittest.mock.patch.object(notoj, "count_note_commits",
                                        slow_count):
            t0 = time.perf_counter()
            notoj._hist_launch(state)
            launch_cost = time.perf_counter() - t0
            self.assertTrue(started.wait(5), "fetch thread never started")
        self.assertLess(launch_cost, 0.5,
                        "_hist_launch blocked on the count it launched")
        release.set()

    def test_harvest_never_runs_git_itself(self):
        state = _hist_state("/vault/a.md")
        state["_hist_done"].append(("/vault/a.md", 0, 3))
        calls, restore = _forbid_io()
        try:
            notoj._hist_harvest(state)
        finally:
            restore()
        self.assertEqual(state["_hist_count"], 3)

    def test_timeout_budgets_stay_nonblocking(self):
        # These numbers are policy, not perf: none of them may grow into a
        # wait on work done inline (the pre-async bug froze input for the
        # whole git call). They only bound how soon the loop WAKES.
        st = _hist_state()
        st["_hist_dirty"] = False
        self.assertEqual(notoj.input_timeout_ms(st, rotating=False), 2000)
        self.assertEqual(notoj.input_timeout_ms(st, rotating=True), 400)
        st["_hist_dirty"] = True
        self.assertEqual(notoj.input_timeout_ms(st, rotating=False), 120)
        st["_hist_fetching"] = ("/vault/a.md", 0)
        self.assertEqual(notoj.input_timeout_ms(st, rotating=False), 150)


# ---------------------------------------------------------------------------
# Transient status messages: one beat, then back to the hints
# ---------------------------------------------------------------------------

class TestStatusMessages(unittest.TestCase):
    def _state(self, pool=("copied 5 lines via terminal",), until_in=None):
        return {"_msg_pool": list(pool),
                "_msg_until": None if until_in is None else until_in,
                "_hist_fetching": None,
                "_hist_dirty": False}

    def test_no_pool_never_expires(self):
        self.assertFalse(notoj.msgs_expired({"_msg_pool": []}))

    def test_pool_without_a_deadline_stays(self):
        st = {"_msg_pool": ["x"]}
        self.assertFalse(notoj.msgs_expired(st, now=10 ** 12))

    def test_expires_at_its_deadline(self):
        st = self._state(until_in=100.0)
        self.assertFalse(notoj.msgs_expired(st, now=99.999))
        self.assertTrue(notoj.msgs_expired(st, now=100.0))

    def test_timeout_wakes_near_the_deadline_then_falls_back(self):
        st = self._state()
        st["_hist_dirty"] = False
        st["_msg_until"] = time.monotonic() + 0.05
        ms = notoj.input_timeout_ms(st, rotating=False)
        self.assertGreaterEqual(ms, 100)
        self.assertLessEqual(ms, 200)

        st["_msg_until"] = time.monotonic() + 30   # far away: normal budget
        self.assertEqual(notoj.input_timeout_ms(st, rotating=False), 2000)
        self.assertEqual(notoj.input_timeout_ms(st, rotating=True), 400)

    def test_hist_budgets_outrank_the_message_cap(self):
        st = self._state()
        st["_hist_fetching"] = ("/vault/a.md", 0)
        st["_msg_until"] = time.monotonic() + 0.01
        self.assertEqual(notoj.input_timeout_ms(st, rotating=False), 150)


# ---------------------------------------------------------------------------
# Mouse drag-select in the preview pane
# ---------------------------------------------------------------------------

class TestSelectionText(unittest.TestCase):
    ROWS = [("one two three", 0),      # source line 0 wrapped over two rows
            ("four five", 0),
            ("", 1),                   # blank source line
            ("second para", 2),
            ("#tag one", None)]        # the tag row

    def test_single_row_slice(self):
        self.assertEqual(notoj.selection_text(self.ROWS, 0, 4, 0, 6), "two")

    def test_wrapped_rows_unwrap_into_one_line(self):
        self.assertEqual(notoj.selection_text(self.ROWS, 0, 0, 1, 20),
                         "one two three four five")

    def test_crossing_a_blank_source_line_keeps_the_paragraph_break(self):
        out = notoj.selection_text(self.ROWS, 0, 0, 3, 20)
        self.assertEqual(out, "one two three four five\n\nsecond para")

    def test_corner_order_is_normalized(self):
        a = notoj.selection_text(self.ROWS, 3, 6, 0, 2)
        b = notoj.selection_text(self.ROWS, 0, 2, 3, 6)
        self.assertEqual(a, b)

    def test_out_of_range_bounds_clamp_to_the_pane(self):
        # The tag row is a different source (None), so it lands on its own
        # line like a paragraph boundary would.
        self.assertEqual(notoj.selection_text(self.ROWS, -5, -5, 99, 99),
                         "one two three four five\n\nsecond para\n#tag one")

    def test_wide_glyphs_occupy_two_columns(self):
        rows = [("→→ ab", 0)]
        # column 4 falls between "→→" (cols 0-3) and " ab"
        self.assertEqual(notoj.selection_text(rows, 0, 0, 0, 3), "→→")
        self.assertEqual(notoj.selection_text(rows, 0, 4, 0, 5), "a")


class TestCopyToClipboard(unittest.TestCase):
    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    def test_prefers_native_tool_over_osc52(self):
        """Native clipboard tools (xclip etc.) are tried first; OSC 52 is
        the fallback — most terminals ignore OSC 52 silently, so a local
        tool that actually works should take priority."""
        fake_run = unittest.mock.Mock(return_value=types.SimpleNamespace(
            returncode=0))
        fake_fd = 99
        with unittest.mock.patch.object(notoj.shutil, "which",
                                        lambda n: "/usr/bin/" + n if n == "xclip" else None), \
             unittest.mock.patch.object(notoj.subprocess, "run", fake_run), \
             unittest.mock.patch.object(notoj.os, "open",
                                        return_value=fake_fd) as mock_open:
            self.assertEqual(notoj.copy_to_clipboard("hello"), "xclip")
            mock_open.assert_not_called()

    def test_empty_text_copies_nothing(self):
        self.assertIsNone(notoj.copy_to_clipboard(""))

    def test_osc52_fallback_when_no_tool_available(self):
        """When no native clipboard tool is installed, OSC 52 is tried."""
        notoj._config_cache["osc52"] = "true"
        fake_fd = 99
        with unittest.mock.patch.object(notoj.shutil, "which",
                                        lambda n: None), \
             unittest.mock.patch.object(notoj.os, "open",
                                        return_value=fake_fd) as mock_open, \
             unittest.mock.patch.object(notoj.os, "write") as mock_write, \
             unittest.mock.patch.object(notoj.os, "close") as mock_close:
            self.assertEqual(notoj.copy_to_clipboard("hello"), "terminal")
            mock_open.assert_called_once()

    def test_returns_none_when_everything_unavailable(self):
        notoj._config_cache["osc52"] = "false"
        with unittest.mock.patch.object(notoj.shutil, "which",
                                        lambda n: None):
            self.assertIsNone(notoj.copy_to_clipboard("hello"))


class TestMouseWheelEvent(unittest.TestCase):
    UP, DOWN = 0x010000, 0x200000    # BUTTON4/5_PRESSED (stubbed above)
    W, H = 100, 12                   # list pane shows h - 2 = 10 rows

    def _notes(self, n):
        return [make_note(title="n%d" % i, path="/v/%d.md" % i,
                          content="\n".join("line %d" % j for j in range(40)))
                for i in range(n)]

    def _state(self, cur=0, off=0):
        return {"q": "", "p_scroll": 0, "_sel": None, "cur": cur, "off": off}

    def _ev(self, x, bit):
        return (0, x, 3, 0, bit)

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}
        self.mid = notoj.preview_geometry(self.W)[2]

    def tearDown(self):
        notoj._config_cache = self._cache

    def test_not_a_wheel_event_passes_through(self):
        st = self._state()
        self.assertFalse(notoj.mouse_wheel_event(
            st, self._ev(10, 0x002), self._notes(3), self.W, self.H))

    def test_wheel_over_list_scrolls_viewport_and_keeps_selection(self):
        notes = self._notes(30)
        st = self._state(cur=5, off=0)
        self.assertTrue(notoj.mouse_wheel_event(
            st, self._ev(10, self.DOWN), notes, self.W, self.H))
        self.assertEqual((st["off"], st["cur"]), (1, 5))

    def test_wheel_over_list_drags_selection_onto_screen(self):
        notes = self._notes(30)
        st = self._state(cur=0, off=0)
        st["p_scroll"] = 4
        notoj.mouse_wheel_event(st, self._ev(10, self.DOWN), notes,
                                self.W, self.H)
        self.assertEqual((st["off"], st["cur"]), (1, 1))
        self.assertEqual(st["p_scroll"], 0)     # new note starts at its top

    def test_wheel_over_list_stops_at_both_ends(self):
        notes = self._notes(30)
        st = self._state(cur=3, off=0)
        notoj.mouse_wheel_event(st, self._ev(10, self.UP), notes,
                                self.W, self.H)
        self.assertEqual((st["off"], st["cur"]), (0, 3))
        st = self._state(cur=29, off=20)
        notoj.mouse_wheel_event(st, self._ev(10, self.DOWN), notes,
                                self.W, self.H)
        self.assertEqual((st["off"], st["cur"]), (20, 29))

    def test_wheel_over_preview_scrolls_note_not_list(self):
        notes = self._notes(30)
        st = self._state(cur=2, off=0)
        notoj.mouse_wheel_event(st, self._ev(self.mid + 5, self.DOWN), notes,
                                self.W, self.H)
        self.assertEqual(st["p_scroll"], notoj.WHEEL_PREVIEW_STEP)
        self.assertEqual((st["off"], st["cur"]), (0, 2))
        notoj.mouse_wheel_event(st, self._ev(self.mid + 5, self.UP), notes,
                                self.W, self.H)
        notoj.mouse_wheel_event(st, self._ev(self.mid + 5, self.UP), notes,
                                self.W, self.H)
        self.assertEqual(st["p_scroll"], 0)

    def test_wheel_over_preview_stops_at_note_end(self):
        notes = self._notes(3)
        st = self._state()
        for _ in range(100):
            notoj.mouse_wheel_event(st, self._ev(self.mid + 5, self.DOWN),
                                    notes, self.W, self.H)
        self.assertEqual(st["p_scroll"], notoj.preview_max_scroll(
            notes[0], st, self.W, self.H))

    def test_wheel_during_drag_is_swallowed(self):
        st = self._state()
        st["_sel"] = {"a": (1, self.mid + 1), "b": (1, self.mid + 1)}
        self.assertTrue(notoj.mouse_wheel_event(
            st, self._ev(self.mid + 5, self.DOWN), self._notes(3),
            self.W, self.H))
        self.assertEqual(st["p_scroll"], 0)


class TestMouseSelectEvent(unittest.TestCase):
    NOTE = make_note(title="t", content="alpha beta gamma\ndelta epsilon",
                     path="/v/a.md")

    def _state(self):
        return {"q": "", "p_scroll": 0, "_sel": None}

    def _ev(self, y, x, bit):
        # curses.getmouse() returns (id, x, y, z, bstate)
        return (0, x, y, 0, bit)

    def setUp(self):
        self._cache = notoj._config_cache
        notoj._config_cache = {}

    def tearDown(self):
        notoj._config_cache = self._cache

    PRESS = 0x002       # notoj.curses.BUTTON1_PRESSED (stubbed above)
    RELEASE = 0x001     # BUTTON1_RELEASED

    def test_press_on_the_list_does_not_anchor(self):
        st = self._state()
        # w=100 -> preview_geometry gives mid around 48; x=10 is list side
        msg, repaint = notoj.mouse_select_event(
            st, self._ev(3, 10, self.PRESS), self.NOTE, [], 100, 30)
        self.assertIsNone(msg)
        self.assertTrue(repaint)          # any stale band must be cleared
        self.assertIsNone(st["_sel"])

    def test_press_in_preview_anchors_and_release_copies(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        _, repaint = notoj.mouse_select_event(
            st, self._ev(1, mid + 1, self.PRESS), self.NOTE, [], 100, 30)
        self.assertTrue(repaint)
        self.assertIsNotNone(st["_sel"])
        with unittest.mock.patch.object(
                notoj, "copy_to_clipboard",
                unittest.mock.Mock(return_value="xclip")) as cp:
            msg, repaint = notoj.mouse_select_event(
                st, self._ev(1, mid + 11, self.RELEASE),
                self.NOTE, [], 100, 30)
        self.assertIn("copied 1 line via xclip", msg)
        self.assertTrue(repaint)
        cp.assert_called_once_with("alpha beta")
        self.assertIsNone(st["_sel"])

    def test_motion_moves_the_band_live_without_copying(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        notoj.mouse_select_event(st, self._ev(1, mid + 1, self.PRESS),
                                 self.NOTE, [], 100, 30)
        HOVER = getattr(notoj.curses, "REPORT_MOUSE_POSITION")
        with unittest.mock.patch.object(notoj, "copy_to_clipboard") as cp:
            msg, repaint = notoj.mouse_select_event(
                st, self._ev(2, mid + 8, HOVER), self.NOTE, [], 100, 30)
            self.assertIsNone(msg)
            self.assertTrue(repaint)      # the band moved: redraw wanted
            msg, repaint = notoj.mouse_select_event(
                st, self._ev(3, mid + 9, HOVER), self.NOTE, [], 100, 30)
            self.assertIsNone(msg)
            self.assertTrue(repaint)
        self.assertEqual(st["_sel"]["b"], (3, mid + 9))
        cp.assert_not_called()

    def test_drag_motion_flagged_as_a_press_must_not_re_anchor(self):
        # Several encoders deliver drag motion with the button-press bit set
        # next to REPORT_MOUSE_POSITION. Treating those as new presses
        # re-anchored the selection on every wiggle: the band stayed one
        # cell wide and the release copied a single character.
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        HOVER = getattr(notoj.curses, "REPORT_MOUSE_POSITION")
        drag_motion = self.PRESS | HOVER
        notoj.mouse_select_event(st, self._ev(1, mid + 1, self.PRESS),
                                 self.NOTE, [], 100, 30)
        anchor = dict(st["_sel"])
        with unittest.mock.patch.object(
                notoj, "copy_to_clipboard",
                unittest.mock.Mock(return_value="terminal")) as cp:
            for y, x in ((2, mid + 5), (3, mid + 10), (4, mid + 15)):
                notoj.mouse_select_event(st, self._ev(y, x, drag_motion),
                                         self.NOTE, [], 100, 30)
            self.assertEqual(st["_sel"]["a"],
                             (anchor["a"][0], anchor["a"][1]))
            self.assertEqual(st["_sel"]["b"], (4, mid + 15))
            msg, _ = notoj.mouse_select_event(
                st, self._ev(4, mid + 16, self.RELEASE),
                self.NOTE, [], 100, 30)
        # The note has two source lines, so the four-row drag clamps to them:
        # the whole preview body, one line per source line.
        self.assertIn("copied 2 lines", msg)
        self.assertEqual(cp.call_args[0][0],
                         "alpha beta gamma\ndelta epsilon")

    def test_full_drag_with_press_flagged_motion_copies_the_span(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        HOVER = getattr(notoj.curses, "REPORT_MOUSE_POSITION")
        drag_motion = self.PRESS | HOVER
        with unittest.mock.patch.object(
                notoj, "copy_to_clipboard",
                unittest.mock.Mock(return_value="terminal")) as cp:
            notoj.mouse_select_event(st, self._ev(1, mid + 1,
                                                  self.PRESS),
                                     self.NOTE, [], 100, 30)
            notoj.mouse_select_event(st, self._ev(2, mid + 9,
                                                  drag_motion),
                                     self.NOTE, [], 100, 30)
            msg, _ = notoj.mouse_select_event(
                st, self._ev(2, mid + 10, self.RELEASE),
                self.NOTE, [], 100, 30)
        self.assertIn("2 lines", msg)
        # release col 10 -> row-1 slice is chars 0..9 of "delta epsilon"
        self.assertEqual(cp.call_args[0][0], "alpha beta gamma\ndelta epsi")

    def _drag_copy(self, note, y1, c1, y2, c2, w=100):
        """Press at pane column c1 of row y1, release at c2 of row y2, and
        return what was handed to the clipboard."""
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(w)
        with unittest.mock.patch.object(
                notoj, "copy_to_clipboard",
                unittest.mock.Mock(return_value="pbcopy")) as cp:
            notoj.mouse_select_event(st, self._ev(y1, mid + 1 + c1, self.PRESS),
                                     note, [], w, 30)
            notoj.mouse_select_event(st, self._ev(y2, mid + 1 + c2,
                                                  self.RELEASE),
                                     note, [], w, 30)
        return cp.call_args[0][0] if cp.call_args else None

    # The preview draws markdown with its markers dropped, so the copy must
    # read the same cells the reader sees: the raw row would hand over the
    # `**` and then lose as many characters off the end of the selection.

    def test_copy_skips_bold_markers_and_keeps_the_full_span(self):
        note = make_note(title="t", content="say **alpha** beta gamma",
                         path="/v/a.md")
        # On screen: "say alpha beta gamma"; columns 0..13 are "say alpha beta"
        self.assertEqual(self._drag_copy(note, 1, 0, 1, 13), "say alpha beta")

    def test_copy_inside_a_bold_run_after_the_markers(self):
        note = make_note(title="t", content="**alpha** beta gamma",
                         path="/v/a.md")
        # On screen: "alpha beta gamma"; columns 6..15 are "beta gamma"
        self.assertEqual(self._drag_copy(note, 1, 6, 1, 15), "beta gamma")

    def test_copy_of_a_heading_drops_the_hashes(self):
        note = make_note(title="t", content="intro\n## Next steps here",
                         path="/v/a.md")
        self.assertEqual(self._drag_copy(note, 2, 0, 2, 9), "Next steps")

    def test_copy_of_a_code_span_drops_the_backticks(self):
        note = make_note(title="t", content="run `make test` now",
                         path="/v/a.md")
        self.assertEqual(self._drag_copy(note, 1, 0, 1, 16), "run make test now")

    def test_copy_across_a_bold_run_split_by_wrap(self):
        # A pane narrow enough to wrap the bold run: markers are paired over
        # the whole source line, so both rows must lose theirs.
        w = 60
        show, list_w, mid, pw = notoj.preview_geometry(w)
        words = " ".join("w%02d" % i for i in range(pw // 4 - 2))
        note = make_note(title="t",
                         content="%s **bold run that wraps over** end" % words,
                         path="/v/a.md")
        rows = notoj.preview_rows(note, [], pw, {"q": ""})
        self.assertGreater(len(rows), 1)
        got = self._drag_copy(note, 1, 0, len(rows), pw, w=w)
        self.assertEqual(got, "%s bold run that wraps over end" % words)

    # selection_copy=markdown: a run the drag wholly covers keeps its markers.

    def _md(self):
        notoj._config_cache["selection_copy"] = "markdown"

    def test_markdown_copy_keeps_markers_of_a_fully_covered_run(self):
        self._md()
        note = make_note(title="t", content="say **alpha** beta gamma",
                         path="/v/a.md")
        # On screen "say alpha beta gamma": columns 0..13 are "say alpha beta"
        self.assertEqual(self._drag_copy(note, 1, 0, 1, 13),
                         "say **alpha** beta")

    def test_markdown_copy_of_just_the_bold_word(self):
        self._md()
        note = make_note(title="t", content="say **alpha** beta",
                         path="/v/a.md")
        # Columns 4..8 are exactly "alpha": its markers sit off-screen at
        # both edges and still come along.
        self.assertEqual(self._drag_copy(note, 1, 4, 1, 8), "**alpha**")

    def test_markdown_copy_drops_markers_of_a_part_covered_run(self):
        self._md()
        note = make_note(title="t", content="**alpha** beta",
                         path="/v/a.md")
        # Columns 2..9 are "pha beta": the run is cut, so no lone closer.
        self.assertEqual(self._drag_copy(note, 1, 2, 1, 9), "pha beta")

    def test_markdown_copy_keeps_heading_code_and_italic(self):
        self._md()
        note = make_note(title="t",
                         content="## Plan\nrun `make` and *then* go",
                         path="/v/a.md")
        # On screen row 2 is "run make and then go", 20 columns.
        self.assertEqual(self._drag_copy(note, 1, 0, 2, 19),
                         "## Plan\nrun `make` and *then* go")

    def test_markdown_copy_across_a_bold_run_split_by_wrap(self):
        self._md()
        w = 60
        show, list_w, mid, pw = notoj.preview_geometry(w)
        words = " ".join("w%02d" % i for i in range(pw // 4 - 2))
        src = "%s **bold run that wraps over** end" % words
        note = make_note(title="t", content=src, path="/v/a.md")
        rows = notoj.preview_rows(note, [], pw, {"q": ""})
        self.assertGreater(len(rows), 1)
        self.assertEqual(self._drag_copy(note, 1, 0, len(rows), pw, w=w), src)

    def test_markdown_copy_of_plain_text_matches_text_mode(self):
        self._md()
        self.assertEqual(self._drag_copy(self.NOTE, 1, 0, 2, 9),
                         "alpha beta gamma\ndelta epsi")

    def test_unknown_selection_copy_value_falls_back_to_text(self):
        notoj._config_cache["selection_copy"] = "html"
        note = make_note(title="t", content="**alpha** beta",
                         path="/v/a.md")
        self.assertEqual(self._drag_copy(note, 1, 0, 1, 9), "alpha beta")

    def test_copy_is_raw_when_markdown_rendering_is_off(self):
        notoj._config_cache["render_markdown"] = "false"
        note = make_note(title="t", content="**alpha** beta",
                         path="/v/a.md")
        self.assertEqual(self._drag_copy(note, 1, 0, 1, 13), "**alpha** beta")

    def test_hover_noise_without_a_selection_skips_repaint(self):
        # Mouse wiggle over the window with nothing selected is constant
        # traffic; it must not trigger a frame each time.
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        HOVER = getattr(notoj.curses, "REPORT_MOUSE_POSITION")
        msg, repaint = notoj.mouse_select_event(
            st, self._ev(4, mid + 5, HOVER), self.NOTE, [], 100, 30)
        self.assertIsNone(msg)
        self.assertFalse(repaint)
        self.assertIsNone(st["_sel"])

    def test_release_spans_rows_and_counts_lines(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        notoj.mouse_select_event(st, self._ev(1, mid + 7, self.PRESS),
                                 self.NOTE, [], 100, 30)
        with unittest.mock.patch.object(
                notoj, "copy_to_clipboard",
                unittest.mock.Mock(return_value="terminal")) as cp:
            msg, repaint = notoj.mouse_select_event(
                st, self._ev(2, mid + 6, self.RELEASE),
                self.NOTE, [], 100, 30)
        self.assertIn("copied 2 lines", msg)
        self.assertTrue(repaint)
        # row 1 col 7..end + row 2 start..col 6, unwrapped per source line;
        # edge whitespace is trimmed so it doesn't ride into the clipboard
        self.assertEqual(cp.call_args[0][0], "beta gamma\ndelta")

    def test_plain_click_copies_nothing(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        notoj.mouse_select_event(st, self._ev(2, mid + 3, self.PRESS),
                                 self.NOTE, [], 100, 30)
        with unittest.mock.patch.object(notoj, "copy_to_clipboard") as cp:
            msg, repaint = notoj.mouse_select_event(
                st, self._ev(2, mid + 3, self.RELEASE),
                self.NOTE, [], 100, 30)
        self.assertIsNone(msg)
        cp.assert_not_called()

    def test_any_unrecognized_event_while_live_still_drags(self):
        # Exotic encoders flag drag motion with bits we don't know (CLICKED,
        # modifier-only, even bare). Once a drag is live, the release is the
        # only event allowed to mean anything else.
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        CLICKED = getattr(notoj.curses, "BUTTON1_PRESSED", 2) << 1  # any bit
        notoj.mouse_select_event(st, self._ev(1, mid + 1, self.PRESS),
                                 self.NOTE, [], 100, 30)
        msg, repaint = notoj.mouse_select_event(
            st, self._ev(3, mid + 12, CLICKED), self.NOTE, [], 100, 30)
        self.assertIsNone(msg)
        self.assertTrue(repaint)
        self.assertEqual(st["_sel"]["b"], (3, mid + 12))

    def test_release_without_a_press_is_silent(self):
        st = self._state()
        show, list_w, mid, pw = notoj.preview_geometry(100)
        msg, repaint = notoj.mouse_select_event(
            st, self._ev(1, mid + 4, self.RELEASE), self.NOTE, [], 100, 30)
        self.assertIsNone(msg)
        self.assertFalse(repaint)


class TestSelectionPaint(unittest.TestCase):
    """The band paints attribute-only over finished cells (chgat), clamped to
    the preview pane."""

    class Rec:
        def __init__(self):
            self.calls = []

        def chgat(self, y, x, n, attr):
            self.calls.append((y, x, n, attr))

    def _sel(self, a, b):
        return {"a": a, "b": b}

    def test_single_row_band_clamped_to_the_pane(self):
        scr = self.Rec()
        # pane x runs 51..99 (mid=50, pw=49); drag starts left of the pane
        notoj.paint_selection(scr, self._sel((2, 10), (2, 60)), 50, 49, 30)
        self.assertEqual(scr.calls, [(2, 51, 60 - 51 + 1,
                                      notoj.selection_attr())])

    def test_multi_row_band_full_width_between_edges(self):
        scr = self.Rec()
        notoj.paint_selection(scr, self._sel((2, 60), (5, 70)), 50, 49, 30)
        ys = {y: (x, n) for y, x, n, _ in scr.calls}
        self.assertEqual(set(ys), {2, 3, 4, 5})
        self.assertEqual(ys[2], (60, 99 - 60 + 1))     # anchor col..pane end
        self.assertEqual(ys[3], (51, 49))              # middle rows: all
        self.assertEqual(ys[4], (51, 49))
        self.assertEqual(ys[5], (51, 70 - 51 + 1))     # ..release col

    def test_band_outside_the_body_rows_is_dropped(self):
        scr = self.Rec()
        notoj.paint_selection(scr, self._sel((0, 55), (40, 70)), 50, 49, 30)
        self.assertEqual({c[0] for c in scr.calls},
                         set(range(1, 29)))             # rows 1..h-2


class TestRepoHygiene(unittest.TestCase):
    """Keeping the notes repo out of the two states that make it grow without
    bound: committing editor/sync scratch, and a `git gc` that can never run."""

    @contextlib.contextmanager
    def _notes_dir(self, d):
        old = notoj.NOTES_DIR
        notoj.NOTES_DIR = d
        try:
            yield
        finally:
            notoj.NOTES_DIR = old

    def _debris(self, d, name="deadbeef"):
        objects = os.path.join(d, ".git", "objects", "ab")
        os.makedirs(objects)
        p = os.path.join(objects, ".syncthing.%s.tmp" % name)
        with open(p, "w") as f:
            f.write("x")
        os.chmod(p, 0o444)          # git writes objects read-only
        return p

    def _gc_log(self, d, text):
        with open(os.path.join(d, ".git", "gc.log"), "w") as f:
            f.write(text)

    # -- .gitignore ---------------------------------------------------

    def test_editor_and_conflict_scratch_are_ignored(self):
        for pat in ("*.swp", "*.swo", "*.sync-conflict-*"):
            self.assertIn(pat, notoj.GITIGNORE_ENTRIES)

    def test_ensure_gitignore_adds_entries_to_an_older_repo(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, ".gitignore"), "w") as f:
                f.write(".trash/\n")          # a repo from before these existed
            with self._notes_dir(d):
                notoj.ensure_gitignore()
            with open(os.path.join(d, ".gitignore")) as f:
                lines = f.read().splitlines()
            self.assertIn("*.swp", lines)
            self.assertEqual(lines.count(".trash/"), 1)   # no duplication

    # -- gc unblocking ------------------------------------------------

    def test_gc_log_of_pure_sync_debris_is_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._debris(d)
            self._gc_log(d, "bad sha1 file: %s\n" % p)
            with self._notes_dir(d):
                self.assertTrue(notoj.git_gc_unblock())
            self.assertFalse(os.path.exists(p))
            self.assertFalse(os.path.exists(os.path.join(d, ".git", "gc.log")))

    def test_a_real_gc_error_is_left_alone(self):
        """The whole point: a stale log is cleared, a genuine one is not
        hidden. Debris present, but the log also names something else."""
        with tempfile.TemporaryDirectory() as d:
            p = self._debris(d)
            self._gc_log(d, "bad sha1 file: %s\n"
                            "fatal: loose object a0b1c2 is corrupt\n" % p)
            with self._notes_dir(d):
                self.assertFalse(notoj.git_gc_unblock())
            self.assertTrue(os.path.exists(p))
            self.assertTrue(os.path.exists(os.path.join(d, ".git", "gc.log")))

    def test_no_gc_log_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, ".git", "objects"))
            with self._notes_dir(d):
                self.assertFalse(notoj.git_gc_unblock())

    def test_only_syncthing_temp_files_are_removed(self):
        """A real loose object living beside the debris must survive."""
        with tempfile.TemporaryDirectory() as d:
            p = self._debris(d)
            keep = os.path.join(d, ".git", "objects", "ab", "c0ffee")
            with open(keep, "w") as f:
                f.write("object")
            self._gc_log(d, "bad sha1 file: %s\n" % p)
            with self._notes_dir(d):
                self.assertTrue(notoj.git_gc_unblock())
            self.assertTrue(os.path.exists(keep))

    # -- .stignore ----------------------------------------------------

    def test_stignore_rule_is_relative_to_the_folder_root(self):
        """The notes usually sit below the Syncthing root, and Syncthing reads
        .stignore only at that root — so the rule must be written there, with a
        path reaching down to the notes."""
        with tempfile.TemporaryDirectory() as root:
            notes = os.path.join(root, "docs", "notes")
            os.makedirs(notes)
            os.makedirs(os.path.join(root, ".stfolder"))
            with self._notes_dir(notes):
                self.assertTrue(notoj.ensure_stignore())
            with open(os.path.join(root, ".stignore")) as f:
                body = f.read()
            self.assertIn("/docs/notes/.git", body)

    def test_stignore_rule_is_prepended_and_preserves_existing_rules(self):
        with tempfile.TemporaryDirectory() as root:
            notes = os.path.join(root, "notes")
            os.makedirs(notes)
            os.makedirs(os.path.join(root, ".stfolder"))
            with open(os.path.join(root, ".stignore"), "w") as f:
                f.write("!/keep-me/\n**/node_modules\n")
            with self._notes_dir(notes):
                self.assertTrue(notoj.ensure_stignore())
            with open(os.path.join(root, ".stignore")) as f:
                lines = [ln for ln in f.read().splitlines() if ln
                         and not ln.startswith("//")]
            # first-match-wins: ours must precede the pre-existing include rule
            self.assertEqual(lines[0], "/notes/.git")
            self.assertIn("**/node_modules", lines)
            self.assertIn("!/keep-me/", lines)

    def test_stignore_is_not_rewritten_when_the_rule_is_present(self):
        with tempfile.TemporaryDirectory() as root:
            notes = os.path.join(root, "notes")
            os.makedirs(notes)
            os.makedirs(os.path.join(root, ".stfolder"))
            with self._notes_dir(notes):
                notoj.ensure_stignore()
                with open(os.path.join(root, ".stignore")) as f:
                    once = f.read()
                self.assertFalse(notoj.ensure_stignore())
                with open(os.path.join(root, ".stignore")) as f:
                    self.assertEqual(f.read(), once)

    def test_no_stfolder_means_no_stignore_is_invented(self):
        """Not every vault is synced; don't scatter config into a plain dir."""
        with tempfile.TemporaryDirectory() as d:
            with self._notes_dir(d):
                self.assertFalse(notoj.ensure_stignore())
            self.assertEqual(os.listdir(d), [])


def _kajero_note(d, name, title, tags=(), note_id=None):
    """Write a settled note (title: matching its first line) into `d`."""
    path = os.path.join(d, name)
    tag_block = ("tags:\n" + "".join(f"  - {t}\n" for t in tags)
                 if tags else "tags: []\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("---\n"
                f"id: {note_id or name}\n"
                f"title: {title}\n"
                "created: 2013-10-08T13:08:43Z\n"
                "modified: 2013-10-08T13:08:43Z\n"
                "version: 1\n"
                + tag_block +
                "---\n"
                "\n"
                f"{title}\n")
    return path


def _make_kajero(vault, name, marker="tag = {name}\n"):
    d = os.path.join(vault, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, notoj.KAJERO_MARKER), "w", encoding="utf-8") as f:
        f.write(marker.format(name=name))
    return d


class KajeroVaultCase(unittest.TestCase):
    """A temp vault with NOTES_DIR/TRASH_DIR pointed at it for each test."""

    def setUp(self):
        self.vault = tempfile.mkdtemp()
        self._saved = notoj.NOTES_DIR, notoj.TRASH_DIR
        notoj.NOTES_DIR = self.vault
        notoj.TRASH_DIR = os.path.join(self.vault, ".trash")

    def tearDown(self):
        notoj.NOTES_DIR, notoj.TRASH_DIR = self._saved
        shutil.rmtree(self.vault, ignore_errors=True)


class TestKajeroDiscovery(KajeroVaultCase):
    def test_a_subfolder_with_a_marker_is_a_kajero(self):
        k = _make_kajero(self.vault, "arlyn")
        os.makedirs(os.path.join(self.vault, "plain"))
        self.assertEqual(notoj.kajeroj(), {k: "arlyn"})
        self.assertEqual(notoj.note_dirs(), [self.vault, k])

    def test_the_tag_falls_back_to_the_folder_name(self):
        k = _make_kajero(self.vault, "work", marker="# no tag line\n")
        self.assertEqual(notoj.kajeroj(), {k: "work"})

    def test_a_leading_hash_on_the_tag_is_dropped(self):
        k = _make_kajero(self.vault, "w", marker="tag = #arlyn\n")
        self.assertEqual(notoj.kajeroj(), {k: "arlyn"})

    def test_a_vault_that_is_itself_a_kajero_has_none(self):
        """Running inside a kajero sees a plain vault; one nested in it is not
        a kajero."""
        k = _make_kajero(self.vault, "arlyn")
        _make_kajero(k, "inner")
        self.assertEqual(notoj.kajeroj(k), {})
        self.assertEqual(notoj.note_dirs(k), [k])

    def test_hidden_folders_are_never_kajeroj(self):
        _make_kajero(self.vault, ".trash")
        self.assertEqual(notoj.kajeroj(), {})


class TestEnableMouseSelect(unittest.TestCase):
    """Drag-select turns off ncurses' click wait, which swallowed the press
    of a drag in Apple Terminal."""

    def _enable(self, granted=1):
        with unittest.mock.patch.object(notoj, "_read_config", return_value={}), \
             unittest.mock.patch.object(notoj.curses, "mousemask",
                                        return_value=(granted, 0), create=True) as mm, \
             unittest.mock.patch.object(notoj.curses, "mouseinterval",
                                        create=True) as mi:
            return notoj._enable_mouse_select(), mm, mi

    def test_click_interval_is_zero(self):
        ok, mm, mi = self._enable()
        self.assertTrue(ok)
        mm.assert_called_once()
        mi.assert_called_once_with(0)

    def test_off_in_config_touches_nothing(self):
        with unittest.mock.patch.object(notoj, "_read_config",
                                        return_value={"preview_select": "false"}), \
             unittest.mock.patch.object(notoj.curses, "mouseinterval",
                                        create=True) as mi:
            self.assertFalse(notoj._enable_mouse_select())
        mi.assert_not_called()


class TestHiddenTags(KajeroVaultCase):
    """Inside a kajero every note carries its tag, so display drops it."""

    def setUp(self):
        super().setUp()
        self._cache = notoj._config_cache
        notoj._config_cache = {}
        notoj._hidden_cache = (None, None)

    def tearDown(self):
        notoj._config_cache = self._cache
        notoj._hidden_cache = (None, None)
        super().tearDown()

    def _inside(self, **config):
        notoj.NOTES_DIR = _make_kajero(self.vault, "arlyn")
        notoj._config_cache = dict(config)
        notoj._hidden_cache = (None, None)

    def test_vault_root_hides_nothing(self):
        _make_kajero(self.vault, "arlyn")
        self.assertEqual(notoj.hidden_tags(), frozenset())
        self.assertEqual(notoj.tags(make_note("a", tags=["arlyn", "sanofi"])),
                         "arlyn sanofi")

    def test_inside_a_kajero_its_tag_is_hidden(self):
        self._inside()
        n = make_note("a", tags=["arlyn", "account"])
        self.assertEqual(notoj.tags(n), "account")
        self.assertEqual(notoj.tags(make_note("b", tags=["arlyn"])), "")
        self.assertEqual(n["tags"], ["arlyn", "account"])   # data untouched

    def test_search_still_matches_a_hidden_tag(self):
        self._inside()
        n = make_note("a", tags=["arlyn"])
        self.assertIn("arlyn", notoj.search_text(n)[2])

    def test_hide_kajero_tag_off_shows_it(self):
        self._inside(hide_kajero_tag="false")
        self.assertEqual(notoj.tags(make_note("a", tags=["arlyn"])), "arlyn")

    def test_hidden_tags_config_adds_more(self):
        self._inside(hidden_tags="#meeting, standup  account")
        self.assertEqual(notoj.hidden_tags(),
                         {"arlyn", "meeting", "standup", "account"})
        self.assertEqual(notoj.shown_tags(["standup", "sanofi", "arlyn"]),
                         ["sanofi"])

    def test_hidden_tags_config_works_at_the_vault_root(self):
        notoj._config_cache = {"hidden_tags": "draft"}
        self.assertEqual(notoj.tags(make_note("a", tags=["draft", "x"])), "x")


class TestKajeroReading(KajeroVaultCase):
    def test_load_and_snapshot_include_kajero_notes(self):
        k = _make_kajero(self.vault, "arlyn")
        a = _kajero_note(self.vault, "Root.md", "Root")
        b = _kajero_note(k, "Work.md", "Work", tags=["arlyn"])
        self.assertEqual(sorted(n["path"] for n in notoj.load()), sorted([a, b]))
        self.assertEqual(sorted(notoj.file_snapshot(self.vault)), sorted([a, b]))

    def test_a_retitle_inside_a_kajero_stays_there(self):
        k = _make_kajero(self.vault, "arlyn")
        p = _kajero_note(k, "Old.md", "Old", tags=["arlyn"])
        text =open(p, encoding="utf-8").read().replace("\nOld\n", "\nNew\n")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        final = notoj.normalize_external_note(p)
        self.assertEqual(final, os.path.join(k, "New.md"))

    def test_check_rename_keeps_the_kajero(self):
        k = _make_kajero(self.vault, "arlyn")
        p = _kajero_note(k, "Old.md", "Old", tags=["arlyn"])
        text = open(p, encoding="utf-8").read().replace("\nOld\n", "\nNew\n")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        self.assertEqual(notoj.check_rename({"path": p}),
                         os.path.join(k, "New.md"))

    def test_wikilinks_canonicalize_to_a_kajero_note(self):
        k = _make_kajero(self.vault, "arlyn")
        _kajero_note(k, "Meeting Log.md", "Meeting Log", tags=["arlyn"])
        p = _kajero_note(self.vault, "Root.md", "Root")
        with open(p, "a", encoding="utf-8") as f:
            f.write("see [[meeting log]]\n")
        self.assertTrue(notoj.canonicalize_wikilinks(p))
        self.assertIn("[[Meeting Log]]", open(p, encoding="utf-8").read())

    def test_trash_lists_a_kajero_trash_too(self):
        k = _make_kajero(self.vault, "arlyn")
        os.makedirs(os.path.join(k, ".trash"))
        t = _kajero_note(os.path.join(k, ".trash"), "Gone.md", "Gone")
        self.assertEqual([n["path"] for n in notoj.load_trash()], [t])

    def test_move_import_refuses_a_file_already_in_a_kajero(self):
        k = _make_kajero(self.vault, "arlyn")
        p = _kajero_note(k, "Work.md", "Work", tags=["arlyn"])
        with unittest.mock.patch.object(notoj, "load_notes_dir",
                                        return_value=self.vault):
            with self.assertRaises(ValueError):
                notoj.parse_import_args(["--move", p])


def _git(d, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=d, capture_output=True, check=True)


def _set_tags(path, tags):
    """Rewrite a note's tags: field, as an edit in Vim would."""
    text = open(path, encoding="utf-8").read()
    end = text.find("\n---\n", 4)
    fm = notoj.rewrite_tags_field(text[4:end], list(tags))
    with open(path, "w", encoding="utf-8") as f:
        f.write("---\n" + fm + text[end:])


class TestKajeroPlacement(KajeroVaultCase):
    def setUp(self):
        super().setUp()
        _git(self.vault, "init", "-q")
        self.k = _make_kajero(self.vault, "arlyn")
        notoj.KAJERO_MSGS.clear()
        notoj.KAJERO_MOVED.clear()

    def commit(self):
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-q", "-m", "snap")

    def test_a_tagged_root_note_moves_into_its_kajero(self):
        p = _kajero_note(self.vault, "Log.md", "Log", tags=["arlyn"])
        final, changed = notoj.place_note(p)
        self.assertTrue(changed)
        self.assertEqual(final, os.path.join(self.k, "Log.md"))
        self.assertFalse(os.path.exists(p))
        self.assertEqual(notoj.KAJERO_MSGS, ["Log: moved into arlyn/"])
        self.assertEqual(notoj.KAJERO_MOVED, {p: final})

    def test_the_tag_matches_case_insensitively(self):
        p = _kajero_note(self.vault, "Log.md", "Log", tags=["Arlyn"])
        self.assertEqual(notoj.place_note(p)[0],
                         os.path.join(self.k, "Log.md"))

    def test_a_note_already_in_place_is_left_alone(self):
        p = _kajero_note(self.k, "Log.md", "Log", tags=["arlyn"])
        self.assertEqual(notoj.place_note(p), (p, False))
        self.assertEqual(notoj.KAJERO_MSGS, [])

    def test_removing_the_tag_moves_the_note_out(self):
        p = _kajero_note(self.k, "Log.md", "Log", tags=["arlyn", "x"])
        self.commit()
        _set_tags(p, ["x"])
        final, changed = notoj.place_note(p)
        self.assertTrue(changed)
        self.assertEqual(final, os.path.join(self.vault, "Log.md"))
        self.assertEqual(notoj.KAJERO_MSGS, ["Log: moved out of arlyn/"])

    def test_the_history_lookup_follows_the_id_across_a_rename(self):
        """The committed version sat at the root under another name; the
        note is still recognised as the same one by its id."""
        _kajero_note(self.vault, "Old name.md", "Old name", tags=["arlyn"],
                     note_id="n1")
        self.commit()
        os.remove(os.path.join(self.vault, "Old name.md"))
        p = _kajero_note(self.k, "New name.md", "New name", note_id="n1")
        self.assertEqual(notoj.place_note(p)[0],
                         os.path.join(self.vault, "New name.md"))

    def test_a_new_arrival_without_the_tag_gets_it(self):
        p = _kajero_note(self.k, "Fresh.md", "Fresh")
        os.utime(p, (1_000_000, 1_000_000))
        final, changed = notoj.place_note(p)
        self.assertEqual((final, changed), (p, True))
        self.assertEqual(notoj.load_md(p)["tags"], ["arlyn"])
        self.assertEqual(os.path.getmtime(p), 1_000_000)   # not an edit

    def test_a_note_committed_untagged_and_dropped_in_gets_the_tag(self):
        """Moving a note into the folder by hand files it there."""
        p = _kajero_note(self.vault, "Dropped.md", "Dropped")
        self.commit()
        dest = os.path.join(self.k, "Dropped.md")
        os.rename(p, dest)
        self.assertEqual(notoj.place_note(dest), (dest, True))
        self.assertEqual(notoj.load_md(dest)["tags"], ["arlyn"])

    def test_two_kajero_tags_leave_the_note_in_place(self):
        _make_kajero(self.vault, "home")
        p = _kajero_note(self.vault, "Both.md", "Both", tags=["arlyn", "home"])
        self.assertEqual(notoj.place_note(p), (p, False))
        self.assertEqual(notoj.KAJERO_MSGS,
                         ["Both: tagged for arlyn/, home/; left in place"])

    def test_a_name_collision_gets_a_suffix_not_an_overwrite(self):
        _kajero_note(self.k, "Log.md", "Log", tags=["arlyn"], note_id="a")
        p = _kajero_note(self.vault, "Log.md", "Log", tags=["arlyn"],
                         note_id="b")
        final, _ = notoj.place_note(p)
        self.assertEqual(final, os.path.join(self.k, "Log (2).md"))
        self.assertEqual(notoj.load_md(os.path.join(self.k, "Log.md"))["id"],
                         "a")

    def test_a_note_open_in_another_editor_waits(self):
        p = _kajero_note(self.vault, "Log.md", "Log", tags=["arlyn"])
        with unittest.mock.patch.object(notoj, "edit_locked",
                                        return_value=True):
            self.assertEqual(notoj.place_note(p), (p, False))
        self.assertTrue(os.path.exists(p))

    def test_inside_a_kajero_a_new_untagged_note_gets_the_tag(self):
        notoj.NOTES_DIR = self.k
        p = _kajero_note(self.k, "Fresh.md", "Fresh")
        self.assertEqual(notoj.place_note(p), (p, True))
        self.assertEqual(notoj.load_md(p)["tags"], ["arlyn"])

    def test_inside_a_kajero_a_removed_tag_stays_removed(self):
        """The vault root files the note out once it syncs; here, re-adding
        the tag would undo what the user just did."""
        notoj.NOTES_DIR = self.k
        _git(self.k, "init", "-q")
        p = _kajero_note(self.k, "Log.md", "Log", tags=["arlyn"])
        _git(self.k, "add", "-A")
        _git(self.k, "commit", "-q", "-m", "snap")
        _set_tags(p, [])
        self.assertEqual(notoj.place_note(p), (p, False))
        self.assertEqual(notoj.load_md(p)["tags"], [])
        self.assertTrue(os.path.exists(p))

    def test_inside_a_kajero_a_new_note_is_tagged_before_its_commit(self):
        notoj.NOTES_DIR = self.k
        _git(self.k, "init", "-q")
        tmp = os.path.join(self.k, ".new_x.md")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("---\nid: x\ncreated: 2026-01-01T00:00:00Z\n"
                    "modified: 2026-01-01T00:00:00Z\nversion: 1\ntags: []\n"
                    "---\n\nStandup notes\n")
        with unittest.mock.patch.object(notoj, "git_commit"):
            dest = notoj.finalize_new_note(tmp)
        self.assertEqual(dest, os.path.join(self.k, "Standup notes.md"))
        self.assertEqual(notoj.load_md(dest)["tags"], ["arlyn"])

    def test_inside_a_kajero_an_import_is_tagged(self):
        notoj.NOTES_DIR = self.k
        _git(self.k, "init", "-q")
        src_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, src_dir, ignore_errors=True)
        src = os.path.join(src_dir, "outside.md")
        with open(src, "w", encoding="utf-8") as f:
            f.write("Outside thoughts\n")
        with unittest.mock.patch.object(notoj, "git_commit"):
            final = notoj.import_file(src)
        self.assertEqual(os.path.dirname(final), self.k)
        self.assertEqual(notoj.load_md(final)["tags"], ["arlyn"])

    def test_load_files_notes_on_startup(self):
        p = _kajero_note(self.vault, "Log.md", "Log", tags=["arlyn"])
        notes = notoj.load()
        self.assertEqual([n["path"] for n in notes],
                         [os.path.join(self.k, "Log.md")])
        self.assertFalse(os.path.exists(p))

    def test_an_external_tag_edit_is_filed_on_rescan(self):
        p = _kajero_note(self.vault, "Log.md", "Log")
        notes = notoj.load()
        snap = notoj.file_snapshot(self.vault)
        _set_tags(p, ["arlyn"])
        result, changed = notoj.incremental_update(
            notes, snap, notoj.file_snapshot(self.vault))
        self.assertTrue(changed)
        self.assertEqual([n["path"] for n in result],
                         [os.path.join(self.k, "Log.md")])

    def test_a_new_arrival_is_reported(self):
        _kajero_note(self.k, "Fresh.md", "Fresh")
        notoj.place_note(os.path.join(self.k, "Fresh.md"))
        self.assertEqual(notoj.KAJERO_MSGS,
                         ["Fresh: tagged #arlyn (new in arlyn/)"])

    def test_undoing_the_tag_that_filed_a_note_files_it_back(self):
        """The undo record holds the pre-move path; undo follows the move,
        and files the note out before committing, so the untagged commit
        can't make it look like a new arrival."""
        p = _kajero_note(self.vault, "Log.md", "Log")
        self.commit()
        added = notoj.add_tags_keep_date(p, ["arlyn"])
        act = {"kind": "tags", "path": p, "added": added, "mod": None}
        self.commit()
        moved, _ = notoj.place_note(p)
        self.commit()
        self.assertEqual(os.path.dirname(moved), self.k)
        with unittest.mock.patch.object(notoj, "git_commit",
                                        side_effect=lambda m: self.commit()):
            back = notoj.undo_action(act)
        self.assertEqual(back, p)
        self.assertEqual(notoj.load_md(p)["tags"], [])
        # A rescan after the commit leaves it where it is.
        self.assertEqual(notoj.place_note(p), (p, False))

    def test_redoing_the_tag_files_the_note_again(self):
        p = _kajero_note(self.vault, "Log.md", "Log")
        act = {"kind": "tags", "path": p, "added": ["arlyn"], "mod": None}
        with unittest.mock.patch.object(notoj, "git_commit"):
            dest = notoj.redo_action(act)
        self.assertEqual(dest, os.path.join(self.k, "Log.md"))
        self.assertEqual(act["path"], dest)

    def test_an_inline_hashtag_files_a_new_note(self):
        tmp = os.path.join(self.vault, ".new_x.md")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("---\nid: x\ncreated: 2026-01-01T00:00:00Z\n"
                    "modified: 2026-01-01T00:00:00Z\nversion: 1\ntags: []\n"
                    "---\n\nStandup notes #arlyn\n")
        dest = notoj.finalize_new_note(tmp)
        self.assertEqual(os.path.dirname(dest), self.k)


class TestKajeroStignore(unittest.TestCase):
    """A kajero synced as its own Syncthing folder is ignored by the folder
    enclosing the vault."""

    def setUp(self):
        self.root = tempfile.mkdtemp()            # the enclosing folder
        os.makedirs(os.path.join(self.root, ".stfolder"))
        self.vault = os.path.join(self.root, "dokumentoj", "notes")
        os.makedirs(self.vault)
        self.k = _make_kajero(self.vault, "arlyn")
        self._saved = notoj.NOTES_DIR
        notoj.NOTES_DIR = self.vault

    def tearDown(self):
        notoj.NOTES_DIR = self._saved
        shutil.rmtree(self.root, ignore_errors=True)

    def rules(self):
        with open(os.path.join(self.root, ".stignore"), encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines()
                    if ln and not ln.startswith("//")]

    def test_a_kajero_not_synced_alone_adds_no_rule(self):
        self.assertEqual(notoj.ensure_kajero_stignore(), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, ".stignore")))

    def test_a_kajero_with_its_own_stfolder_is_ignored_first(self):
        os.makedirs(os.path.join(self.k, ".stfolder"))
        with open(os.path.join(self.root, ".stignore"), "w") as f:
            f.write("!/dokumentoj/\n")
        self.assertEqual(notoj.ensure_kajero_stignore(), [self.k])
        self.assertEqual(self.rules(),
                         ["/dokumentoj/notes/arlyn", "!/dokumentoj/"])

    def test_the_rule_is_written_once(self):
        os.makedirs(os.path.join(self.k, ".stfolder"))
        notoj.ensure_kajero_stignore()
        self.assertEqual(notoj.ensure_kajero_stignore(), [])
        self.assertEqual(self.rules(), ["/dokumentoj/notes/arlyn"])

    def test_no_enclosing_folder_means_nothing_to_write(self):
        shutil.rmtree(os.path.join(self.root, ".stfolder"))
        os.makedirs(os.path.join(self.k, ".stfolder"))
        self.assertEqual(notoj.ensure_kajero_stignore(), [])

    def test_a_synced_kajero_refuses_another_machines_repo(self):
        """The kajero holds no repo here, but the machine running notoj inside
        it does; its .git must never be taken in."""
        os.makedirs(os.path.join(self.k, ".stfolder"))
        notoj.ensure_kajero_stignore()
        with open(os.path.join(self.k, ".stignore"), encoding="utf-8") as f:
            self.assertIn("/.git", f.read().splitlines())


class TestKajeroOwnRepoStignore(unittest.TestCase):
    """notoj opened on a kajero keeps its repo out of Syncthing from the
    start, even before the folder is shared: the first scan of a newly shared
    folder would otherwise carry the repo off."""

    def setUp(self):
        self.vault = tempfile.mkdtemp()
        self.k = _make_kajero(self.vault, "arlyn")
        self._saved = notoj.NOTES_DIR
        notoj.NOTES_DIR = self.k

    def tearDown(self):
        notoj.NOTES_DIR = self._saved
        shutil.rmtree(self.vault, ignore_errors=True)

    def test_the_rule_is_written_without_a_stfolder(self):
        self.assertTrue(notoj.ensure_stignore())
        with open(os.path.join(self.k, ".stignore"), encoding="utf-8") as f:
            self.assertIn("/.git", f.read().splitlines())

    def test_git_init_writes_the_rule_before_the_repo_exists(self):
        seen = []
        real_run = subprocess.run

        def run(cmd, *a, **kw):
            if cmd[:2] == ["git", "init"]:
                seen.append(os.path.exists(os.path.join(self.k, ".stignore")))
            return real_run(cmd, *a, **kw)

        with unittest.mock.patch.object(notoj.subprocess, "run", run):
            notoj.git_init()
        self.assertEqual(seen, [True])

    def test_a_plain_vault_still_gets_no_invented_stignore(self):
        notoj.NOTES_DIR = self.vault
        self.assertFalse(notoj.ensure_stignore())
        self.assertFalse(os.path.exists(os.path.join(self.vault, ".stignore")))


@unittest.skipUnless(shutil.which("vim"), "vim not installed")
class VimKajeroFollowTests(KajeroVaultCase):
    """gf on a [[link]] opens the note in whichever folder holds it."""

    def _follow(self, link):
        k = _make_kajero(self.vault, "arlyn")
        target = _kajero_note(k, "Meeting Log.md", "Meeting Log")
        src = _kajero_note(self.vault, "Root.md", "Root")
        with open(src, "a", encoding="utf-8") as f:
            f.write(f"[[{link}]]\n")
        helper = os.path.join(self.vault, "helper.vim")
        with open(helper, "w", encoding="utf-8") as f:
            f.write(notoj.NOTOJ_VIM_SCRIPT)
        out = os.path.join(self.vault, "out")
        env = dict(os.environ, NOTOJ_NOTES_DIR=self.vault)
        subprocess.run(["vim", "-N", "-u", "NONE", "-i", "NONE",
                        "-c", "source " + helper,
                        "-c", "call cursor(line('$'), 3)",
                        "-c", "call NotojFollow()",
                        "-c", f"call writefile([expand('%:p')], '{out}')",
                        "-c", "qa!", src],
                       env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30)
        with open(out, encoding="utf-8") as f:
            return f.read().strip(), target

    def test_a_link_opens_the_note_in_its_kajero(self):
        opened, target = self._follow("Meeting Log")
        self.assertEqual(opened, target)

    def test_an_unknown_link_opens_at_the_root(self):
        opened, _ = self._follow("Nowhere")
        self.assertEqual(opened, os.path.join(self.vault, "Nowhere.md"))


def _conflict_note(body_lines, modified="2026-10-12T05:00:00Z", version=1,
                   id_="abc", title="Brief"):
    return ("---\n"
            f"id: {id_}\ntitle: {title}\ncreated: 2026-10-12T04:00:00Z\n"
            f"modified: {modified}\nversion: {version}\n"
            "tags:\n  - arlyn\n---\n\n"
            + "\n".join([title] + body_lines) + "\n")


class TestMergeConflictTexts(unittest.TestCase):
    O = [f"line {i}" for i in range(1, 11)]

    def edit(self, lines, i, text):
        lines = list(lines)
        lines[i] = text
        return lines

    def test_merges_edits_to_different_lines(self):
        ours = self.edit(self.O, 8, "line 9 from the Mac")
        theirs = self.edit(self.O, 1, "line 2 from chau")
        out = notoj.merge_conflict_texts(
            _conflict_note(ours, "2026-10-12T05:02:53Z", 2),
            _conflict_note(theirs, "2026-10-12T04:56:23Z", 1),
            [_conflict_note(self.O)])
        self.assertIn("line 9 from the Mac", out)
        self.assertIn("line 2 from chau", out)
        self.assertIn("modified: 2026-10-12T05:02:53Z\n", out)
        self.assertIn("version: 3\n", out)

    def test_base_is_the_oldest_tied_version_not_the_losers_last_commit(self):
        # chau: O -> A1 -> A2 (A2 lost); the Mac: O -> B (won). Basing the
        # merge on A1 or A2 would read A1's edit as deleted by the Mac.
        older = self.edit(self.O, 0, "line 1 before O")
        a1 = self.edit(self.O, 1, "A1")
        a2 = self.edit(a1, 4, "A2")
        b = self.edit(self.O, 8, "B")
        history = [_conflict_note(v) for v in (b, a2, a1, self.O, older)]
        out = notoj.merge_conflict_texts(_conflict_note(b), _conflict_note(a2), history)
        body = out.split("\n---\n", 1)[1]
        for want in ("A1", "A2", "B", "line 1"):
            self.assertIn(want + "\n", body)
        self.assertNotIn("before O", body)

    def test_overlapping_edits_are_left_for_a_person(self):
        out = notoj.merge_conflict_texts(
            _conflict_note(self.edit(self.O, 3, "ours")),
            _conflict_note(self.edit(self.O, 3, "theirs")),
            [_conflict_note(self.O)])
        self.assertIsNone(out)

    def test_different_notes_or_titles_are_not_merged(self):
        a = _conflict_note(self.edit(self.O, 0, "x"))
        self.assertIsNone(notoj.merge_conflict_texts(
            a, _conflict_note(self.O, id_="other"), [_conflict_note(self.O)]))
        self.assertIsNone(notoj.merge_conflict_texts(
            a, _conflict_note(self.O, title="Other"), [_conflict_note(self.O)]))

    def test_no_history_means_no_merge(self):
        self.assertIsNone(notoj.merge_conflict_texts(
            _conflict_note(self.edit(self.O, 0, "x")),
            _conflict_note(self.edit(self.O, 9, "y")), []))

    def test_same_body_needs_no_history(self):
        out = notoj.merge_conflict_texts(
            _conflict_note(self.O, "2026-10-12T05:00:00Z", 4),
            _conflict_note(self.O, "2026-10-12T06:00:00Z", 2), [])
        self.assertIn("modified: 2026-10-12T06:00:00Z\n", out)
        self.assertIn("version: 5\n", out)


class TestAutoMergeConflicts(unittest.TestCase):
    O = [f"line {i}" for i in range(1, 11)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self._old = notoj.NOTES_DIR
        notoj.NOTES_DIR = self.d
        notoj._auto_merge_tried.clear()
        _git(self.d, "init", "-q")
        _git(self.d, "config", "user.name", "t")
        _git(self.d, "config", "user.email", "t@t")
        self.note = os.path.join(self.d, "Brief.md")
        self.copy = os.path.join(self.d, "Brief.sync-conflict-20261012-012633-3X7RBTB.md")
        self.write(self.note, self.O)
        _git(self.d, "add", "-A")
        _git(self.d, "commit", "-q", "-m", "base")

    def tearDown(self):
        notoj.NOTES_DIR = self._old
        self.tmp.cleanup()

    def write(self, path, lines):
        with open(path, "w", encoding="utf-8") as f:
            f.write(_conflict_note(lines))

    def lines_with(self, i, text):
        lines = list(self.O)
        lines[i] = text
        return lines

    def log(self):
        return subprocess.run(["git", "log", "--format=%s"], cwd=self.d,
                              capture_output=True, text=True).stdout.split("\n")

    def test_clean_conflict_is_merged_committed_and_removed(self):
        self.write(self.note, self.lines_with(8, "ours"))
        self.write(self.copy, self.lines_with(1, "theirs"))
        self.assertEqual(notoj.auto_merge_conflicts(), ["Brief"])
        self.assertFalse(os.path.exists(self.copy))
        text = open(self.note, encoding="utf-8").read()
        self.assertIn("ours\n", text)
        self.assertIn("theirs\n", text)
        self.assertEqual(self.log()[:2], ["merge conflict: Brief", "conflict copy: "
                         "Brief.sync-conflict-20261012-012633-3X7RBTB"])

    def test_merged_modified_survives_the_next_normalize(self):
        # Every machine must end on the same bytes: the merge's modified:
        # (the later side's) stands, rather than this machine's merge time.
        with open(self.note, "w", encoding="utf-8") as f:
            f.write(_conflict_note(self.lines_with(8, "ours"),
                                   modified="2026-10-12T05:00:00Z"))
        with open(self.copy, "w", encoding="utf-8") as f:
            f.write(_conflict_note(self.lines_with(1, "theirs"),
                                   modified="2026-10-12T06:00:00Z"))
        self.assertEqual(notoj.auto_merge_conflicts(), ["Brief"])
        merged = open(self.note, encoding="utf-8").read()
        notoj.normalize_external_note(self.note)
        self.assertIn("modified: 2026-10-12T06:00:00Z", merged)
        self.assertEqual(open(self.note, encoding="utf-8").read(), merged)

    def test_overlap_is_left_alone_and_not_retried(self):
        self.write(self.note, self.lines_with(3, "ours"))
        self.write(self.copy, self.lines_with(3, "theirs"))
        with unittest.mock.patch.object(notoj, "_note_versions",
                                        wraps=notoj._note_versions) as versions:
            self.assertEqual(notoj.auto_merge_conflicts(), [])
            self.assertEqual(notoj.auto_merge_conflicts(), [])
            self.assertEqual(versions.call_count, 1)
        self.assertTrue(os.path.exists(self.copy))

    def test_note_open_in_another_editor_is_skipped(self):
        self.write(self.note, self.lines_with(8, "ours"))
        self.write(self.copy, self.lines_with(1, "theirs"))
        with unittest.mock.patch.object(notoj, "edit_locked", return_value=True):
            self.assertEqual(notoj.auto_merge_conflicts(), [])
        self.assertTrue(os.path.exists(self.copy))

    def test_config_can_turn_it_off(self):
        self.write(self.note, self.lines_with(8, "ours"))
        self.write(self.copy, self.lines_with(1, "theirs"))
        with unittest.mock.patch.object(notoj, "config_bool", return_value=False):
            self.assertEqual(notoj.auto_merge_conflicts(), [])


# ---------------------------------------------------------------------------
# Recipe mode (R): parity with ch-UI's recipe tests, and the screen's state
# ---------------------------------------------------------------------------

class TestRecipeBlocks(unittest.TestCase):
    """Parity with ch-UI's NotojFormatTest recipe cases."""

    def test_follow_paragraphs(self):
        body = ("khubz\n\n    1 cup water\n    2 tsp yeast\n\nInstructions\n\n"
                "Make sponge: stir it all together and wait.\n15 minutes\n\n   \n\nBake it.")
        self.assertEqual(
            ["1 cup water\n2 tsp yeast",
             "Instructions\nMake sponge: stir it all together and wait.\n15 minutes", "Bake it."],
            notoj.recipe_blocks(body, "khubz"))

    def test_remove_markdown(self):
        body = ("# Soup\n\n- [ ] **salt** the [[pot|big pot]] for a long time now\n"
                "- [x] *stir* `well`, see [notes](http://a.b)\n* 2 * 3 cups")
        self.assertEqual(
            ["☐ salt the big pot for a long time now\n☑ stir well, see notes\n• 2 * 3 cups"],
            notoj.recipe_blocks(body, "Soup"))

    def test_short_only_note(self):
        self.assertEqual(["Soup"], notoj.recipe_blocks("Soup", "Soup"))
        self.assertEqual([], notoj.recipe_blocks("  \n\n ", "x"))

    def test_split_at_section_headings(self):
        body = ("SOUP\n(6 portions)\nINGREDIENTS\n\t∙\t2 cups lentils\n\t∙\tSalt\nSPICE LOAD\n"
                "\t∙\t2 tsp cumin\nMETHOD\n\t1.\tFry onions")
        blocks = notoj.recipe_blocks(body)
        self.assertEqual(["SOUP\n(6 portions)", "INGREDIENTS\n• 2 cups lentils\n• Salt",
                          "SPICE LOAD\n• 2 tsp cumin", "METHOD\n1. Fry onions"], blocks)
        self.assertEqual((1, 2), notoj.ingredient_blocks(blocks))

    def test_quantity_paragraphs_together(self):
        blocks = notoj.recipe_blocks(
            "600g flour\n\n420g water\n\nDay 1: Mix the ingredients together and leave them.")
        self.assertEqual(["600g flour\n420g water",
                          "Day 1: Mix the ingredients together and leave them."], blocks)
        self.assertEqual((0, 0), notoj.ingredient_blocks(blocks))

    def test_ingredient_blocks_without_heading(self):
        ib = notoj.ingredient_blocks
        self.assertEqual((0, 1), ib(["For the dal\n1 cup lentils\n3 cups water",
                                     "For the topping\nfew tbsp mustard seeds", "Rinse lentils."]))
        self.assertEqual((1, 1), ib(["Soup\ncooking time: 20 minutes",
                                     "onion\nmushroom\ncoconut milk", "Fry it all."]))
        self.assertEqual((0, 0), ib(["1 kilo chicken\n500 g bulghur",
                                     "boil the chicken\ncook the bulghur 10 minutes"]))
        self.assertIsNone(ib(["1. Combine 470 grams of flour.\n2. Process it.",
                              "5 minutes on broil\n10 min rest"]))
        self.assertIsNone(ib([]))
        self.assertEqual((1, 1), ib(["Knafeh\nkunafah", "▢ 1 cups water\n▢ 2 cups sugar\nsalt"]))
        self.assertEqual((0, 0), ib(["OATS\n∙\t¾ cup oats\n∙\t1½ cups milk\n∙\t2 tbsp jam\n∙\tDates\n"
                                     "∙\tNuts\n∙\tJam\n∙\tMint\n∙\tFew drops vanilla"]))

    def test_paginate(self):
        def fits(s):
            return len(s) <= 60 and s.count("\n") < 4
        pg = notoj.paginate
        self.assertEqual(["a\nb"], pg("a\nb", fits))
        self.assertEqual(["1\n2\n3\n4", "5\n6\n7"], pg("1\n2\n3\n4\n5\n6\n7", fits))
        self.assertEqual(["1\n2\n3", "4\n5"], pg("1\n2\n3\n4\n5", fits))
        long = "Stir it all together until smooth. Then leave it to rest. Bake at 450 F. for about an hour."
        self.assertEqual(["Stir it all together until smooth. Then leave it to rest.",
                          "Bake at 450 F. for about an hour."], pg(long, fits))
        steps = "3. " + "x" * 55 + "\n4. Discard the drippings and wipe out the bowl. Add the garlic and stir it."
        self.assertEqual(["3. " + "x" * 55, "4. Discard the drippings and wipe out the bowl.",
                          "Add the garlic and stir it."], pg(steps, fits))
        self.assertEqual(["x" * 90], pg("x" * 90, fits))
        self.assertEqual(["METHOD\n" + "x" * 58, "Serve"], pg("METHOD\n" + "x" * 58 + "\nServe", fits))

    def test_list_blocks_every_recipe(self):
        blocks = ["Mom\n2 cups chickpeas\n3 cloves garlic", "1. Beat it.",
                  "Anish\n400g chickpeas\n100g tahini", "1. Soak it.",
                  "notes\n2026-04 used 2 lemons\n2026-05 better"]
        self.assertEqual([0, 2], notoj.list_blocks(blocks))
        self.assertEqual([], notoj.list_blocks(["Just mix it."]))

    def test_recipe_tag(self):
        h = notoj.has_recipe_tag
        self.assertTrue(h(["receptoj"], "receptoj"))
        self.assertTrue(h(["Receptoj"], "#recipe, receptoj"))
        self.assertFalse(h(["work"], "recipe receptoj"))
        self.assertFalse(h([], "recipe"))
        self.assertTrue(h(["work"], " "))


class TestRecipeText(unittest.TestCase):
    """Parity with ch-UI's RecipeTextTest."""

    soup = [
        "INGREDIENTS\n∙\t2 cups green lentils, rinsed\n∙\t1 can chopped tomatoes\n∙\t2 fresh tomatoes, chopped\n"
        "∙\t3 tbsp olive oil / coconut oil\n∙\tSalt generously",
        "METHOD\n1.\tFry in olive oil for 8-10 min\n2.\tAdd fresh tomatoes, then canned tomatoes\n"
        "3.\tAdd lentils and salt, not the sauce",
    ]
    stew = [
        "INGREDIENTS\n• 2 onions\n• Salt",
        "SPICE LOAD\n• 2 tsp cumin\n• 1 tsp paprika\nDry ingredients:\n• 1 cup flour\n• 2 tsp yeast",
        "METHOD\n1. Fry onions, add all spices\n2. Stir in the dry ingredients",
    ]

    def setUp(self):
        self.items = notoj.recipe_ingredients(self.soup, [0])

    def named(self, text, frm=None):
        return [text[m.start:m.end] for m in notoj.recipe_mentions(text, 1, frm or self.items)]

    @staticmethod
    def lst(*lines):
        return notoj.recipe_ingredients(["\n".join(lines)], [0])

    def scaled(self, line, factor=2.0, is_list=True, frm=None):
        return notoj.recipe_scale(line, is_list, factor, frm if frm is not None else self.lst(line))

    def test_steps_name_the_ingredients(self):
        self.assertEqual(["olive oil", "fresh tomatoes", "canned tomatoes", "lentils", "salt"],
                         self.named(self.soup[1]))
        self.assertEqual(["black-eyed peas"],
                         self.named("Add black-eyed peas + stock", self.lst("3 cups black-eyed peas, soaked")))
        self.assertEqual(["flour"], self.named("Whisk the flour", self.lst("3 cups unbleached, all-purpose flour")))
        self.assertEqual([], self.named("Stir the paste", self.lst("2 tsp tomato paste")))

    def test_fresh_and_canned(self):
        lines = [m.uses[0].line for m in notoj.recipe_mentions(self.soup[1], 1, self.items)]
        self.assertEqual("∙\t2 fresh tomatoes, chopped", lines[1])
        self.assertEqual("∙\t1 can chopped tomatoes", lines[2])

    def test_same_thing_different_words(self):
        two = self.lst("3 fresh tomatoes", "2 cans of tomatoes", "1x sweetcorn, drained", "2 tsp Kashmiri chilli")

        def line(step):
            ms = notoj.recipe_mentions(step, 1, two)
            self.assertEqual(1, len(ms))
            self.assertEqual(1, len(ms[0].uses))
            return ms[0].uses[0].line
        self.assertEqual("2 cans of tomatoes", line("Add the canned tomatoes"))
        self.assertEqual("2 cans of tomatoes", line("Add tinned tomatoes"))
        self.assertEqual("3 fresh tomatoes", line("Add fresh tomatoes"))
        self.assertEqual("1x sweetcorn, drained", line("Add corn"))
        self.assertEqual("2 tsp Kashmiri chilli", line("More chili"))
        cinnamon = self.lst("1 tbsp ground cinnamon", "4 cinnamon sticks")
        self.assertEqual(["1 tbsp ground cinnamon", "4 cinnamon sticks"],
                         [m.uses[0].line for m in notoj.recipe_mentions(
                             "Add the cinnamon, then the cinnamon sticks", 1, cinnamon)])

    def test_titles_and_instructions_not_ingredients(self):
        self.assertEqual(["2 cups chickpeas"], [i.line for i in self.lst("Mom", "2 cups chickpeas")])
        self.assertEqual(["1 tsp salt"], [i.line for i in self.lst(
            "1 tsp salt", "Mix the dry ingredients and then knead until smooth")])
        self.assertEqual(["salt", "pepper", "butter"],
                         [w for i in self.lst("Salt, Pepper", "Butter") for w in sorted(i.words)])

    def test_amounts_only_when_step_leaves_them_out(self):
        def amounts(step, frm=None):
            frm = frm or self.items
            return [a[0] for a in notoj.recipe_amounts(step, notoj.recipe_mentions(step, 1, frm))]
        self.assertEqual(["3 tbsp olive oil / coconut oil"], amounts("Fry in olive oil"))
        self.assertEqual([], amounts("Fry in 2 tbsp olive oil"))
        self.assertEqual([], amounts("Add salt"))
        more = self.lst("1 large red, green or yellow bell pepper", "▢ optional — 1 tablespoon lemon juice",
                        "2 tsp salt to taste")
        self.assertEqual(["1 large red, green or yellow bell pepper", "1 tablespoon lemon juice", "2 tsp salt"],
                         amounts("Add peppers, lemon juice and salt", more))

    def test_heading_in_list_is_group(self):
        frm = notoj.recipe_ingredients(self.stew, [0, 1])
        found = notoj.recipe_mentions(self.stew[2], 2, frm)
        self.assertEqual(["onions", "all spices", "dry ingredients"],
                         [self.stew[2][m.start:m.end] for m in found])
        amounts = notoj.recipe_amounts(self.stew[2], found)
        self.assertEqual(["2 onions", "spices (2)", "dry ingredients (2)"], [a[0] for a in amounts])
        self.assertEqual(["2 tsp cumin", "1 tsp paprika"], amounts[1][1])
        ms = notoj.recipe_mentions("Mix all the ingredients", 2, frm)
        self.assertEqual(1, len(ms))
        self.assertEqual(5, len(ms[0].uses) - 1)

    def test_what_is_made_is_not_group(self):
        frm = notoj.recipe_ingredients(["For the dal\n1 cup lentils", "DOUGH\n2 cups flour"], [0, 1])
        self.assertEqual([], notoj.recipe_mentions("When the dal is done, roll the dough", 2, frm))

    def test_unused(self):
        self.assertEqual(["• Salt"], notoj.recipe_unused(self.stew))
        self.assertEqual([], notoj.recipe_unused(self.stew[:-1] + ["METHOD\nMix all ingredients"]))
        self.assertEqual([], notoj.recipe_unused(self.stew[:-1]))

    def test_durations(self):
        def seconds(text):
            return [d[2] for d in notoj.recipe_durations(text)]
        self.assertEqual([480], seconds("golden — 8-10 min"))
        self.assertEqual([2100, 90], seconds("about 35 to 40 minutes, then 90 seconds"))
        self.assertEqual([5400, 6300, 5400], seconds("1 1/2 hours, 1h45, 1 hour and 30 min"))
        self.assertEqual([60, 3600, 1800], seconds("for a minute, one hour, half an hour"))
        self.assertEqual([], seconds("a few minutes, 10 mint leaves, 2 days, 450 degrees, 24 h2o"))

    def test_scaling_a_list(self):
        s = self.scaled
        self.assertEqual("4 cups flour", s("2 cups flour"))
        self.assertEqual("1 cup flour", s("½ cup flour"))
        self.assertEqual("⅔ cup oil", s("1/3 cup oil"))
        self.assertEqual("2½ cups (500 g) lentils", s("1 1/4 cups (250 g) lentils"))
        self.assertEqual("12 tablespoons/180 ml olive oil", s("6 tablespoons/90 ml olive oil"))
        self.assertEqual("4-6 potatoes cut into 1/4 inch slices", s("2-3 potatoes cut into 1/4 inch slices"))
        self.assertEqual("20 mint leaves", s("10 mint leaves"))
        self.assertEqual("⅔-1 bunch cilantro", s("1/3-1/2 bunch cilantro"))
        self.assertEqual("30-60 g (3-6 tbsp) yeast", s("15-30 g (1.5-3 tbsp) yeast"))
        self.assertEqual("4 cans (15 oz) fava beans, drained", s("2 cans (15 oz) fava beans, drained"))
        self.assertEqual("4 cans fava beans (15 oz ea), drained", s("2 cans fava beans (15 oz ea), drained"))
        self.assertEqual("2 can chickpeas (250 g ea, drained)", s("1 can chickpeas (250 g ea, drained)"))
        self.assertEqual("Add 4 cans of beans (15 oz each)",
                         s("Add 2 cans of beans (15 oz each)", is_list=False, frm=self.lst("2 cans beans (15 oz ea)")))
        self.assertEqual([], notoj.recipe_mentions("Flatten each ball", 1, self.lst("2 cans beans (15 oz each)")))
        self.assertEqual("1 inch piece of ginger", s("0.5 inch piece of ginger"))
        self.assertEqual("8 inch piece of cinnamon", s("4 inch piece of cinnamon"))
        self.assertEqual("2 (24 ounce) can tomatoes", s("1 (24 ounce) can tomatoes"))
        self.assertEqual("1 onion", s("2 onion", 0.5))
        self.assertEqual("1 tablespoon oil", s("2 tablespoons oil", 0.5))
        self.assertEqual("300g flour", s("600g flour", 0.5))
        self.assertEqual("Serves 4", s("Serves 4"))

    def test_scaling_a_step(self):
        frm = self.lst("2 jalapeños", "4 cloves garlic", "1 tsp salt", "3 onions")

        def step(text):
            return self.scaled(text, is_list=False, frm=frm)
        self.assertEqual("Toss in 4 jalapeños and 6 cloves of garlic", step("Toss in 2 jalapeños and 3 cloves of garlic"))
        self.assertEqual("Add 2 tablespoons of salt", step("Add a tablespoon of salt"))
        self.assertEqual("1. Bake at 450 F for 2-3 minutes", step("1. Bake at 450 F for 2-3 minutes"))
        self.assertEqual("Roll 8 balls, 2 inches wide, for 10 minutes; onions next",
                         step("Roll 8 balls, 2 inches wide, for 10 minutes; onions next"))
        self.assertEqual("Cut 2 inch onions, fry 5 minutes salt", step("Cut 2 inch onions, fry 5 minutes salt"))
        self.assertEqual("Al - then a long step", step("Al - then a long step"))

    def test_not_scaled_is_untouched(self):
        self.assertEqual(self.soup[0], notoj.recipe_scale(self.soup[0], True, 1.0, self.items))

class TestRecipeScreen(unittest.TestCase):
    """Recipe mode's state apart from curses: wrapping, pages, the
    ingredients detour, ticks, scaling and the timer."""

    body = ("Lentil soup recipe\n\nINGREDIENTS\n  2 cups lentils\n  1 onion, chopped\n  Salt\n\n"
            "SPICES\n  1 tsp cumin\n  1 tsp paprika\n\n"
            "1. Onion: Fry the onion for 8-10 minutes.\n\n"
            "2. Spices: Add the spices and cook 1 minute.\n\n"
            "3. Lentils: Add the lentils and salt, simmer 30 minutes.\n\n#receptoj\n")

    def screen(self, width=40, height=10):
        notoj._recipe_ticked.clear()
        rs = notoj.RecipeScreen(make_note(title="Lentil soup recipe", content=self.body, path="/tmp/soup.md"))
        rs.resize(width, height)
        return rs

    def test_wrap_offsets_cover_the_text(self):
        text = "Fry the onion until soft\nthen add salt"
        rows = notoj.recipe_wrap(text, 10)
        self.assertEqual(["Fry the", "onion", "until soft", "then add", "salt"], [text[a:b] for a, b in rows])
        self.assertEqual(["abcd", "efgh", "ij"], ["abcdefghij"[a:b] for a, b in notoj.recipe_wrap("abcdefghij", 4)])
        self.assertEqual([(0, 0)], notoj.recipe_wrap("", 5))

    def test_amounts_take_a_second_line_only_when_needed(self):
        amounts = [("2 onions", []), ("1 tsp cumin", []), ("3 tbsp oil", [])]
        self.assertEqual(["2 onions  ·  1 tsp cumin  ·  3 tbsp oil"], notoj.recipe_amount_lines(amounts, 44))
        self.assertEqual(["2 onions  ·  1 tsp cumin", "·  3 tbsp oil"], notoj.recipe_amount_lines(amounts, 25))
        # never a third: the rest stays on the second, to be clipped
        self.assertEqual(["2 onions", "·  1 tsp cumin  ·  3 tbsp oil"], notoj.recipe_amount_lines(amounts, 10))

    def test_pages_follow_blocks_and_title_is_dropped(self):
        rs = self.screen()
        self.assertEqual("INGREDIENTS\n2 cups lentils\n1 onion, chopped\nSalt", rs.pages[0][2])
        self.assertTrue(rs.pages[2][2].startswith("1. Onion"))
        self.assertEqual("1 / 6", rs.count_label())

    def test_small_screen_splits_a_block(self):
        rs = self.screen(width=20, height=2)
        self.assertGreater(len(rs.pages), 6)
        for _b, _s, text in rs.pages:
            self.assertTrue(rs.fits(text) or "\n" not in text, text)

    def test_j_and_k_go_down_lines_then_across_pages(self):
        rs = self.screen()
        rs.down(); rs.down()
        self.assertEqual((0, 2), (rs.index, rs.line_cur))      # the last ingredient line
        rs.down()
        self.assertEqual((1, 0), (rs.index, rs.line_cur))      # onto the next page
        rs.up()
        self.assertEqual((0, 2), (rs.index, rs.line_cur))      # back onto the last line
        rs.go(2)
        rs.down()
        self.assertEqual(3, rs.index)                          # a step: a page at a time
        rs.up()
        self.assertEqual(2, rs.index)

    def test_links_on_a_page_in_reading_order(self):
        notoj._recipe_ticked.clear()
        body = ("Pilaf recipe\n\nINGREDIENTS\n  1 cup rice\n\n"
                "1. Rice: Cook the rice as in [[Plain rice recipe]], see https://example.com/rice. "
                "Serve with [the yogurt](Yogurt sauce.md) or [a video](https://youtu.be/x).\n")
        rs = notoj.RecipeScreen(make_note(title="Pilaf recipe", content=body, path="/tmp/pilaf.md"))
        rs.resize(200, 20)
        rs.go(1)
        text = rs.page()[2]
        got = [(k, t, text[a:b]) for a, b, k, t in rs.links()]
        # pages show links by their labels
        self.assertEqual([
            ("note", "Plain rice recipe.md", "Plain rice recipe"),
            ("url", "https://example.com/rice", "https://example.com/rice"),
            ("note", "Yogurt sauce.md", "the yogurt"),
            ("url", "https://youtu.be/x", "a video"),
        ], got)
        self.assertEqual([("rice", "note", "Plain rice.md")],
                         notoj.recipe_raw_links("[[Plain rice|rice]] ![pic](a.png) [x](y.md)"))
        rs.go(0)
        self.assertEqual([], rs.links())

    def test_find_wraps_and_comes_back_to_the_only_match(self):
        rs = self.screen()
        self.assertEqual(3, rs.find("SPICES and"))             # case ignored
        rs.go(4)
        self.assertEqual(2, rs.find("onion for"))             # wraps past the end
        self.assertEqual(3, rs.find("cook 1", step=-1))
        rs.go(2)
        self.assertEqual(2, rs.find("onion for"))             # n on the only page holding it
        self.assertEqual(2, rs.find("onion for", include_current=True))
        self.assertIsNone(rs.find("saffron"))

    def test_undo_and_redo_ticks(self):
        rs = self.screen()
        rs.toggle_tick()
        rs.down()
        rs.toggle_tick()
        self.assertEqual(2, len(rs.ticked))
        self.assertEqual("1 onion, chopped", rs.undo_tick())
        self.assertEqual(1, len(rs.ticked))
        self.assertEqual("2 cups lentils", rs.undo_tick())
        self.assertIsNone(rs.undo_tick())
        self.assertEqual("2 cups lentils", rs.undo_tick(redo=True))
        self.assertEqual(1, len(rs.ticked))
        rs.toggle_tick()                                       # a new tick drops the redos
        self.assertIsNone(rs.undo_tick(redo=True))

    def test_file_line_is_where_the_page_starts(self):
        text = "---\ntags:\n  - receptoj\n---\n" + self.body
        lines = text.split("\n")
        for w, h in ((40, 10), (20, 2)):
            rs = self.screen(width=w, height=h)
            for i in range(len(rs.pages)):
                rs.go(i)
                first = rs.page()[2].split("\n")[0].strip()
                at = rs.file_line(text)
                self.assertIsNotNone(at, first)
                self.assertIn(first, lines[at - 1], (w, h, i))
        rs = self.screen()
        rs.go(2)
        self.assertEqual(16, rs.file_line(text))

    def test_ingredients_detour_returns_to_the_step(self):
        rs = self.screen()
        self.assertFalse(rs.open_ingredients())        # nothing before the list
        rs.turn(1); rs.turn(1); rs.turn(1)
        self.assertTrue(rs.page()[2].startswith("2. Spices"))
        self.assertTrue(rs.open_ingredients())
        self.assertEqual(0, rs.index)
        self.assertEqual("1 / 2", rs.count_label())
        rs.turn(1)
        self.assertEqual(1, rs.index)
        rs.turn(1)                                     # past the list: back to the step
        self.assertTrue(rs.page()[2].startswith("2. Spices"))
        self.assertIsNone(rs.return_to)
        rs.open_ingredients()
        self.assertTrue(rs.step_back())
        self.assertTrue(rs.page()[2].startswith("2. Spices"))
        self.assertFalse(rs.step_back())

    def test_mentions_amounts_and_times_on_a_step(self):
        rs = self.screen()
        rs.go(3)
        text = rs.page()[2]
        # the step label "Spices:" names the group too, as on the phone
        self.assertEqual(["Spices", "spices"], [text[m.start:m.end] for m in rs.mentions()])
        self.assertEqual([("spices (2)", ["1 tsp cumin", "1 tsp paprika"])], rs.amounts())
        self.assertEqual([60], [d[2] for d in rs.durations()])

    def test_ticks_survive_scaling_and_leaving(self):
        rs = self.screen()
        rs.move_cursor(1)
        self.assertTrue(rs.toggle_tick())
        self.assertEqual({"0:1 onion, chopped"}, rs.ticked)
        rs.scale_next()
        self.assertEqual("2×", rs.factor_label())
        self.assertIn("4 cups lentils", rs.page()[2])
        self.assertEqual("0:1 onion, chopped", rs.tick_lines()[1][2])
        again = notoj.RecipeScreen(make_note(title="Lentil soup recipe", content=self.body, path="/tmp/soup.md"))
        self.assertEqual({"0:1 onion, chopped"}, again.ticked)

    def test_a_heading_line_is_not_tickable(self):
        rs = self.screen()
        self.assertEqual(["2 cups lentils", "1 onion, chopped", "Salt"],
                         [rs.page()[2][a:b] for a, b, _k in rs.tick_lines()])

    def test_new_body_keeps_the_place(self):
        rs = self.screen()
        rs.go(4)
        rs.set_body(self.body.replace("Fry the onion", "Fry the onion gently"))
        self.assertTrue(rs.page()[2].startswith("3. Lentils"))

    def test_timer_replaced_only_by_a_second_press(self):
        saved = dict(notoj._recipe_timer)
        try:
            with unittest.mock.patch.object(notoj.threading, "Timer") as timer:
                notoj._recipe_timer.update(end=None, replace_until=0.0)
                self.assertEqual("timer 10:00 started", notoj.recipe_start_timer(600, "soup", now=0))
                with unittest.mock.patch.object(notoj.time, "monotonic", return_value=60):
                    self.assertIn("9:00 left", notoj.recipe_start_timer(60, "soup", now=60))
                    self.assertEqual("timer 1:00 started", notoj.recipe_start_timer(60, "soup", now=61))
                self.assertEqual(2, timer.call_count)
        finally:
            notoj._recipe_timer.clear()
            notoj._recipe_timer.update(saved)

    def test_duration_format(self):
        self.assertEqual("0:59", notoj.recipe_format_duration(58.2))
        self.assertEqual("1:30:00", notoj.recipe_format_duration(5400))

    def test_typed_scale(self):
        rs = self.screen()
        rs.set_factor(5)
        self.assertEqual("5×", rs.factor_label())
        self.assertIn("10 cups lentils", rs.page()[2])
        rs.set_factor(1.5)
        self.assertEqual("1½×", rs.factor_label())
        self.assertIn("3 cups lentils", rs.page()[2])
        rs.scale_next()                       # from a typed factor, s goes back to 1×
        self.assertEqual("1×", rs.factor_label())
        rs.scale_next()
        self.assertEqual("2×", rs.factor_label())



class TestRecipeZoom(unittest.TestCase):
    """Zooming gnome-terminal for recipe mode, with the X11 and D-Bus tools
    faked."""

    def test_steps_leave_the_target_columns(self):
        # measured: a 1444 px, 143-column window on a 1920 px screen went
        # 136, 112, 95, 79, 65 columns — 1.2× a step
        self.assertEqual(6, notoj.recipe_zoom_steps(143, 1444, 1920, 60))
        self.assertEqual(5, notoj.recipe_zoom_steps(143, 1444, 1920, 70))
        self.assertEqual(0, notoj.recipe_zoom_steps(60, 600, 600, 60))
        self.assertEqual(0, notoj.recipe_zoom_steps(0, 1444, 1920, 60))

    def fake_x(self, maximized=False):
        state = "_NET_WM_STATE(ATOM) = _NET_WM_STATE_MAXIMIZED_HORZ" if maximized else "_NET_WM_STATE(ATOM) ="
        answers = {
            "_NET_ACTIVE_WINDOW": "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x4600006",
            "_GTK_WINDOW_OBJECT_PATH": '_GTK_WINDOW_OBJECT_PATH(UTF8_STRING) = "/org/gnome/Terminal/window/3"\n' + state,
            "_NET_WORKAREA": "_NET_WORKAREA(CARDINAL) = 0, 27, 1920, 1053, 0, 27, 1920, 1053",
            "xwininfo": "  Width: 1444\n  Height: 923",
        }
        calls = []
        # the window as gnome-terminal sizes it: grown by the zoom-ins, shrunk
        # (keeping the grid) by the zoom-outs, sized back by wmctrl
        win = {"size": "  Width: 1444\n  Height: 923"}

        def cmd(argv):
            calls.append(argv)
            if "org.gtk.Actions.Activate" in argv:
                win["size"] = ("  Width: 1899\n  Height: 999" if "zoom-in" in argv
                               else "  Width: 664\n  Height: 353")
            elif argv[0] == "wmctrl":
                w, h = argv[-1].split(",")[3:]
                win["size"] = "  Width: %s\n  Height: %s" % (w, h)
            elif argv[:2] == ["xwininfo", "-id"]:
                return win["size"]
            for k, v in answers.items():
                if k in argv or argv[0] == k:
                    return v
            return ""
        return cmd, calls

    def env(self):
        return unittest.mock.patch.dict(os.environ, {"GNOME_TERMINAL_SCREEN": "/org/gnome/Terminal/screen/x",
                                                     "DISPLAY": ":0"})

    def test_finds_the_window_and_its_sizes(self):
        cmd, _calls = self.fake_x()
        with self.env(), unittest.mock.patch.object(notoj, "_recipe_cmd", cmd), \
                unittest.mock.patch.object(notoj.shutil, "which", return_value="/usr/bin/x"):
            win = notoj.gnome_terminal_window()
        self.assertEqual({"path": "/org/gnome/Terminal/window/3", "xid": "0x4600006", "width": 1444,
                          "height": 923, "screen": 1920, "maximized": False}, win)

    def test_not_gnome_terminal(self):
        with unittest.mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True):
            self.assertIsNone(notoj.gnome_terminal_window())
            self.assertIsNone(notoj.recipe_zoom_in(60))

    def zoom_round(self, maximized, wmctrl=True):
        cmd, calls = self.fake_x(maximized)
        size = os.terminal_size((143, 47))
        writes = []

        def which(tool):
            return None if tool == "wmctrl" and not wmctrl else "/usr/bin/" + tool
        with self.env(), unittest.mock.patch.object(notoj, "_recipe_cmd", cmd), \
                unittest.mock.patch.object(notoj.shutil, "which", which), \
                unittest.mock.patch.object(notoj.os, "get_terminal_size", return_value=size), \
                unittest.mock.patch.object(notoj.os, "write", lambda fd, b: writes.append(b)), \
                unittest.mock.patch.object(notoj.time, "sleep"):
            zoom = notoj.recipe_zoom_in(60)
            notoj.recipe_zoom_out(zoom)
        actions = [c[c.index("org.gtk.Actions.Activate") + 1] for c in calls if "org.gtk.Actions.Activate" in c]
        resized = [c for c in calls if c[0] == "wmctrl"]
        return zoom, actions, writes, resized

    def test_zooms_in_and_back_out_and_restores_the_window(self):
        zoom, actions, writes, resized = self.zoom_round(maximized=False)
        self.assertEqual(6, zoom["n"])
        self.assertEqual(["zoom-in"] * 6 + ["zoom-out"] * 6, actions)
        self.assertEqual([["wmctrl", "-ir", "0x4600006", "-e", "0,-1,-1,1444,923"]], resized)
        self.assertEqual([], writes)

    def test_without_wmctrl_the_grid_is_restored_by_escape(self):
        _zoom, _actions, writes, resized = self.zoom_round(maximized=False, wmctrl=False)
        self.assertEqual([], resized)
        self.assertEqual([b"\x1b[8;47;143t"], writes)

    def test_a_maximized_window_keeps_its_size(self):
        _zoom, actions, writes, resized = self.zoom_round(maximized=True)
        self.assertEqual(["zoom-in"] * 6 + ["zoom-out"] * 6, actions)
        self.assertEqual(([], []), (writes, resized))

    def test_zoom_out_of_nothing_does_nothing(self):
        notoj.recipe_zoom_out(None)

    def test_restore_is_sized_again_when_a_late_zoom_undoes_it(self):
        # looks at the window: zoomed, shrinking, shrunk, then (after the
        # first wmctrl) one late shrink before the size holds
        looks = iter(["1899 999", "1119 591", "664 353", "664 353", "664 353", "664 353",
                      "664 353", "1444 919", "1444 919", "1444 919"])
        resized = []

        def cmd(argv):
            if argv[0] == "wmctrl":
                resized.append(argv[-1])
                return ""
            w, h = next(looks, "1444 919").split()
            return "Width: %s\nHeight: %s" % (w, h)
        zoom = {"xid": "0x1", "zoomed": (1899, 999)}
        with unittest.mock.patch.object(notoj, "_recipe_cmd", cmd), \
                unittest.mock.patch.object(notoj.time, "sleep"):
            notoj._recipe_restore(zoom, 1444, 923)
        self.assertEqual(["0,-1,-1,1444,923"] * 2, resized)

    def focus(self, zoom, focused, active):
        calls = []

        def cmd(argv):
            calls.append(argv)
            return "_NET_ACTIVE_WINDOW(WINDOW): window id # %s" % active if argv[0] == "xprop" else ""
        with unittest.mock.patch.object(notoj, "_recipe_cmd", cmd), \
                unittest.mock.patch.object(notoj.shutil, "which", return_value="/usr/bin/wmctrl"), \
                unittest.mock.patch.object(notoj.time, "sleep"):
            notoj.recipe_zoom_focus(zoom, focused)
        return [c[-1] for c in calls if c[0] == "wmctrl"]

    def zoomed(self, **kw):
        z = {"xid": "0x4600006", "width": 1444, "height": 923, "maximized": False,
             "zoomed": (1899, 999), "n": 6}
        z.update(kw)
        return z

    def test_another_tab_gets_the_old_size_and_coming_back_grows_it(self):
        z = self.zoomed()
        self.assertEqual(["0,-1,-1,1444,923"], self.focus(z, False, "0x4600006"))
        self.assertTrue(z["shrunk"])
        self.assertEqual(["0,-1,-1,1899,999"], self.focus(z, True, "0x4600006"))
        self.assertFalse(z["shrunk"])
        self.assertEqual([], self.focus(z, True, "0x4600006"))   # already grown

    def test_another_window_leaves_it_alone(self):
        z = self.zoomed()
        self.assertEqual([], self.focus(z, False, "0x2a00003"))  # alt-tab
        self.assertEqual([], self.focus(z, True, "0x4600006"))
        self.assertEqual([], self.focus(self.zoomed(maximized=True), False, "0x4600006"))
        self.assertEqual([], self.focus(None, False, "0x4600006"))


class TestRecipeTimerOutside(unittest.TestCase):
    """The timer once recipe mode is left: the notes list's header, the
    beep when it ends, and the question before quitting."""

    def setUp(self):
        self.saved = dict(notoj._recipe_timer)

    def tearDown(self):
        notoj._recipe_timer.clear()
        notoj._recipe_timer.update(self.saved)

    def test_label_counts_down_then_rings_until_dismissed(self):
        notoj._recipe_timer.update(end=100.0, title="Mujaddara recipe", alerted=False)
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=40.0):
            self.assertEqual("⏲ 1:00 Mujaddara recipe", notoj.recipe_timer_label())
            self.assertFalse(notoj.recipe_timer_ringing())
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=500.0):
            self.assertTrue(notoj.recipe_timer_ringing())      # however long it's left
            self.assertEqual("⏲ done: Mujaddara recipe", notoj.recipe_timer_label())
            notoj.recipe_timer_dismiss()
            self.assertFalse(notoj.recipe_timer_ringing())
            self.assertEqual("", notoj.recipe_timer_label())

    def test_alarm_sound_repeats_until_dismissed(self):
        notoj._recipe_timer.update(end=100.0, title="Soup", alerted=False, token=7)
        played = []

        def run(argv, **kw):
            played.append(argv)
            if len(played) == 3:
                notoj.recipe_timer_dismiss()
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=101.0), \
                unittest.mock.patch.object(notoj.time, "sleep"), \
                unittest.mock.patch.object(notoj.shutil, "which", return_value="/usr/bin/paplay"), \
                unittest.mock.patch.object(notoj.os.path, "exists", return_value=True), \
                unittest.mock.patch.object(notoj.subprocess, "run", run):
            notoj._recipe_alarm_ring(7)
        self.assertEqual(3, len(played))
        self.assertEqual(["/usr/bin/paplay", notoj.RECIPE_ALARM_SOUND], played[0])

    def test_a_new_timer_silences_the_old_alarm(self):
        notoj._recipe_timer.update(end=100.0, alerted=False, token=8)
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=101.0), \
                unittest.mock.patch.object(notoj.subprocess, "run") as run:
            notoj._recipe_alarm_ring(7)                        # an older timer's ringer
        run.assert_not_called()

    def test_long_titles_are_cut(self):
        notoj._recipe_timer.update(end=100.0, title="A" * 40, alerted=False)
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=99.0):
            self.assertEqual("⏲ 0:01 " + "A" * 23 + "…", notoj.recipe_timer_label())

    def test_quit_asks_only_while_a_timer_runs(self):
        notoj._recipe_timer.update(end=None, alerted=True)
        with unittest.mock.patch.object(notoj, "confirm_screen") as ask:
            self.assertTrue(notoj.recipe_timer_quit_ok(None))
            ask.assert_not_called()
        notoj._recipe_timer.update(end=100.0, title="Soup", alerted=False)
        with unittest.mock.patch.object(notoj.time, "monotonic", return_value=40.0), \
                unittest.mock.patch.object(notoj, "confirm_screen", return_value=False) as ask:
            self.assertFalse(notoj.recipe_timer_quit_ok(None))
            self.assertIn("1:00 left (Soup)", ask.call_args[0][1][0])

    def test_idle_list_wakes_each_second_for_the_countdown(self):
        state = {"_hist_fetching": None, "_hist_dirty": False}
        notoj._recipe_timer.update(end=None, alerted=True)
        self.assertEqual(2000, notoj.input_timeout_ms(state, False))
        notoj._recipe_timer.update(end=time.monotonic() + 60, alerted=False)
        self.assertEqual(1000, notoj.input_timeout_ms(state, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
