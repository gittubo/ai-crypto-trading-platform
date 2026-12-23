"""The id that needs no database to be known, for code that must stay free of I/O.
Everything else about the paper accounts is in ``app.core.accounts``."""

from typing import Final

LEGACY: Final = "legacy"
