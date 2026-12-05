"""log_everything: false quiets the chatty loggers, children included."""
import logging

import pytest

from batcontrol.__main__ import NOISY_LOGGERS, quiet_noisy_loggers


@pytest.fixture(autouse=True)
def restore_levels():
    names = list(NOISY_LOGGERS) + ['mcp.server.lowlevel.server']
    saved = {name: logging.getLogger(name).level for name in names}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def test_web_layer_loggers_are_quieted():
    quiet_noisy_loggers()
    assert logging.getLogger('sse_starlette.sse').level == logging.WARNING
    assert logging.getLogger('mcp').level == logging.WARNING
    # mcp.* inherits: the per-request INFO line of the MCP SDK is dropped
    child = logging.getLogger('mcp.server.lowlevel.server')
    assert not child.isEnabledFor(logging.INFO)
    assert child.isEnabledFor(logging.WARNING)


def test_existing_entries_are_kept():
    quiet_noisy_loggers()
    assert logging.getLogger('urllib3.connectionpool').level == logging.WARNING
    assert logging.getLogger('batcontrol.inverter.fronius.auth').level == logging.INFO
