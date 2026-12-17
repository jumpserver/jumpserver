from collections.abc import Callable
from ctypes import *
from typing import TypedDict

from .ecc import ECCrefPublicKey, ECCrefPrivateKey, ECCKeyPair, ECCSignature, sm2_signature_values
from .exception import GMDeviceError
from .session_mixin import SM3Mixin, SM4Mixin, SM2Mixin


class _DeviceInfo(Structure):
    _fields_ = [
        ("IssuerName", c_char * 40),
        ("DeviceName", c_char * 16),
        ("DeviceSerial", c_char * 16),
        ("DeviceVersion", c_uint),
        ("StandardVersion", c_uint),
        ("AsymAlgAbility", c_uint * 2),
        ("SymAlgAbility", c_uint),
        ("HashAlgAbility", c_uint),
        ("BufferSize", c_uint),
    ]


class DeviceInfo(TypedDict):
    issuer_name: str
    device_name: str
    device_serial: str
    device_version: int
    standard_version: int
    asym_alg_ability: tuple[int, int]
    sym_alg_ability: int
    hash_alg_ability: int
    buffer_size: int


class Session(SM2Mixin, SM3Mixin, SM4Mixin):
    _closed = False

    def __init__(self, driver, session):
        super().__init__()
        self._session = session
        self._driver = driver

    def get_device_info(self) -> DeviceInfo:
        return self._read_device_info(self._driver.SDF_GetDeviceInfo)

    def _read_device_info(self, get_info: Callable[..., int], *, binary_serial: bool = False) -> DeviceInfo:
        info = _DeviceInfo()
        ret = get_info(self._session, pointer(info))
        if ret != 0:
            raise GMDeviceError("get device info failed", ret)
        serial = info.DeviceSerial.decode("ascii", errors="replace").rstrip()
        if binary_serial:
            serial = string_at(addressof(info) + _DeviceInfo.DeviceSerial.offset, 16).hex()
        return {
            "issuer_name": info.IssuerName.decode("gb18030", errors="replace").rstrip(),
            "device_name": info.DeviceName.decode("gb18030", errors="replace").rstrip(),
            "device_serial": serial,
            "device_version": info.DeviceVersion,
            "standard_version": info.StandardVersion,
            "asym_alg_ability": (info.AsymAlgAbility[0], info.AsymAlgAbility[1]),
            "sym_alg_ability": info.SymAlgAbility,
            "hash_alg_ability": info.HashAlgAbility,
            "buffer_size": info.BufferSize,
        }

    def generate_random(self, length=64):
        random_data = (c_ubyte * length)()
        ret = self._driver.SDF_GenerateRandom(self._session, c_int(length), random_data)
        if ret != 0:
            raise GMDeviceError("generate random error", ret)
        return bytes(random_data)

    def generate_ecc_key_pair(self, alg_id):
        public_key = ECCrefPublicKey()
        private_key = ECCrefPrivateKey()
        ret = self._driver.SDF_GenerateKeyPair_ECC(
            self._session,
            c_uint(alg_id),
            c_int(256),
            pointer(public_key),
            pointer(private_key),
        )
        if ret != 0:
            raise GMDeviceError("generate ecc key pair failed", ret)
        return ECCKeyPair(public_key.encode(), private_key.encode())

    def verify_sign_ecc(self, alg_id: int, public_key: bytes, raw_data: bytes, sign_data: bytes) -> bool:
        pk = ECCrefPublicKey.from_bytes(public_key)
        if len(raw_data) != 32:
            raise ValueError("SM2 verification requires a 32-byte digest")

        r, s = sm2_signature_values(sign_data)
        signature = ECCSignature()
        signature.r[32:] = r
        signature.s[32:] = s

        plain_text = (c_ubyte * len(raw_data))(*raw_data)
        ret = self._driver.SDF_ExternalVerify_ECC(
            self._session,
            c_uint(alg_id),
            pointer(pk),
            plain_text,
            c_uint(len(plain_text)),
            pointer(signature),
        )
        if ret != 0:
            raise GMDeviceError("verify_sign", ret)
        return True

    def close(self) -> None:
        if self._closed:
            return
        ret = self._driver.SDF_CloseSession(self._session)
        if ret != 0:
            raise GMDeviceError("close session failed", ret)
        self._closed = True
