# Did the caller select this provider?

Look for `gateway.provider_choice ` in GCP Cloud Logging. The suffix is a
JSON object. Example Logs Explorer filter (set a short time range first):

```
(resource.type="cloud_run_revision" AND textPayload:"gateway.provider_choice ")
OR (log_id("fastpath_journal") AND jsonPayload.MESSAGE:"gateway.provider_choice ")
```

Use distinct `generation_id` for a count. Join to `tr.activity_generations.generation_id`
in a bounded activity window to get requested model, served model, provider,
workspace and tokens. The event describes a successful authorization, **not**
successful inference; use the settled generation for the latter. `primary` is
the first authorized provider, not necessarily the provider that served.
`eligible_providers` counts distinct providers in the returned candidates.

| Inbound params | What the evidence supports |
|---|---|
| `{"only":["venice"]}` | Only Venice was requested. |
| `{"order":["venice","chutes"]}` | Venice was preferred, not exclusively requested. |
| `{"order":["venice"],"allow_fallbacks":false}` | Venice was ordered first and fallback was explicitly disabled. |
| `{"ignore":["venice"]}` | Venice was excluded. |
| `{}` and one eligible provider | No provider controls observed. Do not count this as a caller pin. Check the requested model for provider-specific IDs. |

An explicit `models` fallback list is recorded in order if all IDs are in the
catalog. Read the primary requested model from the settled generation.
Provider lists preserve order and explicit empties; names are case/spacing normalized.
Group aliases such as `google` are preserved, not a single-company pin.
Omitted fallback flags are distinct from explicit true and false. The
top-level spelling is recorded as `top_level_allow_fallbacks`. Privacy,
sort, usage and parameter requirements are recorded only from known values.
Price, geography and performance filters are recorded by presence, not value.
Do not classify an `unrecorded` or `projection_unavailable` field as a default.

The Go edge's line (`"source":"go"`) is capped per node: at most 20 lines a
second (a burst of 20) are admitted, so at most 620 in any 30 s. With the
backlog a stalled log can leave (40 queued and the one being written), at
most 661 reach the node's journal in any 30 s, about 6.6% of journald's
default limit of 10000, so a burst or a load run cannot flood the journal
and silence its alert lines. One writer off the request path writes the
line; an answer past the cap, or one the writer's queue cannot take because
the log is stalled, writes no line and is counted in that node's
per-minute decide line, `fastpath edge decide: ... provider_choice_dropped={...}`,
by `over_cap` and `queue_full` (`{}` when none were dropped). For a minute
and node whose count is not `{}`, Go counts from this query are lower
bounds. `fastpathwatch edge` sums the drops under
`decide.by_name.provider_choice_dropped`. The Python line (`"source":"python"`)
is not capped.

The source is what the enclave sent to authorization, before control-plane
defaults or affinity. An SDK or gateway can supply these controls; the event
does not prove a human chose them. Missing events (including all pre-release
traffic), expired logs and unobserved paths mean **unknown**, not unpinned.
The projection is operational logging, not a ClickHouse column. It does not
log prompts, outputs, keys, request bodies, arbitrary parameters or user tags.
