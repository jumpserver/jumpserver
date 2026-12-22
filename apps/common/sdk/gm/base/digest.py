from collections.abc import Mapping

from .const import HASH_ALG_ID
from .session import Session


class Digest:

    def __init__(
        self, session: Session, alg_name: str = "sm3", algorithms: Mapping[str, int] = HASH_ALG_ID,
    ) -> None:
        if alg_name not in algorithms:
            raise ValueError(f"Unsupported hash algorithm: {alg_name}")

        self._alg_id = algorithms[alg_name]
        self._session = session
        self.__init_hash()

    def __init_hash(self) -> None:
        self._session.hash_init(self._alg_id)

    def update(self, data):
        self._session.hash_update(data)

    def final(self):
        return self._session.hash_final()

    def reset(self):
        self.__init_hash()

    def destroy(self):
        self._session.close()
