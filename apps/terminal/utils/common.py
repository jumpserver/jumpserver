# -*- coding: utf-8 -*-
#

from typing import TYPE_CHECKING
from uuid import UUID

from common.utils import get_logger
from tickets.models import TicketSession

if TYPE_CHECKING:
    from users.models import User

logger = get_logger(__name__)


def is_session_approver(session_id: UUID | str, user_id: User | UUID | str | None) -> bool:
    ticket = TicketSession.get_ticket_by_session_id(session_id)
    if not ticket:
        return False
    ok = ticket.has_all_assignee(user_id)
    return ok
