"""A local release host for StageDPolicyResolver, behind the real httpx client.

Plain HTTP on 127.0.0.1: ``plain_http_client_factory`` builds a real
``httpx.Client`` on the resolver's own ``DeadlineTransport``, rewriting its
https:// URLs to http://, so every byte goes through httpx, httpcore and the
resolver's deadline-aware network backend. The host's ``mode`` decides how it answers a policy document:

* ``ok``: the document.
* ``header-drip``: a status line, then a header byte every 20 ms that never
  ends the headers. httpcore reads headers with a fresh per-read timeout, so
  none fires.
* ``deflate-forever``: complete headers with ``Content-Encoding: deflate``,
  then empty stored deflate blocks every 20 ms. httpx decodes each to no
  bytes, so ``iter_bytes`` yields nothing and no byte limit is ever reached.

A bundle is always ``b"bundle"``. ``on_drip``, when set, is called from the
serving thread as each drip begins (after the status line, or after the
complete headers): a test whose resolver runs on a clock it moves ends the
hung fetch there by moving that clock to the fetch's deadline, so no healthy
fetch is ever judged against the runner's real time. ``end_drips()`` closes
every dripping connection, so a fetch still reading one ends. ``close()``
also stops the listener, ends every connection still open and joins every
thread the host started.
"""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable
from typing import Any

import httpx

from trusted_router.stage_d_policy import DeadlineTransport

# A deflate stored block with BFINAL=0 and LEN=0: decodes to nothing.
EMPTY_STORED_BLOCK = b"\x00\x00\x00\xff\xff"
HANG_GUARD_SECONDS = 120


class ReleaseHost:
    def __init__(self, document: bytes) -> None:
        self.document = document
        self.mode = "ok"
        self.requests = 0
        self.on_drip: Callable[[], None] | None = None
        self._lock = threading.Lock()
        self._drips_end = threading.Event()
        self._closed = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        # accept() wakes every 50 ms to see close(): closing a listening
        # socket from another thread does not wake accept() on Linux.
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self._conns: list[socket.socket] = []
        self._threads = [threading.Thread(target=self._accept, name="release-host", daemon=True)]
        self._threads[0].start()

    @property
    def release_url(self) -> str:
        return f"https://127.0.0.1:{self.port}/trust/"

    def end_drips(self) -> None:
        self._drips_end.set()

    def close(self) -> None:
        self._closed.set()
        self._drips_end.set()
        # The listener's thread first: it adds to the connections.
        self._threads[0].join(HANG_GUARD_SECONDS)
        assert not self._threads[0].is_alive(), "the release host's listener outlived close()"
        for conn in self._conns:
            with contextlib.suppress(OSError):  # Served and closed.
                conn.shutdown(socket.SHUT_RDWR)
        for thread in self._threads:
            thread.join(HANG_GUARD_SECONDS)
            assert not thread.is_alive(), "a release host thread outlived close()"
        self._listener.close()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(HANG_GUARD_SECONDS)
            serving = threading.Thread(target=self._serve, args=(conn,),
                                       name="release-host-conn", daemon=True)
            with self._lock:
                self._conns.append(conn)
                self._threads.append(serving)
            serving.start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            request = b""
            while b"\r\n\r\n" not in request:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                request += chunk
            path = request.split(b" ", 2)[1].decode("ascii")
            with self._lock:
                self.requests += 1
            mode = "ok" if path.endswith(".bundle") else self.mode
            try:
                if mode == "header-drip":
                    conn.sendall(b"HTTP/1.1 200 OK\r\nX-Drip: ")
                    self._drip_begins()
                    while not self._drips_end.wait(0.02):
                        conn.sendall(b"x")
                elif mode == "deflate-forever":
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Encoding: deflate\r\n"
                                 b"Connection: close\r\n\r\n")
                    self._drip_begins()
                    while not self._drips_end.wait(0.02):
                        conn.sendall(EMPTY_STORED_BLOCK)
                else:
                    body = b"bundle" if path.endswith(".bundle") else self.document
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: " + str(len(body)).encode() +
                                 b"\r\nConnection: close\r\n\r\n" + body)
            except OSError:
                return

    def _drip_begins(self) -> None:
        on_drip = self.on_drip
        if on_drip is not None:
            on_drip()


class _PlainHTTP(DeadlineTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http")
        return super().handle_request(request)


def plain_http_client_factory(**kwargs: Any) -> httpx.Client:
    return httpx.Client(transport=_PlainHTTP(), **kwargs)
