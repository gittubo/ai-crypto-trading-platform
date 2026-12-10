"""Import every module that defines ORM tables, so ``Base.metadata`` is complete.

Used by Alembic's env.py. Domain modules register here; ``app.db`` itself never imports
domain code.
"""

from __future__ import annotations

from app.db.models import Base
from app.market_data import models as _market_data_models  # noqa: F401  (registers tables)

metadata = Base.metadata
