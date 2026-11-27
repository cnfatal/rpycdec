import hashlib
import json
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

from rpycdec.chacha import (
    FAST_AVAILABLE,
    _chacha20_xor_python,
    chacha20_block,
    chacha20_xor,
)
from rpycdec.rpa import (
    RPA4_LEGACY_KEY,
    RPYC_FILE_MAGIC,
    RPYC_SLOT_MAGIC,
    RpaEntry,
    create_rpa,
    extract_rpa,
    is_rpa4_legacy,
    is_rpa4_sealed,
    list_rpa,
    seal_rpyc,
    sealed_decryptor,
    unseal_rpyc,
    walk_rpa,
)

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


class RPATests(unittest.TestCase):
    def create_filter_fixture(self, root: Path) -> Path:
        source = root / "game"
        (source / "images").mkdir(parents=True)
        (source / "scripts").mkdir()
        (source / "script.rpy").write_text('label start:\n    "Hello"\n')
        (source / "scripts" / "chapter.RPYC").write_bytes(b"compiled")
        (source / "images" / "bg.png").write_bytes(b"image")
        (source / "notes.txt").write_text("notes")

        archive = root / "archive.rpa"
        create_rpa(str(archive), [str(source)])
        return archive

    def test_create_rpa_round_trips_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "game"
            (source / "images").mkdir(parents=True)
            (source / "script.rpy").write_text('label start:\n    "Hello"\n')
            (source / "images" / "bg.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            archive = root / "archive.rpa"
            create_rpa(str(archive), [str(source)])

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output))

            self.assertEqual(
                (output / "script.rpy").read_text(), 'label start:\n    "Hello"\n'
            )
            self.assertEqual(
                (output / "images" / "bg.png").read_bytes(), b"\x89PNG\r\n\x1a\n"
            )

    def test_rpa_cli_creates_archive_from_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "00unlock.rpy"
            source.write_text("define unlock = True\n")
            archive = root / "unlock.rpa"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "pack",
                    str(source),
                    "-o",
                    str(archive),
                ],
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output))

            self.assertEqual(
                (output / "00unlock.rpy").read_text(), "define unlock = True\n"
            )

    def test_extract_rpa_filters_by_multiple_suffixes_case_insensitively(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            output = root / "out"

            with archive.open("rb") as f:
                extract_rpa(f, str(output), suffixes=[".rpy", ".rpyc"])

            self.assertTrue((output / "script.rpy").is_file())
            self.assertTrue((output / "scripts" / "chapter.RPYC").is_file())
            self.assertFalse((output / "images" / "bg.png").exists())
            self.assertFalse((output / "notes.txt").exists())

    def test_extract_rpa_accepts_a_single_filter_string(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            output = root / "out"

            with archive.open("rb") as f:
                extract_rpa(f, str(output), suffixes=".rpy")

            self.assertTrue((output / "script.rpy").is_file())
            self.assertFalse((output / "scripts" / "chapter.RPYC").exists())

    def test_extract_rpa_combines_expressions_and_suffixes_with_or(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            output = root / "out"

            with archive.open("rb") as f:
                extract_rpa(
                    f,
                    str(output),
                    expressions=[r"^images/.*\.png$"],
                    suffixes=[".rpy"],
                )

            self.assertTrue((output / "script.rpy").is_file())
            self.assertTrue((output / "images" / "bg.png").is_file())
            self.assertFalse((output / "scripts" / "chapter.RPYC").exists())
            self.assertFalse((output / "notes.txt").exists())

    def test_walk_rpa_streams_members_with_a_reader(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            seen = {}

            def handler(entry, read):
                seen[entry.name] = (entry, read())

            with archive.open("rb") as f:
                walk_rpa(f, handler)

            entry, payload = seen["script.rpy"]
            self.assertIsInstance(entry, RpaEntry)
            self.assertFalse(entry.sealed)
            self.assertIsNone(entry.sha256)
            self.assertEqual(entry.size, len(payload))
            self.assertEqual(payload, b'label start:\n    "Hello"\n')

    def test_walk_rpa_applies_filters_before_the_callback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            names = []

            with archive.open("rb") as f:
                walk_rpa(
                    f, lambda entry, read: names.append(entry.name), suffixes=".rpy"
                )

            self.assertEqual(names, ["script.rpy"])

    def test_rpa_cli_unpack_supports_expression_and_multiple_suffixes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            output = root / "out"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(output),
                    "-e",
                    r"^images/",
                    "-s",
                    ".rpy",
                    ".rpyc",
                ],
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((output / "script.rpy").is_file())
            self.assertTrue((output / "scripts" / "chapter.RPYC").is_file())
            self.assertTrue((output / "images" / "bg.png").is_file())
            self.assertFalse((output / "notes.txt").exists())

    def test_rpa_cli_lists_contents_without_extracting(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self.create_filter_fixture(root)
            output = root / "out"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "list",
                    str(archive),
                ],
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("script.rpy", result.stdout)
            self.assertIn("images/bg.png", result.stdout)
            self.assertFalse(output.exists())

    def test_rpa_cli_unpack_rejects_invalid_expression(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
        result = run(
            [
                sys.executable,
                "-m",
                "rpycdec",
                "rpa",
                "unpack",
                "archive.rpa",
                "-e",
                "[",
            ],
            text=True,
            capture_output=True,
            env=env,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid regular expression", result.stderr)


class RPA4DetectionTests(unittest.TestCase):
    def write_legacy_rpa4(self, archive: Path, entries: dict[str, bytes]) -> None:
        key = RPA4_LEGACY_KEY
        with archive.open("wb") as f:
            f.write(b"RPA-4.0 " + b"0" * 16 + b" " + b"00000042" + b"\n")
            index = {}
            for name, data in entries.items():
                f.write(b"Made with Ren'Py.")
                offset = f.tell()
                f.write(data)
                index[name] = [(offset ^ key, len(data) ^ key, b"")]
            index_offset = f.tell()
            f.write(zlib.compress(pickle.dumps(index, pickle.HIGHEST_PROTOCOL)))
            f.seek(0)
            f.write(b"RPA-4.0 %016x %08x\n" % (index_offset, key))

    def write_sealed_rpa4(self, archive: Path, index: dict) -> None:
        payload = zlib.compress(json.dumps(index).encode("utf-8"))
        index_offset = 24
        header = b"RPA-4.0 " + struct.pack(">QQ", index_offset, len(payload))
        with archive.open("wb") as f:
            f.write(header)
            f.write(payload)
            f.write(b"\x00" * 64)

    def test_legacy_detector_accepts_ascii_header(self):
        header = b"RPA-4.0 0000000000000063 00000042\n"
        self.assertTrue(is_rpa4_legacy(header))
        self.assertFalse(is_rpa4_sealed(header))

    def test_legacy_detector_rejects_rpa3_header(self):
        header = b"RPA-3.0 0000000000000063 42424242\n"
        self.assertFalse(is_rpa4_legacy(header))
        self.assertFalse(is_rpa4_sealed(header))

    def test_sealed_detector_accepts_binary_header(self):
        index_offset = 24
        index_length = 40
        header = b"RPA-4.0 " + struct.pack(">QQ", index_offset, index_length)
        file_size = index_offset + index_length + 64
        self.assertTrue(is_rpa4_sealed(header, file_size))
        self.assertFalse(is_rpa4_legacy(header))

    def test_sealed_detector_checks_trailing_signature_bounds(self):
        header = b"RPA-4.0 " + struct.pack(">QQ", 24, 40)
        self.assertTrue(is_rpa4_sealed(header, 24 + 40))
        self.assertTrue(is_rpa4_sealed(header, 24 + 40 + 64))
        self.assertFalse(is_rpa4_sealed(header, 24 + 40 + 65))
        self.assertFalse(is_rpa4_sealed(header, 10))

    def test_extract_legacy_rpa4_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "legacy.rpa"
            self.write_legacy_rpa4(archive, {"script.rpy": b'label start:\n    "hi"\n'})

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output))

            self.assertEqual(
                (output / "script.rpy").read_bytes(), b'label start:\n    "hi"\n'
            )

    def write_sealed_rpa4_members(
        self, archive: Path, members: dict[str, bytes], key: int = 0x5A
    ) -> None:
        """Store XOR-"encrypted" members with a digest over the stored bytes."""
        index = {"archive": "scripts", "format": 4, "entries": {}}
        with archive.open("wb") as f:
            f.write(b"RPA-4.0 " + struct.pack(">QQ", 24, 0))
            for name, plain in members.items():
                blob = bytes(byte ^ key for byte in plain)
                offset = f.tell()
                f.write(blob)
                index["entries"][name] = {
                    "length": len(blob),
                    "offset": offset,
                    "sha256": hashlib.sha256(blob).hexdigest(),
                }
            payload = zlib.compress(json.dumps(index).encode("utf-8"))
            index_offset = f.tell()
            f.write(payload)
            f.write(b"\x00" * 64)
            f.seek(0)
            f.write(b"RPA-4.0 " + struct.pack(">QQ", index_offset, len(payload)))

    def test_walk_rpa_keeps_sealed_members_encrypted(self):
        key = 0x5A
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"}, key=key)
            seen = {}

            def handler(entry, read):
                seen[entry.name] = (entry, read())

            with archive.open("rb") as f:
                walk_rpa(f, handler)

            entry, stored = seen["a.rpy"]
            self.assertTrue(entry.sealed)
            self.assertEqual(entry.size, len(stored))
            self.assertEqual(stored, bytes(byte ^ key for byte in b"payload"))

    def test_extract_sealed_rpa4_uses_the_decryptor(self):
        key = 0x5A
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(
                archive,
                {"script.rpy": b'label start:\n    "hi"\n', "notes.txt": b"notes"},
                key=key,
            )

            seen = []

            def decrypt(blob: bytes, entry) -> bytes:
                seen.append(entry)
                return bytes(byte ^ key for byte in blob)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output), decryptor=decrypt)

            self.assertEqual(
                (output / "script.rpy").read_bytes(), b'label start:\n    "hi"\n'
            )
            self.assertEqual((output / "notes.txt").read_bytes(), b"notes")
            self.assertEqual(
                [entry.name for entry in seen], ["notes.txt", "script.rpy"]
            )
            self.assertEqual(seen[0].size, len(b"notes"))
            self.assertTrue(seen[0].sealed)
            self.assertEqual(len(seen[0].sha256), 64)

    def test_extract_sealed_rpa4_skips_filtered_members(self):
        key = 0x5A
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(
                archive,
                {"a.rpy": b"a", "b.txt": b"b"},
                key=key,
            )

            def decrypt(blob: bytes, entry) -> bytes:
                return bytes(byte ^ key for byte in blob)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output), suffixes=".rpy", decryptor=decrypt)

            self.assertTrue((output / "a.rpy").is_file())
            self.assertFalse((output / "b.txt").exists())

    def test_extract_sealed_rpa4_rejects_a_corrupted_member(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"})

            with archive.open("r+b") as f:
                f.seek(24)
                first = f.read(1)
                f.seek(24)
                f.write(bytes([first[0] ^ 0xFF]))

            with archive.open("rb") as f, self.assertRaises(ValueError):
                extract_rpa(
                    f,
                    str(root / "out"),
                    decryptor=lambda blob, entry: blob,
                )

    def test_extract_sealed_rpa4_rejects_a_decryptor_returning_none(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"})

            with archive.open("rb") as f, self.assertRaises(ValueError):
                extract_rpa(
                    f,
                    str(root / "out"),
                    decryptor=lambda blob, entry: None,
                )

    def test_extract_sealed_rpa4_raises_without_a_decryptor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"})

            with archive.open("rb") as f, self.assertRaises(NotImplementedError):
                extract_rpa(f, str(root / "out"))

    def test_extract_sealed_rpa4_raw_writes_the_stored_bytes(self):
        key = 0x5A
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"}, key=key)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output), raw=True)

            self.assertEqual(
                (output / "a.rpy").read_bytes(),
                bytes(byte ^ key for byte in b"payload"),
            )

    def test_rpa_cli_unpack_explains_the_missing_decryptor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"})
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(root / "out"),
                ],
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(result.returncode, 1)
            self.assertIn("pass a decryptor or use raw mode", result.stderr)
            self.assertFalse((root / "out").exists())

    def test_rpa_cli_unpack_extracts_raw_ciphertext(self):
        key = 0x5A
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4_members(archive, {"a.rpy": b"payload"}, key=key)
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(root / "out"),
                    "--raw",
                ],
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (root / "out" / "a.rpy").read_bytes(),
                bytes(byte ^ key for byte in b"payload"),
            )

    def test_list_legacy_rpa4(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "legacy.rpa"
            self.write_legacy_rpa4(
                archive,
                {"script.rpy": b"abc", "extra/notes.txt": b"hello"},
            )

            with archive.open("rb") as f:
                self.assertEqual(
                    list_rpa(f),
                    [("extra/notes.txt", 5), ("script.rpy", 3)],
                )

    def test_list_sealed_rpa4_reads_the_file_table(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "sealed.rpa"
            self.write_sealed_rpa4(
                archive,
                {
                    "archive": "scripts",
                    "format": 4,
                    "entries": {
                        "extras/options.rpyc": {
                            "length": 15516,
                            "offset": 24,
                            "sha256": "00" * 32,
                        },
                        "zgame/functions.rpyc": {
                            "length": 231230,
                            "offset": 15540,
                            "sha256": "11" * 32,
                        },
                    },
                },
            )

            with archive.open("rb") as f:
                self.assertEqual(
                    list_rpa(f),
                    [
                        ("extras/options.rpyc", 15516),
                        ("zgame/functions.rpyc", 231230),
                    ],
                )
                self.assertEqual(list_rpa(f, suffixes=".rpyc"), list_rpa(f))
                self.assertEqual(
                    list_rpa(f, expressions=r"^extras/"),
                    [("extras/options.rpyc", 15516)],
                )


def build_sealed_rpyc(payloads: dict[int, bytes], key: bytes) -> bytes:
    """Wrap zlib slot payloads the way sealed releases store them."""
    table = bytearray(12 * (len(payloads) + 1))
    data = bytearray(RPYC_FILE_MAGIC) + table
    for index, (number, payload) in enumerate(sorted(payloads.items())):
        nonce = bytes(range(12))
        blob = RPYC_SLOT_MAGIC + nonce + chacha20_xor(key, nonce, payload)
        start = len(data)
        data += blob
        struct.pack_into(
            "III", data, len(RPYC_FILE_MAGIC) + 12 * index, number, start, len(blob)
        )
    return bytes(data)


def read_rpyc2_slots(data: bytes) -> dict[int, bytes]:
    if not data.startswith(b"RENPY RPC2"):
        raise ValueError("not a RENPY RPC2 file")
    slots = {}
    pos = len(b"RENPY RPC2")
    while True:
        number, start, length = struct.unpack_from("III", data, pos)
        if number == 0:
            return slots
        slots[number] = data[start : start + length]
        pos += 12


def build_rpyc2(slots: dict[int, bytes]) -> bytes:
    """Build a standard RENPY RPC2 file from zlib payloads."""
    table = bytearray(12 * (len(slots) + 1))
    data = bytearray(b"RENPY RPC2") + table
    for index, (number, payload) in enumerate(sorted(slots.items())):
        start = len(data)
        data += payload
        struct.pack_into(
            "III", data, len(b"RENPY RPC2") + 12 * index, number, start, len(payload)
        )
    return bytes(data)


class ChaCha20Tests(unittest.TestCase):
    def test_matches_the_rfc8439_keystream(self):
        key = bytes(range(32))
        nonce = bytes.fromhex("000000090000004a00000000")
        self.assertEqual(
            chacha20_block(key, nonce, 1)[:16].hex(), "10f1e7e4d13b5915500fdd1fa32071c4"
        )

    def test_xor_round_trips(self):
        key = bytes(range(32))
        nonce = bytes(12)
        data = b"hello world " * 100
        self.assertEqual(chacha20_xor(key, nonce, chacha20_xor(key, nonce, data)), data)
        self.assertEqual(chacha20_xor(key, nonce, b""), b"")

    def test_rejects_bad_sizes(self):
        with self.assertRaises(ValueError):
            chacha20_block(b"short", bytes(12))
        with self.assertRaises(ValueError):
            chacha20_block(bytes(32), b"short")

    @unittest.skipUnless(FAST_AVAILABLE, "cryptography is not installed")
    def test_fast_path_matches_the_pure_implementation(self):
        key = bytes(range(32))
        nonce = bytes(range(12))
        data = bytes(range(256)) * 5
        self.assertEqual(
            chacha20_xor(key, nonce, data, 3),
            _chacha20_xor_python(key, nonce, data, 3),
        )


class RPA4PackingTests(unittest.TestCase):
    def test_pack_and_unpack_round_trip(self):
        key = bytes(range(32))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "game"
            source.mkdir()
            (source / "script.rpy").write_text('label start:\n    "hi"\n')
            (source / "notes.txt").write_text("notes")

            archive = root / "packed.rpa"
            create_rpa(
                str(archive),
                [str(source)],
                archive_format=4,
                key=key,
                role="scripts",
            )

            with archive.open("rb") as f:
                self.assertEqual(
                    [name for name, _ in list_rpa(f)],
                    ["notes.txt", "script.rpy"],
                )

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(f, str(output), decryptor=sealed_decryptor(key))

            self.assertEqual(
                (output / "script.rpy").read_text(), 'label start:\n    "hi"\n'
            )
            self.assertEqual((output / "notes.txt").read_text(), "notes")

    def test_pack_needs_a_key_for_format_4(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "a.txt"
            source.write_text("a")
            with self.assertRaises(ValueError):
                create_rpa(str(root / "x.rpa"), [str(source)], archive_format=4)

    def test_unseal_rpyc_rewrites_slots_as_rpc2(self):
        key = bytes(range(32))
        payloads = {1: zlib.compress(b"one"), 2: zlib.compress(b"two")}
        sealed = build_sealed_rpyc(payloads, key)
        standard = unseal_rpyc(sealed, key)
        self.assertEqual(read_rpyc2_slots(standard), payloads)

    def test_unseal_rejects_unsealed_files(self):
        with self.assertRaises(ValueError):
            unseal_rpyc(b"RENPY RPC2" + b"\x00" * 32, bytes(32))

    def test_unknown_cipher_is_rejected(self):
        with self.assertRaises(ValueError):
            sealed_decryptor(bytes(32), "bogus")

    def test_seal_rpyc_round_trips(self):
        key = bytes(range(32))
        payloads = {1: zlib.compress(b"one"), 2: zlib.compress(b"two")}
        sealed = seal_rpyc(build_rpyc2(payloads), key)
        self.assertTrue(sealed.startswith(RPYC_FILE_MAGIC))
        self.assertEqual(read_rpyc2_slots(unseal_rpyc(sealed, key)), payloads)

    def test_slot_key_without_cipher_uses_the_default_cipher(self):
        key = bytes(range(32))
        slot_key = bytes(range(32, 64))
        payload = zlib.compress(b"payload")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sealed.rpyc"
            source.write_bytes(build_sealed_rpyc({1: payload}, slot_key))

            archive = root / "packed.rpa"
            create_rpa(str(archive), [str(source)], archive_format=4, key=key)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(
                    f,
                    str(output),
                    decryptor=sealed_decryptor(key),
                    slot_key=slot_key,
                )
            self.assertEqual(
                read_rpyc2_slots((output / "sealed.rpyc").read_bytes()), {1: payload}
            )

    def test_slot_cipher_without_key_leaves_slots_alone(self):
        key = bytes(range(32))
        payload = zlib.compress(b"payload")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sealed.rpyc"
            source.write_bytes(build_sealed_rpyc({1: payload}, bytes(range(32, 64))))

            archive = root / "packed.rpa"
            create_rpa(str(archive), [str(source)], archive_format=4, key=key)

            output = root / "out"
            with archive.open("rb") as f:
                extract_rpa(
                    f,
                    str(output),
                    decryptor=sealed_decryptor(key),
                    slot_cipher="chacha20",
                )
            self.assertTrue(
                (output / "sealed.rpyc").read_bytes().startswith(RPYC_FILE_MAGIC)
            )

    def test_unpack_cli_slot_key_uses_default_cipher(self):
        key = bytes(range(32))
        slot_key = bytes(range(32, 64))
        payload = zlib.compress(b"slot payload")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sealed.rpyc"
            source.write_bytes(build_sealed_rpyc({1: payload}, slot_key))
            archive = root / "packed.rpa"
            create_rpa(str(archive), [str(source)], archive_format=4, key=key)

            output = root / "out"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(output),
                    "--key",
                    key.hex(),
                    "--slot-key",
                    slot_key.hex(),
                ],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                read_rpyc2_slots((output / "sealed.rpyc").read_bytes()), {1: payload}
            )

    def test_pack_seals_slots_when_only_the_key_is_given(self):
        key = bytes(range(32))
        slot_key = bytes(range(32, 64))
        payloads = {1: zlib.compress(b"one"), 2: zlib.compress(b"two")}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "script.rpyc"
            source.write_bytes(build_rpyc2(payloads))

            archive = root / "packed.rpa"
            create_rpa(
                str(archive),
                [str(source)],
                archive_format=4,
                key=key,
                slot_key=slot_key,
            )

            plain_out = root / "plain"
            with archive.open("rb") as f:
                extract_rpa(f, str(plain_out), decryptor=sealed_decryptor(key))
            self.assertTrue(
                (plain_out / "script.rpyc").read_bytes().startswith(RPYC_FILE_MAGIC)
            )

            unsealed_out = root / "unsealed"
            with archive.open("rb") as f:
                extract_rpa(
                    f,
                    str(unsealed_out),
                    decryptor=sealed_decryptor(key),
                    slot_key=slot_key,
                )
            self.assertEqual(
                read_rpyc2_slots((unsealed_out / "script.rpyc").read_bytes()), payloads
            )

    def test_pack4_cli_round_trip(self):
        key = bytes(range(32))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "script.rpy"
            source.write_text("define unlock = True\n")
            archive = root / "sealed.rpa"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")

            pack = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "pack",
                    "--format",
                    "4",
                    "--key",
                    key.hex(),
                    str(source),
                    "-o",
                    str(archive),
                ],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(pack.returncode, 0, pack.stderr)

            output = root / "out"
            unpack = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(output),
                    "--key",
                    key.hex(),
                ],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(unpack.returncode, 0, unpack.stderr)
            self.assertEqual(
                (output / "script.rpy").read_text(), "define unlock = True\n"
            )

    def test_unpack_cli_unseals_slots_with_slot_key(self):
        key = bytes(range(32))
        slot_key = bytes(range(32, 64))
        payload = zlib.compress(b"slot payload")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sealed.rpyc"
            source.write_bytes(build_sealed_rpyc({1: payload}, slot_key))

            archive = root / "packed.rpa"
            create_rpa(str(archive), [str(source)], archive_format=4, key=key)

            output = root / "out"
            env = os.environ.copy()
            env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
            result = run(
                [
                    sys.executable,
                    "-m",
                    "rpycdec",
                    "rpa",
                    "unpack",
                    str(archive),
                    "-o",
                    str(output),
                    "--key",
                    key.hex(),
                    "--slot-key",
                    slot_key.hex(),
                    "--slot-cipher",
                    "chacha20",
                ],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                read_rpyc2_slots((output / "sealed.rpyc").read_bytes()),
                {1: payload},
            )


if __name__ == "__main__":
    unittest.main()
