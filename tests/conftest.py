import pytest

from hqctl import cli


@pytest.fixture
def m():
    """The engine module. Tests stub its globals with monkeypatch, so each one starts from
    the real module."""
    return cli
