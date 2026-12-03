# -*- coding: utf-8 -*-
#

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.utils import validate_file_name
from django_cas_ng import backends as cas

from common.utils import get_logger
from ..base import RedirectAuthBackend

__all__ = ['CASBackend']
logger = get_logger(__name__)


class CASBackend(RedirectAuthBackend, cas.CASBackend):
    backend = settings.AUTH_BACKEND_CAS

    @staticmethod
    def is_enabled():
        return settings.AUTH_CAS

    @staticmethod
    def _valid_avatar(field, value):
        if not isinstance(value, str) or len(value) > field.max_length:
            return False
        if not value.startswith(f'{field.upload_to}/') or '\x00' in value:
            return False
        try:
            validate_file_name(value, allow_relative_path=True)
        except SuspiciousFileOperation:
            return False
        return True

    @classmethod
    def _apply_user_attributes(cls, user, mapped):
        updated_fields = []
        for field in user._meta.concrete_fields:
            if field.primary_key or field.name not in mapped:
                continue
            value = mapped[field.name]
            if field.name == 'avatar' and not cls._valid_avatar(field, value):
                logger.warning('Ignoring invalid avatar in CAS attribute mapping')
                continue
            if value is None and not field.null:
                value = ''
            if field.get_internal_type() == 'BooleanField':
                value = value == 'True'
            setattr(user, field.attname, value)
            updated_fields.append(field.name)
        if updated_fields:
            user.save(update_fields=updated_fields)

    def authenticate(self, request, ticket, service):
        if settings.CAS_APPLY_ATTRIBUTES_TO_USER:
            user = self._authenticate_with_mapped_attributes(request, ticket, service)
        else:
            # Use the project's get_or_create hook for the existing-user-only policy.
            settings.CAS_CREATE_USER = True
            user = super().authenticate(request, ticket, service)
        if user is None:
            self.send_backend_auth_failed_signal(request=request)
        return user

    def _authenticate_with_mapped_attributes(self, request, ticket, service):
        client = cas.get_cas_client(service_url=service, request=request)
        username, attributes, pgtiou = client.verify_ticket(ticket)
        attributes = attributes or {}
        if settings.CAS_USERNAME_ATTRIBUTE != 'cas:user' and settings.CAS_VERSION != 'CAS_2_SAML_1_0':
            username = attributes.get(settings.CAS_USERNAME_ATTRIBUTE)
        if not username:
            return None
        username = self.clean_username(username)
        if attributes and self.bad_attributes_reject(request, username, attributes):
            return None

        # Sessions and protocol hooks need all claims. Only explicitly mapped fields belong on the user.
        mapping = settings.CAS_RENAME_ATTRIBUTES
        mapped = {target: attributes[source] for source, target in mapping.items() if source in attributes}
        claims = {key: value for key, value in attributes.items() if key not in mapping}
        claims.update(mapped)
        if request and claims:
            request.session['attributes'] = claims

        model = get_user_model()
        lookup = {model.USERNAME_FIELD: username}
        if settings.CAS_CREATE_USER_WITH_ID:
            lookup['id'] = self.get_user_id(claims)
        user, created = model._default_manager.get_or_create(**lookup)
        if created:
            user = self.configure_user(user)
        if not self.user_can_authenticate(user):
            return None
        if pgtiou and settings.CAS_PROXY_CALLBACK and request:
            request.session['pgtiou'] = pgtiou

        affiliations = claims.get('affiliation', [])
        if settings.CAS_MAP_AFFILIATIONS:
            for affiliation in filter(None, affiliations):
                group, _ = Group.objects.get_or_create(name=affiliation)
                user.groups.add(group)
        if claims:
            for handler in settings.CAS_AFFILIATIONS_HANDLERS:
                if callable(handler):
                    handler(user, affiliations)
        if mapped:
            self._apply_user_attributes(user, mapped)

        cas.cas_user_authenticated.send(
            sender=self, user=user, created=created, username=username, attributes=claims,
            pgtiou=pgtiou, ticket=ticket, service=service, request=request,
        )
        return user
