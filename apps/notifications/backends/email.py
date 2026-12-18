from collections.abc import Iterable

from common.tasks import deliver_mail
from users.models import User
from .base import BackendBase


class Email(BackendBase):
    account_field = 'email'
    is_enable_field_in_settings = 'EMAIL_HOST'

    def send_msg(self, users: Iterable[User], message: str, subject: str) -> None:
        accounts, __, __ = self.get_accounts(users)
        if not accounts:
            return
        deliver_mail(subject, message, accounts, html_message=message, raise_on_failure=True)


backend = Email
