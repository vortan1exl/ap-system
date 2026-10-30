"""Reports app has no models of its own.

All domain models live in ``works.models`` (single migration graph). Decision
is re-exported here for convenience: ``from reports.models import Decision``
works and resolves to the same registered model.
"""
from works.models import Decision  # noqa: F401
