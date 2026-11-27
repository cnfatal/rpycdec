import hashlib
import json
import logging
import os
import pickle
import re
import struct
import zlib
from collections.abc import Callable, Iterable
from io import BufferedIOBase
from pathlib import Path
from typing import NamedTuple

from rpycdec.ciphers import get_cipher
from rpycdec.safe_pickle import rpa_loads
from rpycdec.utils import safe_path

logger = logging.getLogger(__name__)

RPA3_KEY = 0x42424242
RPA3_PADDING = b"Made with Ren'Py."
RPA3_HEADER_PLACEHOLDER = b"RPA-3.0 XXXXXXXXXXXXXXXX XXXXXXXX\n"

RPA4_HEADER = b"RPA-4.0 "
RPA4_HEADER_SIZE = 24
RPA4_SIGNATURE_SIZE = 64
RPA4_LEGACY_KEY = 0x42
RPA4_MEMBER_MAGIC = bytes.fromhex("39333f25cdc8fda0a2ecdb38")

RPYC_FILE_MAGIC = bytes.fromhex("8a48dd8d266aad49f527")
RPYC_SLOT_MAGIC = bytes.fromhex("904915fcb2a92d6d8c57f1")
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")


class RpaEntry(NamedTuple):
    """Metadata for one archive member.

    ``sealed`` marks members whose stored bytes are ciphertext; ``sha256`` is
    then the digest of those stored bytes.
    """

    name: str
    size: int
    sha256: str | None = None
    sealed: bool = False


# Callback turning a sealed member's ciphertext into its plaintext. Raising or
# returning None aborts the extraction of that member.
Rpa4Decryptor = Callable[[bytes, RpaEntry], bytes]


def sealed_decryptor(key: bytes, cipher: str = "chacha20") -> Rpa4Decryptor:
    """Build a decryptor for sealed RPA-4.0 members.

    Members are laid out as a 12-byte magic, a nonce sized by *cipher*, then
    ciphertext. ``cipher`` names an entry in :data:`rpycdec.ciphers.CIPHERS`.
    """
    spec = get_cipher(cipher)
    if len(key) != spec.key_size:
        raise ValueError(f"{spec.name} key must be {spec.key_size} bytes")

    def decrypt(blob: bytes, entry: RpaEntry) -> bytes:
        if not blob.startswith(RPA4_MEMBER_MAGIC):
            raise ValueError(f"{entry.name}: not a sealed RPA-4.0 member")
        body = blob[len(RPA4_MEMBER_MAGIC) :]
        nonce = body[: spec.nonce_size]
        return spec.xor(key, nonce, body[spec.nonce_size :])

    return decrypt


def unseal_rpyc(data: bytes, key: bytes, cipher: str = "chacha20") -> bytes:
    """Rewrite a sealed .rpyc (encrypted slots) as standard RENPY RPC2.

    Slot payloads are laid out as an 11-byte magic, a nonce sized by *cipher*,
    then ciphertext that decrypts to the usual zlib-compressed pickle.
    """
    spec = get_cipher(cipher)
    if len(key) != spec.key_size:
        raise ValueError(f"{spec.name} key must be {spec.key_size} bytes")
    if not data.startswith(RPYC_FILE_MAGIC):
        raise ValueError("not a sealed rpyc file")

    pos = len(RPYC_FILE_MAGIC)
    slots = []
    while pos + 12 <= len(data):
        number, start, length = struct.unpack_from("III", data, pos)
        if number == 0:
            break
        slots.append((number, start, length))
        pos += 12
    if not slots:
        raise ValueError("sealed rpyc carries no slots")

    out = bytearray(b"RENPY RPC2")
    out += b"\x00" * (12 * (len(slots) + 1))
    for index, (number, start, length) in enumerate(slots):
        blob = data[start : start + length]
        if not blob.startswith(RPYC_SLOT_MAGIC):
            raise ValueError(f"slot {number} is not sealed")
        body = blob[len(RPYC_SLOT_MAGIC) :]
        payload = spec.xor(key, body[: spec.nonce_size], body[spec.nonce_size :])
        entry_pos = len(b"RENPY RPC2") + 12 * index
        data_start = len(out)
        out += payload
        struct.pack_into("III", out, entry_pos, number, data_start, len(payload))
    return bytes(out)


def read_until(data: BufferedIOBase, delimiter: int = 0x00) -> bytes:
    """Read bytes from stream until delimiter is found.

    Raises ValueError on unexpected EOF.
    """
    content = bytearray()
    while True:
        c = data.read(1)
        if not c:
            raise ValueError("Unexpected EOF while reading stream")
        if c[0] == delimiter:
            break
        content += c
    return bytes(content)


def start_to_bytes(left: list | None) -> bytes:
    if not left:
        return b""
    if isinstance(left[0], bytes):
        return left[0]
    return left[0].encode("latin-1")


def normalize_archive_name(name: str) -> str:
    return name.replace(os.sep, "/")


def is_rpa4_legacy(header: bytes) -> bool:
    """Detect the legacy RPA-4.0 variant, which is RPA-3.0 in disguise.

    Its header is ``b"RPA-4.0 " + 16 hex digits + b" " + 8 hex digits + b"\\n"``,
    the same layout as RPA-3.0 except that the default index key is ``0x42``.
    """
    if len(header) < 34 or not header.startswith(RPA4_HEADER):
        return False
    return (
        all(byte in _HEX_BYTES for byte in header[8:24])
        and header[24] == 0x20
        and all(byte in _HEX_BYTES for byte in header[25:33])
        and header[33] == 0x0A
    )


def is_rpa4_sealed(header: bytes, file_size: int | None = None) -> bool:
    """Detect the binary RPA-4.0 variant used by sealed releases.

    The header is ``b"RPA-4.0 " + uint64be index offset + uint64be index
    length``. Members are encrypted, the index is ``zlib(JSON)``, and a
    64-byte signature trails it. When *file_size* is known, the index must
    end at or shortly before EOF to avoid misclassifying random data.
    """
    if len(header) < RPA4_HEADER_SIZE or not header.startswith(RPA4_HEADER):
        return False
    if is_rpa4_legacy(header):
        return False

    index_offset = int.from_bytes(header[8:16], "big")
    index_length = int.from_bytes(header[16:24], "big")
    if index_offset < RPA4_HEADER_SIZE or index_length == 0:
        return False

    if file_size is None:
        return True

    index_end = index_offset + index_length
    return index_end <= file_size <= index_end + RPA4_SIGNATURE_SIZE


def read_rpa4_sealed_index(r: BufferedIOBase) -> dict:
    """Read the plaintext zlib/JSON index of a sealed RPA-4.0 archive.

    Member payloads stay encrypted; only the file table is readable.
    """
    r.seek(0)
    header = r.read(RPA4_HEADER_SIZE)
    if not is_rpa4_sealed(header, _stream_size(r)):
        raise ValueError("Not a sealed RPA-4.0 archive.")

    index_offset = int.from_bytes(header[8:16], "big")
    index_length = int.from_bytes(header[16:24], "big")
    r.seek(index_offset)
    return json.loads(zlib.decompress(r.read(index_length)))


def _walk_rpa3(r, handler, patterns, suffixes) -> None:
    index_offset = int(read_until(r, 0x20), 16)
    key = int(read_until(r, 0x0A).decode(), 16)
    r.seek(index_offset)
    index = rpa_loads(zlib.decompress(r.read()))

    for filename, stored_chunks in index.items():
        if isinstance(filename, bytes):
            filename = filename.decode("utf-8", errors="surrogateescape")
        if not _matches_file_filters(filename, patterns, suffixes):
            logger.debug("skipping filtered file: %s", filename)
            continue

        chunks = [
            (offset ^ key, dlen ^ key, *rest) for offset, dlen, *rest in stored_chunks
        ]
        entry = RpaEntry(filename, sum(dlen for _, dlen, *_ in chunks))

        def read(chunks=chunks):  # noqa: B023 - bound per member
            data = bytearray()
            for offset, dlen, *rest in chunks:
                r.seek(offset)
                block = r.read(dlen)
                start = start_to_bytes(rest)
                if start:
                    if block.startswith(start):
                        block = block[len(start) :]
                    else:
                        logger.warning(
                            "%s does not start with expected prefix %s",
                            filename,
                            start,
                        )
                data += block
            return bytes(data)

        handler(entry, read)


def _walk_rpa4_sealed(r, handler, patterns, suffixes) -> None:
    index = read_rpa4_sealed_index(r)
    for name, meta in sorted(index.get("entries", {}).items()):
        if not _matches_file_filters(name, patterns, suffixes):
            logger.debug("skipping filtered file: %s", name)
            continue

        offset = int(meta["offset"])
        length = int(meta["length"])
        digest = str(meta.get("sha256", "")) or None
        entry = RpaEntry(name, length, digest, sealed=True)

        def read(offset=offset, length=length):  # noqa: B023
            r.seek(offset)
            return r.read(length)

        handler(entry, read)


def walk_rpa(
    r: BufferedIOBase,
    handler: Callable[[RpaEntry, Callable[[], bytes]], None],
    expressions: str | Iterable[str] | None = None,
    suffixes: str | Iterable[str] | None = None,
) -> None:
    """Call ``handler(entry, read)`` for every matching archive member.

    ``read()`` returns the bytes stored for that member. It is only invoked
    when the handler asks for them, so listing an archive never reads payloads.

    Supports RPA-3.0, the legacy RPA-4.0 alias, and sealed RPA-4.0 archives.
    """
    patterns, normalized_suffixes = _compile_file_filters(expressions, suffixes)
    r.seek(0)
    magic = read_until(r, 0x20)
    if magic == b"RPA-4.0":
        probe_at = r.tell()
        header = magic + b" " + r.read(26)
        r.seek(probe_at)
        if is_rpa4_legacy(header):
            # Same layout as RPA-3.0 from here on.
            magic = b"RPA-3.0"
        elif is_rpa4_sealed(header, _stream_size(r)):
            _walk_rpa4_sealed(r, handler, patterns, normalized_suffixes)
            return
        else:
            raise ValueError("Unrecognized RPA-4.0 archive.")
    if magic != b"RPA-3.0":
        raise ValueError("Not a Ren'Py RPA-3.0 archive.")

    _walk_rpa3(r, handler, patterns, normalized_suffixes)


def list_rpa(
    r: BufferedIOBase,
    expressions: str | Iterable[str] | None = None,
    suffixes: str | Iterable[str] | None = None,
) -> list[tuple[str, int]]:
    """List ``(path, size)`` pairs in an archive without extracting anything.

    Supports RPA-3.0 and both RPA-4.0 variants. Sealed archives only expose
    the file table, which is enough to list sizes.
    """
    entries: list[tuple[str, int]] = []
    walk_rpa(
        r,
        lambda entry, read: entries.append((entry.name, entry.size)),
        expressions,
        suffixes,
    )
    return sorted(entries)


def collect_rpa_files(
    sources: list[str],
    base_dir: str | None = None,
    output_path: str | None = None,
) -> list[tuple[str, str]]:
    """Collect files to add to an archive.

    Returns ``(archive_name, filesystem_path)`` tuples. Directories contribute
    all nested files, with deterministic sorting.
    """
    if not sources:
        raise ValueError("No source files were provided.")

    paths = [Path(src) for src in sources]
    for path in paths:
        if not path.exists():
            raise FileNotFoundError(path)
        if not path.is_file() and not path.is_dir():
            raise ValueError(f"Unsupported source path: {path}")

    if base_dir is not None:
        base = Path(base_dir).resolve()
    elif len(paths) == 1 and paths[0].is_dir():
        base = paths[0].resolve()
    else:
        parents = [
            path.resolve().parent if path.is_file() else path.resolve()
            for path in paths
        ]
        base = Path(os.path.commonpath([str(parent) for parent in parents]))

    output = Path(output_path).resolve() if output_path else None
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    for path in sorted(paths, key=lambda p: str(p)):
        resolved = path.resolve()
        candidates = [resolved]
        if resolved.is_dir():
            candidates = sorted(
                (p for p in resolved.rglob("*") if p.is_file()),
                key=lambda p: str(p),
            )

        for file_path in candidates:
            if output is not None and file_path.resolve() == output:
                logger.info("skipping output archive: %s", file_path)
                continue

            try:
                archive_name = normalize_archive_name(
                    str(file_path.resolve().relative_to(base))
                )
            except ValueError as exc:
                raise ValueError(
                    f"{file_path} is not under base directory {base}"
                ) from exc

            if archive_name in ("", "."):
                archive_name = file_path.name

            if archive_name in seen:
                raise ValueError(f"Duplicate archive path: {archive_name}")

            seen.add(archive_name)
            entries.append((archive_name, str(file_path)))

    return entries


def _create_rpa3(
    output_path: str,
    entries: list[tuple[str, str]],
    key: int,
) -> None:
    index: dict[str, list[tuple[int, int, bytes]]] = {}

    with open(output_path, "wb") as archive:
        archive.write(RPA3_HEADER_PLACEHOLDER)

        for archive_name, file_path in entries:
            archive.write(RPA3_PADDING)
            offset = archive.tell()
            size = os.path.getsize(file_path)

            with open(file_path, "rb") as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    archive.write(chunk)

            index[archive_name] = [(offset ^ key, size ^ key, b"")]
            logger.info("adding: %s", archive_name)

        index_offset = archive.tell()
        archive.write(zlib.compress(pickle.dumps(index, pickle.HIGHEST_PROTOCOL)))

        archive.seek(0)
        archive.write(b"RPA-3.0 %016x %08x\n" % (index_offset, key))


def _create_rpa4(
    output_path: str,
    entries: list[tuple[str, str]],
    key: bytes,
    role: str,
    release: str,
    cipher: str,
    slot_key: bytes | None = None,
    slot_cipher: str = "chacha20",
) -> None:
    spec = get_cipher(cipher)
    if len(key) != spec.key_size:
        raise ValueError(f"{spec.name} key must be {spec.key_size} bytes")

    seal_slots = slot_key is not None
    if seal_slots:
        slot_spec = get_cipher(slot_cipher)
        if len(slot_key) != slot_spec.key_size:
            raise ValueError(
                f"{slot_spec.name} slot key must be {slot_spec.key_size} bytes"
            )

    index: dict = {
        "archive": Path(output_path).stem,
        "role": role,
        "format": 4,
        "release": release,
        "entries": {},
    }

    with open(output_path, "wb") as archive:
        archive.write(RPA4_HEADER)
        archive.write(b"\x00" * (RPA4_HEADER_SIZE - len(RPA4_HEADER)))

        for archive_name, file_path in entries:
            with open(file_path, "rb") as source:
                plain = source.read()

            if seal_slots and archive_name.endswith((".rpyc", ".rpymc")):
                plain = seal_rpyc(plain, slot_key, slot_cipher)

            nonce = os.urandom(spec.nonce_size)
            blob = RPA4_MEMBER_MAGIC + nonce + spec.xor(key, nonce, plain)

            offset = archive.tell()
            archive.write(blob)
            index["entries"][archive_name] = {
                "length": len(blob),
                "offset": offset,
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
            logger.info("adding: %s", archive_name)

        payload = zlib.compress(
            json.dumps(index, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        index_offset = archive.tell()
        archive.write(payload)
        # Signing requires the game's private key; a zeroed signature keeps the
        # layout round-trippable but will not satisfy a signed release build.
        archive.write(b"\x00" * RPA4_SIGNATURE_SIZE)

        archive.seek(0)
        archive.write(RPA4_HEADER + struct.pack(">QQ", index_offset, len(payload)))


def seal_rpyc(data: bytes, key: bytes, cipher: str = "chacha20") -> bytes:
    """Rewrite a standard RENPY RPC2 file with encrypted slots.

    The inverse of :func:`unseal_rpyc`: slot payloads get an 11-byte magic, a
    fresh nonce, and ciphertext.
    """
    spec = get_cipher(cipher)
    if len(key) != spec.key_size:
        raise ValueError(f"{spec.name} key must be {spec.key_size} bytes")
    if not data.startswith(b"RENPY RPC2"):
        raise ValueError("not a RENPY RPC2 file")

    pos = len(b"RENPY RPC2")
    slots = []
    while pos + 12 <= len(data):
        number, start, length = struct.unpack_from("III", data, pos)
        if number == 0:
            break
        slots.append((number, data[start : start + length]))
        pos += 12
    if not slots:
        raise ValueError("rpyc carries no slots")

    out = bytearray(RPYC_FILE_MAGIC)
    out += b"\x00" * (12 * (len(slots) + 1))
    for index, (number, payload) in enumerate(slots):
        nonce = os.urandom(spec.nonce_size)
        blob = RPYC_SLOT_MAGIC + nonce + spec.xor(key, nonce, payload)
        entry_pos = len(RPYC_FILE_MAGIC) + 12 * index
        data_start = len(out)
        out += blob
        struct.pack_into("III", out, entry_pos, number, data_start, len(blob))
    return bytes(out)


def create_rpa(
    output_path: str,
    sources: list[str],
    base_dir: str | None = None,
    archive_format: int = 3,
    key: int | bytes | None = None,
    role: str = "assets",
    release: str = "",
    cipher: str = "chacha20",
    slot_key: bytes | None = None,
    slot_cipher: str = "chacha20",
):
    """Create an RPA archive from files or directories.

    ``archive_format=3`` writes RPA-3.0, with ``key`` as the XOR key (default
    ``0x42424242``). ``archive_format=4`` writes a sealed RPA-4.0 archive and
    requires ``key`` to be a key for *cipher*. RPA-4.0 output carries a zeroed
    signature: signing needs the game's Ed25519 private key.

    When *slot_key* is given, ``.rpyc`` sources have their standard slots
    encrypted with *slot_cipher*; otherwise they are stored unchanged.
    """
    entries = collect_rpa_files(sources, base_dir=base_dir, output_path=output_path)
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    if archive_format == 3:
        if isinstance(key, (bytes, bytearray)):
            raise ValueError("RPA-3.0 key is an integer XOR key, not a byte string")
        _create_rpa3(output_path, entries, RPA3_KEY if key is None else int(key))
    elif archive_format == 4:
        if not isinstance(key, (bytes, bytearray)):
            raise ValueError("RPA-4.0 packing needs a binary key")
        _create_rpa4(
            output_path,
            entries,
            bytes(key),
            role,
            release,
            cipher,
            slot_key=slot_key,
            slot_cipher=slot_cipher,
        )
    else:
        raise ValueError(f"unsupported RPA format: {archive_format!r}")


def _compile_file_filters(
    expressions: str | Iterable[str] | None,
    suffixes: str | Iterable[str] | None,
) -> tuple[list[re.Pattern[str]], tuple[str, ...]]:
    expression_values = (expressions,) if isinstance(expressions, str) else expressions
    suffix_values = (suffixes,) if isinstance(suffixes, str) else suffixes
    patterns = [re.compile(expression) for expression in expression_values or ()]
    normalized_suffixes = tuple(suffix.casefold() for suffix in suffix_values or ())
    if any(not suffix for suffix in normalized_suffixes):
        raise ValueError("RPA file suffixes must not be empty.")
    return patterns, normalized_suffixes


def _matches_file_filters(
    filename: str,
    patterns: list[re.Pattern[str]],
    suffixes: tuple[str, ...],
) -> bool:
    if not patterns and not suffixes:
        return True

    # RPA paths conventionally use forward slashes. Normalize legacy archives
    # so expressions behave consistently on every host platform.
    archive_path = filename.replace("\\", "/")
    return any(pattern.search(archive_path) for pattern in patterns) or (
        bool(suffixes) and archive_path.casefold().endswith(suffixes)
    )


def _stream_size(r: BufferedIOBase) -> int | None:
    """Return the total size of a seekable stream, restoring its position."""
    try:
        pos = r.tell()
        r.seek(0, os.SEEK_END)
        size = r.tell()
        r.seek(pos)
        return size
    except (OSError, ValueError):
        return None


def extract_rpa(
    r: BufferedIOBase,
    output_dir: str | None = None,
    expressions: str | Iterable[str] | None = None,
    suffixes: str | Iterable[str] | None = None,
    decryptor: Rpa4Decryptor | None = None,
    raw: bool = False,
    slot_key: bytes | None = None,
    slot_cipher: str = "chacha20",
):
    """Extract files from an RPA archive.

    Supports RPA-3.0 and the legacy RPA-4.0 alias. Sealed RPA-4.0 archives are
    encrypted and need a *decryptor*; the callback receives the stored
    ciphertext and its :class:`RpaEntry`, and returns the plaintext bytes.
    Without a decryptor a sealed archive raises, unless *raw* is set, in which
    case the stored ciphertext is written unchanged.

    When *slot_key* is given, ``.rpyc`` members whose slots are still sealed
    are rewritten as standard RENPY RPC2 files using *slot_cipher*, ready for
    decompilation. Without it, slots are left untouched.

    When *expressions* or *suffixes* are provided, a file is extracted when
    its normalized archive path matches any regular expression or suffix.
    Regular expressions use :func:`re.search`; suffix matching ignores case.
    """
    output_dir = output_dir or "."

    def handle(entry: RpaEntry, read: Callable[[], bytes]) -> None:
        blob = read()

        # The sealed index digest covers the stored ciphertext, not the plaintext.
        if entry.sha256 and hashlib.sha256(blob).hexdigest() != entry.sha256:
            raise ValueError(f"{entry.name}: archive member digest mismatch")

        data = blob
        if entry.sealed:
            if decryptor is None:
                if not raw:
                    raise NotImplementedError(
                        "RPA-4.0 sealed archives encrypt their members and "
                        "sign their index; pass a decryptor or use raw mode "
                        "to extract the stored ciphertext."
                    )
            else:
                data = decryptor(blob, entry)
                if data is None:
                    raise ValueError(f"{entry.name}: decryptor returned None")

        if slot_key is not None and entry.name.endswith((".rpyc", ".rpymc")):
            if data.startswith(RPYC_FILE_MAGIC):
                data = unseal_rpyc(data, slot_key, cipher=slot_cipher)

        # Path traversal protection. Resolve the destination before writing.
        try:
            dest = safe_path(output_dir, entry.name)
        except ValueError:
            logger.warning("Skipping path traversal attempt: %s", entry.name)
            return

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            logger.info("extracting: %s", dest)
            f.write(data)

    walk_rpa(r, handle, expressions, suffixes)
