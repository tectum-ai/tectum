import pytest

from tectum_arbiter.testing import FakeHost


@pytest.fixture
def fake():
    return FakeHost()
