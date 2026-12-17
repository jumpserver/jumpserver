from ctypes import Array, c_ubyte, c_uint32, pointer

from common.sdk.gm.base.exception import GMDeviceError
from common.sdk.gm.base.session_mixin import BaseMixin

from .const import SGD_SM4_CBC, SGD_SM4_ECB

PADDING_PKCS7 = "pkcs7"
PADDING_ZERO = "zero"
PADDING_NONE = "none"


def as_uchar_array(data: bytes | bytearray) -> Array[c_ubyte]:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes or bytearray")
    return (c_ubyte * len(data)).from_buffer_copy(bytes(data))


def zero_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = (-len(data)) % block_size
    if pad_len == 0:
        return data
    return data + b"\x00" * pad_len


def zero_unpad(data: bytes) -> bytes:
    return data.rstrip(b"\x00")


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len]) * pad_len


def pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
    if not data:
        raise ValueError("empty plaintext after decrypt")

    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size:
        raise ValueError("invalid pkcs7 padding")

    if data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("bad pkcs7 padding")

    return data[:-pad_len]


def _key_index(index: int) -> c_uint32:
    if isinstance(index, bool) or not 0 <= index <= 15:
        raise ValueError("SCTU session key index must be between 0 and 15")
    return c_uint32(index)


class SM4Mixin(BaseMixin):
    """SCTU accepts an external key or an explicitly selected session key slot."""

    def import_key(self, key_val: bytes, *, key_index: int) -> int:
        """Replace the specified volatile slot. No slot is selected implicitly."""
        if len(key_val) != 16:
            raise ValueError("SM4 session key must contain 16 bytes")
        ret = self._driver.HS_SDF_ImportSessionKey(
            self._session, _key_index(key_index), as_uchar_array(key_val), c_uint32(len(key_val)),
        )
        if ret != 0:
            raise GMDeviceError("SCTU import session key", ret)
        return key_index

    def destroy_cipher_key(self, key: int) -> None:
        ret = self._driver.HS_SDF_DestroySessionKey(self._session, _key_index(key))
        if ret != 0:
            raise GMDeviceError("SCTU destroy session key", ret)

    def encrypt(
        self,
        plain_text: bytes,
        key: bytes | int,
        alg: int,
        iv: bytes | None = None,
        padding: str = PADDING_ZERO,
    ) -> bytes:
        return self.__do_cipher_action(
            plain_text,
            key,
            alg,
            iv,
            encrypt=True,
            padding=padding,
        )

    def decrypt(
        self,
        cipher_text: bytes,
        key: bytes | int,
        alg: int,
        iv: bytes | None = None,
        padding: str = PADDING_ZERO,
    ) -> bytes:
        return self.__do_cipher_action(
            cipher_text,
            key,
            alg,
            iv,
            encrypt=False,
            padding=padding,
        )

    def __do_cipher_action(
        self,
        text: bytes,
        key: bytes | int,
        alg: int,
        iv: bytes | None = None,
        encrypt: bool = True,
        padding: str = PADDING_ZERO,
    ) -> bytes:
        if not isinstance(text, (bytes, bytearray)):
            raise TypeError("text must be bytes or bytearray")

        text = bytes(text)
        if isinstance(key, int):
            key_index = _key_index(key)
            key_arr = None
            key_length = 0
        else:
            if not isinstance(key, (bytes, bytearray)):
                raise TypeError("key must be bytes, bytearray or a session key index")
            if not key or len(key) % 16:
                raise ValueError("SM4 external key length must be a multiple of 16 bytes")
            key_index = c_uint32(0)
            key_arr = as_uchar_array(key)
            key_length = len(key)

        if alg == SGD_SM4_CBC:
            if iv is None:
                raise ValueError("SM4 CBC mode requires 16 bytes iv")
            if not isinstance(iv, (bytes, bytearray)):
                raise TypeError("iv must be bytes or bytearray")
            iv = bytes(iv)
            if len(iv) != 16:
                raise ValueError("SM4 CBC iv must be 16 bytes")
            iv_arr = as_uchar_array(iv)

        elif alg == SGD_SM4_ECB:
            iv_arr = None

        else:
            raise ValueError(f"unsupported SM4 alg: 0x{alg:08x}")

        if encrypt:
            if padding == PADDING_PKCS7:
                text = pkcs7_pad(text, 16)
            elif padding == PADDING_ZERO:
                text = zero_pad(text, 16)
            elif padding == PADDING_NONE:
                if len(text) == 0 or len(text) % 16 != 0:
                    raise ValueError("plain text length must be multiple of 16 bytes when padding is none")
            else:
                raise ValueError(f"unsupported padding: {padding}")
        else:
            if len(text) == 0 or len(text) % 16 != 0:
                raise ValueError("cipher text length must be multiple of 16 bytes")

        if not text or len(text) > 0xFFFFFFFF:
            raise ValueError("Invalid SCTU SM4 input length")
        action = self._driver.HS_SDF_Encrypt if encrypt else self._driver.HS_SDF_Decrypt
        output = (c_ubyte * len(text))()
        size = c_uint32(len(output))
        ret = action(
            self._session, key_arr, c_uint32(key_length), key_index, c_uint32(alg),
            iv_arr, as_uchar_array(text), c_uint32(len(text)), output, pointer(size),
        )
        if ret != 0:
            raise GMDeviceError("SCTU SM4 encrypt" if encrypt else "SCTU SM4 decrypt", ret)
        if size.value != len(text):
            raise GMDeviceError("Invalid SCTU SM4 output length", -1)

        result = bytes(output)
        if encrypt or padding == PADDING_NONE:
            return result
        if padding == PADDING_PKCS7:
            return pkcs7_unpad(result)
        if padding == PADDING_ZERO:
            return zero_unpad(result)
        raise ValueError(f"unsupported padding: {padding}")
