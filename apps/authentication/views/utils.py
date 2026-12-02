# -*- coding: utf-8 -*-
#
from urllib.parse import urlencode, parse_qsl

from django.http import HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import reverse


def redirect_to_guard_view(comment: str = '', query_string: str | None = None) -> HttpResponseRedirect:
    params = {'_': comment}
    base_url = reverse('authentication:login-guard')

    if query_string:
        params.update(dict(parse_qsl(query_string)))

    query_string = urlencode(params)

    continue_url = f"{base_url}?{query_string}"
    return redirect(continue_url)
