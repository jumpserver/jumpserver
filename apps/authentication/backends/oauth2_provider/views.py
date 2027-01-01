from typing import Any, Dict, List

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from oauth2_provider.settings import oauth2_settings

from authentication.services.client_login_session import (
    CLIENT_ACCESS_TOKEN_EXPIRE_SECONDS, client_login_lifetime, client_login_policy,
)
from authentication.services.private_access import PrivateAccessUnavailable, private_access_mode
from .utils import get_or_create_jumpserver_client_application


@method_decorator(csrf_exempt, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class OAuthAuthorizationServerView(View):
    """
    OAuth 2.0 Authorization Server Metadata Endpoint
    RFC 8414: https://datatracker.ietf.org/doc/html/rfc8414
    
    This endpoint provides machine-readable information about the
    OAuth 2.0 authorization server's configuration.
    """
    
    def get_base_url(self, request) -> str:
        scheme = 'https' if request.is_secure() else 'http'
        host = request.get_host()
        return f"{scheme}://{host}"
    
    def get_supported_scopes(self) -> List[str]:
        scopes_config = oauth2_settings.SCOPES
        if isinstance(scopes_config, dict):
            return list(scopes_config.keys())
        return []
    
    def get_metadata(self, request: HttpRequest) -> Dict[str, Any]:
        base_url = self.get_base_url(request)
        application = get_or_create_jumpserver_client_application()
        # Startup restoration must check the authoritative settings before using saved credentials.
        policy = client_login_policy(use_cache=False)
        lifetime = client_login_lifetime(policy)
        metadata = {
            "issuer": base_url,
            "client_id": application.client_id if application else "Not found any application.",
            "authorization_endpoint": base_url + reverse('authentication:oauth2-provider:authorize'),
            "token_endpoint": base_url + reverse('authentication:oauth2-provider:token'),
            "revocation_endpoint": base_url + reverse('authentication:oauth2-provider:revoke-token'),
            
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "scopes_supported": self.get_supported_scopes(),
            
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "response_modes_supported": ["query"],
            "client_login_policy": policy,
            "client_login_expires_in": int(lifetime.total_seconds()) if lifetime else 0,
        }
        mode = private_access_mode()
        if mode != "off":
            metadata["private_access_required"] = mode == "private"
            metadata["private_access_version"] = 1
        metadata["token_expires_in"] = CLIENT_ACCESS_TOKEN_EXPIRE_SECONDS
        metadata["refresh_token_expires_in"] = int(lifetime.total_seconds()) if lifetime else 0
        return metadata
    
    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        try:
            response = JsonResponse(self.get_metadata(request))
        except PrivateAccessUnavailable:
            response = JsonResponse({"error": "temporarily_unavailable"}, status=503)
        self.add_cors_headers(response)
        return response
    
    def options(self, request, *args, **kwargs):
        response = JsonResponse({})
        self.add_cors_headers(response)
        return response
    
    @staticmethod
    def add_cors_headers(response):
        response['Access-Control-Allow-Origin'] = '*'
        response['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response['Access-Control-Max-Age'] = '3600'
