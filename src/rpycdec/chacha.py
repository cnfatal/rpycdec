"""ChaCha20 (RFC 8439) used by sealed Ren'Py builds.

The pure-Python implementation keeps the package dependency-free. When the
optional ``cryptography`` package is installed, its OpenSSL binding is used
instead; both produce identical keystreams.
"""

import struct

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
except ImportError:  # pragma: no cover - optional acceleration
    Cipher = None
    algorithms = None

FAST_AVAILABLE = Cipher is not None

_CONSTANTS = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)


def _rotl(value: int, count: int) -> int:
    return ((value << count) & 0xFFFFFFFF) | (value >> (32 - count))


def _quarter_round(state: list[int], a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl(state[b] ^ state[c], 7)


def chacha20_block(key: bytes, nonce: bytes, counter: int = 0) -> bytes:
    """Return one 64-byte keystream block."""
    if len(key) != 32:
        raise ValueError("ChaCha20 key must be 32 bytes")
    if len(nonce) != 12:
        raise ValueError("ChaCha20 nonce must be 12 bytes")

    initial = (
        list(_CONSTANTS)
        + list(struct.unpack("<8I", key))
        + [counter & 0xFFFFFFFF]
        + list(struct.unpack("<3I", nonce))
    )
    state = initial[:]
    for _ in range(10):
        _quarter_round(state, 0, 4, 8, 12)
        _quarter_round(state, 1, 5, 9, 13)
        _quarter_round(state, 2, 6, 10, 14)
        _quarter_round(state, 3, 7, 11, 15)
        _quarter_round(state, 0, 5, 10, 15)
        _quarter_round(state, 1, 6, 11, 12)
        _quarter_round(state, 2, 7, 8, 13)
        _quarter_round(state, 3, 4, 9, 14)
    return struct.pack(
        "<16I", *[(state[i] + initial[i]) & 0xFFFFFFFF for i in range(16)]
    )


def _chacha20_xor_python(
    key: bytes, nonce: bytes, data: bytes, counter: int = 0
) -> bytes:
    out = bytearray(len(data))
    offset = 0
    while offset < len(data):
        keystream = chacha20_block(key, nonce, counter)
        chunk = data[offset : offset + 64]
        size = len(chunk)
        value = int.from_bytes(chunk, "little") ^ int.from_bytes(
            keystream[:size], "little"
        )
        out[offset : offset + size] = value.to_bytes(size, "little")
        offset += size
        counter = (counter + 1) & 0xFFFFFFFF
    return bytes(out)


def _chacha20_xor_fast(
    key: bytes, nonce: bytes, data: bytes, counter: int = 0
) -> bytes:
    # OpenSSL's ChaCha20 takes a 16-byte IV: 32-bit block counter, then nonce.
    iv = struct.pack("<I", counter & 0xFFFFFFFF) + nonce
    encryptor = Cipher(algorithms.ChaCha20(key, iv), mode=None).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def chacha20_xor(key: bytes, nonce: bytes, data: bytes, counter: int = 0) -> bytes:
    """Encrypt or decrypt *data* with ChaCha20."""
    if not data:
        return b""
    if len(key) != 32:
        raise ValueError("ChaCha20 key must be 32 bytes")
    if len(nonce) != 12:
        raise ValueError("ChaCha20 nonce must be 12 bytes")

    if FAST_AVAILABLE:
        return _chacha20_xor_fast(key, nonce, data, counter)
    return _chacha20_xor_python(key, nonce, data, counter)
