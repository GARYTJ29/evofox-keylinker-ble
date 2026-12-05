"""KeyLinker BLE protocol helpers, reimplemented from KeyLinker 3.73
(com.pulsenet.inputset, classes util.e / util.b / util.b1).

Packet (plaintext): [opcode, length, seq, random, payload..., crc8]
  length = len(payload) + 5, crc8 is over every byte before it.
On the air the packet is scrambled with fixed XOR tables (encode/decode below).
"""
import random

SERVICE = "d7f010e0-660d-46e9-96c3-19c4148bdab5"
CHAR_WRITE = "d7f010e1-660d-46e9-96c3-19c4148bdab5"
CHAR_NOTIFY = "d7f010e2-660d-46e9-96c3-19c4148bdab5"

# util.e.f2745f: CRC-8 lookup table, polynomial 0x79, init 0
CRC_TABLE = [0, 121, 242, 139, 51, 74, 193, 184, 102, 31, 148, 237, 85, 44, 167, 222, 204, 181, 62, 71, 255, 134, 13, 116, 170, 211, 88, 33, 153, 224, 107, 18, 79, 54, 189, 196, 124, 5, 142, 247, 41, 80, 219, 162, 26, 99, 232, 145, 131, 250, 113, 8, 176, 201, 66, 59, 229, 156, 23, 110, 214, 175, 36, 93, 158, 231, 108, 21, 173, 212, 95, 38, 248, 129, 10, 115, 203, 178, 57, 64, 82, 43, 160, 217, 97, 24, 147, 234, 52, 77, 198, 191, 7, 126, 245, 140, 209, 168, 35, 90, 226, 155, 16, 105, 183, 206, 69, 60, 132, 253, 118, 15, 29, 100, 239, 150, 46, 87, 220, 165, 123, 2, 137, 240, 72, 49, 186, 195, 235, 146, 25, 96, 216, 161, 42, 83, 141, 244, 127, 6, 190, 199, 76, 53, 39, 94, 213, 172, 20, 109, 230, 159, 65, 56, 179, 202, 114, 11, 128, 249, 164, 221, 86, 47, 151, 238, 101, 28, 194, 187, 48, 73, 241, 136, 3, 122, 104, 17, 154, 227, 91, 34, 169, 208, 14, 119, 252, 133, 61, 68, 207, 182, 117, 12, 135, 254, 70, 63, 180, 205, 19, 106, 225, 152, 32, 89, 210, 171, 185, 192, 75, 50, 138, 243, 120, 1, 223, 166, 45, 84, 236, 149, 30, 103, 58, 67, 200, 177, 9, 112, 251, 130, 92, 37, 174, 215, 111, 22, 157, 228, 246, 143, 4, 125, 197, 188, 55, 78, 144, 233, 98, 27, 163, 218, 81, 40]
# util.e.f2746g / f2747h: XOR keys
KEY_G = [51, 99, 157, 121, 242, 219, 162, 26, 170, 33, 139, 232, 116, 211, 88]
KEY_H = [161, 82, 213, 163, 245, 137, 246, 143, 240, 157, 72, 147, 234, 52, 49, 186, 195, 77, 198, 235, 73, 96, 216, 163, 218, 42, 83, 141, 244, 97, 24, 191, 174, 215, 111, 81, 228, 160, 217, 146]


def crc8(data) -> int:
    c = 0
    for b in data:
        c = CRC_TABLE[c ^ (b & 0xFF)]
    return c


def encode(plain: bytes) -> bytes:
    """util.e.h(): scramble a plaintext packet for writing."""
    p = list(plain)
    n = len(p)
    o = [0] * n
    s = p[2] + p[3]
    o[0] = (p[0] ^ (s - 154)) & 0xFF
    o[1] = (p[1] ^ (s + 155)) & 0xFF
    o[2] = ((p[2] - 173) ^ p[3]) & 0xFF
    o[3] = ((p[3] + 191) ^ 219) & 0xFF
    for i in range(4, n - 1):
        o[i] = (p[i] ^ (s - KEY_G[i - 4])) & 0xFF
    o[n - 1] = p[n - 1]
    off = (o[3] & 2) * 10
    return bytes((o[i] ^ KEY_H[off + i]) & 0xFF for i in range(n))


def decode(wire: bytes) -> bytes:
    """util.e.g(): unscramble a received notification."""
    w = list(wire)
    n = len(w)
    off = 20 if ((w[3] ^ KEY_H[3]) & 2) else 0
    o = [(w[i] ^ KEY_H[off + i]) & 0xFF for i in range(n)]
    o[3] = ((o[3] ^ 219) - 191) & 0xFF
    o[2] = ((o[2] ^ o[3]) + 173) & 0xFF
    s = o[2] + o[3]
    o[1] = (o[1] ^ (s + 155)) & 0xFF
    o[0] = (o[0] ^ (s - 154)) & 0xFF
    for i in range(4, n - 1):
        o[i] = (o[i] ^ (s - KEY_G[i - 4])) & 0xFF
    return bytes(o)


class Sequencer:
    """util.e.K(): odd counts -> n % 128, even counts -> n % 128 + 128."""

    def __init__(self) -> None:
        self.n = 0

    def next(self) -> int:
        self.n += 1
        return (self.n % 128) + 128 if self.n % 2 == 0 else self.n % 128


def build(opcode: int, payload, seq: int) -> bytes:
    """Plaintext packet in the simple form used by util.e (B()-length commands)."""
    body = [opcode, len(payload) + 5, seq, random.randrange(256), *payload]
    return bytes(body + [crc8(body)])


class MultiHeader:
    """Header counters of the multi-packet writers (util.e.k0/l0/m0, e.p() and e.I()).

    byte1 = (d % 8) << 5 | (len(payload) + 5), where d counts down 7, 6, 5, ... (e.p)
    byte2 = (c % 2) << 7 | packet_index << 3 | (c % 8), where c counts up 1, 2, 3, ... (e.I)
    """

    def __init__(self) -> None:
        self.d = 0
        self.c = 0

    def length_byte(self, n_payload: int) -> int:
        if self.d == 0:
            self.d = 8
        self.d -= 1
        return ((self.d % 8) << 5) | ((n_payload + 5) & 0x1F)

    def seq_byte(self, index: int) -> int:
        self.c += 1
        return ((self.c % 2) << 7) | ((index & 0x0F) << 3) | (self.c % 8)


    def seq_byte_new(self, index: int) -> int:
        """e.D(), used by e.m0 when j0.f2777j (new protocol, page1 [8] bit 1) is set:
        (c % 2) << 7 | (index & 0xF) << 3 | (index >> 4) & 7."""
        self.c += 1
        return ((self.c % 2) << 7) | ((index & 0x0F) << 3) | ((index >> 4) & 0x07)


def build_multi(opcode: int, payload, index: int, hdr: MultiHeader) -> bytes:
    """Plaintext packet for a multi-packet write (payload at most 15 bytes)."""
    assert len(payload) <= 15
    body = [opcode, hdr.length_byte(len(payload)), hdr.seq_byte(index), random.randrange(256), *payload]
    return bytes(body + [crc8(body)])


def build_macro(payload, index: int, slot: int, hdr: MultiHeader) -> bytes:
    """e.m0 (opcode 0x35) in new-protocol mode: byte1 = slot << 5 | len (e.r), byte2 = e.D()."""
    assert len(payload) <= 15 and 0 <= slot < 8
    body = [0x35, (slot << 5) | ((len(payload) + 5) & 0x1F), hdr.seq_byte_new(index),
            random.randrange(256), *payload]
    return bytes(body + [crc8(body)])


def check(plain: bytes) -> bool:
    return len(plain) >= 5 and crc8(plain[:-1]) == plain[-1]


def _selftest() -> None:
    seq = Sequencer()
    for _ in range(500):
        n = random.randrange(0, 15)
        pkt = build(random.randrange(256), [random.randrange(256) for _ in range(n)], seq.next())
        assert decode(encode(pkt)) == pkt, pkt.hex()
        assert check(pkt)


_selftest()
