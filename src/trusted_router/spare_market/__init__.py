"""NYTE Spare: the pure core of the spare-capacity market.

Buyers post deadline orders for a capability grade; providers offer idle
confidential capacity; a call auction clears each grade at one price per round.
docs/design/spare-capacity-market.md is the specification.

Nothing in this package does I/O, reads the clock or imports the control
plane's stores, so the request path cannot depend on it by accident and every
rule here can be tested exhaustively. `schema.sql` is the exchange database the
rules are persisted in; that database is separate from the system of record.
"""
