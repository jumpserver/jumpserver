from ctypes import *

from Cryptodome.Util.asn1 import DerSequence

from .const import ECC_KEY_BITS_256, ECC_POINT_UNCOMPRESSED

ECCref_MAX_BITS = 512
ECCref_MAX_LEN = int((ECCref_MAX_BITS + 7) / 8)
SM2_ORDER = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123


def sm2_coordinates(public_key: bytes) -> tuple[bytes, bytes]:
    if len(public_key) == 65 and public_key[0] == ECC_POINT_UNCOMPRESSED:
        public_key = public_key[1:]
    if len(public_key) != 64:
        raise ValueError("SM2 public key must contain two 32-byte coordinates")
    return public_key[:32], public_key[32:]


def sm2_signature_values(signature: bytes) -> tuple[bytes, bytes]:
    r, s = DerSequence().decode(signature, strict=True, nr_elements=2, only_ints_expected=True)
    if not isinstance(r, int) or not isinstance(s, int) or not (0 < r < SM2_ORDER and 0 < s < SM2_ORDER):
        raise ValueError("Invalid SM2 signature integers")
    return r.to_bytes(32, "big"), s.to_bytes(32, "big")


class EncodeMixin:
    def encode(self):
        raise NotImplementedError


class ECCrefPublicKey(Structure, EncodeMixin):
    _fields_ = [
        ("bits", c_uint),
        ("x", c_ubyte * ECCref_MAX_LEN),
        ("y", c_ubyte * ECCref_MAX_LEN),
    ]

    @classmethod
    def from_bytes(cls, public_key: bytes) -> "ECCrefPublicKey":
        x, y = sm2_coordinates(public_key)
        return cls(
            ECC_KEY_BITS_256,
            (c_ubyte * ECCref_MAX_LEN).from_buffer_copy(b'\0' * 32 + x),
            (c_ubyte * ECCref_MAX_LEN).from_buffer_copy(b'\0' * 32 + y),
        )

    def encode(self):
        return bytes([ECC_POINT_UNCOMPRESSED]) + bytes(self.x[32:]) + bytes(self.y[32:])


class ECCrefPrivateKey(Structure, EncodeMixin):
    _fields_ = [
        (
            "bits",
            c_uint,
        ),
        ("K", c_ubyte * ECCref_MAX_LEN),
    ]

    def encode(self):
        return bytes(self.K[32:])


class ECCCipherEncode(EncodeMixin):

    def __init__(self):
        self.x = None
        self.y = None
        self.M = None
        self.C = None
        self.L = None

    def encode(self):
        c1 = bytes(self.x[32:]) + bytes(self.y[32:])
        c2 = bytes(self.C[: self.L])
        c3 = bytes(self.M)
        return bytes([ECC_POINT_UNCOMPRESSED]) + c1 + c2 + c3


def new_ecc_cipher_cla(length):
    _cache = {}
    cla_name = "ECCCipher{}".format(length)
    if _cache.__contains__(cla_name):
        return _cache[cla_name]
    else:
        cla = type(
            cla_name,
            (Structure, ECCCipherEncode),
            {
                "_fields_": [
                    ("x", c_ubyte * ECCref_MAX_LEN),
                    ("y", c_ubyte * ECCref_MAX_LEN),
                    ("M", c_ubyte * 32),
                    ("L", c_uint),
                    ("C", c_ubyte * length),
                ]
            },
        )
        _cache[cla_name] = cla
        return cla


class ECCKeyPair:
    def __init__(self, public_key, private_key):
        self.public_key = public_key
        self.private_key = private_key


class ECCSignature(Structure, EncodeMixin):
    _fields_ = [
        ("r", c_ubyte * ECCref_MAX_LEN),
        ("s", c_ubyte * ECCref_MAX_LEN),
    ]
