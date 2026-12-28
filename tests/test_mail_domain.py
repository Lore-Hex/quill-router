"""Whether a domain can receive mail (services/mail_domain.py), over a fake resolver.

RFC 5321 section 5.1 and RFC 7505: an MX host accepts; a lone null MX, no
record at all, or NXDOMAIN does not; with no MX an A or AAAA record is the
implicit MX. A timeout or error fails open, with one log line, and is never
cached. Nothing here touches the network.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import dns.exception
import dns.resolver
import pytest

from tests.patience import HANG, HOLD
from trusted_router.services import mail_domain
from trusted_router.services.mail_domain import (
    DnspythonLookup,
    DomainNotFound,
    MailDomain,
    MailDomainChecker,
)


class FakeDns:
    """Answers from a table: (name, rdtype) -> records or an exception."""

    def __init__(self, table: dict[tuple[str, str], Any], clock: list[float] | None = None) -> None:
        self.table = table
        self.calls: list[tuple[str, str, float]] = []
        self.clock = clock
        self.cost = 0.0

    def __call__(self, name: str, rdtype: str, timeout: float) -> tuple[str, ...]:
        self.calls.append((name, rdtype, timeout))
        if self.clock is not None:
            self.clock[0] += self.cost
        answer = self.table.get((name, rdtype), ())
        if isinstance(answer, BaseException):
            raise answer
        return tuple(answer)


def _checker(dns_table: dict[tuple[str, str], Any], **kwargs: Any) -> tuple[MailDomainChecker, FakeDns, list[float]]:
    clock = [1000.0]
    fake = FakeDns(dns_table, clock)
    return MailDomainChecker(fake, clock=lambda: clock[0], **kwargs), fake, clock


def test_an_mx_host_accepts_mail() -> None:
    checker, fake, _ = _checker({("example.net", "MX"): ["10 mx1.example.net.", "20 mx2.example.net."]})
    assert checker.check("Example.NET.") is MailDomain.ACCEPTS
    # One MX query, no address fallback.
    assert [(name, rdtype) for name, rdtype, _ in fake.calls] == [("example.net", "MX")]


@pytest.mark.parametrize("rdtype", ["A", "AAAA"])
def test_with_no_mx_an_address_record_is_the_implicit_mx(rdtype: str) -> None:
    address = "192.0.2.10" if rdtype == "A" else "2001:db8::10"
    checker, fake, _ = _checker({("a-only.example", rdtype): [address]})
    assert checker.check("a-only.example") is MailDomain.ACCEPTS
    assert [rd for _name, rd, _ in fake.calls][0] == "MX"


def test_a_null_mx_accepts_no_mail_even_with_an_address() -> None:
    checker, fake, _ = _checker({
        ("null.example", "MX"): ["0 ."],
        ("null.example", "A"): ["192.0.2.1"],
    })
    assert checker.check("null.example") is MailDomain.NO_MAIL
    assert [rd for _name, rd, _ in fake.calls] == ["MX"]


def test_a_real_exchange_beside_a_null_mx_still_accepts() -> None:
    checker, _, _ = _checker({("mixed.example", "MX"): ["0 .", "10 mx.mixed.example."]})
    assert checker.check("mixed.example") is MailDomain.ACCEPTS


def test_nxdomain_accepts_no_mail() -> None:
    checker, fake, _ = _checker({("made-up.example", "MX"): DomainNotFound()})
    assert checker.check("made-up.example") is MailDomain.NO_MAIL
    assert len(fake.calls) == 1


def test_a_name_with_no_mx_and_no_address_accepts_no_mail() -> None:
    checker, fake, _ = _checker({})
    assert checker.check("bare.example") is MailDomain.NO_MAIL
    assert [rd for _name, rd, _ in fake.calls] == ["MX", "A", "AAAA"]


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(TimeoutError("slow"), "timeout"), (RuntimeError("servfail"), "error")],
)
def test_a_resolver_failure_fails_open_logs_once_and_is_not_cached(
    failure: BaseException, reason: str, caplog: pytest.LogCaptureFixture,
) -> None:
    checker, fake, _ = _checker({("flaky.example", "MX"): failure})
    with caplog.at_level(logging.INFO, logger=mail_domain.log.name):
        assert checker.check("flaky.example") is MailDomain.UNKNOWN
    lines = [r.getMessage() for r in caplog.records if r.name == mail_domain.log.name]
    assert lines == [f"mail_domain.lookup_failed reason={reason} error={type(failure).__name__} outcome=send"]
    assert "flaky" not in lines[0]
    # Not cached: the next request asks again.
    fake.table[("flaky.example", "MX")] = ["10 mx.flaky.example."]
    assert checker.check("flaky.example") is MailDomain.ACCEPTS
    assert len(fake.calls) == 2


def test_the_budget_is_shared_by_all_queries_for_a_domain(caplog: pytest.LogCaptureFixture) -> None:
    checker, fake, _ = _checker({}, budget_seconds=1.0)
    fake.cost = 0.6  # each query takes 0.6 s of the clock
    with caplog.at_level(logging.INFO, logger=mail_domain.log.name):
        assert checker.check("slow.example") is MailDomain.UNKNOWN
    # MX at the full budget, A with what was left, and no AAAA once it is spent.
    assert [(rd, round(timeout, 3)) for _name, rd, timeout in fake.calls] == [("MX", 1.0), ("A", 0.4)]
    assert "reason=timeout" in caplog.text


def test_answers_are_cached_an_hour_when_accepting_and_ten_minutes_when_not() -> None:
    checker, fake, clock = _checker({
        ("good.example", "MX"): ["10 mx.good.example."],
        ("gone.example", "MX"): DomainNotFound(),
    })
    assert checker.check("good.example") is MailDomain.ACCEPTS
    assert checker.check("gone.example") is MailDomain.NO_MAIL
    assert len(fake.calls) == 2
    # Cache hits: no new queries.
    assert checker.check("GOOD.example") is MailDomain.ACCEPTS
    assert checker.check("gone.example") is MailDomain.NO_MAIL
    assert len(fake.calls) == 2
    clock[0] += 601
    assert checker.check("gone.example") is MailDomain.NO_MAIL
    assert checker.check("good.example") is MailDomain.ACCEPTS
    assert [name for name, _rd, _t in fake.calls] == ["good.example", "gone.example", "gone.example"]
    clock[0] += 3000
    assert checker.check("good.example") is MailDomain.ACCEPTS
    assert [name for name, _rd, _t in fake.calls][-1] == "good.example"
    assert len(fake.calls) == 4


def test_the_cache_is_bounded() -> None:
    checker, fake, _ = _checker({}, max_entries=2)
    for name in ("a.example", "b.example", "c.example"):
        checker.check(name)
    calls = len(fake.calls)
    checker.check("c.example")
    assert len(fake.calls) == calls
    checker.check("a.example")  # evicted, asked again
    assert len(fake.calls) > calls


def test_no_free_lookup_slot_fails_open_without_queueing(caplog: pytest.LogCaptureFixture) -> None:
    entered, release = threading.Event(), threading.Event()

    def blocking(_name: str, _rdtype: str, _timeout: float) -> tuple[str, ...]:
        entered.set()
        release.wait(HOLD)
        return ("10 mx.example.",)

    checker = MailDomainChecker(blocking, max_concurrent=1)
    worker = threading.Thread(target=checker.check, args=("one.example",))
    worker.start()
    try:
        assert entered.wait(HANG)
        with caplog.at_level(logging.INFO, logger=mail_domain.log.name):
            assert checker.check("two.example") is MailDomain.UNKNOWN
        assert "reason=busy" in caplog.text
    finally:
        release.set()
        worker.join(HANG)


class _FakeResolver:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[tuple[Any, ...]] = []

    def resolve(self, qname: str, rdtype: str, *, lifetime: float, search: bool) -> Any:
        self.calls.append((qname, rdtype, lifetime, search))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _Mx:
    def __init__(self, preference: int, exchange: str) -> None:
        self.preference, self.exchange = preference, exchange


class _A:
    def __init__(self, text: str) -> None:
        self.text = text

    def to_text(self) -> str:
        return self.text


def _lookup(outcome: Any) -> tuple[DnspythonLookup, _FakeResolver]:
    lookup = DnspythonLookup()
    resolver = _FakeResolver(outcome)
    lookup._resolver = resolver  # type: ignore[assignment]
    return lookup, resolver


def test_dnspython_lookup_maps_answers_and_failures() -> None:
    lookup, resolver = _lookup([_Mx(0, ".")])
    assert lookup("Example.org", "MX", 0.5) == ("0 .",)
    # Absolute name, no search list, the remaining budget as the lifetime.
    assert resolver.calls == [("Example.org.", "MX", 0.5, False)]
    assert _lookup([_A("192.0.2.1")])[0]("example.org", "A", 0.5) == ("192.0.2.1",)
    assert _lookup(dns.resolver.NoAnswer())[0]("example.org", "MX", 0.5) == ()
    with pytest.raises(DomainNotFound):
        _lookup(dns.resolver.NXDOMAIN())[0]("example.org", "MX", 0.5)
    with pytest.raises(TimeoutError):
        _lookup(dns.resolver.LifetimeTimeout(timeout=1.0, errors={}))[0]("example.org", "MX", 0.5)
    with pytest.raises(dns.resolver.NoNameservers):
        _lookup(dns.resolver.NoNameservers())[0]("example.org", "MX", 0.5)
    assert issubclass(dns.resolver.LifetimeTimeout, dns.exception.Timeout)


def test_a_missing_resolver_configuration_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_config() -> None:
        raise dns.resolver.NoResolverConfiguration("no resolv.conf")

    monkeypatch.setattr(dns.resolver, "Resolver", no_config)
    assert MailDomainChecker(DnspythonLookup()).check("example.org") is MailDomain.UNKNOWN


def test_the_process_checker_is_replaceable_and_restorable() -> None:
    mine = MailDomainChecker(lambda *_args: ())
    mail_domain.set_mail_domain_checker(mine)
    assert mail_domain.mail_domain_checker() is mine
    mail_domain.set_mail_domain_checker(None)
    default = mail_domain.mail_domain_checker()
    assert default is not mine and isinstance(default._lookup, DnspythonLookup)
    assert mail_domain.mail_domain_checker() is default
