"""Versioned contracts shared between domains (ADR 0008).

Pure data definitions: nothing here touches the database, the network or a model. The
decision engine produces these, and the risk gateway and execution consume them, so
neither side needs to import the other.
"""
