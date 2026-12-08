"""Command-line entry point for batcontrol."""

import argparse
import datetime
import logging
from pathlib import Path
import shutil
import signal
import sys
import threading
import time

from .banner import log_startup_banner
from .config import ConfigValidationError
from .core import Batcontrol
from .inverter import InverterOutageError
from .mqtt_api import MqttConnectionError
from .setup import setup_logging, load_config


CONFIGFILE = "config/batcontrol_config.yaml"
EVALUATIONS_EVERY_MINUTES = 3  # Every x minutes on the clock
LOGFILE_ENABLED_DEFAULT = True
LOGFILE = "logs/batcontrol.log"



# Loggers that are too chatty for a normal log, with the level they are
# raised to unless log_everything is set. A parent logger covers its
# children (``mcp`` covers ``mcp.server.lowlevel.server`` and the rest).
NOISY_LOGGERS = {
    'websockets.protocol': logging.WARNING,
    'websockets.client': logging.WARNING,
    'asyncio': logging.WARNING,
    'urllib3.connectionpool': logging.WARNING,
    'batcontrol.inverter.fronius.auth': logging.INFO,
    'batcontrol.forecastconsumption.forecast_homeassistant.details': logging.INFO,
    'batcontrol.forecastconsumption.forecast_homeassistant.communication':
        logging.INFO,
    # Web layer: the MCP SDK logs every request ("Processing request of
    # type ...") and sse_starlette every event of a streaming response.
    'mcp': logging.WARNING,
    'sse_starlette.sse': logging.WARNING,
}


def quiet_noisy_loggers() -> None:
    """ Raise the level of the NOISY_LOGGERS (unless log_everything). """
    for name, level in NOISY_LOGGERS.items():
        logging.getLogger(name).setLevel(level)

def clear_persisted_cache(data_directory):
    """Remove only provider cache files before any provider loads them."""
    try:
        shutil.rmtree(Path(data_directory) / 'cache')
    except FileNotFoundError:
        pass


def parse_arguments():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        prog='batcontrol',
        description='Battery control system for dynamic tariff optimization'
    )
    parser.add_argument(
        '--one-shot',
        action='store_true',
        help='Run once and exit (load config, fetch data, run main loop once, then exit)'
    )
    parser.add_argument(
        '--config', '-c',
        default=CONFIGFILE,
        help=f'Path to configuration file (default: {CONFIGFILE})'
    )
    parser.add_argument(
        '--data-dir', type=Path, default=Path('data'),
        help='Shared application data directory (default: ./data)',
    )
    parser.add_argument(
        '--clear-cache', action='store_true',
        help='Delete persisted provider caches before starting normally',
    )
    return parser.parse_args()


def main() -> int:
    # Parse command line arguments
    args = parse_arguments()

    # Configure a basic logger to be able to log even before the configuration is loaded
    setup_logging(level=logging.INFO)
    logger = logging.getLogger(__name__)
    logger.info('Looking for config file at %s', args.config)

    # Load the configuration
    config = load_config(args.config)

    # Load the config for the logger with the loaded configuration
    loglevel = config.get('loglevel', 'info')
    logfile_enabled = config.get('logfile_enabled', LOGFILE_ENABLED_DEFAULT)
    log_everything = config.get('log_everything', False)
    max_logfile_size = config.get('max_logfile_size', 200)  # Default 200KB
    logfile_path = config.get('logfile_path', LOGFILE)
    logfile = logfile_path if logfile_enabled else None

    if not logfile_enabled:
        logger.info("Logfile disabled in config. Proceeding without logfile")

    # Establish the loglevel mapping
    loglevel_mapping = {
        'debug': logging.DEBUG,
        'warning': logging.WARNING,
        'error': logging.ERROR,
        'info': logging.INFO
    }

    # Setup the logger based on the config
    setup_logging(
        level=loglevel_mapping.get(loglevel, logging.INFO),
        logfile=logfile,
        max_logfile_size_kb=max_logfile_size)
    logger = logging.getLogger(__name__)

    # Startup eyecatcher, emitted exactly once. Logged after the final logging
    # setup so that it also reaches the logfile.
    log_startup_banner()

    if not log_everything:
        quiet_noisy_loggers()

    if args.clear_cache:
        try:
            clear_persisted_cache(args.data_dir)
        except OSError:
            logger.error('Could not clear provider cache; startup aborted')
            return 1
        logger.info('Cleared persisted provider caches')

    # Installed before the startup: Batcontrol changes inverter settings in
    # its constructor and restores them if it is interrupted there, e.g. when
    # the service is stopped while batcontrol waits for the broker.
    def _on_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        bc = Batcontrol(config, data_directory=args.data_dir)
    except KeyboardInterrupt:
        logger.info('Stopped during startup')
        return 0
    except MqttConnectionError as e:
        # Clean exit: a supervisor (Docker, HA add-on, systemd) restarts
        # batcontrol; running without the configured broker is not supported.
        logger.critical('%s. Terminating batcontrol.', e)
        return 1
    except ConfigValidationError:
        # Already logged (critical, naming the keys) by the validation,
        # which runs before the inverter is created: nothing to restore.
        logger.critical('Configuration invalid. Terminating batcontrol.')
        return 1

    # SIGHUP (kill -HUP <pid>) requests a refresh of all providers. The
    # handler only logs and sets a flag; the refresh happens at the start of
    # the next control loop interval, the running loop is not interrupted.
    reload_requested = threading.Event()

    def _on_sighup(_signum, _frame):
        logger.info("SIGHUP received: all providers will be refreshed "
                    "in the next interval")
        reload_requested.set()

    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, _on_sighup)

    try:
        while True:
            if reload_requested.is_set():
                reload_requested.clear()
                logger.info("Refreshing all providers (requested by SIGHUP)")
                bc.refresh_all_providers()
            logger.info("Starting batcontrol")
            bc.run()

            # Exit after first run if --one-shot is specified
            if args.one_shot:
                logger.info("One-shot mode: exiting after single run")
                break

            loop_now = datetime.datetime.now().astimezone(bc.timezone)
            # reset base to full minutes on the clock
            next_eval = loop_now - datetime.timedelta(
                minutes=loop_now.minute % EVALUATIONS_EVERY_MINUTES,
                seconds=loop_now.second,
                microseconds=loop_now.microsecond
            )
            # add time increments to trigger next evaluation
            next_eval += datetime.timedelta(minutes=EVALUATIONS_EVERY_MINUTES)
            sleeptime = (next_eval - loop_now).total_seconds()
            logger.info(
                "Next evaluation at %s. Sleeping for %d seconds",
                next_eval.strftime('%H:%M:%S'), int(sleeptime))
            time.sleep(sleeptime)
    except KeyboardInterrupt:
        print("Shutting down")
    except InverterOutageError as e:
        logger.critical(
            "Inverter has been unreachable for too long. "
            "Terminating batcontrol. Error: %s", e
        )
        print(f"FATAL: Inverter outage exceeded tolerance - {e}")
        return 1
    finally:
        bc.shutdown()
        del bc
    return 0


if __name__ == "__main__":
    sys.exit(main())
