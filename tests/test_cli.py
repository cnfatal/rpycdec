"""Tests for the command line entry point itself."""

import contextlib
import io
import os
import sys
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from rpycdec.cli import get_version, main  # noqa: E402


class VersionTests(unittest.TestCase):
    def test_get_version_is_never_empty(self):
        self.assertTrue(get_version())

    def test_version_flag_prints_it_and_exits_cleanly(self):
        sys.argv = ["rpycdec", "--version"]
        out = io.StringIO()

        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            main()

        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(out.getvalue().startswith("rpycdec "))
        self.assertEqual(out.getvalue().strip().split(" ", 1)[1], get_version())


if __name__ == "__main__":
    unittest.main()
