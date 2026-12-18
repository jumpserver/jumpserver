import secrets
from ctypes import Structure, c_ubyte, c_uint32, pointer

from ..base.const import ECC_KEY_BITS_256, ECC_POINT_UNCOMPRESSED
from ..base.ecc import (
    ECCKeyPair, ECCSignature, ECCrefPrivateKey, ECCrefPublicKey,
    SM2_ORDER, sm2_coordinates, sm2_signature_values,
)
from ..base.exception import GMDeviceError
from ..base.session import DeviceInfo, Session as BaseSession
from .const import (
    HASH_DIGEST_SIZES, MAX_HASH_CHUNK, MAX_SM2_PLAINTEXT,
    SDR_VERIFYERR, SGD_SM2_1, SGD_SM2_3, SGD_SM3,
)
from .session_mixin import SM4Mixin, as_uchar_array


class _ECCCipher(Structure):
    # HSCTU uses a 64-byte M field and a variable-length C tail.
    _fields_ = [
        ("x", c_ubyte * 64),
        ("y", c_ubyte * 64),
        ("M", c_ubyte * 64),
        ("L", c_uint32),
        ("C", c_ubyte * MAX_SM2_PLAINTEXT),
    ]


def _public_key(data: bytes) -> ECCrefPublicKey:
    # HSCTU example/test.c places each 256-bit component at offset zero.
    x, y = sm2_coordinates(data)
    key = ECCrefPublicKey()
    key.bits = ECC_KEY_BITS_256
    key.x[:32], key.y[:32] = x, y
    return key


def _private_key(data: bytes) -> ECCrefPrivateKey:
    if len(data) != 32:
        raise ValueError("SM2 private key must contain 32 bytes")
    key = ECCrefPrivateKey()
    key.bits = ECC_KEY_BITS_256
    key.K[:32] = data
    return key


def _check(operation: str, ret: int) -> None:
    if ret:
        raise GMDeviceError(operation, ret)


class Session(SM4Mixin, BaseSession):
    def get_device_info(self) -> DeviceInfo:
        return self._read_device_info(self._driver.HS_SDF_GetDeviceInfo, binary_serial=True)

    def generate_random(self, length: int = 64) -> bytes:
        if length < 0:
            raise ValueError("Invalid random length")
        result = bytearray()
        while len(result) < length:
            # Header lists 8/16/32/256-byte requests. Trim only the final block.
            remaining = length - len(result)
            size = 256 if remaining >= 256 else 32
            buf = (c_ubyte * size)()
            _check("SCTU random", self._driver.HS_SDF_GenerateRandom(self._session, c_uint32(size), buf))
            result.extend(buf[:remaining])
        return bytes(result)

    def generate_ecc_key_pair(self, alg_id: int) -> ECCKeyPair:
        if alg_id not in (SGD_SM2_1, SGD_SM2_3):
            raise ValueError("Unsupported SCTU SM2 algorithm")
        # HS_SDF_GenerateKeyPair overwrites a persistent slot. pointMul uses the
        # preceding random value instead. Verify the pairing before returning it.
        private = self.generate_random(32)
        if not 0 < int.from_bytes(private, "big") < SM2_ORDER - 1:
            raise GMDeviceError("Invalid SCTU SM2 scalar", -1)
        point = (c_ubyte * 64)()
        size = c_uint32(len(point))
        _check("SCTU SM2 point multiplication", self._driver.HS_SDF_pointMul_SM2(
            self._session, point, pointer(size),
        ))
        if size.value != len(point) or not any(point):
            raise GMDeviceError("Invalid SCTU SM2 point", -1)
        public = bytes([ECC_POINT_UNCOMPRESSED]) + bytes(point)
        digest = as_uchar_array(secrets.token_bytes(32))
        signature = ECCSignature()
        _check("SCTU SM2 pair check sign", self._driver.HS_SDF_ExternalSign_SM2(
            self._session, c_uint32(SGD_SM2_1), pointer(_private_key(private)), digest,
            c_uint32(32), pointer(signature),
        ))
        _check("SCTU SM2 pair check verify", self._driver.HS_SDF_ExternalVerify_SM2(
            self._session, c_uint32(SGD_SM2_1), pointer(_public_key(public)), digest,
            c_uint32(32), pointer(signature),
        ))
        return ECCKeyPair(public, private)

    def verify_sign_ecc(self, alg_id: int, public_key: bytes, raw_data: bytes, sign_data: bytes) -> bool:
        if alg_id != SGD_SM2_1 or len(raw_data) != 32:
            raise ValueError("SCTU SM2 verification requires a 32-byte digest")
        pk = _public_key(public_key)
        signature = ECCSignature()
        signature.r[:32], signature.s[:32] = sm2_signature_values(sign_data)
        ret = self._driver.HS_SDF_ExternalVerify_SM2(
            self._session, c_uint32(alg_id), pointer(pk), as_uchar_array(raw_data),
            c_uint32(len(raw_data)), pointer(signature),
        )
        if ret == SDR_VERIFYERR:
            return False
        _check("SCTU SM2 verify", ret)
        return True

    def ecc_encrypt(self, public_key: bytes, plain_text: bytes, alg_id: int) -> bytes:
        if alg_id != SGD_SM2_3 or not 1 <= len(plain_text) <= MAX_SM2_PLAINTEXT:
            raise ValueError("Invalid SCTU SM2 encryption parameters")
        cipher = _ECCCipher()
        _check("SCTU SM2 encrypt", self._driver.HS_SDF_ExternalEncrypt_SM2(
            self._session, c_uint32(alg_id), pointer(_public_key(public_key)),
            as_uchar_array(plain_text), c_uint32(len(plain_text)), pointer(cipher),
        ))
        if cipher.L != len(plain_text):
            raise GMDeviceError("Invalid SCTU SM2 ciphertext length", -1)
        # External format remains 04 || X || Y || C2 || C3.
        return (
            bytes([ECC_POINT_UNCOMPRESSED]) + bytes(cipher.x[:32]) + bytes(cipher.y[:32])
            + bytes(cipher.C[:cipher.L]) + bytes(cipher.M[:32])
        )

    def ecc_decrypt(self, private_key: bytes, cipher_text: bytes, alg_id: int) -> bytes:
        length = len(cipher_text) - 97
        if alg_id != SGD_SM2_3 or not 1 <= length <= MAX_SM2_PLAINTEXT or cipher_text[0] != ECC_POINT_UNCOMPRESSED:
            raise ValueError("Invalid SCTU SM2 ciphertext")
        cipher = _ECCCipher()
        cipher.x[:32], cipher.y[:32] = cipher_text[1:33], cipher_text[33:65]
        cipher.M[:32] = cipher_text[-32:]
        cipher.L = length
        cipher.C[:length] = cipher_text[65:-32]
        result = (c_ubyte * length)()
        size = c_uint32(length)
        _check("SCTU SM2 decrypt", self._driver.HS_SDF_ExternalDecrypt_SM2(
            self._session, c_uint32(alg_id), pointer(_private_key(private_key)),
            pointer(cipher), result, pointer(size),
        ))
        if size.value != length:
            raise GMDeviceError("Invalid SCTU SM2 plaintext length", -1)
        return bytes(result)

    def hash_init(self, alg_id: int, public_key: bytes | None = None, signer_id: bytes = b'') -> None:
        if alg_id not in HASH_DIGEST_SIZES:
            raise ValueError(f"Unsupported SCTU hash algorithm: {alg_id}")
        if public_key is not None or signer_id:
            if alg_id != SGD_SM3 or public_key is None or not signer_id:
                raise ValueError("SM2 preprocessing requires SM3, a public key and a signer ID")
        pk = pointer(_public_key(public_key)) if public_key is not None else None
        if self._digest_size is not None:
            self.hash_final()
        _check("SCTU hash init", self._driver.HS_SDF_HashInit(
            self._session, c_uint32(alg_id), pk, as_uchar_array(signer_id) if signer_id else None,
            c_uint32(len(signer_id)),
        ))
        self._digest_size = HASH_DIGEST_SIZES[alg_id]

    def hash_update(self, data: bytes) -> None:
        if self._digest_size is None:
            raise ValueError("Hash is not initialized")
        for start in range(0, len(data), MAX_HASH_CHUNK):
            chunk = data[start:start + MAX_HASH_CHUNK]
            ret = self._driver.HS_SDF_HashUpdate(self._session, as_uchar_array(chunk), c_uint32(len(chunk)))
            if ret:
                self._digest_size = None
                raise GMDeviceError("SCTU hash update", ret)

    def hash_final(self) -> bytes:
        expected = self._digest_size
        if expected is None:
            raise ValueError("Hash is not initialized")
        self._digest_size = None
        result = (c_ubyte * max(HASH_DIGEST_SIZES.values()))()
        size = c_uint32(len(result))
        _check("SCTU hash final", self._driver.HS_SDF_HashFinal(self._session, result, pointer(size)))
        if size.value != expected:
            raise GMDeviceError("Invalid SCTU digest length", -1)
        return bytes(result[:expected])

    def sm3_hmac(self, key: bytes, data: bytes) -> bytes:
        if not 1 <= len(key) <= 64:
            raise ValueError("SCTU HMAC requires an external key of 1 to 64 bytes")
        result = (c_ubyte * 32)()
        size = c_uint32(len(result))
        args = (self._session, c_uint32(SGD_SM3), as_uchar_array(key), c_uint32(len(key)), c_uint32(0))
        if 0 < len(data) <= MAX_HASH_CHUNK:
            _check("SCTU HMAC", self._driver.HS_SDF_HMAC(
                *args, as_uchar_array(data), c_uint32(len(data)), result, pointer(size),
            ))
        else:
            _check("SCTU HMAC init", self._driver.HS_SDF_HMACInit(*args))
            for start in range(0, len(data), MAX_HASH_CHUNK):
                chunk = data[start:start + MAX_HASH_CHUNK]
                _check("SCTU HMAC update", self._driver.HS_SDF_HMACUpdate(
                    self._session, as_uchar_array(chunk), c_uint32(len(chunk)),
                ))
            _check("SCTU HMAC final", self._driver.HS_SDF_HMACFinal(self._session, result, pointer(size)))
        if size.value != len(result):
            raise GMDeviceError("Invalid SCTU HMAC length", -1)
        return bytes(result)

    def close(self) -> None:
        if self._closed:
            return
        try:
            # Finish an abandoned multipart hash before releasing the SDK session.
            if self._digest_size is not None:
                self.hash_final()
        finally:
            _check("SCTU close session", self._driver.HS_SDF_CloseSession(self._session))
            self._closed = True
