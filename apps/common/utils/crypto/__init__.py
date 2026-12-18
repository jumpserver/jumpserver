from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from common.sdk.gm import open_gm_device, CryptoVendor, Device

from .common import *
from .session import *
from .rsa_aes import *
from .gm import *


class Crypto:
    cryptor_map = {
        'aes_ecb': aes_ecb_crypto,
        'aes_gcm': aes_crypto,
        'aes': aes_crypto,
        'gm_sm4_ecb': gm_sm4_ecb_crypto,
        'gm': gm_sm4_ecb_crypto,
    }
    cryptos = []

    def __init__(self) -> None:
        self.gm_device: Device | None = None
        crypt_algo = settings.SECURITY_DATA_CRYPTO_ALGO
        if not crypt_algo and settings.GM_DEVICE_ENABLE:
            cryptor, _ = self.get_gm_device_crypto()
        else:
            cryptor = self.cryptor_map.get(crypt_algo or 'aes')
        if cryptor is None:
            raise ImproperlyConfigured(
                f'Crypto method not supported {settings.SECURITY_DATA_CRYPTO_ALGO}'
            )
        others = set(self.cryptor_map.values()) - {cryptor}
        self.cryptos = [cryptor, *others]

    def get_gm_device_crypto(self) -> tuple[GMDeviceSM4EcbCrypto | GMDeviceSM4Fallback, str]:
        vendor = CryptoVendor.from_str(settings.GM_VENDOR_NAME)
        device = None
        try:
            device = open_gm_device(vendor)
            crypto = get_gm_device_sm4_ecb_crypto(device)
            self.gm_device = device
        except Exception:
            if device is not None:
                try:
                    device.close()
                except Exception:
                    pass
            crypto = GMDeviceSM4Fallback(settings.SECRET_KEY)
        return crypto, 'gm_device'

    @property
    def encryptor(self):
        return self.cryptos[0]

    def encrypt(self, text):
        if text is None:
            return text
        return self.encryptor.encrypt(text)

    def decrypt(self, text):
        for i, cryptor in enumerate(self.cryptos):
            try:
                origin_text = cryptor.decrypt(text)
                if i == 0:
                    return origin_text
                if origin_text:
                    # 有时不同算法解密不报错，但是返回空字符串
                    return origin_text
            except Exception:
                continue


crypto = Crypto()
