"""Quantitative engine (ADR 0007): backtests, metrics and validation as pure functions.

Nothing here touches the database, the network or a model: a result depends only on the
spec, the bars and the stated assumptions, so the same inputs always give the same
result. Loading snapshots and storing results is done by ``app.research``.
"""
