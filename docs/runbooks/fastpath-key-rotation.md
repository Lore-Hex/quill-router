# Rotating the fast path's envelope key

Each admission's envelope is sealed with the fleet's key. A node verifies an
envelope with that key or any key it accepts beside it
(`docs/design/fast-admission-production-rollout.md`, W6). A node reads its
keys from Secret Manager when it starts, each from a version pinned by its
number, never `latest`, so every node and every restart reads the same key.

## The flags

- `-key-secret projects/P/secrets/S/versions/N`: the key the node seals
  with.
- `-accept-key-secrets projects/P/secrets/S/versions/M,projects/P/secrets/S/versions/K`:
  the keys it also verifies with, as comma-separated full pinned secret version
  resource names (each with a positive integer version number, never `latest` or
  a bare version number such as `.../versions/M,K`; a single key needs no
  comma). It needs `-key-secret`.
- `-key FILE`: development only. It takes no accepted keys.

A key is the secret version's raw bytes, at least 32 of them. The node's
identity needs `roles/secretmanager.secretAccessor` on the secret.

## The rule: a key stays accepted until 55 hours, a passing census and no pack left

A key may be retired only when **all** of the following hold
(`docs/design/fast-admission-terminals.md`, sections 4.1 and 4.3):

1. **55 hours have passed** since the last node sealing with that key stopped.
   A hold sealed with a key lives up to 2 hours 20 minutes, and the enclave's
   queue retries its settle for up to about 52 hours
   (`docs/design/fast-admission-terminals.md`, section 4.3), so
   an envelope sealed with a key can come back that long after the last sealer
   stopped.
2. **The lease census passed** with `T` equal to the time the last node sealing
   with that key stopped: an applied `fastpathctl lease-census -t "$T" -yes`
   run exited `0` (after the final `fastpathctl lease-id-backfill -yes` has
   exited `0`; see `docs/runbooks/fastpath-deploy.md`, "Backfilling `lease_id`
   and running the lease census"). Because the enclave settlement-outbox bucket
   replays parked settles with no age limit, time alone is not enough: no open
   leased row, marked or not, may have been admitted before the key last
   sealed. A dry run without `-yes` or a run exiting `3` does not satisfy this
   condition.
3. **The work of every settle decided before the census passed is done**, once the
   auditors run with `-write-settles`. The auditor opens the envelope on the row of
   every settle it works, also of one that is settled already, which the census
   passes. Take the time the census passed as the day's end in the two steps of
   `docs/design/fast-admission-terminals.md`, section 8, step 7, that close a day
   off: the `auditor` subscription's `oldest_unacked_message_age` was once less than
   the time since, and then no open or draining lease has a row in `tr_lease_drain`
   from before it whose authorization is in none of the lease's packs. Every such
   settle is then in a pack. List the packs that are not done, by their index:

   ```bash
   gcloud spanner databases execute-sql $DATABASE \
     --instance=$INSTANCE --project=$PROJECT --priority=low --timeout=10s \
     --sql="SELECT workspace_id, lease_id, commit_version FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} WHERE work_done_at IS NULL LIMIT 1000"
   ```

   A list of 1,000 is cut short: the pending work is behind, so make it again until
   it has fewer. List them again five minutes later, as whole. The condition holds
   once no pack of the first whole list is in a later whole one. A pack that stays
   pages as `pending_work_overdue` (`fastpath-alerts.md`).

Keep, for each key, the UTC RFC 3339 time `T` (ending in uppercase `Z`) when the
last node sealing with it stopped. Every deploy below, a rollback included, accepts every key that has
not yet met **all** the conditions (its 55 hours have not passed, an
applied census with its `T` has not yet exited `0`, or a pack of before that has
work pending).

## A rotation is three deploys

`OLD` is the key in use and `NEW` the one replacing it. `EARLIER` are every key
from rotations before, if any, that has not met all of them yet, with `T` equal to
when that key last sealed.

1. Add NEW, 32 random bytes, without writing them to a file:

   ```bash
   head -c 32 /dev/urandom | gcloud secrets versions add S --data-file=-
   ```

2. Prepare: deploy every node with `-key-secret OLD -accept-key-secrets
   NEW,EARLIER`. Wait until the deploy has replaced every node, so no node
   refuses NEW.
3. Switch: deploy every node with `-key-secret NEW -accept-key-secrets
   OLD,EARLIER`. Wait until the deploy has replaced every node, and note the
   UTC RFC 3339 time (ending in uppercase `Z`) when the last node sealing with
   `OLD` stopped: `OLD`'s 55 hours start then, and that timestamp is `OLD`'s `T`
   for the census.
4. Retire: once a key's 55 hours have passed, an applied
   `fastpathctl lease-census -t "$T" -yes` pass with `T` equal to when the last
   node sealing with that key stopped has exited `0` (see
   `docs/runbooks/fastpath-deploy.md`), **and** every pack pending then is done,
   deploy every node without that key in
   `-accept-key-secrets` (keeping every other unretired key in `EARLIER`). Once
   that deploy has replaced every node, disable its version. Destroy a version
   only when no deploy would name it again.

## The key that signs settle tickets

A router signs the ticket of each `async-v1` settle with a key of its own
(`TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE`, `_KID`, `_ISSUER`), and verifies a ticket
by that key and by those that `TR_ASYNC_SETTLE_TICKET_PUBLIC_KEYS` lists, as
`{"<kid>":"<issuer>~<base64url key>"}`, the same text as the gateway's setting of that
name (`docs/design/fast-admission-terminals.md`, section 5.1). To rotate it:

1. List the next key in that setting of every gateway and every router, and wait
   until each runs with it.
2. Have the routers sign by the next key, and in the same change list the one it
   replaces. Note the UTC time when the last router that signs by the old key stopped.
3. Take the old key out of both lists, not sooner than 55 hours after that time.

Nothing in the code keeps the 55 hours: a router takes a key for as long as it is
listed, and refuses its tickets with a 401 from then on.

## Rolling back

A rollback keeps the rules. Its nodes accept every key that has not yet met
all the retirement conditions (55 hours since it last sealed, a passing applied
census and no pack of before it pending, with `T` equal to when it last sealed). And no node seals with a key
until every node accepts it, which is why a rotation prepares before it
switches.

- Rolling back the switch while every node still accepts `OLD` (before `OLD` is
  retired, because it has not met every condition, or has and is not yet
  deployed out) is one deploy: `-key-secret OLD
  -accept-key-secrets NEW,EARLIER` (including every still-unretired `EARLIER`
  key). `NEW`, having sealed, stays accepted until it meets every condition with
  `T` equal to when the rollback stopped its last sealer, as `OLD` did. (`OLD`'s earlier stop time no longer applies while
  nodes seal with `OLD` again.)
- Rolling back to a key some node no longer accepts, one already retired, is a
  rotation to it: first prepare, every node sealing with `NEW` and accepting
  `OLD` (`-key-secret NEW -accept-key-secrets OLD,EARLIER`, keeping every
  still-unretired `EARLIER` key), and once that deploy has replaced every node,
  switch. Once `NEW` stops sealing, note that stop time and keep `NEW` accepted
  until it meets every condition with that `T`.

A node reads every version its flags name as it starts, and a disabled one
stops it starting. Before any deploy that names a disabled version, enable
it again and check that it reads:

```bash
gcloud secrets versions access N --secret S > /dev/null && echo readable
```

Each deploy keeps its leases as W8's deploys do.
