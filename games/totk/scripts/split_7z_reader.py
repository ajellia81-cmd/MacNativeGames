"""Bounded split-7z member reader for Linux preparation.

Offsets within the compressed volumes are seekable. Offsets within the decoded
member are serviced by sequential decoding with a rolling window. The caller
must authenticate the volume list and verify the decoded contents separately.
"""
import bisect
import ctypes as C
from ctypes.util import find_library
import io
import os
from pathlib import Path
import stat

BLOCK = 1 << 20
WINDOW = 4 * BLOCK
P = C.c_void_p
READ = C.CFUNCTYPE(C.c_ssize_t, P, P, C.POINTER(P))
SEEK = C.CFUNCTYPE(C.c_int64, P, P, C.c_int64, C.c_int)


def archive_library():
    name = find_library('archive')
    if name is None:
        raise RuntimeError('libarchive is required')
    lib = C.CDLL(name)
    for name, (result, args) in {
        'archive_read_new': (P, []),
        'archive_read_support_format_7zip': (C.c_int, [P]),
        'archive_read_set_seek_callback': (C.c_int, [P, SEEK]),
        'archive_read_open2': (C.c_int, [P, P, P, READ, P, P]),
        'archive_read_next_header': (C.c_int, [P, C.POINTER(P)]),
        'archive_entry_pathname': (C.c_char_p, [P]),
        'archive_entry_filetype': (C.c_int, [P]),
        'archive_entry_size': (C.c_int64, [P]),
        'archive_read_data': (C.c_ssize_t, [P, P, C.c_size_t]),
        'archive_read_free': (C.c_int, [P]),
    }.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    return lib


def bounded_seek(offset, whence, position, size):
    if whence not in (io.SEEK_SET, io.SEEK_CUR, io.SEEK_END):
        raise ValueError('Unsupported seek mode')
    result = (0, position, size)[whence] + offset
    if not 0 <= result <= size:
        raise ValueError('Seek outside input')
    return result


class VolumeSource:
    def __init__(self, volumes):
        self.paths = [Path(path) for path in volumes]
        self.ends = [0]
        for path in self.paths:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                raise ValueError('Expected nonempty regular split volume')
            self.ends.append(self.ends[-1] + info.st_size)
        if not self.paths:
            raise ValueError('No split volumes')
        self.position = 0
        self.number = -1
        self.file = None

    def seek(self, offset, whence):
        self.position = bounded_seek(offset, whence, self.position, self.ends[-1])
        return self.position

    def readinto(self, buffer):
        if self.position == self.ends[-1]:
            return 0
        index = bisect.bisect_right(self.ends, self.position) - 1
        if index != self.number:
            self.close()
            self.file = self.paths[index].open('rb')
            self.number = index
        self.file.seek(self.position - self.ends[index])
        length = min(len(buffer), self.ends[index + 1] - self.position)
        if self.file.readinto(buffer[:length]) != length:
            raise OSError('Unexpected end of split volume')
        self.position += length
        return length

    def close(self):
        if self.file is not None:
            self.file.close()
        self.file, self.number = None, -1


class RangeVolumeSource:
    """Seekable split volumes with one aligned, in-memory compressed block."""

    def __init__(self, sizes, read_range, block=4 << 20):
        self.ends = [0]
        for size in sizes:
            if not 0 < size:
                raise ValueError('Invalid range volume size')
            self.ends.append(self.ends[-1] + size)
        if len(self.ends) < 2 or block <= 0:
            raise ValueError('Missing range volumes or invalid block length')
        self.position = 0
        self.block = block
        self.fetch = read_range
        self.cached = None
        self.data = b''
        self.requested_blocks = self.received_bytes = self.cache_hits = 0

    def seek(self, offset, whence):
        self.position = bounded_seek(offset, whence, self.position, self.ends[-1])
        return self.position

    def readinto(self, buffer):
        if not buffer or self.position == self.ends[-1]:
            return 0
        index = bisect.bisect_right(self.ends, self.position) - 1
        offset = self.position - self.ends[index]
        start = (offset // self.block) * self.block
        key = (index, start)
        if self.cached != key:
            length = min(self.block, self.ends[index + 1] - self.ends[index] - start)
            self.close()
            self.requested_blocks += 1
            data = self.fetch(index, start, length)
            if len(data) != length:
                raise OSError('Short split-volume block')
            self.cached, self.data = key, data
            self.received_bytes += length
        else:
            self.cache_hits += 1
        inside = offset - start
        size = min(len(buffer), len(self.data) - inside)
        buffer[:size] = memoryview(self.data)[inside:inside + size]
        self.position += size
        return size

    def close(self):
        self.cached, self.data = None, b''


class Split7zMember:
    def __init__(self, volumes, member, expected_size, *, source=None):
        if expected_size < 0:
            raise ValueError('Invalid expected size')
        if source is not None and volumes:
            raise ValueError('Specify one split-volume source')
        self.source = source if source is not None else VolumeSource(volumes)
        self.lib = archive_library()
        self.name, self.size = os.fsencode(member), expected_size
        self.position = self.decoded_bytes = self.restarts = 0
        self.archive = None
        self.compressed = (C.c_ubyte * BLOCK)()
        self.data = (C.c_ubyte * BLOCK)()
        self.reader, self.seeker = READ(self._read_volume), SEEK(self._seek_volume)
        try:
            self._start()
        except BaseException:
            self.close()
            raise

    def _read_volume(self, _archive, _context, dest):
        try:
            length = self.source.readinto(memoryview(self.compressed).cast('B'))
        except (OSError, ValueError):
            return -1
        dest[0] = C.addressof(self.compressed)
        return length

    def _seek_volume(self, _archive, _context, offset, whence):
        try:
            return self.source.seek(offset, whence)
        except ValueError:
            return -1

    def _start(self):
        if self.archive is not None:
            self.close()
            self.restarts += 1
        self.source.seek(0, io.SEEK_SET)
        self.archive = self.lib.archive_read_new()
        if not self.archive:
            raise OSError('Cannot initialize archive reader')
        if (self.lib.archive_read_support_format_7zip(self.archive) or
                self.lib.archive_read_set_seek_callback(self.archive, self.seeker) or
                self.lib.archive_read_open2(self.archive, None, None, self.reader, None, None)):
            raise OSError('Cannot open split 7z archive')
        entry = P()
        if self.lib.archive_read_next_header(self.archive, C.byref(entry)) != 0:
            raise OSError('Cannot read split 7z entry')
        if (self.lib.archive_entry_pathname(entry) != self.name or
                self.lib.archive_entry_filetype(entry) != stat.S_IFREG or
                self.lib.archive_entry_size(entry) != self.size):
            raise ValueError('Unexpected archive member or size')
        self.window, self.end, self.finished = bytearray(), 0, False

    def _fill(self):
        size = self.lib.archive_read_data(self.archive, self.data, BLOCK)
        if size <= 0 or self.end + size > self.size:
            raise OSError('Invalid or truncated decoded data')
        self.window.extend(memoryview(self.data).cast('B')[:size])
        del self.window[:max(0, len(self.window) - WINDOW)]
        self.end += size
        self.decoded_bytes += size

    def seek(self, offset, whence=io.SEEK_SET):
        self.position = bounded_seek(offset, whence, self.position, self.size)
        return self.position

    def read(self, size):
        if self.archive is None:
            raise OSError('Reader is closed')
        if size < 0:
            raise ValueError('Reads require an explicit length')
        count = min(size, self.size - self.position)
        data = bytearray()
        while len(data) < count:
            if self.position < self.end - len(self.window):
                self._start()
            while self.position >= self.end:
                self._fill()
            start = self.position - (self.end - len(self.window))
            length = min(count - len(data), self.end - self.position)
            data.extend(memoryview(self.window)[start:start + length])
            self.position += length
        if self.position == self.size == self.end and not self.finished:
            if self.lib.archive_read_data(self.archive, self.data, BLOCK) != 0:
                raise OSError('Invalid archive member end')
            entry = P()
            if self.lib.archive_read_next_header(self.archive, C.byref(entry)) != 1:
                raise ValueError('Expected exactly one archive member')
            self.finished = True
        return bytes(data)

    def transfer_counts(self):
        if not isinstance(self.source, RangeVolumeSource):
            return None
        return dict(requested_blocks=self.source.requested_blocks,
                    accepted_compressed_bytes=self.source.received_bytes, cache_hits=self.source.cache_hits,
                    decoded_bytes=self.decoded_bytes, decoder_restarts=self.restarts)

    def close(self):
        if self.archive is not None:
            self.lib.archive_read_free(self.archive)
            self.archive = None
        self.source.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
