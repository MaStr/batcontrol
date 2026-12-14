""" Hosting the evcc optimizer API

uvicorn runs in a daemon thread, like the web API. The entry point
(__main__.py) watches the thread and ends the process when it dies.
"""
import asyncio
import logging
import threading
import time
from typing import Optional

import uvicorn

from .app import SolverFn, create_app
from .config import EvoptConfig

logger = logging.getLogger(__name__)

# Time granted to the event loop to shut down before the process moves on.
SHUTDOWN_TIMEOUT = 5.0
# Open connections are cut after this long, so shutdown fits into
# SHUTDOWN_TIMEOUT.
GRACEFUL_SHUTDOWN_TIMEOUT = 2
# How long start() waits for the socket to be bound before giving up.
STARTUP_TIMEOUT = 10.0


class EvoptServer:
    """ uvicorn in a daemon thread, serving the evcc optimizer API.

    The constructor only prepares; nothing listens until start() is called.
    """

    def __init__(self, solver: SolverFn, config: EvoptConfig):
        self._config = config
        self._thread: Optional[threading.Thread] = None
        self._server = None
        self._app = create_app(solver)

    @property
    def app(self):
        """ The ASGI application, exposed for tests. """
        return self._app

    def start(self) -> bool:
        """ Start serving in a background thread.

        Waits until uvicorn has bound the socket. Returns False (after
        logging why) when it did not, e.g. on an occupied port.
        """
        if self._thread is not None:
            if self._thread.is_alive():
                logger.warning('evcc optimizer API already started')
                return True
            # the previous server thread died: clean up and start again
            self.shutdown()

        uvicorn_config = uvicorn.Config(
            self._app,
            host=self._config.host,
            port=self._config.port,
            log_config=None,
            access_log=False,
            lifespan='on',
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
        )
        self._server = uvicorn.Server(uvicorn_config)
        self._server.install_signal_handlers = lambda: None

        self._thread = threading.Thread(
            target=self._serve,
            name='batcontrol-evopt',
            daemon=True,
        )
        self._thread.start()
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while not self._server.started and self._thread.is_alive() \
                and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            logger.error(
                'evcc optimizer API could not be started on %s (see the'
                ' uvicorn error above)', self._config.describe())
            self.shutdown()
            return False
        logger.info('evcc optimizer API listening on %s',
                    self._config.describe())
        return True

    def is_alive(self) -> bool:
        """ True while the server thread runs. """
        return self._thread is not None and self._thread.is_alive()

    def _serve(self) -> None:
        try:
            asyncio.run(self._server.serve())
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            # uvicorn calls sys.exit(1) on a bind failure, which is a
            # SystemExit, not an Exception. Catch it so the thread ends
            # quietly and start()/is_alive() report the failure.
            logger.error('evcc optimizer API stopped: %r', exc,
                         exc_info=not isinstance(exc, SystemExit))

    def shutdown(self) -> None:
        """ Ask the server to stop and wait briefly for the thread. """
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=SHUTDOWN_TIMEOUT)
            if self._thread.is_alive():
                logger.warning(
                    'evcc optimizer API thread did not stop within %.0f s',
                    SHUTDOWN_TIMEOUT)
        self._thread = None
        self._server = None
