"""Argus host-native worker supervisor (docs/specs/native-worker.spec.md 3.1)."""

from importlib.metadata import version

# The release wheel is stamped with the release version (scripts/build_worker_wheelhouse.py).
__version__ = version("argus-worker")
