"""The risk gateway (ADR 0009): the owner's limits and the deterministic checks every trade
intent must pass. Nothing in the model layer may import this package, and it never imports
a model client (pyproject import contracts; tests/test_architecture.py).
"""
