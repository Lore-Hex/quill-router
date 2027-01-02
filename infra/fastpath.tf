# The fast admission path's production install, stage P0 of
# docs/design/fast-admission-production-rollout.md: the settle log and the
# record topic, the auditor's subscriptions, an archive of each topic, the
# nodes' identity and the envelope key's secret, and two nodes in
# us-central1 with no external address, the workspace allow-list empty, so
# nothing admits until W1's switch names a workspace. The schema is the
# deploy workflow's (scripts/deploy/migrate_fastpath.sh), not Terraform's.
#
# The nodes run the release named below: a commit on main whose CI passed,
# built and uploaded by .github/workflows/fastpath-release.yml. Changing it
# changes the instances' metadata only; a node picks it up when replaced or
# restarted, per docs/runbooks/fastpath-deploy.md.
locals {
  fastpath_region = "us-central1"
  # A main commit whose CI passed and whose binaries fastpath-release.yml
  # uploaded; a node picks a new one up when reset or replaced
  # (docs/runbooks/fastpath-p0.md). bfa94e22e: the merge of #1728, P1's run,
  # the first release carrying loadgen, fastpathwatch and load-mix.json.
  # 6709d268e: main after the edge's health answer (#1875); the first
  # release a node with the edge attributes may run. 04c5ad769: the merge
  # of #1970, the routing snapshot compiled as of its window's start, on
  # #1969's edge flags (-edge-snapshot-url, -public-key, -kid, -plane and
  # -edge-shadow); the first release a node with the snapshot attributes
  # below may run. Its fastpath/ tree is main's as of f12f8967d.
  # 2d90fa113: main after #2040, with G10's decide pipeline and shadow
  # (#2027/#2028), G11's decide path (#2030, off by flag), the reservation
  # commit timestamp (#2038) and G12's per-period counts (#2039); it takes
  # -edge-policy-url and -edge-decide-shadow, which the nodes' policy
  # attributes below pass (stage I1).
  # 7f392e79d: main after #2061 (G13), with #2065's hold split: the decide
  # shadow keeps requests carrying a cache affinity key, composes the cold
  # order and measures Python's answer as affinity_cold or affinity_warm,
  # so the soak compares the cohort instead of passing nearly all of it.
  # 892bd7593: main after #2098, with G14's v3 routing snapshot (privacy
  # tiers and parameter tables, so the evaluator answers min_privacy and
  # requested_parameters), G15a's optional async_settle and billing_valid,
  # and the auditor's call deadlines and stall watchdog.
  # 620e0ca00: main after #2118, with G15b's async compose (the edge
  # renders async-v1's additions), option A (the edge decides requests
  # carrying a cache affinity key in the cold order; Python's warm re-rank
  # counts as differ.affinity_warm) and G15c's async admission, dark while
  # edge_decide is false, with the shadow's per-population async counts.
  # fc1ed83bb: the merge of #2130, a deadline on each of the process's
  # startup calls (its ring join and first membership scan among them) and
  # a watchdog on its start and the session's warming that marks the node
  # unhealthy and exits, so systemd restarts it.
  # 0f0b1829a: the merge of #2133, the start before the service runs
  # bounded too: a deadline on each secret read, and a watch that exits the
  # process if it has not reached the service within 15 s per secret read
  # plus a minute.
  # cae6c5479: main after streams increments 5+6 (#2226) and the in-flight
  # 429 shadow fix (#2229): the edge tells the owner whether a decided
  # request streams, composes eligible streams, and decides them only with
  # fastpath_edge_streams on; the shadow counts Python's in-flight 429 to
  # an inflight.key pass as passed. The pilot leases streams. The edge
  # switch, off when this release shipped, is on since gate E (2026-11-02,
  # TR_FASTPATH_EDGE_STREAMS=true in scripts/deploy/rollout.sh, #2252):
  # the edge decides eligible streams for the workspaces whose decide rows
  # are on.
  # 328a3651c: the auditor's pending sweep reads a pack's staged records
  # in one call and works up to eight leases' packs at once, each lease's
  # in order (#2298); at 1,000 a second the packs took about 25 minutes to
  # clear one at a time.
  # 04b39913b: that sweep raised the billing store's CPU from 33% to 47% at
  # 1,000 a second, so the auditor remembers the leases it has found, sweeps
  # retired staged records once a minute, and runs two lease workers (#2303).
  # f1208a3d4: the stager groups the records that arrive while one staging
  # transaction runs into the next one, up to 256 records or 8 MiB, instead
  # of committing once a record (#2318).
  # 09c6a9398: a stream's hold is capped like any catalog request's, matching
  # Python (#2337; streams above the cap leave the cohort by the stream.hold
  # tripwire); every pass-through is timed, logging "fastpath edge pass" and
  # "pass slow" lines (#2331, #2344); a lone slow body read raises no
  # slow-pass alert (#2350); the money flags -required-tier, -allowance and
  # -floor, unset so defaults hold (#2354); the owner keeps an admission
  # ceiling nothing reads yet (#2347); records carry a stream's ceiling, with
  # RecordCeiling off, which needs tr_lease_hold.ceiling, live since
  # 2026-11-06 18:15Z (#2355); the fleet audit, off by default (#2356).
  # 5c5f11fad: a declared-length request body ends at its length, so the
  # transport's last read no longer cuts Python's answer short (#2358); a
  # workspace whose decide row is on but that the node's switch copy leaves
  # off passes at workspace.not_enabled, before the in-flight gate, where it
  # passed at owner.off; Go reads the policy's "all", dark until a policy
  # carries it, and the wildcard decide row, dark until one is written; the
  # decide line gains decided_via= and the shadow line distinct_keys= (#2359);
  # the shadow counts Python's in-flight 429 to any pass but inflight.key as
  # inflight_unchecked.<pass>, never paged (#2367: the 2026-11-06 03:55Z,
  # 18:27Z and 19:27Z edge_would_admit_python_refused pages).
  # 8af87998a: every stop writes the workspace's hold, and disable-all the
  # fleet hold, in the transaction that turns it off, which needs
  # tr_fastpath_workspace_hold and tr_fastpath_kill, live since 2026-11-07 06:35Z;
  # fastpathctl gains release, release-all, release-stamped, hold-backfill,
  # the enabler's pause, resume and arm, and the hold listing (holds);
  # nothing reads a hold to turn a workspace on yet (#2385, widening PR 4,
  # dark); RecordCeiling is on, so a stream admitted with a ceiling runs
  # past its hold to it and its records carry
  # ceil, and no gateway sends a ceiling until fastpath_stream_ceiling moves,
  # so the records match the release before (#2383, stream ceiling PR 3;
  # every node ran 5c5f11fad, which reads ceil, before this pin).
  # bd4398c21: the edge reads the policy's optional fastpath_stream_ceiling
  # member, refusing "false"; with it, a stream whose hold is below its
  # estimate is decided and admitted with that estimate as its ceiling
  # instead of passing at stream.hold (#2406, stream ceiling PR 4). Python
  # publishes the member only with TR_FASTPATH_STREAM_CEILING true, false
  # in rollout.sh, so the policy matches the release before; 8af87998a
  # refuses a policy carrying the member, so this pin comes first.
  # 51e8fabc1: model/provider/workload ranking with stable speed bands and
  # a ZDR preference (#2436). The reader requires ranking.model_workload;
  # upgrade both nodes before relying on the new routing order in the edge.
  # d23591a1f: main with edge tickets (#2506, #2510): the edge asks Python
  # for an async-v1 settlement ticket only for a workspace the policy's
  # async_settle.edge_tickets member names, which Python publishes only with
  # TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES set (rollout.sh). Every node
  # must run d23591a1f or later while that switch is set: an older release
  # refuses a policy carrying the member. d23591a1f also carries every
  # provider's async rules (#2451) and all-mode admission by request (#2466),
  # both already live on the Python side.
  # 949c757f6: takes -allowance-tier2 and -allowance-tier1 (#2542, #2545).
  # 1732a7a89: the edge reads the policy's optional async_settle.edge_leased
  # and overlap_workspaces members (#2590): with them, it answers an async-v1
  # authorize of a workspace async admission covers when it leases the
  # request itself, with Python's answer to a leased authorization (no
  # ticket off the overlap list). Python publishes the members only with
  # TR_FASTPATH_EDGE_ASYNC_LEASED true (rollout.sh; true since #2598, after
  # both nodes ran this release); 949c757f6 refuses a policy carrying them,
  # so this pin came first. Its other fastpath/
  # changes since 949c757f6 are tests and test data (#2555, #2586).
  # d3aa9c0a0: the edge reads the authorize body's gateway_request_id as
  # the schema declares it (#2603). The enclave sends the id with every
  # authorize since 2026-11-14, and 1732a7a89 takes it for an undeclared
  # member: it composes every async-v1 answer as ineligible (so asks for
  # no edge ticket), puts the id in the idempotency fingerprint, and
  # leaves the row's gateway_request_id NULL. This release answers as
  # Python does. The nodes take it one at a time in either order: a row
  # is read back only by the process that wrote it. A node still on
  # 1732a7a89 reports row.gateway_request_id in its decide shadow until
  # it is restarted. Its other fastpath/ change since 1732a7a89 is the
  # shadow's comparison of a leased answer (#2597).
  # 5133a83c6: the edge's ordinary requested parameters are Python's 26
  # (#2607): tools, a reasoning setting and the sampling parameters the
  # enclave reports keep an async-v1 answer eligible. Python answers so
  # since its own deploy of #2607. A node still on d3aa9c0a0 answers
  # such a request ineligible, the narrower way, and its decide shadow
  # reports async_shape for it until the node is restarted. The nodes take
  # the release one at a time in either order. Its fastpathctl takes
  # us-east4 and europe-west4 for the decide wildcard and, without -region,
  # stops and reads every wildcard region (#2610); the node binary's only
  # other fastpath/ change since d3aa9c0a0 is a test with comments (#2604).
  # daedb45ad: an eligible edge ticket's answer carries the request's
  # invocation_nonce, as Python's does (#2632). Without it the enclave
  # bound nothing to an eligible edge ticket and settled the request
  # synchronously; with it the enclave settles such a request
  # asynchronously, the first time any edge ticket binds. The switch for
  # that is the ticket list (TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES in
  # rollout.sh, `*` today): with the list empty the edge asks for no ticket
  # and answers what it leases without one. Nothing in Python or the
  # enclave changes for it. The decide shadow reads a workspace's credit
  # rows once after Python's credit refusal of a request the edge would
  # have answered, and pages only when a row is marked in debt, the rows
  # cover the hold, or the read fails (#2631). Its fastpathctl takes
  # us-west1 for the decide wildcard as well (#2612). The nodes take the
  # release one at a time in either order: a node on 5133a83c6 keeps the
  # earlier behaviour. Both nodes have run 5133a83c6 since they were reset
  # on 2026-11-16 at about 01:30Z; a node takes the pinned release at any
  # reset, planned or not.
  # b1d3dbcf9: the per-minute decide line gains float_at, passed_enabled,
  # passed_unknown, enabled_unknown and mix_dropped (#2650), tallied on one
  # background worker after the forward (only the first float's place is
  # found inline); nothing the edge answers, refuses, passes or evicts
  # changes. It also counts an eligible edge ticket the answer cannot carry
  # as unspliced (#2643). Its other fastpath/ changes since daedb45ad are
  # test data (model alias vectors) and a test comment (#2640). Both nodes
  # run daedb45ad (node 16 since 09:38Z, node 15 since 15:10Z on
  # 2026-11-16). The release is
  # b1d3dbcf9 rather than #2650's own merge (67f6442dc) because that
  # commit's CI hit an unrelated flaky test and published nothing; their
  # fastpath/ trees are identical. The nodes take it one at a time in
  # either order. Both nodes run b1d3dbcf9 (node 16 since 01:13Z, node 15
  # since 02:18Z on 2026-11-17).
  # 2918dbbcf: the settle log hedges a publish call the server holds: at 1,
  # 3 and 7 times the hedge delay (250ms, the release default;
  # fastpath-settle-hedge overrides it, "0" turns it off on a node whose
  # startup script passes the flag) it sends the same batch again, before
  # the batch's deadline, within a per-node budget and never for a batch over
  # the size cap (#2671). Every copy carries the same owner sequence numbers,
  # so the auditor skips a duplicate as it skips a republish's. The
  # nodes' startup script is not replaced on running nodes
  # (ignore_changes), so on 15 and 16, from before #2671, the off switch was
  # pinning b1d3dbcf9 again; 17 and 18 run the script that passes the flag,
  # so on them "0" turns it off (local.fastpath_settle_hedge, below). The
  # other fastpath/ changes since b1d3dbcf9 are tests and test
  # data (#2670, #2677, #2661). The nodes take it one at a time in either
  # order.
  # fab9cd893: the edge decides authorize requests that carry
  # provider.max_price (#2689). A prompt and/or completion limit with no
  # sign or exponent, at most 9 integer and 6 fraction digits, filters
  # routes the way Python's _endpoint_matches_parameter_and_price_filters
  # does, read from the literal's digits; every other max_price shape still
  # passes to Python with its own evaluate.max_price.* reason. The other
  # fastpath/ changes since 2918dbbcf are catalog test vectors (#2675,
  # #2687). Off switch: pin 2918dbbcf again. One node at a time.
  # 541e687bf: the decide shadow settles a covered credit refusal against
  # Python's own read (#2711): Python's internal 402 names the read that
  # decided it (X-TR-Credit-Refusal-Read), and a refusal whose evidence is
  # short, with matching row counts and, for snapshots, a short unmarked
  # re-read at that read's timestamp, counts as funding_race and never
  # pages; every other covered refusal still pages with a race=<why>
  # reason, and edge_funding_race watches their rate. The shadow only
  # observes, so nothing Go answers changes. The other fastpath/ change
  # since fab9cd893 is a catalog test vector (the 2026-11-17T23:26Z price
  # refresh). Off switch: pin fab9cd893 again. One node at a time.
  # 65e856777: brings the nodes level with what Python has answered since
  # 2026-11-20 05:07Z. The decide shadow has differed on about 4% of
  # comparisons since then, nearly all on openai_safety_identifier, which
  # 541e687bf does not compose. Go changes since 541e687bf:
  #   - #2752: an authorize that negotiates X-TR-OpenAI-Safety: v1 and has a
  #     direct OpenAI candidate answers with the stable safety subject,
  #     derived from the key's creator or else the workspace owner; Go now
  #     reads the records' existing creator_user_id and owner_user_id.
  #   - #2732: every request of a workspace with BYOK keys passes to Python
  #     (candidates.byok), which alone reads their filters and order.
  #   - #2717: the uncensored GLM 5.3 Flash identifier resolves.
  # The other fastpath/ changes are test vectors and #2722's test race fix.
  # Off switch: pin 541e687bf again. One node at a time.
  # 5e3ebc8b7: the nodes learn hosted decision models and workspace origin
  # policies, with nothing switched on. Go changes since 65e856777:
  #   - #2794: the evaluator resolves an exact hosted decision model on
  #     route decide (no context-window step, as Python's decide resolver).
  #   - #2799: the edge reads two optional policy members,
  #     fastpath_edge_hosted_decide and async_settle.decide_route, and with
  #     the first may answer a hosted decide authorize itself, async-v1
  #     additions included. Neither member is published while
  #     TR_FASTPATH_EDGE_HOSTED_DECIDE is "off" (scripts/deploy/rollout.sh),
  #     so on this release every hosted decide still passes to Python. Such
  #     a pass is now labelled by the gate that made it, among them
  #     hosted_decide.off and hosted_decide.async_unknown, where it was
  #     evaluate.pass, and both shadows compare a hosted decide (the decide
  #     shadow only one without the async-v1 header). A decide authorize
  #     that needs a ticket and has no valid nonce passes to Python.
  #   - #2797: a workspace whose origin_policy is set to anything but
  #     unrestricted, or is malformed, passes to Python (workspace_origin),
  #     which alone filters candidates by it. A node on an earlier release
  #     does not read the field.
  # This release must be on every node before the hosted decide switch
  # leaves "off": a node on an older release refuses a policy that carries
  # a member it does not know. The other fastpath/ changes are tests and
  # test vectors (#2808 among them).
  # Off switch: first set TR_FASTPATH_EDGE_HOSTED_DECIDE to "off" and let
  # that roll out (65e856777 refuses a policy that carries either hosted
  # decide member), then pin 65e856777 again. One node at a time.
  # e1ed7b362: main after #2893. Its fastpath/ changes since 5e3ebc8b7:
  #   - #2892: a settle's full record may wait past PublishWait (250 ms)
  #     up to PublishMax (700 ms), borrowing the spare, the peer's wait and
  #     at most half the owner's inside the same AnswerWithin, so a slow
  #     record topic no longer answers settles failed; a call that budget
  #     cuts short is no evidence against its owner. Each node writes a
  #     per-minute "fastpath front door:" line that names why any terminal
  #     answered failed.
  #   - #2893: a pack's done-marking takes the lock it decides on
  #     exclusively first, so auditor members marking one lease's packs no
  #     longer abort each other on shared-lock upgrades. Members on either
  #     release may run together.
  #   - #2805: the hosted decide no longer passes every BYOK workspace to
  #     Python. With one key per provider again, the edge reads a
  #     workspace's BYOK providers as it did before multi-key BYOK. Live,
  #     as the hosted decide is on.
  #   - test vectors and a test-only port fix (#2865, the price refreshes).
  # The wire format is unchanged, so the nodes may run either release while
  # one is replaced. Off switch: pin 5e3ebc8b7 again. One node at a time.
  # ddde9504f: main after #2904. Its fastpath/ changes since e1ed7b362:
  #   - #2906: an owner notices a starved shard (no room under any lease,
  #     its top-up refused for the floor or allowance) under
  #     -starved-leases; this release's default `log` writes one line a
  #     minute per such shard and closes nothing.
  #   - #2903: the decide line names each key-fact cache miss's cause
  #     (cache_miss) and the inline read-through's outcome (cache_wait);
  #     the read-through itself stays off (-edge-decide-cache-wait 0) until
  #     a node carries the new startup attribute.
  #   - #2904: the edge can decide budget_strict keys with no limits, dark:
  #     it acts only once the control plane publishes the
  #     fastpath_pilot_strict_keys policy member, which waits for the
  #     product rule that a limitless strict key never gains a first limit.
  #   - test vectors (the price refreshes).
  # No decision changes until a switch is set. The wire format is
  # unchanged, so the nodes may run either release while one is replaced.
  # Off switch then: pin e1ed7b362 again. Not any more: e1ed7b362 predates
  # #2904 and refuses a policy carrying fastpath_pilot_strict_keys, which is
  # enforce, so it needs TR_FASTPATH_PILOT_STRICT_KEYS=off as well.
  # 98a89d9e2 (#3147): send Rampart authorizations to the control plane for
  # pricing. Includes #3109's capped-key path, which reads the policy member
  # fastpath_pilot_soft_caps; soft caps are in shadow from 2026-12-04 (#3173).
  # Verify both serving processes on this pin before enabling the enclave fee.
  # Roll back the enclave first, then return to ddde9504f one node at a time.
  # ddde9504f predates #3109 and refuses a policy that carries the member
  # (every request passes as cache.policy, every gate off), so first set
  # TR_FASTPATH_PILOT_SOFT_CAPS=off in rollout.sh, deploy the control plane,
  # and wait out the policy's 60 s life. e1ed7b362 would also need
  # TR_FASTPATH_PILOT_STRICT_KEYS=off (it predates #2904).
  # e76361dbd: main after #3224. Its fastpath/ changes since 98a89d9e2:
  #   - #3224: Python's 402 for a key's own lifetime limit
  #     (key_limit_exceeded, its body read whole) evicts that key alone from
  #     the node's cache, keeping its workspace's other keys and credit
  #     entry; a 401, a 403, any other 402 and Python's pause 503 evict as
  #     before. The decide path and its shadow evict by one reading of the
  #     answer, and a 402 or 503 body passes to the enclave as it comes,
  #     nothing read ahead. Live once a node runs it, whatever the switches.
  #   - #3224: with edge tickets on, the async ticket is asked for only once
  #     a key's cap or window check admits, so a pass those checks make
  #     costs no control-plane call. Live for windowed keys (key windows
  #     enforce); for capped keys only once soft caps enforce.
  #   - #3142: a request naming amazon-fmr/ergo passes to Python
  #     (body.canonical_model), which serves it as amazon/ergo, as for the
  #     other router aliases.
  #   - test vectors (the price refreshes).
  # No policy member, flag, startup attribute or wire format changes, so
  # the switches stay as they are (soft caps shadow, strict keys and key
  # windows enforce, hosted decide on), and the nodes may run either
  # release while one is replaced: each evicts from its own cache only.
  # Have it on both nodes before soft caps enforce: on 98a89d9e2 each
  # refused retry of a capped key at its limit evicts its workspace and
  # discards a ticket.
  # Off switch: pin 98a89d9e2 again, one node at a time. It reads every
  # policy member the control plane publishes today, so no switch moves
  # first; going further back follows 98a89d9e2's notes above.
  # c53e80e2b: main after #3252. Its fastpath/ changes since e76361dbd:
  #   - #3228: a key's python_admission_only field. True reads as key_limit
  #     at the cap's place in the fact order: no Cap, no Windows, no
  #     StrictLimitless, so no soft caps mode reads or answers the key and
  #     Python admits it alone. Any non-bool value is key_shape; absent or
  #     false reads as today. The control plane sets it on every chat key
  #     from #3228's deploy on (2026-12-06). Live once a node runs it,
  #     whatever the switches; under soft caps shadow it changes no answer,
  #     since shadow answers no capped key.
  #   - #3232: a 402 or 503 with no declared length is settled as not read
  #     in the read that takes it past the refusal bound, and an answer's
  #     scope ends before its body closes. Live once a node runs it.
  #   - #3239, as #3252 bounds it: for each decide 200, one
  #     gateway.provider_choice log line: the generation id, the primary
  #     provider, the count of eligible providers and a bounded projection
  #     of the request's provider choices (booleans, allowed enum values,
  #     catalog provider and model names, which other filters are present;
  #     any other value is "unrecorded"). One writer off the answer's path
  #     builds and writes it, at most 20 a second per node (a burst of 20)
  #     with a queue of 40; a line past either is not written and is counted
  #     in the node's per-minute decide line (provider_choice_dropped).
  #     Logging only; docs/runbooks/provider-choice.md reads it.
  #   - #3238: a request naming magicpath/juice-1 or juice-1, or a juice-1-
  #     variant, passes to Python (body.priced_extra), which refuses it
  #     outside POST /v1/designs and bills a design purchase from its job's
  #     receipt; e76361dbd reads it like any other model. Live once a node
  #     runs it.
  #   - #3251: a leased insert that the node's own deadline cancels reports
  #     its insert code as DeadlineExceeded, not Canceled; its outcome and
  #     read back are as before. Reporting only.
  #   - test vectors (#3237's routes, #3239's provider_choice.json, the
  #     price refreshes, #3228's cases).
  # No policy member, flag, startup attribute or wire format changes, so
  # the switches stay as they are (soft caps shadow, strict keys and key
  # windows enforce, hosted decide on), and the nodes may run either
  # release while one is replaced: under shadow both pass every capped key
  # to Python. Have it on both nodes before soft caps enforce (#3221): on
  # e76361dbd a chat key reads as a Cap, which enforce would answer, and
  # tests/test_fastpath_python_admission_only.py fails enforce while the
  # pinned release's ParseKey does not read the field.
  # Off switch: pin e76361dbd again, one node at a time, while soft caps
  # are not enforce. It reads every policy member the control plane
  # publishes today, so no switch moves first. Chat keys are created with
  # a cap; one whose cap was later removed would be passed to Python by
  # c53e80e2b and could be answered by e76361dbd. Going further back
  # follows e76361dbd's notes above.
  # 94b6c4c62: main after #3259. Its fastpath/ changes since c53e80e2b:
  #   - #3259: the decide shadow queues a credit refusal of Python's that Go
  #     would have admitted, for up to 2 s, until a credit read settles it:
  #     still five reads a second, but one read settles every refusal its
  #     workspace has waiting, and workspaces take turns. On c53e80e2b a
  #     refusal that found no read left paged at once
  #     (edge_would_admit_python_refused, funding=limiter), so a burst of
  #     refusals of one workspace out of credit paged falsely. One that no
  #     read settles in time pages as before. A credit read that panics
  #     pages (unread), where c53e80e2b's process ended. The shadow answers
  #     nothing. Live once a node runs it.
  #   - #3254: the refusal of an unknown provider.min_privacy names the
  #     tiers as Python's does since #3254 (open, verified), and the
  #     provider-choice log line records those two. Which spellings are
  #     accepted comes from the routing snapshot, as before.
  #   - tests and test vectors (#3257, #3255, #3256, the price refreshes).
  # No policy member, flag, startup attribute or wire format changes, so
  # the switches stay as they are (soft caps shadow, strict keys and key
  # windows enforce, hosted decide on), and the nodes may run either
  # release while one is replaced.
  # Off switch: pin c53e80e2b again, one node at a time. It reads every
  # policy member the control plane publishes today, so no switch moves
  # first; going further back follows c53e80e2b's notes above.
  # ffb606338: main after #3263. Its fastpath/ changes since 94b6c4c62:
  #   - #3263: when Python refuses for credit a request Go would have
  #     admitted, and the shadow's credit read finds the workspace's debt
  #     mark, the shadow reads the same rows again as of the moment Go's own
  #     facts were read (they may be 15 s old). Refusals of one workspace
  #     that wait together may share that read, at the moment of any facts
  #     read in the 15 s before each was decided. No mark then is counted
  #     (funding_lag.402.insufficient_credits) and does not page; 94b6c4c62
  #     pages on it (edge_would_admit_python_refused). A mark then, facts
  #     older than that, or a second read that fails or is not made in time
  #     pages as before, and the line says why (lag=). So a mark that stood
  #     for the 15 s before a decision always pages. To know the moment, the
  #     facts' own read (store.ReadCreditState) also keeps its Spanner
  #     timestamp; it reads nothing more and nothing is decided on it. The
  #     shadow answers nothing. Live once a node runs it.
  #   - #3261: the shadow's queue of those refusals goes by one clock
  #     reading a turn and drops what it has popped; tests that do not race
  #     the clock.
  #   - test vectors (the price refreshes).
  # No policy member, flag, startup attribute or wire format changes, so
  # the switches stay as they are (soft caps shadow, strict keys and key
  # windows enforce, hosted decide on), and the nodes may run either
  # release while one is replaced.
  # Off switch: pin 94b6c4c62 again, one node at a time. It reads every
  # policy member the control plane publishes today, so no switch moves
  # first; going further back follows 94b6c4c62's notes above.
  # 835a33c5e: main after #3431. Its fastpath/ changes since ffb606338:
  #   - #3431: the settle log banks a hundred hedges, not ten. The long-run
  #     share is the same: a first call still earns a tenth of one. On
  #     2026-12-11 one owner's settle log records waited seconds for their
  #     acknowledgement, over hours; the minute totals fit the bank of ten
  #     being spent early in a stall, so later held batches got no second
  #     copy, and the heartbeats waiting on them were answered "retry". The
  #     bank's hundred carry at most 6.25 MiB beyond the first calls, and a
  #     node starts with it full. The owner's minute line also says how many
  #     hedges were withheld for their size (hedges_withheld_size). Live
  #     once a node runs it.
  #   - #3331: a refund the edge writes to the drain log carries its
  #     authorization's boot, in the refund's money, as Python's refunds do
  #     since #3331 (the load generator's settles and refunds carry it too).
  #     And the auditor no longer holds a pack for a winner whose boot
  #     nothing states: it writes the record without one, alerts, and marks
  #     the pack done. On ffb606338 such a refund kept its pack's other
  #     records unwritten and its lease unretired for good.
  #   - #3401: the authorize request's speech_input_bytes is declared as
  #     Python's schema declares it. A request that carries it passes to
  #     Python as the other priced extras do, and the decide shadow does not
  #     compare it. Audio routes already pass by their route type.
  #   - #3283: fifteen more model names the alias table accepts, as
  #     Python's does.
  #   - test vectors (the model publications and the price refreshes).
  # No policy member, flag, startup attribute or wire format changes. The
  # boot is one more member of a refund's money, which ffb606338's auditor
  # ignores: while a node still runs ffb606338, its auditor holds a pack
  # for an unbound refund as before, and this release's auditor finishes
  # that pack on its own sweep. So the switches stay as they are (soft caps
  # shadow, strict keys and key windows enforce, hosted decide on), and the
  # nodes may run either release while one is replaced.
  # Off switch: for the hedges alone, fastpath_settle_hedge = "0"
  # (docs/runbooks/fastpath-deploy.md, "The settle log's hedge"). For the
  # release, pin ffb606338 again, one node at a time. It reads every policy
  # member the control plane publishes today, so no switch moves first;
  # going further back follows ffb606338's notes above.
  # 99b622bb7: main after #3453. Its fastpath/ changes since 835a33c5e:
  #   - #3454: the decide shadow reads the gate's narrowed in-flight
  #     refusal as the gate's own, not a disagreement, and raises its race
  #     alerts only when the count changes. The shadow answers nothing.
  #   - #3453: the decide line counts, by a fixed name, why an answer asked
  #     for no ticket. It answers nothing.
  #   - #3414: a key or workspace with a batch restriction, or a key with
  #     the batch:run scope, leaves the edge's cohort (key_scope,
  #     workspace_unavailable), so Python decides it, as for any key the
  #     edge does not admit.
  #   - test vectors (the price refreshes and the key vectors of #3414).
  # No policy member, flag, startup attribute or wire format changes, so
  # the switches stay as they are and the nodes may run either release
  # while one is replaced.
  # Off switch: pin 835a33c5e again, one node at a time. It reads every
  # policy member the control plane publishes today, so no switch moves
  # first; going further back follows 835a33c5e's notes above.
  # 6cca24c2e: main after #3491. Its fastpath/ changes since 99b622bb7:
  #   - #3492: a lease is retired only when no unsettled authorization row
  #     names it: the auditor's close and the mark of its last pending pack,
  #     the two places either release retires a lease, read
  #     tr_gateway_authorization_by_lease in their own transaction. Each
  #     auditor also sweeps the closed leases not yet retired
  #     (tr_lease_by_retirement, on state and retire_at), retiring each in a
  #     transaction of its own once no pack is pending and no open row names
  #     it. A closed lease an open row keeps past RetireOverdue raises
  #     retire_overdue. fastpathctl status counts the closed leases not yet
  #     retired and names the open row that keeps each (first 100), and its
  #     shutdown check no longer reports the workspace closed, exiting 3,
  #     while one is left; fastpathctl audit's JSON gains
  #     status.ClosedUnretired. Nothing writes lease_id yet, so every close
  #     retires as before; the sweep's first pass retires any lease that
  #     closed earlier and was never retired, once no pack of its is
  #     pending. The ones in production were checked before this pin: each
  #     closed by the auditor, with no gap, no hold, no pending pack, and
  #     consumed plus returned equal to granted.
  #   - #3445: the schema file carries tr_gateway_authorization.lease_id,
  #     zero_reap_at and finalized_generation_id, tr_lease.admit_floor, and
  #     their indexes, applied in production before this release.
  #   - test vectors (the model publications and the price refreshes).
  # No policy member, flag, startup attribute or node protocol changes (the
  # node's requests, the settle log's records and the winners' encoding). A
  # node on 99b622bb7 retires at close and at the last pack's mark as
  # before, which is the same answer while no row carries lease_id, so the
  # nodes may run either release while one is replaced. This release must
  # be on every node before anything writes lease_id (the next step of the
  # plan, section 4.1).
  # Off switch: pin 99b622bb7 again, one node at a time, before any writer
  # of lease_id is turned on. It reads every policy member the control
  # plane publishes today, so no switch moves first; going further back
  # follows 99b622bb7's notes above.
  # ff038f48c (#3505): keep the BYOK twin with a last-resort prepaid host
  # during candidate ordering. Other fastpath changes since 6cca24c2e are
  # tests/vectors only. No schema, policy field or lease protocol changes.
  # Both versions consume the signed prepaid floors; mixed BYOK admissions
  # pass to Python. Roll back to 6cca24c2e one drained node at a time.
  # 8175510a1 (#3517): every leased row keeps its lease's id. The edge's
  #   leased insert writes tr_gateway_authorization.lease_id, reading the
  #   lease's retire_at and admit_floor under a keyed guard on tr_lease in
  #   the same transaction, and refuses the row if the lease is gone or
  #   retired, or the authorization's created_at precedes admit_floor
  #   (compared in nanoseconds); an unleased authorize names no lease. The
  #   front door always opens the owner's sealed envelope and answers with
  #   Lease, or failed when OpenWith fails, never admitted without Lease,
  #   and the is-ours read-back checks the lease id. Python's leased
  #   admission writes lease_id only when the front door's answer carries
  #   Lease, so the first node on this release turns on both writers; while
  #   a node is on ff038f48c its admissions write NULL lease_id as before,
  #   and the retirement guard (6cca24c2e) on every release here keeps a
  #   named lease until no open row names it. Other fastpath changes since
  #   ff038f48c are tests and vectors only. No schema, policy field, flag or
  #   startup attribute changes. The load generator takes this pin too, and
  #   is reset onto it before the first node: its Go client rejects an
  #   unknown Lease field from a node on this release, while this release's
  #   client reads an older node's answer without Lease. Applying the
  #   metadata alone leaves its installed tools unchanged.
  # Off switch: pin ff038f48c again, one drained node at a time; it stops new
  # lease_id writes and keeps the retirement guard and sweep for rows
  # already written. Once any node has run this release, never pin any node
  # below 6cca24c2e: an older release retires a lease that an open row still
  # names. Rolling forward again repeats the wait for old writers and the
  # final backfill (docs/runbooks/fastpath-deploy.md, "Writing lease_id on
  # leased rows: the release order").
  # 3d7a85424 (#3524, #3536): two fixes on 8175510a1, no wire, schema, flag
  #   or startup attribute changes. #3524: a lone slow boot read on the edge's
  #   decide path is counted but pages edge_decide_pass_slow only beside
  #   another within ten periods on the node. #3536: the store treats only
  #   spanner.ErrRowNotFound as an absent row; any other read error is
  #   returned as an error instead of being taken for a missing row. Other
  #   fastpath changes since 8175510a1 are tests and test vectors. Roll back
  #   to 8175510a1 one drained node at a time; the 6cca24c2e floor above
  #   still applies.
  # 65dd82ae5 (#3547, #3545): no wire, schema, node flag or startup attribute
  #   changes. #3547 changes how the auditor sizes, retries and isolates its
  #   commits and pauses a lease's drain; docs/runbooks/fastpath-alerts.md
  #   ("Commit budgets, quarantine and repeated commit failures", "The
  #   auditor's minute summary line") has the limits, the four new alert kinds
  #   and what to do for each. infra/fastpath_alerts.tf is applied before this
  #   pin. It also tags commits fastpath-commit-v2 and asks for their stats,
  #   leaves unchanged holds unwritten, checks commit results more strictly
  #   before acking, and refuses a shard past 63 (MAX_CREDIT_SHARDS) in the
  #   store's readCreditRows, readLeaseMoney and readGranted. #3545 adds
  #   fastpathctl lease-id-backfill and lease-census, run only by hand, and
  #   moves the node's key loading to internal/frontdoor with the same checks.
  #   Take it on ONE node first and pass the canary gate
  #   (docs/runbooks/fastpath-deploy.md, "One-node canary gate for auditor
  #   commit budgets") before the other node and then the load generator. Roll
  #   back to 3d7a85424, never below it once a node has run this release: that
  #   release reads the several packs a lease may now have and tells an absent
  #   row from a failed read.
  # 0a9419f01 (#3563, #3566): the first of two releases for a heartbeat's
  #   token counts and endpoint (docs/runbooks/fastpath-deploy.md, "A record
  #   field the auditors must read first"). Every reader takes them, and the
  #   two defaults that write them (RecordFullHeartbeat, AnswerReapSnapshot)
  #   are off, so ordinary traffic has the same records and answers as on
  #   65dd82ae5. No schema, policy member, node flag or startup attribute
  #   changes. What else changes on a node:
  #   - the auditor refuses a commit that writes a hold whose snapshot is not
  #     whole, never reaps a hold with no snapshot that no hand-off listed,
  #     and stops a drain at a zero reap whose row disagrees with its hold.
  #     It checks a winner pack and a stored reap more strictly, and reads
  #     one more row by primary key to confirm a zero reap.
  #     fastpathctl audit lists such holds, so each workspace with a
  #     lease is audited with this release's own fastpathctl before the pin;
  #   - a front door refuses a heartbeat with a number missing or null, and
  #     reads an owner's answer strictly: one that breaks the rules is an
  #     owner not reached;
  #   - a drain row the auditor cannot apply is logged once a lease, and
  #     raises the existing unappliable_record alert.
  #   Other fastpath changes since 65dd82ae5 are tests, the canary gate's test
  #   package and test vectors. Both nodes and the load generator must run this
  #   release before the next one, with both defaults on, is pinned. Roll back
  #   to 65dd82ae5 one drained node at a time, and only until that next release
  #   has run on any node.
  # 8e2c7e611 (#3569, #3578): the second of the two. What changes on a node:
  #   - both defaults are on: an owner keeps a heartbeat's token counts and
  #     endpoint in its records, and a front door answers a reap with
  #     SnapshotSeq and, for a hold a heartbeat with counts reached, Snapshot.
  #     The control plane reads both since #3568 and sends no counts until
  #     TR_FASTPATH_HEARTBEAT_FIELDS is set, only once every node runs this;
  #   - an owner that refuses a request for want of lease room asks for a
  #     lease with twice the room the request needs, not once, on top of the
  #     spend it counted before and within the same minimum and maximum
  #     (docs/design/fast-admission-widening.md, "Amended 2026-12-16").
  #   No schema, policy member, node flag or startup attribute changes. Once
  #   any node has run this, no node goes below 0a9419f01. Roll back to
  #   0a9419f01, one drained node at a time, and only while the control plane
  #   does not send the counts.
  # 471976a3c (#3654, #3661): the readers of step 6 of
  #   docs/design/fast-admission-terminals.md, and a Spanner connection that
  #   died is dropped sooner. The main changes on a node:
  #   - a Spanner connection whose keepalive ping, or data sent, goes
  #     unanswered is closed after 5 seconds, not 20, and the switch read and
  #     the edge's boot read have a second try when the first takes 500 ms.
  #     Three new flags hold these; the unit passes none;
  #   - every reader takes a terminal's answer digest, and a settle's origin
  #     and publish interval. The three switches that send or record them
  #     between nodes (AnswerDigest, SendOrigin, RecordOrigin) are off. The
  #     drain log and the record topic carry what they are given without a
  #     switch;
  #   - the drain log raises a lease's allocation once at most for an
  #     authorization, not once for each body of it;
  #   - the edge's read-back and its shadow read
  #     tr_gateway_authorization.lease_mark, which nothing writes yet.
  #   Every column it reads or writes was in production before this pin. The
  #   order of the roll, and what must wait for it, are in
  #   docs/runbooks/fastpath-deploy.md, "A record field the auditors must read
  #   first": the nodes, then the load generator, which states an origin that
  #   a front door of the release before refuses. The way back is to
  #   8e2c7e611, in the order that section and "Taking a pinned release" give:
  #   the router's reaper and mark writers and every sender of an origin
  #   before any node.
  # f09be9f6d (#3677, #3690): step 7 of docs/design/fast-admission-terminals.md.
  #   The main changes on a node:
  #   - the three defaults that #3661 left off are on: an answer names the
  #     winning record's digest (AnswerDigest), and a settle's origin and its
  #     record's publish interval go to its owner (SendOrigin) and are kept
  #     (RecordOrigin). Every node, the load generator, the routers of every
  #     region and the settle drain run 471976a3c or later, which reads them;
  #   - the record comparer runs on the node that owns the ring key
  #     record-compare. It reads each settled lease winner after ten minutes,
  #     by primary key and one index, at most 200 packs and settles a second
  #     together at low priority, starting an hour back each time the key has a
  #     new owner. It compares a full record with the rows Python wrote, writes
  #     nothing to the database, and pages for a difference, and for a settle
  #     that took more than two minutes. Until the routers send full records
  #     (TR_FASTPATH_FULL_RECORD) it has none to compare and counts the settles
  #     as short. fastpath_record_compare, below, is true with this pin.
  #   One new flag, -compare-records, has a default and the unit passes none. No
  #   column, policy member, startup attribute or permission changes. The
  #   nodes, then the load generator, and then the gate in
  #   docs/runbooks/fastpath-deploy.md, "Turning the record comparer on".
  #   TR_FASTPATH_FULL_RECORD waits for that gate. The way back is to
  #   471976a3c with fastpath_record_compare false, in the order that "A record
  #   field the auditors must read first" and "Taking a pinned release" give:
  #   the load generator and every other sender of an origin, with
  #   TR_FASTPATH_FULL_RECORD off on the routers and then in the settle drain
  #   if it was on, and the router's reaper and mark writers, before any node.
  # 811386743 (#3687, #3696, #3709, #3712, #3713): step 8 of
  #   docs/design/fast-admission-terminals.md, with nobody marked. The main
  #   changes on a node:
  #   - the auditor writes the rows of a settle whose authorization was marked
  #     when it was admitted, its follow-up's among them, with its pending work.
  #     -write-settles turns it on, which the startup script passes from 19 and
  #     20 on (below);
  #   - the edge marks the authorizations that the edge policy says to, and a
  #     lease's envelope holds the admission that its row was made with. The
  #     policy names nobody until TR_FASTPATH_SETTLE_MARK_WORKSPACES or
  #     TR_FASTPATH_SETTLE_MARK_PERCENT does;
  #   - the front door holds a call that names its row to the envelope. The
  #     routers name none until TR_FASTPATH_MARKED_SETTLES is true, which waits
  #     for this release on every node and the load generator: an older front
  #     door refuses such a call.
  #   No permission or startup attribute is new, and no new policy member is
  #   published yet: this release reads two that an older one refuses
  #   (fastpath_settle_mark_workspaces, fastpath_settle_mark_percent), and the
  #   publisher leaves both out while they are empty, as they are. The table that
  #   it writes, tr_settle_followup, is in production. The nodes take it as 19
  #   and 20 take the places of 17 and 18; then the load generator. The way back,
  #   while nobody was marked and no router names rows
  #   (TR_FASTPATH_MARKED_SETTLES, in any region), is 17 and 18 as they run now,
  #   on f09be9f6d, and only until one of them is touched: their metadata names
  #   this release already, so a boot would install it under their old unit, and
  #   neither is reset, stopped or marked leaving before 19 and 20 have served.
  #   The hash of what a process runs, against the digests below, says which
  #   release it is. After that a fault is mended forward, by a release pinned
  #   for 19 and 20. Either way the pair that stays serves before the other is
  #   touched, each node that goes is switched off once it has drained and stays
  #   off until it is removed, what it left is read as after a forced exit
  #   (leave, then closed), and tr_lease_quarantine is read once both are off
  #   and again once both are removed, when nothing of them can start
  #   (docs/runbooks/fastpath-deploy.md, "A flag the unit passes"). The script of
  #   19 and 20 passes a flag that no release before c37953bf9 takes. Once
  #   anybody was marked, the way back is that of section 4.2 of that design.
  # 0be5c34b0 (#3717): step 9 of that design, with step 8's above, which no
  #   node has run before it. What it adds on a node:
  #   - a lease's owner refuses a heartbeat by the rules of its row: sequence
  #     and replay, the six counts never falling, the endpoint, and a hold's
  #     first heartbeat. The row's transaction runs first, as before, and
  #     refuses the same ones, so no heartbeat that is accepted today is
  #     refused;
  #   - a heartbeat's request may carry Tell (the answer then says what the
  #     owner held) and Check (judged by the rules, with nothing kept or
  #     logged). The routers send neither until TR_FASTPATH_HEARTBEAT_RULES is
  #     true, which waits for this release on every node and the load
  #     generator: an older node refuses both.
  #   No flag, policy member, permission, startup attribute or table is new.
  #   The way back for this step alone, with TR_FASTPATH_HEARTBEAT_RULES off in
  #   every region first, is 811386743, which takes the flag that the unit of
  #   19 and 20 passes and whose digests stay below.
  # f2d71bb2e (#3744, #3748, #3751, #3758, #3759, and main's other changes
  #   under fastpath/ since 0be5c34b0): steps 10 and 12 of that design, both
  #   switched off. What it adds on a node:
  #   - the edge takes POST /internal/gateway/settle and passes it on to Python.
  #     With fastpath_edge_settles in the signed edge policy it also prices a
  #     marked async-v1 settle beside Python and compares the two, and with
  #     that member's answer lists it answers some itself. Nothing sends a settle to
  #     the edge until the settle route is applied
  #     (docs/runbooks/fastpath-deploy.md, "Raising the settle route weight"),
  #     and the routers publish the member only once TR_FASTPATH_EDGE_SETTLES
  #     is true, which waits for this release on every node: an older node
  #     refuses a policy with a member it does not know. Without them the
  #     settle worker still runs, with nothing to count, and its last counts
  #     are written at a stop;
  #   - the policy may name second marks (fastpath_heartbeat_mark_workspaces,
  #     fastpath_heartbeat_mark_percent), which the publisher leaves out while
  #     they are empty, as they are. A settle to the front door can name its
  #     endpoint for a second-marked stream, which an older front door
  #     refuses;
  #   - Stopping is 25 s, past the settle route's 24 s timeout, and FailStop
  #     40 s, not 30; the unit of 19 and 20 waits longer than both;
  #   - unswitched, from main: a request that names stealth/red-dolphin, the
  #     old name of stealth/eliza-quark (#3714), among its models passes to
  #     Python, as one with any other old name does, and the Azure Claude 5.6
  #     models' billing snapshots exclude cache (#3769); neither model is in
  #     the Azure manifest today.
  #   No flag, permission, startup attribute or table is new. The nodes, one at
  #   a time with the other serving, then the load generator ("Taking a pinned
  #   release"). The way back is 0be5c34b0, in the same order, while no settle
  #   route is applied, no router has published any of the three new members
  #   and nobody was given a second mark. Once anybody was, the routers mark
  #   too, whatever the policies say, so the way back for the second mark is
  #   that of docs/design/fast-admission-terminals.md, section 4.1 ("To roll
  #   back past a reader"): both of its settings empty in every region, the
  #   policies that marked run out, the lease census past them, and no
  #   second-marked row open, before any node goes back.
  # 91fa09273 (#3809): step 13 of that design, switched off. What it adds on
  #   a node:
  #   - the edge takes POST /internal/gateway/heartbeat and passes it on to
  #     Python. With fastpath_edge_heartbeats in the signed edge policy it also
  #     checks and prices a second-marked heartbeat beside Python and compares
  #     its verdict with Python's answer, answering none. Nothing sends a
  #     heartbeat to the edge until a heartbeat route is applied, and the
  #     routers publish the member only once TR_FASTPATH_EDGE_HEARTBEATS is
  #     true, which waits for this release on every node (an older node
  #     refuses a policy with a member it does not know) and for step 12's
  #     second marks. Without them the heartbeat worker still runs, with
  #     nothing to count, writes its counts each minute, and its last ones at
  #     a stop;
  #   - unswitched: the settle comparison's response decoding and its row read
  #     are shared with the heartbeats', with the same limits, query and tag.
  #   No flag, permission, startup attribute or table is new. The nodes, one at
  #   a time with the other serving, then the load generator ("Taking a pinned
  #   release"). The way back is f2d71bb2e, in the same order, while no router
  #   has published fastpath_edge_heartbeats.
  # a9ddb48ee (#3820, #3847 and #3849, and main's other changes under fastpath/
  #   since 91fa09273, which are test vectors only): timing for the settle
  #   route's weight gate that PR #3818 adds, which is not merged; nothing on
  #   main reads it yet, and step 5 as it stands reads the settle totals and
  #   the load balancer's logs it read before. What it adds on a node:
  #   - the edge times each POST to /internal/gateway/settle and
  #     /internal/gateway/heartbeat that carries the edge's token and that it
  #     passes to Python, as it times each authorize, on timers of its own,
  #     and every timer's counts line gains `added`, the time the edge itself
  #     adds to each pass, by bucket. Each timer also writes its running
  #     totals since the process started (`fastpath edge pass total:`,
  #     `fastpath edge settle pass total:`, `fastpath edge heartbeat pass
  #     total:`), an all-zero line as the edge starts, then every minute,
  #     and once more with last=1 at a stop;
  #   - the edge serves no request until its writes of those three all-zero
  #     lines have returned, and one that has not returned within StartStall
  #     fails the process, unless systemd is already stopping it, and the
  #     process then exits as a stalled start does;
  #   - the node takes its ring row only once those writes have returned, and
  #     a node with an edge that comes to its ring join at or after a quarter
  #     of StartStall (15 s) fails there, taking no ring row;
  #   - to time them, the edge wraps the caller's body and its connections to
  #     Python; no answer, status or connection handling changes.
  #   No flag, policy member, permission, startup attribute or table is new.
  #   The nodes, one at a time with the other serving, then the load generator
  #   ("Taking a pinned release"). The way back is 91fa09273, in the same order.
  # 867e92209 (#3860, #3880 and #3884, and main's other changes under fastpath/
  #   since a9ddb48ee, which are comments and test vectors only): what the
  #   edge needs before step 10's counted day, so that step 11 can follow it,
  #   and before step 13's route. What it adds on a node:
  #   - unswitched: when the edge's record of a settle is not the lease's, the
  #     edge writes `fastpath.settle_differs`, which pages, before it counts
  #     the difference and before it looks for the other record, and says in a
  #     line after it (`fastpath.settle_record_members`) which members differ.
  #     Before, that one line came last, so a node that stopped in between
  #     counted a difference that no line told of;
  #   - unswitched: the heartbeats' comparison writes its totals with the
  #     process id that the passes' totals have. Nothing sends a heartbeat to
  #     the edge until a heartbeat route is applied;
  #   - for a settle that the edge answers, the lease is told that the edge
  #     sent it (origin `edge`). It answers none until the routers name whose
  #     (TR_FASTPATH_EDGE_SETTLE_WORKSPACES or _PERCENT, step 11);
  #   - for a heartbeat of a workspace that the signed edge policy says the
  #     edge answers, it asks the owner itself and answers the gateway. No
  #     router publishes that (step 14), and no heartbeat reaches the edge.
  #   No flag, policy member, permission, startup attribute or table is new.
  #   The nodes, one at a time with the other serving, then the load generator
  #   ("Taking a pinned release"). The way back is a9ddb48ee, in the same order;
  #   a counted day of a comparison begins again after either.
  # ca3bb5398 (#3897): pass conflicting output limits to the router for
  # rejection before admission. Includes #3895's Messages capability bit.
  # No flag or traffic weights change; drain and verify one node at a time.
  # The way back is 867e92209, one node at a time in either order.
  # 1c3331c58 (#3911): a lease's commit that has no winner stores no pack, where
  #   it stored an empty one. The nodes take it as 21 and 22 take the places of 19
  #   and 20 (below); then the load generator. No flag, policy member,
  #   permission or table is new. The way back is ca3bb5398, on any node.
  # 42d333d6d (#3990): what the second region needs, and all of it off or without
  #   effect while one region has nodes: a node is given its region's range
  #   (-region-range, which no unit passes yet), and then fences, audits and asks
  #   by region, and withdraws while its topics do not take what it publishes. On
  #   from the start: an owner closes the leases of a workspace that is marked in
  #   debt (#3957); a lease that is too old to judge is stopped and paged for, not
  #   booked (#3948); the auditors of one node divide the pending work by lease
  #   (#3950); fastpathctl has `refill` (#3933); and a settle that failed since its
  #   record was not acknowledged says so (Unpublished, #3985), which every router
  #   and the settle drain read by now. Read, and switched off at the routers: the
  #   members of the edge policy for requests that do not stream (step 17) and for
  #   strict keys' streams (#4010, #4038), and the edge's own answers to heartbeats
  #   (step 14), with what reviews found of them (#4048, #4050).
  #   No permission, startup attribute or table is new. The nodes, one at a time
  #   with the other serving, then the load generator ("Taking a pinned release").
  #   The way back is 1c3331c58, in the same order, until a setting of step 17 has
  #   been on ("The range of a region's nodes" has its own way back).
  # f04ded16c (#4146): for a settled or reaped request the auditor writes one row of
  #   the lease's records, the generation, where it wrote the activity beside it
  #   (#4137; no one read the second, and the table's rows go after 30 days). An
  #   edge tells of cap checks whose read failed, as it does of window checks
  #   (#4135), and its shadow holds a refusal for a debt mark that had gone by its
  #   own read to the facts it decided on (#4142). The load generator has -check,
  #   which a node of the second region runs every minute (#4122); no node of this
  #   region does. No flag of the unit, policy member, permission or startup
  #   attribute is new. The nodes, one at a time with the other serving, then the
  #   load generator ("Taking a pinned release"). The way back is 42d333d6d, in the
  #   same order.
  # 9d3c7fabc (#4164): an edge counts a heartbeat's cached input once,
  #   whatever the provider, as Python does since the same change (#4153): a
  #   heartbeat's input is the whole prompt. Until then both counted a Claude
  #   stream's cached tokens twice, which could stop the stream too early and charge
  #   it too much if it was reaped. The routers have the change first, and an edge of
  #   an older release goes on as before until its node is rolled or replaced: for the
  #   heartbeats that it answers (step 14's tenth) nothing gets worse, and one that it
  #   passes on can differ from Python's answer. The page "heartbeat_differs" can come
  #   of that, and of that alone only where a line of an older edge names a Claude
  #   stream with cached input and what=running_micro, or
  #   edge_reason=usage_exceeds_cap where Python accepted. Any other difference, and
  #   one that is not explained, stops step 14 as always. No size of step 14 is
  #   counted before the routers and every serving node have the change. The release's
  #   commit has the file of the second region's check, whose command its tests ran
  #   (#4164). No flag of the unit, policy member, permission or startup attribute is
  #   new. The nodes, one at a time with the other serving, then the load generator
  #   ("Taking a pinned release"). The way back is f04ded16c, in the same order; its
  #   edges count twice again, so if the nodes are to stay on it, they answer no
  #   heartbeats (TR_FASTPATH_EDGE_HEARTBEAT_PERCENT at 0).
  # 633d096a6 (#4177): the hourly fleet audit reads the winners of a closed lease
  #   once and remembers it as checked for as long as the node that owns the audit
  #   runs, where it read a week of a workspace's records again in every pass, all
  #   within one ten-second deadline. A workspace with a week of heavy use ran past
  #   it, so its pass was never complete ("fleet_audit_stale"). Leases are now read
  #   twenty at a time, those not closed first, each read with a deadline of its
  #   own. A workspace whose checks fail at every try for three hours is told also
  #   when it has no lease any more. The first pass of a node that has just come to
  #   own the audit reads the week once more. Nothing else in a program changes: not
  #   admission, not the edge's answers, not what a settle books. No flag of the
  #   unit, policy member, permission or startup attribute is new. The nodes, one at
  #   a time with the other serving, then the load generator ("Taking a pinned
  #   release"). The way back is 9d3c7fabc, in the same order.
  # 6f6359a7b (#4201): the nodes know Claude-style requests (/v1/messages) on the
  #   fast path, all of it switched off: the two policy members that turn it on
  #   (fastpath_messages_percent, fastpath_edge_settle_messages), the row's reason
  #   leased_messages in the settles, the heartbeats and the audit, and counts of
  #   their own in the edge's totals. Without the members nothing is admitted or
  #   answered in another way.
  #   An async settle of an Ultrafast request that OpenAI served at another tier
  #   would go to Python, since the row does not hold that tier's price (#4185).
  #   633d096a6 would answer it at the Ultrafast price, but none comes: the gateways
  #   that sell these models, all of quill-cloud-proxy #1430 or later
  #   (EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL), send it on the older wire
  #   (errServiceTierLowered), which every node leaves to Python. And a request for a
  #   model that the routing snapshot lacks, which the edge passed to Python before
  #   too, is no longer a refusal in the comparison of the routing (#4194).
  #   No flag of the unit, permission or startup attribute is new. The nodes, one at a
  #   time with the other serving, then the load generator ("Taking a pinned release").
  #   The way back is 633d096a6, in the same order, while the policy has neither member
  #   and step 15's percent was never above 0.
  # df06759dc (#4289): a workspace that goes off keeps what is open. The owner renewed
  #   no lease of one that was off, so its open streams ended at the next expiry, also
  #   when the enabler took it off for its low balance alone. Now each
  #   lease of it is closed to admission and renewed until its last hold ends, at
  #   most a hold's longest life and the grace. A lease that was revoked is refused
  #   its renewal and serves until its cutoff at most.
  #   An async settle may have an activity: the request's app, client, attribution
  #   and times (#4278), and the edge accepts a full record with the gateway's
  #   request id or without one (#4272). The router's ticket says whether a settle may
  #   have an activity, which no router says while TR_ASYNC_SETTLE_ACTIVITY is off. A
  #   leased request that freezes no prices writes candidate_tariffs, a fingerprint of
  #   them, so a settle after one of its routes left sale can still be priced (#4250).
  #   Four older model IDs of Decision Models go to its EU endpoints, as in Python
  #   (#4206).
  #   No flag of the unit, permission or startup attribute is new. The nodes, one at a
  #   time with the other serving, then the load generator ("Taking a pinned release").
  #   The way back is 6f6359a7b, in the same order, once TR_ASYNC_SETTLE_ACTIVITY has
  #   been off in every region for as long as a ticket lasts: that release refuses a
  #   ticket that allows an activity, and leaves a settle that has one to Python.
  # 527fbf317 (#4300): retire_overdue waits for what may still be open. A stream that
  #   its gateway left is over in the lease two hours after its admission, and its row
  #   is booked up to about half an hour later. The alert came ten minutes after the
  #   close, so a stopped gateway alone raised it. A closed lease now has 45 minutes
  #   (RetireOverdue) before the alert. The allowance for a drain stays at ten.
  #   Nothing else differs from df06759dc. No flag of the unit, permission or startup
  #   attribute is new. The nodes, one at a time with the other serving, then the load
  #   generator ("Taking a pinned release"). The way back is df06759dc, in the same
  #   order, at any time.
  fastpath_release        = "527fbf317f4988b34408b4871111c672ae3631cc"
  fastpath_release_bucket = "tr-fastpath-releases-${local.gcp_project_id}"
  fastpath_database       = "projects/${local.gcp_project_id}/instances/trusted-router-nam6/databases/trusted-router"
  fastpath_pubsub_agent   = "serviceAccount:service-${local.gcp_project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"

  # The digests of each release a pin may name, copied from the release's
  # published SHA256SUMS when it is pinned (docs/runbooks/fastpath-deploy.md,
  # "Pinning a release"): fastpath, the node binary's sha256 as SHA256SUMS
  # lists it, and sha256sums, the sha256 of the SHA256SUMS file itself. The
  # nodes' startup script and the load generator's check what they download
  # against these (instance attributes fastpath-release-sha256 and
  # fastpath-release-sums-sha256) before installing anything, so a later
  # overwrite of the release bucket cannot change what a node runs. A pin
  # whose release has no entry here fails the plan (the precondition on the
  # nodes) and tests/test_fastpath_release_integrity.py. An entry stays while
  # a rollback may return to its release. b1d3dbcf9 is #2666's pin, listed
  # so that change and this one land in either order.
  fastpath_release_digests = {
    "42d333d6d0142e15d533c83ec44926418e9e052d" = {
      fastpath   = "2da221f6b83666aa65d3d5fe1bb85582ea1fd665e79483fcbfa755dc29021516"
      sha256sums = "50d95d03f6cebaa839d7139b98847d9711491a81fa5439ad176501ec154a5d6d"
    }
    "f04ded16c3af9befee6cd6bf6823b1fb250b6c77" = {
      fastpath   = "698c2f71686a42eca282b7da625ecc1d1ebfe227e176cc96c6c2afa82a4ba249"
      sha256sums = "0b7b72822bbdc6a623c34736321dbd9323ae81b52c963efed5b6747bc345d1b1"
    }
    "527fbf317f4988b34408b4871111c672ae3631cc" = {
      fastpath   = "d6bd5fcf0ca551e0c6998189f97d96073fe1efbcbdcf059c21755bc257c39826"
      sha256sums = "a093c2a47413df9a9838db0855c99b8d40d263eaf665e638baaf5d1f4c03360b"
    }
    "df06759dce5b1dcce1e2f78447f01e5b91b37eb4" = {
      fastpath   = "eb126b689e2b6bd97ea31983f6b9fd468c9cbaf96b3144431e10d61cffa1302b"
      sha256sums = "7de1c761358b4a544a2a60dcd3ef9f314c376bd221d8688c2dcb33cca7e8bb8d"
    }
    "6f6359a7bd4a9cbc9ea6b0699031e29f12a728b9" = {
      fastpath   = "e5013f2a399aa90c9dd3a40526b6bc708a36be29d505386652c1b39253064f17"
      sha256sums = "31527eb8aa235bc999196a1f0ed0d8314767fa6f0b7167b8cde42bc0efc53cd0"
    }
    "633d096a6f9e22bab9ffe447d03ffe3629953fec" = {
      fastpath   = "2457fb7a0acbf5641d8b09934d656474f914197813ae08d74d2147bb92d7cc18"
      sha256sums = "6f780699c16288b1c2cee99d1b747aa8768c28625264a0e84f2ac5fa0c04a381"
    }
    "9d3c7fabc0a0f6fe41931c81c5c45c1d2e40b121" = {
      fastpath   = "6d7be5d83c5a55e7eea8ea3ba6cb1d9992d0a9fdc0ad11cae46e609cc0ae0001"
      sha256sums = "fd893afe00f50716e57adf515716f80af6950198f286c3298d29c1ec74c02386"
    }
    "1c3331c58eef0111d8deb654e00b7c40e96c1ff8" = {
      fastpath   = "98dfa6c06e85c1c4869af6cce6d7ec59574e555f5381bf9ba5fb1bad513cb853"
      sha256sums = "b25ee6b09de612404bec8cd225fb94add46057425969f7deed4a61f723969ef9"
    }
    "ca3bb5398da6fa77787db78181d6a58e568e6fb5" = {
      fastpath   = "f4c45b03696d441e84a332805317fdb075627fb25be4b48604967f67c07cfb86"
      sha256sums = "9f342c938a0075c78e931bd000d3146689ca81f961bb0f8ee746d788afd011dc"
    }
    "867e922096ef83281fe4473e1e0e91b4fad0bed6" = {
      fastpath   = "566cfed7854070bef2bc1d6a9d053afc98546f18dae28f5a530e4b97c5e4b3df"
      sha256sums = "da21fde838e2ef9ed10773b9f253d051acf9cd46801b8a451fe8a6fddb2b4e4b"
    }
    "a9ddb48eef855199ac11ab3f0e4e0a7c838d58b5" = {
      fastpath   = "f845ea61a44b1aa48a6631cc60ee3e4d104a066f81a18a2fae1c082994cd8ef5"
      sha256sums = "55a8a7ec8817d649436e0b8afaca5d25aaada2bd98f46fb7baae8c4d6f0df7bf"
    }
    "91fa09273268c3bd1b71cd750ed13c3cd0cf2987" = {
      fastpath   = "355fa5a88a716fb23f808d68e09aff12063bb5d462835a639ef4cb959b703dbe"
      sha256sums = "be5a0492dc7f49a4d3347dce56cb2c4d395f3107ca8ae05dd171e0cd14d31ae3"
    }
    "f2d71bb2ebbb543d48e5eb366ed6f65e5112b6cf" = {
      fastpath   = "0c8f69c0b9e5d9d25bd369bd4e60dd90965b72c61165ea8b6cb9e7d58941a8a6"
      sha256sums = "0cfd7f128e730658959291849e548a28c4b95a855c8b9409dea12547ac2a4097"
    }
    "0be5c34b0694e9f03472729c422c01907bbc19e0" = {
      fastpath   = "32026627cd3fa59df0daea72fd8bd86f6c5dc1220c7946b0306abca1fd394dfc"
      sha256sums = "84532cd52be73097e10873f50932e5f528dcd245e68fe648d09e2587d62ec4a3"
    }
    "81138674348a755ae0f6403ad1f63314c2302e9d" = {
      fastpath   = "c41d050279958f502df0382c23e6092b493e8a66c5a66bed196c36e8ab92f1ff"
      sha256sums = "9521c6726ebe6d0d0a586877d151efcd2df2b575311fda63c567ab5d24db391d"
    }
    "f09be9f6d1650d1e917443682ade436f32ce85f6" = {
      fastpath   = "de23e122a0e53fecaee1c014bbe6fc634f5f3bfde9db639d9c02719b0dd5e1b2"
      sha256sums = "e74c9845b947a02e49411f4d1d5fbe04b075ba210dd8f8a8b5b08c1eb8788af9"
    }
    "471976a3cab9f3516ca69dbf3c887110c6c679f6" = {
      fastpath   = "b615de24e83cc42d894b0c1889acb8093925267960281c30ba735740dded5515"
      sha256sums = "8829451e0607736f1d4c3150e1e27241f4ab2878960a075fdcb9115c69157ac7"
    }
    "8e2c7e6117bf678a93a52836e8108487236eb143" = {
      fastpath   = "00050954a206cf6fe1a98296fd0cd813bdb30b1560fc514e440fb1820d608105"
      sha256sums = "811d53b38fc56630248142f98b7d508464c2c4d30385d0b1c96c5288898e42f0"
    }
    "0a9419f019468072032e1ab501eba1b52c13c779" = {
      fastpath   = "5459587de7c5c17b4af6ab5ef03aba685ed3cc5b450176b5fa6840a3ca32b70b"
      sha256sums = "3aceb8c2b1d394b487314f6ecfaca4cd3dbb8b722938ce9dc6822904e5136d7c"
    }
    "65dd82ae5b8c925c6190f225aaa9b7d20b623767" = {
      fastpath   = "88740214f41bf597854f3aa60b81fe02a65fec0808dfa26062e8c2e86a34cb66"
      sha256sums = "4d48bcfc7b5a7e60a83812abe97a48261ae99a96a0bfc71eb1fb5cd747df659f"
    }
    "3d7a85424ecc07d4e4d6fe334825b64596cdaf29" = {
      fastpath   = "fb6785899946341d0851391aeae28611277dfe2721de4d9a95204d970ad951a4"
      sha256sums = "89af1f72e9e07e07804f5e967dc12d67b21b411bb27806855e56bf8045ab3e40"
    }
    "8175510a1f430c8f0368503bd8da2884775cbabc" = {
      fastpath   = "e691e60d9891bcd54302e503e7fa52e168796a89779aed12cb77fb95faed9853"
      sha256sums = "26a4289fe05e2d3f867a528b7d2d1bc28275342a19ce968aa8558b41ba43f152"
    }
    "ff038f48c139faec20c7b22bd4fa277039e0a6c2" = {
      fastpath   = "abeb4dbd7be925fd15a38c6693ee7f4eaf463b641b37d4dab731500a32943f1e"
      sha256sums = "0894a45eee6ec5ddd6b9d8441e841d27656cca3ff76f2d393d5b8a3971cc94f8"
    }
    "6cca24c2e59bb1e62a4f22e26d0169be6b538fc4" = {
      fastpath   = "560d4cbe18c619df281f564c94a45933277d6bfba35e904fae3e6f27089f0921"
      sha256sums = "dd7c28537e2de7829530d3fb3a4bddd086f226acb93eadd5bfebf63b12b7c0d3"
    }
    "99b622bb7cfdeb2ee92a8f012ecb521dbef990bc" = {
      fastpath   = "9b6a34ccb4920040ce0ed7152bfb767a416a6857f433622e18cf9567f9d27c4d"
      sha256sums = "70927cd39901fe4b57f2df6c2334822cff46e27896c2ea43b7874fca590365e6"
    }
    "835a33c5e1e1c6d376dd4998970ef3428fb00fae" = {
      fastpath   = "7cee62e9ce32da7749a104043e46388c5d7904d8eeebbac2425e2c13f6dbee0b"
      sha256sums = "cc247a465582d7a4f4511606e011a335997304212995b23292774aaf6326ef59"
    }
    "ffb606338767788f81826e5d4922da951b4aaca5" = {
      fastpath   = "5d2d12b144b697058fbc0237d502dc8da2dd33259d9853934574eebc92aeac6d"
      sha256sums = "db1e49cf39fa0dd24866ef8f36407ae03b8aaf6126be9098b26c2c6cd8d18e0a"
    }
    "94b6c4c62eb4c2d56c679433c8929ae884806e60" = {
      fastpath   = "c1fd8e46a443c83a83e13753b6389ea54f9d4cac03bb2091ecd8772e32691886"
      sha256sums = "ccdc546912765463ef732ad0aecd2d200271995d0f785b5237e4ad39f820dea1"
    }
    "c53e80e2b5a39bcd0b33d3ef0576e7f7e0ed6f4a" = {
      fastpath   = "d6c5cbbcc1003d84064fb9f4ed04bfdf1af8f533670ff92cce54d80c7c90c043"
      sha256sums = "5c33c4658861066ca4b0704d5c1b95922bde807ea538e922eb7eb3aefd94fac0"
    }
    "e76361dbddd0c011f0be5950b85c8c35b829c7fe" = {
      fastpath   = "44557797bfb7c078597a90149e95e783c351237b7280116d6e8300f727c467ce"
      sha256sums = "e9881ddbece7de59a985461ce151f3a7e2a62064a5a783fcdc5512757896a25c"
    }
    "98a89d9e2e13aa5cbfba4b2c5487a5f58a88abfa" = {
      fastpath   = "30d2c1a4172051e72963f2df64a4e0a31611d79adc9078622f12ac4964c3a31c"
      sha256sums = "0706df69b1b320259cf8f23465d5469e65055bd695bff82bcbe28de9793d8e19"
    }
    "ddde9504f147db9d83402f9fb1cbb8d3820186a9" = {
      fastpath   = "f8c0ae718e27acba890730426964017b3587f383fb0a686aa75096a323b28887"
      sha256sums = "3a3c52badd01b15063d18aa38b95eb6abfadc0da20fb47145a314b0df5fee876"
    }
    "e1ed7b362a83d74fb7a0fdf972c65f2b86ba68e2" = {
      fastpath   = "42eff1075063eb065ed35e86aca47b01a1a0626bc077238db35d8701f860f935"
      sha256sums = "1b625c5550d8f96d6515a064360f2ee721cc23bfbb6038e63d205824e94f3320"
    }
    "daedb45adc927a1e30e0d4ed41fe57c81aeccc76" = {
      fastpath   = "42e381dbe30a2380cd2bd6f6a556e09db2f2bafdeaa80b5d3dd310e3359e792a"
      sha256sums = "20d897793d7302991454cd11d5514883ce0fd529d38be91ce8bbbdb20843fd23"
    }
    "b1d3dbcf990d6f896a65c5fe1affc61e04eec923" = {
      fastpath   = "b5e11ff14dcd52dc7e5ec65b6bd077bcfec9ff413ebaab19fb9b392677855b60"
      sha256sums = "50311ae074fb78935ab124abaa29117119ae0722671116f0225c0a2bf9defb96"
    }
    "2918dbbcff831e82600ba23c0546cfeec49f70bd" = {
      fastpath   = "41f56868d8b3cce320da2ef14a1fcab28f159288d60d0e41a76215313d741c17"
      sha256sums = "b4af0b6b0f1c2272cdc74d94311af804537f1a8fbaf1e54b35bd01d2bcd68642"
    }
    "fab9cd893826ae6476e8ca407f7d3c5cfbf51ee3" = {
      fastpath   = "f2837b7c443c0319829fa17fa8c0097f01543064196d61c39e88e114dc18c304"
      sha256sums = "8b1aa4e1cd992421faa1ea37d6603c17590f51d613166b220b327eeabd808e4e"
    }
    "541e687bf8dba385338fab24d5dfaa16a72fe9be" = {
      fastpath   = "7934c7a03b12934cc9f0cfbaa3aac328d9184311d803fd6852809fb5cfb1466b"
      sha256sums = "ba630193172aae6ec8ad119d8d1ab163630f54d3cf58d41fdba1144fe18561c3"
    }
    "65e856777546e0d0c67f0c8d049c3d54ba63c443" = {
      fastpath   = "ecd6ce47f1b32c40bbbc6fce69c95d552296b6f234fb8e4841c259de3eb68ade"
      sha256sums = "2110c83771dce88b4bb57d600dba1679716534edbd60497ea3d067666f23510b"
    }
    "5e3ebc8b70cb1fbae57704d5cffca0ef3b9c5ca1" = {
      fastpath   = "1519270769ced33d35a54bdc3b36ab8380b95a035bbd83b572c45c640cd8ddf4"
      sha256sums = "dfb305a1fb69cd94f20de824dda4925e0373e77ef5a8b17163d25e1fe37c57e3"
    }
  }
  fastpath_release_sha256      = try(local.fastpath_release_digests[local.fastpath_release].fastpath, "")
  fastpath_release_sums_sha256 = try(local.fastpath_release_digests[local.fastpath_release].sha256sums, "")
  fastpath_release_digests_ok = alltrue([
    can(regex("^[0-9a-f]{64}$", local.fastpath_release_sha256)),
    can(regex("^[0-9a-f]{64}$", local.fastpath_release_sums_sha256)),
  ])

  # The edge (E1): its port, the control plane's internal surface in the
  # nodes' region (the Cloud Run service behind /internal; its internal
  # ingress admits a VM of this project's VPC, Cloud NAT egress included)
  # and the internal token Python holds, a version pinned by its number
  # (the node reads secrets that way only; Python reads the latest). The
  # token is the enclaves' credential, held in their running clients, so
  # its rotation is the control plane's procedure, not this file's: this
  # pin moves to a new version only once the callers carry it, and each
  # node is then drained and restarted in turn with its running argument
  # checked (docs/runbooks/fastpath-deploy.md). Set on the nodes'
  # metadata, read when a node's startup script runs.
  fastpath_edge_port         = 8081
  fastpath_edge_upstream     = "https://trusted-router-vsjf6qu4la-uc.a.run.app"
  fastpath_edge_token_secret = "projects/${local.gcp_project_id}/secrets/trustedrouter-internal-gateway-token/versions/1"
  # The edge's routing snapshot and its shadow comparator (E2, docs/design/
  # routing-snapshot-v1.md): every node polls Python's published snapshot
  # on the edge's own upstream (the startup script refuses any other
  # origin), verifies its manifest with version 1 of
  # trustedrouter-routing-snapshot-signing-key's public half, under its kid
  # and plane, and, shadow on, compares Go's verdict with Python's on each
  # authorize the edge passes on, logging counts alone: Python still
  # decides. A node reads these when its startup script runs, and only a
  # script from #1969 on reads them; every node runs one, 5 and 6 having
  # been added under new names for it (docs/runbooks/fastpath-deploy.md,
  # "Turning the edge on"). Until publishing is on
  # (docs/runbooks/routing-snapshot-key.md) the poll answers 404 and the
  # edge keeps polling, admission unaffected.
  # The edge policy (stage I1, docs/design/fast-admission-e2-decide.md
  # section 4): Python's signed live facts, polled on the same upstream and
  # verified with the same key, kid and plane. Only a script from I1 on
  # reads the policy's two attributes, which nodes 7 and 8 run.
  # The decide shadow (G10) is on, once the policy had been held through a
  # measured soak (the I1 runbook); each node in turn took it drained, its
  # unit stopped and its startup script run again (a reset alone keeps the
  # unit's old arguments). Python still decides.
  # The decide path (G11, stage I2): fastpath-edge-decide "true" has the
  # edge answer the authorizes of the workspaces the decide table names
  # (docs/runbooks/fastpath-edge-decide.md); "false", the default, answers
  # nothing. It is a flag the unit takes, so a node takes a change to it as
  # it took the shadow's: drained, its unit stopped and its startup script
  # run again, one node at a time. Only a script that reads the attribute
  # passes the flag: a node from before that script carries the attribute
  # and passes nothing, so the script reaches the fleet first, as I1's did,
  # through nodes added under new names: 9 and 10 beside 7 and 8, which
  # then leave the backend and are removed. On since the I3 soak was green;
  # with every decide row off it still answers nothing.
  fastpath_edge_snapshot = tomap({
    fastpath-edge-snapshot-url        = "${local.fastpath_edge_upstream}/internal/fastpath/routing-snapshot"
    fastpath-edge-snapshot-public-key = "oTQF4Efsi6G7_38Nca4HjiB7QUoNDkNSzaOw26Kt9IM"
    fastpath-edge-snapshot-kid        = "tr-routing-snapshot-2026-10a"
    fastpath-edge-snapshot-plane      = "gcp/${local.fastpath_region}"
    fastpath-edge-shadow              = "true"
    fastpath-edge-policy-url          = "${local.fastpath_edge_upstream}/internal/fastpath/edge-policy"
    fastpath-edge-decide-shadow       = "true"
    fastpath-edge-decide              = "true"
  })
  # The fleet audit (docs/design/fast-admission-widening.md section 7): true
  # gives each us-central1 node fastpath-fleet-audit "true", so whichever owns the
  # ring key fleet-audit audits every workspace the switch names, a pass an
  # hour, and turns on the policy on its summary line's absence
  # (infra/fastpath_alerts.tf). Off until its activation: a node from before
  # the startup script that reads the attribute passes nothing, so the
  # script reaches the fleet first through nodes added under new names, as
  # the decide attribute's did, and the pin must take -fleet-audit
  # (docs/runbooks/fastpath-deploy.md, "A flag the unit passes"). On for
  # WS0's gate (widening section 11 item 2, "before WS0's gate is read"):
  # nodes 13 and 14 run the reading script, bd4398c21 takes -fleet-audit, and
  # each node takes the flag by the runbook's unit rewrite, not a reset.
  fastpath_fleet_audit = true
  # Whether the pinned release runs the record comparer by itself
  # (docs/design/fast-admission-terminals.md section 8, step 7), which it does
  # from the release after #3661's: true turns on the policy on its line's
  # absence (infra/fastpath_alerts.tf) and changes no node. The pin of the
  # first release that does makes it true, and a pin of one that does not
  # makes it false again. The policy sees nothing until a line is counted after
  # it is turned on (docs/runbooks/fastpath-deploy.md, "Turning the record
  # comparer on").
  fastpath_record_compare = true
  # The money settings (docs/design/fast-admission-widening.md (b), WS0 of
  # section 8.2): a lease needs effective trust tier 3 (1 since 2026-11-13,
  # with the lower tiers' allowances below), a tier-3 workspace's
  # allowance is $1,000 and a lease leaves at least $20 of the balance ($2
  # since 2026-11-20, at the floor below), in
  # microdollars. The startup script passes each as -required-tier,
  # -allowance and -floor (8af87998a and later take all three). A reset
  # alone keeps the unit's old arguments: each node takes them one at a
  # time, the other serving, by runbook fastpath-deploy.md's money settings
  # step 5 (leaving, its leases and the balancer drained, the unit stopped,
  # the startup script run again, the process's arguments read back), and
  # WS0's gate counts from the last node's restart. Every pilot workspace
  # passed fastpathctl ready at these values before this change but the
  # customer's, whose switch is off, so it takes today's path and cannot be
  # refused at the tier. Step 4: over the leases kept (seven days), the
  # largest lease under $4 and the lease spend far under a quarter of the
  # allowance; a lease tops up at most $10. Rollback: each value written
  # back as it was and each node taken the same way. Never remove an
  # attribute to go back: a node without one runs the release's default,
  # which for the floor is none and for the allowance bounds nothing.
  fastpath_required_tier = "1"
  fastpath_allowance     = "1000000000"
  # The floor, $2 since 2026-11-20 ($20 before; the design's (b), amended
  # that day). It is the headroom a new lease must leave outside leases for
  # the same workspace's synchronous requests, not a fraud control: the
  # required tier and the allowances are. A lease is taken whole or not at
  # all: the node's lease check refuses it unless the headroom is at least
  # the floor plus the whole amount asked, and an ask is about a minute of
  # the shard's spend, at least $0.01 and at most $10, so at $20 no balance
  # under about $20 was ever leased. Read on 2026-11-20
  # over seven days: of the workspaces at tier 1 or above left out for their
  # balance alone, 55 had traffic, about 20% of all requests, most of it
  # from balances under $5; the largest ordinary hold each could make (its
  # largest prompt and 16,384 output tokens at its models' highest credit
  # rates) was at most $0.50 for 51 of them and above $2 for one. A
  # synchronous hold above the headroom left, while leases hold the rest, is
  # answered 503 with Retry-After (TR_FASTPATH_LEASE_HEADROOM_503), which
  # the client may retry: nothing is admitted or charged wrongly.
  # Applying this changes the instances' metadata only. A node takes the
  # value when its unit starts again, one node at a time, the other
  # serving, by fastpath-deploy.md's "Lowering the floor", and until both
  # have, a lease is checked at whichever floor its owner runs. The enabler's
  # join and leave balances come down only after both nodes run it
  # (tests/test_fastpath_enabler_deploy.py holds the order). The way back
  # is "20000000" written here again, by reverting the change that lowered
  # it, after the enabler's balances are raised; never the attribute
  # removed, which would leave no floor at all.
  fastpath_floor = "2000000"
  # The lower tiers' allowances (docs/design/fast-admission-widening.md
  # (b)), in microdollars, each at most the tier above's: $250 for tier 2
  # (paid, owner identity approved) and $100 for tier 1 (paid, identity not
  # approved), Joseph's call on 2026-11-12. The exposure bound is the
  # allowance times 250 per workspace. They land with the pin of the first
  # release that takes -allowance-tier2 and -allowance-tier1 (#2542), and
  # the required tier is lowered to 1 in the same change. Only a node
  # created from the script that reads them takes them (15 and 16 were the
  # first; every node below runs it);
  # docs/runbooks/fastpath-deploy.md, "Lowering the required tier".
  # The enabler's tier is lowered after every node runs them.
  fastpath_allowance_tier2 = "250000000"
  fastpath_allowance_tier1 = "100000000"
  # The settle log's hedge (-settle-hedge, #2671): "" leaves the attribute
  # off, and a node runs its release's default (250ms); "0" turns the hedge
  # off. Set only with a pinned release that takes the flag, and only a node
  # created from the script that reads the attribute takes it, by the unit
  # rewrite in docs/runbooks/fastpath-deploy.md, "The settle log's hedge".
  fastpath_settle_hedge = ""
  fastpath_settle_hedge_metadata = {
    for name, value in { fastpath-settle-hedge = local.fastpath_settle_hedge } : name => value if value != ""
  }
  # What an owner does with a starved shard's leases (-starved-leases;
  # docs/design/billing-503-reduction-2026-11.md, option A): "" leaves the
  # attribute off, and a node runs its release's default (log: logged,
  # nothing closed); "close" turns it on, "off" silences it. Set only with
  # a pinned release that takes the flag, and only a node created from the
  # script that reads the attribute takes it, by the unit rewrite in
  # docs/runbooks/fastpath-deploy.md, "Starved leases".
  fastpath_starved_leases = ""
  fastpath_starved_leases_metadata = {
    for name, value in { fastpath-starved-leases = local.fastpath_starved_leases } : name => value if value != ""
  }
  # The decide path's read-through (-edge-decide-cache-wait,
  # docs/design/fast-admission-e2-decide.md decision 2): "" leaves the
  # attribute off, and a node runs its release's default, no wait; "100ms"
  # has a request whose cached key or credit entry is cold or stale wait,
  # on a timer of that length started after its first look, for the strong
  # read that fills it, rather than pass as cache.key. Set only with a
  # pinned release that takes the flag, and only a node created from the
  # script that reads the attribute takes it, by the unit rewrite in
  # docs/runbooks/fastpath-deploy.md, "The decide cache's wait". A node's
  # own value, its for_each entry's cache_wait below, takes this one's place
  # on that node alone; "" there leaves this one. So "0", or "" again, here
  # turns the wait off only where no node carries its own: the off switch is
  # every cache_wait "" (or "0") as well, and before pinning a release
  # without the flag, every value "", since "0" still passes it.
  fastpath_edge_decide_cache_wait = ""
  fastpath_edge_decide_cache_wait_metadata = {
    for name, value in { fastpath-edge-decide-cache-wait = local.fastpath_edge_decide_cache_wait } : name => value if value != ""
  }
}

# --- The topics and the auditor's subscriptions ---------------------------

# The settle log: an owner's records for a lease, in order on the lease's
# ordering key, published through the region's locational endpoint, so the
# topic stores its messages in that region.
resource "google_pubsub_topic" "fastpath_settle_log" {
  project                    = local.gcp_project_id
  name                       = "settle-log"
  message_retention_duration = "604800s"

  message_storage_policy {
    allowed_persistence_regions = [local.fastpath_region]
  }
}

# The record topic: each request's full record and each winner's outcome,
# unordered.
resource "google_pubsub_topic" "fastpath_records" {
  # 31 days (Pub/Sub's most), so a settled request's published record stays on
  # the topic until the stager stages it or the archive writes it: the auditor
  # writes a marked settle's generation record and key usage from that staged
  # full record
  # (docs/design/fast-admission-terminals.md section 4.3, step 6).
  project                    = local.gcp_project_id
  name                       = "records"
  message_retention_duration = "2678400s"

  message_storage_policy {
    allowed_persistence_regions = [local.fastpath_region]
  }
}

# The auditor's ordered subscription to the settle log. The ack deadline is
# the one the service's tests give it; the client extends it while a
# message is in hand. It keeps an unacknowledged message 31 days, Pub/Sub's
# most: a record that expired at the end of a lease's log would leave no gap,
# and its charge could be lost unseen
# (docs/design/fast-admission-and-batched-settlement.md section 4.8, Retention).
resource "google_pubsub_subscription" "fastpath_auditor" {
  project                    = local.gcp_project_id
  name                       = "auditor"
  topic                      = google_pubsub_topic.fastpath_settle_log.id
  enable_message_ordering    = true
  ack_deadline_seconds       = 10
  message_retention_duration = "2678400s"

  expiration_policy {
    ttl = "" # never expires for want of subscribers
  }
}

# The record stager's subscription to the record topic.
resource "google_pubsub_subscription" "fastpath_stager" {
  # 31 days (Pub/Sub's most): the auditor writes a marked settle's generation
  # record and key usage from the staged full record, so those are lost only if
  # both the stager and the records archive stay behind 31 days. Of a settle
  # that has no mark the router writes both itself
  # (typed_finalize_leased_result), and the staged record is for the pending
  # packs' tr_lease_record writes alone
  # (docs/design/fast-admission-terminals.md section 4.3, step 6).
  project                    = local.gcp_project_id
  name                       = "stager"
  topic                      = google_pubsub_topic.fastpath_records.id
  ack_deadline_seconds       = 10
  message_retention_duration = "2678400s"

  expiration_policy {
    ttl = ""
  }
}

# --- The archives (W7): every message of each topic, with its attributes
# --- and metadata, kept; the only way back for a lease stopped at a gap.

resource "google_storage_bucket" "fastpath_archive" {
  for_each = toset(["settle-log", "records"])

  project                     = local.gcp_project_id
  name                        = "tr-fastpath-archive-${each.key}-${local.gcp_project_id}"
  location                    = upper(local.fastpath_region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  # Nobody deletes or replaces a file of the settle log in its first 35 days:
  # longer than a lease can still be refilled (31 days, design section 4.8). A
  # refill cannot see that a file is gone. Google's docs of its Cloud Storage
  # subscriptions say that they write to a bucket with such a rule.
  dynamic "retention_policy" {
    for_each = each.key == "settle-log" ? [1] : []
    content {
      retention_period = 35 * 24 * 60 * 60
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

# Pub/Sub's service agent writes the archives.
resource "google_storage_bucket_iam_member" "fastpath_archive_writer" {
  for_each = google_storage_bucket.fastpath_archive

  bucket = each.value.name
  role   = "roles/storage.admin"
  member = local.fastpath_pubsub_agent
}

# The operators' account reads the settle log's archive, and nothing writes or
# deletes there but Pub/Sub: `fastpathctl refill` replays a lease stopped at a
# gap from it (docs/design/fast-admission-and-batched-settlement.md section
# 4.8, Retention). The records' archive stays closed to it.
resource "google_storage_bucket_iam_member" "fastpath_settle_log_archive_reader" {
  bucket = google_storage_bucket.fastpath_archive["settle-log"].name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:tr-ops-local@${local.gcp_project_id}.iam.gserviceaccount.com"
}

# The same command reads how far behind that archive's subscription is, so the
# account reads the project's metrics, which Google grants for a whole project
# alone. An owner granted it by hand on 2026-12-25, as the project's other
# roles (infra/README.md): the account that applies this root cannot.
resource "google_project_iam_member" "fastpath_ops_metrics_reader" {
  project = local.gcp_project_id
  role    = "roles/monitoring.viewer"
  member  = "serviceAccount:tr-ops-local@${local.gcp_project_id}.iam.gserviceaccount.com"
}

import {
  to = google_project_iam_member.fastpath_ops_metrics_reader
  id = "${local.gcp_project_id} roles/monitoring.viewer serviceAccount:tr-ops-local@${local.gcp_project_id}.iam.gserviceaccount.com"
}

resource "google_pubsub_subscription" "fastpath_archive" {
  # Each keeps an unacknowledged message 31 days (Pub/Sub's most). The settle
  # log's archive is the only way back for a lease stopped at a gap
  # (docs/design/fast-admission-and-batched-settlement.md section 4.8,
  # Retention). Of the records: a confirmed marked settle's generation record
  # and key usage are lost only if both the stager and the records archive stay
  # behind 31 days; of a settle that has no mark the router writes both itself
  # (typed_finalize_leased_result)
  # (docs/design/fast-admission-terminals.md section 4.3, step 6).
  for_each = {
    "settle-log" = { topic = google_pubsub_topic.fastpath_settle_log.id, retention = "2678400s" }
    "records"    = { topic = google_pubsub_topic.fastpath_records.id, retention = "2678400s" }
  }

  project = local.gcp_project_id
  name    = "${each.key}-archive"
  topic   = each.value.topic
  # Pub/Sub keeps a Cloud Storage subscription's deadline at its
  # max_duration whatever is asked for, so this says the same, and a plan is
  # clean. At 300 every apply asked again.
  ack_deadline_seconds       = 60
  message_retention_duration = each.value.retention

  expiration_policy {
    ttl = ""
  }

  # A file is written every max_duration, so a message waits up to that
  # long before it is in the archive and acknowledged. 60 s, the least
  # Pub/Sub allows: a lease stopped at a gap waits a minute for the archive,
  # not five, and the lag alert (ten minutes) keeps nine minutes for the
  # writer to fall behind before it pages. At 300 s the archive sat at five
  # minutes (p50 288 s, p99 301 s over a week) and one seven-minute stall in
  # Pub/Sub's writer during a burst paged (2026-12-06). It makes about five
  # times as many, smaller, files; the bytes are the same.
  cloud_storage_config {
    bucket          = google_storage_bucket.fastpath_archive[each.key].name
    filename_prefix = "${each.key}/"
    max_duration    = "60s"
    max_bytes       = 100000000

    avro_config {
      write_metadata = true
    }
  }

  depends_on = [google_storage_bucket_iam_member.fastpath_archive_writer]
}

# --- The nodes' identity, the key's secret, and the releases ---------------

resource "google_service_account" "fastpath_node" {
  project      = local.gcp_project_id
  account_id   = "tr-fastpath-node"
  display_name = "TrustedRouter fast admission node"
}

# The envelope key: a version is added by hand, pinned by number in the
# nodes' -key-secret (docs/runbooks/fastpath-key-rotation.md).
resource "google_secret_manager_secret" "fastpath_envelope_key" {
  project   = local.gcp_project_id
  secret_id = "fastpath-envelope-key"

  replication {
    auto {}
  }
}

# The internal token the edge checks, the same secret the control plane
# holds (scripts/deploy/secrets.sh creates it; it is not managed here).
resource "google_secret_manager_secret_iam_member" "fastpath_node_gateway_token" {
  project   = local.gcp_project_id
  secret_id = "trustedrouter-internal-gateway-token"
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.fastpath_node.member
}

resource "google_secret_manager_secret_iam_member" "fastpath_node_key" {
  project   = local.gcp_project_id
  secret_id = google_secret_manager_secret.fastpath_envelope_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.fastpath_node.member
}

resource "google_pubsub_topic_iam_member" "fastpath_node_publisher" {
  for_each = {
    "settle-log" = google_pubsub_topic.fastpath_settle_log.name
    "records"    = google_pubsub_topic.fastpath_records.name
  }

  project = local.gcp_project_id
  topic   = each.value
  role    = "roles/pubsub.publisher"
  member  = google_service_account.fastpath_node.member
}

resource "google_pubsub_subscription_iam_member" "fastpath_node_subscriber" {
  for_each = {
    "auditor" = google_pubsub_subscription.fastpath_auditor.name
    "stager"  = google_pubsub_subscription.fastpath_stager.name
  }

  project      = local.gcp_project_id
  subscription = each.value
  role         = "roles/pubsub.subscriber"
  member       = google_service_account.fastpath_node.member
}

# And may ask which topic each reads, as a node that is given its region's
# range does before it starts (settlelog.Reads).
resource "google_pubsub_subscription_iam_member" "fastpath_node_subscription_viewer" {
  for_each = {
    "auditor" = google_pubsub_subscription.fastpath_auditor.name
    "stager"  = google_pubsub_subscription.fastpath_stager.name
  }

  project      = local.gcp_project_id
  subscription = each.value
  role         = "roles/pubsub.viewer"
  member       = google_service_account.fastpath_node.member
}

resource "google_spanner_database_iam_member" "fastpath_node_database" {
  project  = local.gcp_project_id
  instance = google_spanner_instance.trusted_router.name
  database = "trusted-router"
  role     = "roles/spanner.databaseUser"
  member   = google_service_account.fastpath_node.member
}

# What a node does with the database: sessions, reads and writes.
# roles/spanner.databaseUser, above, also changes the schema, which no node
# does; its binding goes once every node is seen to work with this one
# (docs/runbooks/fastpath-deploy.md, "The nodes' database role"). It reaches
# every table: naming tables takes database roles in Spanner.
# Bootstrap: the deploy identity has no right to add a custom role, so an owner
# adds it once (the command is in the runbook), and it is imported here.
import {
  to = google_project_iam_custom_role.fastpath_data
  id = "projects/quill-cloud-proxy/roles/trustedRouterFastpathData"
}

resource "google_project_iam_custom_role" "fastpath_data" {
  project     = local.gcp_project_id
  role_id     = "trustedRouterFastpathData"
  title       = "TrustedRouter fast path data"
  description = "Read and write rows of the database; no schema, no IAM, no backups."
  stage       = "GA"
  permissions = [
    "spanner.databases.beginOrRollbackReadWriteTransaction",
    "spanner.databases.beginReadOnlyTransaction",
    "spanner.databases.read",
    "spanner.databases.select",
    "spanner.databases.write",
    "spanner.sessions.create",
    "spanner.sessions.delete",
    "spanner.sessions.get",
  ]
}

resource "google_spanner_database_iam_member" "fastpath_node_data" {
  project  = local.gcp_project_id
  instance = google_spanner_instance.trusted_router.name
  database = "trusted-router"
  role     = google_project_iam_custom_role.fastpath_data.id
  member   = google_service_account.fastpath_node.member
}

# The nodes' project-level roles, roles/logging.logWriter and
# roles/monitoring.metricWriter, are granted by hand (docs/runbooks/
# fastpath-p0.md): the deploy identity that applies this does not edit the
# project's IAM policy, by design.

# The releases: fastpath-release.yml uploads each CI-passed main commit's
# binaries under fastpath/<commit>/; the nodes read the one named above.
# The workflow never overwrites a published object (it uploads with
# --if-generation-match=0), and the nodes check what they download against
# the digests pinned above, but anything holding the bucket's admin role can
# still overwrite or delete an object. So the bucket keeps every object's
# earlier generations: with versioning, an overwrite or a delete leaves the
# object before it as a noncurrent version, readable by its generation,
# for a year. Every live release is kept, whatever its age: any of them may
# be pinned again, a rollback included, and a release a node is pinned to
# must stay readable for the node's next reset. Pruning releases no pin can
# name is a separate decision (a release is about 140 MB).
resource "google_storage_bucket" "fastpath_releases" {
  project                     = local.gcp_project_id
  name                        = local.fastpath_release_bucket
  location                    = upper(local.fastpath_region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      with_state                 = "ARCHIVED"
      days_since_noncurrent_time = 365
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "fastpath_releases_writer" {
  bucket = google_storage_bucket.fastpath_releases.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:tr-deploy@${local.gcp_project_id}.iam.gserviceaccount.com"
}

resource "google_storage_bucket_iam_member" "fastpath_releases_reader" {
  bucket = google_storage_bucket.fastpath_releases.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.fastpath_node.member
}

# --- The nodes ---------------------------------------------------------------

# Each node in a zone of its own, on the default network's subnet of its region
# behind that region's NAT (us-central1's tr-nat, and
# fastpath_second_region_nat.tf), no external address; the network's
# default-allow-internal rule lets the fleet reach port 8080, and
# fastpath_door_firewall.tf says who else. A node is
# replaced, never restarted in place, once it holds leases
# (docs/runbooks/fastpath-deploy.md); at P0 it holds none. Nothing counts
# the nodes: front doors find owners and peers in the membership table,
# auditor members share the subscriptions, and the edge's firewall rule
# names the nodes' service account.
resource "google_compute_instance" "fastpath_node" {
  # 3 and 4 took the places of 1 and 2 on 2026-10-20, with the edge on
  # (docs/runbooks/fastpath-deploy.md, "Turning the edge on"); 5 and 6 took
  # the places of 3 and 4 the same way, with the routing snapshot and the
  # shadow on (local.fastpath_edge_snapshot), which the script 3 and 4 ran,
  # from before #1969, read neither of. Each replaced pair was marked
  # leaving and drained, left the edge backend (local.fastpath_edge_retiring)
  # one apply before its removal, then was removed. 7 and 8 took the places
  # of 5 and 6 the same way, with the edge policy's attributes (stage I1),
  # which the script 5 and 6 ran, from before I1, read neither of. 9 and 10
  # took the places of 7 and 8 the same way, with the decide attribute
  # (stage I2, "false" until the I2 switch), which the script 7 and 8 ran,
  # from before I2, did not read; 7 and 8 were drained, left the edge
  # backend one apply before their removal, then were removed.
  #
  # 11 and 12 took the places of 9 and 10 the same way, on four cores rather
  # than two: at 1,000 generations a second (2026-11-04, P1's runs on
  # tr-fastpath-loadgen) the two-core nodes reached 77% CPU with the
  # authorize p99 at 64 ms; on four cores five minutes at that rate held,
  # the p99 at 27 ms and every audit clean. The same script, release and
  # metadata; 9 and 10 were drained, left the edge backend one apply before
  # their removal, then were removed.
  #
  # 13 and 14 took the places of 11 and 12 the same way, for the money
  # settings (#2354): the script 11 and 12 ran, from before it, passed none
  # of -required-tier, -allowance or -floor from their attributes. The same
  # release and metadata; 11 and 12 were drained, left the edge backend one
  # apply before their removal, then were removed.
  #
  # 15 and 16 took the places of 13 and 14 the same way, for the lower
  # tiers' allowances (#2542): the script 13 and 14 ran, from before it,
  # passed neither -allowance-tier2 nor -allowance-tier1 from their
  # attributes. The same release and metadata; 13 and 14 were drained, left
  # the edge backend one apply before their removal, then were removed.
  #
  # 17 and 18 took the places of 15 and 16 the same way, for the settle
  # log's hedge (#2671), starved leases (#2906) and the decide cache's wait
  # (#2903): the script 15 and 16 ran, from before them, passed none of
  # -settle-hedge, -starved-leases or -edge-decide-cache-wait from their
  # attributes, and checked no release against its pinned digests (#2668).
  # The same release and metadata; 15 and 16 were drained, left the edge
  # backend one apply before their removal, then were removed.
  #
  # 19 and 20 take the places of 17 and 18 the same way, for the settle
  # writer (-write-settles) and the longer stop: the script 17 and 18 run,
  # from before them, passes no such flag and ends a stopping node after
  # 30 s. 19 was made first and alone, and 20 by this line once 19 had been
  # verified and had served for an hour with nothing paged: a router tries
  # two of the serving members' addresses for a call, by their rows, so two
  # new nodes that failed the same way at once could be both of a call's two
  # (docs/runbooks/fastpath-deploy.md, "A flag the unit passes"). Then 17 and
  # 18 are drained, leave the edge backend one apply before their removal,
  # and are removed.
  #
  # 21 and 22 take the places of 19 and 20 the same way, to run without root
  # (#3918): the script 19 and 20 were made with has no DynamicUser. 21 was made
  # first and alone, and 22 by a change of its own, once 21 had been verified
  # and had served for an hour with nothing paged. 19 and 20 were drained one at a
  # time, left the edge backend in one apply, and were removed by a change each.
  #
  # 23 and 24 take the places of 21 and 22 the same way, to know their region's
  # range (#4105): the script 21 and 22 were made with, from before #3990, passes
  # no -region-range from their attributes. 23 was made first and alone, and 24 by a
  # change of its own, once 23 had been verified and had served for an hour with
  # nothing paged. 21 and 22 were drained one at a time, left the edge backend in one
  # apply, and were removed by a change each. Each node is in a zone of its
  # own, 24 in us-central1-f, also while they stand beside those they replace: the
  # control plane tries two nodes a call, so with two of them in one zone the loss of
  # that zone could take both tries.
  #
  # 25 and 26 are the second region's (docs/design/fast-admission-regions.md,
  # section 9, step 8). They are behind no balancer (local.fastpath_edge_regions) and
  # not in the control plane's list (TR_FASTPATH_CELLS), so no customer's request
  # reaches them: each one's own check asks it a few things every minute. 26 came by a
  # change of its own, once 25 had been verified and had run for an hour with nothing
  # paged.
  #
  # cache_wait is the node's own fastpath-edge-decide-cache-wait: "" adds
  # nothing, so the node carries local.fastpath_edge_decide_cache_wait's
  # value or none; "0" or 1ms to 250ms is the node's alone and takes the
  # fleet value's place. Only a node from 17 on runs the script that reads
  # the attribute, so only such a node carries one, and the decide path must
  # be on (tests/test_fastpath_edge_decide_cache_wait.py). Every entry names
  # cache_wait, so the entries share one shape. 17 carried 100ms first, the
  # canary of docs/runbooks/fastpath-deploy.md, "The decide cache's wait"
  # step 2, read beside 18 for an hour (step 3). The nodes that have taken
  # their places since carry the same value.
  for_each = {
    "tr-fastpath-23" = { zone = "us-central1-c", machine_type = "e2-standard-4", cache_wait = "100ms" }
    "tr-fastpath-24" = { zone = "us-central1-f", machine_type = "e2-standard-4", cache_wait = "100ms" }
    "tr-fastpath-25" = { zone = "us-east4-a", machine_type = "e2-standard-4", cache_wait = "100ms" }
    "tr-fastpath-26" = { zone = "us-east4-b", machine_type = "e2-standard-4", cache_wait = "100ms" }
  }

  project      = local.gcp_project_id
  name         = each.key
  zone         = each.value.zone
  machine_type = each.value.machine_type

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
    }
  }

  network_interface {
    network    = "default"
    subnetwork = "default"
    # No access_config: no external address.
  }

  service_account {
    email  = google_service_account.fastpath_node.email
    scopes = ["cloud-platform"]
  }

  # The node's own cache_wait comes after the fleet's decide cache wait, so
  # it takes that value's place; "" adds nothing.
  metadata = merge({
    enable-oslogin               = "TRUE"
    fastpath-release             = local.fastpath_release
    fastpath-release-sha256      = local.fastpath_release_sha256
    fastpath-release-sums-sha256 = local.fastpath_release_sums_sha256
    fastpath-edge-upstream       = local.fastpath_edge_upstream
    fastpath-edge-token-secret   = local.fastpath_edge_token_secret
    fastpath-fleet-audit         = local.fastpath_fleet_audit ? "true" : "false"
    fastpath-required-tier       = local.fastpath_required_tier
    fastpath-allowance           = local.fastpath_allowance
    fastpath-floor               = local.fastpath_floor
    fastpath-allowance-tier2     = local.fastpath_allowance_tier2
    fastpath-allowance-tier1     = local.fastpath_allowance_tier1
  }, local.fastpath_edge_snapshot, local.fastpath_starved_leases_metadata, local.fastpath_edge_decide_cache_wait_metadata, { for name, value in { fastpath-edge-decide-cache-wait = each.value.cache_wait } : name => value if value != "" }, local.fastpath_settle_hedge_metadata, local.fastpath_zones[each.value.zone].metadata)

  metadata_startup_script = templatefile("${path.module}/fastpath_node_startup.sh.tftpl", {
    release_bucket = local.fastpath_zones[each.value.zone].release_bucket
    region         = local.fastpath_zones[each.value.zone].region
    topics         = join(",", local.fastpath_zones[each.value.zone].topics)
    subscriptions  = join(",", local.fastpath_zones[each.value.zone].subscriptions)
    database       = local.fastpath_database
    project        = local.gcp_project_id
    key_secret     = "projects/${local.gcp_project_id}/secrets/${google_secret_manager_secret.fastpath_envelope_key.secret_id}/versions/1"
    edge_port      = local.fastpath_edge_port
  })

  labels = {
    service = "fastpath"
    stage   = "p0"
  }

  allow_stopping_for_update = true

  lifecycle {
    # A node is replaced, never restarted in place, and the new one starts
    # first (docs/runbooks/fastpath-deploy.md): a startup-script change
    # reaches the fleet through nodes added under new names and the old
    # ones drained and removed, not through a same-name replacement that
    # takes both down at once. A node keeps the script it was created
    # with; the pin, the edge's attributes and the snapshot's are metadata,
    # applied in place, read when the script next runs.
    # The cost: a script change is not drift here, so a node created
    # before it runs the old script while the plan is clean and its
    # binary matches the pin; which script a node runs is read from the
    # instance (docs/runbooks/fastpath-deploy.md, "Turning the edge on").
    ignore_changes = [metadata_startup_script]

    # A node whose script verifies its release refuses a release without
    # its pinned digests, so a pin lands with them or not at all.
    precondition {
      condition     = local.fastpath_release_digests_ok
      error_message = "local.fastpath_release_digests has no well-formed fastpath and sha256sums digests for local.fastpath_release; copy them from the release's published SHA256SUMS (docs/runbooks/fastpath-deploy.md, \"Pinning a release\")."
    }
  }

  depends_on = [
    google_spanner_database_iam_member.fastpath_node_data,
    google_pubsub_subscription_iam_member.fastpath_node_subscriber,
    google_pubsub_subscription_iam_member.fastpath_node_subscription_viewer,
    google_storage_bucket_iam_member.fastpath_releases_reader,
    google_pubsub_subscription_iam_member.fastpath_second_subscriber,
    google_pubsub_subscription_iam_member.fastpath_second_subscription_viewer,
    google_storage_bucket_iam_member.fastpath_second_releases_reader,
  ]
}

# --- The load generator ------------------------------------------------------

# One machine of its own for the edge's 1,000 a second run, so the run does
# not measure a generator beside the front door and owner it drives (P1's
# results, "Next"). It runs no node unit and joins no membership: its script
# only installs the pinned release's loadgen, fastpathwatch and load mix, and
# the run is started by hand over OS Login (docs/runbooks/fastpath-p1.md),
# and reaches the front doors' port by the default-allow-internal rule.
#
# It has an account of its own, which reads the release bucket and nothing
# else: what a run needs beyond that is granted for the run, with an end
# (docs/runbooks/fastpath-p1.md, "Before a run"). It is stopped between
# runs: local.fastpath_loadgen_running = true starts it, by a reviewed
# change, and while it is false every apply stops a machine left on.
# local.fastpath_loadgen = false removes it.
locals {
  fastpath_loadgen         = true
  fastpath_loadgen_running = false
}

resource "google_service_account" "fastpath_loadgen" {
  project      = local.gcp_project_id
  account_id   = "tr-fastpath-loadgen"
  display_name = "TrustedRouter fast path load generator"
}

resource "google_storage_bucket_iam_member" "fastpath_releases_loadgen_reader" {
  bucket = google_storage_bucket.fastpath_releases.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.fastpath_loadgen.member
}

resource "google_compute_instance" "fastpath_loadgen" {
  count = local.fastpath_loadgen ? 1 : 0

  project      = local.gcp_project_id
  name         = "tr-fastpath-loadgen"
  zone         = "us-central1-c"
  machine_type = "e2-standard-8"

  desired_status = local.fastpath_loadgen_running ? "RUNNING" : "TERMINATED"

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
    }
  }

  network_interface {
    network    = "default"
    subnetwork = "default"
    # No access_config: no external address.
  }

  service_account {
    email  = google_service_account.fastpath_loadgen.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    enable-oslogin               = "TRUE"
    fastpath-release             = local.fastpath_release
    fastpath-release-sums-sha256 = local.fastpath_release_sums_sha256
  }

  # The tools are verified as a node verifies its release
  # (infra/fastpath_node_startup.sh.tftpl): SHA256SUMS against the digest
  # pinned beside the release, each tool against SHA256SUMS, all in a
  # staging directory before any is installed; any failure installs nothing.
  metadata_startup_script = <<-EOT
    #!/bin/bash
    set -euo pipefail
    attribute() { curl -sf -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }
    release="$(attribute fastpath-release)"
    sums_sha256="$(attribute fastpath-release-sums-sha256 || true)"
    refuse() {
      echo "fastpath-loadgen: release $release failed verification: $1; nothing installed" | systemd-cat -t fastpath-loadgen -p err
      exit 1
    }
    [[ $release =~ ^[0-9a-f]{40}$ ]] || refuse "fastpath-release is not a 40-character commit"
    [[ $sums_sha256 =~ ^[0-9a-f]{64}$ ]] || refuse "fastpath-release-sums-sha256 is not a pinned sha256 digest"
    install -d /opt/fastpath
    rm -rf /opt/fastpath/.stage.*
    stage="$(mktemp -d /opt/fastpath/.stage.XXXXXX)"
    trap 'rm -rf "$stage"' EXIT
    gcloud storage cp "gs://${google_storage_bucket.fastpath_releases.name}/fastpath/$release/SHA256SUMS" "$stage/SHA256SUMS" \
      || refuse "its SHA256SUMS could not be read"
    sums_got="$(sha256sum < "$stage/SHA256SUMS" | cut -d' ' -f1)"
    [ "$sums_got" = "$sums_sha256" ] || refuse "its SHA256SUMS has sha256 $sums_got, not the pinned $sums_sha256"
    for tool in loadgen fastpathwatch load-mix.json; do
      want="$(awk -v name="$tool" '$2 == name { print $1 }' "$stage/SHA256SUMS")"
      [[ $want =~ ^[0-9a-f]{64}$ ]] || refuse "its SHA256SUMS does not list one sha256 digest for $tool"
      gcloud storage cp "gs://${google_storage_bucket.fastpath_releases.name}/fastpath/$release/$tool" "$stage/$tool" \
        || refuse "$tool could not be read"
      got="$(sha256sum < "$stage/$tool" | cut -d' ' -f1)"
      [ "$got" = "$want" ] || refuse "$tool has sha256 $got, not SHA256SUMS's $want"
    done
    for tool in loadgen fastpathwatch load-mix.json; do
      chmod 0755 "$stage/$tool"
      mv "$stage/$tool" "/opt/fastpath/$tool"
    done
    echo "$release" > /opt/fastpath/release
  EOT

  labels = {
    service = "fastpath"
    stage   = "loadgen"
  }

  allow_stopping_for_update = true

  lifecycle {
    # metadata_startup_script forces a new instance when it changes, and
    # infra-apply refuses any plan that replaces a resource
    # (scripts/deploy/check_terraform_plan.py), so the generator, like the
    # nodes, keeps the script it was created with: the verifying script
    # above reaches it when it is next created (replaced by an owner's
    # `terraform apply -replace`, or deleted by hand and recreated by the
    # next apply). Its pin and digest are metadata, applied in place.
    ignore_changes = [metadata_startup_script]

    precondition {
      condition     = local.fastpath_release_digests_ok
      error_message = "local.fastpath_release_digests has no well-formed fastpath and sha256sums digests for local.fastpath_release; copy them from the release's published SHA256SUMS (docs/runbooks/fastpath-deploy.md, \"Pinning a release\")."
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.fastpath_releases_loadgen_reader,
  ]
}
