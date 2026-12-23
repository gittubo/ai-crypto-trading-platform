"""The paper accounts (plan revision 1.43; migration 0039).

``legacy`` is the account that existed before accounts were told apart. It keeps its own
accounting and takes no new strategy version. ``protective_halt`` is the account every new
version is bound to; it cannot trade until the owner enables it, which nothing here does.
A version, and every record made for it, stays in one account for good.
"""

from __future__ import annotations

from typing import Final

LEGACY: Final = "legacy"
PROTECTIVE_HALT: Final = "protective_halt"

LEGACY_PROFILE: Final = "legacy_paper"
CONSERVATIVE_PROFILE: Final = "conservative"
