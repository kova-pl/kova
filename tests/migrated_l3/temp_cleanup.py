import os
import time


def cleanup_temp_directory(directory):
    """Clean up a TemporaryDirectory, retrying Windows sharing violations and delayed directory removal."""
    if os.name != 'nt':
        directory.cleanup()
        return
    delays = (0.05, 0.1, 0.2, 0.4, 0.5, 0.5, 0.5, 0.5)
    for attempt in range(len(delays) + 1):
        try:
            directory.cleanup()
            return
        except OSError as error:
            if getattr(error, 'winerror', None) not in (32, 145) or attempt == len(delays):
                raise
            time.sleep(delays[attempt])
