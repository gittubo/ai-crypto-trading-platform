"""Order execution: reserved, and deliberately empty until Milestone 7 (ADR 0008 §2).

This package holds no code yet. It exists so that the architecture contracts in
pyproject.toml can name it today. Nothing that calls a model may import it, and it may
never import a model client. Those rules therefore bind from the first line written
here. Do not add order placement here before M7's design and safety review.
"""
