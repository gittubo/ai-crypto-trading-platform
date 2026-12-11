"""Order execution on the paper venue (ADR 0010).

Nothing that calls a model may import this package, and it never imports a model client
or the decision engine (pyproject.toml contracts, tests/test_architecture.py). No live
adapter exists: ``adapter.require_paper`` runs before every order and refuses one.
"""
