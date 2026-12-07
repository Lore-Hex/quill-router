"""The token auction.

Buyers post deadline orders for a capability grade; providers offer idle
confidential capacity; a call auction clears each grade at one price per round.
docs/design/token-auction.md is the specification.

The rules are pure: `clearing`, `lifecycle` and `pricing` do no I/O, read no
clock and import nothing from the control plane, so every rule in them can be
tested exhaustively. `book` persists them: it is the only module that writes
the exchange database (`schema.sql`), which is separate from the system of
record. Nothing in the control plane imports this package yet, so the request
path cannot depend on it by accident.
"""
