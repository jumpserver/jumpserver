# -*- coding: utf-8 -*-
#

from uuid import UUID


def is_session_approver(session_id: str | UUID, user_id: str | UUID) -> bool:
    from tickets.models import TicketSession

    ticket = TicketSession.get_ticket_by_session_id(session_id)
    if not ticket:
        return False
    return ticket.has_all_assignee(user_id)
