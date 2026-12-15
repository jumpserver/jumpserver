from types import SimpleNamespace

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.services import get_ssh_ca_client
from .. import serializers
from ..ssh_ca_settings import get_ssh_ca_settings

__all__ = ['SSHCAOpenBaoTestingAPI', 'SSHCAOpenBaoPublicKeyAPI']


class SSHCAOpenBaoTestingAPI(GenericAPIView):
    serializer_class = serializers.SSHCAOpenBaoSerializer
    rbac_perms = {'POST': 'settings.change_vault'}

    def get_config(self, request: Request) -> SimpleNamespace:
        serializer = self.get_serializer(data=request.data)
        assert isinstance(serializer, serializers.SSHCAOpenBaoSerializer)
        serializer.instance = get_ssh_ca_settings(serializer.fields)
        serializer.is_valid(raise_exception=True)
        config = serializer.connection_config()
        if not config.SSH_CA_OPENBAO_ADDR:
            raise ValidationError({
                'SSH_CA_OPENBAO_ADDR': [_('This field may not be blank.')]
            })
        return config

    def post(self, request):
        config = self.get_config(request)
        client = get_ssh_ca_client(config)
        ok, error = client.is_active(ttl=config.SSH_CA_OPENBAO_TTL)
        if not ok:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'msg': error},
            )
        return Response({
            'msg': _('Test success'),
            'public_key': client.get_public_key(),
        })


class SSHCAOpenBaoPublicKeyAPI(APIView):
    rbac_perms = {'GET': 'settings.change_vault'}

    def get(self, request):
        try:
            public_key = get_ssh_ca_client().get_public_key()
        except Exception as e:
            return Response(
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                data={'msg': str(e)},
            )
        return Response({'public_key': public_key})
