import pytest

from helpers import stub_extractor


@pytest.fixture
def extractor():
    return stub_extractor
