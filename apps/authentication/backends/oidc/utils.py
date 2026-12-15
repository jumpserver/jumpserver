"""Verify OIDC ID tokens using only the configured algorithm and key source."""

import time

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from django.conf import settings
from requests.exceptions import RequestException

from authentication.const import OIDC_SIGNING_ALGORITHMS
from common.utils import get_logger
from .http import oidc_request

logger = get_logger(__file__)

_EC_CURVES = {'ES256': 'P-256', 'ES384': 'P-384', 'ES512': 'P-521'}


def _hmac_key(algorithm):
    # OIDC Core §3.1.3.7 uses the client secret. Older HS384/512 deployments
    # may have provisioned a separate shared key. Never try both on failure.
    key = settings.AUTH_OPENID_CLIENT_SECRET
    if algorithm in ('HS384', 'HS512') and settings.AUTH_OPENID_PROVIDER_SIGNATURE_KEY:
        key = settings.AUTH_OPENID_PROVIDER_SIGNATURE_KEY
    # Older releases shipped public example credentials. A client ID is public too.
    if not isinstance(key, str) or key.strip() in (
        '', 'client-secret', 'client-id', 'None', settings.AUTH_OPENID_CLIENT_ID.strip(),
    ):
        raise jwt.InvalidKeyError('Missing or unsafe OIDC shared secret')
    return key


def _get_jwks_keys(algorithm, kid=None):
    # Only the configured provider may supply keys. Never use a token's jwk,
    # jku or x5u, or use a symmetric key from a public key set.
    response = oidc_request('GET', settings.AUTH_OPENID_PROVIDER_JWKS_ENDPOINT, timeout=15)
    response.raise_for_status()
    jwks = response.json()
    if not isinstance(jwks, dict) or not isinstance(jwks.get('keys'), list):
        raise jwt.InvalidKeyError('Invalid OIDC key set')

    curve = _EC_CURVES.get(algorithm)
    key_type = 'EC' if curve else 'RSA'
    for key in jwks['keys']:
        if not isinstance(key, dict) or key.get('kty') != key_type:
            continue
        if kid is not None and key.get('kid') != kid:
            continue
        if key.get('alg', algorithm) != algorithm or key.get('use', 'sig') != 'sig':
            continue
        operations = key.get('key_ops', ['verify'])
        if not isinstance(operations, list) or 'verify' not in operations:
            continue
        if curve and key.get('crv') != curve:
            continue
        if 'd' in key:
            continue
        try:
            yield jwt.PyJWK.from_dict(key, algorithm=algorithm)
        except (jwt.PyJWTError, UnsupportedAlgorithm, ValueError, TypeError):
            # An unusable key should not hide a valid one during rotation.
            continue


def validate_and_return_id_token(jws, nonce=None, validate_nonce=True):
    """Fail closed on invalid tokens, missing credentials or unavailable provider keys."""
    algorithm = settings.AUTH_OPENID_PROVIDER_SIGNATURE_ALG
    issuer = settings.AUTH_OPENID_PROVIDER_ENDPOINT
    client_id = settings.AUTH_OPENID_CLIENT_ID
    if not all(isinstance(value, str) and value.strip() for value in (issuer, client_id, algorithm)):
        return None
    if not isinstance(jws, (str, bytes)) or not jws:
        return None
    algorithm = algorithm.strip().upper()
    try:
        header = jwt.get_unverified_header(jws)
        if algorithm not in OIDC_SIGNING_ALGORITHMS or header.get('alg') != algorithm:
            return None
        if algorithm.startswith('HS'):
            keys = [_hmac_key(algorithm)]
        else:
            keys = _get_jwks_keys(algorithm, header.get('kid'))

        for key in keys:
            try:
                claims = jwt.decode(
                    jws, key, algorithms=[algorithm], issuer=issuer, audience=client_id,
                    options={'require': ['iss', 'sub', 'aud', 'iat', 'exp']},
                )
            except jwt.InvalidSignatureError:
                # During key rotation an ID token may not identify its key.
                continue
            if not claims['sub']:
                return None
            if isinstance(claims['aud'], str):
                claims['aud'] = [claims['aud']]
            if (len(claims['aud']) > 1 or 'azp' in claims) and claims.get('azp') != client_id:
                return None
            if time.time() > int(claims['iat']) + settings.AUTH_OPENID_ID_TOKEN_MAX_AGE:
                return None
            if validate_nonce and settings.AUTH_OPENID_USE_NONCE and (not nonce or claims.get('nonce') != nonce):
                return None
            return claims
    except (jwt.PyJWTError, RequestException, UnsupportedAlgorithm, ValueError, TypeError, OverflowError) as exc:
        # Exceptions from the provider or JWT library can include token or key material.
        logger.debug('OIDC ID token verification failed (%s)', type(exc).__name__)
    return None
