import io
import os
import pickle
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from subprocess import run

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rpycdec.stmts import load, load_file, slot_order

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def write_rpyc2(slots: dict[int, bytes]) -> bytes:
    """Build a RENPY RPC2 file from ``{slot_number: unpickled_payload}``."""
    table = bytearray(12 * (len(slots) + 1))
    data = bytearray(b"RENPY RPC2")
    data += table
    for index, (slot, payload) in enumerate(sorted(slots.items())):
        compressed = zlib.compress(payload)
        start = len(data)
        data += compressed
        struct.pack_into(
            "III", data, len(b"RENPY RPC2") + 12 * index, slot, start, len(compressed)
        )
    return bytes(data)


def ast_payload(tag: str = "original") -> bytes:
    return pickle.dumps(({"version": (8, 2, 1), "key": "unlocked"}, [tag]), 2)


class SlotOrderTests(unittest.TestCase):
    def test_defaults_to_the_original_slot(self):
        self.assertEqual(slot_order(), [1, 2])
        self.assertEqual(slot_order(None), [1, 2])

    def test_accepts_numbers_and_names(self):
        for value in (1, "1", "original", " Original "):
            self.assertEqual(slot_order(value), [1, 2])
        for value in (2, "2", "translated", "TRANSLATED"):
            self.assertEqual(slot_order(value), [2, 1])

    def test_rejects_unknown_values(self):
        for value in (0, 3, "pre_translated", ""):
            with self.assertRaises(ValueError):
                slot_order(value)


class LoadSlotsTests(unittest.TestCase):
    def test_loads_a_file_that_only_carries_slot_two(self):
        data = write_rpyc2({2: ast_payload()})
        self.assertEqual(load(io.BytesIO(data)), ["original"])

    def test_loads_a_file_that_only_carries_slot_one(self):
        data = write_rpyc2({1: ast_payload()})
        self.assertEqual(load(io.BytesIO(data)), ["original"])

    def test_falls_back_after_a_missing_slot(self):
        data = write_rpyc2({2: ast_payload()})
        self.assertEqual(load(io.BytesIO(data), slots=[1, 2]), ["original"])

    def test_raises_when_no_slot_matches(self):
        data = write_rpyc2({3: ast_payload()})
        with self.assertRaises(ValueError):
            load(io.BytesIO(data))

    def test_prefer_slot_chooses_which_slot_is_read_first(self):
        data = write_rpyc2({1: ast_payload("original"), 2: ast_payload("translated")})
        self.assertEqual(load(io.BytesIO(data)), ["original"])
        self.assertEqual(
            load(io.BytesIO(data), prefer_slot="translated"), ["translated"]
        )
        self.assertEqual(load(io.BytesIO(data), prefer_slot=2), ["translated"])

    def test_explicit_slots_win_over_prefer_slot(self):
        data = write_rpyc2({1: ast_payload("original"), 2: ast_payload("translated")})
        self.assertEqual(
            load(io.BytesIO(data), slots=[2], prefer_slot="original"),
            ["translated"],
        )

    def test_load_file_forwards_the_preference(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "script.rpyc"
            path.write_bytes(
                write_rpyc2({1: ast_payload("original"), 2: ast_payload("translated")})
            )
            self.assertEqual(load_file(str(path)), ["original"])
            self.assertEqual(
                load_file(str(path), prefer_slot="translated"), ["translated"]
            )

    def test_cli_rejects_an_unknown_preference(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
        result = run(
            [
                sys.executable,
                "-m",
                "rpycdec",
                "rpyc",
                "decompile",
                "script.rpyc",
                "--prefer-slot",
                "pre_translated",
            ],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("prefer-slot", result.stderr)


if __name__ == "__main__":
    unittest.main()
