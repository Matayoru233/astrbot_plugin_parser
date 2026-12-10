"""Pure-Python SM3 and Douyin Web a_bogus signer.

Adapted from Evil0ctal/Douyin_TikTok_Download_API (Apache-2.0) and
JoeanAmier/TikTokDownloader (GPL-3.0), implementing bdms.js v1.0.1.19-fix.01
request signing with zero third-party dependencies.
"""

from __future__ import annotations

from random import Random
from time import time

__all__ = ["ABogus", "DEFAULT_BROWSER_INFO", "sm3_hash", "sm3_to_array"]

_MASK = 0xFFFFFFFF
_SM3_IV: tuple[int, ...] = (
    0x7380166F,
    0x4914B2B9,
    0x172442D7,
    0xDA8A0600,
    0xA96F30BC,
    0x163138AA,
    0xE38DEE4D,
    0xB0FB0E4E,
)
_SM3_T0 = 0x79CC4519
_SM3_T1 = 0x7A879D8A


def _rotl(value: int, bits: int) -> int:
    bits %= 32
    return ((value << bits) & _MASK) | (value >> (32 - bits))


def _ff(index: int, x: int, y: int, z: int) -> int:
    if index < 16:
        return x ^ y ^ z
    return (x & y) | (x & z) | (y & z)


def _gg(index: int, x: int, y: int, z: int) -> int:
    if index < 16:
        return x ^ y ^ z
    return (x & y) | ((~x & _MASK) & z)


def _sm3_expand(block: bytes) -> tuple[list[int], list[int]]:
    words = [int.from_bytes(block[i * 4 : i * 4 + 4], "big") for i in range(16)]
    for i in range(16, 68):
        x = words[i - 16] ^ words[i - 9] ^ _rotl(words[i - 3], 15)
        x = x ^ _rotl(x, 15) ^ _rotl(x, 23)
        words.append((x ^ _rotl(words[i - 13], 7) ^ words[i - 6]) & _MASK)
    words1 = [(words[i] ^ words[i + 4]) & _MASK for i in range(64)]
    return words, words1


def _sm3_compress(state: tuple[int, ...], block: bytes) -> tuple[int, ...]:
    words, words1 = _sm3_expand(block)
    a, b, c, d, e, f, g, h = state
    for j in range(64):
        t = _SM3_T0 if j < 16 else _SM3_T1
        ss1 = _rotl((_rotl(a, 12) + e + _rotl(t, j)) & _MASK, 7)
        ss2 = ss1 ^ _rotl(a, 12)
        tt1 = (_ff(j, a, b, c) + d + ss2 + words1[j]) & _MASK
        tt2 = (_gg(j, e, f, g) + h + ss1 + words[j]) & _MASK
        d = c
        c = _rotl(b, 9)
        b = a
        a = tt1
        h = g
        g = _rotl(f, 19)
        f = e
        e = (tt2 ^ _rotl(tt2, 9) ^ _rotl(tt2, 17)) & _MASK
    return tuple(
        (x ^ y) & _MASK for x, y in zip(state, (a, b, c, d, e, f, g, h), strict=True)
    )


def sm3_hash(message: bytes) -> bytes:
    """Compute the 32-byte SM3 digest of message."""
    bit_length = len(message) * 8
    padded = message + b"\x80"
    padded += b"\x00" * ((56 - len(padded) % 64) % 64)
    padded += bit_length.to_bytes(8, "big")
    state = _SM3_IV
    for offset in range(0, len(padded), 64):
        state = _sm3_compress(state, padded[offset : offset + 64])
    return b"".join(word.to_bytes(4, "big") for word in state)


def sm3_to_array(data: str | bytes | list[int]) -> list[int]:
    """Return SM3 digest as a 32-element integer list."""
    if isinstance(data, str):
        raw = data.encode("utf-8")
    elif isinstance(data, bytes):
        raw = data
    else:
        raw = bytes(data)
    return list(sm3_hash(raw))


_ALPHABETS: dict[str, str] = {
    "s3": "ckdp1h4ZKsUB80/Mfvw36XIgR25+WQAlEi7NLboqYTOPuzmFjJnryx9HVGDaStCe",
    "s4": "Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe",
}
_SALT = "dhzx"
_HEADER_MAGIC: tuple[int, int] = (3, 82)
_SDK_VERSION: tuple[int, int, int, int] = (1, 0, 1, 0)
_PAYLOAD_KEY = 0xD3
_FORTNIGHT_EPOCH_MS = 1_721_836_800_000
_PAGE_ID = 6241
_AID = 6383
_NOISE_MASKS: tuple[int, int, int] = (0x91, 0x42, 0x2C)
_DATA_MASKS: tuple[int, int, int] = (0x6E, 0xBD, 0xD3)
_FIELD_ORDER: tuple[str, ...] = (
    "L34",
    "L44",
    "L56",
    "L61",
    "L73",
    "L29",
    "L70",
    "L45",
    "L35",
    "L49",
    "L38",
    "L66",
    "L51",
    "L68",
    "L28",
    "L48",
    "L64",
    "L47",
    "L30",
    "L71",
    "L26",
    "L55",
    "L31",
    "L69",
    "L59",
    "L40",
    "L62",
    "L63",
    "L27",
    "L72",
    "L41",
    "L74",
    "L57",
    "L52",
    "L42",
    "L39",
    "L33",
    "L67",
    "L53",
    "L43",
    "L65",
    "L46",
    "L36",
    "L24",
    "L60",
    "L32",
    "L79",
    "L80",
    "L84",
    "L85",
)
_DIGEST_CHAINS: dict[
    str, tuple[tuple[str, str, str], tuple[int, int], tuple[int, int, int]]
] = {
    "query": (("L48", "L49", "L51"), (9, 18), (3, 11, 12)),
    "body": (("L52", "L53", "L55"), (10, 19), (4, 8, 9)),
    "user_agent": (("L56", "L57", "L59"), (11, 21), (5, 12, 13)),
}
_ENV_FLAGS = 1
_DETECT_FLAGS = 14
_NR_FLAGS = 0x21
_NR_TAG: tuple[int, int, int, int] = (0, 0, 0, 0)
_TRIPWIRE_LOCKED = 3
_CALL_BUCKET = 6
DEFAULT_BROWSER_INFO = "1536|742|1536|864|1536|864|1536|864|MacIntel"
_HEADER_NOISE_BANDS: dict[str, int] = {
    "chrome": 0,
    "firefox": 40,
    "safari": 81,
    "edge": 125,
    "huawei": 170,
    "other": 210,
}
_TRIPWIRE_SET = 0xB2
_TRIPWIRE_FREE = 0x4D


def _family_of(user_agent: str) -> str:
    ua = user_agent.lower()
    for name in ("edg", "huawei", "firefox", "chrome", "safari"):
        if name in ua:
            return "edge" if name == "edg" else name
    return "other"


def _header_noise(user_agent: str, rng: Random) -> int:
    base = _HEADER_NOISE_BANDS.get(_family_of(user_agent), _HEADER_NOISE_BANDS["other"])
    return (base + int(rng.random() * 40)) & 0xFF


def _probe_noise(rng: Random) -> int:
    value = int(rng.random() * 240)
    return value + value % 2 + 1 if value > 109 else value


def _tripwire_noise(rng: Random) -> int:
    return (int(rng.random() * 255) & _TRIPWIRE_FREE) | _TRIPWIRE_SET


def _mask_pair(
    pair: tuple[int, int],
    rng: Random,
    *,
    low: int | None = None,
    high: int | None = None,
) -> list[int]:
    noise = int(rng.random() * 65535)
    low = noise & 0xFF if low is None else low & 0xFF
    high = (noise >> 8) & 0xFF if high is None else high & 0xFF
    return [
        (low & 0xAA) | (pair[0] & 0x55),
        (low & 0x55) | (pair[0] & 0xAA),
        (high & 0xAA) | (pair[1] & 0x55),
        (high & 0x55) | (pair[1] & 0xAA),
    ]


def _expand_noise(body: bytes, rng: Random) -> bytes:
    out = bytearray()
    for offset in range(0, len(body), 3):
        group = body[offset : offset + 3]
        if len(group) < 3:
            out.append(group[0])
            if len(group) > 1 and group[1]:
                out.append(group[1])
            continue
        noise = int(rng.random() * 1000) & 0xFF
        out.extend(
            (noise & mask) | (byte & data)
            for mask, data, byte in zip(_NOISE_MASKS, _DATA_MASKS, group, strict=True)
        )
        out.append(
            (group[0] & _NOISE_MASKS[0])
            | (group[1] & _NOISE_MASKS[1])
            | (group[2] & _NOISE_MASKS[2])
        )
    return bytes(out)


def _js_bytes(text: str) -> bytes:
    out = bytearray()
    units = text.encode("utf-16-le")
    for index in range(0, len(units), 2):
        code = units[index] | (units[index + 1] << 8)
        if code & 0xFF00:
            out.append(code >> 8)
        out.append(code & 0xFF)
    return bytes(out)


def _le_bytes(value: int, count: int) -> list[int]:
    return [(value >> (8 * index)) & 0xFF for index in range(count)]


def _canary(digest: list[int], offset: int, sentinel: int, fallback: int) -> int:
    for byte in digest[offset:]:
        if byte != sentinel:
            return byte
    return fallback


def _rc4(key: bytes, data: bytes) -> bytes:
    box = [255 - i for i in range(256)]
    j = 0
    for i in range(256):
        j = (j * box[i] + j + key[i % len(key)]) % 256
        box[i], box[j] = box[j], box[i]
    out = bytearray(len(data))
    i = j = 0
    for index, byte in enumerate(data):
        i = (i + 1) % 256
        j = (j + box[i]) % 256
        box[i], box[j] = box[j], box[i]
        out[index] = byte ^ box[(box[i] + box[j]) % 256]
    return bytes(out)


def _encode_base64(data: bytes, alphabet: str = "s4") -> str:
    table = _ALPHABETS[alphabet]
    out: list[str] = []
    for offset in range(0, len(data), 3):
        chunk = data[offset : offset + 3]
        block = int.from_bytes(chunk + b"\x00" * (3 - len(chunk)), "big")
        digits = [(block >> shift) & 0x3F for shift in (18, 12, 6, 0)]
        out.extend(table[digit] for digit in digits[: len(chunk) + 1])
    out.append("=" * ((4 - len(out) % 4) % 4))
    return "".join(out)


def _digest_of(text: str) -> list[int]:
    return sm3_to_array(sm3_to_array(text + _SALT))


def _user_agent_digest(user_agent: str) -> list[int]:
    key = bytes((_ENV_FLAGS // 256, _ENV_FLAGS % 256, _DETECT_FLAGS % 256))
    sealed = _rc4(key, bytes(byte & 0xFF for byte in _js_bytes(user_agent.strip())))
    return sm3_to_array(_encode_base64(sealed, "s3"))


class ABogus:
    """Generate Douyin Web `a_bogus` signatures bound to a User-Agent."""

    def __init__(
        self,
        user_agent: str,
        *,
        browser_info: str = DEFAULT_BROWSER_INFO,
        page_id: int = _PAGE_ID,
        aid: int = _AID,
        rng: Random | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.browser_info = browser_info
        self.page_id = page_id
        self.aid = aid
        self._rng = rng or Random()

    def _fields(self, query: str, body: str, now_ms: int) -> dict[str, int]:
        digests = {
            "query": _digest_of(query),
            "body": _digest_of(body),
            "user_agent": _user_agent_digest(self.user_agent),
        }
        ink = now_ms - 1
        fortnights = (now_ms - _FORTNIGHT_EPOCH_MS) // (1000 * 60 * 60 * 24 * 14)
        info_bytes = _js_bytes(self.browser_info)
        tail_bytes = _js_bytes(f"{(now_ms + 3) & 0xFF},")
        fields: dict[str, int] = {
            "L24": 41,
            "L26": fortnights,
            "L27": _CALL_BUCKET,
            "L28": 3,
            "L35": _ENV_FLAGS & 0xFF,
            "L36": (_ENV_FLAGS // 256) & 0xFF,
            "L38": _NR_FLAGS & 0xFF,
            "L39": (_NR_FLAGS >> 8) & 0xFF,
            "L66": _TRIPWIRE_LOCKED,
            "L79": len(info_bytes) & 0xFF,
            "L80": (len(info_bytes) >> 8) & 0xFF,
            "L84": len(tail_bytes) & 0xFF,
            "L85": (len(tail_bytes) >> 8) & 0xFF,
        }
        for index, byte in enumerate(_le_bytes(now_ms, 6)):
            fields[f"L{29 + index}"] = byte
        for index, byte in enumerate(_le_bytes(_DETECT_FLAGS, 4)):
            fields[f"L{44 + index}"] = byte
        for index, byte in enumerate(_NR_TAG):
            fields[f"L{40 + index}"] = byte
        for index, byte in enumerate(_le_bytes(ink, 6)):
            fields[f"L{60 + index}"] = byte
        for index, byte in enumerate(_le_bytes(self.page_id, 4)):
            fields[f"L{67 + index}"] = byte
        for index, byte in enumerate(_le_bytes(self.aid, 4)):
            fields[f"L{71 + index}"] = byte

        for name, (slots, (first, second), canary_cfg) in _DIGEST_CHAINS.items():
            digest = digests[name]
            written = (digest[first], digest[second], _canary(digest, *canary_cfg))
            for slot, value in zip(slots, written, strict=True):
                fields[slot] = value
        return fields

    def get_value(
        self,
        query: str,
        *,
        body: str = "",
        content_type: str = "",
        now_ms: int | None = None,
    ) -> str:
        """Compute an `a_bogus` signature for the serialized query string."""
        if "multipart/form-data" in content_type.lower():
            body = ""
        now = now_ms if now_ms is not None else int(time() * 1000)
        if now < _FORTNIGHT_EPOCH_MS:
            raise ValueError(f"clock is before the a_bogus epoch: {now}")

        fields = self._fields(query, body, now)
        version = _mask_pair(_SDK_VERSION[:2], self._rng) + _mask_pair(
            _SDK_VERSION[2:],
            self._rng,
            low=_probe_noise(self._rng),
            high=_tripwire_noise(self._rng),
        )
        checksum = 0
        for byte in version:
            checksum ^= byte
        for name in _FIELD_ORDER:
            checksum ^= fields[name]

        body_bytes = (
            bytes(fields[name] for name in _FIELD_ORDER)
            + _js_bytes(self.browser_info)
            + _js_bytes(f"{(now + 3) & 0xFF},")
            + bytes((checksum,))
        )
        header = bytes(
            _mask_pair(
                _HEADER_MAGIC,
                self._rng,
                high=_header_noise(self.user_agent, self._rng),
            )
        )
        frame = _expand_noise(body_bytes, self._rng)
        sealed = _rc4(bytes((_PAYLOAD_KEY,)), bytes(version) + frame)
        return _encode_base64(header + sealed, "s4")
