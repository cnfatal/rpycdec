"""Compile the translation files rpycdec writes with a real Ren'Py SDK.

The writers emit ``translate <language> <id>:`` blocks, ``old``/``new`` pairs,
``# TODO`` markers and a trailing stale section. All of that has to be valid
Ren'Py syntax, and only Ren'Py can say whether it is, so this builds a tiny
project and compiles it.

Costs a Ren'Py start, so it is opt-in like the corpus tests:

    make test-corpus
"""

import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _path in (os.path.join(_ROOT, "src"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from rpycdec.translate import (  # noqa: E402
    DialogueTranslation,
    StringTranslation,
    TranslationMemory,
    write_dialogue_translations,
    write_string_translations,
)
from tests import renpy_sdk  # noqa: E402

ENABLED = "RPYCDEC_CORPUS"

SCRIPT = """\
label start:
    e "Hello."
    "A narrator line."
    return
"""


class TranslateOutputCompiles(unittest.TestCase):
    """Every shape the writers produce must survive Ren'Py's parser."""

    @classmethod
    def setUpClass(cls):
        if not os.environ.get(ENABLED):
            raise unittest.SkipTest(f"set {ENABLED}=1 to run")
        sdks = renpy_sdk.find_sdks()
        if not sdks:
            raise unittest.SkipTest("no Ren'Py SDK found")
        cls.sdk = sdks[0]

    def build_project(self, work: str) -> str:
        game = os.path.join(work, "game")
        tl_dir = os.path.join(game, "tl", "chinese")
        os.makedirs(tl_dir)

        with open(os.path.join(game, "script.rpy"), "w", encoding="utf-8") as f:
            f.write(SCRIPT)

        dialogues = [
            DialogueTranslation(
                "start_ab12", "script.rpyc", 2, "e", "Hello.", 'e "Hello."'
            ),
            DialogueTranslation(
                "start_cd34",
                "script.rpyc",
                3,
                None,
                "A narrator line.",
                '"A narrator line."',
            ),
        ]
        strings = [
            StringTranslation(filename="script.rpyc", linenumber=1, text="Play"),
            StringTranslation(filename="script.rpyc", linenumber=2, text="Quit"),
        ]
        memory = TranslationMemory(
            by_file={
                "script.rpy": (
                    {
                        "start_ab12": '    # e "Hello."\n    e "你好"',
                        "gone_beef": '    e "已经删除的台词"',
                    },
                    {},
                ),
                "strings.rpy": (
                    {},
                    {"Play": "开始", "Gone": "旧译文"},
                ),
            }
        )

        write_dialogue_translations(
            dialogues, tl_dir, "chinese", memory=memory, keep_stale=True
        )
        write_string_translations(
            strings, tl_dir, "chinese", memory=memory, keep_stale=True
        )
        return game

    def test_generated_files_compile(self):
        with tempfile.TemporaryDirectory() as work:
            game = self.build_project(work)
            renpy_sdk.compile_game(self.sdk, work)

            for name in ("script.rpyc", "strings.rpyc"):
                path = os.path.join(game, "tl", "chinese", name)
                self.assertTrue(os.path.exists(path), f"Ren'Py did not compile {name}")


if __name__ == "__main__":
    unittest.main()
