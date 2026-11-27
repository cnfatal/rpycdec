"""Cipher registry for sealed archives.

Only ChaCha20 ships today, but member and slot layers select their cipher by
name so implementations can be added without touching the RPA parser.
"""

from collections.abc import Callable
from typing import NamedTuple

from rpycdec.chacha import chacha20_xor


class CipherSpec(NamedTuple):
    """Parameters and primitive of one stream cipher."""

    name: str
    key_size: int
    nonce_size: int
    xor: Callable[[bytes, bytes, bytes], bytes]


CIPHERS: dict[str, CipherSpec] = {
    "chacha20": CipherSpec("chacha20", 32, 12, chacha20_xor),
}


def get_cipher(name: str) -> CipherSpec:
    """Look up a cipher by name, raising ``ValueError`` for unknown ones."""
    try:
        return CIPHERS[name]
    except KeyError as exc:
        available = ", ".join(sorted(CIPHERS))
        raise ValueError(f"unknown cipher {name!r}; available: {available}") from exc
