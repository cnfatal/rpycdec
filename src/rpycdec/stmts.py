import io
import logging
import pickletools
import struct
import zlib
from os import path

from renpy.ast import Node
from rpycdec.safe_pickle import SafeUnpickler

logger = logging.getLogger(__name__)

# A string at the start of each rpycv2 file.
RPYC2_HEADER = b"RENPY RPC2"

# Slot 1 holds the statements before static transforms, slot 2 after them.
SLOT_ORIGINAL = 1
SLOT_TRANSLATED = 2

_SLOT_ALIASES = {
    1: SLOT_ORIGINAL,
    2: SLOT_TRANSLATED,
    "1": SLOT_ORIGINAL,
    "2": SLOT_TRANSLATED,
    "original": SLOT_ORIGINAL,
    "translated": SLOT_TRANSLATED,
}


def slot_order(prefer_slot: int | str | None = None) -> list[int]:
    """Return the slot numbers to try, most preferred first.

    ``1``/``"original"`` reads the statements as written, ``2``/``"translated"``
    reads the version after static transforms (translation restructuring).
    The other slot is always kept as a fallback.
    """
    if prefer_slot is None:
        return [SLOT_ORIGINAL, SLOT_TRANSLATED]

    key = prefer_slot.strip().lower() if isinstance(prefer_slot, str) else prefer_slot
    try:
        preferred = _SLOT_ALIASES[key]
    except (KeyError, TypeError) as exc:
        raise ValueError(
            f"unknown slot preference {prefer_slot!r}; use 1/original or 2/translated"
        ) from exc
    return [preferred, SLOT_TRANSLATED if preferred == SLOT_ORIGINAL else SLOT_ORIGINAL]


def read_rpyc_data(file: io.BufferedReader, slot):
    """
    Reads the binary data from `slot` in a .rpyc (v1 or v2) file. Returns
    the data if the slot exists, or None if the slot does not exist.
    """
    header_data = file.read(1024)
    # Legacy path.
    if header_data[: len(RPYC2_HEADER)] != RPYC2_HEADER:
        if slot != 1:
            return None
        file.seek(0)
        data = file.read()
        return zlib.decompress(data)
    # RPYC2 path.
    pos = len(RPYC2_HEADER)
    while True:
        header_slot, start, length = struct.unpack("III", header_data[pos : pos + 12])
        if slot == header_slot:
            break
        if header_slot == 0:
            return None
        pos += 12
    file.seek(start)
    data = file.read(length)
    return zlib.decompress(data)


def load(
    data: io.BufferedReader,
    slots: list[int] | None = None,
    prefer_slot: int | str | None = None,
    **kwargs,
) -> list[Node] | None:
    """Load Ren'Py AST from a .rpyc file.

    Tries each slot in order. Slot 1 is the original script, slot 2 is the
    pre-translated version. ``prefer_slot`` chooses which comes first, unless
    ``slots`` is given explicitly.
    """
    if slots is None:
        slots = slot_order(prefer_slot)
    # 1 is statements before translation, 2 is after translation.
    for slot in slots:
        data.seek(0)
        try:
            bindata = read_rpyc_data(data, slot)
            if not bindata:
                continue

            if kwargs.get("dis", False):
                logger.info("Disassembling rpyc file...")
                pickletools.dis(bindata)

            unpickler = SafeUnpickler(
                io.BytesIO(bindata), encoding="utf-8", errors="surrogateescape"
            )
            metadata, stmts = unpickler.load()
            return stmts
        except Exception as e:
            logger.warning(f"Failed to read slot {slot}: {e}")
            continue
    raise ValueError("Unsupported file format or invalid file")


def load_file(
    filename, prefer_slot: int | str | None = None, **kwargs
) -> list[Node] | None:
    """Load Ren'Py AST from a .rpyc/.rpymc file."""
    ext = path.splitext(filename)[1]
    if ext in [".rpy", ".rpym"]:
        raise NotImplementedError(
            "Parsing .rpy files is not supported. Use renpy.parser.parse() from Ren'Py's SDK."
        )
    with open(filename, "rb") as file:
        return load(file, prefer_slot=prefer_slot, **kwargs)
