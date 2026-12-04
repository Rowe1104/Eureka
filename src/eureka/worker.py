"""Entry point for the independent worker process."""

import logging
import signal
from time import sleep
from types import FrameType

logger = logging.getLogger(__name__)


def main() -> None:
    """Wait for shutdown while no job handlers are registered."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    stopped = False

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stop)

    logger.info("worker_started")
    # A bounded wait allows Python to dispatch console signals on Windows.
    while not stopped:
        sleep(0.25)
    logger.info("worker_stopped")


if __name__ == "__main__":
    main()
