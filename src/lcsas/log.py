"""LCSAS logging configuration."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager


def stdout_closed() -> bool:
    """True when nothing reads stdout any more (#968): a pipe whose reader
    exited, as ``lcsas ... | head`` leaves it."""
    import select

    try:
        poller = select.poll()
        poller.register(sys.stdout.fileno(), select.POLLOUT)
        events = poller.poll(0)
    except (AttributeError, OSError, ValueError):
        return False
    return any(ev & select.POLLERR for _fd, ev in events)


def silence_stdout() -> None:
    """Send the rest of stdout to the null device (#968).

    Called once, when the reader of stdout has gone away: the command
    goes on (a stage or burn must not stop half way because ``head``
    exited) and nothing more is said about the closed pipe, neither per
    log line nor at exit.
    """
    _silence("stdout")


def _silence(name: str) -> None:
    """Send the rest of ``sys.stdout`` or ``sys.stderr`` (*name*) to the
    null device, and leave the other one alone."""
    try:
        fd = getattr(sys, name).fileno()
    except (AttributeError, OSError, ValueError):
        setattr(sys, name, open(os.devnull, "w"))  # noqa: SIM115 - lives to exit
        return
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, fd)
    finally:
        os.close(null)


class _StreamHandler(logging.Handler):
    """Warnings and errors to stderr, every other line to stdout (#1221).

    ``sys.stdout`` and ``sys.stderr`` are looked up for every line, not
    kept from the start, so whoever replaces them (pytest's ``capsys``)
    gets the lines.
    """

    def __init__(self, *, all_to_stderr: bool = False) -> None:
        super().__init__()
        self._all_to_stderr = all_to_stderr

    def emit(self, record: logging.LogRecord) -> None:
        to_stderr = self._all_to_stderr or record.levelno >= logging.WARNING
        name = "stderr" if to_stderr else "stdout"
        try:
            line = self.format(record) + "\n"
            if to_stderr:
                self._flush_stdout()
            stream = getattr(sys, name)
            if stream is None:
                return  # the shell closed it (``>&-``)
            stream.write(line)
            stream.flush()
        except BrokenPipeError:
            # Nobody reads this stream any more: silenced once, not
            # reported per line (#968).  The other one goes on.
            _silence(name)
        except Exception:
            self.handleError(record)

    @staticmethod
    def _flush_stdout() -> None:
        """Write out what ``print`` left in the buffer, so that
        ``2>&1 | tee`` shows the lines in the order they were made."""
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            _silence("stdout")
        except (AttributeError, OSError, ValueError):
            pass  # stdout's own trouble must not cost a warning


@contextmanager
def log_to_stderr() -> Iterator[None]:
    """Send every line of the ``lcsas`` log to stderr while the block runs.

    Warnings and errors go there anyway.  A command whose stdout is data
    that a script or a file captures (a rebuilt password, a JSON document)
    must keep the other lines off stdout too, so it runs inside this block.
    Level and format are kept from the current handler.
    """
    lg = logging.getLogger("lcsas")
    saved = lg.handlers[:]
    handler = _StreamHandler(all_to_stderr=True)
    if saved:
        handler.setLevel(saved[0].level)
        handler.setFormatter(saved[0].formatter)
    lg.handlers = [handler]
    try:
        yield
    finally:
        lg.handlers = saved


def setup_logging(verbose: bool = False) -> logging.Logger:
    """Configure and return the root ``lcsas`` logger.

    Parameters
    ----------
    verbose:
        If *True* the log level is set to ``DEBUG``; otherwise ``INFO``.

    Warnings and errors go to **stderr**, the rest to **stdout**.  There
    are no timestamps: LCSAS is a CLI tool, not a daemon.
    """
    logger = logging.getLogger("lcsas")
    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)

    # Avoid adding duplicate handlers if called more than once
    if not logger.handlers:
        handler = _StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    # The level is set again in case verbose changed between calls
    for h in logger.handlers:
        h.setLevel(level)

    return logger


def get_logger() -> logging.Logger:
    """Return the ``lcsas`` logger (creates it unconfigured if needed)."""
    return logging.getLogger("lcsas")
