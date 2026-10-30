"""Integration app has no models of its own.

All domain models live in ``works.models``. Delivery is re-exported here for
convenience: ``from integration.models import Delivery`` resolves to the same
registered model.
"""
from works.models import Delivery  # noqa: F401
