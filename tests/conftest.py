import pytest


def pytest_collection_modifyitems(config, items):
    """Live-source tests are opt-in: they hit government endpoints.

    pytest's built-in -m flag is available as config.getoption("-m"); we only
    run network tests when the caller explicitly selects the network mark.
    """
    expr = config.getoption("-m") or ""
    if "network" in expr:
        return
    skip = pytest.mark.skip(reason="live-source test; run with pytest -m network")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)
