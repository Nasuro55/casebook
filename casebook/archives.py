"""Read RAR and 7-Zip through a bounded stream, without extracting to disk."""

import os
import shutil
import subprocess
import tarfile
import threading
from contextlib import contextmanager
from pathlib import Path


def archive_reader():
    if os.name != 'nt':
        return shutil.which('bsdtar')
    path = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'tar.exe'
    return str(path) if path.is_file() else None


@contextmanager
def open_tar_stream(path, format_name):
    if format_name == 'tar':
        with tarfile.open(path, 'r|*') as archive:
            yield archive
        return
    reader = archive_reader()
    if reader is None:
        raise tarfile.ReadError('archive adapter unavailable')
    # The absolute object path is passed as a single archive operand. Member names
    # are evaluated by the intake scanner and are never used as extraction paths.
    command = [reader, '-c', '--format=pax', '-f', '-', '@' + str(path)]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
        timer = threading.Timer(1800, process.kill)
        timer.daemon = True
        timer.start()
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|*') as archive:
                yield archive
            # Consume final TAR padding so the producer can exit on a small pipe.
            if len(process.stdout.read(1024**2 + 1)) > 1024**2 or process.wait(timeout=10):
                raise tarfile.ReadError('archive adapter did not finish cleanly')
        except subprocess.TimeoutExpired as exc:
            raise tarfile.ReadError('archive adapter timed out') from exc
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
