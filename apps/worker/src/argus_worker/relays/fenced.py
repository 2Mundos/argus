"""A fenced, bounded reader for an append-only JSON-lines file the container writes.

The file is untrusted: it lives in a directory the container can write. The reader
refuses a symlink or any non-regular file, reads at most `read_max` bytes per call, keeps
a partial trailing line until its newline arrives, drops a line over `max_line` bytes, and
starts over from the top when the file shrank or was replaced. It decides nothing about
what a line means: validation and de-duplication belong to the caller.
"""

import asyncio
import errno
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

FENCED_READ_MAX = 256 * 1024  # bytes per read
FENCED_LINE_MAX = 8 * 1024  # bytes per line


@dataclass
class FencedRead:
    lines: list[str] = field(default_factory=list)
    """Complete lines read now, in order."""
    oversized: int = 0
    """Lines (or runaway partial lines) dropped for length."""
    restarted: bool = False
    """The file shrank or was replaced, so reading restarted from the top."""


class FencedReader:
    def __init__(
        self,
        file: Path | str,
        read_max: int = FENCED_READ_MAX,
        max_line: int = FENCED_LINE_MAX,
    ) -> None:
        self.file = Path(file)
        self.read_max = read_max
        self.max_line = max_line
        self.refused: str | None = None
        """Why the file was refused (the caller should stop), or None."""
        self._offset = 0
        self._size = 0
        self._identity: tuple[int, int] | None = None
        self._tail = b""
        self._skipping = False  # inside a line already over the limit

    @property
    def unread(self) -> int:
        """Bytes in the file not read yet, as of the last read."""
        return max(0, self._size - self._offset)

    async def read(self) -> FencedRead:
        return await asyncio.to_thread(self.read_sync)

    def read_sync(self) -> FencedRead:
        result = FencedRead()
        if self.refused:
            return result
        if not stat.S_ISDIR(os.lstat(self.file.parent).st_mode):
            raise NotADirectoryError("relay directory is not a plain directory")
        try:
            link = os.lstat(self.file)
        except FileNotFoundError:
            return result
        if not stat.S_ISREG(link.st_mode) or link.st_nlink != 1:
            self.refused = (
                "symlink" if stat.S_ISLNK(link.st_mode) else "not_a_plain_file"
            )
            return result
        try:
            fd = os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return result
        except OSError as err:
            if err.errno != errno.ELOOP:
                raise
            self.refused = "symlink"
            return result
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_ino != link.st_ino
                or st.st_dev != link.st_dev
            ):
                self.refused = (
                    "not_a_plain_file"  # swapped between the check and the open
                )
                return result
            identity = (st.st_dev, st.st_ino)
            if (
                self._identity and identity != self._identity
            ) or st.st_size < self._offset:
                self._offset = 0
                self._tail = b""
                self._skipping = False
                result.restarted = True
            self._identity = identity
            self._size = st.st_size
            if st.st_size == self._offset:
                return result
            chunk = os.pread(
                fd, min(st.st_size - self._offset, self.read_max), self._offset
            )
        finally:
            os.close(fd)
        self._offset += len(chunk)
        data = self._tail + chunk
        self._tail = b""
        while (nl := data.find(b"\n")) >= 0:
            line, data = data[:nl], data[nl + 1 :]
            if self._skipping:
                self._skipping = False  # the end of the runaway line
            elif len(line) > self.max_line:
                result.oversized += 1
            elif line:
                result.lines.append(line.decode("utf-8", errors="replace"))
        if self._skipping or len(data) > self.max_line:
            if not self._skipping:
                result.oversized += 1
            self._skipping = True  # discard the rest of this line as it arrives
        else:
            self._tail = data  # an unfinished record waits for its newline
        return result
