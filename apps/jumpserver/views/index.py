from django.http import HttpRequest, HttpResponseRedirect
from django.views.generic import View
from django.shortcuts import redirect
from common.permissions import IsValidUser
from common.views.mixins import PermissionsMixin

__all__ = ['IndexView']


class IndexView(PermissionsMixin, View):
    permission_classes = [IsValidUser]

    def get(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseRedirect:
        if getattr(request.user, 'is_first_login', False):
            return redirect('/ui/#/profile/improvement')
        return redirect('/luna/')
