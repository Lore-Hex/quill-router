from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "scripts/deploy"
FLAG = "TR_JUICE_DESIGNS_ENABLED"


def test_only_gcp_turns_on_new_design_sales():
    assert f'"{FLAG}=1"' in {line.strip() for line in (ROOT / "rollout.sh").read_text().splitlines()}
    for script in ("aws_ecs_control_plane.sh", "aws_eu_control_plane.sh", "azure_control_plane.sh"):
        assert FLAG not in (ROOT / script).read_text()


def test_catalog_companions_follow_the_serving_api_without_receiving_the_provider_key():
    public, internal = ((ROOT / name).read_text() for name in ("public_surface.sh", "internal_surface.sh"))
    assert f'{FLAG}=$(revision_env "$LEGACY_REVISION_JSON" {FLAG} 0)' in public
    assert FLAG in internal.split("for optional_plain_name in", 1)[1].split("; do", 1)[0].split()
    assert all("trustedrouter-juice-api-key" not in script for script in (public, internal))
