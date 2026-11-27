"""Tests for rpycdec.translate module"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import renpy.ast
from rpycdec.translate import (
    DialogueTranslation,
    StringTranslation,
    TranslationExtractor,
    TranslationMemory,
    dialogue_is_translated,
    elide_filename,
    get_translation_filename,
    load_translations,
    parse_tl_file,
    quote_unicode,
    say_literal,
    translation_stats,
    unique_identifier,
    unquote,
    write_dialogue_translations,
    write_string_translations,
)


def make_memory(*, dialogues=None, strings=None, name="script.rpy"):
    """Build a one-file TranslationMemory for the writer tests."""
    return TranslationMemory(by_file={name: (dialogues or {}, strings or {})})


class TestGetTranslationFilename(unittest.TestCase):
    """Tests for get_translation_filename()"""

    def test_rpyc_to_rpy(self):
        self.assertEqual(get_translation_filename("script.rpyc"), "script.rpy")

    def test_rpymc_to_rpym(self):
        self.assertEqual(get_translation_filename("script.rpymc"), "script.rpym")

    def test_subdirectory_preserved(self):
        """Directory structure should be preserved (was a bug: basename stripped dirs)"""
        self.assertEqual(get_translation_filename("sub/intro.rpyc"), "sub/intro.rpy")

    def test_nested_subdirectory_preserved(self):
        self.assertEqual(
            get_translation_filename("a/b/c/script.rpyc"), "a/b/c/script.rpy"
        )

    def test_rpym_unchanged(self):
        self.assertEqual(get_translation_filename("script.rpym"), "script.rpym")

    def test_rpy_unchanged(self):
        self.assertEqual(get_translation_filename("script.rpy"), "script.rpy")


class TestElideFilename(unittest.TestCase):
    def test_strips_game_dir(self):
        result = elide_filename("/game/script.rpyc", "/game")
        self.assertEqual(result, "script.rpy")

    def test_rpymc_to_rpym(self):
        result = elide_filename("/game/script.rpymc", "/game")
        self.assertEqual(result, "script.rpym")

    def test_no_game_dir(self):
        result = elide_filename("script.rpyc")
        self.assertEqual(result, "script.rpy")


class TestQuoteUnicode(unittest.TestCase):
    def test_backslash(self):
        self.assertEqual(quote_unicode("a\\b"), "a\\\\b")

    def test_double_quote(self):
        self.assertEqual(quote_unicode('say "hi"'), 'say \\"hi\\"')

    def test_newline(self):
        self.assertEqual(quote_unicode("line1\nline2"), "line1\\nline2")

    def test_plain_string(self):
        self.assertEqual(quote_unicode("hello"), "hello")


class TestUniqueIdentifier(unittest.TestCase):
    def test_no_label(self):
        result = unique_identifier(None, "abcd1234")
        self.assertEqual(result, "abcd1234")

    def test_with_label(self):
        result = unique_identifier("start", "abcd1234")
        self.assertEqual(result, "start_abcd1234")

    def test_label_dot_replaced(self):
        result = unique_identifier("chapter.one", "abcd1234")
        self.assertEqual(result, "chapter_one_abcd1234")

    def test_collision_appends_index(self):
        existing = {"start_abcd1234"}
        result = unique_identifier("start", "abcd1234", existing)
        self.assertEqual(result, "start_abcd1234_1")

    def test_multiple_collisions(self):
        existing = {"start_abcd1234", "start_abcd1234_1"}
        result = unique_identifier("start", "abcd1234", existing)
        self.assertEqual(result, "start_abcd1234_2")


class TestTranslationExtractor(unittest.TestCase):
    def _make_say_node(self, who, what, filename="script.rpyc", linenumber=1):
        node = renpy.ast.Say(loc=(filename, linenumber))
        node.who = who
        node.what = what
        node.interact = True
        node.identifier = None
        node.explicit_identifier = False
        node.attributes = None
        node.temporary_attributes = None
        node.arguments = None
        node.with_ = None
        return node

    def test_extract_say_dialogue(self):
        extractor = TranslationExtractor()
        node = self._make_say_node("e", "Hello world.")
        extractor.extract_file("script.rpyc", [node])
        self.assertEqual(len(extractor.dialogues), 1)
        d = extractor.dialogues[0]
        self.assertEqual(d.who, "e")
        self.assertEqual(d.what, "Hello world.")
        self.assertEqual(d.filename, "script.rpyc")

    def test_extract_say_no_speaker(self):
        extractor = TranslationExtractor()
        node = self._make_say_node(None, "A narrator line.")
        extractor.extract_file("script.rpyc", [node])
        self.assertEqual(len(extractor.dialogues), 1)
        self.assertIsNone(extractor.dialogues[0].who)

    def test_no_say_no_dialogue(self):
        extractor = TranslationExtractor()
        extractor.extract_file("script.rpyc", [])
        self.assertEqual(len(extractor.dialogues), 0)
        self.assertEqual(len(extractor.strings), 0)

    def test_identifier_generated(self):
        extractor = TranslationExtractor()
        node = self._make_say_node("e", "Hello.")
        extractor.extract_file("script.rpyc", [node])
        self.assertIsNotNone(extractor.dialogues[0].identifier)
        self.assertIsInstance(extractor.dialogues[0].identifier, str)

    def _make_translate_say(self, who, what, identifier, linenumber=1):
        node = renpy.ast.TranslateSay(("script.rpyc", linenumber))
        node.who = who
        node.what = what
        node.identifier = identifier
        return node

    def test_translate_say_keeps_its_own_identifier(self):
        """The game already numbered the line, so its id is reused as is."""
        extractor = TranslationExtractor()
        node = self._make_translate_say("hin", "*Sniffles*...", "bohin1_1_11d68350")
        extractor.extract_file("script.rpyc", [node])

        self.assertEqual(len(extractor.dialogues), 1)
        dialogue = extractor.dialogues[0]
        self.assertEqual(dialogue.identifier, "bohin1_1_11d68350")
        self.assertEqual(dialogue.what, "*Sniffles*...")
        self.assertEqual(dialogue.code, 'hin "*Sniffles*..."')

    def test_translate_say_without_text_is_ignored(self):
        """`translate say "old" "new"` has no what/identifier to work from."""
        extractor = TranslationExtractor()
        node = renpy.ast.TranslateSay(("script.rpyc", 1))
        node.old = "Hello"
        node.new = "Bonjour"
        extractor.extract_file("script.rpyc", [node])
        self.assertEqual(extractor.dialogues, [])

    def test_multiline_text_stays_on_one_comment_line(self):
        extractor = TranslationExtractor()
        node = self._make_translate_say("hin", "one\ntwo", "start_ab12")
        extractor.extract_file("script.rpyc", [node])
        self.assertEqual(extractor.dialogues[0].code, 'hin "one\\ntwo"')

    def test_duplicate_identifiers_are_dropped(self):
        extractor = TranslationExtractor()
        first = self._make_translate_say("e", "One.", "start_ab12", linenumber=1)
        again = self._make_translate_say("e", "One.", "start_ab12", linenumber=2)
        extractor.extract_file("script.rpyc", [first, again])
        self.assertEqual(len(extractor.dialogues), 1)


class TestWriteDialogueTranslations(unittest.TestCase):
    def test_writes_dialogue_file(self):
        dialogues = [
            DialogueTranslation(
                identifier="start_abcd1234",
                filename="script.rpyc",
                linenumber=5,
                who="e",
                what="Hello.",
                code='e "Hello."',
            )
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                dialogues, tmpdir, "chinese", empty_translation=False
            )
            tl_file = os.path.join(tmpdir, "script.rpy")
            self.assertTrue(os.path.exists(tl_file))
            with open(tl_file) as f:
                content = f.read()
            self.assertIn("translate chinese start_abcd1234:", content)
            self.assertIn('e "Hello."', content)
            self.assertIn("# TODO", content)

    def test_preserves_subdirectory_structure(self):
        """Translation files should mirror the source directory structure"""
        dialogues = [
            DialogueTranslation(
                identifier="intro_abcd1234",
                filename="sub/intro.rpyc",
                linenumber=3,
                who=None,
                what="Welcome.",
                code='"Welcome."',
            )
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                dialogues, tmpdir, "chinese", empty_translation=False
            )
            tl_file = os.path.join(tmpdir, "sub", "intro.rpy")
            self.assertTrue(
                os.path.exists(tl_file),
                f"Expected {tl_file} to exist (subdirectory structure not preserved)",
            )

    def test_empty_translation(self):
        dialogues = [
            DialogueTranslation(
                identifier="start_abcd1234",
                filename="script.rpyc",
                linenumber=1,
                who="e",
                what="Hello.",
                code='e "Hello."',
            )
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                dialogues, tmpdir, "chinese", empty_translation=True
            )
            with open(os.path.join(tmpdir, "script.rpy")) as f:
                content = f.read()
            self.assertIn('e ""', content)


class TestWriteStringTranslations(unittest.TestCase):
    def test_writes_strings_file(self):
        strings = [StringTranslation(filename="script.rpyc", linenumber=2, text="Play")]
        with tempfile.TemporaryDirectory() as tmpdir:
            stats = write_string_translations(
                strings, tmpdir, "chinese", empty_translation=False
            )
            self.assertEqual((stats.written, stats.kept), (1, 0))
            tl_file = os.path.join(tmpdir, "strings.rpy")
            self.assertTrue(os.path.exists(tl_file))
            with open(tl_file) as f:
                content = f.read()
            self.assertIn("translate chinese strings:", content)
            self.assertIn('old "Play"', content)
            self.assertIn('new "Play"', content)
            self.assertIn("# TODO", content)

    def test_empty_strings_not_written(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            stats = write_string_translations([], tmpdir, "chinese")
            self.assertEqual((stats.written, stats.kept), (0, 0))
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "strings.rpy")))


class TestQuoteRoundTrip(unittest.TestCase):
    def test_unquote_reverses_quote_unicode(self):
        for text in ('say "hi"', "a\\b", "line1\nline2", "中文"):
            self.assertEqual(unquote(quote_unicode(text)), text)

    def test_unquote_rejects_unescaped_quotes(self):
        self.assertIsNone(unquote('a"b'))


class TestParseTlFile(unittest.TestCase):
    def test_reads_dialogue_blocks_and_strings(self):
        content = (
            "# TODO\n\n"
            "# script.rpy:1\n"
            "translate chinese start_ab12:\n"
            "\n"
            '    # e "Hello."\n'
            '    e "你好"\n'
            "\n"
            "translate chinese strings:\n"
            "\n"
            "    # script.rpy:9\n"
            '    old "Play"\n'
            '    new "开始"\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "script.rpy")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            dialogues, strings = parse_tl_file(path)

        self.assertEqual(dialogues, {"start_ab12": '    # e "Hello."\n    e "你好"'})
        self.assertEqual(strings, {"Play": "开始"})

    def test_missing_tl_dir_loads_nothing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            memory = load_translations(os.path.join(tmpdir, "nope"))
            self.assertEqual(memory.by_file, {})
            self.assertEqual(memory.dialogues, {})
            self.assertEqual(memory.strings, {})


class TestDialogueTranslated(unittest.TestCase):
    def test_empty_body_is_untranslated(self):
        self.assertFalse(dialogue_is_translated("", "Hello."))
        self.assertFalse(dialogue_is_translated('    e ""', "Hello."))

    def test_copied_source_is_untranslated(self):
        self.assertFalse(dialogue_is_translated('    e "Hello."', "Hello."))

    def test_changed_text_is_translated(self):
        self.assertTrue(dialogue_is_translated('    e "你好"', "Hello."))

    def test_unknown_statement_is_kept(self):
        self.assertTrue(dialogue_is_translated("    nvl clear", "Hello."))

    def test_quoted_speaker_is_read(self):
        """`"Builder 1" "text"` names the speaker inline, not with a variable."""
        body = '    "Builder 1" "A pool!?"'
        self.assertEqual(say_literal(body), "A pool!?")
        self.assertFalse(dialogue_is_translated(body, "A pool!?"))
        self.assertTrue(
            dialogue_is_translated('    "Builder 1" "一个池子"', "A pool!?")
        )

    def test_narrator_line_is_read(self):
        self.assertEqual(say_literal('    "A line."'), "A line.")

    def test_multiline_text_does_not_break_the_block(self):
        """A newline in the line would end the block and lose everything after."""
        item = DialogueTranslation(
            "a1", "script.rpyc", 1, "e", "one\ntwo", 'e "one\\ntwo"'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                [item], tmpdir, "chinese", empty_translation=False
            )
            dialogues, _ = parse_tl_file(os.path.join(tmpdir, "script.rpy"))
            body = dialogues["a1"]

        self.assertEqual(say_literal(body), "one\\ntwo")
        self.assertFalse(dialogue_is_translated(body, "one\ntwo"))


class TestDialogueMerge(unittest.TestCase):
    def test_keeps_translated_blocks_and_rewrites_the_rest(self):
        dialogues = [
            DialogueTranslation(
                "start_ab12", "script.rpyc", 1, "e", "Hello.", 'e "Hello."'
            ),
            DialogueTranslation(
                "start_cd34", "script.rpyc", 5, "e", "Bye.", 'e "Bye."'
            ),
        ]
        memory = make_memory(dialogues={"start_ab12": '    # e "Hello."\n    e "你好"'})

        with tempfile.TemporaryDirectory() as tmpdir:
            stats = write_dialogue_translations(
                dialogues,
                tmpdir,
                "chinese",
                empty_translation=True,
                memory=memory,
            )
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertEqual(
            (stats["script.rpy"].written, stats["script.rpy"].kept), (1, 1)
        )
        self.assertIn('e "你好"', content)
        self.assertIn('e ""', content)
        # only the untranslated block is marked
        self.assertEqual(content.count("# TODO"), 1)

    def test_marker_is_dropped_once_translated(self):
        dialogues = [
            DialogueTranslation("a1", "script.rpyc", 1, "e", "Hello.", 'e "Hello."')
        ]
        memory = make_memory(
            dialogues={"a1": '    # e "Hello."\n    # TODO\n    e "你好"'}
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(dialogues, tmpdir, "chinese", memory=memory)
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertIn('e "你好"', content)
        self.assertNotIn("# TODO", content)

    def test_copied_source_is_not_kept(self):
        dialogues = [
            DialogueTranslation("a1", "script.rpyc", 1, "e", "Hello.", 'e "Hello."')
        ]
        memory = make_memory(dialogues={"a1": '    e "Hello."'})

        with tempfile.TemporaryDirectory() as tmpdir:
            stats = write_dialogue_translations(
                dialogues, tmpdir, "chinese", memory=memory
            )

        self.assertEqual(stats["script.rpy"].kept, 0)


class TestStringMerge(unittest.TestCase):
    def test_keeps_existing_new_text(self):
        strings = [
            StringTranslation(filename="script.rpyc", linenumber=1, text="Play"),
            StringTranslation(filename="script.rpyc", linenumber=2, text="Quit"),
        ]
        memory = make_memory(strings={"Play": "开始"})

        with tempfile.TemporaryDirectory() as tmpdir:
            stats = write_string_translations(
                strings, tmpdir, "chinese", empty_translation=True, memory=memory
            )
            with open(os.path.join(tmpdir, "strings.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertEqual((stats.written, stats.kept), (1, 1))
        self.assertIn('new "开始"', content)
        self.assertIn('new ""', content)


class TestKeepStale(unittest.TestCase):
    def _dialogues(self):
        return [
            DialogueTranslation("keep1", "script.rpyc", 1, "e", "Hello.", 'e "Hello."')
        ]

    def test_stale_dialogue_is_appended(self):
        memory = make_memory(
            dialogues={"keep1": '    e "你好"', "gone1": '    e "旧译文"'}
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                self._dialogues(), tmpdir, "chinese", memory=memory, keep_stale=True
            )
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertIn("translate chinese gone1:", content)
        self.assertIn("旧译文", content)
        self.assertIn("No longer in the game", content)

    def test_stale_dialogue_is_dropped_by_default(self):
        memory = make_memory(
            dialogues={"keep1": '    e "你好"', "gone1": '    e "旧译文"'}
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                self._dialogues(), tmpdir, "chinese", memory=memory
            )
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertNotIn("gone1", content)

    def test_stale_stays_in_its_own_file(self):
        memory = TranslationMemory(
            by_file={
                "other.rpy": ({"gone1": '    e "别的文件"'}, {}),
                "script.rpy": ({}, {}),
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                self._dialogues(), tmpdir, "chinese", memory=memory, keep_stale=True
            )
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertNotIn("gone1", content)

    def test_stale_strings_are_appended(self):
        strings = [StringTranslation(filename="script.rpyc", linenumber=1, text="Play")]
        memory = make_memory(strings={"Play": "开始", "Gone": "旧"})

        with tempfile.TemporaryDirectory() as tmpdir:
            write_string_translations(
                strings, tmpdir, "chinese", memory=memory, keep_stale=True
            )
            with open(os.path.join(tmpdir, "strings.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertIn('old "Gone"', content)
        self.assertIn('new "旧"', content)

    def test_untranslated_stale_is_skipped(self):
        memory = make_memory(dialogues={"keep1": '    e "你好"', "gone1": '    e ""'})
        with tempfile.TemporaryDirectory() as tmpdir:
            write_dialogue_translations(
                self._dialogues(), tmpdir, "chinese", memory=memory, keep_stale=True
            )
            with open(os.path.join(tmpdir, "script.rpy"), encoding="utf-8") as f:
                content = f.read()

        self.assertNotIn("gone1", content)


class TestTranslationStats(unittest.TestCase):
    def test_counts_translated_pending_missing_and_stale(self):
        dialogues = [
            DialogueTranslation("a1", "script.rpyc", 1, "e", "A.", 'e "A."'),
            DialogueTranslation("b2", "script.rpyc", 2, "e", "B.", 'e "B."'),
            DialogueTranslation("c3", "script.rpyc", 3, "e", "C.", 'e "C."'),
        ]
        strings = [StringTranslation(filename="script.rpyc", linenumber=4, text="Play")]

        with tempfile.TemporaryDirectory() as tmpdir:
            tl_dir = os.path.join(tmpdir, "tl", "chinese")
            os.makedirs(tl_dir)
            with open(os.path.join(tl_dir, "script.rpy"), "w", encoding="utf-8") as f:
                f.write(
                    "translate chinese a1:\n\n"
                    '    e "译A"\n\n'
                    "translate chinese b2:\n\n"
                    '    e "B."\n\n'
                    "translate chinese gone:\n\n"
                    '    e "old"\n'
                )

            with mock.patch(
                "rpycdec.translate.collect_translations",
                return_value=(dialogues, strings, {}),
            ):
                info = translation_stats(tmpdir, tmpdir, "chinese")

        self.assertEqual(info["files"], 1)
        self.assertEqual(
            info["dialogues"],
            {"total": 3, "translated": 1, "pending": 1, "missing": 1, "stale": 1},
        )
        self.assertEqual(info["strings"]["missing"], 1)
        self.assertEqual(info["strings"]["translated"], 0)


class TestCLIExtractTranslate(unittest.TestCase):
    """Integration tests for the translate extract CLI command"""

    def test_language_argument_recognized(self):
        """The --language argument must be recognized by the CLI parser"""
        from rpycdec.cli import main

        with tempfile.TemporaryDirectory() as tmpdir:
            sys.argv = [
                "rpycdec",
                "translate",
                "extract",
                tmpdir,
                "--language",
                "chinese",
            ]
            # Should not raise SystemExit with non-zero code (unrecognized arguments)
            try:
                main()
            except SystemExit as e:
                if e.code != 0:
                    self.fail(
                        f"CLI raised SystemExit({e.code}) - --language may not be recognized"
                    )

    def test_language_short_flag(self):
        """The -l short flag must also work"""
        from rpycdec.cli import main

        with tempfile.TemporaryDirectory() as tmpdir:
            sys.argv = ["rpycdec", "translate", "extract", tmpdir, "-l", "japanese"]
            try:
                main()
            except SystemExit as e:
                if e.code != 0:
                    self.fail(
                        f"CLI raised SystemExit({e.code}) - -l flag may not be recognized"
                    )

    def test_creates_tl_directory(self):
        """translate extract must create tl/<language>/ directory in output"""
        from rpycdec.cli import main

        with tempfile.TemporaryDirectory() as game_dir:
            with tempfile.TemporaryDirectory() as out_dir:
                sys.argv = [
                    "rpycdec",
                    "translate",
                    "extract",
                    game_dir,
                    "--language",
                    "chinese",
                    "--output",
                    out_dir,
                ]
                main()
                tl_dir = os.path.join(out_dir, "tl", "chinese")
                self.assertTrue(
                    os.path.isdir(tl_dir),
                    f"Expected tl/chinese/ directory at {tl_dir}",
                )


if __name__ == "__main__":
    unittest.main()
