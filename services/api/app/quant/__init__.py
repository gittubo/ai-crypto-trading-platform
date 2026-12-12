"""Quantitative engine (ADR 0007): backtests, metrics and validation as pure functions.

Nothing here touches the database, the network or a model: a result depends only on the
spec, the bars and the stated assumptions, so the same inputs always give the same
result. Loading snapshots and storing results is done by ``app.research``.
"""

from typing import Final

# Bumped whenever a change alters any result the engine, metrics or validation produce
# from the same inputs. Stored with every run, so results from different engines are
# never compared as if they were alike.
ENGINE_VERSION: Final = "3"  # 2: no "best of N" caveat when nothing was chosen; 3: capacity
