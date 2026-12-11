"""Persistent, bounded logs and atomic status snapshots shared by GUI/CLI."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
import threading

_lock = threading.Lock()
_logger = None


def cache_directory():
    base = os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache')
    directory = os.path.join(base, 'qgc-agent')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    return directory


def log_event(level, message):
    global _logger
    try:
        with _lock:
            if _logger is None:
                logger = logging.getLogger('qgc-agent.persistent')
                logger.setLevel(logging.INFO)
                logger.propagate = False
                path = os.path.join(cache_directory(), 'qgc-agent.log')
                handler = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3,
                                              encoding='utf-8')
                os.chmod(path, 0o600)
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                logger.addHandler(handler)
                _logger = logger
            _logger.info('[%s] %s', level, message)
    except OSError:
        # Disk failures cannot block link recovery.
        pass


def write_status(status):
    temporary = None
    try:
        directory = cache_directory()
        fd, temporary = tempfile.mkstemp(prefix='status-', dir=directory)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(status, stream, ensure_ascii=False, allow_nan=False)
        os.replace(temporary, os.path.join(directory, 'status.json'))
    except (OSError, ValueError):
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
