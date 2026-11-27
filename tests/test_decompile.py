"""Tests for the file level decoding steps in rpycdec.decompile"""

import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "src"))

import renpy.ast as ast  # noqa: E402
from rpycdec.decompile import trim_implicit_return  # noqa: E402


def make_return(expression=None):
    node = ast.Return(("script.rpy", 1))
    node.expression = expression
    return node


class TestTrimImplicitReturn(unittest.TestCase):
    """Ren'Py appends an empty return to every parsed file, we must not emit it."""

    def test_trailing_empty_return_is_dropped(self):
        say = ast.Say()
        say.what = "hi"
        self.assertEqual(trim_implicit_return([say, make_return()]), [say])

    def test_return_with_expression_is_kept(self):
        node = make_return("flag")
        self.assertEqual(trim_implicit_return([node]), [node])

    def test_return_inside_block_is_kept(self):
        inner = make_return()
        label = ast.Label()
        label.block = [inner]
        trimmed = trim_implicit_return([label])
        self.assertEqual(trimmed, [label])
        self.assertEqual(trimmed[0].block, [inner])

    def test_empty_input(self):
        self.assertEqual(trim_implicit_return([]), [])


class TestTranslateSayCode(unittest.TestCase):
    """Ren'Py 7 keeps a translated say as a TranslateSay carrying say fields."""

    def test_say_shaped_node_renders_as_dialogue(self):
        node = ast.TranslateSay(("script.rpy", 60))
        node.who = "hin"
        node.what = "*Sniffles*..."
        node.identifier = "bohin1_1_11d68350"
        self.assertEqual(node.get_code(), 'hin "*Sniffles*..."')

    def test_narrator_line_renders_without_a_speaker(self):
        node = ast.TranslateSay(("script.rpy", 61))
        node.who = None
        node.what = "A line."
        node.identifier = "start_abcd1234"
        self.assertEqual(node.get_code(), '"A line."')

    def test_translate_say_block_still_renders_its_pairs(self):
        node = ast.TranslateSay(("script.rpy", 5))
        node.old = "Hello"
        node.new = "Bonjour"
        self.assertIn("translate say:", node.get_code())


if __name__ == "__main__":
    unittest.main()
