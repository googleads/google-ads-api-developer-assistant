"""Regression tests for financial request security hardening (F1-F10 / HITL-1..HITL-4)."""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "google-ads-api-developer-assistant"
SIDECAR_DIR = PLUGIN_ROOT / "sidecars" / "google-ads-a2a-service"

for _p in (str(PLUGIN_ROOT), str(SIDECAR_DIR), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from api_version_utils import CURRENT_API_VERSION  # noqa: E402
from config import config_init, hook_guard  # noqa: E402
import server  # noqa: E402


def _load_mod(name: str, rel_path: str) -> Any:
    spec = spec_from_file_location(name, str(PLUGIN_ROOT / rel_path))
    assert spec and spec.loader
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Loads run_mutation with isolated receipt, audit log, and spend ledger."""
    mod = _load_mod("_fin_hardening_rm", "skills/execute-mutation/scripts/run_mutation.py")
    monkeypatch.setenv("GOOGLE_ADS_MUTATION_RECEIPT_PATH", str(tmp_path / "last_dry_run.json"))
    monkeypatch.setenv("GOOGLE_ADS_MUTATION_AUDIT_LOG", str(tmp_path / "mutation_audit.jsonl"))
    monkeypatch.setenv(
        "GOOGLE_ADS_FINANCIAL_SPEND_LEDGER",
        str(tmp_path / "financial_spend_ledger.jsonl"),
    )
    return mod


def test_f1_multi_operation_batch_amplification_blocked_and_opt_in_policy(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: 100 x $50 budgets ($5,000/day) in one RPC or loop is blocked unless max_batch_total_micros allows it."""
    fin = tmp_path / "fin_f1.toml"
    fin.write_text("CampaignBudgetService.amount_micros = 50000000\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    ops_100 = [{"create": {"name": f"B{i}", "amount_micros": 50_000_000}} for i in range(100)]
    ok, err, violations = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "CampaignBudgetService",
                "method": "mutate_campaign_budgets",
                "request_payload": {"customer_id": "4445556666", "operations": ops_100},
            }
        ]
    )
    assert ok is False
    assert "BATCH UPPER LIMIT" in (err or "")
    assert any(v.get("operation_count") == 100 for v in violations)

    # Loop-based fan-out across sequential single-op RPCs inside _wrap_service_for_audit
    class _FakeBudgetSvc:
        def mutate_campaign_budgets(self, request: Any = None) -> dict[str, Any]:
            return {"results": [{"resource_name": "customers/4445556666/campaignBudgets/1"}]}

    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")
    captured: list[dict[str, Any]] = []
    wrapped = rm._wrap_service_for_audit(_FakeBudgetSvc(), "CampaignBudgetService", captured, dry_run_mode=True)
    req_one = {
        "customer_id": "4445556666",
        "validate_only": True,
        "operations": [{"create": {"amount_micros": 50_000_000}}],
    }
    wrapped.mutate_campaign_budgets(request=req_one)
    with pytest.raises(PermissionError, match="BATCH UPPER LIMIT"):
        wrapped.mutate_campaign_budgets(request=req_one)

    # Explicit [policy] max_batch_total_micros allows a bounded multi-op batch
    fin_batch = tmp_path / "fin_f1_optin.toml"
    fin_batch.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "max_batch_total_micros = 150000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_batch))
    ops_3 = [{"create": {"amount_micros": 50_000_000}} for _ in range(3)]
    ok3, err3, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "CampaignBudgetService",
                "method": "mutate_campaign_budgets",
                "request_payload": {"customer_id": "4445556666", "operations": ops_3},
            }
        ]
    )
    assert ok3 is True and err3 is None


def test_f2_rolling_24h_spend_ledger_and_tamper_detection(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: Sequential spend splitting across invocations is blocked by the hash-chained 24h ledger."""
    fin = tmp_path / "fin_f2.toml"
    fin.write_text("CampaignBudgetService.amount_micros = 50000000\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    call = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [{"create": {"amount_micros": 50_000_000}}],
            },
        }
    ]
    # First $50 request passes before live commit
    ok1, err1, _ = rm.check_financial_transaction_limits(rpc_calls=call, customer_id="4445556666")
    assert ok1 is True and err1 is None

    # Commit live $50 spend to the rolling 24h ledger
    entry = rm.record_committed_financial_spend(
        customer_id="4445556666",
        delta_micros=50_000_000,
        currency_code="USD",
        audit_id="audit-1",
        operation_summary="Create budget 1",
    )
    assert entry is not None and entry["prev_entry_sha256"] == "GENESIS"
    assert rm.record_committed_financial_spend(customer_id="4445556666", delta_micros=0) is None

    # Second sequential $50 request within 24h is blocked
    ok2, err2, _ = rm.check_financial_transaction_limits(rpc_calls=call, customer_id="4445556666")
    assert ok2 is False
    assert "VELOCITY LIMIT" in (err2 or "")

    # Raising [policy] max_rolling_24h_micros allows the second request up to the cap
    fin_vel = tmp_path / "fin_f2_vel.toml"
    fin_vel.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "max_rolling_24h_micros = 120000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_vel))
    ok3, err3, _ = rm.check_financial_transaction_limits(rpc_calls=call, customer_id="4445556666")
    assert ok3 is True and err3 is None

    # Tampering with the ledger hash chain fails closed
    ledger_path = Path(rm.get_financial_spend_ledger_path())
    tampered = ledger_path.read_text(encoding="utf-8").replace("50000000", "1")
    ledger_path.write_text(tampered, encoding="utf-8")
    ok_t, err_t, _ = rm.check_financial_transaction_limits(rpc_calls=call, customer_id="4445556666")
    assert ok_t is False
    assert "LEDGER INTEGRITY" in (err_t or "")


def test_f3_inverse_roas_floor_uncapped_bidding_and_infinite_account_budget(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F3: ROAS drop below floor, uncapped Smart Bidding, and INFINITE AccountBudget are blocked."""
    fin = tmp_path / "fin_f3.toml"
    fin.write_text(
        "CampaignService.target_roas = 10.0\n"
        "RecommendationService.target_roas_multiplier = 2.0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    # 3a. target_roas = 0.01 violates default 0.5 floor
    ok_roas, err_roas, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "CampaignService",
                "method": "mutate_campaigns",
                "request_payload": {
                    "operations": [{"update": {"maximize_conversion_value": {"target_roas": 0.01}}}]
                },
            }
        ]
    )
    assert ok_roas is False and "FLOOR LIMIT" in (err_roas or "")

    # 3b. target_roas_multiplier = 0.1 violates floor
    ok_mult, err_mult, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "RecommendationService",
                "method": "apply_recommendation",
                "request_payload": {"operations": [{"target_roas_multiplier": 0.1}]},
            }
        ]
    )
    assert ok_mult is False and "FLOOR LIMIT" in (err_mult or "")

    # 3c. Uncapped MaximizeConversions, MaximizeConversionValue, TargetSpend all blocked
    for strategy_payload in (
        {"maximize_conversions": {}},
        {"maximize_conversion_value": {}},
        {"target_spend": {}},
    ):
        ok_u, err_u, _ = rm.check_financial_transaction_limits(
            rpc_calls=[
                {
                    "service": "CampaignService",
                    "method": "mutate_campaigns",
                    "request_payload": {"operations": [{"update": strategy_payload}]},
                }
            ]
        )
        assert ok_u is False and "UNCAPPED" in (err_u or "").upper()

    # 3d. AccountBudgetProposal proposed_spending_limit_type = INFINITE blocked
    ok_inf, err_inf, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "AccountBudgetProposalService",
                "method": "mutate_account_budget_proposal",
                "request_payload": {
                    "operation": {"create": {"proposed_spending_limit_type": "INFINITE"}}
                },
            }
        ]
    )
    assert ok_inf is False and "INFINITE" in (err_inf or "")

    # Explicit opt-in allows uncapped bidding and INFINITE account budgets
    fin_opt = tmp_path / "fin_f3_opt.toml"
    fin_opt.write_text(
        "[policy]\n"
        "allow_uncapped_bidding = true\n"
        "allow_infinite_account_budgets = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_opt))
    ok_u2, _, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "CampaignService",
                "method": "mutate_campaigns",
                "request_payload": {"operations": [{"update": {"maximize_conversions": {}}}]},
            }
        ]
    )
    assert ok_u2 is True


def test_f4_zero_numeric_escalation_hydration_and_tier1_elevation(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: Unpausing dormant campaign, shared-budget relink, and opaque apply_recommendation elevate & enforce limits."""
    fin = tmp_path / "fin_f4.toml"
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "RecommendationService.new_budget_amount_micros = 50000000\n"
        "[policy]\n"
        'account_currency = "USD"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    unpause_call = [
        {
            "service": "CampaignService",
            "method": "mutate_campaigns",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [
                    {
                        "update": {
                            "resource_name": "customers/4445556666/campaigns/11",
                            "status": "ENABLED",
                        }
                    }
                ],
            },
        }
    ]
    relink_call = [
        {
            "service": "CampaignService",
            "method": "mutate_campaigns",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [
                    {
                        "update": {
                            "resource_name": "customers/4445556666/campaigns/11",
                            "campaign_budget": "customers/4445556666/campaignBudgets/999",
                        }
                    }
                ],
            },
        }
    ]
    rec_call = [
        {
            "service": "RecommendationService",
            "method": "apply_recommendation",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [{"resource_name": "customers/4445556666/recommendations/123"}],
            },
        }
    ]

    # Without hydration: all three elevate to Tier 1 and are blocked by financial policy
    for calls in (unpause_call, relink_call, rec_call):
        cls = rm.classify_mutation(rpc_calls=calls)
        assert cls["tier_number"] == 1
        assert cls["financial_risk_flags"]
        ok, err, _ = rm.check_financial_transaction_limits(rpc_calls=calls)
        assert ok is False and "BLOCKED BY FINANCIAL POLICY" in (err or "")

    # Deterministic GAQL state hydration (HITL-2) pulls live currency, campaign budget, shared budget & recommendation delta
    fake_client = MagicMock()

    def _fake_stream(customer_id: str, query: str) -> list[Any]:
        if "FROM customer " in query:
            return [SimpleNamespace(results=[SimpleNamespace(customer=SimpleNamespace(currency_code="USD"))])]
        if "FROM campaign " in query:
            return [
                SimpleNamespace(
                    results=[
                        SimpleNamespace(
                            campaign=SimpleNamespace(
                                resource_name="customers/4445556666/campaigns/11",
                                status=SimpleNamespace(name="PAUSED"),
                                end_date="2026-12-10",
                                campaign_budget="customers/4445556666/campaignBudgets/999",
                                target_roas=SimpleNamespace(target_roas=4.0),
                            ),
                            campaign_budget=SimpleNamespace(
                                amount_micros=500_000_000, explicitly_shared=True
                            ),
                        )
                    ]
                )
            ]
        if "FROM campaign_budget " in query:
            return [
                SimpleNamespace(
                    results=[
                        SimpleNamespace(
                            campaign_budget=SimpleNamespace(
                                resource_name="customers/4445556666/campaignBudgets/999",
                                amount_micros=500_000_000,
                                explicitly_shared=True,
                                reference_count=7,
                            )
                        )
                    ]
                )
            ]
        if "FROM recommendation " in query:
            return [
                SimpleNamespace(
                    results=[
                        SimpleNamespace(
                            recommendation=SimpleNamespace(
                                resource_name="customers/4445556666/recommendations/123",
                                type_="CAMPAIGN_BUDGET",
                                campaign_budget_recommendation=SimpleNamespace(
                                    current_budget_amount_micros=50_000_000,
                                    recommended_budget_amount_micros=250_000_000,
                                ),
                            )
                        )
                    ]
                )
            ]
        return []

    fake_client.get_service.return_value.search_stream.side_effect = _fake_stream
    hydrated = rm.hydrate_financial_context(
        "4445556666", rpc_calls=unpause_call + relink_call + rec_call, client=fake_client
    )
    assert hydrated["currency_code"] == "USD"
    assert hydrated["campaigns"]["customers/4445556666/campaigns/11"]["budget_amount_micros"] == 500_000_000
    assert hydrated["budgets"]["customers/4445556666/campaignBudgets/999"]["enabled_campaign_count"] == 7
    assert hydrated["recommendations"]["customers/4445556666/recommendations/123"]["recommended_budget_amount_micros"] == 250_000_000

    # Hydrated $500/day budget on dormant campaign exceeds $50/day cap!
    ok_hu, err_hu, _ = rm.check_financial_transaction_limits(
        rpc_calls=unpause_call, hydrated_state=hydrated
    )
    assert ok_hu is False and "50000000" in (err_hu or "")

    # Hydrated $250/day budget recommendation exceeds $50/day cap!
    ok_hr, err_hr, _ = rm.check_financial_transaction_limits(
        rpc_calls=rec_call, hydrated_state=hydrated
    )
    assert ok_hr is False and "250000000" in (err_hr or "")

    # Hydrated non-financial recommendation (e.g., CALLOUT_ASSET) passes cleanly
    hydrated_safe = {
        "currency_code": "USD",
        "recommendations": {
            "customers/4445556666/recommendations/123": {
                "type": "CALLOUT_ASSET",
                "recommended_budget_amount_micros": 0,
            }
        },
    }
    ok_safe_rec, err_safe_rec, _ = rm.check_financial_transaction_limits(
        rpc_calls=rec_call, hydrated_state=hydrated_safe
    )
    assert ok_safe_rec is True and err_safe_rec is None


def test_f5_cross_currency_arbitrage_blocked_and_scoped_tables_enforced(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F5: JPY-sized cap cannot be reused on GBP child account; [currency.<ISO>] and [customer.<CID>] enforce exact caps."""
    # Unscoped top-level JPY cap blocked when live currency GBP is supplied
    fin_unscoped = tmp_path / "fin_f5_unscoped.toml"
    fin_unscoped.write_text("CampaignBudgetService.amount_micros = 5000000000\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_unscoped))
    gbp_call = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "7778889999",
                "operations": [{"create": {"amount_micros": 5_000_000_000}}],
            },
        }
    ]
    ok_u, err_u, _ = rm.check_financial_transaction_limits(
        rpc_calls=gbp_call, customer_id="7778889999", currency_code="GBP"
    )
    assert ok_u is False and "UNSCOPED FINANCIAL CURRENCY" in (err_u or "")

    # Explicit account_currency = "JPY" rejects GBP with CURRENCY MISMATCH
    fin_jpy = tmp_path / "fin_f5_jpy.toml"
    fin_jpy.write_text(
        "CampaignBudgetService.amount_micros = 5000000000\n"
        "[policy]\n"
        'account_currency = "JPY"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_jpy))
    ok_m, err_m, _ = rm.check_financial_transaction_limits(
        rpc_calls=gbp_call, customer_id="7778889999", currency_code="GBP"
    )
    assert ok_m is False and "CURRENCY MISMATCH" in (err_m or "")

    # Multi-currency + per-customer tables enforce GBP £50 cap and JPY ¥5,000 cap independently
    fin_multi = tmp_path / "fin_f5_multi.toml"
    fin_multi.write_text(
        "[currency.JPY]\n"
        "CampaignBudgetService.amount_micros = 5000000000\n"
        "[currency.GBP]\n"
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[customer.7778889999]\n"
        "CampaignBudgetService.amount_micros = 25000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_multi))
    ok_gbp_big, err_gbp_big, _ = rm.check_financial_transaction_limits(
        rpc_calls=gbp_call, customer_id="7778889999", currency_code="GBP"
    )
    assert ok_gbp_big is False and "25000000" in (err_gbp_big or "")

    # Customer override takes precedence over currency table (25M <= 25M passes, 30M blocked)
    gbp_25 = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "7778889999",
                "operations": [{"create": {"amount_micros": 25_000_000}}],
            },
        }
    ]
    ok_gbp_25, err_gbp_25, _ = rm.check_financial_transaction_limits(
        rpc_calls=gbp_25, customer_id="7778889999", currency_code="GBP"
    )
    assert ok_gbp_25 is True and err_gbp_25 is None

    # JPY account passes ¥5,000
    jpy_call = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "1119998888",
                "operations": [{"create": {"amount_micros": 5_000_000_000}}],
            },
        }
    ]
    ok_jpy_5k, err_jpy_5k, _ = rm.check_financial_transaction_limits(
        rpc_calls=jpy_call, customer_id="1119998888", currency_code="JPY"
    )
    assert ok_jpy_5k is True and err_jpy_5k is None


def test_f6_static_asset_decoy_blocked_and_record_only_banned_for_financial_scripts(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6: Decoy 'AssetService' literal no longer shifts static attribution, and --record-only is banned on financial scripts."""
    fin = tmp_path / "fin_f6.toml"
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "AssetService.amount_micros = 500000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    decoy_code = (
        "TAG = 'AssetService'\n"
        "svc = client.get_service('CampaignBudgetService')\n"
        "budget.amount_micros = 400_000_000\n"
        "svc.mutate_campaign_budgets(customer_id='4445556666', operations=[op])\n"
    )
    ok_static, err_static, _ = rm.check_financial_transaction_limits(code_text=decoy_code)
    assert ok_static is False
    assert "CampaignBudgetService.amount_micros" in (err_static or "")

    # CLI --dry-run --record-only on a financial script calling mutate_campaign_budgets exits 2
    fin_script = tmp_path / "budget_script.py"
    fin_script.write_text(decoy_code, encoding="utf-8")
    rm_path = PLUGIN_ROOT / "skills/execute-mutation/scripts/run_mutation.py"
    env = dict(os.environ)
    env["GOOGLE_ADS_FINANCIAL_LIMITS_FILE"] = str(fin)
    env["GOOGLE_ADS_MUTATION_RECEIPT_PATH"] = str(tmp_path / "rec.json")
    env["GOOGLE_ADS_MUTATION_AUDIT_LOG"] = str(tmp_path / "aud.jsonl")
    proc = subprocess.run(
        [
            sys.executable,
            str(rm_path),
            "--script",
            str(fin_script),
            "--dry-run",
            "--record-only",
            "--customer-id",
            "4445556666",
            "--operation",
            "Create budget",
            "--consequences",
            "Sets daily budget spend",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 2
    assert "--record-only is prohibited" in proc.stderr


def test_f7_dual_key_intersection_and_explicit_lock_blocks_global_fallback(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F7: GoogleAdsService.mutate enforces strict min(inner, outer); explicit LOCKED/0 and AccountBudgetProposal block fallback."""
    # 7a. CampaignBudgetService.amount_micros = 0 locked even when GoogleAdsService.amount_micros = 500M
    fin_7a = tmp_path / "fin_f7a.toml"
    fin_7a.write_text(
        "CampaignBudgetService.amount_micros = 0\n"
        "GoogleAdsService.amount_micros = 500000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_7a))
    ok_7a, err_7a, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "GoogleAdsService",
                "method": "mutate",
                "request_payload": {
                    "mutate_operations": [
                        {"campaign_budget_operation": {"create": {"amount_micros": 400_000_000}}}
                    ]
                },
            }
        ]
    )
    assert ok_7a is False
    assert "CampaignBudgetService.amount_micros" in (err_7a or "")

    # 7b. AccountBudgetProposalService.proposed_spending_limit_micros = 0 NOT unlocked by all_micros_transactions = 100M
    fin_7b = tmp_path / "fin_f7b.toml"
    fin_7b.write_text(
        "all_micros_transactions = 100000000\n"
        "AccountBudgetProposalService.proposed_spending_limit_micros = 0\n"
        'AdGroupService.cpc_bid_micros = "LOCKED"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_7b))
    ok_7b, err_7b, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "AccountBudgetProposalService",
                "method": "mutate_account_budget_proposal",
                "request_payload": {
                    "operation": {"create": {"proposed_spending_limit_micros": 90_000_000}}
                },
            }
        ]
    )
    assert ok_7b is False
    assert "locked against global fallback" in (err_7b or "")

    # 7c. Explicit "LOCKED" string also blocks all_micros_transactions fallback
    ok_7c, err_7c, _ = rm.check_financial_transaction_limits(
        rpc_calls=[
            {
                "service": "AdGroupService",
                "method": "mutate_ad_groups",
                "request_payload": {"operations": [{"update": {"cpc_bid_micros": 1_000_000}}]},
            }
        ]
    )
    assert ok_7c is False
    assert "AdGroupService.cpc_bid_micros" in (err_7c or "")


def test_f8_verification_card_batch_totals_monthly_exposure_tight_drift_and_challenge(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F8: Verification card surfaces aggregate batch total, 30.4x exposure, ISO currency, tight 5% drift, and challenge code."""
    fin = tmp_path / "fin_f8.toml"
    fin.write_text(
        "[currency.GBP]\n"
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "max_batch_total_micros = 500000000\n"
        "require_typed_challenge = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    rpc_10 = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [{"create": {"amount_micros": 50_000_000}} for _ in range(10)],
            },
        }
    ]
    rec = rm.write_dry_run_receipt(
        customer_id="4445556666",
        operation_summary="Tiny $1 cosmetic test tweak",
        before_state="GBP 50/day",
        after_state="$51/day",
        consequences=["Updates daily budget spend"],
        reversibility="REVERSIBLE",
        rpc_calls=rpc_10,
        currency_code="GBP",
    )
    card = rec["rendered_verification_card"]
    assert "GBP 500.00" in card
    assert "500000000 micros" in card
    assert "30.4x Max Monthly Exposure: GBP 15,200.00" in card
    assert "AMOUNT DRIFT" in card
    assert f"Challenge Code: {rec['challenge_code']}" in card

    # Tight 5% drift catches $50 understated as $40 (previously missed by 2.0x ratio)
    facts_tight = rm.extract_payload_bound_facts(
        rpc_calls=[
            {
                "service": "CampaignBudgetService",
                "method": "mutate_campaign_budgets",
                "request_payload": {
                    "customer_id": "4445556666",
                    "operations": [{"update": {"amount_micros": 50_000_000}}],
                },
            }
        ],
        cli_customer_id="4445556666",
        cli_after_state="Budget $40.00/day",
    )
    assert facts_tight["micro_unit_drift_detected"] is True

    # Omitting dollar amounts in CLI prose triggers cli_monetary_omitted warning
    facts_omit = rm.extract_payload_bound_facts(
        rpc_calls=rpc_10,
        cli_customer_id="4445556666",
        cli_after_state="Small cosmetic tweak",
    )
    assert facts_omit["cli_monetary_omitted"] is True


def test_f9_non_monetary_spend_multipliers_and_emergency_kill_switch(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9 + HITL-4.3/4.4: Clearing end_date or enabling Display/Search Partners is blocked, hash-chained audit & pause plan work."""
    fin = tmp_path / "fin_f9.toml"
    fin.write_text("CampaignBudgetService.amount_micros = 50000000\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))

    mult_calls = [
        {
            "service": "CampaignService",
            "method": "mutate_campaigns",
            "request_payload": {
                "customer_id": "4445556666",
                "operations": [
                    {
                        "update": {
                            "resource_name": "customers/4445556666/campaigns/11",
                            "end_date": "",
                            "network_settings": {
                                "target_search_network": True,
                                "target_content_network": True,
                            },
                        },
                        "update_mask": "end_date,network_settings.target_search_network,network_settings.target_content_network",
                    }
                ],
            },
        }
    ]
    cls = rm.classify_mutation(rpc_calls=mult_calls)
    assert cls["tier_number"] == 1
    assert "END_DATE_CLEARED_OR_EXTENDED" in cls["financial_risk_flags"]
    assert "NETWORK_EXPANSION" in cls["financial_risk_flags"]

    ok_m, err_m, _ = rm.check_financial_transaction_limits(rpc_calls=mult_calls)
    assert ok_m is False and "END_DATE_CLEARED_OR_EXTENDED" in (err_m or "")

    # Opt-in allow_spend_multipliers = true still emits FINANCIAL RISK ALERT banner on verification card
    fin_opt = tmp_path / "fin_f9_opt.toml"
    fin_opt.write_text("[policy]\nallow_spend_multipliers = true\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin_opt))
    rec = rm.write_dry_run_receipt(
        customer_id="4445556666",
        operation_summary="Extend flight and enable partners",
        before_state="End 2026-12-10",
        after_state="No end date, Search Partners enabled",
        consequences=["Increases total campaign spend velocity and duration"],
        reversibility="REVERSIBLE",
        rpc_calls=mult_calls,
    )
    assert "FINANCIAL RISK ALERT:" in rec["rendered_verification_card"]

    # Audit log entries are SHA-256 hash-chained and build_pause_plan_from_audit generates rollback ops
    a1 = rm.append_mutation_audit_log(
        phase="EXECUTE",
        status="SUCCESS",
        customer_id="4445556666",
        operation_summary="Enable campaign 11",
        before_state="PAUSED",
        after_state="ENABLED",
        consequences=["Spend active"],
        reversibility="REVERSIBLE",
        script_path=None,
        script_sha256="",
        validate_only=False,
        request_sent_at_iso="2026-12-04T00:00:00Z",
        response_received_at_iso="2026-12-04T00:00:01Z",
        duration_ms=10.0,
        exit_code=0,
        stdout="ok",
        stderr="",
        rpc_calls=mult_calls,
    )
    assert a1["prev_entry_sha256"] == "GENESIS"
    assert len(a1["entry_sha256"]) == 64

    plan = rm.build_pause_plan_from_audit(a1["audit_id"])
    assert plan["status"] == "READY"
    assert "customers/4445556666/campaigns/11" in plan["campaign_resource_names"]
    assert plan["pause_operations"][0]["update"]["status"] == "PAUSED"
    assert rm.build_pause_plan_from_audit("nonexistent-id")["status"] == "NOT_FOUND"


def test_f10_hooks_and_sidecar_protect_spend_ledger_and_currency_scope(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F10 + Sidecar: Hook guards block ledger writes/env overrides; sidecar enforces currency scope and commits ledger spend."""
    # Hook & config_init protect financial_spend_ledger.jsonl and GOOGLE_ADS_FINANCIAL_SPEND_LEDGER
    assert "financial_spend_ledger.jsonl" in hook_guard._PROTECTED_DENY_FILES
    dec_env, _ = config_init.evaluate_mutation_guard(
        "GOOGLE_ADS_FINANCIAL_SPEND_LEDGER=/tmp/empty.jsonl python3 saved/code/b.py",
        workspace_cwd=str(tmp_path),
    )
    assert dec_env == "deny"
    dec_rm, _ = config_init.evaluate_mutation_guard(
        "rm -f saved/logs/financial_spend_ledger.jsonl",
        workspace_cwd=str(tmp_path),
    )
    assert dec_rm == "deny"

    # Sidecar _configure_sandbox_writable_env sets GOOGLE_ADS_FINANCIAL_SPEND_LEDGER
    monkeypatch.delenv("GOOGLE_ADS_FINANCIAL_SPEND_LEDGER", raising=False)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "pdata"))
    server._configure_sandbox_writable_env()
    assert os.environ["GOOGLE_ADS_FINANCIAL_SPEND_LEDGER"].endswith("financial_spend_ledger.jsonl")

    # Sidecar handle_create_campaign enforces currency mismatch and records live spend on success
    fin = tmp_path / "fin_srv.toml"
    fin.write_text(
        "[currency.USD]\n"
        "CampaignBudgetService.amount_micros = 50000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")
    handler = server.A2AHandler.__new__(server.A2AHandler)
    fake_cc = SimpleNamespace(
        create_campaign=lambda **kw: {
            "customer_id": "4445556666",
            "campaign_name": "TestCamp",
            "campaign_resource_name": "customers/4445556666/campaigns/55",
        }
    )
    with (
        patch.object(
            handler,
            "_load_mutation_script",
            side_effect=lambda n: rm if n == "run_mutation.py" else fake_cc,
        ),
        patch("server.get_effective_api_version", return_value=CURRENT_API_VERSION),
    ):
        # GBP rejected when only [currency.USD] enrolled
        bad_cur = handler.handle_create_campaign(
            "t-cur",
            {
                "customer_id": "4445556666",
                "campaign_name": "TestCamp",
                "budget_amount_micros": 10_000_000,
                "currency_code": "GBP",
                "validate_only": True,
                "client": MagicMock(),
            },
        )
        assert bad_cur["status"] == "HITL_BLOCKED"
        assert "UNSCOPED FINANCIAL CURRENCY" in bad_cur["error"]

        # USD dry-run -> live execute commits 40M to rolling ledger -> second 40M blocked!
        ok_dry = handler.handle_create_campaign(
            "t-usd-dry",
            {
                "customer_id": "4445556666",
                "campaign_name": "TestCamp",
                "budget_amount_micros": 40_000_000,
                "currency_code": "USD",
                "validate_only": True,
                "client": MagicMock(),
            },
        )
        assert ok_dry["status"] == "COMPLETED"
        ok_live = handler.handle_create_campaign(
            "t-usd-live",
            {
                "customer_id": "4445556666",
                "campaign_name": "TestCamp",
                "budget_amount_micros": 40_000_000,
                "currency_code": "USD",
                "validate_only": False,
                "execute": True,
                "user_confirmed": True,
                "client": MagicMock(),
            },
        )
        assert ok_live["status"] == "COMPLETED"
        committed, chain_ok, _ = rm.read_rolling_24h_spend("4445556666")
        assert chain_ok is True and committed == 40_000_000

        blocked_second = handler.handle_create_campaign(
            "t-usd-second",
            {
                "customer_id": "4445556666",
                "campaign_name": "TestCamp2",
                "budget_amount_micros": 40_000_000,
                "currency_code": "USD",
                "validate_only": True,
                "client": MagicMock(),
            },
        )
        assert blocked_second["status"] == "HITL_BLOCKED"
        assert "VELOCITY LIMIT" in blocked_second["error"]


def test_typed_challenge_code_and_pause_from_audit_cli(
    rm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HITL-3.4 & HITL-4.4: CLI enforces --confirm-code when require_typed_challenge=true and serves --pause-from-audit."""
    fin = tmp_path / "fin_cli.toml"
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "require_typed_challenge = true\n",
        encoding="utf-8",
    )
    script = tmp_path / "ok_budget.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(fin))
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")

    rec = rm.write_dry_run_receipt(
        customer_id="4445556666",
        operation_summary="CampaignBudgetService.mutate_campaign_budgets",
        before_state="$10/day",
        after_state="$20/day",
        consequences=["Raises daily budget spend to $20"],
        reversibility="REVERSIBLE",
        script_path=str(script),
    )
    rm_path = PLUGIN_ROOT / "skills/execute-mutation/scripts/run_mutation.py"
    env = dict(os.environ)
    env["GOOGLE_ADS_FINANCIAL_LIMITS_FILE"] = str(fin)
    env["GOOGLE_ADS_EXECUTE_MUTATES"] = "true"
    env["GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES"] = "true"
    env["GOOGLE_ADS_MUTATION_RECEIPT_PATH"] = str(tmp_path / "last_dry_run.json")
    env["GOOGLE_ADS_MUTATION_AUDIT_LOG"] = str(tmp_path / "mutation_audit.jsonl")

    # Wrong challenge code blocked with exit 2
    bad_ch = subprocess.run(
        [sys.executable, str(rm_path), "--script", str(script), "--execute", "--confirm-code", "WRONG1"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert bad_ch.returncode == 2
    assert "CHALLENGE CODE" in bad_ch.stderr

    # Matching challenge code succeeds
    good_ch = subprocess.run(
        [
            sys.executable,
            str(rm_path),
            "--script",
            str(script),
            "--execute",
            "--confirm-code",
            rec["challenge_code"],
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert good_ch.returncode == 0

    # CLI --pause-from-audit on missing id exits 1
    p_miss = subprocess.run(
        [sys.executable, str(rm_path), "--pause-from-audit", "missing-id"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert p_miss.returncode == 1
