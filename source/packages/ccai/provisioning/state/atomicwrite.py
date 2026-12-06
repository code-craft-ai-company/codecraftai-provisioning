"""
    .. module:: atomicwrite
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Atomic write-then-rename helper for state files.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import tempfile

from pathlib import Path


def write_tmp_then_rename(*, path: Path, content: str) -> None:
    """
        Write content to a private temporary file next to ``path``, flush it
        to disk, then atomically replace ``path``.

        Guarantees a reader never sees a partial file even on crash
        mid-write.  The temporary file is created by ``tempfile.mkstemp``
        (mode 0600, a unique name, so two concurrent writers never share a
        temporary file) and is fsynced before the rename, so the persisted
        state, which can name resources and carry redacted secrets, is
        readable only by its owner (MYT-667).

        :param path: The final destination Path.
        :param content: The full content to write.
    """
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                    prefix=".{}.".format(path.name),
                                    suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
        replaced = True
    finally:
        if not replaced and os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return
