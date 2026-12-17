import os
import sys
from ctypes import c_void_p, cdll, pointer

from django.conf import settings

from ..base.device import Device
from ..base.exception import GMDeviceError
from .cipher import CBCCipher, EBCCipher, ECCCipher
from .const import HASH_ALG_ID, SGD_SM2_1
from .session import Session


def _has_usb_bus() -> bool:
    # The Linux SDK can terminate the process when libusb cannot find usbfs.
    for root in ("/dev/bus/usb", "/proc/bus/usb"):
        try:
            with os.scandir(root) as entries:
                if any(entry.name.isdecimal() and entry.is_dir() for entry in entries):
                    return True
        except OSError:
            continue
    return False


class SCTUDevice(Device):
    name = "sctu"
    hash_algorithms = HASH_ALG_ID
    sm2_sign_algorithm = SGD_SM2_1

    def __init__(self) -> None:
        self._handle: c_void_p | None = None
        self.open()

    def open(self, driver_path: str = "libhsctu_guomi_vpn.so") -> None:
        if self._handle is not None:
            return
        if sys.platform == "linux" and not _has_usb_bus():
            raise OSError("SCTU requires a visible USB bus")
        driver = cdll.LoadLibrary(settings.GM_DRIVER_PATH or driver_path)
        handle = c_void_p()
        ret = driver.HS_SDF_OpenDevice(pointer(handle))
        if ret != 0:
            raise GMDeviceError("open sctu device failed", ret)
        if not handle.value:
            raise GMDeviceError("empty sctu device handle", -1)
        self._driver = driver
        self._handle = handle

    def new_session(self) -> Session:
        if self._handle is None or self._driver is None:
            raise RuntimeError("SCTU device is closed")
        session = c_void_p()
        ret = self._driver.HS_SDF_OpenSession(self._handle, pointer(session))
        if ret != 0:
            raise GMDeviceError("open sctu session failed", ret)
        if not session.value:
            raise GMDeviceError("empty sctu session handle", -1)
        return Session(self._driver, session)

    def new_sm2_ecc_cipher(self, public_key: bytes, private_key: bytes) -> ECCCipher:
        return ECCCipher(self.new_session(), public_key, private_key)

    def new_sm4_ebc_cipher(self, key_val: bytes) -> EBCCipher:
        return EBCCipher(self.new_session(), key_val)

    def new_sm4_cbc_cipher(self, key_val: bytes, iv: bytes) -> CBCCipher:
        return CBCCipher(self.new_session(), key_val, iv)

    def close(self) -> None:
        if self._handle is None or self._driver is None:
            return
        ret = self._driver.HS_SDF_CloseDevice(self._handle)
        if ret != 0:
            raise GMDeviceError("close sctu device failed", ret)
        self._handle = None
