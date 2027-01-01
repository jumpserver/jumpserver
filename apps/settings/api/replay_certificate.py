from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from common.utils import get_logger
from rbac.permissions import RBACPermission
from settings.certificates import certificate_summary
from terminal.utils.replay_pki import (
    PKI_ERRORS, certificate_settings, signing_request, update_certificate, validate_bundle,
)

logger = get_logger(__name__)


class ReplayCertificateActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=['issue', 'csr', 'preview', 'import'])
    fingerprint = serializers.RegexField(r'^[a-f0-9]{64}$', required=False)
    organization = serializers.CharField(max_length=64, required=False)
    bundle = serializers.CharField(max_length=16384, required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        action = attrs['action']
        required = {'bundle'} if action in ('preview', 'import') else {'organization'}
        if action in ('issue', 'import'):
            required.add('fingerprint')
        if set(attrs) != required | {'action'}:
            raise ValidationError(_('Invalid certificate operation.'))
        return attrs


class ReplayCertificateAPI(APIView):
    """Manage the cluster-wide recording identity. Only public certificates leave Core."""

    permission_classes = (RBACPermission,)
    rbac_perms = {'GET': 'settings.change_terminal', 'POST': 'settings.change_terminal'}

    @extend_schema(responses={200: dict})
    def get(self, request: Request) -> Response:
        try:
            return Response(certificate_settings())
        except PKI_ERRORS:
            logger.exception('Cannot load recording certificate settings')
            return Response({'error': _('Recording certificates are unavailable.')}, status=503)

    @extend_schema(request=ReplayCertificateActionSerializer, responses={200: dict})
    def post(self, request: Request) -> Response:
        serializer = ReplayCertificateActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        action = data['action']
        try:
            if action == 'csr':
                return Response({'csr': signing_request(data['organization'])})
            if action == 'preview':
                validate_bundle(data['bundle'])
                return Response(certificate_summary(data['bundle'], filename=None))
            update_certificate(fingerprint=data['fingerprint'], organization=data.get('organization', ''),
                               bundle=data.get('bundle', ''))
        except PKI_ERRORS as exc:
            if action == 'preview':
                detail = _('Invalid chain or certificate does not match the Terminal key.')
                raise ValidationError({'content': detail}) from exc
            raise ValidationError(_('Check the certificate, signing key and current certificate fingerprint.')) from exc
        logger.info('Recording certificate %s by %s, previous fingerprint %s', action, request.user.pk,
                    data['fingerprint'])
        return self.get(request)
