import logging
import sys

from api.core.config import settings

# httpx logs every request it sends at INFO ("HTTP Request: GET ... 200 OK"),
# which the OSM proxy's own "Upstream request ... sent successfully" line
# already covers, with timings. Its warnings and errors still get through.
_QUIET_BELOW_WARNING = ("httpx",)


# @test: Test that outside DEBUG, httpx's per-request INFO line is not logged, while its warnings are
# @test: Test that with DEBUG on, httpx's logging is left alone
def setup_logging() -> None:
    """Set up logging configuration."""
    format_string = "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s"
    logging.basicConfig(
        level=logging.DEBUG if settings.DEBUG else logging.INFO,
        format=format_string,
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    if not settings.DEBUG:
        for name in _QUIET_BELOW_WARNING:
            logging.getLogger(name).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Get a logger instance."""
    return logging.getLogger(name)
