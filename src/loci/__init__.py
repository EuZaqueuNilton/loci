"""Loci: local memory shared by your coding agents.

Python API: `from loci import Store`, then store.remember(...), store.search(...), store.show(...).
"""

__version__ = "0.3.1"
__all__ = ["Store", "__version__"]


def __getattr__(name: str):
    # Loaded on first use, so `import loci` stays free.
    if name == "Store":
        from .store import Store
        return Store
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
