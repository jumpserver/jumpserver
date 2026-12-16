from django.forms import BaseForm
from django.http import HttpResponse, JsonResponse
from django.urls import reverse_lazy
from django.views.generic.edit import FormView


class LoginRedirectFormView(FormView):
    """Update the current form in place, or return to login for a native submission."""

    success_url = reverse_lazy('authentication:login')

    @property
    def is_ajax(self) -> bool:
        return self.request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def form_valid(self, form: BaseForm) -> HttpResponse:
        if self.is_ajax:
            return JsonResponse({'success': True})
        return super().form_valid(form)

    def form_invalid(self, form: BaseForm) -> HttpResponse:
        if self.is_ajax:
            return JsonResponse({'errors': form.errors}, status=400)
        return super().form_invalid(form)
