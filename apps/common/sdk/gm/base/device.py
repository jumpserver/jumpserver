import base64
from ctypes import *
from .session import DeviceInfo, Session
from .ecc import ECCKeyPair
from .cipher import *
from .digest import *
from .const import HASH_ALG_ID, SGD_SM2_1, SM2_DEFAULT_ID
from django.conf import settings


class Device:
    hash_algorithms = HASH_ALG_ID
    sm2_sign_algorithm = SGD_SM2_1
    _driver = None
    __device = None
    name: str | None = None

    def open(self, driver_path):
        if self.__device is not None:
            return

        # 如果设置里指定了 要覆盖
        if settings.GM_DRIVER_PATH:
            driver_path = settings.GM_DRIVER_PATH

        self.__load_driver(driver_path)
        # open device
        self.__open_device()
        self.reset_key_store()

    def close(self):
        if self.__device is None:
            raise Exception("device not turned on")
        ret = self._driver.SDF_CloseDevice(self.__device)
        if ret != 0:
            raise Exception("turn off device failed")
        self.__device = None

    def new_session(self):
        session = c_void_p()
        ret = self._driver.SDF_OpenSession(self.__device, pointer(session))
        if ret != 0:
            raise Exception("create session failed")
        return Session(self._driver, session)

    def get_device_info(self) -> DeviceInfo:
        session = self.new_session()
        try:
            return session.get_device_info()
        finally:
            session.close()

    def generate_ecc_key_pair(self) -> ECCKeyPair:
        session = self.new_session()
        try:
            return session.generate_ecc_key_pair(alg_id=self.sm2_sign_algorithm)
        finally:
            session.close()

    def generate_random(self, length: int = 64) -> bytes:
        session = self.new_session()
        try:
            return session.generate_random(length)
        finally:
            session.close()

    def verify_sign(self, public_key: str | bytes, raw_data: str | bytes, sign_data: str | bytes) -> bool:
        session = self.new_session()
        try:
            return session.verify_sign_ecc(
                self.sm2_sign_algorithm,
                base64.b64decode(public_key),
                base64.b64decode(raw_data),
                base64.b64decode(sign_data),
            )
        finally:
            session.close()

    def verify_sm2_signature(
        self, public_key: bytes, message: bytes, signature: bytes, signer_id: bytes = SM2_DEFAULT_ID,
    ) -> bool:
        session = self.new_session()
        try:
            return self.verify_sm2_in_session(session, public_key, message, signature, signer_id)
        finally:
            session.close()

    def verify_sm2_in_session(
        self, session: Session, public_key: bytes, message: bytes, signature: bytes,
        signer_id: bytes = SM2_DEFAULT_ID,
    ) -> bool:
        """Hash ZA and the original message on the device, then verify its DER signature."""
        session.hash_init(self.hash_algorithms["sm3"], public_key=public_key, signer_id=signer_id)
        session.hash_update(message)
        digest = session.hash_final()
        return session.verify_sign_ecc(self.sm2_sign_algorithm, public_key, digest, signature)

    def sm3_hmac(self, key: bytes, data: bytes) -> bytes:
        session = self.new_session()
        try:
            return session.sm3_hmac(key, data)
        finally:
            session.close()

    def new_sm2_ecc_cipher(self, public_key, private_key):
        session = self.new_session()
        return ECCCipher(session, public_key, private_key)

    def new_sm4_ebc_cipher(self, key_val):
        session = self.new_session()
        return EBCCipher(session, key_val)

    def new_sm4_cbc_cipher(self, key_val, iv):
        session = self.new_session()
        return CBCCipher(session, key_val, iv)

    def new_digest(self, mode: str = "sm3") -> Digest:
        session = self.new_session()
        try:
            return Digest(session, mode, self.hash_algorithms)
        except Exception:
            session.close()
            raise

    def __load_driver(self, path):
        # check driver status
        if self._driver is not None:
            raise Exception("already load driver")
        # load driver
        self._driver = cdll.LoadLibrary(path)

    def __open_device(self):
        device = c_void_p()
        ret = self._driver.SDF_OpenDevice(pointer(device))
        if ret != 0:
            raise Exception("open {} device failed".format(self.name), ret)
        self.__device = device

    def reset_key_store(self):
        pass
