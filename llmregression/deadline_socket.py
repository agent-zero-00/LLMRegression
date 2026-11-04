"""A real socket with an absolute monotonic receive deadline."""
import socket
import time
from http.client import HTTPConnection


class DeadlineSocket(socket.socket):
    def __init__(self, original, deadline):
        timeout = original.gettimeout()
        family, kind, protocol = original.family, original.type, original.proto
        super().__init__(family, kind, protocol, fileno=original.detach())
        self._receive_deadline = deadline
        self._receive_timeout = timeout
        self.settimeout(timeout)

    def recv_into(self, buffer, nbytes=0, flags=0):
        remaining = self._receive_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Native HTTP receive deadline exceeded')
        self.settimeout(min(self._receive_timeout, remaining) if self._receive_timeout is not None else remaining)
        return super().recv_into(buffer, nbytes, flags)


class DeadlineHTTPConnection(HTTPConnection):
    def __init__(self, host, port, *, timeout, deadline):
        super().__init__(host, port, timeout=timeout)
        self._receive_deadline = deadline

    def connect(self):
        super().connect()
        self.sock = DeadlineSocket(self.sock, self._receive_deadline)
