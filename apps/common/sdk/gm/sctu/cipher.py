from ..base.cipher import ECCCipher as BaseECCCipher
from ..base.cipher import EBCCipher as BaseEBCCipher
from .const import SGD_SM2_3, SGD_SM4_CBC, SGD_SM4_ECB, SGD_SM4_MAC
from .session import Session

cipher_alg_id = {
    "sm4_ebc": SGD_SM4_ECB,
    "sm4_cbc": SGD_SM4_CBC,
    "sm4_mac": SGD_SM4_MAC,
}


class ECCCipher(BaseECCCipher):
    def encrypt(self, plain_text: bytes) -> bytes:
        return self._session.ecc_encrypt(self.public_key, plain_text, SGD_SM2_3)

    def decrypt(self, cipher_text: bytes) -> bytes:
        return self._session.ecc_decrypt(self.private_key, cipher_text, SGD_SM2_3)


class EBCCipher(BaseEBCCipher):
    def __init__(self, session: Session, key_val: bytes | str) -> None:
        self._session = session
        key = key_val.encode() if isinstance(key_val, str) else bytes(key_val)
        self._key = self._pad(key)
        self._alg = "sm4_ebc"
        self._iv: bytes | None = None

    @staticmethod
    def _pad(data: bytes) -> bytes:
        return data + bytes(-len(data) % 16) if data else bytes(16)

    def encrypt(self, plain_text: bytes) -> bytes:
        return self._session.encrypt(self._pad(plain_text), self._key, cipher_alg_id[self._alg], self._iv)

    def decrypt(self, cipher_text: bytes) -> bytes:
        return self._session.decrypt(cipher_text, self._key, cipher_alg_id[self._alg], self._iv)


class CBCCipher(EBCCipher):
    def __init__(self, session: Session, key: bytes | str, iv: bytes) -> None:
        super().__init__(session, key)
        self._iv = iv
        self._alg = "sm4_cbc"
