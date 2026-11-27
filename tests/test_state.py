import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rpycdec.persistent import dump_persistent_bytes, load_persistent_bytes
from rpycdec.state import (
    WILDCARD,
    _Deferred,
    _stub_class,
    apply_assignments,
    dump_state,
    expand,
    format_path,
    get_path,
    load_state,
    parse_path,
    query_rows,
)


class PathTests(unittest.TestCase):
    def test_parses_keys_and_indexes(self):
        self.assertEqual(parse_path("a.b[0].c"), ["a", "b", 0, "c"])
        self.assertEqual(parse_path('a["x y"]'), ["a", "x y"])
        self.assertEqual(format_path(["a", "b", 0, "x y"]), "a.b[0]['x y']")

    def test_root_prefix_is_optional(self):
        self.assertEqual(parse_path("$"), [])
        self.assertEqual(parse_path(""), [])
        self.assertEqual(parse_path("$.store.money"), ["store", "money"])
        self.assertEqual(parse_path("$['store']['money']"), ["store", "money"])
        self.assertEqual(parse_path("$['a.b']"), ["a.b"])

    def test_wildcards_and_escapes(self):
        self.assertEqual(parse_path("$.store.*"), ["store", WILDCARD])
        self.assertEqual(parse_path("store[*]"), ["store", WILDCARD])
        self.assertEqual(parse_path("store['*']"), ["store", "*"])
        self.assertEqual(parse_path(r"store['a\'b']"), ["store", "a'b"])
        self.assertEqual(format_path(["store", WILDCARD]), "store.*")

    def test_bracket_literals_round_trip_container_keys(self):
        self.assertEqual(parse_path("m[('a',)]"), ["m", ("a",)])
        self.assertEqual(format_path(["m", ("a",)]), "m[('a',)]")
        self.assertEqual(parse_path("m[1.5]"), ["m", 1.5])
        self.assertEqual(parse_path('m["x y"]'), ["m", "x y"])

    def test_rejects_bad_paths(self):
        for text in ("store[0", "store[", "store[]", "store['a'", "a..", "m[{1: 2}]"):
            with self.assertRaises(ValueError, msg=text):
                parse_path(text)


class ExpandTests(unittest.TestCase):
    def test_expand_fans_out_wildcards(self):
        root = {"store": {"a": 1, "b": 2}}
        pairs = expand(root, parse_path("$.store.*"))
        self.assertEqual(sorted(pairs), [(["store", "a"], 1), (["store", "b"], 2)])

    def test_expand_raises_on_missing_keys(self):
        with self.assertRaises(KeyError):
            expand({"store": {}}, parse_path("$.nope"))

    def test_query_rows_skips_the_root_row(self):
        rows = query_rows({"store": {"money": 10}}, expression="")
        self.assertEqual(rows[0], ("store", "dict(1) {'money'}"))


class StateTests(unittest.TestCase):
    def test_apply_assignments_creates_keys(self):
        root = {"store": {"money": 10}}
        changes = apply_assignments(root, ["store.money=99", 'store.name="Boruto"'])
        self.assertEqual(root["store"]["money"], 99)
        self.assertEqual(root["store"]["name"], "Boruto")
        self.assertEqual(len(changes), 2)

    def test_sets_a_quoted_flat_key(self):
        root = {"store.hero_money": 500}
        apply_assignments(root, ["$['store.hero_money']=999"])
        self.assertEqual(root["store.hero_money"], 999)


class DeferredTests(unittest.TestCase):
    def test_getattr_reductions_round_trip(self):
        cls = _stub_class("traits", "TraitsShortcut")
        payload = dump_state((_Deferred(cls(), "discover"),))
        self.assertIn(b"getattr", payload)
        self.assertIn(b"discover", payload)

        again = load_state(payload)[0]
        self.assertIsInstance(again, _Deferred)
        self.assertEqual(again.name, "discover")
        self.assertIn(b"getattr", dump_state((again,)))


class PersistentTests(unittest.TestCase):
    def make_persistent(self):
        cls = _stub_class("renpy.persistent", "Persistent")
        obj = cls()
        obj._state = {"current_activation": "Free", "nested": {"x": 1}}
        return obj

    def test_round_trip_keeps_the_class_identity(self):
        raw = dump_persistent_bytes(self.make_persistent())
        payload = zlib.decompress(raw)
        self.assertIn(b"renpy.persistent", payload)
        self.assertIn(b"Persistent", payload)

        loaded = load_persistent_bytes(raw)
        self.assertEqual(get_path(loaded, ["current_activation"]), "Free")
        self.assertEqual(get_path(loaded, ["nested", "x"]), 1)

    def test_patch_and_reload(self):
        raw = dump_persistent_bytes(self.make_persistent())
        loaded = load_persistent_bytes(raw)
        apply_assignments(
            loaded,
            ['current_activation="ANBU"', "nested.x=2", 'module_config="abc"'],
        )
        again = load_persistent_bytes(dump_persistent_bytes(loaded))
        self.assertEqual(get_path(again, ["current_activation"]), "ANBU")
        self.assertEqual(get_path(again, ["nested", "x"]), 2)
        self.assertEqual(get_path(again, ["module_config"]), "abc")


if __name__ == "__main__":
    unittest.main()
