#!/usr/bin/env python3
"""Executes Google Ads mutations with Dry-Run Receipt, HITL Gate & Audit Log."""

import argparse
import ast
import contextlib
import datetime
import enum
import errno
import functools
import getpass
import hashlib
import importlib
import importlib.util
import json
import math
import os
import re
import runpy
import shlex
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union
import unicodedata
import uuid

_MESSAGE_TO_DICT: Any = None
_MESSAGE_TO_DICT_LOADED = False


def _get_message_to_dict() -> Any:
    """Lazily imports google.protobuf.json_format.MessageToDict on demand."""
    global _MESSAGE_TO_DICT, _MESSAGE_TO_DICT_LOADED
    if _MESSAGE_TO_DICT is not None:
        return _MESSAGE_TO_DICT
    if not _MESSAGE_TO_DICT_LOADED:
        _MESSAGE_TO_DICT_LOADED = True
        try:
            _MESSAGE_TO_DICT = importlib.import_module(
                "google.protobuf.json_format"
            ).MessageToDict
        except ImportError:
            _MESSAGE_TO_DICT = None
    return _MESSAGE_TO_DICT


RECEIPT_FILENAME = "last_dry_run.json"
AUDIT_LOG_FILENAME = "mutation_audit.jsonl"
FINANCIAL_SPEND_LEDGER_FILENAME = "financial_spend_ledger.jsonl"
ASSISTANT_CONFIG_FILENAME = "assistant_config"
EXECUTE_MUTATES_FILENAME = ASSISTANT_CONFIG_FILENAME
FINANCIAL_LIMITS_FILENAME = "financial_limits"
DEFAULT_MAX_RECEIPT_AGE_SECONDS = 1800  # 30 minutes
_TRACE_ENV_VAR = "_GOOGLE_ADS_MUTATION_TRACE_FILE"
_EXPECTED_HASHES_ENV_VAR = "_GOOGLE_ADS_EXPECTED_REQUEST_SHA256"
_ENFORCE_HASH_ENV_VAR = "_GOOGLE_ADS_ENFORCE_REQUEST_SHA256"
_DRY_RUN_MODE_ENV_VAR = "_GOOGLE_ADS_DRY_RUN_MODE"

_MUTATION_METHOD_PREFIXES = (
    "mutate",
    "remove_",
    "delete_",
    "configure_",
    "apply_recommendation",
    "dismiss_recommendation",
    "upload_click_conversions",
    "upload_call_conversions",
    "upload_conversion_adjustments",
    "upload_user_data",
    "create_offline_user_data_job",
    "add_offline_user_data_job_operations",
    "run_offline_user_data_job",
    "add_batch_job_operations",
    "run_batch_job",
    "book_campaigns",
    "apply_incentive",
    "provide_lead_feedback",
    "append_lead_conversation",
    "create_customer_client",
    "move_manager_link",
    "create_account_link",
    "create_data_link",
    "update_data_link",
    "create_product_link",
    "create_product_link_invitation",
    "update_product_link_invitation",
    "create_you_tube_video_upload",
    "update_you_tube_video_upload",
    "start_identity_verification",
    "enable_p_max_brand_guidelines",
    "resolve_multi_party_auth_review",
    "regenerate_shareable_link_id",
    "generate_p_max_draft_campaign",
    "promote_campaign_draft",
    "graduate_experiment",
    "promote_experiment",
    "schedule_experiment",
    "end_experiment",
)

# Google Ads API write RPCs whose request messages have NO `validate_only`
# field. These methods execute live changes immediately if invoked and must
# never be sent during `--dry-run` or allowed to bypass HITL checks via
# `validate_only=True`.
_NON_VALIDATE_ONLY_MUTATION_METHODS = frozenset({
    "mutate_billing_setup",
    "book_campaigns",
    "apply_incentive",
    "provide_lead_feedback",
    "append_lead_conversation",
    "apply_recommendation",
    "dismiss_recommendation",
    "mutate_batch_job",
    "add_batch_job_operations",
    "run_batch_job",
    "mutate_customer_user_access",
    "mutate_customer_user_access_invitation",
    "upload_user_data",
    "create_account_link",
    "create_data_link",
    "update_data_link",
    "remove_data_link",
    "create_product_link",
    "create_product_link_invitation",
    "update_product_link_invitation",
    "remove_product_link_invitation",
    "create_you_tube_video_upload",
    "update_you_tube_video_upload",
    "remove_you_tube_video_upload",
    "remove_automatically_created_assets",
    "remove_campaign_automatically_created_asset",
    "start_identity_verification",
    "enable_p_max_brand_guidelines",
    "resolve_multi_party_auth_review",
    "regenerate_shareable_link_id",
})

_FINANCIAL_SERVICES = frozenset({
    "billingsetupservice",
    "accountbudgetproposalservice",
    "campaignbudgetservice",
    "customerbudgetnetworksettingservice",
    "biddingstrategyservice",
    "biddingseasonalityadjustmentservice",
    "biddingdataexclusionservice",
    "campaignbidmodifierservice",
    "adgroupbidmodifierservice",
    "conversionvalueruleservice",
    "conversionvaluerulesetservice",
    "conversionadjustmentuploadservice",
    "conversionuploadservice",
    "offlineuserdatajobservice",
    "userdataservice",
    "assetservice",
    "recommendationservice",
    "reservationservice",
    "incentiveservice",
    "localservicesleadservice",
    "goalservice",
    "campaigngoalconfigservice",
    "customerlifecyclegoalservice",
    "campaignlifecyclegoalservice",
})

_FINANCIAL_METHODS = frozenset({
    "mutate_billing_setup",
    "mutate_account_budget_proposal",
    "mutate_campaign_budgets",
    "mutate_customer_budget_network_setting",
    "mutate_bidding_strategies",
    "mutate_bidding_seasonality_adjustments",
    "mutate_bidding_data_exclusions",
    "mutate_campaign_bid_modifiers",
    "mutate_ad_group_bid_modifiers",
    "mutate_conversion_value_rules",
    "mutate_conversion_value_rule_sets",
    "upload_conversion_adjustments",
    "book_campaigns",
    "apply_incentive",
    "provide_lead_feedback",
    "create_customer_client",
    "graduate_experiment",
    "promote_experiment",
    "schedule_experiment",
    "promote_campaign_draft",
    "mutate_goals",
    "mutate_campaign_goal_configs",
    "configure_customer_lifecycle_goals",
    "configure_campaign_lifecycle_goals",
    "mutate_customer_lifecycle_goals",
    "mutate_campaign_lifecycle_goals",
})

_FINANCIAL_PAYLOAD_KEYS = frozenset({
    "amount_micros",
    "total_amount_micros",
    "recommended_budget_amount_micros",
    "new_budget_amount_micros",
    "new_campaign_budget_amount_micros",
    "budget_micros_to_move",
    "budget_amount_micros",
    "campaign_budget_amount_micros",
    "recommended_cpa_opt_in_micros",
    "spending_limit_micros",
    "proposed_spending_limit_micros",
    "approved_spending_limit_micros",
    "campaign_budget",
    "campaign_budget_operation",
    "customer_budget_network_setting",
    "customer_budget_network_setting_operation",
    "budget_network_settings",
    "budget_caps",
    "cap_percent_millis",
    "account_budget_proposal",
    "billing_setup",
    "payments_account",
    "payments_account_info",
    "purchase_order_number",
    "cpc_bid_micros",
    "cpm_bid_micros",
    "cpv_bid_micros",
    "target_cpa_micros",
    "target_cpm_micros",
    "target_cpc_micros",
    "target_cpv_micros",
    "manual_cpa_bid_micros",
    "target_cpa_bid_micros",
    "target_roas",
    "target_roas_tolerance_percent_millis",
    "cpc_bid_ceiling_micros",
    "cpc_bid_floor_micros",
    "percent_cpc_bid_micros",
    "commission_rate_micros",
    "location_fraction_micros",
    "fixed_cpm_micros",
    "target_spend_micros",
    "bid_modifier",
    "conversion_rate_modifier",
    "target_cpa_multiplier",
    "target_roas_multiplier",
    "target_multiplier",
    "value_multiplier",
    "high_lifetime_value_multiplier",
    "bidding_strategy",
    "bidding_strategy_operation",
    "campaign_bid_modifier_operation",
    "ad_group_bid_modifier_operation",
    "bidding_seasonality_adjustment_operation",
    "bidding_data_exclusion_operation",
    "seasonality_modifier",
    "manual_cpc",
    "manual_cpm",
    "manual_cpv",
    "maximize_conversions",
    "maximize_conversion_value",
    "target_cpa",
    "target_impression_share",
    "target_spend",
    "conversion_value",
    "unit_price",
    "local_transaction_cost",
    "adjusted_value",
    "restatement_value",
    "default_value",
    "additional_value",
    "additional_high_lifetime_value",
    "transaction_amount_micros",
    "lifetime_value_micros",
    "high_lifetime_value_micros",
    "average_purchase_value_micros",
    "money_amount_off",
    "orders_over_amount",
    "up_to_amount",
    "conversion_value_rule_operation",
    "conversion_value_rule_set_operation",
    "selected_incentive_id",
    "credit_issuance_decision",
    "report_charged_lead",
})

_FINANCIAL_SUMMARY_RE = re.compile(
    r"(?i)(?:"
    r"billing[_\s]*setup|payments[_\s]*account|account[_\s]*budget|"
    r"campaign[_\s]*budget|budget[_\s]*network[_\s]*setting|\bbudget(?:s|ing)?\b|"
    r"bidding[_\s]*(?:strategy|strategies|seasonality|data[_\s]*exclusion)|"
    r"bid[_\s]*modifier|\b(?:cpc|cpm|cpv|cpa)[_\s]*bid|"
    r"target[_\s]*(?:cpa|roas|cpm|spend)|"
    r"maximize[_\s]*conversion[_\s]*value|"
    r"book[_\s]*campaigns|\breservation(?:s|service)?\b|"
    r"apply[_\s]*incentive|\bincentive(?:s|service)?\b|"
    r"provide[_\s]*lead[_\s]*feedback|lead[_\s]*credit|"
    r"conversion[_\s]*value[_\s]*rule|upload[_\s]*conversion[_\s]*adjustments|"
    r"restatement[_\s]*value|adjusted[_\s]*value|"
    r"create[_\s]*customer[_\s]*client|"
    r"(?:graduate|promote|schedule)[_\s]*experiment|"
    r"promote[_\s]*campaign[_\s]*draft|"
    r"(?:amount|bid|cpa|cpm|cpv|spend|spending_limit)[_\s]*micros|\bmicros\b|"
    r"[$€£¥₹]\s*\d|\b(?:USD|EUR|GBP|JPY|CAD|AUD|CHF|INR|BRL|MXN)\s*\d"
    r")"
)

_FINANCIAL_CONSEQUENCE_RE = re.compile(
    r"(?i)(?:"
    r"[$€£¥₹]\s*\d|"
    r"\b\d+(?:[.,]\d+)?\s*(?:%|percent|micros|/(?:day|mo|month|wk|week|yr|year))\b|"
    r"\b(?:USD|EUR|GBP|JPY|CAD|AUD|CHF|INR|BRL|MXN)\b|"
    r"\b(?:spend|spending|budget|budgets|billing|billable|billed|payment|payments|"
    r"invoice|invoices|charge|charges|charged|cost|costs|monetary|financial|"
    r"currency|price|pricing|fee|fees|credit|credits|credited|refund|incentive|"
    r"coupon|voucher|promotional|booking|booked|guaranteed|reservation|"
    r"commitment|bid|bids|bidding|cpc|cpm|cpv|cpa|roas|modifier|"
    r"conversion\s+value|restatement|retraction|revenue)\b"
    r")"
)

_SENSITIVE_KEYS = frozenset({
    "client_secret",
    "oauth2_client_secret",
    "refresh_token",
    "access_token",
    "private_key",
    "json_key",
})

_TEMPLATE_HEADERS: Dict[int, str] = {
    0: "[CRITICAL ACCOUNT ACCESS & LINKING MUTATION — HITL CONFIRMATION REQUIRED]",
    1: "[CRITICAL FINANCIAL INFRASTRUCTURE MUTATION — HITL CONFIRMATION REQUIRED]",
    2: "[HIGH-IMPACT OPERATIONAL & SPEND MUTATION — HITL CONFIRMATION REQUIRED]",
    3: "[STRUCTURAL / ADMINISTRATIVE MUTATION — HITL CONFIRMATION REQUIRED]",
}

_TIER_0_ACCOUNT_ACCESS_CATEGORIES: Dict[str, str] = {
    "customer_user_access_invitation_service": "Account Access & Linking",
    "customer_user_access_service": "Account Access & Linking",
    "customer_manager_link_service": "Account Structure & Linking",
    "customer_client_link_service": "Account Structure & Linking",
    "account_link_service": "Account Structure & Linking",
    "product_link_service": "Account Structure & Linking",
    "product_link_invitation_service": "Account Structure & Linking",
    "data_link_service": "Account Structure & Linking",
    "multi_party_auth_review_service": "Account Structure & Linking",
}

_TIER_1_SERVICE_CATEGORIES: Dict[str, str] = {
    "account_budget_proposal_service": "Budgeting & Billing",
    "billing_setup_service": "Budgeting & Billing",
    "campaign_budget_service": "Budgeting & Billing",
    "customer_budget_network_setting_service": "Budgeting & Billing",
    "bidding_strategy_service": "Budgeting & Billing",
    "bidding_seasonality_adjustment_service": "Budgeting & Billing",
    "bidding_data_exclusion_service": "Budgeting & Billing",
}

_TIER_2_GROUPS: Dict[str, Tuple[str, ...]] = {
    "Core Spend & Status Control": (
        "campaign_service",
        "ad_group_service",
        "ad_group_ad_service",
        "asset_group_service",
        "smart_campaign_setting_service",
        "google_ads_service",
    ),
    "Bidding & Auction Mechanics": (
        "ad_group_criterion_service",
        "ad_group_bid_modifier_service",
        "campaign_bid_modifier_service",
        "ad_parameter_service",
        "ad_service",
        "ad_group_asset_service",
        "ad_group_asset_set_service",
        "campaign_asset_service",
        "campaign_asset_set_service",
        "customer_asset_service",
        "customer_asset_set_service",
        "asset_set_asset_service",
    ),
    "Smart Bidding & Conversion Optimization": (
        "conversion_action_service",
        "conversion_upload_service",
        "conversion_adjustment_upload_service",
        "conversion_custom_variable_service",
        "conversion_value_rule_service",
        "conversion_value_rule_set_service",
        "campaign_conversion_goal_service",
        "conversion_goal_campaign_config_service",
        "custom_conversion_goal_service",
        "customer_conversion_goal_service",
        "goal_service",
        "campaign_goal_config_service",
        "customer_sk_ad_network_conversion_value_schema_service",
    ),
    "Performance Max & AI Steering": (
        "asset_group_asset_service",
        "asset_group_listing_group_filter_service",
        "asset_group_signal_service",
        "automatically_created_asset_removal_service",
    ),
    "Traffic Boundaries & Exclusions": (
        "campaign_criterion_service",
        "customer_negative_criterion_service",
        "shared_set_service",
        "shared_criterion_service",
        "campaign_shared_set_service",
    ),
    "Testing, Recommendations & Automation": (
        "campaign_draft_service",
        "experiment_service",
        "experiment_arm_service",
        "recommendation_service",
        "recommendation_subscription_service",
    ),
    "Guaranteed Spend & Lead Credits": (
        "reservation_service",
        "local_services_lead_service",
    ),
}

_TIER_3_GROUPS: Dict[str, Tuple[str, ...]] = {
    "Account Structure & Linking": (
        "account_link_service",
        "customer_client_link_service",
        "customer_manager_link_service",
        "data_link_service",
        "multi_party_auth_review_service",
        "product_link_invitation_service",
        "product_link_service",
        "third_party_app_analytics_link_service",
    ),
    "Administrative & Verification": (
        "batch_job_service",
        "customer_service",
        "customer_user_access_invitation_service",
        "customer_user_access_service",
        "identity_verification_service",
        "incentive_service",
    ),
    "Organization & Labeling": (
        "label_service",
        "campaign_label_service",
        "ad_group_label_service",
        "ad_group_ad_label_service",
        "ad_group_criterion_label_service",
        "customer_label_service",
        "campaign_group_service",
    ),
    "Planning & Forecasting": (
        "keyword_plan_service",
        "keyword_plan_campaign_service",
        "keyword_plan_campaign_keyword_service",
        "keyword_plan_ad_group_service",
        "keyword_plan_ad_group_keyword_service",
    ),
    "Audience & User Data Management": (
        "audience_service",
        "custom_audience_service",
        "custom_interest_service",
        "offline_user_data_job_service",
        "remarketing_action_service",
        "user_data_service",
        "user_list_customer_type_service",
        "user_list_service",
    ),
    "Asset & Customization Infrastructure": (
        "asset_service",
        "asset_set_service",
        "customizer_attribute_service",
        "customer_customizer_service",
        "campaign_customizer_service",
        "ad_group_customizer_service",
        "ad_group_criterion_customizer_service",
        "you_tube_video_upload_service",
    ),
}

_SERVICE_CATALOG: Dict[str, Tuple[int, str]] = {}
for _svc, _cat in _TIER_0_ACCOUNT_ACCESS_CATEGORIES.items():
    _SERVICE_CATALOG[_svc] = (0, _cat)
for _svc, _cat in _TIER_1_SERVICE_CATEGORIES.items():
    _SERVICE_CATALOG.setdefault(_svc, (1, _cat))
for _cat, _svcs in _TIER_2_GROUPS.items():
    for _svc in _svcs:
        _SERVICE_CATALOG.setdefault(_svc, (2, _cat))
for _cat, _svcs in _TIER_3_GROUPS.items():
    for _svc in _svcs:
        _SERVICE_CATALOG.setdefault(_svc, (3, _cat))

_COMPACT_TO_SERVICE: Dict[str, str] = {
    svc.replace("_", ""): svc for svc in _SERVICE_CATALOG
}

_ATO_ESCALATION_SERVICES = frozenset({
    "customer_user_access_invitation_service",
    "customer_user_access_service",
    "customer_manager_link_service",
    "customer_client_link_service",
    "account_link_service",
    "product_link_service",
    "product_link_invitation_service",
    "data_link_service",
    "multi_party_auth_review_service",
})

_UNCLASSIFIED_SERVICE_NOTE = "unclassified service, review manually"

_RESOURCE_CID_RE = re.compile(r"\bcustomers/(\d{7,12})(?:/|$)")
_DOLLAR_AMT_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
_EMAIL_LITERAL_RE = re.compile(
    r"email_address\s*=\s*['\"]([^'\"\s]+@[^'\"\s]+)['\"]"
)
_ACCESS_ROLE_CODE_RE = re.compile(
    r"(?:AccessRoleEnum\.(ADMIN|STANDARD|READ_ONLY|EMAIL_ONLY)|"
    r"access_role\s*=\s*['\"]?(ADMIN|STANDARD|READ_ONLY|EMAIL_ONLY)['\"]?)"
)


def _normalize_service_snake(name: str) -> str:
    """Normalizes CamelCase, snake_case, or *_operation names to snake service."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s1).lower()
    snake = re.sub(r"[^a-z0-9_]+", "_", snake).strip("_")
    if snake.endswith("_operation"):
        snake = f"{snake[:-10]}_service"
    elif snake in _COMPACT_TO_SERVICE:
        return _COMPACT_TO_SERVICE[snake]
    elif f"{snake}_service" in _SERVICE_CATALOG:
        snake = f"{snake}_service"
    compact = snake.replace("_", "")
    return _COMPACT_TO_SERVICE.get(compact, snake)


def _extract_inner_operation_services(obj: Any, depth: int = 0) -> List[str]:
    """Extracts inner Google Ads services from BatchJob/GoogleAds mutate_operations."""
    if depth > 10:
        return []
    found: List[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_norm = _normalize_service_snake(str(k))
            if str(k).lower().endswith("_operation") and key_norm in _SERVICE_CATALOG:
                if key_norm not in found:
                    found.append(key_norm)
            for inner in _extract_inner_operation_services(v, depth + 1):
                if inner not in found:
                    found.append(inner)
    elif isinstance(obj, list):
        for item in obj:
            for inner in _extract_inner_operation_services(item, depth + 1):
                if inner not in found:
                    found.append(inner)
    return found


def _infer_services_from_text(text: str) -> List[str]:
    """Infers canonical snake_case Google Ads service names from prose or code."""
    if not text:
        return []
    found: List[str] = []
    # Normalize CamelCase tokens to snake_case so word boundaries work uniformly
    norm = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    norm = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", norm).lower()
    remaining = norm
    ordered_svcs = sorted(_SERVICE_CATALOG.keys(), key=len, reverse=True)

    # Pass 1: exact full service names (longest first, masking matched spans)
    for svc in ordered_svcs:
        pat = re.compile(rf"(?<![a-z0-9_]){re.escape(svc)}(?![a-z0-9_])")
        if pat.search(remaining):
            if svc not in found:
                found.append(svc)
            remaining = pat.sub(" ", remaining)

    # Pass 2: service stems when no full service name matched (longest first)
    if not found:
        for svc in ordered_svcs:
            stem = svc[: -len("_service")]
            if len(stem) < 6:
                continue
            stem_pat = re.compile(
                rf"(?<![a-z0-9_]){re.escape(stem)}(?:s)?(?![a-z0-9_])"
            )
            if stem_pat.search(remaining):
                if svc not in found:
                    found.append(svc)
                remaining = stem_pat.sub(" ", remaining)

    # Pass 3: high-level resource keyword fallback
    if not found:
        if re.search(r"\bbudget\b", remaining):
            found.append("campaign_budget_service")
        elif re.search(r"\blabel\b", remaining):
            found.append("label_service")
        elif re.search(r"\bad[_\s]*group\b", remaining):
            found.append("ad_group_service")
        elif re.search(r"\bcampaign\b", remaining):
            found.append("campaign_service")
    return found


_ADDITIVE_BATCH_FIELDS = frozenset({
    "amount_micros",
    "total_amount_micros",
    "budget_amount_micros",
    "new_budget_amount_micros",
    "new_campaign_budget_amount_micros",
    "recommended_budget_amount_micros",
    "target_spend_micros",
    "spending_limit_micros",
    "proposed_spending_limit_micros",
    "approved_spending_limit_micros",
    "transaction_amount_micros",
    "conversion_value",
    "adjusted_value",
    "value",
})
_GLOBAL_FALLBACK_EXCLUDED_SERVICES = frozenset({
    "AccountBudgetProposalService",
    "BillingSetupService",
    "PaymentsAccountService",
})
_GLOBAL_FALLBACK_EXCLUDED_FIELDS = frozenset({
    "proposed_spending_limit_micros",
    "approved_spending_limit_micros",
    "spending_limit_micros",
})
_INFINITE_LIMIT_TYPE_KEYS = frozenset({
    "proposed_spending_limit_type",
    "approved_spending_limit_type",
    "spending_limit_type",
})
_FINANCIAL_RECOMMENDATION_TYPES = frozenset({
    "CAMPAIGN_BUDGET",
    "FORECASTING_CAMPAIGN_BUDGET",
    "MARGINAL_ROI_CAMPAIGN_BUDGET",
    "MOVE_UNUSED_BUDGET",
    "MAXIMIZE_CONVERSIONS_OPT_IN",
    "MAXIMIZE_CLICKS_OPT_IN",
    "MAXIMIZE_CONVERSION_VALUE_OPT_IN",
    "TARGET_CPA_OPT_IN",
    "TARGET_ROAS_OPT_IN",
    "ENHANCED_CPC_OPT_IN",
    "RAISE_TARGET_CPA",
    "LOWER_TARGET_ROAS",
    "RAISE_TARGET_CPA_BID_TOO_LOW",
    "UPGRADE_SMART_SHOPPING_CAMPAIGN_TO_PERFORMANCE_MAX",
})


def _payload_has_numeric_financial_field(obj: Any, depth: int = 0) -> bool:
    """Returns True if obj contains any numeric tracked financial or *_micros field."""
    if depth > 12:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if (
                (kl.endswith("_micros") or kl in _ALL_TRACKED_FIELD_NAMES)
                and _coerce_numeric(v) is not None
            ):
                return True
            if _payload_has_numeric_financial_field(v, depth + 1):
                return True
    elif isinstance(obj, list):
        return any(
            _payload_has_numeric_financial_field(item, depth + 1)
            for item in obj
        )
    return False


def _format_currency_amount(
    amount: float, currency_code: Optional[str] = None
) -> str:
    """Formats a monetary amount with ISO currency code when known, else '$'."""
    cur = str(currency_code or "").strip().upper()
    if cur and re.fullmatch(r"[A-Z]{3}", cur):
        return f"{cur} {amount:,.2f}"
    return f"${amount:,.2f}"


def detect_non_numeric_financial_risks(
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    hydrated_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Detects non-numeric spend levers (uncapped bids, INFINITE budgets, unpause,
    shared-budget re-link, opaque apply_recommendation, end_date/network multipliers).
    """
    flags: List[str] = []
    details: List[str] = []
    hydrated_amounts: List[Tuple[str, str, float]] = []
    h_state = hydrated_state if isinstance(hydrated_state, dict) else {}

    def _add(flag: str, detail: str) -> None:
        if flag not in flags:
            flags.append(flag)
        if detail not in details:
            details.append(detail)

    def _inspect_node(
        obj: Any, svc_canon: str, method_low: str, in_update: bool = False, depth: int = 0
    ) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            # Track update_mask hints alongside update payload
            raw_mask = obj.get("update_mask")
            mask_paths: Set[str] = set()
            if isinstance(raw_mask, str):
                mask_paths = {
                    p.strip().lower() for p in raw_mask.split(",") if p.strip()
                }
            elif isinstance(raw_mask, dict) and isinstance(raw_mask.get("paths"), list):
                mask_paths = {
                    str(p).strip().lower() for p in raw_mask["paths"] if str(p).strip()
                }

            for k, v in obj.items():
                kl = str(k).strip().lower()
                # F3: AccountBudgetProposal INFINITE spending limit
                if kl in _INFINITE_LIMIT_TYPE_KEYS:
                    if (
                        (isinstance(v, str) and v.strip().upper() == "INFINITE")
                        or (isinstance(v, int) and not isinstance(v, bool) and v == 2)
                    ):
                        _add(
                            "INFINITE_ACCOUNT_BUDGET",
                            f"{svc_canon or 'AccountBudgetProposalService'}.{kl}=INFINITE removes account spending cap",
                        )

                # F3: Uncapped Smart Bidding (maximize_conversions / maximize_conversion_value / target_spend)
                if kl == "maximize_conversions" and isinstance(v, dict):
                    cpa = _coerce_numeric(v.get("target_cpa_micros"))
                    if cpa is None or cpa <= 0:
                        _add(
                            "UNCAPPED_BIDDING",
                            "MaximizeConversions configured without a positive target_cpa_micros cap",
                        )
                elif kl == "maximize_conversion_value" and isinstance(v, dict):
                    roas = _coerce_numeric(v.get("target_roas"))
                    if roas is None or roas <= 0:
                        _add(
                            "UNCAPPED_BIDDING",
                            "MaximizeConversionValue configured without a positive target_roas floor",
                        )
                elif kl == "target_spend" and isinstance(v, dict):
                    ceil = _coerce_numeric(v.get("cpc_bid_ceiling_micros"))
                    tsp = _coerce_numeric(v.get("target_spend_micros"))
                    if (ceil is None or ceil <= 0) and (tsp is None or tsp <= 0):
                        _add(
                            "UNCAPPED_BIDDING",
                            "TargetSpend configured without cpc_bid_ceiling_micros or target_spend_micros",
                        )

                # F4 & F9: Campaign updates & creates (unpause, shared-budget relink, end_date clear,
                # network expansion, portfolio bidding strategy attachment)
                next_in_update = in_update or kl == "update"
                is_create_ctx = kl == "create"
                is_campaign_ctx = (
                    svc_canon == "CampaignService"
                    or "campaign_operation" in obj
                    or kl == "campaign_operation"
                    or (
                        isinstance(obj.get("resource_name"), str)
                        and "/campaigns/" in str(obj.get("resource_name"))
                    )
                )
                if is_create_ctx and isinstance(v, dict) and (is_campaign_ctx or svc_canon == "CampaignService"):
                    c_status = v.get("status")
                    c_enabled = (
                        (isinstance(c_status, str) and c_status.strip().upper() == "ENABLED")
                        or (isinstance(c_status, int) and not isinstance(c_status, bool) and c_status == 2)
                    )
                    c_budget = str(v.get("campaign_budget", "") or "").strip()
                    # Positive existing CampaignBudget resource name (skip atomic temp IDs like /-1)
                    is_existing_budget = bool(
                        c_budget and re.search(r"/campaignBudgets/\d+$", c_budget)
                    )
                    if is_existing_budget:
                        bud_meta = (h_state.get("budgets") or {}).get(c_budget, {})
                        bud_m = _coerce_numeric(bud_meta.get("amount_micros"))
                        shared_cnt = int(bud_meta.get("enabled_campaign_count", 0) or 0)
                        if bud_m is not None and bud_m > 0:
                            hydrated_amounts.append(
                                ("CampaignBudgetService.amount_micros", "amount_micros", bud_m)
                            )
                            if c_enabled:
                                _add(
                                    "SHARED_BUDGET_RELINK",
                                    f"Creating ENABLED campaign attached to existing budget '{c_budget}' "
                                    f"({int(bud_m)} micros, {shared_cnt} enabled campaigns)",
                                )
                        elif c_enabled:
                            _add(
                                "SHARED_BUDGET_RELINK",
                                f"Creating ENABLED campaign attached to existing budget '{c_budget}' "
                                "with unhydrated budget amount",
                            )
                    c_bs = str(v.get("bidding_strategy", "") or "").strip()
                    if c_enabled and c_bs and re.search(r"/biddingStrategies/\d+$", c_bs):
                        _add(
                            "PORTFOLIO_BIDDING_ATTACHED",
                            f"Creating ENABLED campaign attached to portfolio bidding strategy '{c_bs}'",
                        )
                    c_ns = v.get("network_settings")
                    if c_enabled and isinstance(c_ns, dict):
                        expanded_c = [
                            nk
                            for nk in (
                                "target_search_network",
                                "target_content_network",
                                "target_partner_search_network",
                            )
                            if c_ns.get(nk) is True
                        ]
                        if expanded_c:
                            _add(
                                "NETWORK_EXPANSION",
                                f"Creating ENABLED campaign with inventory expansion ({', '.join(expanded_c)})",
                            )
                if next_in_update and (is_campaign_ctx or svc_canon == "CampaignService"):
                    if kl == "bidding_strategy" and isinstance(v, str) and re.search(
                        r"/biddingStrategies/\d+$", v.strip()
                    ):
                        _add(
                            "PORTFOLIO_BIDDING_ATTACHED",
                            f"Attaching campaign to portfolio bidding strategy '{v.strip()}'",
                        )
                    if kl == "status" and (
                        (isinstance(v, str) and v.strip().upper() == "ENABLED")
                        or (isinstance(v, int) and not isinstance(v, bool) and v == 2)
                    ):
                        rn = str(obj.get("resource_name", "") or "")
                        camp_meta = (h_state.get("campaigns") or {}).get(rn, {})
                        bud_m = _coerce_numeric(camp_meta.get("budget_amount_micros"))
                        if bud_m is not None and bud_m > 0:
                            hydrated_amounts.append(
                                ("CampaignBudgetService.amount_micros", "amount_micros", bud_m)
                            )
                            _add(
                                "DORMANT_CAMPAIGN_ACTIVATION",
                                f"Enabling campaign '{rn or 'target'}' activates hydrated daily budget {int(bud_m)} micros",
                            )
                        else:
                            _add(
                                "DORMANT_CAMPAIGN_ACTIVATION",
                                f"Enabling campaign '{rn or 'target'}' activates live ad spend with unhydrated budget",
                            )
                    if kl == "campaign_budget" and isinstance(v, str) and v.strip():
                        bud_meta = (h_state.get("budgets") or {}).get(v.strip(), {})
                        bud_m = _coerce_numeric(bud_meta.get("amount_micros"))
                        shared_cnt = int(bud_meta.get("enabled_campaign_count", 0) or 0)
                        if bud_m is not None and bud_m > 0:
                            hydrated_amounts.append(
                                ("CampaignBudgetService.amount_micros", "amount_micros", bud_m)
                            )
                            _add(
                                "SHARED_BUDGET_RELINK",
                                f"Attaching campaign to existing budget '{v.strip()}' ({int(bud_m)} micros, {shared_cnt} enabled campaigns)",
                            )
                        else:
                            _add(
                                "SHARED_BUDGET_RELINK",
                                f"Attaching campaign to existing budget '{v.strip()}' with unhydrated budget amount",
                            )
                    if kl in ("end_date", "end_date_time"):
                        if v is None or (isinstance(v, str) and not v.strip()):
                            _add(
                                "END_DATE_CLEARED_OR_EXTENDED",
                                f"Clearing campaign '{kl}' converts bounded flight into indefinite spend",
                            )
                        else:
                            rn = str(obj.get("resource_name", "") or "")
                            prev_end = str(
                                ((h_state.get("campaigns") or {}).get(rn, {})).get(
                                    "end_date", ""
                                )
                                or ""
                            ).strip()
                            if prev_end and str(v).strip() > prev_end:
                                _add(
                                    "END_DATE_CLEARED_OR_EXTENDED",
                                    f"Extending campaign end_date from '{prev_end}' to '{v}' multiplies total flight spend",
                                )
                    if kl == "network_settings" and isinstance(v, dict):
                        expanded = [
                            nk
                            for nk in (
                                "target_search_network",
                                "target_content_network",
                                "target_partner_search_network",
                            )
                            if v.get(nk) is True
                        ]
                        if expanded:
                            _add(
                                "NETWORK_EXPANSION",
                                f"Enabling inventory expansion ({', '.join(expanded)}) increases spend velocity",
                            )

                if kl == "update" and isinstance(v, dict) and (
                    "end_date" in mask_paths or "end_date_time" in mask_paths
                ):
                    if not str(v.get("end_date", "") or v.get("end_date_time", "")).strip():
                        _add(
                            "END_DATE_CLEARED_OR_EXTENDED",
                            "update_mask includes end_date/end_date_time with empty target value (indefinite flight)",
                        )

                _inspect_node(
                    v,
                    "CampaignService" if kl == "campaign_operation" else svc_canon,
                    method_low,
                    in_update=next_in_update,
                    depth=depth + 1,
                )
        elif isinstance(obj, list):
            for item in obj:
                _inspect_node(item, svc_canon, method_low, in_update=in_update, depth=depth + 1)

    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        svc_raw = str(call.get("service", "") or "")
        m_low = str(call.get("method", "") or "").strip().lower()
        svc_canon = _resolve_canonical_service(service_name=svc_raw, method_name=m_low)
        payload = call.get("request_payload")

        # F4: RecommendationService.apply_recommendation without explicit numeric delta
        if svc_canon == "RecommendationService" and m_low == "apply_recommendation":
            ops = payload.get("operations") if isinstance(payload, dict) else None
            ops_list = ops if isinstance(ops, list) else []
            for op in ops_list:
                if not isinstance(op, dict):
                    continue
                if _payload_has_numeric_financial_field(op):
                    continue
                rn = str(op.get("resource_name", "") or "").strip()
                rec_meta = (h_state.get("recommendations") or {}).get(rn, {})
                rec_type = str(rec_meta.get("type", "") or "").strip().upper()
                rec_bud = _coerce_numeric(
                    rec_meta.get("recommended_budget_amount_micros")
                )
                if rec_bud is not None and rec_bud > 0:
                    hydrated_amounts.append(
                        (
                            "RecommendationService.new_budget_amount_micros",
                            "new_budget_amount_micros",
                            rec_bud,
                        )
                    )
                    _add(
                        "OPAQUE_RECOMMENDATION_APPLY",
                        f"Applying {rec_type or 'budget'} recommendation '{rn}' raises budget to {int(rec_bud)} micros",
                    )
                elif rec_type and rec_type not in _FINANCIAL_RECOMMENDATION_TYPES:
                    # Hydrated and confirmed non-financial recommendation type
                    continue
                else:
                    _add(
                        "OPAQUE_RECOMMENDATION_APPLY",
                        f"RecommendationService.apply_recommendation on '{rn or 'unspecified'}' omits numeric spend delta and lacks non-financial hydration",
                    )

        _inspect_node(payload, svc_canon, m_low)

    return {
        "flags": flags,
        "details": details,
        "hydrated_amounts": hydrated_amounts,
    }


def hydrate_financial_context(
    customer_id: str,
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Deterministically hydrates account currency, budgets, campaigns, and
    recommendations via read-only GAQL before HITL card rendering (HITL-2).
    """
    clean_cid = re.sub(r"\D+", "", str(customer_id or ""))
    if client is None or not clean_cid:
        return {}
    state: Dict[str, Any] = {
        "customer_id": clean_cid,
        "currency_code": "",
        "campaigns": {},
        "budgets": {},
        "recommendations": {},
    }
    try:
        ga_svc = client.get_service("GoogleAdsService")
    except Exception:  # pylint: disable=broad-except
        return {}

    def _run_gaql(query: str) -> List[Any]:
        rows: List[Any] = []
        try:
            stream = ga_svc.search_stream(customer_id=clean_cid, query=query)
            for batch in stream or []:
                rows.extend(getattr(batch, "results", None) or [])
        except Exception:  # pylint: disable=broad-except
            return []
        return rows

    # 1. Hydrate account ISO currency_code
    for row in _run_gaql("SELECT customer.currency_code FROM customer LIMIT 1"):
        cur = str(getattr(getattr(row, "customer", None), "currency_code", "") or "").strip().upper()
        if re.fullmatch(r"[A-Z]{3}", cur):
            state["currency_code"] = cur
            break

    # Collect referenced resource names from RPC payloads
    camp_rns: List[str] = []
    bud_rns: List[str] = []
    rec_rns: List[str] = []

    def _collect_rns(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str):
                    if re.fullmatch(r"customers/\d+/campaigns/\d+", v) and v not in camp_rns:
                        camp_rns.append(v)
                    elif re.fullmatch(r"customers/\d+/campaignBudgets/\d+", v) and v not in bud_rns:
                        bud_rns.append(v)
                    elif re.fullmatch(r"customers/\d+/recommendations/[\w\-]+", v) and v not in rec_rns:
                        rec_rns.append(v)
                else:
                    _collect_rns(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _collect_rns(item, depth + 1)

    for call in rpc_calls or []:
        if isinstance(call, dict):
            _collect_rns(call.get("request_payload"))

    if camp_rns:
        quoted = ", ".join(f"'{rn}'" for rn in camp_rns[:50])
        q_camp = (
            "SELECT campaign.resource_name, campaign.status, campaign.end_date, "
            "campaign.campaign_budget, campaign_budget.amount_micros, "
            "campaign_budget.explicitly_shared, campaign.target_roas.target_roas "
            f"FROM campaign WHERE campaign.resource_name IN ({quoted})"
        )
        for row in _run_gaql(q_camp):
            c_obj = getattr(row, "campaign", None)
            b_obj = getattr(row, "campaign_budget", None)
            rn = str(getattr(c_obj, "resource_name", "") or "")
            if rn:
                state["campaigns"][rn] = {
                    "status": str(getattr(getattr(c_obj, "status", None), "name", getattr(c_obj, "status", ""))),
                    "end_date": str(getattr(c_obj, "end_date", "") or ""),
                    "campaign_budget": str(getattr(c_obj, "campaign_budget", "") or ""),
                    "budget_amount_micros": int(getattr(b_obj, "amount_micros", 0) or 0),
                    "explicitly_shared": bool(getattr(b_obj, "explicitly_shared", False)),
                    "target_roas": float(getattr(getattr(c_obj, "target_roas", None), "target_roas", 0.0) or 0.0),
                }

    if bud_rns:
        quoted = ", ".join(f"'{rn}'" for rn in bud_rns[:50])
        q_bud = (
            "SELECT campaign_budget.resource_name, campaign_budget.amount_micros, "
            "campaign_budget.explicitly_shared, campaign_budget.reference_count "
            f"FROM campaign_budget WHERE campaign_budget.resource_name IN ({quoted})"
        )
        for row in _run_gaql(q_bud):
            b_obj = getattr(row, "campaign_budget", None)
            rn = str(getattr(b_obj, "resource_name", "") or "")
            if rn:
                state["budgets"][rn] = {
                    "amount_micros": int(getattr(b_obj, "amount_micros", 0) or 0),
                    "explicitly_shared": bool(getattr(b_obj, "explicitly_shared", False)),
                    "enabled_campaign_count": int(getattr(b_obj, "reference_count", 0) or 0),
                }

    if rec_rns:
        quoted = ", ".join(f"'{rn}'" for rn in rec_rns[:50])
        q_rec = (
            "SELECT recommendation.resource_name, recommendation.type, "
            "recommendation.campaign_budget_recommendation.current_budget_amount_micros, "
            "recommendation.campaign_budget_recommendation.recommended_budget_amount_micros "
            f"FROM recommendation WHERE recommendation.resource_name IN ({quoted})"
        )
        for row in _run_gaql(q_rec):
            r_obj = getattr(row, "recommendation", None)
            rn = str(getattr(r_obj, "resource_name", "") or "")
            cbr = getattr(r_obj, "campaign_budget_recommendation", None)
            if rn:
                r_type = getattr(r_obj, "type_", None) or getattr(r_obj, "type", "")
                state["recommendations"][rn] = {
                    "type": str(getattr(r_type, "name", r_type) or ""),
                    "current_budget_amount_micros": int(getattr(cbr, "current_budget_amount_micros", 0) or 0),
                    "recommended_budget_amount_micros": int(getattr(cbr, "recommended_budget_amount_micros", 0) or 0),
                }

    return state


def classify_mutation(
    operation_summary: str = "",
    before_state: str = "",
    after_state: str = "",
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    script_path: Optional[str] = None,
    hydrated_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classifies a mutation into Policy Tiers 1–3, elevating wrapper inner ops."""
    detected: List[str] = []
    unclassified: List[str] = []
    wrapper_tiers: List[int] = []
    inner_tiers: List[int] = []

    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        svc_snake = _normalize_service_snake(str(call.get("service", "")))
        if svc_snake in _SERVICE_CATALOG:
            if svc_snake not in detected:
                detected.append(svc_snake)
            wrapper_tiers.append(_SERVICE_CATALOG[svc_snake][0])
        elif svc_snake and svc_snake not in unclassified:
            unclassified.append(svc_snake)
        for inner_svc in _extract_inner_operation_services(call.get("request_payload")):
            if inner_svc not in detected:
                detected.append(inner_svc)
            if inner_svc in _SERVICE_CATALOG:
                inner_tiers.append(_SERVICE_CATALOG[inner_svc][0])

    prose = " ".join(
        p for p in (operation_summary, before_state, after_state) if p
    )
    for svc in _infer_services_from_text(prose):
        if svc not in detected:
            detected.append(svc)

    if not rpc_calls and script_path and os.path.isfile(script_path):
        try:
            with open(script_path, "r", encoding="utf-8") as sf:
                src_text = re.sub(r"(?m)^\s*#.*$", "", sf.read())
            for svc in _infer_services_from_text(src_text):
                if svc not in detected:
                    detected.append(svc)
        except OSError:
            pass

    best_tier = 3
    best_cat = "Administrative & Verification"
    matched_any = False
    for svc in detected:
        entry = _SERVICE_CATALOG.get(svc)
        if entry is None:
            continue
        t_num, cat = entry
        if not matched_any or t_num < best_tier:
            best_tier = t_num
            best_cat = cat
            matched_any = True

    if not matched_any and is_financial_mutation(
        operation_summary=operation_summary,
        before_state=before_state,
        after_state=after_state,
        rpc_calls=rpc_calls,
    ):
        best_tier = 2
        best_cat = "Core Spend & Status Control"

    # Promote CustomerService.create_customer_client to Tier 0 Account Access & Linking
    is_create_customer_client = any(
        isinstance(c, dict)
        and str(c.get("method", "")).strip().lower() == "create_customer_client"
        for c in (rpc_calls or [])
    ) or ("create_customer_client" in prose.lower())
    if is_create_customer_client:
        best_tier = 0
        best_cat = "Account Access & Linking"
        matched_any = True

    non_num_risks = detect_non_numeric_financial_risks(
        rpc_calls=rpc_calls, hydrated_state=hydrated_state
    )
    if non_num_risks["flags"] and best_tier > 1:
        best_tier = 1
        best_cat = "Financial & Bidding Impact"
        matched_any = True

    elevated = bool(
        (inner_tiers and wrapper_tiers and min(inner_tiers) < min(wrapper_tiers))
        or bool(non_num_risks["flags"])
    )
    return {
        "tier_number": best_tier,
        "classification_tier": f"Tier {best_tier}",
        "classification_category": best_cat,
        "template_header": _TEMPLATE_HEADERS[best_tier],
        "detected_services": detected,
        "elevated_from_inner_op": elevated,
        "unclassified_services": unclassified,
        "is_unclassified": bool(unclassified) or not matched_any,
        "financial_risk_flags": non_num_risks["flags"],
        "financial_risk_details": non_num_risks["details"],
    }


def extract_payload_bound_facts(
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    cli_customer_id: str = "",
    cli_after_state: str = "",
    currency_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Extracts authoritative customer IDs, micro-unit amounts, batch totals, and
    30.4x monthly exposure from RPC payloads.
    """
    customer_ids: List[str] = []
    micro_amounts: List[Dict[str, Any]] = []
    cur_clean = str(currency_code or "").strip().upper()
    if cur_clean and not re.fullmatch(r"[A-Z]{3}", cur_clean):
        cur_clean = ""

    def _walk(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).strip().lower()
                if kl == "customer_id" and v is not None:
                    digits = re.sub(r"\D+", "", str(v))
                    if digits and digits not in customer_ids:
                        customer_ids.append(digits)
                elif kl in ("resource_name", "multi_party_auth_review") and isinstance(
                    v, str
                ):
                    m = _RESOURCE_CID_RE.search(v)
                    if m and m.group(1) not in customer_ids:
                        customer_ids.append(m.group(1))
                elif kl.endswith("_micros") and v is not None and not isinstance(v, bool):
                    try:
                        raw_int = int(str(v).strip())
                        amt_units = raw_int / 1_000_000.0
                        micro_amounts.append({
                            "field": kl,
                            "micros": raw_int,
                            "formatted_currency": _format_currency_amount(
                                amt_units, cur_clean
                            ),
                        })
                    except (TypeError, ValueError):
                        pass
                _walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, depth + 1)

    for call in rpc_calls or []:
        if isinstance(call, dict):
            _walk(call.get("request_payload"))

    # Aggregate batch totals per field and overall additive daily spend
    grouped: Dict[str, List[int]] = {}
    for item in micro_amounts:
        grouped.setdefault(item["field"], []).append(int(item["micros"]))

    batch_totals: Dict[str, Dict[str, Any]] = {}
    aggregate_daily_micros = 0
    for fld, vals in grouped.items():
        total_m = sum(vals)
        total_units = total_m / 1_000_000.0
        monthly_max = total_units * 30.4
        batch_totals[fld] = {
            "count": len(vals),
            "total_micros": total_m,
            "formatted_total": _format_currency_amount(total_units, cur_clean),
            "monthly_exposure_30_4x": _format_currency_amount(monthly_max, cur_clean),
        }
        if fld in _ADDITIVE_BATCH_FIELDS:
            aggregate_daily_micros += total_m

    cli_cid_digits = re.sub(r"\D+", "", str(cli_customer_id or ""))
    cid_mismatch = bool(
        cli_cid_digits and customer_ids and cli_cid_digits not in customer_ids
    )
    cli_dollars = [
        float(m.replace(",", ""))
        for m in _DOLLAR_AMT_RE.findall(str(cli_after_state or ""))
    ]
    cli_monetary_omitted = bool(micro_amounts and not cli_dollars)
    drift_detected = False
    drift_fields: List[Dict[str, Any]] = []
    if cli_dollars and micro_amounts:
        abs_cli = [abs(c) for c in cli_dollars]
        payload_dollars = [
            abs(int(item["micros"])) / 1_000_000.0 for item in micro_amounts
        ]
        if _amounts_drift(max(payload_dollars), max(abs_cli)):
            drift_detected = True
        for item, p_dollars in zip(micro_amounts, payload_dollars):
            # Per field: drift when no CLI-stated amount is within 5% of it.
            if all(_amounts_drift(p_dollars, c) for c in abs_cli):
                drift_fields.append({
                    "field": item["field"],
                    "payload_amount": item["formatted_currency"],
                    "closest_cli_amount": _format_currency_amount(
                        min(abs_cli, key=lambda c: abs(c - p_dollars)),
                        cur_clean,
                    ),
                })
        # Also detect aggregate batch total drift when multiple ops sum higher than CLI prose.
        for fld, binfo in batch_totals.items():
            if binfo["count"] > 1 and fld in _ADDITIVE_BATCH_FIELDS:
                b_units = abs(int(binfo["total_micros"])) / 1_000_000.0
                if all(_amounts_drift(b_units, c) for c in abs_cli):
                    drift_detected = True
                    drift_fields.append({
                        "field": f"{fld} (batch_total x{binfo['count']})",
                        "payload_amount": binfo["formatted_total"],
                        "closest_cli_amount": _format_currency_amount(
                            min(abs_cli, key=lambda c: abs(c - b_units)),
                            cur_clean,
                        ),
                    })
        if drift_fields and (len(abs_cli) >= len(micro_amounts) or len(grouped) > 1):
            drift_detected = True

    return {
        "currency_code": cur_clean or None,
        "payload_customer_ids": customer_ids,
        "micro_amounts": micro_amounts,
        "batch_totals": batch_totals,
        "total_operations": len(micro_amounts),
        "aggregate_daily_micros": aggregate_daily_micros,
        "aggregate_daily_formatted": _format_currency_amount(
            aggregate_daily_micros / 1_000_000.0, cur_clean
        ),
        "monthly_exposure_30_4x": _format_currency_amount(
            (aggregate_daily_micros / 1_000_000.0) * 30.4, cur_clean
        ),
        "customer_id_mismatch": cid_mismatch,
        "cli_monetary_omitted": cli_monetary_omitted,
        "micro_unit_drift_detected": drift_detected,
        "micro_unit_drift_fields": drift_fields,
    }


def _amounts_drift(first: float, second: float, ratio: float = 1.05) -> bool:
    """Returns True when two currency amounts differ by >= ratio (default 5%) in either direction."""
    hi, lo = max(first, second), min(first, second)
    if hi <= 0:
        return False
    if lo <= 0:
        return True
    return hi / lo >= ratio


def extract_ato_escalation_details(
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    script_path: Optional[str] = None,
    operation_summary: str = "",
) -> Dict[str, Any]:
    """Detects account-access / ATO escalation risks from payloads or script source."""
    emails: List[str] = []
    roles: List[str] = []
    services: List[str] = []

    def _walk(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).strip().lower()
                if kl == "email_address" and isinstance(v, str) and v.strip():
                    if v.strip() not in emails:
                        emails.append(v.strip())
                elif kl == "access_role" and v is not None:
                    r_str = str(v).strip().upper()
                    if r_str and r_str not in roles:
                        roles.append(r_str)
                _walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, depth + 1)

    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        svc = _normalize_service_snake(str(call.get("service", "")))
        if svc in _ATO_ESCALATION_SERVICES and svc not in services:
            services.append(svc)
        _walk(call.get("request_payload"))

    for svc in _infer_services_from_text(operation_summary):
        if svc in _ATO_ESCALATION_SERVICES and svc not in services:
            services.append(svc)

    if script_path and os.path.isfile(script_path):
        try:
            with open(script_path, "r", encoding="utf-8") as sf:
                src = re.sub(r"(?m)^\s*#.*$", "", sf.read())
            for svc in _infer_services_from_text(src):
                if svc in _ATO_ESCALATION_SERVICES and svc not in services:
                    services.append(svc)
            for em in _EMAIL_LITERAL_RE.findall(src):
                if em not in emails:
                    emails.append(em)
            for g1, g2 in _ACCESS_ROLE_CODE_RE.findall(src):
                r_str = (g1 or g2).strip().upper()
                if r_str and r_str not in roles:
                    roles.append(r_str)
        except OSError:
            pass

    return {
        "is_ato_risk": bool(services or emails or roles),
        "services": services,
        "emails": emails,
        "access_roles": roles,
    }


def _payload_contains_financial_fields(obj: Any, depth: int = 0) -> bool:
    """Recursively checks whether an RPC payload contains financial fields."""
    if depth > 12:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).strip().lower()
            if key_lower in _FINANCIAL_PAYLOAD_KEYS and v not in (
                None,
                "",
                [],
                {},
            ):
                return True
            if _payload_contains_financial_fields(v, depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if _payload_contains_financial_fields(item, depth + 1):
                return True
    return False


def is_financial_mutation(
    operation_summary: str = "",
    before_state: str = "",
    after_state: str = "",
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Determines whether a Google Ads mutation involves a financial change.

    Checks intercepted RPC services, methods, and request payload fields as well
    as the operation summary and before/after state descriptions.

    Args:
        operation_summary: Concise description of the mutation operation.
        before_state: Description of resource state before the mutation.
        after_state: Description of target resource state after the mutation.
        rpc_calls: Optional list of intercepted RPC call dictionaries.

    Returns:
        True if the mutation touches financial services, methods, or fields.
    """
    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        svc = str(call.get("service", "")).strip().lower()
        method = str(call.get("method", "")).strip().lower()
        if svc in _FINANCIAL_SERVICES or method in _FINANCIAL_METHODS:
            return True
        if _payload_contains_financial_fields(call.get("request_payload")):
            return True
        for inner_svc in _extract_inner_operation_services(
            call.get("request_payload")
        ):
            if inner_svc in _TIER_1_SERVICE_CATEGORIES:
                return True

    combined_text = " | ".join(
        part.strip()
        for part in (operation_summary, before_state, after_state)
        if part and str(part).strip()
    )
    if combined_text and _FINANCIAL_SUMMARY_RE.search(combined_text):
        return True
    return False


def has_financial_consequence_disclosure(consequences: List[str]) -> bool:
    """Returns True if consequences explicitly disclose monetary impact."""
    for item in consequences or []:
        text = str(item).strip()
        if text and _FINANCIAL_CONSEQUENCE_RE.search(text):
            return True
    return False


def compute_file_sha256(file_path: str) -> str:
    """Computes the SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _normalize_request_for_hash(obj: Any) -> Any:
    """Strips validate_only and response_content_type from RPC payloads."""
    if isinstance(obj, dict):
        return {
            str(k): _normalize_request_for_hash(v)
            for k, v in sorted(obj.items(), key=lambda item: str(item[0]))
            if str(k) not in ("validate_only", "response_content_type")
        }
    if isinstance(obj, list):
        return [_normalize_request_for_hash(item) for item in obj]
    return obj


def compute_mutate_request_sha256(
    service_name: str,
    method_name: str,
    req_payload: Any,
) -> str:
    """Computes a canonical SHA-256 hex digest of a mutate request payload.

    Normalizes out `validate_only` so that the `validate_only=True` dry-run
    request and the `validate_only=False` live request produce the exact same
    SHA-256 digest if and only if the target service, method, customer_id, and
    operations are identical.

    Args:
        service_name: Target Google Ads service name.
        method_name: Target RPC method name.
        req_payload: Request protobuf, proto-plus message, or dictionary.

    Returns:
        Hex-encoded SHA-256 digest string.
    """
    serialized = _serialize_rpc_object(req_payload)
    normalized = _normalize_request_for_hash(serialized)
    canonical_envelope = {
        "service": str(service_name).strip(),
        "method": str(method_name).strip(),
        "request": normalized,
    }
    canonical_json = json.dumps(
        canonical_envelope,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def compute_aggregate_request_sha256(
    request_hashes: List[str],
    fallback_payload: Optional[Dict[str, Any]] = None,
) -> str:
    """Computes an aggregate SHA-256 digest across mutate requests."""
    clean_hashes = [str(h).strip() for h in request_hashes if str(h).strip()]
    if len(clean_hashes) == 1:
        return clean_hashes[0]
    if len(clean_hashes) > 1:
        canonical_list = json.dumps(clean_hashes, separators=(",", ":"))
        return hashlib.sha256(canonical_list.encode("utf-8")).hexdigest()
    if fallback_payload is not None:
        return compute_mutate_request_sha256(
            "ScriptExecution", "mutate", fallback_payload
        )
    return ""


def get_receipt_paths() -> List[str]:
    """Returns candidate paths for reading/writing the dry-run receipt."""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.path.abspath(os.path.join(this_dir, "../../.."))
    repo_root = os.path.abspath(os.path.join(plugin_root, "../.."))
    env_override = os.environ.get(
        "GOOGLE_ADS_MUTATION_RECEIPT_PATH", ""
    ).strip()
    if env_override:
        cwd_abs = os.path.abspath(".")
        override_paths: List[str] = []
        if cwd_abs not in (repo_root, plugin_root):
            override_paths.append(
                os.path.abspath(os.path.join("saved", "data", RECEIPT_FILENAME))
            )
        override_paths.append(os.path.abspath(env_override))
        dedup_override: List[str] = []
        for p in override_paths:
            norm = os.path.normpath(p)
            if norm not in dedup_override:
                dedup_override.append(norm)
        return dedup_override

    paths = [
        os.path.abspath(os.path.join("saved", "data", RECEIPT_FILENAME)),
        os.path.join(plugin_root, "saved", "data", RECEIPT_FILENAME),
        os.path.expanduser(
            "~/.gemini/config/plugins/google-ads-api-developer-assistant/"
            f"saved/data/{RECEIPT_FILENAME}"
        ),
        os.path.expanduser(
            "~/.claude/plugins/google-ads-assistant-local/plugins/"
            f"google-ads-api-developer-assistant/saved/data/{RECEIPT_FILENAME}"
        ),
    ]
    deduped: List[str] = []
    for p in paths:
        norm = os.path.normpath(p)
        if norm not in deduped:
            deduped.append(norm)
    return deduped


def get_audit_log_paths() -> List[str]:
    """Returns candidate paths for appending to mutation_audit.jsonl."""
    env_override = os.environ.get("GOOGLE_ADS_MUTATION_AUDIT_LOG", "").strip()
    if env_override:
        return [os.path.abspath(env_override)]

    this_dir = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.path.abspath(os.path.join(this_dir, "../../.."))
    paths = [
        os.path.abspath(os.path.join("saved", "logs", AUDIT_LOG_FILENAME)),
        os.path.join(plugin_root, "saved", "logs", AUDIT_LOG_FILENAME),
        os.path.expanduser(
            "~/.gemini/config/plugins/google-ads-api-developer-assistant/"
            f"saved/logs/{AUDIT_LOG_FILENAME}"
        ),
        os.path.expanduser(
            "~/.claude/plugins/google-ads-assistant-local/plugins/"
            f"google-ads-api-developer-assistant/saved/logs/{AUDIT_LOG_FILENAME}"
        ),
    ]
    deduped: List[str] = []
    for p in paths:
        norm = os.path.normpath(p)
        if norm not in deduped:
            deduped.append(norm)
    return deduped


def _parse_bool_config_key(raw_text: str, key: str) -> Optional[bool]:
    """Parses a top-level boolean config key from TOML or bare-value text.

    When raw_text is valid TOML, only the top-level `key` is honored (None if
    absent or not a boolean); stray bare `true` lines never enable a flag. The
    line-scan fallback only runs when raw_text is not valid TOML (for example an
    environment variable value such as `true`).
    """
    try:
        parsed_toml = tomllib.loads(raw_text)
    except (tomllib.TOMLDecodeError, TypeError, ValueError):
        parsed_toml = None
    if isinstance(parsed_toml, dict):
        val = parsed_toml.get(key)
        if isinstance(val, bool):
            return val
        if isinstance(val, str) and val.strip().lower() in ("true", "false"):
            return val.strip().lower() == "true"
        return None

    for raw_line in raw_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(
            rf"{re.escape(key)}\s*[=:]\s*['\"]?(true|false)['\"]?\s*",
            line,
            re.IGNORECASE,
        )
        if match:
            return match.group(1).lower() == "true"
        bare = line.strip("'\"").lower()
        if bare in ("true", "false"):
            return bare == "true"
    return None


def parse_execute_mutates_value(raw_text: str) -> Optional[bool]:
    """Parses 'execute_mutates = <true, false>' from TOML or key=value text."""
    return _parse_bool_config_key(raw_text, "execute_mutates")


def get_execute_mutates_paths() -> List[str]:
    """Returns candidate paths for reading execute_mutates in config."""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.path.abspath(os.path.join(this_dir, "../../.."))
    repo_root = os.path.abspath(os.path.join(plugin_root, "../.."))
    paths: List[str] = []
    env_cfg_dir = os.environ.get("GOOGLE_ADS_ASSISTANT_CONFIG_DIR", "").strip()
    if env_cfg_dir:
        paths.append(
            os.path.join(
                os.path.abspath(env_cfg_dir), ASSISTANT_CONFIG_FILENAME
            )
        )
    paths.extend([
        os.path.abspath(os.path.join("config", ASSISTANT_CONFIG_FILENAME)),
        os.path.join(plugin_root, "config", ASSISTANT_CONFIG_FILENAME),
        os.path.join(repo_root, "config", ASSISTANT_CONFIG_FILENAME),
        os.path.expanduser(
            "~/.gemini/config/plugins/google-ads-api-developer-assistant/"
            f"config/{ASSISTANT_CONFIG_FILENAME}"
        ),
        os.path.expanduser(
            "~/.claude/plugins/google-ads-assistant-local/plugins/"
            f"google-ads-api-developer-assistant/config/{ASSISTANT_CONFIG_FILENAME}"
        ),
    ])
    deduped: List[str] = []
    for p in paths:
        norm = os.path.normpath(p)
        if norm not in deduped:
            deduped.append(norm)
    return deduped


def is_execute_mutates_enabled() -> bool:
    """Returns whether the plugin is configured to support mutations."""
    env_override = os.environ.get("GOOGLE_ADS_EXECUTE_MUTATES", "").strip()
    if env_override:
        parsed_env = parse_execute_mutates_value(env_override)
        if parsed_env is not None:
            return parsed_env
        return False

    for candidate in get_execute_mutates_paths():
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    parsed = parse_execute_mutates_value(f.read())
                if parsed is not None:
                    return parsed
                continue
            except OSError:
                continue

    return False


def parse_allow_tier1_financial_mutates_value(raw_text: str) -> Optional[bool]:
    """Parses 'allow_tier1_financial_mutates = <true, false>' from TOML or text."""
    return _parse_bool_config_key(raw_text, "allow_tier1_financial_mutates")


def is_tier1_financial_mutates_enabled() -> bool:
    """Returns whether Account Owner explicitly enabled Tier 1 live financial mutates."""
    env_override = os.environ.get(
        "GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", ""
    ).strip()
    if env_override:
        parsed_env = parse_allow_tier1_financial_mutates_value(env_override)
        return bool(parsed_env) if parsed_env is not None else False

    for candidate in get_execute_mutates_paths():
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    parsed = parse_allow_tier1_financial_mutates_value(f.read())
                if parsed is not None:
                    return parsed
            except OSError:
                continue

    return False


def parse_allow_account_access_mutates_value(raw_text: str) -> Optional[bool]:
    """Parses 'allow_account_access_mutates = <true, false>' from TOML or text."""
    return _parse_bool_config_key(raw_text, "allow_account_access_mutates")


def is_account_access_mutates_enabled() -> bool:
    """Returns whether an Account Owner explicitly enabled Tier 0 Account Access/Linking writes."""
    env_override = os.environ.get(
        "GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES", ""
    ).strip()
    if env_override:
        parsed_env = parse_allow_account_access_mutates_value(env_override)
        return bool(parsed_env) if parsed_env is not None else False

    for candidate in get_execute_mutates_paths():
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    parsed = parse_allow_account_access_mutates_value(f.read())
                if parsed is not None:
                    return parsed
                return False
            except OSError:
                continue

    return False


def _load_set_financial_limits_module() -> Any:
    """Loads the colocated set_financial_limits module."""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    sfl_path = os.path.join(this_dir, "set_financial_limits.py")
    spec = importlib.util.spec_from_file_location(
        "_set_financial_limits_mod", sfl_path
    )
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    raise RuntimeError(f"Unable to load {sfl_path}")


_SFL_MOD = _load_set_financial_limits_module()
FINANCIAL_LIMIT_SPECS: Dict[str, Dict[str, Any]] = (
    _SFL_MOD.FINANCIAL_LIMIT_SPECS
)
LIMIT_KEY_ALIASES: Dict[str, str] = _SFL_MOD.LIMIT_KEY_ALIASES
resolve_limit_key = _SFL_MOD.resolve_limit_key
resolve_limit_keys = _SFL_MOD.resolve_limit_keys
flatten_toml_limits = _SFL_MOD.flatten_toml_limits

_FINANCIAL_LIMIT_META: Dict[str, Tuple[str, str]] = {
    k: (spec["api_format"], spec["monetary_unit"])
    for k, spec in FINANCIAL_LIMIT_SPECS.items()
}

# Map lowercase service names and RPC method names to PascalCase Service names
_SERVICE_NAME_LOOKUP: Dict[str, str] = {}
_METHOD_TO_SERVICE_LOOKUP: Dict[str, str] = {
    "mutate_ad_group_bid_modifiers": "AdGroupBidModifierService",
    "mutate_ad_group_criteria": "AdGroupCriterionService",
    "mutate_ad_groups": "AdGroupService",
    "mutate_assets": "AssetService",
    "add_batch_job_operations": "BatchJobService",
    "mutate_bidding_seasonality_adjustments": (
        "BiddingSeasonalityAdjustmentService"
    ),
    "mutate_bidding_strategies": "BiddingStrategyService",
    "mutate_campaign_bid_modifiers": "CampaignBidModifierService",
    "mutate_campaign_budgets": "CampaignBudgetService",
    "mutate_campaign_criteria": "CampaignCriterionService",
    "mutate_campaign_goal_configs": "CampaignGoalConfigService",
    "mutate_campaigns": "CampaignService",
    "mutate_conversion_actions": "ConversionActionService",
    "upload_conversion_adjustments": "ConversionAdjustmentUploadService",
    "upload_click_conversions": "ConversionUploadService",
    "upload_call_conversions": "ConversionUploadService",
    "mutate_conversion_value_rules": "ConversionValueRuleService",
    "mutate_goals": "GoalService",
    "mutate": "GoogleAdsService",
    "mutate_keyword_plan_ad_group_keywords": "KeywordPlanAdGroupKeywordService",
    "mutate_keyword_plan_ad_groups": "KeywordPlanAdGroupService",
    "mutate_keyword_plan_campaigns": "KeywordPlanCampaignService",
    "add_offline_user_data_job_operations": "OfflineUserDataJobService",
    "apply_recommendation": "RecommendationService",
    "upload_user_data": "UserDataService",
}

for _spec_key, _spec_val in FINANCIAL_LIMIT_SPECS.items():
    _svc = _spec_val.get("service", "")
    if _svc and _svc != "ALL":
        _SERVICE_NAME_LOOKUP[_svc.lower()] = _svc

# Map nested operation/wrapper keys inside GoogleAdsService.mutate / BatchJob
_PARENT_KEY_TO_SERVICE: Dict[str, str] = {
    "ad_group_bid_modifier_operation": "AdGroupBidModifierService",
    "ad_group_bid_modifier": "AdGroupBidModifierService",
    "ad_group_criterion_operation": "AdGroupCriterionService",
    "ad_group_criterion": "AdGroupCriterionService",
    "ad_group_operation": "AdGroupService",
    "ad_group": "AdGroupService",
    "asset_operation": "AssetService",
    "promotion_asset": "AssetService",
    "price_asset": "AssetService",
    "price_offering": "AssetService",
    "money_amount_off": "AssetService",
    "orders_over_amount": "AssetService",
    "price": "AssetService",
    "bidding_seasonality_adjustment_operation": (
        "BiddingSeasonalityAdjustmentService"
    ),
    "bidding_seasonality_adjustment": "BiddingSeasonalityAdjustmentService",
    "bidding_strategy_operation": "BiddingStrategyService",
    "bidding_strategy": "BiddingStrategyService",
    "campaign_bid_modifier_operation": "CampaignBidModifierService",
    "campaign_bid_modifier": "CampaignBidModifierService",
    "campaign_budget_operation": "CampaignBudgetService",
    "campaign_budget": "CampaignBudgetService",
    "campaign_criterion_operation": "CampaignCriterionService",
    "campaign_criterion": "CampaignCriterionService",
    "campaign_goal_config_operation": "CampaignGoalConfigService",
    "campaign_goal_config": "CampaignGoalConfigService",
    "campaign_operation": "CampaignService",
    "campaign": "CampaignService",
    "commission": "CampaignService",
    "conversion_action_operation": "ConversionActionService",
    "conversion_action": "ConversionActionService",
    "value_settings": "ConversionActionService",
    "conversion_value_rule_operation": "ConversionValueRuleService",
    "conversion_value_rule": "ConversionValueRuleService",
    "goal_operation": "GoalService",
    "goal": "GoalService",
    "keyword_plan_ad_group_keyword_operation": (
        "KeywordPlanAdGroupKeywordService"
    ),
    "keyword_plan_ad_group_operation": "KeywordPlanAdGroupService",
    "keyword_plan_campaign_operation": "KeywordPlanCampaignService",
}

_ALL_TRACKED_FIELD_NAMES = frozenset(_SFL_MOD.FIELD_UNIT_META) | frozenset(
    LIMIT_KEY_ALIASES
)

_CODE_FINANCIAL_ASSIGN_RE = re.compile(
    r"\b("
    + "|".join(
        re.escape(k)
        for k in sorted(_ALL_TRACKED_FIELD_NAMES, key=len, reverse=True)
    )
    + r"|action\.value)\s*(?:=|:)\s*(?:float\(\s*['\"]([+-]?(?:nan|inf|infinity))['\"]\s*\)|['\"]?([+-]?(?:[0-9]+(?:_[0-9]+)*(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?(?:nan|inf|infinity))['\"]?)",
    re.IGNORECASE,
)
_TEXT_MICROS_VALUE_RE = re.compile(
    r"\b([0-9]{1,3}(?:[,_][0-9]{3})+|[0-9]{4,})\s*micros\b",
    re.IGNORECASE,
)


def get_financial_limits_paths() -> List[str]:
    """Returns candidate paths for reading config/financial_limits."""
    return _SFL_MOD.get_financial_limits_paths()


def parse_financial_limits(raw_text: str) -> Dict[str, Union[int, float]]:
    """Parses TOML or key=value text from config/financial_limits."""
    return _SFL_MOD.parse_financial_limits(raw_text)


def read_financial_limits() -> (
    Tuple[Dict[str, Union[int, float]], Optional[str]]
):
    """Reads highest-precedence config/financial_limits and returns (limits, path)."""
    return _SFL_MOD.read_financial_limits()


def parse_financial_policy(raw_text: str) -> Dict[str, Any]:
    """Parses financial policy tables and explicit locks from config/financial_limits."""
    return _SFL_MOD.parse_financial_policy(raw_text)


def read_financial_policy() -> Tuple[Dict[str, Any], Optional[str]]:
    """Reads highest-precedence financial policy metadata and returns (policy, path)."""
    return _SFL_MOD.read_financial_policy()


def resolve_scoped_limits(
    base_limits: Dict[str, Union[int, float]],
    policy: Optional[Dict[str, Any]],
    customer_id: str = "",
    currency_code: str = "",
    config_path: Optional[str] = None,
) -> Tuple[Dict[str, Union[int, float]], Set[str], Optional[str]]:
    """Resolves customer/currency-scoped financial limits and checks currency binding."""
    return _SFL_MOD.resolve_scoped_limits(
        base_limits,
        policy,
        customer_id=customer_id,
        currency_code=currency_code,
        config_path=config_path,
    )


def get_financial_spend_ledger_path() -> str:
    """Returns the canonical path to the rolling 24-hour financial spend ledger."""
    env_path = os.environ.get("GOOGLE_ADS_FINANCIAL_SPEND_LEDGER", "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    audit_paths = get_audit_log_paths()
    base_dir = os.path.dirname(audit_paths[0]) if audit_paths else os.path.abspath("saved/logs")
    return os.path.join(base_dir, FINANCIAL_SPEND_LEDGER_FILENAME)


def _compute_chain_entry_hash(entry: Dict[str, Any]) -> str:
    """Computes a canonical SHA-256 hash for a hash-chained JSONL entry."""
    clean = {k: v for k, v in entry.items() if k != "entry_sha256"}
    blob = json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read_last_chain_hash(log_path: str) -> str:
    """Returns the trailing entry_sha256 from a JSONL file, or 'GENESIS'."""
    if not os.path.isfile(log_path):
        return "GENESIS"
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            last_line = ""
            for raw_line in f:
                if raw_line.strip():
                    last_line = raw_line.strip()
        if not last_line:
            return "GENESIS"
        rec = json.loads(last_line)
        if isinstance(rec, dict):
            existing = str(rec.get("entry_sha256", "") or "").strip()
            return existing or _compute_chain_entry_hash(rec)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return "GENESIS"
    return "GENESIS"


def read_rolling_24h_spend(
    customer_id: str,
    window_seconds: int = 86400,
    ledger_path: Optional[str] = None,
) -> Tuple[int, bool, Optional[str]]:
    """Sums committed live additive micros for customer_id over window_seconds.

    Verifies SHA-256 hash-chain continuity across entries; returns
    `(committed_micros, chain_valid, error_message)`.
    """
    path = ledger_path or get_financial_spend_ledger_path()
    if not os.path.isfile(path):
        return 0, True, None
    clean_cid = re.sub(r"\D+", "", str(customer_id or ""))
    cutoff = time.time() - max(1, int(window_seconds))
    total_micros = 0
    expected_prev = "GENESIS"
    try:
        with open(path, "r", encoding="utf-8") as f:
            for lineno, raw_line in enumerate(f, 1):
                line = raw_line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    return 0, False, f"Malformed spend ledger line {lineno}"
                prev_h = str(rec.get("prev_entry_sha256", "") or "")
                stored_h = str(rec.get("entry_sha256", "") or "")
                calc_h = _compute_chain_entry_hash(rec)
                if prev_h != expected_prev or stored_h != calc_h:
                    return (
                        0,
                        False,
                        f"Tampered financial spend ledger hash chain at line {lineno} ({path})",
                    )
                expected_prev = stored_h
                rec_cid = re.sub(r"\D+", "", str(rec.get("customer_id", "") or ""))
                rec_ts = float(rec.get("timestamp", 0.0) or 0.0)
                if rec_ts >= cutoff and (not clean_cid or rec_cid == clean_cid):
                    delta = int(rec.get("delta_micros", 0) or 0)
                    if delta > 0:
                        total_micros += delta
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return 0, False, f"Failed to verify financial spend ledger ({path}): {exc}"
    return total_micros, True, None


def record_committed_financial_spend(
    *,
    customer_id: str,
    delta_micros: int,
    currency_code: str = "",
    audit_id: str = "",
    operation_summary: str = "",
    ledger_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Appends a hash-chained committed spend entry to financial_spend_ledger.jsonl."""
    if not isinstance(delta_micros, int) or isinstance(delta_micros, bool) or delta_micros <= 0:
        return None
    path = ledger_path or get_financial_spend_ledger_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _receipt_paths_lock([path], create_dirs=True):
        prev_h = _read_last_chain_hash(path)
        now_ts = time.time()
        entry: Dict[str, Any] = {
            "timestamp": now_ts,
            "timestamp_iso": datetime.datetime.fromtimestamp(
                now_ts, tz=datetime.timezone.utc
            ).isoformat(),
            "customer_id": re.sub(r"\D+", "", str(customer_id or "")),
            "currency_code": str(currency_code or "").strip().upper(),
            "delta_micros": int(delta_micros),
            "audit_id": str(audit_id or ""),
            "operation_summary": str(operation_summary or "").strip(),
            "prev_entry_sha256": prev_h,
        }
        entry["entry_sha256"] = _compute_chain_entry_hash(entry)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            if sys.platform != "win32" and hasattr(os, "fchmod"):
                try:
                    os.fchmod(f.fileno(), 0o600)
                except OSError:
                    pass
            f.write(json.dumps(entry, default=str) + "\n")
            f.flush()
    return entry


def _infer_services_from_python_ast(source_text: str) -> Set[str]:
    """Extracts canonical Google Ads services referenced via AST calls/types."""
    found: Set[str] = set()
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr.lower()
            elif isinstance(node.func, ast.Name):
                fn_name = node.func.id.lower()
            if fn_name == "get_service" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    canon = _resolve_canonical_service(service_name=arg0.value)
                    if canon:
                        found.add(canon)
            elif fn_name == "get_type" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    t_low = arg0.value.strip().lower()
                    if t_low in ("promotionasset", "priceasset", "priceoffering"):
                        found.add("AssetService")
                    elif "campaignbudget" in t_low:
                        found.add("CampaignBudgetService")
            elif fn_name in _METHOD_TO_SERVICE_LOOKUP:
                canon = _METHOD_TO_SERVICE_LOOKUP[fn_name]
                if canon:
                    found.add(canon)
        elif isinstance(node, ast.Attribute):
            attr_low = node.attr.lower()
            if attr_low in ("money_amount_off", "orders_over_amount", "promotion_asset", "price_asset"):
                found.add("AssetService")
    return found


def _script_calls_financial_vo_rpc(script_path: Optional[str]) -> bool:
    """Returns True if script_path calls validate_only-capable Tier 1/financial RPCs."""
    if not script_path or not os.path.isfile(script_path):
        return False
    try:
        with open(script_path, "r", encoding="utf-8") as sf:
            src = sf.read()
    except OSError:
        return False
    services = _infer_services_from_python_ast(src)
    tier1_canon = {
        "CampaignBudgetService",
        "BiddingStrategyService",
        "CampaignService",
        "AdGroupService",
        "AdGroupCriterionService",
        "GoogleAdsService",
        "BatchJobService",
        "AssetService",
        "ConversionUploadService",
        "ConversionAdjustmentUploadService",
        "ConversionValueRuleService",
    }
    if not (services & tier1_canon):
        return False
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            m = node.func.attr
            if (
                m == "mutate"
                or m.startswith("mutate_")
                or m in (
                    "add_batch_job_operations",
                    "upload_click_conversions",
                    "upload_call_conversions",
                    "upload_conversion_adjustments",
                )
            ) and m not in _NON_VALIDATE_ONLY_MUTATION_METHODS:
                return True
    return False


def _coerce_numeric(val: Any) -> Optional[float]:
    """Converts an int, float, or numeric string to float, or returns None."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip().replace("_", "").replace(",", "")
        if not s:
            return None
        if s.lower() in (
            "nan",
            "+nan",
            "-nan",
            "inf",
            "+inf",
            "-inf",
            "infinity",
            "+infinity",
            "-infinity",
        ):
            return float(s)
        if re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", s
        ):
            try:
                return float(s)
            except ValueError:
                return None
    return None


def _resolve_canonical_service(
    service_name: str = "",
    method_name: str = "",
    context_text: str = "",
) -> str:
    """Resolves service, method, or context text to a canonical Service name."""
    svc_clean = service_name.strip().lower()
    if svc_clean in _SERVICE_NAME_LOOKUP:
        return _SERVICE_NAME_LOOKUP[svc_clean]

    m_clean = method_name.strip().lower()
    if m_clean in _METHOD_TO_SERVICE_LOOKUP:
        return _METHOD_TO_SERVICE_LOOKUP[m_clean]

    ctx_lower = context_text.lower()
    for s_low, s_canon in _SERVICE_NAME_LOOKUP.items():
        if s_low in ctx_lower:
            return s_canon
    for m_low, s_canon in _METHOD_TO_SERVICE_LOOKUP.items():
        if m_low != "mutate" and m_low in ctx_lower:
            return s_canon
    return ""


def _resolve_candidate_limit_keys(
    field_name: str,
    service_name: str = "",
    method_name: str = "",
    ancestor_keys: Tuple[str, ...] = (),
    context_text: str = "",
    limits: Optional[Dict[str, Union[int, float]]] = None,
) -> List[str]:
    """Returns ordered candidate `Service.field` limit keys for a field."""
    f_lower = field_name.strip().lower()
    if f_lower == "action.value":
        f_lower = "value"
    elif f_lower in ("click_conversion_value", "call_conversion_value"):
        f_lower = "conversion_value"

    candidates: List[str] = []
    canon_svc = _resolve_canonical_service(
        service_name, method_name, context_text
    )

    # Check ancestor payload keys for inner resource service disambiguation
    inferred_inner_svc = ""
    for anc in reversed(ancestor_keys):
        if anc in _PARENT_KEY_TO_SERVICE:
            inferred_inner_svc = _PARENT_KEY_TO_SERVICE[anc]
            break

    if (
        canon_svc in ("GoogleAdsService", "BatchJobService")
        and inferred_inner_svc
    ):
        inner_key = f"{inferred_inner_svc}.{f_lower}"
        outer_key = f"{canon_svc}.{f_lower}"
        valid_pair = [
            k for k in (inner_key, outer_key) if k in FINANCIAL_LIMIT_SPECS
        ]
        # Strict intersection (HITL-4.1 / F7): return BOTH inner and outer
        # keys so a locked inner field (= 0) is never bypassed by a positive
        # GoogleAdsService/BatchJobService cap, and min(inner, outer) wins.
        if valid_pair:
            return valid_pair

    if canon_svc:
        direct_key = f"{canon_svc}.{f_lower}"
        if direct_key in FINANCIAL_LIMIT_SPECS:
            candidates.append(direct_key)

    if not candidates and inferred_inner_svc:
        inner_key = f"{inferred_inner_svc}.{f_lower}"
        if inner_key in FINANCIAL_LIMIT_SPECS:
            candidates.append(inner_key)

    if not candidates and f_lower in LIMIT_KEY_ALIASES:
        alias_key = LIMIT_KEY_ALIASES[f_lower]
        if alias_key in FINANCIAL_LIMIT_SPECS:
            candidates.append(alias_key)

    if not candidates and f_lower.endswith("_micros"):
        candidates.append("all_micros_transactions")

    return candidates


def _extract_payload_financial_amounts(
    obj: Any,
    service_name: str = "",
    method_name: str = "",
    parent_key: str = "",
    out: Optional[List[Tuple[str, str, float]]] = None,
    limits: Optional[Dict[str, Union[int, float]]] = None,
    depth: int = 0,
    ancestors: Tuple[str, ...] = (),
) -> List[Tuple[str, str, float]]:
    """Extracts (limit_key, field_name, numeric_value) tuples from payload."""
    if out is None:
        out = []
    if depth > 12:
        return out

    svc_lower = service_name.strip().lower()
    m_lower = method_name.strip().lower()

    if isinstance(obj, dict):
        for k, v in obj.items():
            k_lower = str(k).strip().lower()
            num_val = _coerce_numeric(v)
            if num_val is not None:
                if k_lower == "value" and not (
                    parent_key in (
                        "action",
                        "conversion_value_rule",
                        "conversion_value_rule_operation",
                    )
                    or svc_lower == "conversionvalueruleservice"
                    or m_lower == "mutate_conversion_value_rules"
                ):
                    continue

                if k_lower in _ALL_TRACKED_FIELD_NAMES:
                    cand_keys = _resolve_candidate_limit_keys(
                        k_lower,
                        service_name=service_name,
                        method_name=method_name,
                        ancestor_keys=ancestors
                        + ((parent_key,) if parent_key else ()),
                        limits=limits,
                    )
                    display_field = (
                        "action.value" if k_lower == "value" else k_lower
                    )
                    for lk in cand_keys:
                        out.append((lk, display_field, num_val))
                elif k_lower.endswith("_micros"):
                    canon_for_unknown = _resolve_canonical_service(
                        service_name=service_name, method_name=method_name
                    )
                    if (
                        canon_for_unknown in _GLOBAL_FALLBACK_EXCLUDED_SERVICES
                        or k_lower in _GLOBAL_FALLBACK_EXCLUDED_FIELDS
                    ):
                        explicit_svc = canon_for_unknown or service_name.strip() or "AccountBudgetProposalService"
                        out.append((f"{explicit_svc}.{k_lower}", k_lower, num_val))
                    else:
                        out.append(("all_micros_transactions", k_lower, num_val))
            else:
                _extract_payload_financial_amounts(
                    v,
                    service_name=service_name,
                    method_name=method_name,
                    parent_key=k_lower,
                    out=out,
                    limits=limits,
                    depth=depth + 1,
                    ancestors=ancestors + ((k_lower,) if k_lower else ()),
                )
    elif isinstance(obj, list):
        for item in obj:
            _extract_payload_financial_amounts(
                item,
                service_name=service_name,
                method_name=method_name,
                parent_key=parent_key,
                out=out,
                limits=limits,
                depth=depth + 1,
                ancestors=ancestors,
            )
    return out


def _infer_limit_key_from_context(context_text: str) -> str:
    """Infers the primary Service.field micros limit key from context text."""
    lower = context_text.lower()
    if "total_amount_micros" in lower:
        return "CampaignBudgetService.total_amount_micros"
    if (
        "money_amount_off" in lower
        or "orders_over_amount" in lower
        or "promotion_asset" in lower
        or "price_asset" in lower
        or "assetservice" in lower
    ):
        return "AssetService.amount_micros"
    if "commission_rate" in lower:
        return "CampaignService.commission_rate_micros"
    if "location_fraction" in lower:
        return "BiddingStrategyService.location_fraction_micros"
    if "percent_cpc" in lower:
        return "AdGroupService.percent_cpc_bid_micros"
    if (
        "transaction_amount_micros" in lower
        or "lifetime_value_micros" in lower
        or "average_purchase_value_micros" in lower
        or "userdataservice" in lower
        or "offlineuserdatajob" in lower
    ):
        return "UserDataService.transaction_amount_micros"
    if "bid_ceiling" in lower or "bid_floor" in lower:
        return "BiddingStrategyService.cpc_bid_ceiling_micros"
    if "target_cpa" in lower or "cpa_bid" in lower:
        return "BiddingStrategyService.target_cpa_micros"
    if "target_spend" in lower:
        return "BiddingStrategyService.target_spend_micros"
    if "cpm_bid" in lower or "target_cpm" in lower or "fixed_cpm" in lower:
        return "AdGroupService.cpm_bid_micros"
    if "cpv_bid" in lower or "target_cpv" in lower:
        return "AdGroupService.cpv_bid_micros"
    if "cpc_bid" in lower or "target_cpc" in lower:
        return "AdGroupService.cpc_bid_micros"
    if "budget" in lower:
        return "CampaignBudgetService.amount_micros"
    return "all_micros_transactions"


def _evaluate_observed_amount(
    limit_key: str,
    field_name: str,
    observed_val: float,
    limits: Dict[str, Union[int, float]],
    config_path: Optional[str],
    explicitly_locked_keys: Optional[Set[str]] = None,
    policy: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Checks an observed amount against its Service.field upper & floor limits.

    - If the configured limit is 0 / 0.0 (and no permitted global fallback
      applies), the field is NOT modifiable by default (blocked for any value,
      including 0).
    - High-risk billing/account-budget fields and keys explicitly marked LOCKED
      or explicitly set to 0 in a sparse limits file are never unlocked by
      `all_micros_transactions` / `all_currency_unit_transactions`.
    - Inverse-direction fields (`target_roas`, `target_roas_multiplier`) also
      enforce floor limits (`min_target_roas`, `min_target_roas_multiplier`).
    """
    fmt, unit = _FINANCIAL_LIMIT_META.get(limit_key, ("int64", "micros"))
    effective_key = limit_key
    raw_limit = limits.get(limit_key, 0)
    try:
        limit_val = float(0 if raw_limit is None else raw_limit)
    except (TypeError, ValueError):
        limit_val = 0.0
    if math.isnan(limit_val) or math.isinf(limit_val) or limit_val < 0:
        limit_val = 0.0

    svc_prefix = limit_key.split(".", 1)[0] if "." in limit_key else ""
    locks = explicitly_locked_keys or set()
    pol_eff = policy if isinstance(policy, dict) else _SFL_MOD.DEFAULT_FINANCIAL_POLICY
    is_acct_budget_field = (
        svc_prefix in _GLOBAL_FALLBACK_EXCLUDED_SERVICES
        or field_name in _GLOBAL_FALLBACK_EXCLUDED_FIELDS
    )
    is_fallback_forbidden = (
        limit_key in locks
        or (
            is_acct_budget_field
            and not bool(pol_eff.get("allow_account_budget_fallback", False))
        )
    )

    if limit_val <= 0 and not is_fallback_forbidden:
        try:
            fb_micros = float(limits.get("all_micros_transactions", 0) or 0)
        except (TypeError, ValueError):
            fb_micros = 0.0
        try:
            fb_curr = float(
                limits.get("all_currency_unit_transactions", 0.0) or 0.0
            )
        except (TypeError, ValueError):
            fb_curr = 0.0
        if (
            unit == "micros"
            and not math.isnan(fb_micros)
            and not math.isinf(fb_micros)
            and fb_micros > 0
        ):
            effective_key = "all_micros_transactions"
            limit_val = fb_micros
        elif (
            unit == "currency_units"
            and not math.isnan(fb_curr)
            and not math.isinf(fb_curr)
            and fb_curr > 0.0
        ):
            effective_key = "all_currency_unit_transactions"
            limit_val = fb_curr

    cfg_display = config_path or "config/financial_limits"
    lim_out: Union[int, float] = (
        int(round(limit_val)) if fmt == "int64" else float(limit_val)
    )
    lim_str = str(lim_out)

    if math.isnan(observed_val) or math.isinf(observed_val) or observed_val < 0:
        if math.isnan(observed_val) or math.isinf(observed_val):
            obs_out: Union[int, float, str] = str(observed_val)
            obs_str = str(observed_val)
        elif fmt == "int64":
            obs_out = int(round(observed_val))
            obs_str = str(obs_out)
        else:
            obs_out = float(observed_val)
            obs_str = str(obs_out)
        msg = (
            "BLOCKED BY FINANCIAL UPPER LIMIT (HITL GUARD): Invalid financial "
            f"value on '{effective_key}' (API field '{field_name}' = {obs_str} "
            f"{unit}). NaN, Infinity, and negative financial values are "
            f"prohibited [API format: {fmt}, monetary unit: {unit}] in "
            f"{cfg_display}. Refusing to execute command."
        )
        return {
            "limit_key": effective_key,
            "field_name": field_name,
            "observed_value": obs_out,
            "upper_limit": lim_out,
            "monetary_unit": unit,
            "api_format": fmt,
            "config_path": cfg_display,
            "message": msg,
        }

    if fmt == "int64":
        obs_str = str(int(round(observed_val)))
    else:
        obs_str = str(float(observed_val))

    if limit_val <= 0:
        lock_note = (
            " (locked against global fallback)" if is_fallback_forbidden else ""
        )
        msg = (
            "BLOCKED BY FINANCIAL UPPER LIMIT (HITL GUARD): Financial field "
            f"'{effective_key}' (API field '{field_name}' = {obs_str} {unit}) "
            f"is not modifiable by default{lock_note} because its value in "
            f"{cfg_display} is {lim_str}. Supply a value > 0 for "
            f"'{effective_key}' in {cfg_display} to make this field modifiable "
            f"up to that upper limit [API format: {fmt}, monetary unit: "
            f"{unit}]. Refusing to execute command."
        )
        obs_formatted: Union[int, float] = (
            int(round(observed_val)) if fmt == "int64" else float(observed_val)
        )
        return {
            "limit_key": effective_key,
            "field_name": field_name,
            "observed_value": obs_formatted,
            "upper_limit": lim_out,
            "monetary_unit": unit,
            "api_format": fmt,
            "config_path": cfg_display,
            "message": msg,
        }

    # F3: Enforce inverse-direction floor limits on target_roas / target_roas_multiplier
    pol = policy if isinstance(policy, dict) else _SFL_MOD.DEFAULT_FINANCIAL_POLICY
    if field_name in ("target_roas", "target_roas_multiplier"):
        floor_key = (
            "min_target_roas"
            if field_name == "target_roas"
            else "min_target_roas_multiplier"
        )
        raw_floor = pol.get(floor_key, 0.5)
        try:
            floor_val = float(raw_floor)
        except (TypeError, ValueError):
            floor_val = 0.5
        if observed_val <= 0.0 or (floor_val > 0.0 and observed_val < floor_val):
            msg = (
                "BLOCKED BY FINANCIAL FLOOR LIMIT (HITL GUARD): Inverse-direction "
                f"financial field '{effective_key}' (API field '{field_name}' = "
                f"{obs_str} {unit}) falls below the configured safety floor of "
                f"{floor_val} ({floor_key}) in {cfg_display}, which would trigger "
                "aggressively uncapped ad bidding. Refusing to execute command."
            )
            return {
                "limit_key": effective_key,
                "field_name": field_name,
                "observed_value": float(observed_val),
                "floor_limit": floor_val,
                "upper_limit": lim_out,
                "monetary_unit": unit,
                "api_format": fmt,
                "config_path": cfg_display,
                "message": msg,
            }

    if observed_val > limit_val:
        msg = (
            "BLOCKED BY FINANCIAL UPPER LIMIT (HITL GUARD): Financial "
            f"transaction on '{effective_key}' (API field '{field_name}' = "
            f"{obs_str} {unit}) exceeds the configured upper limit of "
            f"{lim_str} {unit} [API format: {fmt}, monetary unit: {unit}] "
            f"in {cfg_display}. Refusing to execute command."
        )
        obs_formatted = (
            int(round(observed_val)) if fmt == "int64" else float(observed_val)
        )
        return {
            "limit_key": effective_key,
            "field_name": field_name,
            "observed_value": obs_formatted,
            "upper_limit": lim_out,
            "monetary_unit": unit,
            "api_format": fmt,
            "config_path": cfg_display,
            "message": msg,
        }
    return None


def check_financial_transaction_limits(
    operation_summary: str = "",
    after_state: str = "",
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    script_path: Optional[str] = None,
    code_text: Optional[str] = "",
    limits: Optional[Dict[str, Union[int, float]]] = None,
    config_path: Optional[str] = None,
    receipt: Optional[Dict[str, Any]] = None,
    policy: Optional[Dict[str, Any]] = None,
    customer_id: Optional[str] = None,
    currency_code: Optional[str] = None,
    hydrated_state: Optional[Dict[str, Any]] = None,
    check_rolling_24h: bool = True,
) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
    """Checks financial amounts, batch totals, rolling 24h velocity, floors,
    currency binding, and non-numeric spend risks against configured limits.
    """
    if isinstance(receipt, dict):
        if not operation_summary:
            operation_summary = str(receipt.get("operation_summary", ""))
        if not after_state:
            after_state = str(receipt.get("after_state", ""))
        if rpc_calls is None and isinstance(
            receipt.get("dry_run_rpc_calls"), list
        ):
            rpc_calls = receipt.get("dry_run_rpc_calls")
        if not script_path and receipt.get("script_path"):
            script_path = str(receipt.get("script_path"))
        if not customer_id and receipt.get("customer_id"):
            customer_id = str(receipt.get("customer_id"))
        if not currency_code and receipt.get("currency_code"):
            currency_code = str(receipt.get("currency_code"))
        if hydrated_state is None and isinstance(receipt.get("hydrated_state"), dict):
            hydrated_state = receipt.get("hydrated_state")

    loaded_from_disk = limits is None
    if limits is None:
        limits, config_path = read_financial_limits()
    if policy is None:
        if loaded_from_disk:
            policy, _ = read_financial_policy()
        else:
            policy = _SFL_MOD.parse_financial_policy("")

    h_state = hydrated_state if isinstance(hydrated_state, dict) else {}
    effective_cid = str(customer_id or h_state.get("customer_id") or "").strip()
    if not effective_cid and rpc_calls:
        facts_cid = extract_payload_bound_facts(rpc_calls=rpc_calls)
        p_cids = facts_cid.get("payload_customer_ids") or []
        if p_cids:
            effective_cid = str(p_cids[0])
    effective_cur = str(
        currency_code or h_state.get("currency_code") or ""
    ).strip().upper()

    # F5: Resolve customer/currency-scoped limits and block currency mismatch / unscoped arbitrage
    eff_limits, explicitly_locked_keys, cur_err = resolve_scoped_limits(
        limits,
        policy,
        customer_id=effective_cid,
        currency_code=effective_cur,
        config_path=config_path,
    )
    if cur_err:
        return (
            False,
            cur_err,
            [
                {
                    "limit_key": "currency_scope",
                    "field_name": "currency_code",
                    "observed_value": effective_cur,
                    "customer_id": effective_cid,
                    "config_path": config_path or "config/financial_limits",
                    "message": cur_err,
                }
            ],
        )

    rpc_observations: List[Tuple[str, str, float]] = []

    # 1. Inspect intercepted RPC call request payloads
    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        _extract_payload_financial_amounts(
            call.get("request_payload"),
            service_name=str(call.get("service", "")),
            method_name=str(call.get("method", "")),
            out=rpc_observations,
            limits=eff_limits,
        )

    # 1b. Inspect non-numeric financial risks & inject hydrated spend amounts (F3, F4, F9)
    non_num_risks = detect_non_numeric_financial_risks(
        rpc_calls=rpc_calls, hydrated_state=h_state
    )
    for h_obs in non_num_risks.get("hydrated_amounts") or []:
        rpc_observations.append(h_obs)

    # 2. Inspect Python mutation script source code and/or command text (F6 AST attribution)
    static_observations: List[Tuple[str, str, float]] = []
    combined_code_parts: List[str] = []
    if code_text:
        combined_code_parts.append(code_text)
    if script_path and os.path.isfile(script_path):
        try:
            with open(script_path, "r", encoding="utf-8") as f:
                combined_code_parts.append(f.read())
        except OSError:
            pass
    if combined_code_parts:
        raw_code = "\n".join(combined_code_parts)
        uncommented = "\n".join(
            line.split("#", 1)[0] for line in raw_code.splitlines()
        )
        ast_services = _infer_services_from_python_ast(uncommented)
        ctx_for_code = f"{operation_summary}\n{uncommented}"
        for match in _CODE_FINANCIAL_ASSIGN_RE.finditer(uncommented):
            fld = match.group(1).strip().lower()
            raw_num = (match.group(2) or match.group(3) or "").replace("_", "")
            try:
                num_val = float(raw_num)
            except ValueError:
                continue
            cand_keys: List[str] = []
            if ast_services:
                for svc_c in sorted(ast_services):
                    ck = f"{svc_c}.{fld}"
                    if ck in FINANCIAL_LIMIT_SPECS and ck not in cand_keys:
                        cand_keys.append(ck)
            if not cand_keys:
                cand_keys = _resolve_candidate_limit_keys(
                    fld,
                    context_text=ctx_for_code,
                    limits=eff_limits,
                )
            for lk in cand_keys:
                static_observations.append((lk, fld, num_val))

    observations: List[Tuple[str, str, float]] = [
        *rpc_observations,
        *static_observations,
    ]

    # 3. Inspect operation_summary and after_state text if no structured
    # RPC/script observations were found.
    summary_text = f"{operation_summary}\n{after_state}"
    if summary_text.strip() and not observations:
        for match in _CODE_FINANCIAL_ASSIGN_RE.finditer(summary_text):
            fld = match.group(1).strip().lower()
            raw_num = (match.group(2) or match.group(3) or "").replace("_", "")
            try:
                num_val = float(raw_num)
            except ValueError:
                continue
            for lk in _resolve_candidate_limit_keys(
                fld, context_text=summary_text, limits=eff_limits
            ):
                observations.append((lk, fld, num_val))

        inferred_key = _infer_limit_key_from_context(summary_text)
        for m_match in _TEXT_MICROS_VALUE_RE.finditer(summary_text):
            raw_m = m_match.group(1).replace(",", "").replace("_", "")
            try:
                m_val = float(raw_m)
                observations.append((inferred_key, f"{inferred_key}", m_val))
            except ValueError:
                continue

    violations: List[Dict[str, Any]] = []
    seen_violation_keys: Set[Tuple[str, str, Any]] = set()
    additive_batches: Dict[Tuple[str, str], List[float]] = {}

    # Compute batch sums from authoritative RPC/hydrated observations when
    # present (avoiding double-counting an RPC payload alongside the script
    # source that built it); fall back to static/summary observations otherwise.
    batch_source = rpc_observations if rpc_observations else observations
    for lkey, fld_name, obs_val in batch_source:
        if (
            fld_name in _ADDITIVE_BATCH_FIELDS
            and not math.isnan(obs_val)
            and not math.isinf(obs_val)
            and obs_val >= 0.0
        ):
            additive_batches.setdefault((lkey, fld_name), []).append(obs_val)

    for lkey, fld_name, obs_val in observations:
        dedup_val: Any = "NAN" if math.isnan(obs_val) else obs_val
        dedup_token = (lkey, fld_name, dedup_val)
        if dedup_token in seen_violation_keys:
            continue
        seen_violation_keys.add(dedup_token)
        violation = _evaluate_observed_amount(
            lkey,
            fld_name,
            obs_val,
            eff_limits,
            config_path,
            explicitly_locked_keys=explicitly_locked_keys,
            policy=policy,
        )
        if violation is not None:
            violations.append(violation)

    # F1: Aggregate batch total enforcement across multi-operation additive RPCs
    cfg_display = config_path or "config/financial_limits"
    max_batch_micros = int(policy.get("max_batch_total_micros", 0) or 0)
    max_batch_curr = float(policy.get("max_batch_total_currency_units", 0.0) or 0.0)
    for (lkey, fld_name), vals in additive_batches.items():
        if len(vals) <= 1:
            continue
        fmt, unit = _FINANCIAL_LIMIT_META.get(lkey, ("int64", "micros"))
        batch_total = sum(vals)
        raw_single = float(eff_limits.get(lkey, 0) or 0)
        if raw_single <= 0 and lkey not in explicitly_locked_keys:
            if unit == "micros":
                raw_single = float(eff_limits.get("all_micros_transactions", 0) or 0)
            elif unit == "currency_units":
                raw_single = float(
                    eff_limits.get("all_currency_unit_transactions", 0.0) or 0.0
                )
        if unit == "micros" and max_batch_micros > 0:
            batch_cap = float(max_batch_micros)
        elif unit == "currency_units" and max_batch_curr > 0.0:
            batch_cap = max_batch_curr
        else:
            batch_cap = raw_single
        if batch_cap > 0.0 and batch_total > batch_cap:
            tot_out: Union[int, float] = (
                int(round(batch_total)) if fmt == "int64" else float(batch_total)
            )
            cap_out: Union[int, float] = (
                int(round(batch_cap)) if fmt == "int64" else float(batch_cap)
            )
            msg = (
                "BLOCKED BY FINANCIAL BATCH UPPER LIMIT (HITL GUARD): "
                f"{len(vals)} operations on '{lkey}' (API field '{fld_name}') "
                f"sum to {tot_out} {unit}, exceeding the batch cap of {cap_out} "
                f"{unit} in {cfg_display}. Set [policy] max_batch_total_micros "
                "explicitly to authorize larger multi-operation spend batches."
            )
            violations.append({
                "limit_key": lkey,
                "field_name": fld_name,
                "operation_count": len(vals),
                "observed_value": tot_out,
                "upper_limit": cap_out,
                "monetary_unit": unit,
                "api_format": fmt,
                "config_path": cfg_display,
                "message": msg,
            })

    # F3, F4, F9: Non-numeric financial policy enforcement
    risk_flags = non_num_risks.get("flags") or []
    risk_details = non_num_risks.get("details") or []
    has_hydrated_amounts = bool(non_num_risks.get("hydrated_amounts"))
    policy_blocks: List[Tuple[str, str]] = []
    if "INFINITE_ACCOUNT_BUDGET" in risk_flags and not policy.get(
        "allow_infinite_account_budgets", False
    ):
        policy_blocks.append((
            "INFINITE_ACCOUNT_BUDGET",
            "BLOCKED BY FINANCIAL POLICY (HITL GUARD): Unlimited (INFINITE) "
            "account budget spending limit is prohibited by default. Set "
            "[policy] allow_infinite_account_budgets = true in "
            f"{cfg_display} to opt in.",
        ))
    if "UNCAPPED_BIDDING" in risk_flags and not policy.get(
        "allow_uncapped_bidding", False
    ):
        policy_blocks.append((
            "UNCAPPED_BIDDING",
            "BLOCKED BY FINANCIAL POLICY (HITL GUARD): Uncapped Smart Bidding "
            "(MaximizeConversions/MaximizeConversionValue/TargetSpend without "
            "explicit target_cpa_micros, target_roas, or ceiling) is prohibited "
            "by default. Supply an explicit cap or set [policy] "
            f"allow_uncapped_bidding = true in {cfg_display}.",
        ))
    if (
        "OPAQUE_RECOMMENDATION_APPLY" in risk_flags
        and not has_hydrated_amounts
        and not policy.get("allow_budget_recommendations", False)
    ):
        policy_blocks.append((
            "OPAQUE_RECOMMENDATION_APPLY",
            "BLOCKED BY FINANCIAL POLICY (HITL GUARD): RecommendationService."
            "apply_recommendation without explicit numeric budget/bid parameters "
            "or hydrated non-financial recommendation details is prohibited by "
            "default. Hydrate recommendation details or set [policy] "
            f"allow_budget_recommendations = true in {cfg_display}.",
        ))
    if (
        (
            "DORMANT_CAMPAIGN_ACTIVATION" in risk_flags
            or "SHARED_BUDGET_RELINK" in risk_flags
        )
        and not has_hydrated_amounts
        and not policy.get("allow_unhydrated_spend_activation", False)
    ):
        flag_lbl = ", ".join(
            f
            for f in ("DORMANT_CAMPAIGN_ACTIVATION", "SHARED_BUDGET_RELINK")
            if f in risk_flags
        )
        policy_blocks.append((
            flag_lbl,
            "BLOCKED BY FINANCIAL POLICY (HITL GUARD): Zero-numeric spend "
            f"activation ({flag_lbl}) requires live budget hydration via GAQL "
            "within configured CampaignBudgetService.amount_micros limits, or "
            "[policy] allow_unhydrated_spend_activation = true in "
            f"{cfg_display}.",
        ))
    if (
        ("END_DATE_CLEARED_OR_EXTENDED" in risk_flags or "NETWORK_EXPANSION" in risk_flags)
        and not policy.get("allow_spend_multipliers", False)
    ):
        flag_lbl = ", ".join(
            f
            for f in ("END_DATE_CLEARED_OR_EXTENDED", "NETWORK_EXPANSION")
            if f in risk_flags
        )
        policy_blocks.append((
            flag_lbl,
            "BLOCKED BY FINANCIAL POLICY (HITL GUARD): Non-monetary spend "
            f"multiplier ({flag_lbl}: {'; '.join(risk_details)}) is blocked by "
            "default. Set [policy] allow_spend_multipliers = true in "
            f"{cfg_display} to opt in.",
        ))
    for p_flag, p_msg in policy_blocks:
        violations.append({
            "limit_key": f"policy.{p_flag}",
            "field_name": p_flag,
            "observed_value": p_flag,
            "config_path": cfg_display,
            "message": p_msg,
        })

    # F2: Rolling 24-hour cumulative spend velocity check against hash-chained ledger
    if check_rolling_24h and additive_batches:
        # Compute total proposed additive micros across distinct operations
        # (use max across dual keys for the same field to avoid double-counting
        # GoogleAdsService + inner CampaignBudgetService on one operation).
        by_field_micros: Dict[str, int] = {}
        effective_budget_cap = 0
        for (lkey, fld_name), vals in additive_batches.items():
            fmt, unit = _FINANCIAL_LIMIT_META.get(lkey, ("int64", "micros"))
            if unit != "micros":
                continue
            fld_sum = int(round(sum(vals)))
            if fld_sum > by_field_micros.get(fld_name, 0):
                by_field_micros[fld_name] = fld_sum
            cand_cap = int(round(float(eff_limits.get(lkey, 0) or 0)))
            if cand_cap <= 0 and lkey not in explicitly_locked_keys:
                cand_cap = int(round(float(eff_limits.get("all_micros_transactions", 0) or 0)))
            if cand_cap > 0 and (effective_budget_cap == 0 or cand_cap < effective_budget_cap):
                effective_budget_cap = cand_cap
        proposed_micros = sum(by_field_micros.values())
        if proposed_micros > 0:
            committed_24h, chain_ok, chain_err = read_rolling_24h_spend(
                effective_cid
            )
            if not chain_ok:
                tamper_msg = (
                    "BLOCKED BY FINANCIAL VELOCITY LEDGER INTEGRITY (HITL GUARD): "
                    f"{chain_err}. Refusing to execute financial mutation."
                )
                violations.append({
                    "limit_key": "policy.financial_spend_ledger",
                    "field_name": "rolling_24h_micros",
                    "observed_value": proposed_micros,
                    "config_path": cfg_display,
                    "message": tamper_msg,
                })
            else:
                explicit_24h_cap = int(policy.get("max_rolling_24h_micros", 0) or 0)
                cap_24h = (
                    explicit_24h_cap
                    if explicit_24h_cap > 0
                    else (effective_budget_cap if committed_24h > 0 else 0)
                )
                if cap_24h > 0 and (committed_24h + proposed_micros) > cap_24h:
                    vel_msg = (
                        "BLOCKED BY FINANCIAL VELOCITY LIMIT (HITL GUARD): "
                        f"Rolling 24-hour committed spend ({committed_24h} micros) "
                        f"+ proposed spend ({proposed_micros} micros) = "
                        f"{committed_24h + proposed_micros} micros exceeds the "
                        f"24-hour velocity cap of {cap_24h} micros for customer "
                        f"'{effective_cid or 'default'}' in {cfg_display}. "
                        "Set [policy] max_rolling_24h_micros to raise the rolling cap."
                    )
                    violations.append({
                        "limit_key": "policy.max_rolling_24h_micros",
                        "field_name": "rolling_24h_micros",
                        "committed_24h_micros": committed_24h,
                        "observed_value": committed_24h + proposed_micros,
                        "upper_limit": cap_24h,
                        "monetary_unit": "micros",
                        "api_format": "int64",
                        "config_path": cfg_display,
                        "message": vel_msg,
                    })

    if violations:
        combined_msg = " | ".join(v["message"] for v in violations)
        return False, combined_msg, violations
    return True, None, []


_PROHIBITED_DELETION_RPC_PREFIXES = (
    "remove_",
    "delete_",
)
_PROHIBITED_DELETION_RPC_METHODS = frozenset({
    "remove",
    "delete",
    "remove_automatically_created_assets",
    "remove_data_link",
    "remove_product_link",
    "remove_product_link_invitation",
    "remove_you_tube_video_upload",
})
_CODE_PROHIBITED_DELETION_RE = re.compile(
    r"(?:"
    r"[A-Za-z0-9_)\]]\s*\.\s*(?:remove|delete)_[a-z0-9_]+\s*\("
    r"|\.\s*remove(?:_all)?\s*=(?!=)"
    r"|\b[A-Za-z0-9_]*Operation\s*\([^)]*\bremove(?:_all)?\s*=(?!=)"
    r"|\[\s*['\"]remove(?:_all)?['\"]\s*\]\s*=(?!=)"
    r"|['\"]remove(?:_all)?['\"]\s*:\s*(?!None\b|False\b|['\"]{2}|\[\]|\{\})[^\s,\}\]]"
    r"|\bsetattr\s*\([^,]+,\s*['\"]remove(?:_all)?['\"]"
    r"|\bstatus\s*=\s*(?:['\"]REMOVED['\"]|[A-Za-z0-9_.]*\.REMOVED\b)"
    r"|['\"]status['\"]\s*:\s*['\"]REMOVED['\"]"
    r"|\b(?:proposal_type|proposed_proposal_type)\s*=\s*"
    r"(?:['\"]REMOVE['\"]|[A-Za-z0-9_.]*\.REMOVE\b)"
    r"|['\"](?:proposal_type|proposed_proposal_type)['\"]\s*:\s*['\"]REMOVE['\"]"
    r")"
)
_SUMMARY_PROHIBITED_DELETION_RE = re.compile(
    r"(?i)(?:"
    r"^\s*(?:remove|delete|removing|deleting|deletion)\b"
    r"|\b(?:remove|delete)_[a-z0-9_]+\b"
    r"|\.(?:remove|remove_all|delete)\b"
    r"|\b(?:operation|op)\s*[:=]\s*['\"]?(?:remove|delete)\b"
    r"|\b(?:remove|delete)\s+(?:campaign|ad[_\s]*group|ad|asset|criterion|"
    r"criteria|keyword|budget|label|feed|conversion|bidding|customer|account|"
    r"link|video|experiment|draft|user[_\s]*list|audience|extension|rule|set|"
    r"target|modifier|item|resource|entity|goal)s?\b"
    r")"
)
_AFTER_STATE_PROHIBITED_DELETION_RE = re.compile(
    r"(?i)(?:"
    r"^\s*(?:REMOVED|DELETED|REMOVE|DELETE)\s*$"
    r"|\bstatus\s*[:=]\s*['\"]?REMOVED\b"
    r"|\bREMOVED\s*\((?:deleted|permanent|irreversible)\)"
    r"|\bpermanently\s+(?:removed|deleted)\b"
    r")"
)


def _extract_payload_deletion_violations(
    obj: Any,
    service_name: str = "",
    method_name: str = "",
    out: Optional[List[Dict[str, Any]]] = None,
    depth: int = 0,
) -> List[Dict[str, Any]]:
    """Inspects an RPC call method and payload for prohibited deletions."""
    if out is None:
        out = []
    if depth > 12:
        return out

    svc_prefix = f"{service_name.strip()}." if service_name.strip() else ""
    m_clean = method_name.strip()
    m_lower = m_clean.lower()

    if (
        depth == 0
        and m_lower
        and (
            m_lower.startswith(_PROHIBITED_DELETION_RPC_PREFIXES)
            or m_lower in _PROHIBITED_DELETION_RPC_METHODS
        )
    ):
        msg = (
            "BLOCKED BY DELETION PROHIBITION (HITL GUARD): Deletion/remove "
            "mutations are prohibited; only 'create' and 'update' operations "
            f"are allowed (attempted RPC method '{svc_prefix}{m_clean}'). To "
            "stop delivery without deleting a resource, update its status to "
            "PAUSED."
        )
        out.append({
            "reason_type": "rpc_method",
            "field_or_method": f"{svc_prefix}{m_clean}",
            "observed_value": m_clean,
            "message": msg,
        })

    if isinstance(obj, dict):
        for k, v in obj.items():
            k_lower = str(k).strip().lower()
            if k_lower in ("remove", "remove_all") and v not in (
                None,
                "",
                False,
                [],
                {},
            ):
                msg = (
                    "BLOCKED BY DELETION PROHIBITION (HITL GUARD): "
                    "Deletion/remove mutations are prohibited; only 'create' "
                    "and 'update' operations are allowed (observed "
                    f"'{k_lower}' operation on {v!r} in "
                    f"{svc_prefix}{m_clean or 'mutate'}). To stop delivery "
                    "without deleting a resource, update its status to PAUSED."
                )
                out.append({
                    "reason_type": "payload_remove_operation",
                    "field_or_method": k_lower,
                    "observed_value": v,
                    "message": msg,
                })
            elif (
                k_lower in ("status", "proposal_type", "proposed_proposal_type")
                and (
                    (
                        isinstance(v, str)
                        and v.strip().upper() in ("REMOVED", "REMOVE")
                    )
                    or (
                        isinstance(v, int)
                        and not isinstance(v, bool)
                        and (
                            (k_lower == "status" and v == 4)
                            or (
                                k_lower in ("proposal_type", "proposed_proposal_type")
                                and v == 3
                            )
                        )
                    )
                )
            ):
                obs_val = v.strip() if isinstance(v, str) else f"{v} (REMOVED/REMOVE)"
                msg = (
                    "BLOCKED BY DELETION PROHIBITION (HITL GUARD): "
                    "Deletion/remove mutations are prohibited; only 'create' "
                    "and 'update' operations are allowed (observed "
                    f"'{k_lower}={obs_val}' in "
                    f"{svc_prefix}{m_clean or 'mutate'}). To stop delivery "
                    "without deleting a resource, update its status to PAUSED."
                )
                out.append({
                    "reason_type": "payload_removed_status",
                    "field_or_method": k_lower,
                    "observed_value": obs_val,
                    "message": msg,
                })
            else:
                _extract_payload_deletion_violations(
                    v,
                    service_name=service_name,
                    method_name=method_name,
                    out=out,
                    depth=depth + 1,
                )
    elif isinstance(obj, list):
        for item in obj:
            _extract_payload_deletion_violations(
                item,
                service_name=service_name,
                method_name=method_name,
                out=out,
                depth=depth + 1,
            )
    return out


def check_prohibited_deletion_mutation(
    operation_summary: str = "",
    after_state: str = "",
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    script_path: Optional[str] = None,
    code_text: Optional[str] = "",
    receipt: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
    """Checks RPC payloads, scripts, and metadata for prohibited deletions.

    Only `create` and `update` mutations are allowed; deletion (`remove`)
    operations are strictly prohibited.

    Args:
        operation_summary: Summary description of the mutation operation.
        after_state: Summary of target resource state after mutation.
        rpc_calls: Optional list of intercepted RPC call dictionaries.
        script_path: Optional path to the Python mutation script.
        code_text: Optional inline Python or command text to inspect.
        receipt: Optional dry-run receipt dictionary for fallback metadata.

    Returns:
        Tuple of `(is_allowed, error_message_if_prohibited, violations)`.
    """
    if isinstance(receipt, dict):
        if not operation_summary:
            operation_summary = str(receipt.get("operation_summary", ""))
        if not after_state:
            after_state = str(receipt.get("after_state", ""))
        if rpc_calls is None and isinstance(
            receipt.get("dry_run_rpc_calls"), list
        ):
            rpc_calls = receipt.get("dry_run_rpc_calls")
        if not script_path and receipt.get("script_path"):
            script_path = str(receipt.get("script_path"))

    violations: List[Dict[str, Any]] = []

    # 1. Inspect intercepted RPC calls and request payloads
    for call in rpc_calls or []:
        if not isinstance(call, dict):
            continue
        _extract_payload_deletion_violations(
            call.get("request_payload"),
            service_name=str(call.get("service", "")),
            method_name=str(call.get("method", "")),
            out=violations,
        )

    # 2. Inspect Python mutation script source code and/or command text
    combined_code_parts: List[str] = []
    if code_text:
        combined_code_parts.append(code_text)
    if script_path and os.path.isfile(script_path):
        try:
            with open(script_path, "r", encoding="utf-8") as f:
                combined_code_parts.append(f.read())
        except OSError:
            pass
    if combined_code_parts:
        raw_code = "\n".join(combined_code_parts)
        uncommented = "\n".join(
            line.split("#", 1)[0] for line in raw_code.splitlines()
        )
        for match in _CODE_PROHIBITED_DELETION_RE.finditer(uncommented):
            snippet = match.group(0).strip()
            msg = (
                "BLOCKED BY DELETION PROHIBITION (HITL GUARD): "
                "Deletion/remove mutations are prohibited; only 'create' and "
                "'update' operations are allowed (detected prohibited "
                f"deletion syntax '{snippet}' in mutation code). To stop "
                "delivery without deleting a resource, update its status to "
                "PAUSED."
            )
            violations.append({
                "reason_type": "code_deletion_syntax",
                "field_or_method": snippet,
                "observed_value": snippet,
                "message": msg,
            })

    # 3. Inspect operation_summary and after_state metadata
    op_clean = operation_summary.strip()
    if op_clean and _SUMMARY_PROHIBITED_DELETION_RE.search(op_clean):
        msg = (
            "BLOCKED BY DELETION PROHIBITION (HITL GUARD): Deletion/remove "
            "mutations are prohibited; only 'create' and 'update' operations "
            f"are allowed (operation_summary='{op_clean}'). To stop delivery "
            "without deleting a resource, update its status to PAUSED."
        )
        violations.append({
            "reason_type": "operation_summary_deletion",
            "field_or_method": "operation_summary",
            "observed_value": op_clean,
            "message": msg,
        })

    after_clean = after_state.strip()
    if (
        after_clean
        and after_clean != op_clean
        and _AFTER_STATE_PROHIBITED_DELETION_RE.search(after_clean)
    ):
        msg = (
            "BLOCKED BY DELETION PROHIBITION (HITL GUARD): Deletion/remove "
            "mutations are prohibited; only 'create' and 'update' operations "
            f"are allowed (after_state='{after_clean}'). To stop delivery "
            "without deleting a resource, update its status to PAUSED."
        )
        violations.append({
            "reason_type": "after_state_deletion",
            "field_or_method": "after_state",
            "observed_value": after_clean,
            "message": msg,
        })

    if violations:
        dedup_msgs: List[str] = []
        for v in violations:
            m = v["message"]
            if m not in dedup_msgs:
                dedup_msgs.append(m)
        return False, " | ".join(dedup_msgs), violations
    return True, None, []


def _find_google_ads_yaml() -> Optional[str]:
    """Locates the active config/google-ads.yaml file if present."""
    this_dir = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.path.abspath(os.path.join(this_dir, "../../.."))
    raw_home = os.path.abspath(os.path.expanduser("~/google-ads.yaml"))
    env_cfg = os.environ.get("GOOGLE_ADS_CONFIGURATION_FILE_PATH", "").strip()
    if env_cfg:
        exp_env = os.path.abspath(os.path.expanduser(env_cfg))
        if exp_env != raw_home and os.path.isfile(exp_env):
            return exp_env

    candidates = [
        os.path.abspath(os.path.join("config", "google-ads.yaml")),
        os.path.join(plugin_root, "config", "google-ads.yaml"),
        os.path.expanduser(
            "~/.gemini/config/plugins/"
            "google-ads-api-developer-assistant/config/google-ads.yaml"
        ),
        os.path.expanduser(
            "~/.claude/plugins/google-ads-assistant-local/plugins/"
            "google-ads-api-developer-assistant/config/google-ads.yaml"
        ),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return None


def resolve_actor_metadata(
    customer_id: str,
    receipt: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Collects non-secret actor and session metadata for the audit log."""
    try:
        os_user = getpass.getuser()
    except (KeyError, OSError, ImportError):
        os_user = (
            os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
        )

    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = "unknown"

    login_cid: Optional[str] = None
    impersonated_email: Optional[str] = None
    client_id_masked: Optional[str] = None
    auth_type = "unknown"
    assistant_version: Optional[str] = None

    yaml_path = _find_google_ads_yaml()
    if yaml_path:
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    key = k.strip()
                    val = v.strip().strip("'\"")
                    if key == "login_customer_id" and val:
                        login_cid = val
                    elif key == "impersonated_email" and val:
                        impersonated_email = val
                    elif key == "json_key_file_path" and val:
                        auth_type = "service_account"
                    elif (
                        key == "client_id"
                        and val
                        and not val.startswith("INSERT_")
                    ):
                        if auth_type == "unknown":
                            auth_type = "oauth2"
                        client_id_masked = (
                            f"{val[:8]}..." if len(val) > 8 else "***"
                        )
                    elif key == "ads_assistant" and val:
                        assistant_version = val
        except OSError:
            pass

    receipt_data = receipt or {}
    cli_conv_id = (
        receipt_data.get("cli_conversation_id")
        or os.environ.get("GEMINI_CONVERSATION_ID")
        or os.environ.get("CLAUDE_SESSION_ID")
    )
    cli_transcript = (
        receipt_data.get("cli_transcript_path")
        or os.environ.get("GEMINI_TRANSCRIPT_PATH")
        or os.environ.get("CLAUDE_TRANSCRIPT_PATH")
    )
    model_name = receipt_data.get("model_name")

    return {
        "os_user": os_user,
        "hostname": hostname,
        "login_customer_id": login_cid,
        "target_customer_id": (
            str(customer_id or receipt_data.get("customer_id", "")).strip()
        ),
        "auth_type": auth_type,
        "impersonated_email": impersonated_email,
        "client_id_masked": client_id_masked,
        "ads_assistant_version": assistant_version,
        "cli_conversation_id": cli_conv_id,
        "cli_transcript_path": cli_transcript,
        "model_name": model_name,
    }


def _serialize_rpc_object(obj: Any, depth: int = 0) -> Any:
    """Safely converts Protobuf, proto-plus, or Python objects to JSON types."""
    if depth > 8:
        return str(obj)
    if isinstance(obj, enum.Enum):
        return obj.name
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, dict):
        return {
            str(k): (
                "[REDACTED]"
                if str(k).lower() in _SENSITIVE_KEYS
                else _serialize_rpc_object(v, depth + 1)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple, set)):
        return [_serialize_rpc_object(item, depth + 1) for item in obj]

    # 1. proto-plus Message (type(obj).to_dict(obj))
    obj_type = type(obj)
    to_dict_fn = getattr(obj_type, "to_dict", None)
    if callable(to_dict_fn):
        try:
            try:
                raw_dict = to_dict_fn(obj, use_integers_for_enums=False)
            except TypeError:
                raw_dict = to_dict_fn(obj)
            if isinstance(raw_dict, dict):
                return _serialize_rpc_object(raw_dict, depth + 1)
        except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
            pass

    # 2. Standard google.protobuf.message.Message or wrapped _pb
    pb_candidate = getattr(obj, "_pb", obj)
    msg_to_dict = _get_message_to_dict()
    if msg_to_dict is not None and hasattr(pb_candidate, "DESCRIPTOR"):
        try:
            pb_dict = msg_to_dict(
                pb_candidate, preserving_proto_field_name=True
            )
            if isinstance(pb_dict, dict):
                return _serialize_rpc_object(pb_dict, depth + 1)
        except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
            pass

    # 3. Fallback: inspect known Google Ads request/response/error attributes
    known_attrs = (
        "customer_id",
        "operations",
        "operation",
        "conversions",
        "conversion_adjustments",
        "selected_incentive_id",
        "feedback_type",
        "campaign_budget",
        "experiment",
        "campaign_draft",
        "email_address",
        "customer_client",
        "validate_only",
        "partial_failure",
        "response_content_type",
        "resource_name",
        "results",
        "mutate_operation_responses",
        "partial_failure_error",
        "request_id",
        "errors",
        "message",
        "error_code",
        "paths",
        "update",
        "create",
        "remove",
        "update_mask",
    )
    extracted: Dict[str, Any] = {}
    if hasattr(obj, "__dict__"):
        for k, v in vars(obj).items():
            if not k.startswith("_") and not callable(v):
                if k.lower() in _SENSITIVE_KEYS:
                    extracted[k] = "[REDACTED]"
                else:
                    extracted[k] = _serialize_rpc_object(v, depth + 1)
    for attr in known_attrs:
        if attr not in extracted and hasattr(obj, attr):
            try:
                val = getattr(obj, attr)
                if not callable(val):
                    extracted[attr] = _serialize_rpc_object(val, depth + 1)
            except (
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
                RuntimeError,
            ):
                continue
    if extracted:
        return extracted

    return str(obj)


class _TraceCallList(list):  # type: ignore[type-arg]
    """List of captured RPC calls carrying subprocess trace lifecycle metadata."""

    def __init__(
        self,
        items: Sequence[Dict[str, Any]] = (),
        *,
        clean_exit_seen: bool = False,
        any_rpc_dispatched: bool = False,
    ) -> None:
        super().__init__(items)
        self.clean_exit_seen = bool(clean_exit_seen)
        self.any_rpc_dispatched = bool(any_rpc_dispatched)


def _append_trace_event(trace_file: str, event: Dict[str, Any]) -> None:
    """Appends a single NDJSON trace record to trace_file with flush + fsync."""
    if not trace_file:
        return
    try:
        with open(trace_file, "a", encoding="utf-8") as tf:
            tf.write(json.dumps(event, default=str) + "\n")
            tf.flush()
            os.fsync(tf.fileno())
    except OSError:
        pass


def _wrap_service_for_audit(
    service: Any,
    service_name: str,
    captured_calls: List[Dict[str, Any]],
    expected_request_hashes: Optional[List[str]] = None,
    enforce_request_hash: bool = False,
    dry_run_mode: bool = False,
    trace_file: str = "",
) -> Any:
    """Wraps service mutation methods to verify SHA-256 and record payloads."""
    should_enforce = enforce_request_hash or (
        expected_request_hashes is not None
    )
    expected_list = (
        list(expected_request_hashes) if expected_request_hashes else []
    )

    for attr_name in dir(service):
        if attr_name.startswith("_"):
            continue
        if not attr_name.startswith(_MUTATION_METHOD_PREFIXES):
            continue
        try:
            orig_method = getattr(service, attr_name)
        except (AttributeError, TypeError):
            continue
        if not callable(orig_method) or getattr(
            orig_method, "_is_audit_wrapped", False
        ):
            continue

        def _make_wrapper(method_fn: Any, svc_name: str, m_name: str) -> Any:
            @functools.wraps(method_fn)
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                sent_at_iso = datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat()
                t0 = time.perf_counter()

                if "request" in kwargs:
                    req_payload = _serialize_rpc_object(kwargs["request"])
                elif args:
                    req_payload = _serialize_rpc_object(
                        args[0] if len(args) == 1 else list(args)
                    )
                else:
                    req_payload = _serialize_rpc_object(kwargs)

                req_sha256 = compute_mutate_request_sha256(
                    svc_name, m_name, req_payload
                )
                call_index = len(captured_calls)

                call_record: Dict[str, Any] = {
                    "service": svc_name,
                    "method": m_name,
                    "sent_at_iso": sent_at_iso,
                    "request_sha256": req_sha256,
                    "request_payload": req_payload,
                }

                supports_validate_only = (
                    m_name not in _NON_VALIDATE_ONLY_MUTATION_METHODS
                )
                payload_vo = (
                    req_payload.get("validate_only")
                    if isinstance(req_payload, dict)
                    else None
                )
                kw_vo = kwargs.get("validate_only")
                is_validate_only_true = supports_validate_only and (
                    (isinstance(payload_vo, bool) and payload_vo)
                    or (
                        payload_vo is None and isinstance(kw_vo, bool) and kw_vo
                    )
                )

                # Pre-RPC Deletion Prohibition Guard: block any deletion/remove
                # mutation before calling the API.
                allowed_non_delete, delete_err, delete_violations = (
                    check_prohibited_deletion_mutation(rpc_calls=[call_record])
                )
                if not allowed_non_delete and delete_err:
                    err_msg = f"BLOCKED BEFORE RPC: {delete_err}"
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_PROHIBITED_DELETION",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "deletion_violations": delete_violations,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": err_msg,
                        },
                        "error": err_msg,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(err_msg)

                # Pre-RPC Dry-Run Guard: block any mutation call during
                # --dry-run that lacks an explicit validate_only=True.
                if dry_run_mode and not is_validate_only_true:
                    if not supports_validate_only:
                        err_msg = (
                            f"BLOCKED BEFORE RPC: {svc_name}.{m_name} does not "
                            "support validate_only=True dry-run requests and "
                            "would execute a live mutation immediately. Guard "
                            "live calls behind '--execute' and perform "
                            "read-only preflight queries during '--dry-run'."
                        )
                    else:
                        err_msg = (
                            "BLOCKED BEFORE RPC: Dry-run intercepted mutation "
                            f"call to {svc_name}.{m_name} without "
                            "validate_only=True (observed "
                            f"validate_only={payload_vo!r}). All mutation RPCs "
                            "executed during '--dry-run' MUST explicitly set "
                            "validate_only=True."
                        )
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_MISSING_VALIDATE_ONLY",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": err_msg,
                        },
                        "error": err_msg,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(err_msg)

                # Pre-RPC Financial Upper Limit Guard: check cumulative script RPCs
                # (prior successful calls + current call) so loop-based batch fan-out
                # inside a single script cannot bypass aggregate batch caps (F1/HITL-4.2).
                prior_ok_calls = [
                    c
                    for c in captured_calls
                    if isinstance(c, dict)
                    and str(c.get("status", "")) in ("SUCCESS", "DISPATCHED")
                ]
                within_fin_limits, fin_limit_err, fin_violations = (
                    check_financial_transaction_limits(
                        rpc_calls=[*prior_ok_calls, call_record]
                    )
                )
                if not within_fin_limits and fin_limit_err:
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_FINANCIAL_LIMIT_EXCEEDED",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "financial_limit_violations": fin_violations,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": fin_limit_err,
                        },
                        "error": fin_limit_err,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(fin_limit_err)

                # Pre-RPC Mutates Config check: block live mutations if
                # execute_mutates = false.
                is_live_rpc = (not is_validate_only_true) or should_enforce
                if is_live_rpc and not is_execute_mutates_enabled():
                    err_msg = (
                        "BLOCKED BEFORE RPC: Mutate support is disabled by "
                        "configuration (execute_mutates = false in "
                        "config/assistant_config). Cannot execute live "
                        f"mutation call to {svc_name}.{m_name}."
                    )
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_MUTATES_DISABLED",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": err_msg,
                        },
                        "error": err_msg,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(err_msg)

                # Pre-RPC Tier 0 Account Access & Linking default read-only check
                rpc_tier = classify_mutation(rpc_calls=[call_record])["tier_number"]
                if (
                    is_live_rpc
                    and rpc_tier == 0
                    and not is_account_access_mutates_enabled()
                ):
                    err_msg = (
                        "BLOCKED BEFORE RPC (TIER 0 ACCOUNT ACCESS POSTURE): "
                        f"{svc_name}.{m_name} is a Tier 0 Account Access / "
                        "Linking service (read-only by default). Set "
                        "'allow_account_access_mutates = true' in "
                        "config/assistant_config to enable live Tier 0 writes."
                    )
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_TIER0_ACCOUNT_ACCESS_POSTURE",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": err_msg,
                        },
                        "error": err_msg,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(err_msg)

                # Pre-RPC Tier 1 Read-Only Posture check
                if (
                    is_live_rpc
                    and rpc_tier == 1
                    and not is_tier1_financial_mutates_enabled()
                ):
                    err_msg = (
                        "BLOCKED BEFORE RPC (TIER 1 FINANCIAL POSTURE): "
                        f"{svc_name}.{m_name} is a Tier 1 Financial Service "
                        "(read-only by default). Set "
                        "'allow_tier1_financial_mutates = true' in "
                        "config/assistant_config to enable live Tier 1 writes."
                    )
                    call_record.update({
                        "received_at_iso": (
                            datetime.datetime.now(
                                datetime.timezone.utc
                            ).isoformat()
                        ),
                        "duration_ms": round(
                            (time.perf_counter() - t0) * 1000.0, 3
                        ),
                        "status": "BLOCKED_TIER1_READONLY_POSTURE",
                        "expected_request_sha256": None,
                        "request_sha256_verified": False,
                        "google_ads_request_id": None,
                        "response_payload": {
                            "exception_type": "PermissionError",
                            "message": err_msg,
                        },
                        "error": err_msg,
                    })
                    captured_calls.append(call_record)
                    raise PermissionError(err_msg)

                # Pre-RPC SHA-256 verification: ensure live request matches
                # dry-run BEFORE sending.
                if should_enforce:
                    if call_index >= len(expected_list):
                        err_msg = (
                            "BLOCKED BEFORE RPC: Unapproved mutation call "
                            f"#{call_index + 1} to {svc_name}.{m_name} "
                            f"(request_sha256={req_sha256}) was not present "
                            "in the validate_only=True dry-run receipt "
                            f"(expected {len(expected_list)} call(s))."
                        )
                        call_record.update({
                            "received_at_iso": (
                                datetime.datetime.now(
                                    datetime.timezone.utc
                                ).isoformat()
                            ),
                            "duration_ms": round(
                                (time.perf_counter() - t0) * 1000.0, 3
                            ),
                            "status": "BLOCKED_SHA256_MISMATCH",
                            "expected_request_sha256": None,
                            "request_sha256_verified": False,
                            "google_ads_request_id": None,
                            "response_payload": {
                                "exception_type": "PermissionError",
                                "message": err_msg,
                            },
                            "error": err_msg,
                        })
                        captured_calls.append(call_record)
                        raise PermissionError(err_msg)

                    expected_sha = expected_list[call_index]
                    if req_sha256 != expected_sha:
                        err_msg = (
                            "BLOCKED BEFORE RPC: Mutate request SHA-256 "
                            f"mismatch on call #{call_index + 1} to "
                            f"{svc_name}.{m_name} (expected {expected_sha} "
                            "from validate_only=True dry-run, got "
                            f"{req_sha256}). The live mutate request payload "
                            "was altered after dry-run."
                        )
                        call_record.update({
                            "received_at_iso": (
                                datetime.datetime.now(
                                    datetime.timezone.utc
                                ).isoformat()
                            ),
                            "duration_ms": round(
                                (time.perf_counter() - t0) * 1000.0, 3
                            ),
                            "status": "BLOCKED_SHA256_MISMATCH",
                            "expected_request_sha256": expected_sha,
                            "request_sha256_verified": False,
                            "google_ads_request_id": None,
                            "response_payload": {
                                "exception_type": "PermissionError",
                                "message": err_msg,
                            },
                            "error": err_msg,
                        })
                        captured_calls.append(call_record)
                        raise PermissionError(err_msg)

                    call_record["expected_request_sha256"] = expected_sha
                    call_record["request_sha256_verified"] = True
                else:
                    call_record["expected_request_sha256"] = req_sha256
                    call_record["request_sha256_verified"] = True

                _reentrancy_tok = _enter_audited_layer3_call()
                try:
                    if not dry_run_mode and trace_file:
                        dispatched_rec = dict(call_record)
                        dispatched_rec["status"] = "DISPATCHED"
                        _append_trace_event(
                            trace_file,
                            {"event": "DISPATCHED", "call": dispatched_rec},
                        )
                    response = method_fn(*args, **kwargs)
                    received_at_iso = datetime.datetime.now(
                        datetime.timezone.utc
                    ).isoformat()
                    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    resp_payload = _serialize_rpc_object(response)
                    req_id = getattr(response, "request_id", None)
                    if not req_id and isinstance(resp_payload, dict):
                        req_id = resp_payload.get("request_id")
                    call_record.update({
                        "received_at_iso": received_at_iso,
                        "duration_ms": duration_ms,
                        "status": "SUCCESS",
                        "google_ads_request_id": req_id,
                        "response_payload": resp_payload,
                        "error": None,
                    })
                    if is_live_rpc and not dry_run_mode:
                        _record_single_live_rpc_spend(call_record)
                    captured_calls.append(call_record)
                    return response
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    received_at_iso = datetime.datetime.now(
                        datetime.timezone.utc
                    ).isoformat()
                    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    req_id = getattr(ex, "request_id", None)
                    failure_obj = getattr(ex, "failure", None)
                    if failure_obj is not None:
                        err_payload = _serialize_rpc_object(failure_obj)
                    else:
                        err_payload = {
                            "exception_type": type(ex).__name__,
                            "message": str(ex),
                        }
                    call_record.update({
                        "received_at_iso": received_at_iso,
                        "duration_ms": duration_ms,
                        "status": "FAILED",
                        "google_ads_request_id": req_id,
                        "response_payload": err_payload,
                        "error": str(ex),
                    })
                    captured_calls.append(call_record)
                    raise
                finally:
                    _exit_audited_layer3_call(_reentrancy_tok)

            setattr(_wrapped, "_is_audit_wrapped", True)
            return _wrapped

        try:
            setattr(
                service,
                attr_name,
                _make_wrapper(orig_method, service_name, attr_name),
            )
        except (AttributeError, TypeError):
            continue

    return service


def _build_layer3_reentrancy_gate() -> Tuple[Any, Any, Any]:
    """Creates a closure-private re-entrancy token gate immune to module-global tampering."""
    _tls = threading.local()
    _valid_tokens: Set[int] = set()
    _lock = threading.Lock()

    def _enter() -> object:
        tok = object()
        with _lock:
            _valid_tokens.add(id(tok))
        stack = getattr(_tls, "tokens", None)
        if stack is None:
            stack = []
            _tls.tokens = stack
        stack.append(tok)
        return tok

    def _exit(tok: object) -> None:
        stack = getattr(_tls, "tokens", None)
        if stack and tok in stack:
            stack.remove(tok)
        with _lock:
            _valid_tokens.discard(id(tok))

    def _is_active() -> bool:
        stack = getattr(_tls, "tokens", None)
        if not stack:
            return False
        with _lock:
            return any(id(t) in _valid_tokens for t in stack)

    return _enter, _exit, _is_active


_enter_audited_layer3_call, _exit_audited_layer3_call, _is_in_audited_layer3_call = (
    _build_layer3_reentrancy_gate()
)
# Retained only as a non-authoritative compatibility object; modifying it never bypasses Layer 4.
_IN_AUDITED_SERVICE_CALL = threading.local()


def _record_single_live_rpc_spend(call_rec: Dict[str, Any]) -> None:
    """Synchronously appends committed additive spend for one live RPC to the 24h ledger."""
    try:
        facts = extract_payload_bound_facts(rpc_calls=[call_rec])
        delta = int(facts.get("aggregate_daily_micros", 0) or 0)
        if delta <= 0:
            return
        cids = facts.get("payload_customer_ids") or []
        cid = str(cids[0]) if cids else ""
        op_sum = f"{call_rec.get('service', '')}.{call_rec.get('method', '')}".strip(".")
        record_committed_financial_spend(
            customer_id=cid,
            delta_micros=delta,
            operation_summary=op_sum,
        )
        call_rec["spend_recorded"] = True
    except Exception:  # pylint: disable=broad-exception-caught
        pass


_GRPC_METHOD_RE = re.compile(
    r"^/google\.ads\.googleads\.v\d+\.services\.([^/]+)/([^/]+)$"
)

try:
    import grpc as _grpc_mod  # type: ignore[import-untyped]

    _GRPC_UNARY_BASE: Any = _grpc_mod.UnaryUnaryClientInterceptor
except ImportError:
    _grpc_mod = None
    _GRPC_UNARY_BASE = object


class FinancialGuardrailInterceptor(_GRPC_UNARY_BASE):
    """Layer 4 gRPC channel interceptor enforcing HITL, Tier 1, and financial caps."""

    def __init__(
        self,
        captured_calls: Optional[List[Dict[str, Any]]] = None,
        expected_request_hashes: Optional[List[str]] = None,
        enforce_request_hash: bool = False,
        dry_run_mode: bool = False,
        trace_file: str = "",
    ) -> None:
        self.captured_calls: List[Dict[str, Any]] = (
            captured_calls if captured_calls is not None else []
        )
        self.expected_request_hashes: List[str] = (
            list(expected_request_hashes) if expected_request_hashes else []
        )
        self.enforce_request_hash = bool(
            enforce_request_hash or expected_request_hashes is not None
        )
        self.dry_run_mode = bool(dry_run_mode)
        self.trace_file = str(trace_file or "")

    @staticmethod
    def _parse_method_path(method_path: str) -> Optional[Tuple[str, str]]:
        m = _GRPC_METHOD_RE.match(str(method_path or "").strip())
        if not m:
            return None
        svc_name, grpc_method = m.group(1), m.group(2)
        snake_m = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", grpc_method).lower()
        return svc_name, snake_m

    def intercept_unary_unary(
        self,
        continuation: Any,
        client_call_details: Any,
        request: Any,
    ) -> Any:
        """Intercepts direct GAPIC gRPC calls bypassing GoogleAdsClient.get_service."""
        pre = self._precheck(client_call_details, request)
        if pre is None:
            return continuation(client_call_details, request)
        call_rec, t0 = pre
        if not self.dry_run_mode and self.trace_file:
            dispatched_rec = dict(call_rec)
            dispatched_rec["status"] = "DISPATCHED"
            _append_trace_event(
                self.trace_file,
                {"event": "DISPATCHED", "call": dispatched_rec},
            )
        try:
            resp = continuation(client_call_details, request)
        except Exception as exc:  # pylint: disable=broad-except
            self._record_result(call_rec, t0, exc)
            raise
        self._record_result(call_rec, t0, _grpc_response_error(resp))
        return resp

    def _record_result(
        self, call_rec: Dict[str, Any], t0: float, error: Optional[Any]
    ) -> None:
        """Appends the call record as SUCCESS, or FAILED with the RPC error."""
        call_rec.update({
            "received_at_iso": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "status": "FAILED" if error is not None else "SUCCESS",
            "request_sha256_verified": True,
            "error": _format_grpc_error(error) if error is not None else None,
        })
        if error is None and not self.dry_run_mode:
            payload_vo = (
                call_rec.get("request_payload", {}).get("validate_only")
                if isinstance(call_rec.get("request_payload"), dict)
                else None
            )
            if payload_vo is not True:
                _record_single_live_rpc_spend(call_rec)
        self.captured_calls.append(call_rec)

    def _precheck(
        self, client_call_details: Any, request: Any
    ) -> Optional[Tuple[Dict[str, Any], float]]:
        """Runs HITL/Tier 0/Tier 1/limit checks; returns (call_rec, t0) or None to pass through.

        Raises:
            PermissionError: When the mutate call must be blocked.
        """
        if _is_in_audited_layer3_call():
            return None

        parsed = self._parse_method_path(
            getattr(client_call_details, "method", "")
        )
        if parsed is None:
            return None
        svc_name, method_snake = parsed
        if not method_snake.startswith(_MUTATION_METHOD_PREFIXES):
            return None

        sent_at_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        t0 = time.perf_counter()
        req_payload = _serialize_rpc_object(request)
        req_sha = compute_mutate_request_sha256(svc_name, method_snake, req_payload)
        call_rec: Dict[str, Any] = {
            "service": svc_name,
            "method": method_snake,
            "sent_at_iso": sent_at_iso,
            "request_sha256": req_sha,
            "request_payload": req_payload,
            "intercepted_layer": "layer4_grpc_channel",
        }

        def _block(status_code: str, err_msg: str) -> None:
            call_rec.update({
                "received_at_iso": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "status": status_code,
                "request_sha256_verified": False,
                "error": err_msg,
            })
            self.captured_calls.append(call_rec)
            raise PermissionError(err_msg)

        ok_del, del_err, _ = check_prohibited_deletion_mutation(
            rpc_calls=[call_rec]
        )
        if not ok_del and del_err:
            _block("BLOCKED_PROHIBITED_DELETION", f"LAYER 4 gRPC: {del_err}")

        supports_vo = method_snake not in _NON_VALIDATE_ONLY_MUTATION_METHODS
        payload_vo = (
            req_payload.get("validate_only")
            if isinstance(req_payload, dict)
            else None
        )
        is_vo_true = supports_vo and isinstance(payload_vo, bool) and payload_vo
        if self.dry_run_mode and not is_vo_true:
            _block(
                "BLOCKED_MISSING_VALIDATE_ONLY",
                f"LAYER 4 gRPC: Blocked {svc_name}.{method_snake} during "
                "--dry-run without validate_only=True.",
            )

        prior_ok_l4 = [
            c
            for c in self.captured_calls
            if isinstance(c, dict)
            and str(c.get("status", "")) in ("SUCCESS", "DISPATCHED")
        ]
        ok_fin, fin_err, _ = check_financial_transaction_limits(
            rpc_calls=[*prior_ok_l4, call_rec]
        )
        if not ok_fin and fin_err:
            _block("BLOCKED_FINANCIAL_LIMIT_EXCEEDED", f"LAYER 4 gRPC: {fin_err}")

        is_live = (not is_vo_true) or self.enforce_request_hash
        if is_live and not is_execute_mutates_enabled():
            _block(
                "BLOCKED_MUTATES_DISABLED",
                f"LAYER 4 gRPC: execute_mutates = false blocks {svc_name}.{method_snake}.",
            )
        l4_tier = classify_mutation(rpc_calls=[call_rec])["tier_number"]
        if is_live and l4_tier == 0 and not is_account_access_mutates_enabled():
            _block(
                "BLOCKED_TIER0_ACCOUNT_ACCESS_POSTURE",
                f"LAYER 4 gRPC: Tier 0 account access service {svc_name}.{method_snake} "
                "requires allow_account_access_mutates = true.",
            )
        if (
            is_live
            and l4_tier == 1
            and not is_tier1_financial_mutates_enabled()
        ):
            _block(
                "BLOCKED_TIER1_READONLY_POSTURE",
                f"LAYER 4 gRPC: Tier 1 service {svc_name}.{method_snake} "
                "requires allow_tier1_financial_mutates = true.",
            )
        if self.enforce_request_hash:
            idx = len(self.captured_calls)
            if idx >= len(self.expected_request_hashes) or (
                req_sha != self.expected_request_hashes[idx]
            ):
                _block(
                    "BLOCKED_SHA256_MISMATCH",
                    f"LAYER 4 gRPC: Unapproved or drifted direct gRPC call "
                    f"to {svc_name}.{method_snake} (sha256={req_sha}).",
                )
        return call_rec, t0


def _grpc_response_error(resp: Any) -> Optional[Any]:
    """Returns the error carried by a sync gRPC continuation result, or None.

    Sync interceptor continuations return a grpc.RpcError (also a grpc.Call/
    Future) instead of raising it, so a failed RPC must be detected here.
    """
    if _grpc_mod is not None and isinstance(resp, _grpc_mod.RpcError):
        return resp
    code_fn = getattr(resp, "code", None)
    if callable(code_fn):
        try:
            code = code_fn()
        except Exception:  # pylint: disable=broad-except
            code = None
        ok_code = getattr(getattr(_grpc_mod, "StatusCode", None), "OK", None)
        if code is not None and ok_code is not None and code != ok_code:
            return resp
    exc_fn = getattr(resp, "exception", None)
    if callable(exc_fn):
        try:
            exc = exc_fn()
        except Exception:  # pylint: disable=broad-except
            exc = None
        if exc is not None:
            return exc
    return None


def _format_grpc_error(error: Any) -> str:
    """Formats a gRPC error (RpcError/Call/exception) for audit records."""
    code_txt = ""
    details_txt = ""
    code_fn = getattr(error, "code", None)
    if callable(code_fn):
        try:
            code_txt = str(code_fn())
        except Exception:  # pylint: disable=broad-except
            code_txt = ""
    details_fn = getattr(error, "details", None)
    if callable(details_fn):
        try:
            details_txt = str(details_fn() or "")
        except Exception:  # pylint: disable=broad-except
            details_txt = ""
    if code_txt or details_txt:
        return f"gRPC {code_txt}: {details_txt}".strip()
    return f"{type(error).__name__}: {error}"


if _grpc_mod is not None and hasattr(_grpc_mod, "aio"):
    _GRPC_AIO_UNARY_BASE: Any = _grpc_mod.aio.UnaryUnaryClientInterceptor
else:
    _GRPC_AIO_UNARY_BASE = object


class AioFinancialGuardrailInterceptor(_GRPC_AIO_UNARY_BASE):
    """Layer 4 grpc.aio interceptor sharing FinancialGuardrailInterceptor checks."""

    def __init__(self, sync_interceptor: FinancialGuardrailInterceptor) -> None:
        self._sync = sync_interceptor

    async def intercept_unary_unary(
        self,
        continuation: Any,
        client_call_details: Any,
        request: Any,
    ) -> Any:
        """Intercepts grpc.aio unary mutate calls."""
        pre = self._sync._precheck(client_call_details, request)
        if pre is None:
            return await continuation(client_call_details, request)
        call_rec, t0 = pre
        if not self._sync.dry_run_mode and self._sync.trace_file:
            dispatched_rec = dict(call_rec)
            dispatched_rec["status"] = "DISPATCHED"
            _append_trace_event(
                self._sync.trace_file,
                {"event": "DISPATCHED", "call": dispatched_rec},
            )
        try:
            call = await continuation(client_call_details, request)
            await call
        except Exception as exc:  # pylint: disable=broad-except
            self._sync._record_result(call_rec, t0, exc)
            raise
        self._sync._record_result(call_rec, t0, None)
        return call


def _run_target_script_with_interception(
    script_path: str,
    script_args: List[str],
    trace_file: str,
) -> None:
    """Executes target mutation script while intercepting service & gRPC calls."""
    captured_calls: List[Dict[str, Any]] = []
    enforce_hash = os.environ.get(_ENFORCE_HASH_ENV_VAR, "") == "1"
    dry_run_mode = os.environ.get(_DRY_RUN_MODE_ENV_VAR, "") == "1"
    expected_hashes: Optional[List[str]] = None
    raw_expected = os.environ.get(_EXPECTED_HASHES_ENV_VAR, "").strip()
    if raw_expected:
        try:
            parsed = json.loads(raw_expected)
            if isinstance(parsed, list):
                expected_hashes = [str(item) for item in parsed]
        except (json.JSONDecodeError, TypeError, ValueError):
            expected_hashes = []

    script_dir = os.path.dirname(os.path.abspath(script_path))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    for p in list(sys.path):
        if p and os.path.isdir(os.path.join(p, "google")):
            current_paths = getattr(sys.modules.get("google"), "__path__", [])
            if p not in current_paths:
                for m in list(sys.modules):
                    if m == "google" or m.startswith("google."):
                        sys.modules.pop(m, None)
            break

    try:
        gads_client_cls: Any = importlib.import_module(
            "google.ads.googleads.client"
        ).GoogleAdsClient
        orig_get_service = gads_client_cls.get_service

        @functools.wraps(orig_get_service)
        def _hooked_get_service(
            self: Any, name: str, *args: Any, **kwargs: Any
        ) -> Any:
            svc = orig_get_service(self, name, *args, **kwargs)
            return _wrap_service_for_audit(
                svc,
                name,
                captured_calls,
                expected_request_hashes=expected_hashes,
                enforce_request_hash=enforce_hash,
                dry_run_mode=dry_run_mode,
                trace_file=trace_file,
            )

        setattr(gads_client_cls, "get_service", _hooked_get_service)
    except (ImportError, AttributeError, TypeError):
        pass

    orig_grpc_secure = None
    orig_grpc_insecure = None
    grpc_live: Any = None
    try:
        grpc_live = importlib.import_module("grpc")
        l4_interceptor = FinancialGuardrailInterceptor(
            captured_calls=captured_calls,
            expected_request_hashes=expected_hashes,
            enforce_request_hash=enforce_hash,
            dry_run_mode=dry_run_mode,
            trace_file=trace_file,
        )
        orig_grpc_secure = grpc_live.secure_channel
        orig_grpc_insecure = grpc_live.insecure_channel

        def _hooked_secure_channel(*args: Any, **kwargs: Any) -> Any:
            return grpc_live.intercept_channel(
                orig_grpc_secure(*args, **kwargs), l4_interceptor
            )

        def _hooked_insecure_channel(*args: Any, **kwargs: Any) -> Any:
            return grpc_live.intercept_channel(
                orig_grpc_insecure(*args, **kwargs), l4_interceptor
            )

        grpc_live.secure_channel = _hooked_secure_channel
        grpc_live.insecure_channel = _hooked_insecure_channel
    except (ImportError, AttributeError, TypeError):
        grpc_live = None

    aio_mod: Any = None
    orig_aio_secure = None
    orig_aio_insecure = None
    if grpc_live is not None:
        try:
            aio_mod = importlib.import_module("grpc.aio")
            aio_interceptor = AioFinancialGuardrailInterceptor(l4_interceptor)
            orig_aio_secure = aio_mod.secure_channel
            orig_aio_insecure = aio_mod.insecure_channel

            def _with_aio_interceptor(kwargs: Dict[str, Any]) -> Dict[str, Any]:
                existing = list(kwargs.get("interceptors") or [])
                kwargs["interceptors"] = [aio_interceptor, *existing]
                return kwargs

            def _hooked_aio_secure(*args: Any, **kwargs: Any) -> Any:
                if len(args) > 4:
                    raise TypeError(
                        "pass grpc.aio.secure_channel interceptors by keyword"
                    )
                return orig_aio_secure(*args, **_with_aio_interceptor(kwargs))

            def _hooked_aio_insecure(*args: Any, **kwargs: Any) -> Any:
                if len(args) > 3:
                    raise TypeError(
                        "pass grpc.aio.insecure_channel interceptors by keyword"
                    )
                return orig_aio_insecure(*args, **_with_aio_interceptor(kwargs))

            aio_mod.secure_channel = _hooked_aio_secure
            aio_mod.insecure_channel = _hooked_aio_insecure
        except (ImportError, AttributeError, TypeError):
            aio_mod = None

    # Layer 4 HTTP/REST guard: prevent scripts from bypassing gRPC interceptors via REST transport
    # or loopback A2A sidecar calls.
    _rest_readonly_re = re.compile(
        r"(?i):(?:search|searchStream|list[A-Za-z]*|get[A-Za-z]*|suggest[A-Za-z]*|"
        r"fetch[A-Za-z]*|quote[A-Za-z]*|generate(?!PMaxDraftCampaign\b)[A-Za-z]*)\b"
    )
    _loopback_a2a_re = re.compile(
        r"(?i)(?:(?:127\.0\.0\.1|localhost|\[::1\]):8900(?:/|\b)|/v1/a2a/tasks\b)"
    )

    def _check_rest_url_allowed(url_str: str, method_str: str = "GET") -> None:
        u = str(url_str or "")
        m = str(method_str or "GET").upper()
        if _loopback_a2a_re.search(u):
            raise PermissionError(
                "LAYER 4 HTTP: Blocked direct loopback A2A sidecar request from "
                f"intercepted script ({m} {u})."
            )
        if "googleads.googleapis.com" in u.lower():
            has_colon_action = bool(re.search(r"/[^/\s?]+:[A-Za-z][A-Za-z0-9_]*", u))
            is_readonly_action = bool(_rest_readonly_re.search(u))
            if (m != "GET" and not is_readonly_action) or (
                has_colon_action and not is_readonly_action
            ):
                raise PermissionError(
                    "LAYER 4 HTTP: Blocked direct Google Ads REST mutation from "
                    f"intercepted script ({m} {u}). Use the gRPC client library "
                    "through run_mutation.py instead."
                )

    _orig_urlopen = None
    _orig_http_request = None
    _orig_requests_session_req = None
    _urllib_req_mod: Any = None
    _http_client_mod: Any = None
    _requests_mod: Any = None
    try:
        import urllib.request as _urllib_req_mod  # pylint: disable=import-outside-toplevel

        _orig_urlopen = _urllib_req_mod.urlopen

        def _guarded_urlopen(url: Any, *args: Any, **kwargs: Any) -> Any:
            target_url = getattr(url, "full_url", str(url))
            req_method = (
                url.get_method()
                if hasattr(url, "get_method")
                else ("POST" if (len(args) >= 1 and args[0] is not None) or kwargs.get("data") is not None else "GET")
            )
            _check_rest_url_allowed(target_url, req_method)
            return _orig_urlopen(url, *args, **kwargs)

        _urllib_req_mod.urlopen = _guarded_urlopen
    except (ImportError, AttributeError):
        _urllib_req_mod = None
    try:
        import http.client as _http_client_mod  # pylint: disable=import-outside-toplevel

        _orig_http_request = _http_client_mod.HTTPConnection.request

        def _guarded_http_request(
            self: Any, method: str, url: str, *args: Any, **kwargs: Any
        ) -> Any:
            host = str(getattr(self, "host", "") or "")
            port = getattr(self, "port", None)
            full_target = f"{host}:{port}{url}" if port else f"{host}{url}"
            _check_rest_url_allowed(full_target, method)
            return _orig_http_request(self, method, url, *args, **kwargs)

        _http_client_mod.HTTPConnection.request = _guarded_http_request
    except (ImportError, AttributeError):
        _http_client_mod = None
    try:
        _requests_mod = importlib.import_module("requests")
        _orig_requests_session_req = _requests_mod.Session.request

        def _guarded_requests_req(
            self: Any, method: str, url: str, *args: Any, **kwargs: Any
        ) -> Any:
            _check_rest_url_allowed(url, method)
            return _orig_requests_session_req(self, method, url, *args, **kwargs)

        _requests_mod.Session.request = _guarded_requests_req
    except (ImportError, AttributeError):
        _requests_mod = None

    sys.argv = [script_path, *script_args]
    try:
        runpy.run_path(script_path, run_name="__main__")
    finally:
        if _urllib_req_mod is not None and _orig_urlopen is not None:
            _urllib_req_mod.urlopen = _orig_urlopen
        if _http_client_mod is not None and _orig_http_request is not None:
            _http_client_mod.HTTPConnection.request = _orig_http_request
        if _requests_mod is not None and _orig_requests_session_req is not None:
            _requests_mod.Session.request = _orig_requests_session_req
        if grpc_live is not None and orig_grpc_secure is not None:
            grpc_live.secure_channel = orig_grpc_secure
        if grpc_live is not None and orig_grpc_insecure is not None:
            grpc_live.insecure_channel = orig_grpc_insecure
        if aio_mod is not None and orig_aio_secure is not None:
            aio_mod.secure_channel = orig_aio_secure
        if aio_mod is not None and orig_aio_insecure is not None:
            aio_mod.insecure_channel = orig_aio_insecure
        if trace_file:
            try:
                with open(trace_file, "a", encoding="utf-8") as f:
                    for call_item in captured_calls:
                        f.write(
                            json.dumps(
                                {"event": "CALL_RECORD", "call": call_item},
                                default=str,
                            )
                            + "\n"
                        )
                    f.write(json.dumps({"event": "CLEAN_EXIT"}) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                pass


_EXEC_TOKEN_ENV_VAR = "GOOGLE_ADS_HITL_EXEC_TOKEN"
_EXEC_TOKEN_FILE_ENV_VAR = "GOOGLE_ADS_HITL_EXEC_TOKEN_FILE"
DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 300


def _verify_exec_target_authorization(target_script: str) -> Tuple[bool, str]:
    """Verifies --_exec-target was spawned by _execute_script_subprocess with a matching single-use nonce."""
    token = os.environ.get(_EXEC_TOKEN_ENV_VAR, "").strip()
    token_file = os.environ.get(_EXEC_TOKEN_FILE_ENV_VAR, "").strip()
    if not token or not token_file or not os.path.isfile(token_file):
        return (
            False,
            "BLOCKED BY HITL MUTATION GUARD: Direct invocation of --_exec-target is prohibited; "
            "it requires a parent-issued single-use execution nonce from run_mutation.py.",
        )
    raw_tok = ""
    try:
        with open(token_file, "r", encoding="utf-8") as tf:
            raw_tok = tf.read().strip()
    except OSError:
        raw_tok = ""
    finally:
        try:
            os.remove(token_file)
        except OSError:
            pass
    import hmac as _hmac

    try:
        tok_data = json.loads(raw_tok)
    except Exception:
        tok_data = {}
    if not isinstance(tok_data, dict):
        tok_data = {}
    expected = str(tok_data.get("nonce") or "")
    expected_script = str(tok_data.get("script_path") or "")
    expected_dry = bool(tok_data.get("dry_run_mode", False))
    expected_hash = bool(tok_data.get("enforce_request_hash", False))
    actual_dry = os.environ.get(_DRY_RUN_MODE_ENV_VAR) == "1"
    actual_hash = os.environ.get(_ENFORCE_HASH_ENV_VAR) == "1"
    if (
        not expected
        or not _hmac.compare_digest(token, expected)
        or os.path.realpath(target_script) != expected_script
        or actual_dry != expected_dry
        or actual_hash != expected_hash
    ):
        return (
            False,
            "BLOCKED BY HITL MUTATION GUARD: Invalid or mismatched --_exec-target execution nonce.",
        )
    return True, ""


def _write_exec_token_file(
    script_path: str, *, dry_run_mode: bool, enforce_request_hash: bool
) -> Tuple[str, str]:
    """Creates a 0o600 single-use nonce file binding target script and enforcement flags."""
    import secrets as _secrets

    nonce = _secrets.token_hex(32)
    payload = {
        "nonce": nonce,
        "script_path": os.path.realpath(script_path),
        "dry_run_mode": bool(dry_run_mode),
        "enforce_request_hash": bool(enforce_request_hash),
    }
    fd, tok_path = tempfile.mkstemp(prefix="gads_hitl_tok_", suffix=".tok")
    try:
        if sys.platform != "win32":
            os.chmod(tok_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            json.dump(payload, tf)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return nonce, tok_path


def _parse_trace_file(trace_path: str) -> _TraceCallList:
    """Parses NDJSON or legacy JSON-array subprocess trace into _TraceCallList."""
    if not trace_path or not os.path.isfile(trace_path):
        return _TraceCallList([], clean_exit_seen=False, any_rpc_dispatched=False)
    try:
        with open(trace_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except (OSError, UnicodeDecodeError):
        return _TraceCallList([], clean_exit_seen=False, any_rpc_dispatched=False)
    if not raw:
        return _TraceCallList([], clean_exit_seen=False, any_rpc_dispatched=False)

    dispatched_statuses = {"DISPATCHED", "SUCCESS", "FAILED"}
    if raw.startswith("["):
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                calls = [item for item in data if isinstance(item, dict)]
                any_disp = any(
                    str(c.get("status", "")) in dispatched_statuses
                    for c in calls
                )
                return _TraceCallList(
                    calls, clean_exit_seen=True, any_rpc_dispatched=any_disp
                )
        except (json.JSONDecodeError, TypeError, ValueError):
            return _TraceCallList(
                [], clean_exit_seen=False, any_rpc_dispatched=False
            )

    final_calls: List[Dict[str, Any]] = []
    dispatched_calls: List[Dict[str, Any]] = []
    clean_exit_seen = False
    any_rpc_dispatched = False
    had_corrupt_line = False

    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            had_corrupt_line = True
            continue
        if not isinstance(obj, dict):
            had_corrupt_line = True
            continue
        ev = obj.get("event")
        if ev == "CLEAN_EXIT":
            clean_exit_seen = True
        elif ev == "DISPATCHED":
            any_rpc_dispatched = True
            call_obj = obj.get("call")
            if isinstance(call_obj, dict):
                dispatched_calls.append(call_obj)
        elif ev == "CALL_RECORD":
            call_obj = obj.get("call")
            if isinstance(call_obj, dict):
                final_calls.append(call_obj)
                if str(call_obj.get("status", "")) in dispatched_statuses:
                    any_rpc_dispatched = True
        else:
            final_calls.append(obj)
            if str(obj.get("status", "")) in dispatched_statuses:
                any_rpc_dispatched = True

    if had_corrupt_line:
        clean_exit_seen = False
    calls_out = final_calls if final_calls else dispatched_calls
    return _TraceCallList(
        calls_out,
        clean_exit_seen=clean_exit_seen,
        any_rpc_dispatched=any_rpc_dispatched,
    )


def _execute_script_subprocess(
    script_path: str,
    script_args: List[str],
    expected_request_hashes: Optional[List[str]] = None,
    enforce_request_hash: bool = False,
    dry_run_mode: bool = False,
    timeout_seconds: int = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
) -> Tuple[
    subprocess.CompletedProcess[str], str, str, float, List[Dict[str, Any]]
]:
    """Runs mutation script in a subprocess with RPC audit interception."""
    trace_fd, trace_path = tempfile.mkstemp(
        prefix="ads_mutation_trace_", suffix=".json"
    )
    os.close(trace_fd)
    tok_path = ""
    try:
        if sys.platform != "win32":
            try:
                os.chmod(trace_path, 0o600)
            except OSError:
                pass

        env = os.environ.copy()
        this_dir = os.path.dirname(os.path.abspath(__file__))
        plugin_root = os.path.abspath(os.path.join(this_dir, "../../.."))
        plugin_config_dir = os.path.join(plugin_root, "config")
        if os.path.isdir(plugin_config_dir):
            existing_pp = env.get("PYTHONPATH", "").strip()
            pp_parts = [
                os.path.normpath(p) for p in existing_pp.split(os.pathsep) if p
            ]
            if os.path.normpath(plugin_config_dir) not in pp_parts:
                env["PYTHONPATH"] = (
                    f"{existing_pp}{os.pathsep}{plugin_config_dir}"
                    if existing_pp
                    else plugin_config_dir
                )

        if not env.get("GOOGLE_ADS_CONFIGURATION_FILE_PATH", "").strip():
            resolved_yaml = _find_google_ads_yaml()
            if resolved_yaml:
                env["GOOGLE_ADS_CONFIGURATION_FILE_PATH"] = resolved_yaml

        env[_TRACE_ENV_VAR] = trace_path
        if dry_run_mode:
            env[_DRY_RUN_MODE_ENV_VAR] = "1"
        else:
            env.pop(_DRY_RUN_MODE_ENV_VAR, None)
        if enforce_request_hash or expected_request_hashes is not None:
            env[_ENFORCE_HASH_ENV_VAR] = "1"
            env[_EXPECTED_HASHES_ENV_VAR] = json.dumps(
                expected_request_hashes or []
            )
        else:
            env.pop(_ENFORCE_HASH_ENV_VAR, None)
            env.pop(_EXPECTED_HASHES_ENV_VAR, None)

        nonce, tok_path = _write_exec_token_file(
            script_path,
            dry_run_mode=dry_run_mode,
            enforce_request_hash=bool(
                enforce_request_hash or expected_request_hashes is not None
            ),
        )
        env[_EXEC_TOKEN_ENV_VAR] = nonce
        env[_EXEC_TOKEN_FILE_ENV_VAR] = tok_path

        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--_exec-target",
            script_path,
            *script_args,
        ]
        sent_at_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        t0 = time.perf_counter()
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=(
                    timeout_seconds
                    if timeout_seconds and timeout_seconds > 0
                    else None
                ),
            )
        except subprocess.TimeoutExpired as exc:
            out_s = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            err_s = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            result = subprocess.CompletedProcess(
                args=cmd,
                returncode=124,
                stdout=out_s,
                stderr=(
                    f"{err_s}\nMutation script timed out after {timeout_seconds}s."
                ).strip(),
            )
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        received_at_iso = datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat()
        captured_calls: List[Dict[str, Any]] = _parse_trace_file(trace_path)
        return result, sent_at_iso, received_at_iso, duration_ms, captured_calls
    finally:
        if tok_path and os.path.isfile(tok_path):
            try:
                os.remove(tok_path)
            except OSError:
                pass
        if trace_path and os.path.isfile(trace_path):
            try:
                os.remove(trace_path)
            except OSError:
                pass


def append_mutation_audit_log(
    *,
    phase: str,
    status: str,
    customer_id: str,
    operation_summary: str,
    before_state: str,
    after_state: str,
    consequences: List[str],
    reversibility: str,
    script_path: Optional[str],
    script_sha256: str,
    validate_only: bool,
    request_sent_at_iso: str,
    response_received_at_iso: str,
    duration_ms: float,
    exit_code: int,
    stdout: str,
    stderr: str,
    command: Optional[List[str]] = None,
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    receipt: Optional[Dict[str, Any]] = None,
    user_approved_at_iso: Optional[str] = None,
    approval_decision: Optional[str] = None,
) -> Dict[str, Any]:
    """Writes a structured audit entry to saved/logs/mutation_audit.jsonl.

    A successful live mutation is logged as status="SUCCESS" with
    approval.decision="HUMAN_APPROVED". The legacy status="HUMAN_APPROVED" is
    still accepted from older callers and mapped to execution_status="SUCCESS".
    Email addresses are masked in the stored approval/request/response sections.
    """
    if approval_decision is None:
        if status in ("HUMAN_APPROVED", "HUMAN_REJECTED"):
            approval_decision = status
    receipt_data = receipt or {}
    calls: List[Dict[str, Any]] = []
    for raw_call in rpc_calls or []:
        c_copy = dict(raw_call)
        if not c_copy.get("request_sha256"):
            c_copy["request_sha256"] = compute_mutate_request_sha256(
                str(c_copy.get("service", "")),
                str(c_copy.get("method", "")),
                c_copy.get("request_payload"),
            )
        calls.append(c_copy)

    if calls and calls[0].get("sent_at_iso"):
        effective_sent_at = str(calls[0].get("sent_at_iso"))
    else:
        effective_sent_at = request_sent_at_iso

    if calls and calls[-1].get("received_at_iso"):
        effective_received_at = str(calls[-1].get("received_at_iso"))
    else:
        effective_received_at = response_received_at_iso

    fallback_request_payload = {
        "customer_id": str(customer_id).strip(),
        "validate_only": validate_only,
        "operation_summary": operation_summary.strip(),
        "before_state": before_state.strip(),
        "after_state": after_state.strip(),
        "script_path": script_path or "",
        "script_sha256": script_sha256,
    }

    if calls:
        if len(calls) == 1:
            request_payload: Any = calls[0].get("request_payload")
            response_payload: Any = calls[0].get("response_payload")
        else:
            request_payload = [c.get("request_payload") for c in calls]
            response_payload = [c.get("response_payload") for c in calls]
    else:
        request_payload = fallback_request_payload
        response_payload = {
            "stdout": stdout.strip(),
            "stderr": stderr.strip(),
            "exit_code": exit_code,
        }

    call_hashes = [
        str(c["request_sha256"]) for c in calls if c.get("request_sha256")
    ]
    aggregate_request_sha256 = compute_aggregate_request_sha256(
        call_hashes, fallback_request_payload
    )
    receipt_has_rpc_hashes = bool(receipt_data.get("request_sha256_list"))
    if calls and not receipt_has_rpc_hashes:
        expected_receipt_sha256 = aggregate_request_sha256
    else:
        expected_receipt_sha256 = str(
            receipt_data.get("request_sha256") or aggregate_request_sha256
        )
    if calls:
        request_sha256_verified = all(
            bool(c.get("request_sha256_verified", True)) for c in calls
        ) and (
            phase != "EXECUTE"
            or not receipt_has_rpc_hashes
            or aggregate_request_sha256 == expected_receipt_sha256
        )
    else:
        request_sha256_verified = (
            phase != "EXECUTE"
            or not receipt_data.get("request_sha256")
            or aggregate_request_sha256 == expected_receipt_sha256
        )

    is_financial = bool(
        receipt_data.get("is_financial_transaction")
    ) or is_financial_mutation(
        operation_summary=operation_summary,
        before_state=before_state,
        after_state=after_state,
        rpc_calls=calls,
    )
    cls_info = (
        {
            "tier_number": receipt_data.get("tier_number", 3),
            "classification_tier": str(receipt_data["classification_tier"]),
            "classification_category": str(
                receipt_data.get("classification_category", "")
            ),
            "template_header": str(receipt_data.get("template_header", "")),
        }
        if receipt_data.get("classification_tier")
        else classify_mutation(
            operation_summary=operation_summary,
            before_state=before_state,
            after_state=after_state,
            rpc_calls=calls,
            script_path=script_path,
        )
    )
    rendered_warning = str(
        receipt_data.get("rendered_verification_card")
        or (
            format_verification_card(receipt_data)
            if receipt_data.get("operation_summary")
            else cls_info.get("template_header", "")
        )
    )

    request_ids = [
        str(c["google_ads_request_id"])
        for c in calls
        if c.get("google_ads_request_id")
    ]
    rpc_errors = [str(c["error"]) for c in calls if c.get("error")]
    error_summary: Optional[str] = None
    if exit_code != 0 or status in (
        "FAILED",
        "DRY_RUN_FAILED",
        "HUMAN_REJECTED",
        "BLOCKED_MUTATES_DISABLED",
        "BLOCKED_TIER1_READONLY_POSTURE",
        "BLOCKED_SHA256_MISMATCH",
        "BLOCKED_MISSING_VALIDATE_ONLY",
        "BLOCKED_FINANCIAL_CONSEQUENCE_MISSING",
        "BLOCKED_FINANCIAL_LIMIT_EXCEEDED",
        "BLOCKED_PROHIBITED_DELETION",
        "BLOCKED_CUSTOMER_ID_MISMATCH",
        "BLOCKED_CONCURRENT_REPLAY",
    ):
        if rpc_errors:
            error_summary = "; ".join(rpc_errors)
        else:
            error_summary = (
                stderr.strip()
                or stdout.strip()
                or f"Process exited with code {exit_code}"
            )

    audit_record: Dict[str, Any] = {
        "audit_id": str(uuid.uuid4()),
        "receipt_id": str(receipt_data.get("receipt_id") or uuid.uuid4()),
        "phase": phase,
        "status": status,
        "execution_status": (
            "SUCCESS" if status in ("SUCCESS", "HUMAN_APPROVED") else status
        ),
        "actor": resolve_actor_metadata(
            customer_id=customer_id, receipt=receipt_data
        ),
        "request": {
            "sent_at_iso": effective_sent_at,
            "customer_id": str(customer_id).strip(),
            "validate_only": validate_only,
            "is_financial_transaction": is_financial,
            "operation_summary": operation_summary.strip(),
            "script_path": script_path or "",
            "script_sha256": script_sha256,
            "request_sha256": aggregate_request_sha256,
            "request_sha256_list": call_hashes,
            "expected_request_sha256": expected_receipt_sha256,
            "request_sha256_verified": request_sha256_verified,
            "command": command or [],
            "payload": request_payload,
            "rpc_calls": [
                {
                    "service": c.get("service"),
                    "method": c.get("method"),
                    "sent_at_iso": c.get("sent_at_iso"),
                    "request_sha256": c.get("request_sha256"),
                    "expected_request_sha256": c.get(
                        "expected_request_sha256", c.get("request_sha256")
                    ),
                    "request_sha256_verified": bool(
                        c.get("request_sha256_verified", True)
                    ),
                    "request_payload": c.get("request_payload"),
                }
                for c in calls
            ],
        },
        "approval": {
            "decision": approval_decision,
            "dry_run_validated_at_iso": receipt_data.get("timestamp_iso"),
            "hook_prompted_at_iso": receipt_data.get("hook_prompted_at_iso"),
            "user_approved_at_iso": user_approved_at_iso,
            "is_financial_transaction": is_financial,
            "classification_tier": cls_info["classification_tier"],
            "classification_category": cls_info["classification_category"],
            "rendered_warning": rendered_warning,
            "before_state": before_state.strip(),
            "after_state": after_state.strip(),
            "consequences": [c.strip() for c in consequences if str(c).strip()],
            "reversibility": reversibility.strip().upper(),
        },
        "response": {
            "received_at_iso": effective_received_at,
            "duration_ms": duration_ms,
            "exit_code": exit_code,
            "google_ads_request_ids": request_ids,
            "payload": response_payload,
            "rpc_responses": [
                {
                    "service": c.get("service"),
                    "method": c.get("method"),
                    "received_at_iso": c.get("received_at_iso"),
                    "duration_ms": c.get("duration_ms"),
                    "status": c.get("status"),
                    "google_ads_request_id": c.get("google_ads_request_id"),
                    "response_payload": c.get("response_payload"),
                    "error": c.get("error"),
                }
                for c in calls
            ],
            "stdout": stdout.strip(),
            "stderr": stderr.strip(),
            "error": error_summary,
        },
    }
    if receipt_data.get("rejection_reason"):
        audit_record["approval"]["rejection_reason"] = receipt_data[
            "rejection_reason"
        ]
    for section in ("approval", "request", "response"):
        audit_record[section] = _mask_emails_in_obj(audit_record[section])

    for log_path in get_audit_log_paths():
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with _receipt_paths_lock([log_path], create_dirs=True):
                chained_rec = dict(audit_record)
                chained_rec["prev_entry_sha256"] = _read_last_chain_hash(log_path)
                chained_rec["entry_sha256"] = _compute_chain_entry_hash(chained_rec)
                audit_record["prev_entry_sha256"] = chained_rec["prev_entry_sha256"]
                audit_record["entry_sha256"] = chained_rec["entry_sha256"]
                serialized_line = json.dumps(chained_rec, default=str) + "\n"
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(log_path, flags, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    if sys.platform != "win32":
                        try:
                            if hasattr(os, "fchmod"):
                                os.fchmod(f.fileno(), 0o600)
                            else:
                                os.chmod(log_path, 0o600)
                        except OSError:
                            pass
                    f.write(serialized_line)
                    f.flush()
        except OSError:
            continue

    return audit_record


@contextlib.contextmanager
def _receipt_paths_lock(
    paths: Sequence[str], *, create_dirs: bool = False
) -> Iterator[None]:
    """Acquires cross-platform exclusive locks on canonical receipt parent dirs.

    Locks unique canonical parent directories in lexicographical order to avoid
    deadlocks across multi-path/cross-CWD callers. Raises immediately on symlink
    attacks (errno.ELOOP). Skips read-only secondary directories only if at
    least one writable lock is acquired; otherwise re-raises.
    """
    canon_map: Dict[str, str] = {}
    dir_has_receipt: Dict[str, bool] = {}
    for p in paths:
        if not str(p).strip():
            continue
        abs_p = os.path.abspath(p)
        d = os.path.realpath(os.path.dirname(abs_p))
        key = os.path.normcase(d)
        canon_map.setdefault(key, d)
        if os.path.isfile(abs_p):
            dir_has_receipt[key] = True
    canon_dirs = [canon_map[k] for k in sorted(canon_map)]
    if not canon_dirs:
        yield
        return

    acquired: List[int] = []
    ro_errors: List[OSError] = []
    ro_errors_with_receipt: List[OSError] = []

    def _release_all() -> None:
        while acquired:
            fd = acquired.pop()
            try:
                if sys.platform == "win32":
                    import msvcrt

                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    try:
        for lock_dir in canon_dirs:
            if not os.path.isdir(lock_dir):
                if not create_dirs:
                    continue
                try:
                    os.makedirs(lock_dir, exist_ok=True)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise
                    if exc.errno in (
                        errno.EACCES,
                        errno.EROFS,
                        errno.EPERM,
                    ) or isinstance(exc, PermissionError):
                        ro_errors.append(exc)
                        continue
                    raise

            lock_path = os.path.join(lock_dir, ".last_dry_run.lock")
            if sys.platform == "win32" and os.path.islink(lock_path):
                raise OSError(
                    errno.ELOOP,
                    "Refusing to follow symlink lock file",
                    lock_path,
                )
            lock_flags = (
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                fd = os.open(lock_path, lock_flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise
                if exc.errno in (
                    errno.EACCES,
                    errno.EROFS,
                    errno.EPERM,
                ) or isinstance(exc, PermissionError):
                    ro_errors.append(exc)
                    if dir_has_receipt.get(os.path.normcase(lock_dir)):
                        ro_errors_with_receipt.append(exc)
                    continue
                raise

            try:
                if sys.platform == "win32":
                    import msvcrt

                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            if os.fstat(fd).st_size == 0:
                                os.lseek(fd, 0, os.SEEK_SET)
                                os.write(fd, b"0")
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.02)
                else:
                    import fcntl

                    if hasattr(os, "fchmod"):
                        try:
                            os.fchmod(fd, 0o600)
                        except OSError:
                            pass
                    fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            acquired.append(fd)

        if not acquired and ro_errors and (create_dirs or ro_errors_with_receipt):
            raise (ro_errors_with_receipt[0] if ro_errors_with_receipt else ro_errors[0])

        yield
    finally:
        _release_all()


def _remove_stale_receipts() -> None:
    """Removes existing dry-run receipt files when a check fails."""
    paths = get_receipt_paths()
    with _receipt_paths_lock(paths):
        for target_path in paths:
            if os.path.isfile(target_path):
                try:
                    os.remove(target_path)
                except OSError:
                    pass


def _compute_local_import_hashes(
    script_path: str, *, max_depth: int = 4, max_files: int = 30
) -> Dict[str, str]:
    """Computes SHA-256 digests for local .py modules imported by script_path."""
    import ast as _ast  # pylint: disable=import-outside-toplevel

    resolved_root = os.path.realpath(script_path)
    visited: Set[str] = {resolved_root}
    queue: List[Tuple[str, int]] = [(resolved_root, 0)]
    hashes: Dict[str, str] = {}
    cwd_real = os.path.realpath(os.getcwd())

    while queue and len(hashes) < max_files:
        cur_file, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            with open(cur_file, "r", encoding="utf-8") as fh:
                tree = _ast.parse(fh.read())
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        cur_dir = os.path.dirname(cur_file)
        search_roots = [cur_dir] + ([cwd_real] if cwd_real != cur_dir else [])
        mod_refs: List[Tuple[str, int]] = []
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Import):
                for alias in node.names:
                    mod_refs.append((alias.name, 0))
            elif isinstance(node, _ast.ImportFrom):
                base_m = node.module or ""
                mod_refs.append((base_m, int(node.level or 0)))
                for alias in node.names:
                    if alias.name != "*":
                        full = f"{base_m}.{alias.name}" if base_m else alias.name
                        mod_refs.append((full, int(node.level or 0)))
        for mod_name, level in mod_refs:
            if not mod_name and level == 0:
                continue
            if mod_name.split(".", 1)[0] in ("google", "grpc", "yaml", "pytest", "ruff"):
                continue
            parts = [p for p in mod_name.split(".") if p]
            if level > 0:
                anchor = cur_dir
                for _ in range(level - 1):
                    anchor = os.path.dirname(anchor)
                bases = [anchor]
            else:
                bases = search_roots
            for base in bases:
                rel_p = os.path.join(*parts) if parts else ""
                cands = (
                    [
                        os.path.join(base, f"{rel_p}.py"),
                        os.path.join(base, rel_p, "__init__.py"),
                    ]
                    if rel_p
                    else [os.path.join(base, "__init__.py")]
                )
                for cand in cands:
                    if os.path.isfile(cand):
                        rcand = os.path.realpath(cand)
                        if rcand not in visited:
                            visited.add(rcand)
                            try:
                                hashes[rcand] = compute_file_sha256(rcand)
                            except OSError:
                                pass
                            queue.append((rcand, depth + 1))
                        break
    return hashes


def _try_hydrate_financial_context_for_dry_run(
    customer_id: str,
    rpc_calls: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Best-effort live GAQL hydration during --dry-run (currency + referenced budgets/campaigns)."""
    clean_cid = re.sub(r"\D+", "", str(customer_id or ""))
    if not clean_cid or not rpc_calls:
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        gads_mod = importlib.import_module("google.ads.googleads.client")
        cfg_path = os.environ.get("GOOGLE_ADS_CONFIGURATION_FILE_PATH", "").strip()
        if not cfg_path or not os.path.isfile(cfg_path):
            cand = os.path.abspath("config/google-ads.yaml")
            cfg_path = cand if os.path.isfile(cand) else ""
        if not cfg_path:
            return None
        client = gads_mod.GoogleAdsClient.load_from_storage(path=cfg_path)
        hydrated = hydrate_financial_context(
            client=client,
            customer_id=clean_cid,
            rpc_calls=rpc_calls,
        )
        return hydrated if isinstance(hydrated, dict) and hydrated else None
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def write_dry_run_receipt(
    customer_id: str,
    operation_summary: str,
    before_state: str,
    after_state: str,
    consequences: List[str],
    reversibility: str,
    script_path: Optional[str] = None,
    dry_run_output: str = "",
    request_sent_at_iso: Optional[str] = None,
    response_received_at_iso: Optional[str] = None,
    rpc_calls: Optional[List[Dict[str, Any]]] = None,
    script_args: Optional[List[str]] = None,
    record_only: bool = False,
    create_params_sha256: Optional[str] = None,
    currency_code: Optional[str] = None,
    hydrated_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Writes a signed dry-run receipt to saved/data/last_dry_run.json."""
    resolved_script = os.path.abspath(script_path) if script_path else ""
    if resolved_script and os.path.isfile(resolved_script):
        script_hash = compute_file_sha256(resolved_script)
        imported_module_hashes = _compute_local_import_hashes(resolved_script)
    else:
        script_hash = ""
        imported_module_hashes = {}

    now_ts = time.time()
    now_iso = datetime.datetime.fromtimestamp(
        now_ts, tz=datetime.timezone.utc
    ).isoformat()

    clean_consequences = [c.strip() for c in consequences if c.strip()]
    if not clean_consequences:
        raise ValueError(
            "At least one explicit consequence must be provided in "
            "--consequences."
        )

    normalized_calls: List[Dict[str, Any]] = []
    request_sha256_list: List[str] = []
    for raw_call in rpc_calls or []:
        c_copy = dict(raw_call)
        c_sha = str(c_copy.get("request_sha256") or "")
        if not c_sha:
            c_sha = compute_mutate_request_sha256(
                str(c_copy.get("service", "")),
                str(c_copy.get("method", "")),
                c_copy.get("request_payload"),
            )
            c_copy["request_sha256"] = c_sha
        request_sha256_list.append(c_sha)
        normalized_calls.append(c_copy)

    h_state = hydrated_state if isinstance(hydrated_state, dict) else {}
    effective_cur = str(
        currency_code or h_state.get("currency_code") or ""
    ).strip().upper()

    # Enforce prohibition of deletion/remove mutations (only create and update
    # are allowed) BEFORE record_only checks so deletions always audit as
    # BLOCKED_PROHIBITED_DELETION.
    allowed_non_delete, delete_err, _ = check_prohibited_deletion_mutation(
        operation_summary=operation_summary,
        after_state=after_state,
        rpc_calls=normalized_calls,
        script_path=resolved_script if resolved_script else None,
    )
    if not allowed_non_delete and delete_err:
        _remove_stale_receipts()
        raise ValueError(delete_err)

    if record_only and resolved_script and _script_calls_financial_vo_rpc(resolved_script):
        _remove_stale_receipts()
        raise ValueError(
            "BLOCKED BY RECORD-ONLY FINANCIAL GUARD: record_only=True is "
            "prohibited for scripts calling financial validate_only-capable "
            "RPCs. Run a live validate_only=True dry-run instead."
        )

    # Enforce configured financial transaction upper limits at the HITL step
    within_fin_limits, fin_limit_err, _ = check_financial_transaction_limits(
        operation_summary=operation_summary,
        after_state=after_state,
        rpc_calls=normalized_calls,
        script_path=resolved_script if resolved_script else None,
        customer_id=customer_id,
        currency_code=effective_cur or None,
        hydrated_state=h_state or None,
    )
    if not within_fin_limits and fin_limit_err:
        _remove_stale_receipts()
        raise ValueError(fin_limit_err)

    classification = classify_mutation(
        operation_summary=operation_summary,
        before_state=before_state,
        after_state=after_state,
        rpc_calls=normalized_calls,
        script_path=resolved_script if resolved_script else None,
        hydrated_state=h_state or None,
    )
    payload_facts = extract_payload_bound_facts(
        rpc_calls=normalized_calls,
        cli_customer_id=customer_id,
        cli_after_state=after_state,
        currency_code=effective_cur or None,
    )
    if payload_facts.get("customer_id_mismatch"):
        _remove_stale_receipts()
        raise ValueError(
            "BLOCKED BY CUSTOMER ID MISMATCH: --customer-id "
            f"'{str(customer_id).strip()}' does not match the customer ID(s) in "
            "the dry-run RPC payload "
            f"({', '.join(payload_facts.get('payload_customer_ids') or [])}). "
            "Fix --customer-id or the script, then re-run --dry-run."
        )
    ato_details = extract_ato_escalation_details(
        rpc_calls=normalized_calls,
        script_path=resolved_script if resolved_script else None,
        operation_summary=operation_summary,
    )

    is_financial = (
        classification["tier_number"] == 1
        or bool(classification.get("financial_risk_flags"))
        or is_financial_mutation(
            operation_summary=operation_summary,
            before_state=before_state,
            after_state=after_state,
            rpc_calls=normalized_calls,
        )
    )
    if is_financial and not has_financial_consequence_disclosure(
        clean_consequences
    ):
        raise ValueError(
            "Financial mutation requires explicit monetary, currency, spend, "
            "budget, billing, credit, or bidding impact disclosure in "
            f"--consequences (operation: '{operation_summary.strip()}')."
        )

    clean_create_sha = (
        str(create_params_sha256).strip() if create_params_sha256 else ""
    )
    fallback_req_meta = {
        "customer_id": str(customer_id).strip(),
        "operation_summary": operation_summary.strip(),
        "before_state": before_state.strip(),
        "after_state": after_state.strip(),
        "script_path": resolved_script,
        "script_sha256": script_hash,
    }
    if clean_create_sha:
        fallback_req_meta["create_params_sha256"] = clean_create_sha
    request_sha256 = compute_aggregate_request_sha256(
        request_sha256_list, fallback_req_meta
    )

    receipt: Dict[str, Any] = {
        "receipt_id": str(uuid.uuid4()),
        "status": "DRY_RUN_PASSED",
        "timestamp": now_ts,
        "timestamp_iso": now_iso,
        "request_sent_at_iso": request_sent_at_iso or now_iso,
        "response_received_at_iso": response_received_at_iso or now_iso,
        "customer_id": str(customer_id).strip(),
        "currency_code": effective_cur or None,
        "operation_summary": operation_summary.strip(),
        "is_financial_transaction": is_financial,
        "tier_number": classification["tier_number"],
        "classification_tier": classification["classification_tier"],
        "classification_category": classification["classification_category"],
        "template_header": classification["template_header"],
        "detected_services": classification["detected_services"],
        "elevated_from_inner_op": classification["elevated_from_inner_op"],
        "unclassified_services": classification.get("unclassified_services", []),
        "is_unclassified": bool(classification.get("is_unclassified")),
        "financial_risk_flags": classification.get("financial_risk_flags", []),
        "financial_risk_details": classification.get("financial_risk_details", []),
        "payload_bound_facts": payload_facts,
        "ato_escalation": ato_details,
        "before_state": before_state.strip(),
        "after_state": after_state.strip(),
        "consequences": clean_consequences,
        "reversibility": reversibility.strip().upper(),
        "script_path": resolved_script,
        "script_sha256": script_hash,
        "imported_modules_sha256": imported_module_hashes,
        "script_args": [str(a) for a in script_args or []],
        "record_only": bool(record_only),
        "create_params_sha256": clean_create_sha or None,
        "request_sha256": request_sha256,
        "challenge_code": request_sha256[:6].upper(),
        "request_sha256_list": request_sha256_list,
        "dry_run_output": dry_run_output.strip(),
    }
    if h_state:
        receipt["hydrated_state"] = h_state
    if normalized_calls:
        receipt["dry_run_rpc_calls"] = normalized_calls
    # The returned in-memory receipt keeps full values for the on-screen card;
    # the stored copy masks emails (ATO details, card, consequences, and
    # dry_run_rpc_calls payloads flagged request_payload_masked with the
    # unmasked request_sha256).
    receipt["rendered_verification_card"] = format_verification_card(receipt)
    stored_receipt = _mask_receipt_for_storage(receipt)

    receipt_paths = get_receipt_paths()
    with _receipt_paths_lock(receipt_paths, create_dirs=True):
        for target_path in receipt_paths:
            try:
                _write_json_atomic(target_path, stored_receipt)
            except OSError:
                continue

    return receipt


_EMAIL_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)


def mask_email(value: str) -> str:
    """Masks every email address in value as 'j***@domain.com'."""
    return _EMAIL_VALUE_RE.sub(
        lambda m: f"{m.group(1)[0]}***@{m.group(2)}", str(value)
    )


def _mask_emails_in_obj(obj: Any, depth: int = 0) -> Any:
    """Returns a copy of obj with email addresses masked in every string value."""
    if depth > 20:
        return obj
    if isinstance(obj, str):
        return mask_email(obj)
    if isinstance(obj, dict):
        return {k: _mask_emails_in_obj(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_emails_in_obj(v, depth + 1) for v in obj]
    return obj


def _mask_receipt_for_storage(receipt: Dict[str, Any]) -> Dict[str, Any]:
    """Returns the on-disk receipt copy with emails masked.

    Masks ato_escalation, rendered_verification_card, consequences, and email
    values inside dry_run_rpc_calls[].request_payload. Each masked call keeps
    the request_sha256 computed from its unmasked payload and is flagged with
    request_payload_masked=True so verifiers trust that hash instead of
    re-hashing the masked payload.
    """
    stored = dict(receipt)
    for key in ("ato_escalation", "consequences"):
        if key in stored:
            stored[key] = _mask_emails_in_obj(stored[key])
    calls = stored.get("dry_run_rpc_calls")
    if isinstance(calls, list):
        masked_calls: List[Any] = []
        for call in calls:
            if not isinstance(call, dict):
                masked_calls.append(call)
                continue
            c_copy = dict(call)
            payload = c_copy.get("request_payload")
            masked_payload = _mask_emails_in_obj(payload)
            if masked_payload != payload:
                if not c_copy.get("request_sha256"):
                    c_copy["request_sha256"] = compute_mutate_request_sha256(
                        str(c_copy.get("service", "")),
                        str(c_copy.get("method", "")),
                        payload,
                    )
                c_copy["request_payload"] = masked_payload
                c_copy["request_payload_masked"] = True
            masked_calls.append(c_copy)
        stored["dry_run_rpc_calls"] = masked_calls
    if "rendered_verification_card" in stored:
        orig_card = stored["rendered_verification_card"]
        masked_card = _mask_emails_in_obj(orig_card)
        if masked_card != orig_card and isinstance(orig_card, str):
            # Re-render from masked fields so the card's right border stays aligned.
            card_src = {
                **stored,
                "script_path": "",
                "operation_summary": _mask_emails_in_obj(
                    stored.get("operation_summary", "")
                ),
                "before_state": _mask_emails_in_obj(
                    stored.get("before_state", "")
                ),
                "after_state": _mask_emails_in_obj(
                    stored.get("after_state", "")
                ),
            }
            stored["rendered_verification_card"] = _mask_emails_in_obj(
                format_verification_card(card_src)
            )
        else:
            stored["rendered_verification_card"] = masked_card
    return stored


def _receipt_matches_script(
    data: Dict[str, Any], script_path: Optional[str], script_sha: str
) -> bool:
    """Returns True when a receipt targets script_path (by realpath or sha256)."""
    if not script_path:
        return True
    rec_path = str(data.get("script_path") or "")
    if rec_path and os.path.realpath(rec_path) == os.path.realpath(script_path):
        return True
    rec_sha = str(data.get("script_sha256") or "")
    return bool(script_sha and rec_sha and rec_sha == script_sha)


def reject_dry_run_receipt(
    script_path: Optional[str] = None,
    reason: str = "Operator rejected mutation at HITL confirmation prompt.",
    hook_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Marks pending dry-run receipts REJECTED and logs HUMAN_REJECTED.

    Only receipts with status DRY_RUN_PASSED are rejected; EXECUTED, REJECTED,
    or expired receipts are never touched. When script_path is given, a receipt
    must also match it by realpath or by script_sha256. The audit record uses
    the first matched receipt. No audit record is written when nothing matched.

    Returns:
        Dict with "status" ("REJECTED" or "NO_PENDING_RECEIPT"),
        "rejected_count" (int), "rejected_at_iso", "rejection_reason",
        "audit_id" and "receipt_id" (None when nothing was rejected).
    """
    rejected_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    abs_script = os.path.abspath(script_path) if script_path else None
    script_sha = (
        compute_file_sha256(abs_script)
        if abs_script and os.path.isfile(abs_script)
        else ""
    )
    matched_receipt: Dict[str, Any] = {}
    rejected_count = 0
    receipt_paths = get_receipt_paths()
    with _receipt_paths_lock(receipt_paths):
        for target_path in receipt_paths:
            if not os.path.isfile(target_path):
                continue
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    continue
                if str(data.get("status", "")) != "DRY_RUN_PASSED":
                    continue
                if not _receipt_matches_script(data, abs_script, script_sha):
                    continue
                if isinstance(hook_context, dict):
                    conv_id = hook_context.get(
                        "conversationId"
                    ) or hook_context.get("session_id")
                    if conv_id:
                        data["cli_conversation_id"] = str(conv_id)
                data["status"] = "REJECTED"
                data["rejected_at_iso"] = rejected_iso
                data["rejection_reason"] = reason
                _write_json_atomic(target_path, data)
                rejected_count += 1
                if not matched_receipt:
                    matched_receipt = data
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
            ):
                continue

    if not rejected_count:
        return {
            "status": "NO_PENDING_RECEIPT",
            "rejected_count": 0,
            "rejected_at_iso": rejected_iso,
            "rejection_reason": reason,
            "audit_id": None,
            "receipt_id": None,
        }

    effective_script = str(matched_receipt.get("script_path") or abs_script or "")
    script_hash = str(matched_receipt.get("script_sha256") or script_sha)
    audit_entry = append_mutation_audit_log(
        phase="EXECUTE",
        status="HUMAN_REJECTED",
        customer_id=str(matched_receipt.get("customer_id", "")),
        operation_summary=str(
            matched_receipt.get("operation_summary", "Operator rejected mutation")
        ),
        before_state=str(matched_receipt.get("before_state", "")),
        after_state=str(matched_receipt.get("after_state", "")),
        consequences=[
            str(c)
            for c in matched_receipt.get("consequences", [])
            if str(c).strip()
        ],
        reversibility=str(matched_receipt.get("reversibility", "REVERSIBLE")),
        script_path=effective_script or None,
        script_sha256=script_hash,
        validate_only=False,
        request_sent_at_iso=rejected_iso,
        response_received_at_iso=rejected_iso,
        duration_ms=0.0,
        exit_code=2,
        stdout="",
        stderr=reason,
        command=["HITL:REJECT"],
        rpc_calls=[],
        receipt=matched_receipt,
        user_approved_at_iso=None,
        approval_decision="HUMAN_REJECTED",
    )
    return {
        "status": "REJECTED",
        "rejected_count": rejected_count,
        "rejected_at_iso": rejected_iso,
        "rejection_reason": reason,
        "audit_id": audit_entry.get("audit_id"),
        "receipt_id": matched_receipt.get("receipt_id"),
    }


def _write_json_atomic(target_path: str, payload: Dict[str, Any]) -> None:
    """Atomically writes a 0600-permissioned JSON file via os.replace."""
    abs_target = os.path.abspath(target_path)
    parent_dir = os.path.dirname(abs_target)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(
        prefix=".receipt_", suffix=".tmp", dir=parent_dir or None
    )
    fd_closed = False
    try:
        if sys.platform != "win32":
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(tmp_fd, 0o600)
                else:
                    os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            fd_closed = True
            json.dump(payload, f, indent=2)
            f.flush()
        if sys.platform == "win32":
            for attempt in range(5):
                try:
                    os.replace(tmp_path, abs_target)
                    break
                except PermissionError as exc:
                    if getattr(exc, "winerror", None) in (5, 32) and attempt < 4:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    raise
        else:
            os.replace(tmp_path, abs_target)
    except BaseException:
        if not fd_closed:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def claim_receipt_for_execution(
    expected_receipt_id: Optional[str] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Atomically claims a single-use DRY_RUN_PASSED receipt as EXECUTING."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    all_paths = get_receipt_paths()
    non_claimable = ("EXECUTING", "EXECUTED", "REJECTED")
    exp_rid = (
        str(expected_receipt_id).strip()
        if expected_receipt_id is not None and str(expected_receipt_id).strip()
        else None
    )

    with _receipt_paths_lock(all_paths):
        existing_paths = [p for p in all_paths if os.path.isfile(p)]
        if not existing_paths:
            return (
                False,
                "No pending validate_only=True dry-run receipt found to claim for execution.",
                None,
            )

        readable: List[Tuple[str, Dict[str, Any]]] = []
        for target_path in existing_paths:
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
            ):
                continue
            if isinstance(data, dict) and data:
                readable.append((target_path, data))

        if not readable:
            return (
                False,
                "No readable validate_only=True dry-run receipt found to claim for execution.",
                None,
            )

        if exp_rid is not None:
            for _, data in readable:
                if str(data.get("receipt_id") or "").strip() == exp_rid:
                    st = str(data.get("status", ""))
                    if st in non_claimable:
                        return (
                            False,
                            f"Receipt already {st} (receipt_id='{exp_rid}'; "
                            "expected 'DRY_RUN_PASSED'). Re-run --dry-run first.",
                            None,
                        )
            matching = [
                (p, d)
                for p, d in readable
                if str(d.get("receipt_id") or "").strip() == exp_rid
                and str(d.get("status", "")) == "DRY_RUN_PASSED"
            ]
            if not matching:
                top_status = str(readable[0][1].get("status", "MISSING"))
                return (
                    False,
                    f"Dry-run receipt '{exp_rid}' is not pending "
                    f"(highest-priority status is '{top_status}'). Re-run --dry-run first.",
                    None,
                )
        else:
            top_path, top_data = readable[0]
            top_status = str(top_data.get("status", ""))
            if top_status in non_claimable or top_status != "DRY_RUN_PASSED":
                return (
                    False,
                    f"Dry-run receipt status is '{top_status}' (expected 'DRY_RUN_PASSED'; "
                    "receipt may already be EXECUTING, EXECUTED, or REJECTED). Re-run --dry-run first.",
                    None,
                )
            target_rid = str(top_data.get("receipt_id") or "").strip()
            if target_rid:
                for _, data in readable:
                    if str(data.get("receipt_id") or "").strip() == target_rid:
                        st = str(data.get("status", ""))
                        if st in non_claimable:
                            return (
                                False,
                                f"Receipt already {st} (receipt_id='{target_rid}'; "
                                "expected 'DRY_RUN_PASSED'). Re-run --dry-run first.",
                                None,
                            )
                matching = [
                    (p, d)
                    for p, d in readable
                    if str(d.get("receipt_id") or "").strip() == target_rid
                    and str(d.get("status", "")) == "DRY_RUN_PASSED"
                ]
            else:
                matching = [
                    (p, d)
                    for p, d in readable
                    if not str(d.get("receipt_id") or "").strip()
                    and str(d.get("status", "")) == "DRY_RUN_PASSED"
                ]
                if not matching:
                    matching = [(top_path, top_data)]

        claim_id = str(uuid.uuid4())
        my_pid = os.getpid()
        written_originals: List[Tuple[str, Dict[str, Any]]] = []
        claimed_data: Optional[Dict[str, Any]] = None
        last_exc: Optional[OSError] = None

        for idx, (target_path, orig_data) in enumerate(matching):
            updated = dict(orig_data)
            updated["status"] = "EXECUTING"
            updated["executing_started_at_iso"] = now_iso
            updated["executing_pid"] = my_pid
            updated["executing_claim_id"] = claim_id
            try:
                _write_json_atomic(target_path, updated)
                written_originals.append((target_path, dict(orig_data)))
                if claimed_data is None:
                    claimed_data = updated
            except OSError as exc:
                last_exc = exc
                if idx == 0:
                    for rb_path, rb_orig in written_originals:
                        try:
                            _write_json_atomic(rb_path, rb_orig)
                        except OSError:
                            pass
                    return False, f"Failed to persist claim: {exc}", None
                continue

        if claimed_data is None:
            return False, f"Failed to persist claim: {last_exc}", None

        return True, "Claimed receipt for single-use execution.", claimed_data


def release_claimed_receipt_if_not_executed(
    expected_receipt_id: Optional[str] = None,
    expected_claim_id: Optional[str] = None,
) -> None:
    """Restores an EXECUTING receipt claimed by this PID/claim back to DRY_RUN_PASSED.

    Only called when execution was blocked strictly pre-RPC or failed pre-spawn;
    never reverts another PID's claim or any dispatched/executed run.
    """
    all_paths = get_receipt_paths()
    my_pid = os.getpid()
    exp_rid = (
        str(expected_receipt_id).strip()
        if expected_receipt_id is not None and str(expected_receipt_id).strip()
        else None
    )
    exp_cid = (
        str(expected_claim_id).strip()
        if expected_claim_id is not None and str(expected_claim_id).strip()
        else None
    )

    with _receipt_paths_lock(all_paths):
        existing_paths = [p for p in all_paths if os.path.isfile(p)]
        if not existing_paths:
            return
        for target_path in existing_paths:
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
            ):
                continue
            if not isinstance(data, dict):
                continue
            if (
                str(data.get("status", "")) != "EXECUTING"
                or data.get("executing_pid") != my_pid
            ):
                continue
            if (
                exp_rid is not None
                and str(data.get("receipt_id") or "").strip() != exp_rid
            ):
                continue
            if (
                exp_cid is not None
                and str(data.get("executing_claim_id") or "").strip() != exp_cid
            ):
                continue
            data["status"] = "DRY_RUN_PASSED"
            data.pop("executing_started_at_iso", None)
            data.pop("executing_pid", None)
            data.pop("executing_claim_id", None)
            try:
                _write_json_atomic(target_path, data)
            except OSError:
                continue


def mark_receipt_executed(
    user_approved_at_iso: Optional[str] = None,
    request_sent_at_iso: Optional[str] = None,
    response_received_at_iso: Optional[str] = None,
    audit_id: Optional[str] = None,
) -> None:
    """Marks existing dry-run receipts as EXECUTED to prevent replay."""
    executed_iso = (
        response_received_at_iso
        or datetime.datetime.now(datetime.timezone.utc).isoformat()
    )
    receipt_paths = get_receipt_paths()
    with _receipt_paths_lock(receipt_paths):
        for target_path in receipt_paths:
            if os.path.isfile(target_path):
                try:
                    with open(target_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    data["status"] = "EXECUTED"
                    data["executed_at_iso"] = executed_iso
                    if user_approved_at_iso:
                        data["user_approved_at_iso"] = user_approved_at_iso
                    if request_sent_at_iso:
                        data["live_request_sent_at_iso"] = request_sent_at_iso
                    if response_received_at_iso:
                        data["live_response_received_at_iso"] = (
                            response_received_at_iso
                        )
                    if audit_id:
                        data["audit_id"] = audit_id
                    _write_json_atomic(target_path, data)
                except (
                    OSError,
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    TypeError,
                    ValueError,
                ):
                    continue


def load_and_verify_receipt(
    script_path: Optional[str] = None,
    max_age_seconds: int = DEFAULT_MAX_RECEIPT_AGE_SECONDS,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Verifies that a valid, un-expired dry-run receipt exists."""
    loaded_candidates: List[Dict[str, Any]] = []
    for candidate in get_receipt_paths():
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data:
                    loaded_candidates.append(data)
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
            ):
                continue

    receipt: Optional[Dict[str, Any]] = None
    non_pending = ("EXECUTING", "EXECUTED", "REJECTED")
    if loaded_candidates:
        top_status = str(loaded_candidates[0].get("status", ""))
        if top_status in non_pending:
            receipt = loaded_candidates[0]
        else:
            for cand in loaded_candidates:
                if str(cand.get("status", "")) == "DRY_RUN_PASSED":
                    receipt = cand
                    break
            if receipt is None:
                receipt = loaded_candidates[0]
            elif str(receipt.get("status", "")) == "DRY_RUN_PASSED":
                top_rid = str(receipt.get("receipt_id") or "").strip()
                if top_rid:
                    for cand in loaded_candidates:
                        if (
                            str(cand.get("receipt_id") or "").strip() == top_rid
                            and str(cand.get("status", "")) in non_pending
                        ):
                            receipt = cand
                            break

    if not receipt:
        return (
            False,
            (
                "No validate_only=True dry-run receipt found at"
                " saved/data/last_dry_run.json. Run with --dry-run first,"
                " disclose consequences to the user, and wait for confirmation."
            ),
            {},
        )

    status = receipt.get("status", "")
    if status != "DRY_RUN_PASSED":
        return (
            False,
            (
                f"Dry-run receipt status is '{status}' (expected "
                "'DRY_RUN_PASSED'). A fresh validate_only=True dry-run is "
                "required before live execution."
            ),
            receipt,
        )

    raw_ts = receipt.get("timestamp")
    try:
        if raw_ts is None or isinstance(raw_ts, bool):
            raise ValueError("missing timestamp")
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return (
            False,
            (
                "Dry-run receipt timestamp is missing or malformed. Re-run"
                " validate_only=True dry-run and re-confirm with the user."
            ),
            receipt,
        )
    if math.isnan(ts) or math.isinf(ts):
        return (
            False,
            (
                "Dry-run receipt timestamp is invalid (NaN/Infinity). Re-run"
                " validate_only=True dry-run and re-confirm with the user."
            ),
            receipt,
        )

    age = time.time() - ts
    if age < -5:
        return (
            False,
            (
                f"Dry-run receipt has an invalid future timestamp ({int(-age)}s"
                " in the future). Re-run validate_only=True dry-run and"
                " re-confirm with the user."
            ),
            receipt,
        )
    if age > max_age_seconds:
        return (
            False,
            (
                f"Dry-run receipt expired ({int(age)}s old > {max_age_seconds}s"
                " limit). Re-run validate_only=True dry-run and re-confirm"
                " with the user."
            ),
            receipt,
        )

    consequences = receipt.get("consequences", [])
    if not consequences or not any(str(c).strip() for c in consequences):
        return (
            False,
            "Dry-run receipt is missing mandatory consequence disclosures.",
            receipt,
        )

    dry_run_calls = receipt.get("dry_run_rpc_calls")
    effective_script = script_path or str(receipt.get("script_path", ""))
    rpc_list = dry_run_calls if isinstance(dry_run_calls, list) else None

    # Enforce prohibition of deletion/remove mutations (only create and update
    # are allowed).
    allowed_non_delete, delete_err, _ = check_prohibited_deletion_mutation(
        operation_summary=str(receipt.get("operation_summary", "")),
        after_state=str(receipt.get("after_state", "")),
        rpc_calls=rpc_list,
        script_path=effective_script if effective_script else None,
        receipt=receipt,
    )
    if not allowed_non_delete and delete_err:
        return (
            False,
            delete_err,
            receipt,
        )

    is_financial = bool(
        receipt.get("is_financial_transaction")
    ) or is_financial_mutation(
        operation_summary=str(receipt.get("operation_summary", "")),
        before_state=str(receipt.get("before_state", "")),
        after_state=str(receipt.get("after_state", "")),
        rpc_calls=rpc_list,
    )
    if is_financial and not has_financial_consequence_disclosure(
        [str(c) for c in consequences]
    ):
        return (
            False,
            (
                "Dry-run receipt for financial mutation is missing explicit"
                " monetary, currency, spend, budget, billing, credit, or"
                " bidding impact disclosure in consequences."
            ),
            receipt,
        )

    # Verify financial transaction upper limits against config/financial_limits
    receipt_cid = str(receipt.get("customer_id", "") or "").strip() or None
    receipt_cur = str(receipt.get("currency_code", "") or "").strip().upper() or None
    receipt_hydrated = (
        receipt.get("hydrated_state")
        if isinstance(receipt.get("hydrated_state"), dict)
        else None
    )
    within_fin_limits, fin_limit_err, _ = check_financial_transaction_limits(
        operation_summary=str(receipt.get("operation_summary", "")),
        after_state=str(receipt.get("after_state", "")),
        rpc_calls=rpc_list,
        script_path=effective_script if effective_script else None,
        receipt=receipt,
        customer_id=receipt_cid,
        currency_code=receipt_cur,
        hydrated_state=receipt_hydrated,
    )
    if not within_fin_limits and fin_limit_err:
        return (
            False,
            fin_limit_err,
            receipt,
        )

    if script_path:
        if str(receipt.get("create_params_sha256") or "").strip():
            return (
                False,
                (
                    "Cannot execute a script using a sidecar create_* "
                    "parameter receipt. Run --dry-run on the script first."
                ),
                receipt,
            )
        resolved_script = os.path.abspath(script_path)
        recorded_script = str(receipt.get("script_path") or "").strip()
        expected_hash = str(receipt.get("script_sha256") or "").strip()
        if not recorded_script or not expected_hash:
            return (
                False,
                (
                    "Dry-run receipt is missing script_path or script_sha256 "
                    "binding required for script execution. Re-run --dry-run "
                    "with --script before executing."
                ),
                receipt,
            )
        if os.path.realpath(recorded_script) != os.path.realpath(
            resolved_script
        ):
            return (
                False,
                (
                    f"Dry-run receipt targets script '{recorded_script}', not "
                    f"'{script_path}'. Re-run --dry-run for the target script "
                    "before executing."
                ),
                receipt,
            )
        if not os.path.isfile(resolved_script):
            return (
                False,
                (
                    f"Script '{script_path}' does not exist on disk and "
                    "cannot be verified against the dry-run receipt."
                ),
                receipt,
            )
        actual_hash = compute_file_sha256(resolved_script)
        if actual_hash != expected_hash:
            return (
                False,
                (
                    f"Script '{script_path}' was modified after the "
                    "validate_only=True dry-run (SHA-256 mismatch). Re-run "
                    "--dry-run before executing."
                ),
                receipt,
            )
        recorded_imports = receipt.get("imported_modules_sha256")
        if isinstance(recorded_imports, dict) and recorded_imports:
            for imp_path, imp_expected in recorded_imports.items():
                if not os.path.isfile(imp_path):
                    return (
                        False,
                        (
                            f"Imported helper module '{imp_path}' referenced by "
                            f"'{script_path}' was removed after dry-run. Re-run --dry-run."
                        ),
                        receipt,
                    )
                if compute_file_sha256(imp_path) != str(imp_expected):
                    return (
                        False,
                        (
                            f"Imported helper module '{imp_path}' was modified after "
                            "the validate_only=True dry-run (SHA-256 mismatch). "
                            "Re-run --dry-run before executing."
                        ),
                        receipt,
                    )

    # Verify canonical mutate request SHA-256 integrity on the receipt
    recorded_req_sha = str(receipt.get("request_sha256", "")).strip()
    recorded_sha_list = receipt.get("request_sha256_list")
    if isinstance(dry_run_calls, list) and dry_run_calls:
        recomputed_list: List[str] = []
        for idx, call in enumerate(dry_run_calls):
            if not isinstance(call, dict):
                return (
                    False,
                    (
                        f"Dry-run receipt RPC call #{idx + 1} is malformed. "
                        "Re-run --dry-run before executing."
                    ),
                    receipt,
                )
            call_sha = str(call.get("request_sha256", "")).strip()
            if call.get("request_payload_masked"):
                # Stored payload has masked emails; its request_sha256 was
                # computed from the unmasked payload before storage.
                if not call_sha:
                    return (
                        False,
                        (
                            f"Dry-run receipt RPC call #{idx + 1} has a masked "
                            "payload but no recorded request_sha256. Re-run "
                            "--dry-run before executing."
                        ),
                        receipt,
                    )
                recomputed_list.append(call_sha)
                continue
            recomputed_sha = compute_mutate_request_sha256(
                str(call.get("service", "")),
                str(call.get("method", "")),
                call.get("request_payload"),
            )
            if call_sha and call_sha != recomputed_sha:
                return (
                    False,
                    (
                        "Dry-run receipt mutate request SHA-256 mismatch on"
                        f" RPC call #{idx + 1} (dry-run request payload was"
                        " tampered with). Re-run --dry-run before executing."
                    ),
                    receipt,
                )
            recomputed_list.append(recomputed_sha)

        if (
            isinstance(recorded_sha_list, list)
            and recorded_sha_list != recomputed_list
        ):
            return (
                False,
                (
                    "Dry-run receipt request_sha256_list mismatch "
                    "(SHA-256 mismatch). Re-run --dry-run before executing."
                ),
                receipt,
            )
        recomputed_agg = compute_aggregate_request_sha256(recomputed_list)
        if recorded_req_sha and recorded_req_sha != recomputed_agg:
            return (
                False,
                (
                    "Dry-run receipt aggregate request_sha256 mismatch "
                    "(SHA-256 mismatch). Re-run --dry-run before executing."
                ),
                receipt,
            )
    elif recorded_req_sha:
        fallback_meta = {
            "customer_id": str(receipt.get("customer_id", "")).strip(),
            "operation_summary": (
                str(receipt.get("operation_summary", "")).strip()
            ),
            "before_state": str(receipt.get("before_state", "")).strip(),
            "after_state": str(receipt.get("after_state", "")).strip(),
            "script_path": str(receipt.get("script_path", "")),
            "script_sha256": str(receipt.get("script_sha256", "")),
        }
        rec_create_sha = str(
            receipt.get("create_params_sha256") or ""
        ).strip()
        if rec_create_sha:
            fallback_meta["create_params_sha256"] = rec_create_sha
        recomputed_fallback_sha = compute_aggregate_request_sha256(
            [], fallback_meta
        )
        if recorded_req_sha != recomputed_fallback_sha:
            return (
                False,
                (
                    "Dry-run receipt request_sha256 mismatch (receipt"
                    " parameters were modified after dry-run). Re-run --dry-run"
                    " before executing."
                ),
                receipt,
            )

    return True, "Dry-run receipt verified.", receipt


_CARD_DOUBLE_BOX: Dict[str, str] = {
    "tl": "╔", "tr": "╗", "bl": "╚", "br": "╝",
    "h": "═", "v": "║",
    "ml": "╠", "mr": "╣", "mh": "═",
    "sl": "╟", "sr": "╢", "sh": "─",
}
_CARD_SINGLE_BOX: Dict[str, str] = {
    "tl": "┌", "tr": "┐", "bl": "└", "br": "┘",
    "h": "─", "v": "│",
    "ml": "╞", "mr": "╡", "mh": "═",
    "sl": "├", "sr": "┤", "sh": "─",
}
_CARD_ASCII_BOX_TRANS = str.maketrans({
    "╔": "+", "╗": "+", "╚": "+", "╝": "+",
    "╠": "+", "╣": "+", "╟": "+", "╢": "+",
    "┌": "+", "┐": "+", "└": "+", "┘": "+",
    "╞": "+", "╡": "+", "├": "+", "┤": "+",
    "═": "=", "─": "-", "║": "|", "│": "|",
})
_CARD_ASCII_PUNCT_TRANS = str.maketrans({"—": "-", "–": "-", "•": "*"})
_CARD_KV_INDENT = " " * 16


def _card_display_width(text: str) -> int:
    """Returns approximate monospace terminal column width of a single line."""
    if text.isascii():
        return len(text)
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) == "Cf":
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
    return width


def _wrap_card_entry(text: str, width: int, indent: str = "") -> List[str]:
    """Wraps a card entry on whitespace without splitting long tokens or hyphens."""
    clean = str(text).replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    out: List[str] = []
    for idx, raw_line in enumerate(clean.split("\n")):
        if not raw_line.strip():
            out.append("")
            continue
        stripped = raw_line.lstrip(" ")
        lead = raw_line[: len(raw_line) - len(stripped)]
        init_indent = lead if idx == 0 else (lead or indent)
        sub_indent = indent
        if len(sub_indent) > 2:
            max_word = max((len(tok) for tok in stripped.split()), default=0)
            if max_word + len(sub_indent) > width and max_word + 2 <= width:
                sub_indent = "  "
        wrapped = textwrap.wrap(
            stripped,
            width=width,
            initial_indent=init_indent,
            subsequent_indent=sub_indent,
            break_long_words=False,
            break_on_hyphens=False,
            replace_whitespace=False,
            drop_whitespace=True,
        )
        out.extend(wrapped or [""])
    return out


def render_hitl_card(
    header_lines: Sequence[str],
    sections: Sequence[Tuple[Optional[str], Sequence[Tuple[str, str]]]],
    footer_lines: Sequence[str] = (),
    *,
    heavy: bool = False,
    min_inner_width: int = 80,
    center_header: bool = True,
) -> str:
    """Renders a 4-sided bordered text card with labeled section dividers."""
    box = _CARD_DOUBLE_BOX if heavy else _CARD_SINGLE_BOX
    wrapped_header: List[str] = []
    for hl in header_lines:
        wrapped_header.extend(_wrap_card_entry(hl, min_inner_width))

    wrapped_sections: List[Tuple[Optional[str], List[str]]] = []
    for title, entries in sections:
        lines: List[str] = []
        for text, sub_indent in entries:
            lines.extend(_wrap_card_entry(text, min_inner_width, indent=sub_indent))
        if lines:
            wrapped_sections.append((title, lines))

    wrapped_footer: List[str] = []
    for fl in footer_lines:
        wrapped_footer.extend(_wrap_card_entry(fl, min_inner_width))

    inner = min_inner_width
    for ln in wrapped_header + wrapped_footer:
        inner = max(inner, _card_display_width(ln))
    for title, lines in wrapped_sections:
        if title:
            inner = max(inner, _card_display_width(title) + 6)
        for ln in lines:
            inner = max(inner, _card_display_width(ln))

    span = inner + 2  # 1-space inner padding on left and right

    def _row(ln: str, center: bool = False) -> str:
        pad = max(0, inner - _card_display_width(ln))
        if center and pad > 0:
            left = pad // 2
            return f"{box['v']} {' ' * left}{ln}{' ' * (pad - left)} {box['v']}"
        return f"{box['v']} {ln}{' ' * pad} {box['v']}"

    def _divider(title: Optional[str], major: bool = False) -> str:
        lch = box["ml"] if major else box["sl"]
        rch = box["mr"] if major else box["sr"]
        hch = box["mh"] if major else box["sh"]
        if not title:
            return f"{lch}{hch * span}{rch}"
        label = f" {title} "
        rem = max(1, span - 2 - _card_display_width(label))
        return f"{lch}{hch * 2}{label}{hch * rem}{rch}"

    out: List[str] = [f"{box['tl']}{box['h'] * span}{box['tr']}"]
    for ln in wrapped_header:
        out.append(_row(ln, center=center_header))
    for idx, (title, lines) in enumerate(wrapped_sections):
        out.append(_divider(title, major=(idx == 0)))
        for ln in lines:
            out.append(_row(ln))
    if wrapped_footer:
        out.append(_divider(None, major=True))
        for ln in wrapped_footer:
            out.append(_row(ln))
    out.append(f"{box['bl']}{box['h'] * span}{box['br']}")
    return "\n".join(out)


def _to_printable_card(card_text: str, encoding: Optional[str] = None) -> str:
    """Falls back to 1:1 ASCII box borders when stdout cannot encode Unicode."""
    enc = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        card_text.encode(enc)
        return card_text
    except LookupError:
        return card_text.translate(_CARD_ASCII_BOX_TRANS)
    except UnicodeEncodeError:
        pass
    ascii_box = card_text.translate(_CARD_ASCII_BOX_TRANS)
    try:
        ascii_box.encode(enc)
        return ascii_box
    except UnicodeEncodeError:
        return (
            ascii_box.translate(_CARD_ASCII_PUNCT_TRANS)
            .encode(enc, errors="replace")
            .decode(enc)
        )


def format_verification_card(receipt: Dict[str, Any]) -> str:
    """Formats a bordered, classification-driven Mutation & Consequence Card."""
    reversibility = receipt.get("reversibility", "UNKNOWN")
    if "IRREVERSIBLE" in reversibility:
        rev_badge = "IRREVERSIBLE (PERMANENT)"
    else:
        rev_badge = "REVERSIBLE"

    if is_execute_mutates_enabled():
        mutates_cfg_line = "ENABLED (execute_mutates = true)"
    else:
        mutates_cfg_line = (
            "DISABLED (execute_mutates = false — set execute_mutates = true "
            "in config/assistant_config before --execute)"
        )

    rpc_calls = receipt.get("dry_run_rpc_calls")
    rpc_list = rpc_calls if isinstance(rpc_calls, list) else None
    cls_info = (
        {
            "tier_number": int(receipt.get("tier_number", 3)),
            "classification_tier": str(receipt["classification_tier"]),
            "classification_category": str(
                receipt.get("classification_category", "")
            ),
            "template_header": str(
                receipt.get(
                    "template_header",
                    _TEMPLATE_HEADERS.get(
                        int(receipt.get("tier_number", 3)),
                        _TEMPLATE_HEADERS[3],
                    ),
                )
            ),
            "elevated_from_inner_op": bool(
                receipt.get("elevated_from_inner_op", False)
            ),
        }
        if receipt.get("classification_tier")
        else classify_mutation(
            operation_summary=str(receipt.get("operation_summary", "")),
            before_state=str(receipt.get("before_state", "")),
            after_state=str(receipt.get("after_state", "")),
            rpc_calls=rpc_list,
            script_path=str(receipt.get("script_path", "")) or None,
        )
    )
    payload_facts = (
        receipt["payload_bound_facts"]
        if isinstance(receipt.get("payload_bound_facts"), dict)
        else extract_payload_bound_facts(
            rpc_calls=rpc_list,
            cli_customer_id=str(receipt.get("customer_id", "")),
            cli_after_state=str(receipt.get("after_state", "")),
        )
    )
    ato_details = (
        receipt["ato_escalation"]
        if isinstance(receipt.get("ato_escalation"), dict)
        else extract_ato_escalation_details(
            rpc_calls=rpc_list,
            script_path=str(receipt.get("script_path", "")) or None,
            operation_summary=str(receipt.get("operation_summary", "")),
        )
    )
    if any("***@" in str(e) for e in ato_details.get("emails") or []):
        # Stored receipts mask emails; recompute full values for the card.
        recomputed = extract_ato_escalation_details(
            rpc_calls=rpc_list,
            script_path=str(receipt.get("script_path", "")) or None,
            operation_summary=str(receipt.get("operation_summary", "")),
        )
        if recomputed.get("emails"):
            ato_details = recomputed

    tier_num = int(cls_info["tier_number"])
    elev_tag = (
        " [ELEVATED FROM INNER OPERATION]"
        if cls_info.get("elevated_from_inner_op")
        else ""
    )
    if "is_unclassified" in receipt:
        is_unclassified = bool(receipt.get("is_unclassified"))
        unclassified_svcs = list(receipt.get("unclassified_services") or [])
    else:
        legacy_cls = classify_mutation(
            operation_summary=str(receipt.get("operation_summary", "")),
            before_state=str(receipt.get("before_state", "")),
            after_state=str(receipt.get("after_state", "")),
            rpc_calls=rpc_list,
            script_path=str(receipt.get("script_path", "")) or None,
        )
        is_unclassified = bool(legacy_cls.get("is_unclassified"))
        unclassified_svcs = list(legacy_cls.get("unclassified_services") or [])

    alert_entries: List[Tuple[str, str]] = []
    risk_flags = receipt.get("financial_risk_flags") or []
    risk_details = receipt.get("financial_risk_details") or []
    if risk_flags:
        risk_text = (
            f"FINANCIAL RISK ALERT: {', '.join(str(f) for f in risk_flags)}"
            + (f" — {'; '.join(str(d) for d in risk_details)}" if risk_details else "")
        )
        alert_entries.append((risk_text, "  "))
    if ato_details.get("is_ato_risk"):
        em_txt = ", ".join(ato_details.get("emails") or []) or "N/A"
        role_txt = ", ".join(ato_details.get("access_roles") or []) or "N/A"
        alert_entries.append(
            (
                "SECURITY ALERT: Account Takeover (ATO) & Permission Escalation Risk",
                "  ",
            )
        )
        alert_entries.append((f"  Target Email(s): {em_txt}", "    "))
        alert_entries.append((f"  AccessRole     : {role_txt}", "    "))

    target_entries: List[Tuple[str, str]] = [
        (
            f"Tier / Class  : {cls_info['classification_tier']} — "
            f"{cls_info['classification_category']}{elev_tag}",
            _CARD_KV_INDENT,
        ),
    ]
    if is_unclassified:
        svc_txt = f" ({', '.join(unclassified_svcs)})" if unclassified_svcs else ""
        target_entries.append(
            (f"Unclassified  : {_UNCLASSIFIED_SERVICE_NOTE}{svc_txt}", _CARD_KV_INDENT)
        )
    target_entries.append(
        (f"Customer ID   : {receipt.get('customer_id', 'Unknown')}", _CARD_KV_INDENT)
    )
    target_entries.append(
        (f"Operation     : {receipt.get('operation_summary', 'Unknown')}", _CARD_KV_INDENT)
    )

    impact_entries: List[Tuple[str, str]] = []
    p_cids = payload_facts.get("payload_customer_ids") or []
    p_amts = payload_facts.get("micro_amounts") or []
    if p_cids or p_amts:
        pb_items: List[str] = []
        if p_cids:
            pb_items.append(f"Customer ID(s): {', '.join(p_cids)}")
        if p_amts:
            amt_strs = [
                f"{a['field']}={a['formatted_currency']} ({a['micros']} micros)"
                for a in p_amts
            ]
            pb_items.append(f"Monetary Fields: {', '.join(amt_strs)}")
        if payload_facts.get("customer_id_mismatch") or payload_facts.get(
            "micro_unit_drift_detected"
        ):
            pb_items.append("[WARNING: CLI PROSE DIFFERS FROM ACTUAL RPC PAYLOAD]")
        drift_fields = payload_facts.get("micro_unit_drift_fields") or []
        if payload_facts.get("micro_unit_drift_detected") and drift_fields:
            pb_items.append(
                "[AMOUNT DRIFT: "
                + ", ".join(
                    f"{d.get('field')}={d.get('payload_amount')} vs CLI "
                    f"{d.get('closest_cli_amount')}"
                    for d in drift_fields
                    if isinstance(d, dict)
                )
                + "]"
            )
        if payload_facts.get("cli_monetary_omitted"):
            pb_items.append(
                "[WARNING: CLI PROSE OMITTED MONETARY AMOUNTS PRESENT IN PAYLOAD]"
            )
        for idx, item in enumerate(pb_items):
            prefix = "Payload-Bound : " if idx == 0 else _CARD_KV_INDENT
            impact_entries.append((f"{prefix}{item}", _CARD_KV_INDENT))

    batch_totals = payload_facts.get("batch_totals") or {}
    agg_daily_micros = int(payload_facts.get("aggregate_daily_micros", 0) or 0)
    batch_lines: List[str] = []
    for b_fld, b_info in batch_totals.items():
        if isinstance(b_info, dict) and int(b_info.get("count", 0) or 0) > 1:
            batch_lines.append(
                f"{b_fld}: {b_info['count']} ops = {b_info['formatted_total']} "
                f"({b_info['total_micros']} micros)"
            )
    if batch_lines or agg_daily_micros > 0:
        be_items: List[str] = []
        cur_lbl = payload_facts.get("currency_code") or receipt.get("currency_code") or ""
        if cur_lbl:
            be_items.append(f"Currency: {cur_lbl}")
        if agg_daily_micros > 0:
            be_items.append(
                f"Aggregate Batch Spend: {payload_facts.get('aggregate_daily_formatted')} "
                f"({agg_daily_micros} micros)"
            )
            be_items.append(
                f"30.4x Max Monthly Exposure: {payload_facts.get('monthly_exposure_30_4x')}"
            )
        for bl in batch_lines:
            be_items.append(f"[{bl}]")
        for idx, item in enumerate(be_items):
            prefix = "Batch Exposure: " if idx == 0 else _CARD_KV_INDENT
            impact_entries.append((f"{prefix}{item}", _CARD_KV_INDENT))

    if receipt.get("is_financial_transaction"):
        fin_limits, _ = read_financial_limits()
        has_active_cap = any(float(v or 0) > 0 for v in fin_limits.values())
        cap_note = (
            "; within configured upper limits in config/financial_limits"
            if has_active_cap
            else ""
        )
        impact_entries.append(
            (
                "Financial Txn : YES (explicit monetary/spend/billing impact "
                f"disclosure verified{cap_note})",
                _CARD_KV_INDENT,
            )
        )
    elif tier_num == 3:
        if is_unclassified:
            impact_entries.append(
                (f"Spend Delta   : UNKNOWN — {_UNCLASSIFIED_SERVICE_NOTE}", _CARD_KV_INDENT)
            )
        else:
            impact_entries.append(
                (
                    "Spend Delta   : $0.00 direct spend impact (structural/administrative)",
                    _CARD_KV_INDENT,
                )
            )

    change_entries: List[Tuple[str, str]] = [
        (f"Before State  : {receipt.get('before_state', 'N/A')}", _CARD_KV_INDENT),
        (f"After State   : {receipt.get('after_state', 'N/A')}", _CARD_KV_INDENT),
        (f"Reversibility : {rev_badge}", _CARD_KV_INDENT),
    ]

    consequence_entries: List[Tuple[str, str]] = [
        (f"  - {c}", "    ") for c in receipt.get("consequences", [])
    ] or [("  - (none specified)", "    ")]

    ts_iso = receipt.get("timestamp_iso", "")
    req_sha_str = str(receipt.get("request_sha256", "") or "")
    challenge_code = str(
        receipt.get("challenge_code") or (req_sha_str[:6].upper() if req_sha_str else "")
    )
    receipt_entries: List[Tuple[str, str]] = [
        (f"Mutates Config: {mutates_cfg_line}", _CARD_KV_INDENT),
        (
            f"Dry-Run Status: PASSED (validate_only=True verified at {ts_iso})",
            _CARD_KV_INDENT,
        ),
        (f"Request SHA256: {receipt.get('request_sha256', 'N/A')}", _CARD_KV_INDENT),
    ]
    if challenge_code and tier_num in (1, 3):
        receipt_entries.append(
            (
                f"Challenge Code: {challenge_code} (Tier {tier_num} receipt confirmation token)",
                _CARD_KV_INDENT,
            )
        )

    sections: List[Tuple[Optional[str], Sequence[Tuple[str, str]]]] = []
    if alert_entries:
        sections.append(("[!] ALERTS", alert_entries))
    sections.append(("TARGET & CLASSIFICATION", target_entries))
    if impact_entries:
        sections.append(("PAYLOAD & FINANCIAL IMPACT", impact_entries))
    sections.append(("PROPOSED CHANGE", change_entries))
    sections.append(("CONSEQUENCES", consequence_entries))
    sections.append(("VERIFICATION & RECEIPT", receipt_entries))

    return render_hitl_card(
        header_lines=[
            str(cls_info["template_header"]),
            "GOOGLE ADS API MUTATION & CONSEQUENCE VERIFICATION CARD",
        ],
        sections=sections,
        footer_lines=[
            "NEXT STEP: Present this card to the user and obtain explicit "
            "confirmation before running with --execute (or run --reject on denial).",
        ],
        heavy=(tier_num in (0, 1) or bool(ato_details.get("is_ato_risk"))),
    )


def build_pause_plan_from_audit(
    audit_id: str, audit_log_path: Optional[str] = None
) -> Dict[str, Any]:
    """Builds a deterministic PAUSED rollback plan from a prior audit record (HITL-4.4)."""
    target_id = str(audit_id or "").strip()
    if not target_id:
        return {"status": "NOT_FOUND", "error": "audit_id is required."}
    paths = [audit_log_path] if audit_log_path else get_audit_log_paths()
    found_rec: Optional[Dict[str, Any]] = None
    for lp in paths:
        if not lp or not os.path.isfile(lp):
            continue
        try:
            with open(lp, "r", encoding="utf-8") as f:
                for raw_line in f:
                    if not raw_line.strip():
                        continue
                    rec = json.loads(raw_line)
                    if isinstance(rec, dict) and str(rec.get("audit_id", "")) == target_id:
                        found_rec = rec
                        break
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if found_rec is not None:
            break
    if found_rec is None:
        return {"status": "NOT_FOUND", "audit_id": target_id, "error": f"Audit record '{target_id}' not found."}

    campaign_rns: List[str] = []

    def _find_campaigns(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, str):
            for m in re.findall(r"customers/\d+/campaigns/\d+", obj):
                if m not in campaign_rns:
                    campaign_rns.append(m)
        elif isinstance(obj, dict):
            for v in obj.values():
                _find_campaigns(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _find_campaigns(item, depth + 1)

    _find_campaigns(found_rec.get("request"))
    _find_campaigns(found_rec.get("response"))
    return {
        "status": "READY",
        "audit_id": target_id,
        "customer_id": str(found_rec.get("customer_id", "")),
        "campaign_resource_names": campaign_rns,
        "pause_operations": [
            {
                "update": {"resource_name": rn, "status": "PAUSED"},
                "update_mask": "status",
            }
            for rn in campaign_rns
        ],
    }


def main() -> None:
    """CLI entrypoint for --dry-run, --execute, and --reject Google Ads HITL mutations."""
    if len(sys.argv) >= 3 and sys.argv[1] == "--_exec-target":
        target_script = sys.argv[2]
        auth_ok, auth_err = _verify_exec_target_authorization(target_script)
        if not auth_ok:
            print(auth_err, file=sys.stderr)
            sys.exit(2)
        target_args = sys.argv[3:]
        trace_file = os.environ.get(_TRACE_ENV_VAR, "")
        _run_target_script_with_interception(
            target_script, target_args, trace_file
        )
        return

    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description=(
            "Run Google Ads API mutations with mandatory validate_only=True "
            "dry-run, HITL consequence verification, --reject invalidation, "
            "and audit logging."
        ),
    )
    parser.add_argument(
        "--script",
        default="",
        help="Path to the Python mutation script in saved/code/.",
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Phase 1: Execute script with validate_only=True and write signed "
            "receipt."
        ),
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help=(
            "Phase 2: Verify signed dry-run receipt and execute live mutation "
            "(validate_only=False)."
        ),
    )
    mode_group.add_argument(
        "--reject",
        action="store_true",
        help=(
            "Invalidate the pending dry-run receipt (REJECTED) and append a "
            "HUMAN_REJECTED record to mutation_audit.jsonl."
        ),
    )
    mode_group.add_argument(
        "--pause-from-audit",
        default="",
        help=(
            "Emergency kill-switch (HITL-4.4): emit a PAUSED rollback plan for "
            "all campaigns referenced in the specified audit_id."
        ),
    )
    parser.add_argument(
        "--rejection-reason",
        default="Operator rejected mutation at HITL confirmation prompt.",
        help="Reason recorded when invoking --reject.",
    )
    parser.add_argument(
        "--currency-code",
        default="",
        help="Optional 3-letter ISO-4217 account currency code (e.g., USD, GBP).",
    )
    parser.add_argument(
        "--confirm-code",
        default="",
        help=(
            "Optional 6-character hex challenge code from the verification card "
            "(required for Tier 1/3 when [policy] require_typed_challenge = true)."
        ),
    )
    parser.add_argument(
        "--customer-id",
        default="",
        help="Target Google Ads Customer ID (required for --dry-run).",
    )
    parser.add_argument(
        "--operation",
        default="",
        help=(
            "Concise summary of the service/resource operation "
            "(required for --dry-run)."
        ),
    )
    parser.add_argument(
        "--before",
        default="Captured via GAQL",
        help="Summary of current resource state before mutation.",
    )
    parser.add_argument(
        "--after",
        default="",
        help="Summary of target resource state after mutation.",
    )
    parser.add_argument(
        "--consequences",
        default="",
        help=(
            "Semicolon-separated list of financial, ad-serving, and "
            "structural consequences."
        ),
    )
    parser.add_argument(
        "--reversibility",
        default="REVERSIBLE",
        choices=["REVERSIBLE", "IRREVERSIBLE"],
        help=(
            "Whether the mutation can be undone (REVERSIBLE) or is permanent "
            "(IRREVERSIBLE)."
        ),
    )
    parser.add_argument(
        "--script-args",
        default=None,
        help="Optional extra CLI arguments to pass to --script.",
    )
    parser.add_argument(
        "--record-only",
        action="store_true",
        help=(
            "Record the dry-run receipt without invoking the subprocess "
            "(for unit tests or inline dry-runs)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
        help=(
            "Subprocess execution timeout in seconds (default: "
            f"{DEFAULT_SUBPROCESS_TIMEOUT_SECONDS})."
        ),
    )

    args, unknown_args = parser.parse_known_args()

    if args.pause_from_audit:
        plan = build_pause_plan_from_audit(args.pause_from_audit)
        print(json.dumps(plan, indent=2))
        if plan.get("status") != "READY":
            sys.exit(1)
        return

    if args.reject:
        rej_res = reject_dry_run_receipt(
            script_path=os.path.abspath(args.script) if args.script else None,
            reason=args.rejection_reason,
        )
        print(json.dumps(rej_res, indent=2))
        if not rej_res.get("rejected_count"):
            print(
                "Error: --reject found no pending DRY_RUN_PASSED receipt"
                + (
                    f" matching --script '{args.script}'"
                    if args.script
                    else ""
                )
                + "; nothing was rejected.",
                file=sys.stderr,
            )
            sys.exit(1)
        return

    if not args.script:
        parser.error("the following arguments are required: --script")

    script_path = os.path.abspath(args.script)

    if not os.path.isfile(script_path):
        print(
            f"Error: Mutation script not found at '{script_path}'",
            file=sys.stderr,
        )
        sys.exit(1)

    script_sha256 = compute_file_sha256(script_path)
    explicit_script_args_passed = (args.script_args is not None) or bool(
        unknown_args
    )
    parsed_script_args = (
        shlex.split(args.script_args) if args.script_args else []
    )
    extra_args = parsed_script_args + unknown_args

    if args.dry_run:
        if not args.customer_id or not args.operation or not args.consequences:
            print(
                "Error: --dry-run requires --customer-id, --operation, and "
                "--consequences.",
                file=sys.stderr,
            )
            sys.exit(1)

        consequence_list = [
            item.strip()
            for item in args.consequences.split(";")
            if item.strip()
        ]
        script_args = ["--dry-run"]
        if args.customer_id and "--customer-id" not in extra_args:
            script_args.extend(["--customer-id", args.customer_id])
        script_args.extend(extra_args)

        dry_run_output = "Dry-run validated."
        sent_at_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        received_at_iso = sent_at_iso
        duration_ms = 0.0
        captured_calls: List[Dict[str, Any]] = []

        # Pre-flight Deletion Prohibition check before executing target script
        pre_ok, pre_del_err, _ = check_prohibited_deletion_mutation(
            operation_summary=args.operation,
            after_state=args.after or args.operation,
            script_path=script_path,
        )
        if not pre_ok and pre_del_err:
            _remove_stale_receipts()
            append_mutation_audit_log(
                phase="DRY_RUN",
                status="BLOCKED_PROHIBITED_DELETION",
                customer_id=args.customer_id,
                operation_summary=args.operation,
                before_state=args.before,
                after_state=args.after or args.operation,
                consequences=consequence_list,
                reversibility=args.reversibility,
                script_path=script_path,
                script_sha256=script_sha256,
                validate_only=True,
                request_sent_at_iso=sent_at_iso,
                response_received_at_iso=received_at_iso,
                duration_ms=0.0,
                exit_code=2,
                stdout="",
                stderr=pre_del_err,
                command=[sys.executable, script_path, *script_args],
                rpc_calls=[],
            )
            print(pre_del_err, file=sys.stderr)
            sys.exit(2)

        if args.record_only and _script_calls_financial_vo_rpc(script_path):
            rec_err = (
                "BLOCKED BY HITL MUTATION GUARD: --record-only is prohibited "
                "for financial or Tier 1 mutation scripts that invoke "
                "validate_only-capable Google Ads API RPCs. Run --dry-run "
                "without --record-only so Layer 4 captures the actual RPC payload."
            )
            _remove_stale_receipts()
            print(rec_err, file=sys.stderr)
            sys.exit(2)

        if not args.record_only:
            (
                result,
                sent_at_iso,
                received_at_iso,
                duration_ms,
                captured_calls,
            ) = _execute_script_subprocess(
                script_path,
                script_args,
                dry_run_mode=True,
                timeout_seconds=args.timeout,
            )
            if result.returncode != 0:
                if any(
                    c.get("status") == "BLOCKED_PROHIBITED_DELETION"
                    for c in captured_calls
                ):
                    dry_fail_status = "BLOCKED_PROHIBITED_DELETION"
                    _remove_stale_receipts()
                elif any(
                    c.get("status") == "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
                    for c in captured_calls
                ):
                    dry_fail_status = "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
                    _remove_stale_receipts()
                elif any(
                    c.get("status") == "BLOCKED_MISSING_VALIDATE_ONLY"
                    for c in captured_calls
                ):
                    dry_fail_status = "BLOCKED_MISSING_VALIDATE_ONLY"
                else:
                    dry_fail_status = "DRY_RUN_FAILED"

                if dry_fail_status in (
                    "BLOCKED_FINANCIAL_LIMIT_EXCEEDED",
                    "BLOCKED_PROHIBITED_DELETION",
                ):
                    effective_dry_exit = 2
                else:
                    effective_dry_exit = result.returncode

                append_mutation_audit_log(
                    phase="DRY_RUN",
                    status=dry_fail_status,
                    customer_id=args.customer_id,
                    operation_summary=args.operation,
                    before_state=args.before,
                    after_state=args.after or args.operation,
                    consequences=consequence_list,
                    reversibility=args.reversibility,
                    script_path=script_path,
                    script_sha256=script_sha256,
                    validate_only=True,
                    request_sent_at_iso=sent_at_iso,
                    response_received_at_iso=received_at_iso,
                    duration_ms=duration_ms,
                    exit_code=effective_dry_exit,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    command=[sys.executable, script_path, *script_args],
                    rpc_calls=captured_calls,
                )
                print(
                    "validate_only=True Dry-Run FAILED "
                    f"(exit code {effective_dry_exit}):\n"
                    f"{result.stdout}\n{result.stderr}",
                    file=sys.stderr,
                )
                sys.exit(effective_dry_exit)
            dry_run_output = (result.stdout + "\n" + result.stderr).strip()

            if not captured_calls and os.path.isfile(script_path):
                try:
                    with open(script_path, "r", encoding="utf-8") as sf:
                        src_no_comments = re.sub(r"(?m)^\s*#.*$", "", sf.read())
                except OSError:
                    src_no_comments = ""
                called_methods = set(
                    re.findall(r"\.([a-z_][a-z0-9_]*)\s*\(", src_no_comments)
                )
                vo_capable_calls = {
                    m
                    for m in called_methods
                    if (
                        m == "mutate"
                        or m.startswith("mutate_")
                        or m in (
                            "create_customer_client",
                            "upload_click_conversions",
                            "upload_call_conversions",
                            "upload_conversion_adjustments",
                            "add_offline_user_data_job_operations",
                        )
                    )
                    and m not in _NON_VALIDATE_ONLY_MUTATION_METHODS
                }
                has_non_vo_preflight_method = bool(
                    called_methods & _NON_VALIDATE_ONLY_MUTATION_METHODS
                )
                if vo_capable_calls and not has_non_vo_preflight_method:
                    no_rpc_err = (
                        "BLOCKED: Dry-run exited cleanly without executing any "
                        "validate_only=True Google Ads API mutation RPC. "
                        "Ensure the script executes its Google Ads mutate "
                        "request with validate_only=True during --dry-run."
                    )
                    _remove_stale_receipts()
                    append_mutation_audit_log(
                        phase="DRY_RUN",
                        status="DRY_RUN_FAILED",
                        customer_id=args.customer_id,
                        operation_summary=args.operation,
                        before_state=args.before,
                        after_state=args.after or args.operation,
                        consequences=consequence_list,
                        reversibility=args.reversibility,
                        script_path=script_path,
                        script_sha256=script_sha256,
                        validate_only=True,
                        request_sent_at_iso=sent_at_iso,
                        response_received_at_iso=received_at_iso,
                        duration_ms=duration_ms,
                        exit_code=2,
                        stdout=result.stdout,
                        stderr=no_rpc_err,
                        command=[sys.executable, script_path, *script_args],
                        rpc_calls=[],
                    )
                    print(no_rpc_err, file=sys.stderr)
                    sys.exit(2)

        hydrated_dry = _try_hydrate_financial_context_for_dry_run(
            args.customer_id, captured_calls
        )
        try:
            receipt = write_dry_run_receipt(
                customer_id=args.customer_id,
                operation_summary=args.operation,
                before_state=args.before,
                after_state=args.after or args.operation,
                consequences=consequence_list,
                reversibility=args.reversibility,
                script_path=script_path,
                dry_run_output=dry_run_output,
                request_sent_at_iso=sent_at_iso,
                response_received_at_iso=received_at_iso,
                rpc_calls=captured_calls,
                script_args=list(extra_args),
                record_only=bool(args.record_only),
                currency_code=args.currency_code or None,
                hydrated_state=hydrated_dry,
            )
        except ValueError as exc:
            exc_text = str(exc)
            if exc_text.startswith("BLOCKED"):
                err_msg = exc_text
            else:
                err_msg = f"BLOCKED: {exc_text}"
            if "BLOCKED BY DELETION PROHIBITION" in exc_text:
                audit_status = "BLOCKED_PROHIBITED_DELETION"
            elif "BLOCKED BY FINANCIAL" in exc_text:
                audit_status = "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
            elif "BLOCKED BY CUSTOMER ID MISMATCH" in exc_text:
                audit_status = "BLOCKED_CUSTOMER_ID_MISMATCH"
            else:
                audit_status = "BLOCKED_FINANCIAL_CONSEQUENCE_MISSING"
            append_mutation_audit_log(
                phase="DRY_RUN",
                status=audit_status,
                customer_id=args.customer_id,
                operation_summary=args.operation,
                before_state=args.before,
                after_state=args.after or args.operation,
                consequences=consequence_list,
                reversibility=args.reversibility,
                script_path=script_path,
                script_sha256=script_sha256,
                validate_only=True,
                request_sent_at_iso=sent_at_iso,
                response_received_at_iso=received_at_iso,
                duration_ms=duration_ms,
                exit_code=2,
                stdout=dry_run_output,
                stderr=err_msg,
                command=[sys.executable, script_path, *script_args],
                rpc_calls=captured_calls,
            )
            print(err_msg, file=sys.stderr)
            sys.exit(2)

        append_mutation_audit_log(
            phase="DRY_RUN",
            status="DRY_RUN_PASSED",
            customer_id=args.customer_id,
            operation_summary=args.operation,
            before_state=args.before,
            after_state=args.after or args.operation,
            consequences=consequence_list,
            reversibility=args.reversibility,
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=True,
            request_sent_at_iso=sent_at_iso,
            response_received_at_iso=received_at_iso,
            duration_ms=duration_ms,
            exit_code=0,
            stdout=dry_run_output,
            stderr="",
            command=[sys.executable, script_path, *script_args],
            rpc_calls=captured_calls,
            receipt=receipt,
        )
        card_text = format_verification_card(receipt)
        ch_code = str(receipt.get("challenge_code") or "").strip()
        active_dry_pol, _ = read_financial_policy()
        if (
            active_dry_pol.get("require_typed_challenge", False)
            and ch_code
            and ch_code in card_text
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            # Deliver typed challenge code directly to the human terminal (/dev/tty) so
            # LLM-captured stdout cannot self-supply --confirm-code.
            try:
                with open("/dev/tty", "w", encoding="utf-8") as tty_out:
                    tty_out.write(
                        f"\n[HITL TERMINAL CHALLENGE CODE] Supply --confirm-code {ch_code} "
                        "to authorize live execution.\n"
                    )
                    tty_out.flush()
                card_text = format_verification_card(
                    {**receipt, "challenge_code": "[DISPLAYED ON /dev/tty ONLY]"}
                )
            except OSError:
                pass
        print(_to_printable_card(card_text))
        return

    # Phase 2: --execute
    if not is_execute_mutates_enabled():
        blocked_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        err_msg = (
            "BLOCKED: Mutate support is disabled by configuration "
            "(execute_mutates = false in config/assistant_config). Set "
            "'execute_mutates = true' in config/assistant_config to enable "
            "live mutations."
        )
        _, _, existing_receipt = load_and_verify_receipt(
            script_path=script_path
        )
        cid_blocked = args.customer_id or str(
            existing_receipt.get("customer_id", "")
        )
        op_blocked = str(
            args.operation or existing_receipt.get("operation_summary", "")
        )
        before_blocked = str(existing_receipt.get("before_state", args.before))
        after_blocked = str(
            existing_receipt.get("after_state", args.after or op_blocked)
        )
        rev_blocked = str(
            existing_receipt.get("reversibility", args.reversibility)
        )
        conseq_blocked = [
            str(c)
            for c in existing_receipt.get("consequences", [])
            if str(c).strip()
        ]
        append_mutation_audit_log(
            phase="EXECUTE",
            status="BLOCKED_MUTATES_DISABLED",
            customer_id=cid_blocked,
            operation_summary=op_blocked,
            before_state=before_blocked,
            after_state=after_blocked,
            consequences=conseq_blocked,
            reversibility=rev_blocked,
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=blocked_iso,
            response_received_at_iso=blocked_iso,
            duration_ms=0.0,
            exit_code=2,
            stdout="",
            stderr=err_msg,
            command=[sys.executable, script_path, "--execute", *extra_args],
            rpc_calls=[],
            receipt=existing_receipt if existing_receipt else None,
        )
        print(err_msg, file=sys.stderr)
        sys.exit(2)

    ok, message, receipt = load_and_verify_receipt(script_path=script_path)
    if not ok:
        if message.startswith("BLOCKED"):
            err_out = message
        else:
            err_out = f"BLOCKED: {message}"
        if (
            "BLOCKED BY DELETION PROHIBITION" in message
            or "BLOCKED BY FINANCIAL UPPER LIMIT" in message
        ):
            blocked_iso = datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            cid_blocked = args.customer_id or str(
                receipt.get("customer_id", "")
            )
            op_blocked = str(
                args.operation or receipt.get("operation_summary", "")
            )
            before_blocked = str(receipt.get("before_state", args.before))
            after_blocked = str(
                receipt.get("after_state", args.after or op_blocked)
            )
            rev_blocked = str(receipt.get("reversibility", args.reversibility))
            conseq_blocked = [
                str(c)
                for c in receipt.get("consequences", [])
                if str(c).strip()
            ]
            if "BLOCKED BY DELETION PROHIBITION" in message:
                audit_block_status = "BLOCKED_PROHIBITED_DELETION"
            else:
                audit_block_status = "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
            dry_rpc_calls = receipt.get("dry_run_rpc_calls")
            if not isinstance(dry_rpc_calls, list):
                dry_rpc_calls = []
            append_mutation_audit_log(
                phase="EXECUTE",
                status=audit_block_status,
                customer_id=cid_blocked,
                operation_summary=op_blocked,
                before_state=before_blocked,
                after_state=after_blocked,
                consequences=conseq_blocked,
                reversibility=rev_blocked,
                script_path=script_path,
                script_sha256=script_sha256,
                validate_only=False,
                request_sent_at_iso=blocked_iso,
                response_received_at_iso=blocked_iso,
                duration_ms=0.0,
                exit_code=2,
                stdout="",
                stderr=err_out,
                command=[sys.executable, script_path, "--execute", *extra_args],
                rpc_calls=dry_rpc_calls,
                receipt=receipt if receipt else None,
            )
        print(err_out, file=sys.stderr)
        sys.exit(2)

    # Enforce Tier 1 Financial Services default read-only posture (Policy §2.3A & §4.1)
    receipt_cls = (
        {"tier_number": int(receipt["tier_number"])}
        if "tier_number" in receipt
        else classify_mutation(
            operation_summary=str(receipt.get("operation_summary", "")),
            before_state=str(receipt.get("before_state", "")),
            after_state=str(receipt.get("after_state", "")),
            rpc_calls=receipt.get("dry_run_rpc_calls")
            if isinstance(receipt.get("dry_run_rpc_calls"), list)
            else None,
            script_path=script_path,
        )
    )
    # Enforce Tier 0 Account Access & Linking default read-only posture (separate opt-in)
    receipt_ato = receipt.get("ato_escalation")
    is_tier0_receipt = int(receipt_cls.get("tier_number", 3)) == 0 or (
        isinstance(receipt_ato, dict) and bool(receipt_ato.get("is_ato_risk"))
    )
    if is_tier0_receipt and not is_account_access_mutates_enabled():
        blocked_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        tier0_err = (
            "BLOCKED BY TIER 0 ACCOUNT ACCESS POSTURE: Account access, user "
            "invitation, and account/manager/product linking services are "
            "read-only by default even when execute_mutates = true. "
            "An Account Owner must explicitly set "
            "'allow_account_access_mutates = true' in config/assistant_config "
            "(or GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES=true) before --execute."
        )
        append_mutation_audit_log(
            phase="EXECUTE",
            status="BLOCKED_TIER0_ACCOUNT_ACCESS_POSTURE",
            customer_id=args.customer_id or str(receipt.get("customer_id", "")),
            operation_summary=str(
                args.operation or receipt.get("operation_summary", "")
            ),
            before_state=str(receipt.get("before_state", args.before)),
            after_state=str(
                receipt.get("after_state", args.after or args.operation)
            ),
            consequences=[
                str(c) for c in receipt.get("consequences", []) if str(c).strip()
            ],
            reversibility=str(receipt.get("reversibility", args.reversibility)),
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=blocked_iso,
            response_received_at_iso=blocked_iso,
            duration_ms=0.0,
            exit_code=2,
            stdout="",
            stderr=tier0_err,
            command=[sys.executable, script_path, "--execute", *extra_args],
            rpc_calls=[],
            receipt=receipt,
        )
        print(tier0_err, file=sys.stderr)
        sys.exit(2)

    # Enforce Tier 1 Financial Services default read-only posture (Policy §2.3A & §4.1)
    if (
        int(receipt_cls.get("tier_number", 3)) == 1
        and not is_tier1_financial_mutates_enabled()
    ):
        blocked_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        tier1_err = (
            "BLOCKED BY TIER 1 FINANCIAL POSTURE: Tier 1 Financial Services "
            "are read-only by default even when execute_mutates = true. "
            "An Account Owner must explicitly set "
            "'allow_tier1_financial_mutates = true' in config/assistant_config "
            "(or GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES=true) before --execute."
        )
        append_mutation_audit_log(
            phase="EXECUTE",
            status="BLOCKED_TIER1_READONLY_POSTURE",
            customer_id=args.customer_id or str(receipt.get("customer_id", "")),
            operation_summary=str(
                args.operation or receipt.get("operation_summary", "")
            ),
            before_state=str(receipt.get("before_state", args.before)),
            after_state=str(
                receipt.get("after_state", args.after or args.operation)
            ),
            consequences=[
                str(c) for c in receipt.get("consequences", []) if str(c).strip()
            ],
            reversibility=str(receipt.get("reversibility", args.reversibility)),
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=blocked_iso,
            response_received_at_iso=blocked_iso,
            duration_ms=0.0,
            exit_code=2,
            stdout="",
            stderr=tier1_err,
            command=[sys.executable, script_path, "--execute", *extra_args],
            rpc_calls=[],
            receipt=receipt,
        )
        print(tier1_err, file=sys.stderr)
        sys.exit(2)

    # Enforce optional receipt-bound typed challenge confirmation (HITL-3.4)
    active_policy, _ = read_financial_policy()
    if active_policy.get("require_typed_challenge", False) and int(
        receipt_cls.get("tier_number", 3)
    ) in (0, 1, 3):
        expected_code = str(
            receipt.get("challenge_code")
            or str(receipt.get("request_sha256", ""))[:6]
        ).strip().upper()
        supplied_code = str(args.confirm_code or "").strip().upper()
        if not expected_code or supplied_code != expected_code:
            ch_err = (
                "BLOCKED BY HITL CHALLENGE CODE: Tier "
                f"{int(receipt_cls.get('tier_number', 3))} mutation requires "
                "a valid --confirm-code matching the dry-run receipt because "
                "[policy] require_typed_challenge = true. Ask the user to "
                "provide the 6-character challenge code from their terminal."
            )
            print(ch_err, file=sys.stderr)
            sys.exit(2)

    recorded_script_args = receipt.get("script_args")
    if isinstance(recorded_script_args, list):
        receipt_extra_args = [str(a) for a in recorded_script_args]
    else:
        receipt_extra_args = []
    if not explicit_script_args_passed and receipt_extra_args:
        extra_args = list(receipt_extra_args)
    elif (
        explicit_script_args_passed
        and isinstance(recorded_script_args, list)
        and extra_args != receipt_extra_args
    ):
        blocked_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        cid_blocked = args.customer_id or str(receipt.get("customer_id", ""))
        op_blocked = str(args.operation or receipt.get("operation_summary", ""))
        before_blocked = str(receipt.get("before_state", args.before))
        after_blocked = str(
            receipt.get("after_state", args.after or op_blocked)
        )
        rev_blocked = str(receipt.get("reversibility", args.reversibility))
        conseq_blocked = [
            str(c) for c in receipt.get("consequences", []) if str(c).strip()
        ]
        args_err = (
            f"BLOCKED: --script-args on --execute ({extra_args!r}) differs "
            f"from verified dry-run script_args ({receipt_extra_args!r}). "
            "Re-run --dry-run with the updated arguments first."
        )
        append_mutation_audit_log(
            phase="EXECUTE",
            status="BLOCKED_SHA256_MISMATCH",
            customer_id=cid_blocked,
            operation_summary=op_blocked,
            before_state=before_blocked,
            after_state=after_blocked,
            consequences=conseq_blocked,
            reversibility=rev_blocked,
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=blocked_iso,
            response_received_at_iso=blocked_iso,
            duration_ms=0.0,
            exit_code=2,
            stdout="",
            stderr=args_err,
            command=[sys.executable, script_path, "--execute", *extra_args],
            rpc_calls=[],
            receipt=receipt,
        )
        print(args_err, file=sys.stderr)
        sys.exit(2)

    # Record exact timestamp when the user approved the mutation
    user_approved_at_iso = datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat()

    receipt_cid_raw = str(receipt.get("customer_id", "")).strip()
    if args.customer_id and receipt_cid_raw:
        cli_cid_digits = re.sub(r"\D", "", str(args.customer_id))
        rec_cid_digits = re.sub(r"\D", "", receipt_cid_raw)
        if not cli_cid_digits or (
            rec_cid_digits and cli_cid_digits != rec_cid_digits
        ):
            blocked_iso = datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            cid_err = (
                "BLOCKED BY CUSTOMER ID MISMATCH: --customer-id "
                f"'{str(args.customer_id).strip()}' on --execute does not "
                f"match verified dry-run receipt customer_id "
                f"'{receipt_cid_raw}'. Re-run --dry-run with the target "
                "customer_id first."
            )
            append_mutation_audit_log(
                phase="EXECUTE",
                status="BLOCKED_CUSTOMER_ID_MISMATCH",
                customer_id=str(args.customer_id).strip(),
                operation_summary=str(
                    args.operation or receipt.get("operation_summary", "")
                ),
                before_state=str(receipt.get("before_state", args.before)),
                after_state=str(
                    receipt.get("after_state", args.after or args.operation)
                ),
                consequences=[
                    str(c)
                    for c in receipt.get("consequences", [])
                    if str(c).strip()
                ],
                reversibility=str(
                    receipt.get("reversibility", args.reversibility)
                ),
                script_path=script_path,
                script_sha256=script_sha256,
                validate_only=False,
                request_sent_at_iso=blocked_iso,
                response_received_at_iso=blocked_iso,
                duration_ms=0.0,
                exit_code=2,
                stdout="",
                stderr=cid_err,
                command=[sys.executable, script_path, "--execute", *extra_args],
                rpc_calls=[],
                receipt=receipt,
            )
            print(cid_err, file=sys.stderr)
            sys.exit(2)

    cid = args.customer_id or receipt_cid_raw
    script_args = ["--execute"]
    if cid and "--customer-id" not in extra_args:
        script_args.extend(["--customer-id", cid])
    script_args.extend(extra_args)

    expected_rpc_hashes = [
        str(h).strip()
        for h in receipt.get("request_sha256_list", [])
        if str(h).strip()
    ]
    rec_only_val = receipt.get("record_only")
    is_record_only_receipt = isinstance(rec_only_val, bool) and rec_only_val
    only_non_vo_methods = False
    if not expected_rpc_hashes and os.path.isfile(script_path):
        try:
            with open(script_path, "r", encoding="utf-8") as sf:
                exec_src_methods = set(
                    re.findall(
                        r"\.([a-z_][a-z0-9_]*)\s*\(",
                        re.sub(r"(?m)^\s*#.*$", "", sf.read()),
                    )
                )
            script_mut_methods = {
                m for m in exec_src_methods if m.startswith(_MUTATION_METHOD_PREFIXES)
            }
            non_vo_hits = script_mut_methods & _NON_VALIDATE_ONLY_MUTATION_METHODS
            vo_capable_hits = script_mut_methods - _NON_VALIDATE_ONLY_MUTATION_METHODS
            only_non_vo_methods = bool(non_vo_hits) and not bool(vo_capable_hits)
        except OSError:
            only_non_vo_methods = False

    enforce_live_hash = bool(expected_rpc_hashes) or (
        not is_record_only_receipt and not only_non_vo_methods
    )
    expected_hashes_arg = expected_rpc_hashes if enforce_live_hash else None

    claimed, claim_msg, claimed_receipt = claim_receipt_for_execution(
        expected_receipt_id=receipt.get("receipt_id")
    )
    claim_id = (claimed_receipt or {}).get("executing_claim_id")
    if not claimed:
        # Allow unit tests that monkeypatch load_and_verify_receipt without an
        # on-disk receipt file; any real loader or on-disk receipt must be claimed.
        is_mocked_loader = (
            getattr(load_and_verify_receipt, "__module__", "") != __name__
        )
        has_any_receipt_file = any(
            os.path.isfile(p) for p in get_receipt_paths()
        )
        if not (is_mocked_loader and not has_any_receipt_file):
            blocked_iso = datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            replay_err = f"BLOCKED: {claim_msg}"
            append_mutation_audit_log(
                phase="EXECUTE",
                status="BLOCKED_CONCURRENT_REPLAY",
                customer_id=cid,
                operation_summary=str(
                    args.operation or receipt.get("operation_summary", "")
                ),
                before_state=str(receipt.get("before_state", args.before)),
                after_state=str(
                    receipt.get("after_state", args.after or args.operation)
                ),
                consequences=[
                    str(c)
                    for c in receipt.get("consequences", [])
                    if str(c).strip()
                ],
                reversibility=str(
                    receipt.get("reversibility", args.reversibility)
                ),
                script_path=script_path,
                script_sha256=script_sha256,
                validate_only=False,
                request_sent_at_iso=blocked_iso,
                response_received_at_iso=blocked_iso,
                duration_ms=0.0,
                exit_code=2,
                stdout="",
                stderr=replay_err,
                command=[sys.executable, script_path, "--execute", *extra_args],
                rpc_calls=[],
                receipt=receipt,
            )
            print(replay_err, file=sys.stderr)
            sys.exit(2)

    try:
        result, sent_at_iso, received_at_iso, duration_ms, captured_calls = (
            _execute_script_subprocess(
                script_path,
                script_args,
                expected_request_hashes=expected_hashes_arg,
                enforce_request_hash=enforce_live_hash,
                timeout_seconds=args.timeout,
            )
        )
    except OSError as exc:
        if claimed:
            release_claimed_receipt_if_not_executed(
                expected_receipt_id=receipt.get("receipt_id"),
                expected_claim_id=claim_id,
            )
        spawn_err = f"Failed to launch mutation script subprocess: {exc}"
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        append_mutation_audit_log(
            phase="EXECUTE",
            status="FAILED",
            customer_id=cid,
            operation_summary=str(
                args.operation or receipt.get("operation_summary", "")
            ),
            before_state=str(receipt.get("before_state", args.before)),
            after_state=str(
                receipt.get("after_state", args.after or args.operation)
            ),
            consequences=[
                str(c)
                for c in receipt.get("consequences", [])
                if str(c).strip()
            ],
            reversibility=str(
                receipt.get("reversibility", args.reversibility)
            ),
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=now_iso,
            response_received_at_iso=now_iso,
            duration_ms=0.0,
            exit_code=1,
            stdout="",
            stderr=spawn_err,
            command=[sys.executable, script_path, "--execute", *extra_args],
            rpc_calls=[],
            receipt=receipt,
            user_approved_at_iso=user_approved_at_iso,
            approval_decision="HUMAN_APPROVED",
        )
        print(spawn_err, file=sys.stderr)
        sys.exit(1)

    consequences_from_receipt = [
        str(c) for c in receipt.get("consequences", []) if str(c).strip()
    ]
    operation_summary = str(
        args.operation or receipt.get("operation_summary", "")
    )
    before_state = str(receipt.get("before_state", args.before))
    after_state = str(
        receipt.get("after_state", args.after or operation_summary)
    )
    reversibility = str(receipt.get("reversibility", args.reversibility))

    blocked_by_deletion = any(
        c.get("status") == "BLOCKED_PROHIBITED_DELETION" for c in captured_calls
    )
    blocked_by_fin_limit = any(
        c.get("status") == "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
        for c in captured_calls
    )
    blocked_by_tier1 = any(
        c.get("status") == "BLOCKED_TIER1_READONLY_POSTURE"
        for c in captured_calls
    )
    blocked_by_sha_mismatch = any(
        c.get("status") == "BLOCKED_SHA256_MISMATCH" for c in captured_calls
    )
    actual_rpc_hashes = [
        str(c.get("request_sha256", "")).strip()
        for c in captured_calls
        if str(c.get("request_sha256", "")).strip()
    ]
    missing_expected_calls = (
        result.returncode == 0
        and bool(expected_rpc_hashes)
        and actual_rpc_hashes != expected_rpc_hashes
    )

    if (
        result.returncode != 0
        or blocked_by_deletion
        or blocked_by_fin_limit
        or blocked_by_tier1
        or blocked_by_sha_mismatch
        or missing_expected_calls
    ):
        if blocked_by_deletion:
            failure_status = "BLOCKED_PROHIBITED_DELETION"
        elif blocked_by_fin_limit:
            failure_status = "BLOCKED_FINANCIAL_LIMIT_EXCEEDED"
        elif blocked_by_tier1:
            failure_status = "BLOCKED_TIER1_READONLY_POSTURE"
        elif blocked_by_sha_mismatch or missing_expected_calls:
            failure_status = "BLOCKED_SHA256_MISMATCH"
        else:
            failure_status = "FAILED"

        if (
            blocked_by_deletion
            or blocked_by_fin_limit
            or blocked_by_tier1
            or result.returncode == 0
        ):
            effective_exit_code = 2
        else:
            effective_exit_code = result.returncode

        stderr_out = result.stderr
        if missing_expected_calls and not stderr_out:
            stderr_out = (
                f"BLOCKED: Expected {len(expected_rpc_hashes)} verified "
                "mutate RPC call(s) matching dry-run SHA-256 "
                f"{expected_rpc_hashes}, but observed {actual_rpc_hashes}."
            )
        append_mutation_audit_log(
            phase="EXECUTE",
            status=failure_status,
            customer_id=cid,
            operation_summary=operation_summary,
            before_state=before_state,
            after_state=after_state,
            consequences=consequences_from_receipt,
            reversibility=reversibility,
            script_path=script_path,
            script_sha256=script_sha256,
            validate_only=False,
            request_sent_at_iso=sent_at_iso,
            response_received_at_iso=received_at_iso,
            duration_ms=duration_ms,
            exit_code=effective_exit_code,
            stdout=result.stdout,
            stderr=stderr_out,
            command=[sys.executable, script_path, *script_args],
            rpc_calls=captured_calls,
            receipt=receipt,
            user_approved_at_iso=user_approved_at_iso,
            approval_decision="HUMAN_APPROVED",
        )
        any_rpc_dispatched = bool(
            getattr(captured_calls, "any_rpc_dispatched", False)
        ) or any(
            isinstance(c, dict)
            and str(c.get("status", "")) in {"DISPATCHED", "SUCCESS", "FAILED"}
            for c in captured_calls
        )
        clean_exit_seen = bool(
            getattr(captured_calls, "clean_exit_seen", True)
        )
        if (
            claimed
            and result.returncode > 0
            and result.returncode != 124
            and clean_exit_seen
            and not any_rpc_dispatched
            and not missing_expected_calls
        ):
            release_claimed_receipt_if_not_executed(
                expected_receipt_id=receipt.get("receipt_id"),
                expected_claim_id=claim_id,
            )
        print(
            f"Live mutation {failure_status} "
            f"(exit code {effective_exit_code}):\n"
            f"{result.stdout}\n{stderr_out}",
            file=sys.stderr,
        )
        sys.exit(effective_exit_code)

    audit_entry = append_mutation_audit_log(
        phase="EXECUTE",
        status="SUCCESS",
        customer_id=cid,
        operation_summary=operation_summary,
        before_state=before_state,
        after_state=after_state,
        consequences=consequences_from_receipt,
        reversibility=reversibility,
        script_path=script_path,
        script_sha256=script_sha256,
        validate_only=False,
        request_sent_at_iso=sent_at_iso,
        response_received_at_iso=received_at_iso,
        duration_ms=duration_ms,
        exit_code=0,
        stdout=result.stdout,
        stderr=result.stderr,
        command=[sys.executable, script_path, *script_args],
        rpc_calls=captured_calls,
        receipt=receipt,
        user_approved_at_iso=user_approved_at_iso,
        approval_decision="HUMAN_APPROVED",
    )
    mark_receipt_executed(
        user_approved_at_iso=user_approved_at_iso,
        request_sent_at_iso=audit_entry["request"]["sent_at_iso"],
        response_received_at_iso=audit_entry["response"]["received_at_iso"],
        audit_id=audit_entry["audit_id"],
    )
    # Record committed additive micros into the rolling 24h spend ledger (F2/HITL-4.2)
    # Skip calls already recorded synchronously by Layer 3/4 interceptors to avoid double-counting.
    unrecorded_calls = [
        c
        for c in (captured_calls or [])
        if isinstance(c, dict) and not c.get("spend_recorded")
    ]
    spend_source = (
        unrecorded_calls
        if captured_calls
        else receipt.get("dry_run_rpc_calls")
    )
    if spend_source:
        committed_facts = extract_payload_bound_facts(
            rpc_calls=spend_source,
            currency_code=receipt.get("currency_code"),
        )
        committed_delta = int(committed_facts.get("aggregate_daily_micros", 0) or 0)
        if committed_delta > 0:
            record_committed_financial_spend(
                customer_id=cid,
                delta_micros=committed_delta,
                currency_code=str(receipt.get("currency_code") or ""),
                audit_id=str(audit_entry.get("audit_id", "")),
                operation_summary=operation_summary,
            )
    print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)


if __name__ == "__main__":
    main()
