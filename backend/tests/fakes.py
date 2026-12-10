"""In-memory stand-in for :class:`skywatch.store.repository.Repository`.

Kept as an alias so existing tests keep importing ``FakeRepo`` from here; the
implementation lives in :mod:`skywatch.store.memory` so ``skywatch bench`` can
use it too.
"""

from skywatch.store.memory import MemoryRepository as FakeRepo

__all__ = ["FakeRepo"]
