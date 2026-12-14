""" Command-line entry point of the evcc optimizer API

    python -m batcontrol.evopt [--config PATH]

Serves evcc's optimizer interface (OPTIMIZER_URI) on its own: no inverter,
no providers, no MQTT and no batcontrol control loop. All settings come from
its own file (default config/evcc_optimizer.yaml); the batcontrol
configuration is never read.
"""
import argparse
import datetime
import logging
import signal
import sys
import threading
from typing import Callable, List, Optional

from ..setup import setup_logging
from .app import SolverFn
from .config import DEFAULT_CONFIG_FILE, EvoptConfig, load_evopt_config
from .context import LogicContext
from .models import OptimizationInput, OptimizationResult
from .server import EvoptServer
from .solver import solve

logger = logging.getLogger(__name__)

# How often the process checks that its server thread runs (s)
ALIVE_CHECK_SECONDS = 5.0

_LOGLEVELS = {
    'debug': logging.DEBUG,
    'info': logging.INFO,
    'warning': logging.WARNING,
    'error': logging.ERROR,
}


def parse_arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """ Parse the command line. """
    parser = argparse.ArgumentParser(
        prog='python -m batcontrol.evopt',
        description='Serve the evcc optimizer API (OPTIMIZER_URI) with the'
                    ' batcontrol logic. Does not run the battery control.')
    parser.add_argument(
        '--config', '-c', default=DEFAULT_CONFIG_FILE,
        help=f'Path to the optimizer configuration file'
             f' (default: {DEFAULT_CONFIG_FILE})')
    return parser.parse_args(argv)


def bind_solver(context: LogicContext,
                clock: Callable[[datetime.tzinfo], datetime.datetime] = (
                    datetime.datetime.now)) -> SolverFn:
    """ Solver callable for create_app, bound to the context.

    `now` is taken per request in the time zone of the context.
    """
    def solver(request: OptimizationInput) -> OptimizationResult:
        return solve(request, context, clock(context.timezone))
    return solver


def log_usage(config: EvoptConfig) -> None:
    """ Tell the user how to point evcc at this server. """
    port = config.port
    logger.info(
        'Point evcc at this server with the environment variable'
        ' OPTIMIZER_URI=http://<this-host>:%s (process environment of'
        ' evcc, not evcc.yaml). Health check: http://<this-host>:%s'
        '/optimize/health', port, port)


def serve(config: EvoptConfig,
          stop_event: Optional[threading.Event] = None) -> int:
    """ Serve the optimizer API until stopped. Returns the exit code.

    Args:
        config: the validated optimizer configuration.
        stop_event: set it to stop the server. Without one, SIGINT and
            SIGTERM are handled (main thread only).
    """
    server = EvoptServer(bind_solver(config.logic_context()), config)
    if not server.start():
        return 1
    log_usage(config)

    stop = threading.Event() if stop_event is None else stop_event
    if stop_event is None:
        def _stop(_signum, _frame):
            stop.set()
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
    exit_code = 0
    try:
        while not stop.wait(ALIVE_CHECK_SECONDS):
            if not server.is_alive():
                # a dead server must end the process, so systemd or
                # Docker restart it instead of keeping a useless one
                logger.error('The evcc optimizer API stopped unexpectedly')
                exit_code = 1
                break
    finally:
        logger.info('Shutting down the evcc optimizer API')
        server.shutdown()
    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    """ Load the configuration and serve. Returns the exit code. """
    args = parse_arguments(argv)
    setup_logging(level=logging.INFO)
    logger.info('Looking for the evcc optimizer config file at %s',
                args.config)
    try:
        config = load_evopt_config(args.config)
    except ValueError as exc:
        logger.error('Cannot start the evcc optimizer API: %s', exc)
        return 1
    setup_logging(level=_LOGLEVELS[config.loglevel])
    logger.info('evcc optimizer: time zone %s', config.timezone)
    return serve(config)


if __name__ == '__main__':
    sys.exit(main())
