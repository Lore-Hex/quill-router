"""Whether an email domain can receive mail at all, from DNS.

The verification-code route asks before it mints a code, so a code for a
made-up domain costs no send and no hard bounce. The rules are RFC 5321
section 5.1 and RFC 7505:

* an MX record whose exchange is a host name: the domain accepts mail;
* only a null MX (``0 .``): the domain has said it accepts no mail;
* no MX record but an A or AAAA record: the address is the implicit MX;
* none of these, or the name does not exist (NXDOMAIN): no mail.

All queries for one domain share one deadline of about a second. A timeout, a
resolver error, a missing resolver configuration or no free lookup slot
answers UNKNOWN, which the caller treats as "send as today", with one log line:
a resolver problem must never block a real sign-up. Answers are cached in
process, an accepting domain for an hour and a refusing one for ten minutes;
an UNKNOWN is not cached. No address, only the domain, is looked up, and
nothing about it is logged.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Protocol

import dns.exception
import dns.resolver

log = logging.getLogger(__name__)

LOOKUP_BUDGET_SECONDS = 1.0
POSITIVE_TTL_SECONDS = 3600.0
NEGATIVE_TTL_SECONDS = 600.0
MAX_CACHED_DOMAINS = 4096
# Lookups in flight at once in one process. A domain whose name servers never
# answer holds a request thread for the whole budget; past this many, the
# check answers UNKNOWN at once instead of queueing more threads behind DNS.
MAX_CONCURRENT_LOOKUPS = 8


class MailDomain(enum.Enum):
    ACCEPTS = "accepts"
    NO_MAIL = "no_mail"
    UNKNOWN = "unknown"


class DomainNotFound(Exception):
    """The name does not exist (NXDOMAIN)."""


class DnsLookup(Protocol):
    """One query. Returns the records as text, ``()`` when the name exists but
    has none of this type, and raises DomainNotFound for NXDOMAIN,
    TimeoutError when the time ran out and anything else for other failures.
    MX records are ``"<preference> <exchange>"`` with an absolute exchange,
    so a null MX is ``"0 ."``."""

    def __call__(self, name: str, rdtype: str, timeout: float) -> tuple[str, ...]: ...


class DnspythonLookup:
    """DnsLookup over dnspython, using the host's resolver configuration."""

    def __init__(self) -> None:
        self._resolver: dns.resolver.Resolver | None = None
        self._lock = threading.Lock()

    def _get_resolver(self) -> dns.resolver.Resolver:
        with self._lock:
            if self._resolver is None:
                # Reads /etc/resolv.conf; raises when there is none.
                self._resolver = dns.resolver.Resolver()
            return self._resolver

    def __call__(self, name: str, rdtype: str, timeout: float) -> tuple[str, ...]:
        resolver = self._get_resolver()
        try:
            # Absolute name and no search list: one query, never a
            # resolv.conf search domain appended to the customer's domain.
            answer = resolver.resolve(
                name.rstrip(".") + ".", rdtype, lifetime=timeout, search=False,
            )
        except dns.resolver.NXDOMAIN as exc:
            raise DomainNotFound from exc
        except dns.resolver.NoAnswer:
            return ()
        except dns.exception.Timeout as exc:
            raise TimeoutError(str(exc)) from exc
        records: list[str] = []
        for record in answer:
            data: Any = record
            if rdtype == "MX":
                records.append(f"{data.preference} {data.exchange}")
            else:
                records.append(data.to_text())
        return tuple(records)


class MailDomainChecker:
    def __init__(
        self,
        lookup: DnsLookup | None = None,
        *,
        budget_seconds: float = LOOKUP_BUDGET_SECONDS,
        positive_ttl_seconds: float = POSITIVE_TTL_SECONDS,
        negative_ttl_seconds: float = NEGATIVE_TTL_SECONDS,
        max_entries: int = MAX_CACHED_DOMAINS,
        max_concurrent: int = MAX_CONCURRENT_LOOKUPS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup: DnsLookup = lookup if lookup is not None else DnspythonLookup()
        self._budget = budget_seconds
        self._positive_ttl = positive_ttl_seconds
        self._negative_ttl = negative_ttl_seconds
        self._max_entries = max(1, max_entries)
        self._slots = threading.BoundedSemaphore(max(1, max_concurrent))
        self._clock = clock
        self._cache: OrderedDict[str, tuple[MailDomain, float]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def check(self, domain: str) -> MailDomain:
        name = domain.strip().lower().rstrip(".")
        cached = self._cached(name)
        if cached is not None:
            return cached
        if not self._slots.acquire(blocking=False):
            _log_fail_open("busy", None)
            return MailDomain.UNKNOWN
        try:
            verdict = self._resolve(name)
        except TimeoutError as exc:
            _log_fail_open("timeout", exc)
            return MailDomain.UNKNOWN
        except Exception as exc:  # noqa: BLE001 - any resolver failure fails open
            _log_fail_open("error", exc)
            return MailDomain.UNKNOWN
        finally:
            self._slots.release()
        self._store(name, verdict)
        return verdict

    def _resolve(self, name: str) -> MailDomain:
        deadline = self._clock() + self._budget

        def query(rdtype: str) -> tuple[str, ...]:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise TimeoutError("mail domain lookup budget spent")
            return self._lookup(name, rdtype, remaining)

        try:
            exchanges = query("MX")
        except DomainNotFound:
            return MailDomain.NO_MAIL
        if exchanges:
            hosts = [record.split()[-1] for record in exchanges if record.split()]
            # RFC 7505: a lone null MX (exchange ".") means no mail is accepted.
            if hosts and all(host == "." for host in hosts):
                return MailDomain.NO_MAIL
            return MailDomain.ACCEPTS
        # No MX: RFC 5321 section 5.1 falls back to the domain's own address.
        for rdtype in ("A", "AAAA"):
            try:
                if query(rdtype):
                    return MailDomain.ACCEPTS
            except DomainNotFound:
                return MailDomain.NO_MAIL
        return MailDomain.NO_MAIL

    def _cached(self, name: str) -> MailDomain | None:
        now = self._clock()
        with self._cache_lock:
            entry = self._cache.get(name)
            if entry is None:
                return None
            verdict, expires_at = entry
            if expires_at <= now:
                del self._cache[name]
                return None
            self._cache.move_to_end(name)
            return verdict

    def _store(self, name: str, verdict: MailDomain) -> None:
        ttl = self._positive_ttl if verdict is MailDomain.ACCEPTS else self._negative_ttl
        with self._cache_lock:
            self._cache[name] = (verdict, self._clock() + ttl)
            self._cache.move_to_end(name)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)


def _log_fail_open(reason: str, exc: BaseException | None) -> None:
    log.warning(
        "mail_domain.lookup_failed reason=%s error=%s outcome=send",
        reason,
        type(exc).__name__ if exc is not None else "none",
        extra={"event": "mail_domain.lookup_failed", "reason": reason},
    )


_CHECKER: MailDomainChecker | None = None
_CHECKER_LOCK = threading.Lock()


def mail_domain_checker() -> MailDomainChecker:
    """The process's checker: one cache and one set of lookup slots."""
    global _CHECKER
    with _CHECKER_LOCK:
        if _CHECKER is None:
            _CHECKER = MailDomainChecker()
        return _CHECKER


def set_mail_domain_checker(checker: MailDomainChecker | None) -> None:
    """Replace the process's checker (tests); None restores the default."""
    global _CHECKER
    with _CHECKER_LOCK:
        _CHECKER = checker
