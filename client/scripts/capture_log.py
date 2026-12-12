"""Drain one launcher pipe until its writer exits, rotating the inherited stdout."""

import os
import sys


def capture(path, previous, limit):
    size = os.fstat(1).st_size
    while chunk := os.read(0, 65536):
        data = memoryview(chunk)
        while data:
            if size >= limit:
                os.replace(path, previous)
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                try:
                    os.dup2(fd, 1)
                finally:
                    os.close(fd)
                size = 0
            written = os.write(1, data[:limit - size])
            size += written
            data = data[written:]


if __name__ == "__main__":
    capture(sys.argv[1], sys.argv[2], int(sys.argv[3]))
