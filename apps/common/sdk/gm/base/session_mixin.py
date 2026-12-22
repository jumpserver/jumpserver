from .const import ECC_KEY_BITS_256, ECC_POINT_UNCOMPRESSED, HASH_DIGEST_SIZES
from .ecc import *
from .exception import GMDeviceError


class BaseMixin:
    _driver: CDLL
    _session: c_void_p


class SM2Mixin(BaseMixin):
    def ecc_encrypt(self, public_key: bytes, plain_text: bytes, alg_id: int) -> bytes:
        pk = ECCrefPublicKey.from_bytes(public_key)
        data = (c_ubyte * len(plain_text))(*plain_text)
        ecc_data = new_ecc_cipher_cla(len(plain_text))()
        ret = self._driver.SDF_ExternalEncrypt_ECC(self._session, c_uint(alg_id), pointer(pk), data,
                                                   c_uint(len(plain_text)), pointer(ecc_data))
        if ret != 0:
            raise Exception("ecc encrypt failed", ret)
        return ecc_data.encode()

    def ecc_decrypt(self, private_key: bytes, cipher_text: bytes, alg_id: int) -> bytes:
        if len(private_key) != 32:
            raise ValueError("SM2 private key must contain 32 bytes")
        if len(cipher_text) <= 97 or cipher_text[0] != ECC_POINT_UNCOMPRESSED:
            raise ValueError("Invalid SM2 ciphertext")
        vk = ECCrefPrivateKey(ECC_KEY_BITS_256, (c_ubyte * 64).from_buffer_copy(bytes(32) + private_key))

        pos = 1
        # c1
        x = bytes([0] * 32) + bytes(cipher_text[pos:pos + 32])
        pos += 32
        y = bytes([0] * 32) + bytes(cipher_text[pos:pos + 32])
        pos += 32

        # c2
        c = bytes(cipher_text[pos:-32])
        l = len(c)

        # c3
        m = bytes(cipher_text[-32:])

        ecc_data = new_ecc_cipher_cla(l)(
            (c_ubyte * 64)(*x),
            (c_ubyte * 64)(*y),
            (c_ubyte * 32)(*m),
            c_uint(l),
            (c_ubyte * l)(*c),
        )
        temp_data = (c_ubyte * l)()
        temp_data_length = c_uint(l)
        ret = self._driver.SDF_ExternalDecrypt_ECC(self._session, c_uint(alg_id), pointer(vk),
                                                   pointer(ecc_data),
                                                   temp_data, pointer(temp_data_length))
        if ret != 0:
            raise GMDeviceError("ecc decrypt failed", ret)
        if temp_data_length.value != l:
            raise GMDeviceError("invalid SM2 plaintext length returned by device", -1)
        return bytes(temp_data)


class SM3Mixin(BaseMixin):
    _digest_size: int | None = None

    def hash_init(self, alg_id: int, public_key: bytes | None = None, signer_id: bytes = b'') -> None:
        self._digest_size = None
        if alg_id not in HASH_DIGEST_SIZES:
            raise ValueError(f"Unsupported hash algorithm: {alg_id}")
        pk = ECCrefPublicKey.from_bytes(public_key) if public_key is not None else None
        signer = (c_ubyte * len(signer_id))(*signer_id) if signer_id else None
        # Supplying the SM2 public key and ID makes SDF include ZA in the hash.
        ret = self._driver.SDF_HashInit(
            self._session, c_uint(alg_id), pointer(pk) if pk is not None else None,
            signer, c_uint(len(signer_id)),
        )
        if ret != 0:
            raise GMDeviceError("hash init failed,alg id is {}".format(alg_id), ret)
        self._digest_size = HASH_DIGEST_SIZES[alg_id]

    def hash_update(self, data):
        data = (c_ubyte * len(data))(*data)
        ret = self._driver.SDF_HashUpdate(self._session, data, c_uint(len(data)))
        if ret != 0:
            raise GMDeviceError("hash update failed", ret)

    def hash_final(self) -> bytes:
        expected = self._digest_size
        if expected is None:
            raise ValueError("Hash is not initialized")
        self._digest_size = None
        # SDF treats the length as output only. Reserve space before entering native code.
        result_data = (c_ubyte * max(HASH_DIGEST_SIZES.values()))()
        result_length = c_uint(len(result_data))
        ret = self._driver.SDF_HashFinal(self._session, result_data, pointer(result_length))
        if ret != 0:
            raise GMDeviceError("hash final failed", ret)
        if not 0 < result_length.value <= expected:
            raise GMDeviceError("invalid hash length returned by device", -1)
        if result_length.value != expected:
            raise ValueError("Incomplete hash returned by device")
        return bytes(result_data[:expected])

    def sm3_hmac(self, key: bytes, data: bytes) -> bytes:
        key_buf = (c_ubyte * len(key))(*key)
        data_buf = (c_ubyte * len(data))(*data)
        hash_buf = (c_ubyte * 32)()
        hash_length = c_uint(len(hash_buf))
        ret = self._driver.SPII_SM3Hmac(
            self._session,
            key_buf, c_uint(len(key)),
            data_buf, c_uint(len(data)),
            hash_buf, pointer(hash_length),
        )
        if ret != 0:
            raise GMDeviceError("sm3 hmac failed", ret)
        if hash_length.value != len(hash_buf):
            raise GMDeviceError("invalid SM3 HMAC length returned by device", -1)
        return bytes(hash_buf)


class SM4Mixin(BaseMixin):

    def encrypt(self, plain_text, key, alg, iv=None):
        return self.__do_cipher_action(plain_text, key, alg, iv, True)

    def decrypt(self, cipher_text, key, alg, iv=None):
        return self.__do_cipher_action(cipher_text, key, alg, iv, False)

    def __do_cipher_action(self, text, key, alg, iv=None, encrypt=True):
        text_buf = (c_ubyte * len(text))(*text)
        key_buf = (c_ubyte * len(key))(*key)

        iv_buf = None
        iv_len = 0
        if iv is not None:
            iv_buf = (c_ubyte * len(iv))(*iv)
            iv_len = len(iv)

        temp_data = (c_ubyte * len(text))()
        temp_data_length = c_int()
        if encrypt:
            ret = self._driver.SPII_EncryptEx(
                self._session, text_buf, c_int(len(text)),
                key_buf, c_int(len(key)),
                iv_buf, c_int(iv_len),
                c_int(alg),
                temp_data, pointer(temp_data_length),
            )
            if ret != 0:
                raise GMDeviceError("encrypt failed", ret)
        else:
            ret = self._driver.SPII_DecryptEx(
                self._session, text_buf, c_int(len(text)),
                key_buf, c_int(len(key)),
                iv_buf, c_int(iv_len),
                c_int(alg),
                temp_data, pointer(temp_data_length),
            )
            if ret != 0:
                raise GMDeviceError("decrypt failed", ret)
        return temp_data[:temp_data_length.value]
