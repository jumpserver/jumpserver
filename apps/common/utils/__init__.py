"""Shared utilities with explicit re-exports for existing callers."""

from . import ip
from .common import (
    Time, bulk_get, capacity_convert, combine_seq, convert_html_to_markdown, convert_html_to_text,
    dict_get_any, distinct, get_common_request_ip, get_cpu_load, get_disk_usage,
    get_docker_mem_usage_if_limit, get_file_by_arch, get_logger, get_memory_usage, get_request_ip,
    get_request_ip_or_data, get_request_user_agent, get_short_uuid_str, get_syslogger,
    get_trusted_request_ip, group_by_count, group_obj_by_count, is_macos, is_uuid, lazyproperty,
    logger, make_dirs, many_get, pretty_string, set_or_append_attr_bulk, setattr_bulk,
    static_or_direct, sum_capacity, test_ip_connectivity, text_hmac_sha256, timeit, timesince,
    unique, validate_ip, with_cache,
)
from .crypto import (
    AESCrypto, AESCryptoGCM, BaseCrypto, BaseCryptoSuite, Crypto, ENCRYPTED_SEPARATOR,
    GMDeviceSM4EcbCrypto, GMSM4EcbCrypto, GmCryptoSuite, Hasher, MIN_KEY_CIPHER_BYTES,
    RsaAesCryptoSuite, SessionDecryptError, Sm3Hasher, aes_crypto, aes_ecb_crypto, crypto,
    decrypt_session_password, gen_gm_key_pair, gen_key_pair, get_aes_crypto,
    get_gm_device_sm4_ecb_crypto, get_gm_sm4_ecb_crypto, gm_sm4_ecb_crypto, padding_key,
    secret_pattern, split_browser_envelope,
)
from .django import (
    asset_permission_date_expired_default, bulk_create_with_signal, date_expired_default,
    format_email_subject, get_log_keep_day, get_object_or_none, get_request_os, reverse,
    safe_next_url, send_mail, union_queryset, user_date_expired_default,
)
from .encode import (
    Signer, Singleton, UUID_PATTERN, content_md5, data_to_json, encrypt_password,
    ensure_last_char_is_ascii, get_signer, is_openssh_format_key, make_signature,
    parse_ssh_private_key_str, parse_ssh_public_key_str, signer, ssh_key_gen, ssh_key_string_to_obj,
    ssh_private_key_gen, ssh_pubkey_gen, validate_ssh_private_key, validate_ssh_public_key,
)
from .http import (
    http_date, http_to_unixtime, is_false, is_true, iso8601_to_unixtime, to_unixtime,
)
from .ip import (
    contains_ip, get_ip_city, get_ip_city_by_geoip, get_ip_city_by_ip2region, in_ip_segment, is_ip,
    is_ip_address, is_ip_network, is_ip_segment, lookup_domain,
)
from .jumpserver import FlashMessageUtil
from .random import (
    random_datetime, random_ip, random_replace_char, random_string, remove_exclude_char,
    string_punctuation,
)
from .translate import (
    hello, i18n_fmt, i18n_trans, translate_value,
)
