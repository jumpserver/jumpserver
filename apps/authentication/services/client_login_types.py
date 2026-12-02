from typing import TypedDict


class ClientLoginPolicy(TypedDict):
    reauth_on_exit: bool
    idle_lock_time: int
    max_session_time: int
