"""Bounded retry for atomic file replacement on Windows."""

import os
import time


_RETRY_DELAYS = (0.05, 0.10, 0.20, 0.40, 0.80, 0.80)


def is_windows_file_conflict(exc):
    # Windows can return either ACCESS_DENIED or a sharing/lock violation
    # when a reader or antivirus holds the destination without delete sharing.
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in {5, 32, 33}


def replace_with_retry(source, destination):
    for delay in (*_RETRY_DELAYS, None):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if delay is None or not is_windows_file_conflict(exc):
                raise
            time.sleep(delay)
