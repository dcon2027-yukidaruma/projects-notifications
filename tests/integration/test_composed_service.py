"""The same external contracts through direct real-component composition."""

from tests.e2e import test_service_entry as contracts


class ComposedService(contracts.ServiceEntry):
    driver = "integration"
