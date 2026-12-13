"""Write or replace a file in one step, so a failure or a crash never leaves it half written."""
import errno
import os
import shutil
import tempfile


def temp_prefix(path):
    """The name prefix of the temporary files atomic_write makes for path."""
    return "." + os.path.basename(path) + ".tmp-"


# errno values by which a platform or file system says it cannot sync a directory at all
UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}


def fsync_dir(d):
    """Make a rename in directory d durable. Raises OSError if d cannot be opened or synced, unless the
    error says the platform or file system does not support syncing a directory (UNSUPPORTED)."""
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError as e:
        if e.errno in UNSUPPORTED:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def fsync_dir_if_possible(d):
    """fsync_dir, with any failure ignored: the behaviour every write had before strict syncing, kept
    for the callers that do not depend on it. A write that must be durable uses fsync_dir."""
    try:
        fsync_dir(d)
    except OSError:
        pass


def atomic_write(path, writer, strict=False):
    """writer(tmp) writes the new content to tmp; it is flushed to disk and renamed over path.

    A crash at any point leaves either the old file or the new one, never a mix. A temporary file
    left behind by a crash starts with temp_prefix(path). Every failure to write, flush or rename
    is raised. With strict, so is a failure to sync the directory after the rename (fsync_dir; the
    new file is then in place but may not survive a crash); by default that is ignored
    (fsync_dir_if_possible), as it was for every caller before.
    """
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=temp_prefix(path))
    os.close(fd)
    try:
        writer(tmp)
        if os.path.exists(path):
            shutil.copymode(path, tmp)  # a new file stays private (mode 600)
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    if strict:
        fsync_dir(d)
    else:
        fsync_dir_if_possible(d)
