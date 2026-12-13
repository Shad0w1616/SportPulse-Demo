import http.client
import ipaddress
import socket
import ssl
from concurrent.futures import Future
from dataclasses import dataclass
from threading import BoundedSemaphore, Thread, Timer
from time import perf_counter as monotonic
from urllib.parse import urlsplit

from app.news.source import MAX_BODY_BYTES, CollectorError, SourceConfig, source_url

_CAPACITY = BoundedSemaphore(4)
_IPV6_PUBLIC = ipaddress.IPv6Network("2000::/3")


@dataclass(frozen=True)
class FeedResponse:
    status: int
    headers: dict[str, str]
    body: bytes = b""


def _public_address(host: str) -> str:
    addresses = {
        ipaddress.ip_address(entry[4][0])
        for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    }
    if not addresses or any(
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or (
            isinstance(address, ipaddress.IPv6Address)
            and (address not in _IPV6_PUBLIC or address.sixtofour or address.teredo)
        )
        for address in addresses
    ):
        raise CollectorError("non_public_address")
    return str(min(addresses, key=lambda address: (address.version, int(address))))


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str, deadline: float):
        super().__init__(host, port=443, context=ssl.create_default_context())
        self.address = address
        self.deadline = deadline
        self.timer: Timer | None = None

    def remaining(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise CollectorError("request_timeout")
        return remaining

    def connect(self):
        family = socket.AF_INET6 if ":" in self.address else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(self.remaining())
            raw.connect((self.address, 443))
            raw.settimeout(self.remaining())
            tls = self._context.wrap_socket(raw, server_hostname=self.host)
        self.sock = tls
        remaining = self.remaining()
        tls.settimeout(remaining)

        def interrupt_io():
            try:
                tls.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        self.timer = Timer(remaining, interrupt_io)
        self.timer.daemon = True
        self.timer.start()

    def stop_timer(self):
        if self.timer is not None:
            self.timer.cancel()


def _exchange(url: str, headers: dict[str, str], deadline: float) -> FeedResponse:
    target = urlsplit(url)
    address = _public_address(target.hostname)
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CollectorError("request_timeout")
    path = target.path + ("?" + target.query if target.query else "")
    connection = _PinnedConnection(target.hostname, address, deadline)
    try:
        connection.request(
            "GET",
            path,
            headers={
                **headers,
                "User-Agent": "SportsPulse/0.1",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        with connection.getresponse() as response:
            response_headers = {
                name: value
                for name in ("etag", "last-modified", "retry-after")
                if (value := response.getheader(name)) is not None
            }
            if response.status != 200:
                return FeedResponse(response.status, response_headers)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise CollectorError("unsupported_content_encoding")
            body = response.read(MAX_BODY_BYTES + 1)
            if monotonic() >= deadline:
                raise CollectorError("request_timeout")
            if len(body) > MAX_BODY_BYTES:
                raise CollectorError("body_too_large")
            return FeedResponse(response.status, response_headers, body)
    finally:
        connection.stop_timer()
        connection.close()


def fetch(
    source: SourceConfig,
    url: str,
    headers: dict[str, str],
    *,
    allow_local: bool = False,
) -> FeedResponse:
    if not source.allows_fetch(allow_local=allow_local):
        raise CollectorError("source_disabled")
    canonical = source_url(url, source.allowed_hosts)
    if not _CAPACITY.acquire(blocking=False):
        raise CollectorError("transport_busy")
    result: Future[FeedResponse] = Future()
    deadline = monotonic() + source.timeout_seconds

    def run():
        try:
            result.set_result(_exchange(canonical, headers, deadline))
        except TimeoutError:
            result.set_exception(CollectorError("request_timeout"))
        except (OSError, http.client.HTTPException, ValueError):
            result.set_exception(CollectorError("transport_failure"))
        except Exception as error:
            result.set_exception(error)
        finally:
            _CAPACITY.release()

    try:
        Thread(target=run, daemon=True).start()
    except RuntimeError:
        _CAPACITY.release()
        raise CollectorError("transport_busy") from None
    try:
        return result.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError:
        raise CollectorError("request_timeout") from None
