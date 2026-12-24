from typing import Protocol

from alpholio.core.models import Batch


class Provider(Protocol):
    provider: str
    label: str

    def sync(self, cursor: str | None) -> Batch:
        """Return one account's complete snapshot and/or incremental events."""
        ...
