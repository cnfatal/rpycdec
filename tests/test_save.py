import pickle
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rpycdec.save import (
    get_save,
    list_save,
    load_save_zip,
    parse_save_log,
    set_save,
)


def build_save(path: Path, roots: dict, log: list, extra_info: str = "slot") -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("log", pickle.dumps((roots, log), 2))
        zf.writestr("screenshot.png", b"png")
        zf.writestr("extra_info", extra_info)
        zf.writestr("json", "{}")
        zf.writestr("renpy_version", "8.2.1")


class SaveTests(unittest.TestCase):
    def test_list_finds_paths(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10, "name": "x"}}, [])
            rows = list_save(str(path), query="money")
            self.assertEqual(rows, [("store.money", "10")])

    def test_list_accepts_a_jsonpath_subtree(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10}, "other": {"x": 1}}, [])
            rows = list_save(str(path), expression="$.store")
            self.assertEqual([item for item, _ in rows], ["store", "store.money"])

    def test_list_wildcard_fans_out(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10}, "other": {"x": 1}}, [])
            rows = list_save(str(path), expression="*")
            self.assertEqual(
                [item for item, _ in rows], ["store", "store.money", "other", "other.x"]
            )

    def test_list_rejects_an_unknown_subtree(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10}}, [])
            with self.assertRaises(KeyError):
                list_save(str(path), expression="$.nope")

    def test_get_resolves_one_value(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"book": [{"title": "a"}]}}, [])
            self.assertEqual(
                get_save(str(path), "$.store.book[0]['title']"),
                ("store.book[0].title", "a"),
            )

    def test_set_updates_roots_and_keeps_zip_entries(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10}}, [])
            changes = set_save(str(path), ["$.store.money=99"])

            self.assertEqual(changes, [("store.money", "10", "99")])
            data = load_save_zip(str(path))
            roots, _ = parse_save_log(data["log"])
            self.assertEqual(roots["store"]["money"], 99)
            self.assertEqual(data["screenshot"], b"png")
            self.assertEqual(data["extra_info"], "slot")
            self.assertTrue(Path(str(path) + ".bak").exists())

    def test_set_keeps_empty_entries(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "slot.save"
            build_save(path, {"store": {"money": 10}}, [], extra_info="")
            set_save(str(path), ["$.store.money=99"])
            self.assertIn("extra_info", zipfile.ZipFile(path).namelist())


if __name__ == "__main__":
    unittest.main()
