"""AI explanations of stored trade decisions (ADR 0008 §5). Sits above ``app.decisions``:
it reads decisions, and nothing that makes or executes a decision can import it."""
