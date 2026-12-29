"""The fast path's money settings (docs/design/fast-admission-widening.md,
(b)): the node's -required-tier, -allowance, -floor, -allowance-tier2 and
-allowance-tier1, passed by the startup script from instance metadata alone,
and the floor held against the runtime catalog's prices."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.terraform_eval import Infra
from tests.test_fastpath_p1 import _command_flags, _source_at, _unit_flags
from trusted_router import authorize_candidates, catalog
from trusted_router.pricing import _flat_tier
from trusted_router.provider_contracts import OPENAI_ULTRAFAST_BASE_MODELS

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra" / "fastpath_node_startup.sh.tftpl"

# The pinned-source check may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")

_MONEY_ATTRIBUTES = ("fastpath-required-tier", "fastpath-allowance", "fastpath-floor")
# The lower tiers' allowances: "0" or absent passes nothing, so they reach
# the unit only once set, and the pinned release must take them only then.
_TIER_ATTRIBUTES = {"fastpath-allowance-tier2": "allowance-tier2", "fastpath-allowance-tier1": "allowance-tier1"}

# WS0's values (tier 3 only), which the deploy runbook's money settings
# section names; the tier-3 allowance is unchanged since.
WS0_REQUIRED_TIER = 3
ALLOWANCE = 1_000_000_000
WS0_FLOOR = 20_000_000
# Today's: the required tier lowered to 1, with the lower tiers' allowances
# (2026-11-12), which the runbook's "Lowering the required tier" names, and
# the floor lowered to $2 (2026-11-20), which its "Lowering the floor" does.
REQUIRED_TIER = 1
ALLOWANCE_TIER2 = 250_000_000
ALLOWANCE_TIER1 = 100_000_000
FLOOR = 2_000_000
# OpenAI's Ultrafast tier costs up to six times its model's price, so one hold
# of these passes the floor, even for a short prompt (reviewed 2026-12-29).
# What that costs is availability, not money: leases cannot be combined, so a
# workspace whose credit is spread over leases that each have less than the
# hold left is answered 503 with Retry-After, with more than the hold unspent,
# until a lease goes idle (ten minutes). Long prompts do the same today, for
# which no floor or top-up has room: up to $23 on the plain GPT-6 Astra. A
# floor for these would keep every small workspace off the fast path, for
# every model. No charge or admission is wrong. Each hold still fits in the
# largest top-up, so a workspace with the credit for a new lease is served.
PAST_THE_FLOOR = frozenset(OPENAI_ULTRAFAST_BASE_MODELS)
# A hold's output budget, which the floor must leave room for once:
# authorize_candidates.HOLD_OUTPUT_TOKENS, the most output a catalog
# request's credit hold prices.
HOLD_OUTPUT_TOKENS = 16_384


def _go_int(literal: str) -> int:
    literal = literal.replace("_", "").strip()
    shifted = re.fullmatch(r"(\d+)\s*<<\s*(\d+)", literal)
    return int(shifted.group(1)) << int(shifted.group(2)) if shifted else int(literal)


def _bounds() -> tuple[int, int, int]:
    """The release's bounds, read from service.go: the allowance's least
    (the owner's largest top-up), the least floor but none, and the most of
    either."""
    source = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    top_up = re.search(r"TopUps: owner\.TopUps\{[^}]*?\bMax:\s*([\d_]+)", source, re.S)
    least_floor = re.search(r"^\s*MinFloor int64 = ([\d_]+)$", source, re.M)
    most = re.search(r"^\s*MaxMoney int64 = ([\d_<\s]+)$", source, re.M)
    assert top_up and least_floor and most
    return _go_int(top_up.group(1)), _go_int(least_floor.group(1)), _go_int(most.group(1))


def _run_money_block(**attributes: str) -> subprocess.CompletedProcess[str]:
    """The startup script's money block, run by bash with the instance's
    attributes given."""
    script = SCRIPT.read_text(encoding="utf-8")
    start = script.index('required_tier="$(attribute fastpath-required-tier)"')
    block = script[start:script.index("# The edge's routing snapshot and shadow comparator", start)]
    # Rendered as it stands: the block has no template interpolation.
    assert "${" not in block and "%{" not in block
    stub = (
        'attribute() { local name="A_${1//-/_}"; printf "%s" "${!name:-}"; }\n'
        "systemd-cat() { cat >&2; }\n"
    )
    env = {"PATH": "/usr/bin:/bin", **{"A_" + name.replace("-", "_"): value for name, value in attributes.items()}}
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + block + 'printf "%s" "$money_flags"'],
        capture_output=True, text=True, env=env, check=False,
    )


def _flags(**attributes: str) -> list[str]:
    ran = _run_money_block(**attributes)
    assert ran.returncode == 0, (attributes, ran.stderr)
    return ran.stdout.split()


def _refused(why: str, **attributes: str) -> None:
    ran = _run_money_block(**attributes)
    assert ran.returncode == 1, (attributes, ran.stdout)
    assert why in ran.stderr, (attributes, ran.stderr)


def test_without_the_attributes_the_unit_passes_no_money_flag() -> None:
    """Absent, the node runs the release's defaults, today's values."""
    assert _flags() == []
    assert _flags(**dict.fromkeys(_MONEY_ATTRIBUTES, "")) == []
    assert _flags(**dict.fromkeys(_TIER_ATTRIBUTES, "")) == []


def test_the_tier_allowances_pass_only_when_set_and_not_zero() -> None:
    """A lower tier's allowance at "0", none, passes no flag, as absent does,
    so the release's default, none, holds; set, each follows the others in
    the unit's order."""
    assert _flags(**dict.fromkeys(_TIER_ATTRIBUTES, "0")) == []
    assert _flags(**{"fastpath-required-tier": "3", "fastpath-allowance": str(ALLOWANCE),
                     "fastpath-floor": str(WS0_FLOOR), **dict.fromkeys(_TIER_ATTRIBUTES, "0")}) == [
        "-required-tier", "3", "-allowance", "1000000000", "-floor", "20000000"]
    assert _flags(**{"fastpath-allowance": str(ALLOWANCE), "fastpath-allowance-tier2": "100000000",
                     "fastpath-allowance-tier1": "25000000"}) == [
        "-allowance", "1000000000", "-allowance-tier2", "100000000", "-allowance-tier1", "25000000"]
    assert _flags(**{"fastpath-allowance-tier2": "100000000", "fastpath-allowance-tier1": "0"}) == [
        "-allowance-tier2", "100000000"]
    # Absent, the allowance is the release's 1 << 50, which bounds tier 2's.
    assert _flags(**{"fastpath-allowance-tier2": str(1 << 50)}) == ["-allowance-tier2", str(1 << 50)]
    # Equal tiers are in order.
    assert _flags(**{"fastpath-allowance": "10000000", "fastpath-allowance-tier2": "10000000",
                     "fastpath-allowance-tier1": "10000000"}) == [
        "-allowance", "10000000", "-allowance-tier2", "10000000", "-allowance-tier1", "10000000"]


def test_the_script_holds_the_tier_allowances_to_the_releases_bounds_and_order() -> None:
    """A lower tier's allowance the release would refuse, out of the
    allowance's bounds or above the tier above's, stops the script first."""
    least_allowance, _least_floor, most = _bounds()
    for value in (str(least_allowance - 1), str(most + 1), "1000", "00", "0100000000", "1e8", "-100000000",
                  "100000000 -roles auditor", "9" * 17, "$100"):
        _refused("fastpath-allowance-tier2 is 0, 10000000 to the allowance", **{"fastpath-allowance-tier2": value})
        _refused("fastpath-allowance-tier1 is 0, 10000000 to the tier-2 allowance",
                 **{"fastpath-allowance-tier2": str(most), "fastpath-allowance-tier1": value})
    _refused("fastpath-allowance-tier2 is 0, 10000000 to the allowance",
             **{"fastpath-allowance": str(ALLOWANCE), "fastpath-allowance-tier2": str(ALLOWANCE + 1)})
    _refused("fastpath-allowance-tier1 is 0, 10000000 to the tier-2 allowance",
             **{"fastpath-allowance-tier2": "100000000", "fastpath-allowance-tier1": "100000001"})
    # Tier 1 with tier 2 at none, or absent, is above it.
    for tier2 in ("0", ""):
        _refused("fastpath-allowance-tier1 is 0, 10000000 to the tier-2 allowance",
                 **{"fastpath-allowance-tier2": tier2, "fastpath-allowance-tier1": "25000000"})


def test_terraform_sets_the_tier_allowances_with_a_release_that_takes_them() -> None:
    """Terraform lowers the required tier to 1 with both lower tiers'
    allowances set, each at most the tier above's, and pins a release whose
    command takes their flags, so the unit never passes a flag the binary
    refuses."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert re.search(rf'^\s*fastpath_required_tier\s*=\s*"{REQUIRED_TIER}"$', tf, re.M)
    head = _command_flags((ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8"))
    assert set(_TIER_ATTRIBUTES.values()) <= head, sorted(set(_TIER_ATTRIBUTES.values()) - head)
    script = SCRIPT.read_text(encoding="utf-8")
    pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
    assert pinned
    taken = _command_flags(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
    for attribute, flag in _TIER_ATTRIBUTES.items():
        local = attribute.replace("-", "_")
        value = re.search(rf'^\s*{local}\s*=\s*"(\d+)"$', tf, re.M)
        assert value, local
        assert re.search(rf"^\s*{attribute}\s*=\s*local\.{local}$", tf, re.M), attribute
        assert f"$(attribute {attribute})" in script, attribute
        assert flag not in _unit_flags(script)
        assert flag in taken, flag
    assert re.search(rf'^\s*fastpath_allowance_tier2\s*=\s*"{ALLOWANCE_TIER2}"$', tf, re.M)
    assert re.search(rf'^\s*fastpath_allowance_tier1\s*=\s*"{ALLOWANCE_TIER1}"$', tf, re.M)
    assert ALLOWANCE_TIER1 <= ALLOWANCE_TIER2 <= ALLOWANCE
    assert _flags(**{
        "fastpath-required-tier": str(REQUIRED_TIER),
        "fastpath-allowance": str(ALLOWANCE),
        "fastpath-floor": str(FLOOR),
        "fastpath-allowance-tier2": str(ALLOWANCE_TIER2),
        "fastpath-allowance-tier1": str(ALLOWANCE_TIER1),
    }) == ["-required-tier", "1", "-allowance", "1000000000", "-floor", "2000000",
           "-allowance-tier2", "250000000", "-allowance-tier1", "100000000"]


def test_terraform_sets_the_floor_this_file_holds_to_the_catalog() -> None:
    """Terraform's floor is the one the catalog check below is made against,
    written once and as an attribute of every node, so a floor changed in
    Terraform alone fails here and the check is read again."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert re.findall(r'^\s*fastpath_floor\s*=\s*"(\d+)"$', tf, re.M) == [str(FLOOR)]
    assert re.search(r"^\s*fastpath-floor\s*=\s*local\.fastpath_floor$", tf, re.M)
    assert FLOOR < WS0_FLOOR


def test_the_attributes_render_the_flags_in_the_units_order() -> None:
    assert _flags(**{
        "fastpath-required-tier": str(WS0_REQUIRED_TIER),
        "fastpath-allowance": str(ALLOWANCE),
        "fastpath-floor": str(WS0_FLOOR),
    }) == ["-required-tier", "3", "-allowance", "1000000000", "-floor", "20000000"]
    assert _flags(**{"fastpath-required-tier": "3"}) == ["-required-tier", "3"]
    assert _flags(**{"fastpath-allowance": str(ALLOWANCE)}) == ["-allowance", "1000000000"]
    assert _flags(**{"fastpath-floor": "0"}) == ["-floor", "0"]
    assert _flags(**{"fastpath-floor": str(WS0_FLOOR)}) == ["-floor", "20000000"]
    assert _flags(**{"fastpath-floor": str(FLOOR)}) == ["-floor", "2000000"]


def test_the_script_holds_each_value_to_the_releases_bounds() -> None:
    """A value the release would refuse, which would stop the whole process
    restarted into the same refusal, stops the script first; each bound,
    read from the release's source, passes at its edge."""
    least_allowance, least_floor, most = _bounds()
    assert (least_allowance, least_floor, most) == (10_000_000, 1_000_000, 1 << 50)
    for tier in ("0", "1", "2", "3"):
        assert _flags(**{"fastpath-required-tier": tier}) == ["-required-tier", tier]
    for tier in ("4", "-1", "three", " 3", "03", "3 -roles auditor"):
        _refused("fastpath-required-tier is 0 to 3", **{"fastpath-required-tier": tier})
    for allowance in (least_allowance, most):
        assert _flags(**{"fastpath-allowance": str(allowance)}) == ["-allowance", str(allowance)]
    for allowance in (str(least_allowance - 1), str(most + 1), "0", "1000", "01000000000", "1e9", "-1000000000",
                      "1000000000 -roles auditor", "9" * 17, "$1000"):
        _refused("fastpath-allowance is 10000000 to 1125899906842624", **{"fastpath-allowance": allowance})
    for floor in ("0", str(least_floor), str(most)):
        assert _flags(**{"fastpath-floor": floor}) == ["-floor", floor]
    for floor in (str(least_floor - 1), str(most + 1), "20", "00", "-1", "020000000", "2e7", "9" * 17):
        _refused("fastpath-floor is 0, 1000000 to 1125899906842624", **{"fastpath-floor": floor})


def test_the_money_flags_wait_for_metadata_and_a_release_that_takes_them() -> None:
    """The money flags reach the unit only from instance metadata, after
    every other flag; HEAD's command takes them, and once Terraform sets any
    of the attributes the pinned release must take them too: a flag it does
    not take stops the node before either role starts."""
    script = SCRIPT.read_text(encoding="utf-8")
    for attribute in _MONEY_ATTRIBUTES:
        assert f"$(attribute {attribute})" in script, attribute
    unit_line = re.search(r"^  -subscriptions \$\{subscriptions\} \$edge_flags \$snapshot_flags( \$\w+)*$",
                          script, re.M)
    assert unit_line and "$money_flags" in unit_line.group(0).split(), unit_line
    flags = {"required-tier", "allowance", "floor"}
    assert not flags & _unit_flags(script)
    head = _command_flags((ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8"))
    assert flags <= head, sorted(flags - head)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    if any(attribute in tf for attribute in _MONEY_ATTRIBUTES):
        pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
        assert pinned
        taken = _command_flags(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
        assert flags <= taken, sorted(flags - taken)


def test_the_runbook_names_the_designs_values_in_order() -> None:
    """The deploy runbook's steps carry WS0's values, the design's, and run
    in the design's order: the provisioner's bypass, ready for each pilot
    workspace, LeaseReserved, then the re-pin. Its way back writes values
    back and never removes an attribute, which would leave no floor."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = runbook[runbook.index("## The money settings"):]
    section = section[:section.index("\n## ")]
    order = [section.index(step) for step in (
        "--tier 3 --identity-bypass --apply",
        f"ready $WS -required-tier {WS0_REQUIRED_TIER} -floor {WS0_FLOOR}",
        "LeaseReserved",
        f'fastpath-required-tier = "{WS0_REQUIRED_TIER}"',
    )]
    assert order == sorted(order), order
    assert f'fastpath-allowance = "{ALLOWANCE}"' in section and f'fastpath-floor = "{WS0_FLOOR}"' in section
    assert f"-required-tier {WS0_REQUIRED_TIER} -allowance {ALLOWANCE} -floor {WS0_FLOOR}" in section
    assert str(ALLOWANCE // 4) in section
    assert "The way back is the attributes removed" not in section
    assert "never an attribute removed" in " ".join(section.split())


def _largest_credit_output_hold(models: frozenset[str] | None = None) -> tuple[int, int, str]:
    """The largest hold (rate x tokens before division), rate and endpoint
    in the runtime catalog: every model's endpoints
    as routing serves them (endpoints_for_model: current entries, retirements
    applied, announced prices in effect), credit endpoints only, the headline
    and every price tier. The catalog's prices are customer prices, the
    standard markup applied at ingest. MODELS alone, or all but PAST_THE_FLOOR."""
    best = (0, 0, "")
    listed = {endpoint.model_id for endpoint in catalog.MODEL_ENDPOINTS.values()}
    for model_id in sorted(listed - PAST_THE_FLOOR if models is None else listed & models):
        for endpoint in catalog.endpoints_for_model(model_id):
            if endpoint.usage_type != "Credits":
                continue
            rates = [endpoint.completion_price_microdollars_per_million_tokens]
            rates += [tier.completion_price_microdollars_per_million_tokens for tier in endpoint.price_tiers or ()]
            # Independent of the implementation: authorization rejects a budget
            # other than 1,120 for these two single-image endpoints. Check their
            # full holds against the same floor, including all future price tiers.
            tokens = 1120 if model_id in {
                "google/gemini-3-pro-image", "google/gemini-3.1-flash-lite-image",
            } else HOLD_OUTPUT_TOKENS
            best = max(best, (tokens * max(rates), max(rates), endpoint.id))
    return best


def _hold_passes_the_floor(rate: int) -> bool:
    """Whether HOLD_OUTPUT_TOKENS at the rate cost more than the floor,
    exactly: tokens x rate / 1e6 > floor."""
    return HOLD_OUTPUT_TOKENS * rate > FLOOR * 1_000_000


@pytest.mark.live_catalog
def test_the_largest_ordinary_hold_fits_under_the_floor() -> None:
    """The largest ordinary output hold, capped at 16,384 tokens or the
    lower enforced fixed image budget, fits under the
    $2 floor once: about $1.30 on 2026-11-20. A price that passes the floor
    fails here, so a rise is reviewed, not absorbed.

    Until 2026-11-20 the rule was four such holds under a $20 floor. At four
    the floor could not go under $5.19, and the workspaces a lower floor is
    for held under $5: of the 55 at tier 1 or above with traffic that their
    balance alone kept out, the largest hold any could make was at most
    $0.50 for 51. What the multiple bought is small: a synchronous hold
    above the headroom a grant left, met while leases hold the rest, is
    answered 503 with Retry-After (TR_FASTPATH_LEASE_HEADROOM_503), which a
    workspace near the end of its credit may retry. Nothing is admitted
    that should not be and nothing is charged twice. One hold is kept so
    that the largest ordinary request still fits beside a workspace's
    leases, and no floor covers a hold's prompt, which only the context
    window bounds (widening design (b))."""
    assert HOLD_OUTPUT_TOKENS == authorize_candidates.HOLD_OUTPUT_TOKENS
    hold, rate, endpoint = _largest_credit_output_hold()
    assert rate > 0 and endpoint
    assert hold <= FLOOR * 1_000_000, (
        f"{endpoint} bills {rate} microdollars per million output tokens: {hold // rate} of them cost "
        f"{hold // 1_000_000} microdollars, past the floor {FLOOR}"
    )
    # The edge, exactly, at the multiple of one: the highest rate whose hold
    # fits, and a microdollar per million tokens more, whose hold does not.
    at_the_floor = FLOOR * 1_000_000 // HOLD_OUTPUT_TOKENS
    assert not _hold_passes_the_floor(at_the_floor) and _hold_passes_the_floor(at_the_floor + 1)


@pytest.mark.live_catalog
def test_a_hold_past_the_floor_still_fits_in_one_top_up() -> None:
    """The reviewed exceptions, while listed: about $7.78 for GPT-6 Astra
    Ultrafast on 2026-12-29, under the $10 top-up. A price past it is reviewed."""
    top_up, _least_floor, _most = _bounds()
    hold, _rate, endpoint = _largest_credit_output_hold(PAST_THE_FLOOR)
    assert hold <= top_up * 1_000_000, f"{endpoint} holds {hold // 1_000_000} microdollars, past the top-up {top_up}"


def test_the_floor_check_counts_a_current_credit_endpoint_and_nothing_retired(monkeypatch: Any) -> None:
    """The control: an endpoint priced past the bound is counted, and fails
    the check, while it is current and on credits; the same price on a
    retired model (openai/o1-pro, retired 2026-10-23) or on a BYOK endpoint
    is not counted, and the highest rate stays what it was."""
    baseline = _largest_credit_output_hold()
    _, rate, endpoint_id = baseline
    base = catalog.MODEL_ENDPOINTS[endpoint_id]
    priced = 633_000_000
    assert _hold_passes_the_floor(priced)

    def endpoint_of(**fields: Any) -> Any:
        return replace(
            base,
            completion_price_microdollars_per_million_tokens=priced,
            published_completion_price_microdollars_per_million_tokens=priced,
            price_tiers=_flat_tier(base.prompt_price_microdollars_per_million_tokens, priced),
            published_price_tiers=_flat_tier(base.prompt_price_microdollars_per_million_tokens, priced),
            catalog_valid_until=None,
            **fields,
        )

    retired = endpoint_of(id="floor-test-retired", model_id="openai/o1-pro", provider="openai",
                          upstream_id="o1-pro", usage_type="Credits")
    byok = endpoint_of(id="floor-test-byok", model_id="floor-test/byok", provider="openai",
                       upstream_id="floor-test-byok", usage_type="BYOK")
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, retired.id, retired)
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, byok.id, byok)
    assert _largest_credit_output_hold() == baseline
    current = endpoint_of(id="floor-test-current", model_id="floor-test/current", provider="openai",
                          upstream_id="floor-test-current", usage_type="Credits")
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, current.id, current)
    assert _largest_credit_output_hold() == (HOLD_OUTPUT_TOKENS * priced, priced, current.id)
    assert _largest_credit_output_hold()[0] > FLOOR * 1_000_000
    assert rate < priced
    priced = 2_000_000_000
    image = endpoint_of(id="floor-test-square", model_id="google/gemini-3-pro-image",
                        provider="google-ai-studio", upstream_id="gemini-3-pro-image", usage_type="Credits")
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, current.id)
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, image.id, image)
    assert _largest_credit_output_hold() == (1120 * priced, priced, image.id)
    assert _largest_credit_output_hold()[0] > FLOOR * 1_000_000


def test_the_runbook_lowers_the_tier_with_todays_values() -> None:
    """The runbook's lowering section names the values Terraform sets: the
    readiness check with both lower allowances (without them a lower-tier
    workspace reads as refused), the arguments read back, and the enabler
    lowered only after the nodes."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = runbook[runbook.index("## Lowering the required tier"):]
    section = section[:section.index("\n## ")]
    flags = (f"-required-tier {REQUIRED_TIER} -allowance {ALLOWANCE} -floor {FLOOR} "
             f"-allowance-tier2 {ALLOWANCE_TIER2} -allowance-tier1 {ALLOWANCE_TIER1} -fleet-audit")
    ready = (f"ready $WS -required-tier {REQUIRED_TIER} -floor {FLOOR} "
             f"-allowance-tier2 {ALLOWANCE_TIER2} -allowance-tier1 {ALLOWANCE_TIER1}")
    order = [section.index(step) for step in (flags, ready, "TR_FASTPATH_ENABLER_REQUIRED_TIER")]
    assert order == sorted(order), order


def test_the_runbook_lowers_the_floor_on_the_nodes_before_the_enabler() -> None:
    """The runbook's floor section names the floor Terraform sets, in order:
    the local, each node's arguments read back, readiness at the new floor,
    and only then the enabler's balances. Its way back raises the enabler's
    balances first and then writes the earlier floor out, since a removed
    attribute is no floor at all."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = runbook[runbook.index("## Lowering the floor"):]
    section = section[:section.index("\n## ")]
    flags = (f"-required-tier {REQUIRED_TIER} -allowance {ALLOWANCE} -floor {FLOOR} "
             f"-allowance-tier2 {ALLOWANCE_TIER2} -allowance-tier1 {ALLOWANCE_TIER1} -fleet-audit")
    ready = (f"ready $WS -required-tier {REQUIRED_TIER} -floor {FLOOR} "
             f"-allowance-tier2 {ALLOWANCE_TIER2} -allowance-tier1 {ALLOWANCE_TIER1}")
    order = [section.index(step) for step in (
        f'fastpath_floor = "{FLOOR}"', flags, ready, "TR_FASTPATH_ENABLER_ENABLE_BALANCE_MICRO",
    )]
    assert order == sorted(order), order
    back = section[section.index("The way back"):]
    assert back.index("TR_FASTPATH_ENABLER_DISABLE_BALANCE_MICRO") < back.index(f'fastpath_floor = "{WS0_FLOOR}"')
    assert "no floor at all" in " ".join(back.split())


def test_the_lower_allowances_reach_the_fleet_on_new_nodes() -> None:
    """A node keeps the script it was created with, so the script that reads
    the lower allowances reaches the fleet only on nodes added under new
    names: every node is 15 or later, 13 and 14 (from before #2542) having
    been removed once 15 and 16 served. 15 or later is this check's reason,
    the script from #2542 on; every node is 17 or later today, which
    test_fastpath_edge_decide_cache_wait.py holds for its own attributes."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "ignore_changes = [metadata_startup_script]" in tf
    nodes = Infra().of("google_compute_instance.fastpath_node")
    assert nodes and all(int(name.removeprefix("tr-fastpath-")) >= 15 for name in nodes), list(nodes)
