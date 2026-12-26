"""Deployment component composition preserves real app state across releases."""

from tests.e2e import test_release_lifecycle as contracts


class ReleaseComponents(contracts.ReleaseLifecycle):
    pass
