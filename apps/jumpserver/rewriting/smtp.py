import ssl

from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend as BaseEmailBackend
from django.utils.functional import cached_property


class EmailBackend(BaseEmailBackend):
    def __init__(self, *args, verify_mode=None, ca_content=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Test connections supply their own policy without changing live mail.
        self.verify_mode = settings.EMAIL_CERT_VERIFY_MODE if verify_mode is None else verify_mode
        self.ca_content = settings.EMAIL_CACERT_CONTENT if ca_content is None else ca_content

    @cached_property
    def ssl_context(self):
        context = super().ssl_context
        verify_mode = self.verify_mode

        if verify_mode == 'custom_ca':
            context.load_verify_locations(cadata=self.ca_content)
        elif verify_mode == 'none':
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

        return context
