import pytest

@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


# Bluetooth nie jest tu używany, a jego wersja testowa bywa niezgodna z HA.
@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters():
    yield
