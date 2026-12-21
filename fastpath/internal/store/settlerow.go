package store

import (
	"context"
	"errors"
	"time"

	"cloud.google.com/go/spanner"
)

// SettleRow is an authorization as a settle that has not been decided reads it.
type SettleRow struct {
	AuthorizationID           string
	WorkspaceID               string
	KeyHash                   string
	ReservationID             spanner.NullString
	ModelID                   string
	Provider                  string
	UsageType                 string
	EstimatedMicrodollars     int64
	Settled                   bool
	CreatedAt                 time.Time
	Payload                   spanner.NullString
	IdempotencyFingerprint    spanner.NullString
	FinalizationOutcome       spanner.NullString
	FinalizedCostMicrodollars spanner.NullInt64
	StartedAt                 spanner.NullTime
	HeartbeatSeq              spanner.NullInt64
	HeartbeatAt               spanner.NullTime
	HeartbeatHash             spanner.NullString
	SelectedEndpointID        spanner.NullString
	DeliveredUsage            spanner.NullString
	PricingSnapshot           spanner.NullString
	StageDBootKid             spanner.NullString
	InvocationNonce           spanner.NullString
	GatewayRequestID          spanner.NullString
	ZeroReapAt                spanner.NullTime
	FinalizedGenerationID     spanner.NullString
	LeaseMark                 spanner.NullString
	LeaseID                   spanner.NullString
}

// settleRowColumns are the columns Python's read_gateway_authorization reads
// (src/trusted_router/storage_gcp_request_records.py), in its order.
var settleRowColumns = []string{
	"authorization_id",
	"workspace_id",
	"key_hash",
	"reservation_id",
	"model_id",
	"provider",
	"usage_type",
	"estimated_microdollars",
	"settled",
	"created_at",
	"payload",
	"idempotency_fingerprint",
	"finalization_outcome",
	"finalized_cost_microdollars",
	"started_at",
	"heartbeat_seq",
	"heartbeat_at",
	"heartbeat_hash",
	"selected_endpoint_id",
	"delivered_usage",
	"pricing_snapshot",
	"stage_d_boot_kid",
	"invocation_nonce",
	"gateway_request_id",
	"zero_reap_at",
	"finalized_generation_id",
	"lease_mark",
	"lease_id",
}

// ReadSettleRow reads one authorization by its primary key, in one strong read.
// It says false when there is none.
func (s *Store) ReadSettleRow(ctx context.Context, id string) (SettleRow, bool, error) {
	if id == "" {
		return SettleRow{}, false, errors.New("store: no authorization id")
	}
	ro := s.client.Single()
	defer ro.Close()
	// Primary key read on tr_gateway_authorization (authorization_id).
	row, err := ro.ReadRowWithOptions(ctx, "tr_gateway_authorization", spanner.Key{id}, settleRowColumns,
		&spanner.ReadOptions{RequestTag: tag("read-settle-row")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return SettleRow{}, false, nil
	}
	if err != nil {
		return SettleRow{}, false, err
	}
	var out SettleRow
	if err := row.Columns(
		&out.AuthorizationID,
		&out.WorkspaceID,
		&out.KeyHash,
		&out.ReservationID,
		&out.ModelID,
		&out.Provider,
		&out.UsageType,
		&out.EstimatedMicrodollars,
		&out.Settled,
		&out.CreatedAt,
		&out.Payload,
		&out.IdempotencyFingerprint,
		&out.FinalizationOutcome,
		&out.FinalizedCostMicrodollars,
		&out.StartedAt,
		&out.HeartbeatSeq,
		&out.HeartbeatAt,
		&out.HeartbeatHash,
		&out.SelectedEndpointID,
		&out.DeliveredUsage,
		&out.PricingSnapshot,
		&out.StageDBootKid,
		&out.InvocationNonce,
		&out.GatewayRequestID,
		&out.ZeroReapAt,
		&out.FinalizedGenerationID,
		&out.LeaseMark,
		&out.LeaseID,
	); err != nil {
		return SettleRow{}, false, err
	}
	out.CreatedAt = out.CreatedAt.UTC()
	if out.StartedAt.Valid {
		out.StartedAt.Time = out.StartedAt.Time.UTC()
	}
	if out.HeartbeatAt.Valid {
		out.HeartbeatAt.Time = out.HeartbeatAt.Time.UTC()
	}
	if out.ZeroReapAt.Valid {
		out.ZeroReapAt.Time = out.ZeroReapAt.Time.UTC()
	}
	return out, true, nil
}
