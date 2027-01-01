package asyncsettle

// Reason names why a settle is passed to Python and not worked out here: what
// Read found of its body, or Compose of its row. The empty value means neither
// found anything.
type Reason string

// What Read finds of a settle's body, in the order that it looks.
const (
	ReasonNone          Reason = ""
	ReasonBody          Reason = "body"
	ReasonTicketForm    Reason = "ticket_form"
	ReasonTicketSig     Reason = "ticket_signature"
	ReasonTicketClaims  Reason = "ticket_claims"
	ReasonAudience      Reason = "ticket_audience"
	ReasonRefund        Reason = "refund"
	ReasonTicketBinding Reason = "ticket_binding"
	ReasonSnapshotHash  Reason = "snapshot_hash"
	ReasonExcluded      Reason = "excluded"
	ReasonDecideOff     Reason = "decide_off"
	ReasonPrice         Reason = "price"
	ReasonUsage         Reason = "usage"
	ReasonExpired       Reason = "ticket_expired"
	ReasonEpoch         Reason = "ticket_epoch"
	ReasonJournalRegion Reason = "journal_region"
)

// What Compose finds of a settle's row and record.
const (
	// ReasonNotMarked: the row is not marked settle.
	ReasonNotMarked Reason = "not_marked"
	// ReasonSettled: the row is already settled.
	ReasonSettled Reason = "settled"
	// ReasonNotAsWritten: the row is not an open marked row as authorize or
	// heartbeats wrote it.
	ReasonNotAsWritten Reason = "not_as_written"
	// ReasonNotTickets: the settle and ticket facts disagree with the row.
	ReasonNotTickets Reason = "not_the_tickets"
	// ReasonNotLetIn: the selected endpoint, model or provider was not let in
	// by the row.
	ReasonNotLetIn Reason = "not_let_in"
	// ReasonMonitors: the settle says something of its request, and the row's
	// tags say that our own monitor made it, whose records are Python's.
	ReasonMonitors Reason = "monitors"
	// ReasonNoProviderName: the routing snapshot gave no provider display name.
	ReasonNoProviderName Reason = "no_provider_name"
	// ReasonUnrecordable: the settle's charge, usage, route or payload cannot
	// be recorded as the auditor requires.
	ReasonUnrecordable Reason = "unrecordable"
	// ReasonRecordTooLarge: the row's JSON exceeds collection or nesting
	// limits, or the encoded full record exceeds FullRecordMaxBytes.
	ReasonRecordTooLarge Reason = "record_too_large"
)
