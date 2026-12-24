-- Token auction exchange database. PostgreSQL 15 or later.
--
-- This is the exchange's own database, never the system of record. It decides
-- who runs where and at what price, and tells the ledger what to hold, charge
-- and release through auction_ledger_outbox, which bounds what it can ask for:
-- one hold and one release per order, at most one charge per grant (none when
-- a grant's charge rounds to zero), and a charge only for what a settled grant
-- recorded. Losing this database loses the open orders and any instruction the
-- ledger had not applied yet, so it needs durable commits and a standby, and
-- the outbox is drained continuously.
--
-- Every statement is idempotent, so the file can be applied on every start.
-- It is written for a database that has never held an earlier version of it:
-- there are no upgrade statements, and CREATE ... IF NOT EXISTS leaves an
-- object that already exists as it is. From the first production database on,
-- every change to an existing table or index needs its own upgrade statement.
-- docs/design/token-auction.md explains the rules these tables encode.
--
-- What the tables refuse by themselves: an order state the lifecycle model
-- cannot reach; a deadline not after creation or more than 31 days out; a round
-- whose recorded volume is not the smaller of its recorded demand and supply; a
-- grant outside its round's grade and price, or between one account's order and
-- offer; a charge that is not the grant's weighted tokens at its price; a
-- positive charged total on an order none of whose work is done; a settled
-- grant that names no gateway; a second offer of a model by a provider in a
-- grade while the first is not withdrawn; a pause cause on an offer that is not
-- paused; a refused flag on an outbox row that is not an applied hold; a second
-- charge for a grant; any change to an offer's identity, to a settled or lapsed
-- grant, or to an outbox row beyond marking it applied (and a hold refused);
-- and a stored price, peg, index level, order size, order hold, offer capacity,
-- grant size or grant usage above the bound the code checks (pricing.py,
-- lifecycle.py). None of it can be sidestepped with a NULL. A CHECK passes when
-- its condition comes out unknown, which a NULL in one of its columns can
-- cause, and a foreign key is not looked up when one of its own columns is
-- NULL. So a column may be empty only where an empty value means something (no
-- peg, nothing traded, not yet claimed, not yet applied) and every other column
-- is NOT NULL.
--
-- What they leave to the transaction that writes a round, to be tested
-- against the pure model: that an offer enters the round with its free
-- capacity, and not at all when it has none; the one-minute deadline floor
-- (the service's clock and the database's differ by a little); that the book is
-- small enough for the round's totals (fewer than about nine trillion entries a
-- side); that a round's totals are the book's and its grants add up to its
-- volume; that a grant's price is inside both limits and its quantity inside
-- the order's open work and the offer's free capacity; that an order's charged
-- total is the sum of its grants' charges; the amounts of a hold and a release,
-- which the outbox does not check: the order's hold, and what is left of it
-- once the order is final; that the release is written when the order is final;
-- and that a withdrawn offer is not revived.

CREATE SEQUENCE IF NOT EXISTS auction_arrival_seq;

-- One row per tradable grade. A round locks its row FOR NO KEY UPDATE, so one
-- matcher clears a grade at a time. That lock lets new orders and offers in:
-- their foreign key only needs the row to keep its key. FOR UPDATE would make
-- every one of them wait for the round. halted is the kill switch: no new
-- orders and no rounds.
CREATE TABLE IF NOT EXISTS auction_grades (
    grade           text PRIMARY KEY,
    halted          boolean NOT NULL DEFAULT false,
    halted_reason   text NOT NULL DEFAULT '',
    last_cleared_at timestamptz,
    CONSTRAINT auction_grades_reason_only_when_halted CHECK (halted OR halted_reason = '')
);

-- A provider's standing offer of idle capacity. Exactly one of limit_price
-- (fixed) and limit_bps (basis points of the grade index, resolved each round)
-- is set. sequence is arrival priority at a price; a price change takes a new
-- value and so goes to the back of its new level.
-- The exchange pauses an offer itself (status = 'paused', paused_for = 'errors')
-- when the provider answers with overload errors, tells the provider, and only
-- the provider turns it on again; going live clears the cause. 'suspended'
-- keeps its meaning (the exchange's own decision, which the provider cannot
-- lift). Results name the model; reveal_provider opts the provider in to being
-- named too.
-- max_concurrency is the most requests the offer takes on at once and in_flight
-- counts work granted to the offer and not yet settled or lapsed, offered
-- grants as well as claimed ones (capacity is reserved when a round grants it
-- and returned when the grant settles or lapses; each is at most
-- lifecycle.MAX_OFFER_CONCURRENCY). A provider may lower the first below the
-- second: the offer then has nothing free and stays out of rounds until enough
-- of its granted work settles or lapses. A provider has one offer per model in
-- a grade (the index below). Withdrawing ends an offer: the row stays for the
-- grants that name it, its identity never changes (trigger below), and the
-- model can be offered again in a new row. Nothing here stops a withdrawn offer
-- being revived; the service is to refuse that.
CREATE TABLE IF NOT EXISTS auction_offers (
    offer_id        text PRIMARY KEY,
    grade           text NOT NULL REFERENCES auction_grades,
    owner           text NOT NULL,
    provider        text NOT NULL,
    model           text NOT NULL,
    status          text NOT NULL DEFAULT 'paused',
    paused_for      text NOT NULL DEFAULT '',
    limit_price     bigint,
    limit_bps       integer,
    max_concurrency integer NOT NULL,
    in_flight       integer NOT NULL DEFAULT 0,
    reveal_provider boolean NOT NULL DEFAULT false,
    sequence        bigint NOT NULL DEFAULT nextval('auction_arrival_seq'),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT auction_offers_grade_and_owner UNIQUE (offer_id, grade, owner),
    CONSTRAINT auction_offers_status CHECK (status IN ('live', 'paused', 'suspended', 'withdrawn')),
    CONSTRAINT auction_offers_paused_for CHECK (paused_for IN ('', 'errors')),
    CONSTRAINT auction_offers_paused_for_only_when_paused CHECK (status = 'paused' OR paused_for = ''),
    CONSTRAINT auction_offers_one_limit CHECK ((limit_price IS NULL) <> (limit_bps IS NULL)),
    CONSTRAINT auction_offers_limit_in_range CHECK (
        COALESCE(limit_price, limit_bps) > 0
        AND (limit_price IS NULL OR limit_price <= 1000000000000)
        AND (limit_bps IS NULL OR limit_bps <= 1000000)),
    CONSTRAINT auction_offers_capacity CHECK (
        max_concurrency >= 0 AND max_concurrency <= 1000000
        AND in_flight >= 0 AND in_flight <= 1000000)
);

-- An offer's identity never changes: settled grants join to the offer to report
-- the provider and model that ran, and foreign keys tie grants to its grade and
-- owner.
CREATE OR REPLACE FUNCTION auction_offers_refuse_identity_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'an offer''s offer_id, grade, owner, provider and model cannot be changed'
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_offers_identity_does_not_change
    BEFORE UPDATE ON auction_offers
    FOR EACH ROW WHEN (
        NEW.offer_id IS DISTINCT FROM OLD.offer_id
        OR NEW.grade IS DISTINCT FROM OLD.grade
        OR NEW.owner IS DISTINCT FROM OLD.owner
        OR NEW.provider IS DISTINCT FROM OLD.provider
        OR NEW.model IS DISTINCT FROM OLD.model
    )
    EXECUTE FUNCTION auction_offers_refuse_identity_change();

CREATE INDEX IF NOT EXISTS auction_offers_book
    ON auction_offers (grade)
    WHERE status = 'live';

CREATE UNIQUE INDEX IF NOT EXISTS auction_offers_one_per_model
    ON auction_offers (provider, model, grade)
    WHERE status <> 'withdrawn';

-- Provider offer screen: one owner's offers in arrival order across every
-- status, so listing never walks another provider's rows.
CREATE INDEX IF NOT EXISTS auction_offers_by_owner
    ON auction_offers (owner, sequence);

-- A buyer's order: one per batch, of at most lifecycle.MAX_ORDER_REQUESTS
-- requests. limit_price is the ceiling the hold was sized for, at most
-- pricing.MAX_PRICE; the hold is at most pricing.MAX_HOLD_MICRODOLLARS.
-- limit_bps, when set, pegs the order to the grade index (at most
-- pricing.MAX_PERCENT_BPS); its limit in a round is then the lower of the peg
-- and the ceiling, so a rising index cannot take an order past what it
-- funded. deadline is after created_at and at most 31 days after it
-- (lifecycle.MAX_ORDER_DEADLINE_SECONDS); the one-minute floor
-- (lifecycle.MIN_ORDER_DEADLINE_SECONDS) is left to the service, whose clock
-- and the database's differ by a little. The quantity columns always account
-- for every unit: open (in the book), granted (matched to a provider), done
-- (delivered), and the rest closed unfilled. charged can never pass the hold
-- taken at entry, and is nothing until some of the order's work is done.
-- api_key_hash is the hash of the API key that placed the order (its store id,
-- not its lookup hash), or '' when none was given. No matching rule reads it; the
-- ledger worker holds an order whose hold is named key-hold:<order_id> against
-- that key's limits, and the gateway can cancel an order only for this key.
CREATE TABLE IF NOT EXISTS auction_orders (
    order_id             text PRIMARY KEY,
    grade                text NOT NULL REFERENCES auction_grades,
    owner                text NOT NULL,
    batch_id             text NOT NULL,
    api_key_hash         text NOT NULL DEFAULT '',
    status               text NOT NULL DEFAULT 'pending_new',
    limit_price          bigint NOT NULL,
    limit_bps            integer,
    deadline             timestamptz NOT NULL,
    on_deadline          text NOT NULL DEFAULT 'spot',
    quantity             integer NOT NULL,
    open_quantity        integer NOT NULL,
    granted_quantity     integer NOT NULL DEFAULT 0,
    done_quantity        integer NOT NULL DEFAULT 0,
    hold_microdollars    bigint NOT NULL,
    charged_microdollars bigint NOT NULL DEFAULT 0,
    sequence             bigint NOT NULL DEFAULT nextval('auction_arrival_seq'),
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    -- Pool Instant: true for an order placed with "finish_within": "instant".
    -- Such an order does not wait for the minute's round: the next solo step
    -- in its grade matches it, or it runs at the ordinary price. So the
    -- Instant price floor leaves Instant orders out of the bids it counts as
    -- waiting, and a solo step matches the Instant orders open in its grade
    -- together (book.fill_instant). The column came after the table: a book
    -- made before it gains it in book.apply_schema, before this file runs,
    -- and works without it until then (book._has_instant_column).
    instant              boolean NOT NULL DEFAULT false,
    CONSTRAINT auction_orders_one_per_batch UNIQUE (batch_id),
    CONSTRAINT auction_orders_grade_and_owner UNIQUE (order_id, grade, owner),
    CONSTRAINT auction_orders_status CHECK (status IN (
        'pending_new', 'new', 'partially_filled', 'filled', 'canceled', 'expired', 'rejected')),
    CONSTRAINT auction_orders_on_deadline CHECK (on_deadline IN ('cancel', 'spot')),
    CONSTRAINT auction_orders_deadline_in_range CHECK (
        deadline > created_at AND deadline - created_at <= interval '31 days'),
    CONSTRAINT auction_orders_limit_in_range CHECK (
        limit_price > 0 AND limit_price <= 1000000000000
        AND (limit_bps IS NULL OR (limit_bps > 0 AND limit_bps <= 1000000))),
    CONSTRAINT auction_orders_quantities CHECK (
        quantity > 0 AND quantity <= 1000000
        AND open_quantity >= 0 AND granted_quantity >= 0 AND done_quantity >= 0
        AND open_quantity + granted_quantity + done_quantity <= quantity),
    CONSTRAINT auction_orders_status_matches_quantities CHECK (CASE status
        WHEN 'pending_new' THEN open_quantity = quantity
        WHEN 'new' THEN open_quantity = quantity
        WHEN 'partially_filled' THEN open_quantity > 0 AND open_quantity < quantity
            AND open_quantity + granted_quantity + done_quantity = quantity
        WHEN 'filled' THEN open_quantity = 0 AND granted_quantity + done_quantity = quantity
        WHEN 'rejected' THEN open_quantity = 0 AND granted_quantity = 0 AND done_quantity = 0
        ELSE open_quantity = 0 END),
    CONSTRAINT auction_orders_charge_within_hold CHECK (
        charged_microdollars >= 0 AND charged_microdollars <= hold_microdollars),
    CONSTRAINT auction_orders_charge_needs_delivery CHECK (
        done_quantity > 0 OR charged_microdollars = 0),
    CONSTRAINT auction_orders_hold_in_range CHECK (hold_microdollars <= 1000000000000000)
);

-- The book a round reads, and the expiry sweep: orders with open work only, so
-- both stay proportional to open work however much history accumulates. A
-- round expires what is past its deadline before it reads the book. A filled
-- order past its deadline needs no sweep: its work is granted, and if any of
-- it comes back the order has open work again and the next round expires it
-- before anything can match.
CREATE INDEX IF NOT EXISTS auction_orders_book
    ON auction_orders (grade, deadline)
    WHERE status IN ('new', 'partially_filled');

-- The best bid waiting in a grade, for Pool Instant's price floor
-- (book._read_waiting_bids): the open book by price, highest first. The read
-- names this predicate literally, so that a generic plan can use the index.
-- limit_price > 0 always holds (auction_orders_limit_in_range); it is here so
-- that only that read, which says it too, can use this index, and the book's
-- other reads of open orders keep auction_orders_book.
CREATE INDEX IF NOT EXISTS auction_orders_open_by_grade_price
    ON auction_orders (grade, limit_price DESC)
    WHERE status IN ('new', 'partially_filled') AND limit_price > 0;

-- The Instant orders open in a grade, for the solo step that matches them
-- together (book._lock_instant_group), in the order it locks them.
CREATE INDEX IF NOT EXISTS auction_orders_instant_open
    ON auction_orders (grade, order_id)
    WHERE instant AND status IN ('new', 'partially_filled');

-- Orders whose hold has no answer yet, for the minute's count of what rests.
-- The other resting orders are in auction_orders_book.
CREATE INDEX IF NOT EXISTS auction_orders_pending
    ON auction_orders (grade)
    WHERE status = 'pending_new';

-- Buyer orders screen: one owner's orders newest first, with order_id
-- breaking creation-time ties for keyset paging.
CREATE INDEX IF NOT EXISTS auction_orders_by_owner
    ON auction_orders (owner, created_at DESC, order_id DESC);

-- The same screen's Open choice, and GET /v1/pool/orders?status=open: one
-- owner's orders that can still be filled (lifecycle.OPEN_ORDER_STATUSES),
-- newest first. Partial, so a long history of finished orders is never read
-- to find a few open ones. views.list_orders writes this set out in its query
-- instead of binding it, so that every plan, generic ones included, can prove
-- the query matches this predicate.
CREATE INDEX IF NOT EXISTS auction_orders_open_by_owner
    ON auction_orders (owner, created_at DESC, order_id DESC)
    WHERE status IN ('new', 'partially_filled', 'pending_new');

-- One row per round per grade: the tape. price is NULL when nothing traded.
-- index_level is the index value the round's pegged limits were resolved at
-- (at most pricing.MAX_INDEX_LEVEL), NULL when the index had not published
-- and only fixed limits took part.
-- At the price, the volume is all the willing demand or all the willing supply,
-- whichever is smaller: anything less would have traded. The totals are bigint:
-- a book's demand is a sum over orders and can pass what one order may hold.
CREATE TABLE IF NOT EXISTS auction_clears (
    clear_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    grade           text NOT NULL REFERENCES auction_grades,
    cleared_at      timestamptz NOT NULL,
    index_level     bigint,
    price           bigint,
    volume          bigint NOT NULL DEFAULT 0,
    demand_at_price bigint NOT NULL DEFAULT 0,
    supply_at_price bigint NOT NULL DEFAULT 0,
    CONSTRAINT auction_clears_one_per_round UNIQUE (grade, cleared_at),
    CONSTRAINT auction_clears_price_of_round UNIQUE (clear_id, grade, price),
    CONSTRAINT auction_clears_index_in_range CHECK (index_level > 0 AND index_level <= 1000000000000),
    CONSTRAINT auction_clears_price_in_range CHECK (price <= 1000000000000),
    CONSTRAINT auction_clears_price_with_volume CHECK (CASE
        WHEN price IS NULL THEN volume = 0 AND demand_at_price = 0 AND supply_at_price = 0
        ELSE price > 0 AND volume > 0 AND volume = LEAST(demand_at_price, supply_at_price) END)
);

-- A fill waiting to be run. Gateways claim grants with FOR UPDATE SKIP LOCKED
-- under a lease; a settled grant records what was delivered and charged and
-- names the gateway that ran it, while a lapsed one may never have been
-- claimed. A grant carries its round's grade and price and both parties,
-- each by foreign key, so the table refuses a grant across grades, at any
-- price but the round's, or between one account's order and offer. Its
-- quantity is some of one order's requests on one offer, so at most what
-- either may hold (lifecycle.MAX_ORDER_REQUESTS,
-- lifecycle.MAX_OFFER_CONCURRENCY). The charge is the grant's weighted
-- tokens at that price to the nearest microdollar, half up, as
-- pricing.usage_cost_microdollars computes it; numeric keeps the product
-- exact, and the bound on weighted_tokens (pricing.MAX_WEIGHTED_TOKENS)
-- keeps the charge inside bigint.
CREATE TABLE IF NOT EXISTS auction_grants (
    grant_id             text PRIMARY KEY,
    clear_id             bigint NOT NULL,
    grade                text NOT NULL,
    order_id             text NOT NULL,
    buyer                text NOT NULL,
    offer_id             text NOT NULL,
    seller               text NOT NULL,
    quantity             integer NOT NULL,
    price                bigint NOT NULL,
    status               text NOT NULL DEFAULT 'offered',
    claimed_by           text,
    lease_expires_at     timestamptz,
    delivered_quantity   integer NOT NULL DEFAULT 0,
    weighted_tokens      bigint NOT NULL DEFAULT 0,
    charged_microdollars bigint NOT NULL DEFAULT 0,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT auction_grants_at_the_rounds_price
        FOREIGN KEY (clear_id, grade, price) REFERENCES auction_clears (clear_id, grade, price),
    CONSTRAINT auction_grants_for_the_buyers_order
        FOREIGN KEY (order_id, grade, buyer) REFERENCES auction_orders (order_id, grade, owner),
    CONSTRAINT auction_grants_from_the_sellers_offer
        FOREIGN KEY (offer_id, grade, seller) REFERENCES auction_offers (offer_id, grade, owner),
    CONSTRAINT auction_grants_charge_of_grant UNIQUE (grant_id, order_id, charged_microdollars),
    CONSTRAINT auction_grants_two_parties CHECK (buyer <> seller),
    CONSTRAINT auction_grants_status CHECK (status IN ('offered', 'claimed', 'settled', 'lapsed')),
    CONSTRAINT auction_grants_positive CHECK (quantity > 0 AND quantity <= 1000000 AND price > 0),
    CONSTRAINT auction_grants_lease_only_when_claimed CHECK (CASE status
        WHEN 'offered' THEN claimed_by IS NULL AND lease_expires_at IS NULL
        WHEN 'claimed' THEN claimed_by IS NOT NULL AND lease_expires_at IS NOT NULL
        WHEN 'settled' THEN claimed_by IS NOT NULL AND lease_expires_at IS NULL
        ELSE lease_expires_at IS NULL END),
    CONSTRAINT auction_grants_delivery CHECK (
        delivered_quantity >= 0 AND delivered_quantity <= quantity
        AND weighted_tokens >= 0 AND weighted_tokens <= 1000000000000000
        AND charged_microdollars >= 0),
    CONSTRAINT auction_grants_results_only_when_settled CHECK (
        status = 'settled'
        OR (delivered_quantity = 0 AND weighted_tokens = 0 AND charged_microdollars = 0)),
    CONSTRAINT auction_grants_settled_charge_needs_delivery CHECK (
        delivered_quantity > 0 OR (weighted_tokens = 0 AND charged_microdollars = 0)),
    CONSTRAINT auction_grants_settled_charge_tokens_at_price CHECK (
        charged_microdollars = div(weighted_tokens::numeric * price + 500000000, 1000000000))
);

-- A settled or lapsed grant is final. Nothing about it changes afterwards, so
-- a charge always matches the row that justified it.
CREATE OR REPLACE FUNCTION auction_grants_refuse_change_when_final() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'a settled or lapsed grant cannot be changed' USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_grants_final_rows_do_not_change
    BEFORE UPDATE OR DELETE ON auction_grants
    FOR EACH ROW WHEN (OLD.status IN ('settled', 'lapsed'))
    EXECUTE FUNCTION auction_grants_refuse_change_when_final();

CREATE INDEX IF NOT EXISTS auction_grants_to_claim
    ON auction_grants (created_at, grant_id)
    WHERE status = 'offered';

-- Offered grants by grade for grade-filtered claims, so a claim in one grade
-- never walks another grade's grants or claimed, settled, or lapsed history.
CREATE INDEX IF NOT EXISTS auction_grants_to_claim_by_grade
    ON auction_grants (grade, created_at, grant_id)
    WHERE status = 'offered';

-- Per-order grant history in creation order. Defined before the matching
-- partial index auction_grants_offered_by_order (just as
-- auction_ledger_outbox_by_order precedes auction_ledger_outbox_pending_by_order)
-- so PostgreSQL prefers the partial index even when every row in the table is
-- offered and both indexes have identical size.
CREATE INDEX IF NOT EXISTS auction_grants_by_order
    ON auction_grants (order_id, created_at, grant_id);

-- Offered grants by order for per-order claims and ready-order discovery,
-- so neither walks claimed, settled, or lapsed grant history.
CREATE INDEX IF NOT EXISTS auction_grants_offered_by_order
    ON auction_grants (order_id, created_at, grant_id)
    WHERE status = 'offered';

CREATE INDEX IF NOT EXISTS auction_grants_leases
    ON auction_grants (lease_expires_at)
    WHERE status = 'claimed';

-- Claimed grants by grade and lease expiry for grade-filtered lapse sweeps and
-- remaining-work probes, so neither walks another grade's leases or offered,
-- settled, or lapsed grant history.
CREATE INDEX IF NOT EXISTS auction_grants_leases_by_grade
    ON auction_grants (grade, lease_expires_at)
    WHERE status = 'claimed';

-- Unfinished grants in grant_id order for the lapse sweep, so it never walks
-- settled or lapsed grant history.
CREATE INDEX IF NOT EXISTS auction_grants_unfinished
    ON auction_grants (grant_id)
    WHERE status IN ('offered', 'claimed');

-- Provider fills screen: one seller's grants newest first, with grant_id
-- breaking creation-time ties for keyset paging.
CREATE INDEX IF NOT EXISTS auction_grants_by_seller
    ON auction_grants (seller, created_at DESC, grant_id DESC);

-- Provider fills screen filtered to one of the seller's offers, newest first.
CREATE INDEX IF NOT EXISTS auction_grants_by_seller_offer
    ON auction_grants (seller, offer_id, created_at DESC, grant_id DESC);

-- Provider daily earnings rollup: one seller's settled grants by settle time,
-- so daily sums never walk offered, claimed or lapsed grants.
CREATE INDEX IF NOT EXISTS auction_grants_by_seller_settled
    ON auction_grants (seller, updated_at DESC)
    WHERE status = 'settled';

-- Instructions for the ledger, each applied once by its idempotency key. The
-- table allows one hold and one release per order and at most one charge per
-- grant (none when a grant's charge rounds to zero). A charge names its
-- grant's order and carries exactly the amount that grant recorded, so only a
-- settled grant with delivered work can be charged. A row is never deleted
-- and changes once at most, when it is marked applied (and for a hold,
-- optionally marked refused at the same time), so a grant cannot be charged
-- again under another key. A charge always splits exactly into provider
-- earnings and the exchange fee. Left to the transaction: the amounts of a
-- hold and a release (the order's hold, and what is left of it), and that the
-- one release is written when the order is final: rejected, or ended or filled
-- with none of its work still granted. It is written for every final order, so
-- the rule has no exceptions. Left to the worker that applies the rows: one
-- order's instructions in the order they were written, so a release never runs
-- ahead of its hold or of a charge. applied_at records that the ledger gave
-- its final answer. A refused hold is recorded on its row (refused = true);
-- the order becomes rejected only if it was still pending and stays canceled
-- if it was canceled meanwhile. Where the hold was refused the release moves
-- no money, and where a hold lands after a cancel the release returns it.
CREATE TABLE IF NOT EXISTS auction_ledger_outbox (
    outbox_id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind                  text NOT NULL,
    order_id              text NOT NULL REFERENCES auction_orders,
    grant_id              text,
    amount_microdollars   bigint NOT NULL,
    provider_microdollars bigint NOT NULL DEFAULT 0,
    fee_microdollars      bigint NOT NULL DEFAULT 0,
    idempotency_key       text NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now(),
    applied_at            timestamptz,
    refused               boolean NOT NULL DEFAULT false,
    CONSTRAINT auction_ledger_outbox_once UNIQUE (idempotency_key),
    CONSTRAINT auction_ledger_outbox_charges_what_the_grant_recorded
        FOREIGN KEY (grant_id, order_id, amount_microdollars)
        REFERENCES auction_grants (grant_id, order_id, charged_microdollars),
    CONSTRAINT auction_ledger_outbox_kind CHECK (kind IN ('hold', 'charge', 'release')),
    CONSTRAINT auction_ledger_outbox_charge_moves_money CHECK (kind <> 'charge' OR amount_microdollars > 0),
    CONSTRAINT auction_ledger_outbox_charge_names_grant CHECK ((kind = 'charge') = (grant_id IS NOT NULL)),
    CONSTRAINT auction_ledger_outbox_amounts CHECK (
        amount_microdollars >= 0 AND provider_microdollars >= 0 AND fee_microdollars >= 0),
    CONSTRAINT auction_ledger_outbox_charge_splits_exactly CHECK (CASE kind
        WHEN 'charge' THEN provider_microdollars + fee_microdollars = amount_microdollars
        ELSE provider_microdollars = 0 AND fee_microdollars = 0 END),
    CONSTRAINT auction_ledger_outbox_refused_only_on_applied_hold CHECK (
        NOT refused OR (kind = 'hold' AND applied_at IS NOT NULL))
);

CREATE OR REPLACE FUNCTION auction_ledger_outbox_refuse_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.applied_at IS NULL AND NEW.applied_at IS NOT NULL
            AND to_jsonb(NEW) - ARRAY['applied_at', 'refused']
                = to_jsonb(OLD) - ARRAY['applied_at', 'refused'] THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'a ledger instruction can only be marked applied, once'
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_ledger_outbox_only_marked_applied
    BEFORE UPDATE OR DELETE ON auction_ledger_outbox
    FOR EACH ROW EXECUTE FUNCTION auction_ledger_outbox_refuse_change();

CREATE OR REPLACE TRIGGER auction_ledger_outbox_never_emptied
    BEFORE TRUNCATE ON auction_ledger_outbox
    FOR EACH STATEMENT EXECUTE FUNCTION auction_ledger_outbox_refuse_change();

-- A release is named after its order's hold (book._RELEASE_NAME_SQL): an
-- order held against its key (key-hold:<order_id>) is released as
-- key-release:<order_id>. A book that predates key holds names every release
-- release:<order_id>; refusing that name for a keyed order makes such a book
-- fail its cancel or expiry loudly, rather than write a release that a worker
-- predating key holds would apply without closing the key side.
CREATE OR REPLACE FUNCTION auction_ledger_outbox_release_names_its_hold() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.idempotency_key = 'release:' || NEW.order_id AND EXISTS (
        SELECT 1 FROM auction_ledger_outbox h
        WHERE h.idempotency_key = 'key-hold:' || NEW.order_id
    ) THEN
        RAISE EXCEPTION 'an order held against its key is released as key-release:<order_id>'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER auction_ledger_outbox_release_names_its_hold
    BEFORE INSERT ON auction_ledger_outbox
    FOR EACH ROW WHEN (NEW.kind = 'release')
    EXECUTE FUNCTION auction_ledger_outbox_release_names_its_hold();

CREATE UNIQUE INDEX IF NOT EXISTS auction_ledger_outbox_one_charge_per_grant
    ON auction_ledger_outbox (grant_id)
    WHERE kind = 'charge';

CREATE UNIQUE INDEX IF NOT EXISTS auction_ledger_outbox_one_hold_one_release
    ON auction_ledger_outbox (order_id, kind)
    WHERE kind <> 'charge';

CREATE INDEX IF NOT EXISTS auction_ledger_outbox_pending
    ON auction_ledger_outbox (outbox_id)
    WHERE applied_at IS NULL;

-- Per-order outbox history.
CREATE INDEX IF NOT EXISTS auction_ledger_outbox_by_order
    ON auction_ledger_outbox (order_id, outbox_id);

-- Per-order pending reads and earlier-pending checks, so neither walks
-- applied instructions on a large order.
CREATE INDEX IF NOT EXISTS auction_ledger_outbox_pending_by_order
    ON auction_ledger_outbox (order_id, outbox_id)
    WHERE applied_at IS NULL;

-- The audit trail: every order, offer, round and grant event, in order.
-- Rows are never changed or removed; the trigger below refuses.
CREATE TABLE IF NOT EXISTS auction_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at       timestamptz NOT NULL DEFAULT now(),
    kind     text NOT NULL,
    grade    text NOT NULL,
    order_id text,
    offer_id text,
    clear_id bigint,
    grant_id text,
    detail   jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS auction_events_by_order
    ON auction_events (order_id, event_id)
    WHERE order_id IS NOT NULL;

-- Scheduled clears only. An Instant fill also writes auction_clears, but
-- its pay-as-bid price is not the minute auction's clearing price.
CREATE INDEX IF NOT EXISTS auction_events_minute_tape
    ON auction_events (grade, at DESC) INCLUDE (clear_id)
    WHERE kind = 'round_cleared' AND NOT (detail ? 'solo');

-- Seek the last match without walking every empty minute of a quiet book.
-- Older events without a volume field are checked against auction_clears.
CREATE INDEX IF NOT EXISTS auction_events_matched_minute
    ON auction_events (grade, at DESC) INCLUDE (clear_id)
    WHERE kind = 'round_cleared' AND NOT (detail ? 'solo') AND NOT (detail @> '{"volume":0}');

CREATE OR REPLACE FUNCTION auction_events_refuse_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'auction_events is append-only' USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_events_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON auction_events
    FOR EACH STATEMENT EXECUTE FUNCTION auction_events_refuse_change();

-- This exchange database's identity. The credit ledger remembers event ids for
-- ever, while grant ids are built from a sequence inside this database; naming
-- the database in every ledger event id keeps a freshly created exchange
-- database from colliding with an earlier one's payments or holds. One row
-- only, filled on first apply and never changed or removed afterwards.
CREATE TABLE IF NOT EXISTS auction_book_identity (
    singleton  boolean PRIMARY KEY DEFAULT true,
    book_id    text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT auction_book_identity_singleton CHECK (singleton),
    CONSTRAINT auction_book_identity_book_id CHECK (book_id ~ '^[0-9a-f]{12}$')
);

INSERT INTO auction_book_identity (book_id)
VALUES (left(replace(gen_random_uuid()::text, '-', ''), 12))
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION auction_book_identity_refuse_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'auction_book_identity cannot be changed' USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_book_identity_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON auction_book_identity
    FOR EACH STATEMENT EXECUTE FUNCTION auction_book_identity_refuse_change();

-- ---------------------------------------------------------------------------
-- Tables of the gateway routes (routes/internal/auction.py). The book never
-- reads or writes them, and nothing below changes a row of a book table.
-- ---------------------------------------------------------------------------

-- One row per order whose registration through orders/register has been
-- claimed as created. Inserting with ON CONFLICT DO NOTHING RETURNING decides
-- created once per order, also when two identical registrations race and when
-- a call died after placing the order and before answering.
CREATE TABLE IF NOT EXISTS auction_order_registrations (
    order_id      text PRIMARY KEY REFERENCES auction_orders (order_id),
    registered_at timestamptz NOT NULL DEFAULT now()
);

-- The three token counts a gateway reported when it settled a grant. The book
-- keeps only their weighted total; the buyer's usage record needs the counts.
-- grants/settle writes a row inside the settlement transaction when the book
-- accepts the settlement, so at most one row exists per grant and a refused
-- settlement rolls back without leaving a row.
CREATE TABLE IF NOT EXISTS auction_grant_usage (
    grant_id        text PRIMARY KEY REFERENCES auction_grants (grant_id),
    weighted_tokens bigint NOT NULL,
    input_tokens    bigint NOT NULL,
    output_tokens   bigint NOT NULL,
    cached_tokens   bigint NOT NULL,
    recorded_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT auction_grant_usage_counts CHECK (
        input_tokens >= 0 AND output_tokens >= 0 AND cached_tokens >= 0
        AND weighted_tokens = cached_tokens + input_tokens * 10 + output_tokens * 40
        AND weighted_tokens <= 1000000000000000
    )
);

-- One row for every request a gateway says a provider failed
-- (grants/overload). resume_event_id is the newest 'offer_resumed' event of
-- the offer when the report arrived (0: never resumed), so that turning an
-- offer back on starts its count again. counted says whether the report
-- counted toward pausing the offer when it arrived (the offer was live and
-- either the status was in the counted set or the detail began with
-- 'provider_account:'). provider_account is true whenever the detail began
-- with 'provider_account:', whether or not the report was counted.
CREATE TABLE IF NOT EXISTS auction_overload_reports (
    report_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    offer_id        text NOT NULL REFERENCES auction_offers (offer_id),
    grant_id        text NOT NULL REFERENCES auction_grants (grant_id),
    gateway_id      text NOT NULL,
    status_code     integer NOT NULL,
    counted         boolean NOT NULL,
    provider_account boolean NOT NULL DEFAULT false,
    detail          text NOT NULL DEFAULT '',
    resume_event_id bigint NOT NULL DEFAULT 0,
    reported_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT auction_overload_reports_status CHECK (status_code BETWEEN 100 AND 599),
    CONSTRAINT auction_overload_reports_detail CHECK (char_length(detail) <= 200),
    CONSTRAINT auction_overload_reports_resume CHECK (resume_event_id >= 0)
);

-- Counting an offer's recent reports since it was last turned on.
CREATE INDEX IF NOT EXISTS auction_overload_reports_by_offer
    ON auction_overload_reports (offer_id, resume_event_id, reported_at);

-- One row each time the reports paused an offer: at most one for each period
-- the offer was live, which is what makes the provider's email go out once.
-- account_reports is how many of the counted reports of the window were
-- provider-account reports when the offer was paused.
-- announce_claimed_at and announce_claim_token record when a request last took
-- the job of sending this pause's email and which attempt owns the claim; both
-- are emptied when that attempt finishes or fails, and a claim older than five
-- minutes is free again, so that a process that died while sending does not
-- lose the email. announce_attempted_at records when an attempt to send was
-- last begun; it is kept when the claim is released so repeated failures do
-- not starve newer pauses in the sweep. emailed_at is when the email went out
-- to everyone on the list, or when it was established that the provider has
-- nobody to write to (recipients 0). recipients is how many people the email
-- went to.
CREATE TABLE IF NOT EXISTS auction_overload_pauses (
    pause_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    offer_id         text NOT NULL REFERENCES auction_offers (offer_id),
    resume_event_id  bigint NOT NULL,
    report_count     integer NOT NULL,
    account_reports  integer NOT NULL DEFAULT 0,
    window_seconds   integer NOT NULL,
    status_codes     text NOT NULL,
    last_status_code integer NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    emailed_at       timestamptz,
    cooldown_until   timestamptz,
    announce_claimed_at timestamptz,
    announce_claim_token text,
    announce_attempted_at timestamptz,
    recipients       integer,
    CONSTRAINT auction_overload_pauses_once_per_live_period UNIQUE (offer_id, resume_event_id),
    CONSTRAINT auction_overload_pauses_counts CHECK (
        report_count >= 1 AND window_seconds >= 1 AND resume_event_id >= 0
        AND account_reports BETWEEN 0 AND report_count
        AND last_status_code BETWEEN 100 AND 599
        AND (recipients IS NULL OR recipients >= 0)
    )
);

-- Unsent pauses by creation time for the announce sweep and the tick job's
-- pending count, so neither walks pauses whose email has already gone out.
-- A new object, so in the header's terms: applying this file again to a
-- database that already holds the table creates the index, and an index of
-- this name that already exists is left as it is. The columns of the tables
-- above are the other case: a database that held an earlier version of one
-- of these tables would not get a column added since.
CREATE INDEX IF NOT EXISTS auction_overload_pauses_unsent
    ON auction_overload_pauses (created_at)
    WHERE emailed_at IS NULL;

-- Timed pauses only. A NULL deadline is a legacy hold, never auto-resumed.
CREATE INDEX IF NOT EXISTS auction_pool_cooldown_until
    ON auction_overload_pauses (cooldown_until)
    WHERE cooldown_until IS NOT NULL;

-- One row for each person the email of a pause went to, so a partial send
-- tries only the remaining people again and never writes to anyone twice.
-- Holds the user's id, never an address.
CREATE TABLE IF NOT EXISTS auction_overload_pause_emails (
    pause_id bigint NOT NULL REFERENCES auction_overload_pauses (pause_id),
    user_id  text NOT NULL,
    sent_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (pause_id, user_id)
);

-- Finding the newest time an offer was turned back on without reading the
-- whole audit trail.
CREATE INDEX IF NOT EXISTS auction_events_offer_resumed
    ON auction_events (offer_id, event_id)
    WHERE kind = 'offer_resumed';

-- ---------------------------------------------------------------------------
-- The fence against a database put back to an earlier moment. The credit
-- ledger does not go back with it, so a book that simply carried on would
-- clear, charge and release again what the ledger has already settled.
-- ---------------------------------------------------------------------------

-- One row. mark only grows: every run of the round job raises it by one and
-- then writes the new value to the credit store under this database's book_id.
-- A book whose mark is below the one in the credit store has lost history, and
-- the run that finds it so stops the book.
-- verified_at is when a run of the round job last found the book not behind
-- and recorded its mark in the credit store; empty until the first one, and
-- emptied when a stop is cleared. Orders are registered and grants claimed only
-- while it is recent, so a book that has just been put back takes neither
-- before a run has looked at it.
-- stopped_at, stop_reason and stop_ledger_mark are set together while the book
-- is stopped: 'restored' when a run found the book behind, 'operator' when a
-- person stopped it. stop_ledger_mark is the mark in the credit store at the
-- time, which the command that clears the stop has to name. The row is never
-- removed and its mark never goes down (triggers below).
CREATE TABLE IF NOT EXISTS auction_fence (
    singleton        boolean PRIMARY KEY DEFAULT true,
    mark             bigint NOT NULL DEFAULT 0,
    verified_at      timestamptz,
    stopped_at       timestamptz,
    stop_reason      text NOT NULL DEFAULT '',
    stop_ledger_mark bigint,
    CONSTRAINT auction_fence_singleton CHECK (singleton),
    CONSTRAINT auction_fence_mark CHECK (mark >= 0),
    CONSTRAINT auction_fence_stop_reason CHECK (stop_reason IN ('', 'restored', 'operator')),
    CONSTRAINT auction_fence_stop_is_whole CHECK (CASE
        WHEN stopped_at IS NULL THEN stop_reason = '' AND stop_ledger_mark IS NULL
        ELSE stop_reason <> '' AND stop_ledger_mark IS NOT NULL END)
);

INSERT INTO auction_fence (singleton) VALUES (true)
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION auction_fence_refuse_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the fence row is never removed and its mark never goes down'
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER auction_fence_mark_never_goes_down
    BEFORE UPDATE ON auction_fence
    FOR EACH ROW WHEN (NEW.mark < OLD.mark)
    EXECUTE FUNCTION auction_fence_refuse_change();

CREATE OR REPLACE TRIGGER auction_fence_never_removed
    BEFORE DELETE OR TRUNCATE ON auction_fence
    FOR EACH STATEMENT EXECUTE FUNCTION auction_fence_refuse_change();
