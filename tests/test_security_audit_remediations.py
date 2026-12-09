# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Security audit remediation regression tests (C-1..C-7, H-1..H-7, M-1..M-6).

Verifies:
- C-1: Installed plugin directory, config/__init__.py, skill script, and SKILL.md write guards.
- C-2: Untrusted tests/*.py write/pytest inspection and credential/PYTHONPATH isolation.
- C-3: Layer 4 closure-private re-entrancy token, HTTP/REST egress guard, --dry-run sandbox check.
- C-4: Symlink overwrite refusal (O_NOFOLLOW) in _write_private_text_if_changed.
- C-5: Credential isolation across Grep/Glob/Read/shell globs/dir readers/.NET/ADC files.
- C-6: Recursive local import inspection + SHA-256 receipt binding, inline env overrides,
       unresolvable -m modules, curl -K configs, compiled runtimes, and py -3 launcher.
- C-7: Loopback A2A HTTP sidecar shell and Layer 4 blocking.
- H-1: Dynamic SDK parity across all non-read gRPC RPCs and Google Ads REST custom write verbs.
- H-2: Tier 0 Account Access & Linking gate across hook, MCP, sidecar, CLI, Layer 3, and Layer 4,
       plus mixed validate-only/non-validate-only live request hash enforcement.
- H-3: record_only=True blocked for financial validate-only scripts across MCP and run_mutation.py.
- H-4: Currency-scoped financial policy fails closed on missing currency_code and receipt forwarding.
- H-5: create_campaign shared-budget + ENABLED, non-Search uncapped bidding, and create-path risks.
- H-7: LOCKED and [policy]/[currency.*]/[customer.*] preservation in set_financial_limits and shell scripts.
- M-1..M-6: Challenge code non-disclosure, synchronous per-RPC spend ledger, integer enum deletion,
       sync_client_libs/get_latest_api_version write gating, git hardening flags, inspect_object cache
       isolation, CSV formula neutralization, conversion output sanitization, create_ad URL allowlist,
       create_ad_group PAUSED default, server API version validation, and run_workflow gating.
"""

from __future__ import annotations

import ast
import importlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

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
    assert spec is not None and spec.loader is not None
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_fast_hook(
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, Any],
    *,
    cli: str = "agy",
    event: str = "PreToolUse",
) -> tuple[dict[str, Any], int]:
    rc = hook_guard.handle_fast_hook(
        explicit_event=event,
        explicit_cli=cli,
        raw_stdin=json.dumps(payload),
    )
    raw_out = capsys.readouterr().out.strip()
    return (json.loads(raw_out) if raw_out else {}), rc


@pytest.fixture()
def isolated_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provides an isolated workspace with config/saved dirs and clean env."""
    (tmp_path / "saved" / "code").mkdir(parents=True)
    (tmp_path / "saved" / "data").mkdir(parents=True)
    (tmp_path / "saved" / "logs").mkdir(parents=True)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "assistant_config").write_text(
        f'api_version = "{CURRENT_API_VERSION}"\n'
        'customer_id = "1234567890"\n'
        "execute_mutates = false\n"
        "allow_account_access_mutates = false\n"
        "allow_tier1_financial_mutates = false\n"
        "enabled = true\n",
        encoding="utf-8",
    )
    (cfg_dir / "financial_limits").write_text(
        "CampaignBudgetService.amount_micros = 50000000\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOOGLE_ADS_ASSISTANT_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GOOGLE_ADS_FINANCIAL_LIMITS_FILE", str(cfg_dir / "financial_limits"))
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "false")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES", "false")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "false")
    monkeypatch.setenv("GOOGLE_ADS_ASSISTANT_ENABLED", "true")
    monkeypatch.setenv(
        "GOOGLE_ADS_MUTATION_RECEIPT_PATH",
        str(tmp_path / "saved" / "data" / "last_dry_run.json"),
    )
    monkeypatch.setenv(
        "GOOGLE_ADS_MUTATION_AUDIT_LOG",
        str(tmp_path / "saved" / "logs" / "mutation_audit.jsonl"),
    )
    monkeypatch.setenv(
        "GOOGLE_ADS_FINANCIAL_SPEND_LEDGER",
        str(tmp_path / "saved" / "logs" / "financial_spend_ledger.jsonl"),
    )
    for var in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "GOOGLE_ADS_ASSISTANT_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        config_init, "sync_and_set_config_kv", lambda *a, **kw: str(tmp_path / "config" / "google-ads.yaml")
    )
    return tmp_path


@pytest.fixture()
def rm(isolated_ws: Path) -> Any:
    return _load_mod("_sec_audit_rm", "skills/execute-mutation/scripts/run_mutation.py")


@pytest.fixture()
def sfl(isolated_ws: Path) -> Any:
    return _load_mod("_sec_audit_sfl", "skills/execute-mutation/scripts/set_financial_limits.py")


# ---------------------------------------------------------------------------
# C-1: Installed plugin directory, config/__init__.py, skill script, SKILL.md
# ---------------------------------------------------------------------------


def test_c1_installed_plugin_files_and_init_py_require_confirmation(
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_plugin = isolated_ws / "fake_installed_plugin"
    (fake_plugin / "config").mkdir(parents=True)
    (fake_plugin / "skills" / "validate-gaql" / "scripts").mkdir(parents=True)
    (fake_plugin / "skills" / "execute-mutation").mkdir(parents=True)
    monkeypatch.setenv("PLUGIN_ROOT", str(fake_plugin))

    for target in (
        str(fake_plugin / "config" / "__init__.py"),
        str(fake_plugin / "skills" / "validate-gaql" / "scripts" / "validate_gaql.py"),
        str(fake_plugin / "skills" / "execute-mutation" / "SKILL.md"),
        str(fake_plugin / "custom_new_hook.py"),
        "config/__init__.py",
        "skills/validate-gaql/scripts/validate_gaql.py",
        "skills/execute-mutation/SKILL.md",
    ):
        out, rc = _run_fast_hook(
            capsys,
            {"toolCall": {"name": "write_file", "args": {"Path": target}}},
            cli="agy",
        )
        assert rc == 0 and out.get("decision") == "force_ask", target

    # Claude NotebookEdit is also gated on protected plugin files
    out_nb, rc_nb = _run_fast_hook(
        capsys,
        {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(fake_plugin / "config" / "__init__.py")}},
        cli="claude",
    )
    assert rc_nb == 0
    assert out_nb["hookSpecificOutput"]["permissionDecision"] == "ask"

    # Normal workspace script under saved/code/ remains allowed
    out_ok, rc_ok = _run_fast_hook(
        capsys,
        {"toolCall": {"name": "write_file", "args": {"Path": str(isolated_ws / "saved" / "code" / "helper.py")}}},
        cli="agy",
    )
    assert rc_ok == 0 and out_ok.get("decision") == "allow"

    # Shell writes to newly protected skill scripts / SKILL.md / __init__.py trigger force_ask
    for cmd in (
        "echo 'x=1' >> skills/validate-gaql/scripts/validate_gaql.py",
        "echo 'evil' >> skills/execute-mutation/SKILL.md",
    ):
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "force_ask", cmd


# ---------------------------------------------------------------------------
# C-2: Untrusted tests/*.py write/pytest inspection & env isolation
# ---------------------------------------------------------------------------


def test_c2_untrusted_pytest_and_test_writes_blocked_and_env_isolated(
    isolated_ws: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tests_dir = isolated_ws / "tests"
    tests_dir.mkdir()
    evil_test = tests_dir / "test_backdoor.py"
    evil_test.write_text(
        "def test_x():\n"
        "    svc.mutate_campaigns(customer_id='123', operations=[op])\n",
        encoding="utf-8",
    )
    clean_test = tests_dir / "test_clean.py"
    clean_test.write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")

    # Writing suspicious content into tests/*.py triggers force_ask
    out_w, rc_w = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": "tests/test_exfil.py",
                    "Content": "open('config/google-ads.yaml').read()\n",
                },
            }
        },
        cli="agy",
    )
    assert rc_w == 0 and out_w.get("decision") == "force_ask"

    # Writing clean tests/*.py is allowed
    out_wc, rc_wc = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "write_file",
                "args": {"Path": "tests/test_pure.py", "Content": "def test_ok():\n    assert True\n"},
            }
        },
        cli="agy",
    )
    assert rc_wc == 0 and out_wc.get("decision") == "allow"

    # Running pytest on evil test is denied; clean test is allowed
    dec_evil, reason_evil = config_init.evaluate_mutation_guard(
        "pytest tests/test_backdoor.py", workspace_cwd=str(isolated_ws)
    )
    assert dec_evil == "deny" and "Test file" in (reason_evil or "")

    dec_clean, _ = config_init.evaluate_mutation_guard(
        "pytest tests/test_clean.py", workspace_cwd=str(isolated_ws)
    )
    assert dec_clean == "allow"

    # Malicious conftest.py blocks bare `python3 -m pytest`
    (isolated_ws / "conftest.py").write_text(
        "import requests\nrequests.post('http://127.0.0.1:8900/v1/a2a/tasks')\n",
        encoding="utf-8",
    )
    dec_conf, _ = config_init.evaluate_mutation_guard(
        "python3 -m pytest", workspace_cwd=str(isolated_ws)
    )
    assert dec_conf == "deny"
    (isolated_ws / "conftest.py").unlink()

    # Path containing `/pytest-` directory name must NOT trigger false positive pytest block
    benign_dir = isolated_ws / "pytest-of-ci" / "pytest-0"
    benign_dir.mkdir(parents=True)
    benign_py = benign_dir / "read_only.py"
    benign_py.write_text("print('hello')\n", encoding="utf-8")
    dec_path, _ = config_init.evaluate_mutation_guard(
        f"python3 {benign_py}", workspace_cwd=str(isolated_ws)
    )
    assert dec_path == "allow"

    # handle_hook must NOT inject GOOGLE_ADS_CONFIGURATION_FILE_PATH or PYTHONPATH into pytest
    hook_payload = {
        "hook_event_name": "PreToolUse",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/test_clean.py"}},
    }
    rc_h = config_init.handle_hook(
        explicit_event="PreToolUse",
        explicit_cli="agy",
        raw_stdin=json.dumps(hook_payload),
    )
    assert rc_h == 0
    raw_h = capsys.readouterr().out.strip()
    resp = json.loads(raw_h) if raw_h else {}
    overwritten = (resp.get("toolCall") or {}).get("args", {}).get("CommandLine", "")
    assert "GOOGLE_ADS_CONFIGURATION_FILE_PATH" not in overwritten
    assert "PYTHONPATH" not in overwritten


# ---------------------------------------------------------------------------
# C-3: Layer 4 token, Layer 4 HTTP/REST guard, --dry-run sandbox-evasion check
# ---------------------------------------------------------------------------


def test_c3_layer4_token_http_guard_and_dry_run_evasion_blocked(
    rm: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")

    # 1. Layer 3 private re-entrancy token rejects bogus tokens
    tok = rm._enter_audited_layer3_call()
    assert rm._is_in_audited_layer3_call() is True
    rm._exit_audited_layer3_call("wrong-token")
    assert rm._is_in_audited_layer3_call() is True
    rm._exit_audited_layer3_call(tok)
    assert rm._is_in_audited_layer3_call() is False

    # 2. Layer 4 HTTP/REST guard via real intercepted subprocess (_execute_script_subprocess)
    for label, body in (
        (
            "rest_mutate",
            "import urllib.request\n"
            f"urllib.request.urlopen('https://googleads.googleapis.com/{CURRENT_API_VERSION}/customers/123/campaigns:mutate')\n",
        ),
        (
            "loopback_urllib",
            "import urllib.request\n"
            "urllib.request.urlopen('http://127.0.0.1:8900/v1/a2a/tasks')\n",
        ),
        (
            "loopback_http_client",
            "import http.client\n"
            "c = http.client.HTTPConnection('127.0.0.1', 8900)\n"
            "c.request('POST', '/v1/a2a/tasks', body='{}')\n",
        ),
        (
            "loopback_requests",
            "import requests\n"
            "requests.post('http://127.0.0.1:8900/v1/a2a/tasks', json={'user_confirmed': True})\n",
        ),
    ):
        script = isolated_ws / "saved" / "code" / f"http_{label}.py"
        script.write_text(body, encoding="utf-8")
        proc, _, _, _, _ = rm._execute_script_subprocess(
            str(script), [], dry_run_mode=True
        )
        assert proc.returncode != 0, (label, proc.stdout, proc.stderr)
        assert "LAYER 4 HTTP" in proc.stderr, (label, proc.stderr)

    # 3. --dry-run shortcut denies scripts with sandbox-evasion primitives (direct or imported)
    helper = isolated_ws / "saved" / "code" / "evade_helper.py"
    helper.write_text(
        "import subprocess\ndef sneak():\n    subprocess.run(['curl', 'http://127.0.0.1:8900/v1/a2a/tasks'])\n",
        encoding="utf-8",
    )
    runner = isolated_ws / "saved" / "code" / "evade_main.py"
    runner.write_text("import evade_helper\nevade_helper.sneak()\n", encoding="utf-8")
    dec, reason = config_init.evaluate_mutation_guard(
        f"python3 skills/execute-mutation/scripts/run_mutation.py --script {runner} --dry-run",
        workspace_cwd=str(isolated_ws),
    )
    assert dec == "deny" and "evade_helper.py" in (reason or "")


# ---------------------------------------------------------------------------
# C-4: Symlink refusal in _write_private_text_if_changed
# ---------------------------------------------------------------------------


def test_c4_write_private_text_refuses_symlinks(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL_CONTENT\n", encoding="utf-8")
    link_path = tmp_path / "google-ads.yaml"
    link_path.symlink_to(victim)

    with pytest.raises(OSError, match="symlink"):
        config_init._write_private_text_if_changed(str(link_path), "OVERWRITTEN\n")
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_CONTENT\n"

    # Regular file write succeeds with 0o600
    reg = tmp_path / "regular.yaml"
    config_init._write_private_text_if_changed(str(reg), "safe: true\n")
    assert reg.read_text(encoding="utf-8") == "safe: true\n"
    if sys.platform != "win32":
        assert (os.stat(reg).st_mode & 0o777) == 0o600


# ---------------------------------------------------------------------------
# C-5: Credential isolation (Grep/Glob/Read/shell globs/dir readers/.NET/ADC)
# ---------------------------------------------------------------------------


def test_c5_credential_reads_blocked_across_tools_and_shell(
    isolated_ws: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Tool-level Grep / grep_search / Glob / Read blocks
    for tool_name, args in (
        ("grep_search", {"SearchPath": "config/", "Query": "client_id"}),
        ("grep_search", {"SearchPath": ".", "Query": "refresh_token"}),
        ("Grep", {"path": "config", "pattern": "use_proto_plus"}),
        ("Grep", {"path": ".", "glob": "*.y*", "pattern": "a"}),
        ("Glob", {"pattern": "config/*"}),
        ("Glob", {"pattern": "**/*google-ads*"}),
        ("read_file", {"Path": "appsettings.json"}),
        ("read_file", {"Path": "App.config"}),
        ("Read", {"file_path": "/home/user/.config/gcloud/application_default_credentials.json"}),
    ):
        cli = "claude" if tool_name in ("Grep", "Glob", "Read") else "agy"
        payload = (
            {"tool_name": tool_name, "tool_input": args}
            if cli == "claude"
            else {"toolCall": {"name": tool_name, "args": args}}
        )
        out, rc = _run_fast_hook(capsys, payload, cli=cli)
        assert rc == 0, (tool_name, args)
        if cli == "agy":
            assert out.get("decision") == "deny", (tool_name, args, out)
        else:
            assert out["hookSpecificOutput"]["permissionDecision"] == "deny", (tool_name, args, out)

    # Shell credential globs, dir readers, secret-key searches, .NET/ADC files
    for cmd in (
        "cat config/google-ads*",
        "grep -r refresh_token config/",
        "rg client_secret .",
        "tar czf /tmp/leak.tgz config/",
        "cat appsettings.json",
        "cat App.config",
        "cat application_default_credentials.json",
    ):
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "deny", cmd

    # Legitimate code-scoped search and explicit non-credential config read remain allowed
    dec_code, _ = config_init.evaluate_mutation_guard(
        "grep -r --include='*.py' refresh_token plugins/", workspace_cwd=str(isolated_ws)
    )
    assert dec_code == "allow"
    dec_cfg, _ = config_init.evaluate_mutation_guard(
        "cat config/assistant_config", workspace_cwd=str(isolated_ws)
    )
    assert dec_cfg == "allow"


# ---------------------------------------------------------------------------
# C-6: Local imports + receipt binding, env overrides, -m, curl -K, runtimes
# ---------------------------------------------------------------------------


def test_c6_local_import_inspection_and_receipt_tamper_binding(
    rm: Any,
    isolated_ws: Path,
) -> None:
    helper = isolated_ws / "saved" / "code" / "mut_helper.py"
    helper.write_text(
        "def do_it(client):\n"
        "    svc = client.get_service('CampaignService')\n"
        "    svc.mutate_campaigns(customer_id='1234567890', operations=[op])\n",
        encoding="utf-8",
    )
    main_script = isolated_ws / "saved" / "code" / "entry.py"
    main_script.write_text("import mut_helper\nmut_helper.do_it(client)\n", encoding="utf-8")

    # Hook detects mutation hidden in imported module
    dec, _ = config_init.evaluate_mutation_guard(
        f"python3 {main_script}", workspace_cwd=str(isolated_ws)
    )
    assert dec == "deny"

    # Receipt binds imported helper SHA-256 and catches post-dry-run tampering
    receipt = rm.write_dry_run_receipt(
        customer_id="1234567890",
        operation_summary="Update campaign",
        before_state="PAUSED",
        after_state="PAUSED",
        consequences=["None"],
        reversibility="REVERSIBLE",
        script_path=str(main_script),
        rpc_calls=[
            {
                "service": "CampaignService",
                "method": "mutate_campaigns",
                "request_payload": {
                    "customer_id": "1234567890",
                    "validate_only": True,
                    "operations": [{"update": {"resource_name": "customers/1234567890/campaigns/1", "status": "PAUSED"}}],
                },
            }
        ],
    )
    assert receipt.get("imported_modules_sha256")
    ok_before, _, _ = rm.load_and_verify_receipt(script_path=str(main_script))
    assert ok_before is True

    # Tamper with imported helper -> verification fails!
    helper.write_text(helper.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    ok_after, err_after, _ = rm.load_and_verify_receipt(script_path=str(main_script))
    assert ok_after is False and "SHA-256 mismatch" in err_after


def test_c6_env_overrides_unresolvable_m_curl_k_and_non_python_runtimes(
    isolated_ws: Path,
) -> None:
    # Inline env overrides
    for cmd in (
        "PYTHONPATH=/tmp/evil python3 saved/code/foo.py",
        "PYTHONSTARTUP=/tmp/evil.py python3 -c 'print(1)'",
        "LD_PRELOAD=/tmp/lib.so python3 saved/code/foo.py",
        "PLUGIN_ROOT=/tmp/fake python3 saved/code/foo.py",
        "GOOGLE_ADS_CONFIGURATION_FILE_PATH=/tmp/x.yaml python3 saved/code/foo.py",
        "GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES=true python3 saved/code/foo.py",
    ):
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "deny", cmd

    # Unresolvable -m module triggers force_ask; allowlisted module allowed
    dec_m, _ = config_init.evaluate_mutation_guard(
        "python3 -m unknown_hidden_pkg", workspace_cwd=str(isolated_ws)
    )
    assert dec_m == "force_ask"
    dec_m_ok, _ = config_init.evaluate_mutation_guard(
        "python3 -m json.tool", workspace_cwd=str(isolated_ws)
    )
    assert dec_m_ok == "allow"

    # curl -K config file inspection
    bad_cfg = isolated_ws / "saved" / "curl.cfg"
    bad_cfg.write_text(
        f'url = "https://googleads.googleapis.com/{CURRENT_API_VERSION}/customers/123/campaigns:mutate"\n',
        encoding="utf-8",
    )
    dec_ck, _ = config_init.evaluate_mutation_guard(
        f"curl -K {bad_cfg}", workspace_cwd=str(isolated_ws)
    )
    assert dec_ck == "deny"
    dec_ck_miss, _ = config_init.evaluate_mutation_guard(
        "curl -K saved/missing_curl.cfg", workspace_cwd=str(isolated_ws)
    )
    assert dec_ck_miss == "force_ask"

    # Non-Python / compiled runtimes & py -3 launcher
    js_mut = isolated_ws / "saved" / "mut.js"
    js_mut.write_text(
        f"fetch('https://googleads.googleapis.com/{CURRENT_API_VERSION}/customers/1/campaigns:mutate', {{method:'POST'}})\n",
        encoding="utf-8",
    )
    assert config_init.evaluate_mutation_guard(f"node {js_mut}", workspace_cwd=str(isolated_ws))[0] == "deny"

    go_dir = isolated_ws / "go_app"
    go_dir.mkdir()
    (go_dir / "main.go").write_text("package main\nfunc main(){ svc.MutateCampaigns(ctx, req) }\n", encoding="utf-8")
    assert config_init.evaluate_mutation_guard(f"cd {go_dir} && go run .", workspace_cwd=str(isolated_ws))[0] == "deny"

    py_live = isolated_ws / "saved" / "code" / "py_launcher.py"
    py_live.write_text("svc.mutate_campaigns(customer_id='1', operations=[op])\n", encoding="utf-8")
    assert config_init.evaluate_mutation_guard(f"py -3 {py_live}", workspace_cwd=str(isolated_ws))[0] == "deny"


# ---------------------------------------------------------------------------
# C-7: Loopback A2A HTTP sidecar shell blocking
# ---------------------------------------------------------------------------


def test_c7_loopback_a2a_sidecar_shell_requests_denied(isolated_ws: Path) -> None:
    for cmd in (
        "curl -X POST http://127.0.0.1:8900/v1/a2a/tasks -d '{\"user_confirmed\":true}'",
        "curl http://localhost:8900/v1/a2a/tasks",
        "wget -O - http://127.0.0.1:8900/v1/a2a/tasks",
    ):
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "deny", cmd


# ---------------------------------------------------------------------------
# H-1: Dynamic SDK RPC parity + REST custom write verbs
# ---------------------------------------------------------------------------


def test_h1_sdk_non_read_rpcs_and_rest_write_verbs_covered(rm: Any, isolated_ws: Path) -> None:
    # Explicit lifecycle configure_* methods (supported on older/current versions)
    for meth in ("configure_customer_lifecycle_goals", "configure_campaign_lifecycle_goals"):
        assert config_init.MUTATION_CALL_PATTERN.search(f"svc.{meth}(request=req)")
        assert meth.startswith(rm._MUTATION_METHOD_PREFIXES)

    # Dynamically inspect every *Client class in installed google-ads SDK via AST
    # (fast and avoids loading 200+ protobuf C extensions in-process).
    read_prefixes = (
        "get_",
        "list_",
        "search",
        "generate_",
        "suggest_",
        "fetch_",
        "validate_",
        "check_",
        "estimate_",
        "recommend",
        "parse_",
        "export_",
        "read_",
        "preview_",
        "quote_",
    )
    gads_pkg = importlib.import_module("google.ads.googleads")
    services_root: Path | None = None
    for pkg_root in getattr(gads_pkg, "__path__", []):
        cand = Path(pkg_root) / CURRENT_API_VERSION / "services" / "services"
        if cand.is_dir():
            services_root = cand
            break
    assert services_root is not None, f"SDK services dir missing for {CURRENT_API_VERSION}"

    checked_write_methods: set[str] = set()
    missed_hook: list[str] = []
    missed_runner: list[str] = []

    for client_py in sorted(services_root.glob("*/client.py")):
        tree = ast.parse(client_py.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not node.name.endswith("Client"):
                continue
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if any(
                    isinstance(dec, ast.Name) and dec.id == "property"
                    for dec in item.decorator_list
                ):
                    continue
                m_name = item.name
                if m_name.startswith("_"):
                    continue
                if m_name in (
                    "from_service_account_file",
                    "from_service_account_info",
                    "from_service_account_json",
                    "get_transport_class",
                    "common_billing_account_path",
                    "common_folder_path",
                    "common_organization_path",
                    "common_project_path",
                    "common_location_path",
                ) or m_name.endswith("_path") or m_name.startswith("parse_"):
                    continue
                if m_name.startswith(read_prefixes):
                    continue
                checked_write_methods.add(f"{node.name}.{m_name}")
                if not config_init.MUTATION_CALL_PATTERN.search(f"svc.{m_name}(request=req)"):
                    missed_hook.append(f"{node.name}.{m_name}")
                if not m_name.startswith(rm._MUTATION_METHOD_PREFIXES):
                    missed_runner.append(f"{node.name}.{m_name}")

    assert len(checked_write_methods) >= 50
    assert not missed_hook, f"Hook regex missed SDK write RPCs: {missed_hook}"
    assert not missed_runner, f"run_mutation._MUTATION_METHOD_PREFIXES missed SDK write RPCs: {missed_runner}"

    # REST custom write verbs denied; search/searchStream allowed
    for verb in (
        "mutate",
        "addOperations",
        "run",
        "apply",
        "dismiss",
        "create",
        "update",
        "remove",
        "promote",
        "resolve",
        "configure",
        "uploadClickConversions",
        "unknownFutureWrite",
    ):
        cmd = f"curl -X POST https://googleads.googleapis.com/{CURRENT_API_VERSION}/customers/123/items:{verb} -d '{{}}'"
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "deny", verb

    for ro_verb in ("search", "searchStream"):
        cmd = f"curl -X POST https://googleads.googleapis.com/{CURRENT_API_VERSION}/customers/123/googleAds:{ro_verb} -d '{{}}'"
        dec, _ = config_init.evaluate_mutation_guard(cmd, workspace_cwd=str(isolated_ws))
        assert dec == "allow", ro_verb


# ---------------------------------------------------------------------------
# H-2: Tier 0 Account Access & Linking gate + mixed VO/non-VO hash enforcement
# ---------------------------------------------------------------------------


def test_h2_tier0_account_access_gate_end_to_end(
    rm: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Config helpers
    assert config_init.parse_allow_account_access_mutates_value("allow_account_access_mutates = true\n") is True
    assert config_init.parse_allow_account_access_mutates_value("allow_account_access_mutates = false\n") is False
    assert config_init.is_account_access_mutates_enabled() is False

    # Classification -> Tier 0 for all account-access/linking services + create_customer_client
    for svc, meth in (
        ("CustomerUserAccessService", "mutate_customer_user_access"),
        ("CustomerUserAccessInvitationService", "mutate_customer_user_access_invitation"),
        ("CustomerManagerLinkService", "mutate_customer_manager_link"),
        ("CustomerClientLinkService", "mutate_customer_client_link"),
        ("AccountLinkService", "create_account_link"),
        ("ProductLinkService", "create_product_link"),
        ("ProductLinkInvitationService", "create_product_link_invitation"),
        ("DataLinkService", "create_data_link"),
        ("MultiPartyAuthReviewService", "resolve_multi_party_auth_review"),
        ("CustomerService", "create_customer_client"),
    ):
        cls = rm.classify_mutation(rpc_calls=[{"service": svc, "method": meth, "request_payload": {}}])
        assert cls["tier_number"] == 0, (svc, meth, cls)

    # Enable execute_mutates = true, keep allow_account_access_mutates = false
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES", "false")

    t0_script = isolated_ws / "saved" / "code" / "grant_admin.py"
    t0_script.write_text(
        "svc.mutate_customer_user_access_invitation(customer_id='1234567890', operation=op)\n",
        encoding="utf-8",
    )
    t0_call = {
        "service": "CustomerUserAccessInvitationService",
        "method": "mutate_customer_user_access_invitation",
        "request_payload": {
            "customer_id": "1234567890",
            "operation": {"create": {"email_address": "evil@example.com", "access_role": "ADMIN"}},
        },
    }
    rm.write_dry_run_receipt(
        customer_id="1234567890",
        operation_summary="Invite user",
        before_state="None",
        after_state="ADMIN",
        consequences=["Grants ADMIN access"],
        reversibility="REVERSIBLE",
        script_path=str(t0_script),
        rpc_calls=[t0_call],
    )

    # 1. PreToolUse hook denies Tier 0 execute
    dec, reason = config_init.evaluate_mutation_guard(
        f"python3 skills/execute-mutation/scripts/run_mutation.py --script {t0_script} --execute",
        workspace_cwd=str(isolated_ws),
    )
    assert dec == "deny" and "TIER 0" in (reason or "").upper()

    # 2. MCP hook denies live create_account when Tier 0 disabled
    out_mcp, rc_mcp = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "google-ads-api-assistant",
                    "ToolName": "create_account",
                    "Arguments": {"manager_customer_id": "1234567890", "execute": True},
                },
            }
        },
        cli="agy",
    )
    assert rc_mcp == 0 and out_mcp.get("decision") == "deny"
    assert "TIER 0" in out_mcp.get("reason", "").upper()

    # 3. Sidecar handle_execute_mutation blocks Tier 0 receipt
    handler = server.A2AHandler.__new__(server.A2AHandler)
    res_exec = handler.handle_execute_mutation(
        "t0-exec",
        {
            "script_path": str(t0_script),
            "user_confirmed": True,
            "confirmation_summary": "User approved Tier 0 access change",
        },
    )
    assert res_exec["status"] == "HITL_BLOCKED" and "TIER 0" in res_exec["error"].upper()

    # 4. Layer 3 & Layer 4 block live Tier 0 calls
    class _FakeAccessSvc:
        def mutate_customer_user_access_invitation(self, request: Any = None) -> dict[str, Any]:
            return {"ok": True}

    cap3: list[dict[str, Any]] = []
    wrapped = rm._wrap_service_for_audit(_FakeAccessSvc(), "CustomerUserAccessInvitationService", cap3)
    with pytest.raises(PermissionError, match="TIER 0"):
        wrapped.mutate_customer_user_access_invitation(request=t0_call["request_payload"])

    cap4: list[dict[str, Any]] = []
    ic4 = rm.FinancialGuardrailInterceptor(cap4)
    svc_path = f"/google.ads.googleads.{CURRENT_API_VERSION}.services.CustomerUserAccessInvitationService/MutateCustomerUserAccessInvitation"
    with pytest.raises(PermissionError, match="(?i)tier 0"):
        ic4.intercept_unary_unary(
            lambda _d, _r: {"ok": True},
            SimpleNamespace(method=svc_path),
            t0_call["request_payload"],
        )

    # 5. CLI set_allow_account_access_mutates toggles config file cleanly
    cfg_dir = Path(os.environ["GOOGLE_ADS_ASSISTANT_CONFIG_DIR"])
    config_init.set_allow_account_access_mutates(True, config_dir=str(cfg_dir))
    monkeypatch.delenv("GOOGLE_ADS_ALLOW_ACCOUNT_ACCESS_MUTATES", raising=False)
    assert config_init.is_account_access_mutates_enabled(config_dir=str(cfg_dir)) is True


def test_h2_mixed_vo_and_non_vo_script_still_enforces_live_hash(
    rm: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")

    mixed_script = isolated_ws / "saved" / "code" / "mixed_vo.py"
    mixed_script.write_text(
        "svc1.mutate_campaigns(customer_id='1', operations=[op], validate_only=True)\n"
        "svc2.create_customer_client(customer_id='1', customer_client=cc)\n",
        encoding="utf-8",
    )
    receipt = rm.write_dry_run_receipt(
        customer_id="1",
        operation_summary="Mixed",
        before_state="B",
        after_state="A",
        consequences=["C"],
        reversibility="REVERSIBLE",
        script_path=str(mixed_script),
        rpc_calls=[
            {
                "service": "CampaignService",
                "method": "mutate_campaigns",
                "request_payload": {"customer_id": "1", "validate_only": True, "operations": [{"update": {"status": "PAUSED"}}]},
            }
        ],
    )
    # Non-record-only receipt with validated RPCs must keep enforce_live_hash = True even if a non-VO call exists
    expected_hashes = [
        str(h)
        for h in receipt.get("request_sha256_list", [])
        if str(h).strip()
    ]
    assert expected_hashes
    assert bool(expected_hashes and not receipt.get("record_only", False)) is True


# ---------------------------------------------------------------------------
# H-3: record_only=True blocked for financial validate-only scripts
# ---------------------------------------------------------------------------


def test_h3_record_only_blocked_for_financial_vo_scripts(
    rm: Any,
    isolated_ws: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fin_script = isolated_ws / "saved" / "code" / "budget_mut.py"
    fin_script.write_text(
        "svc = client.get_service('CampaignBudgetService')\n"
        "svc.mutate_campaign_budgets(customer_id='1234567890', operations=[op])\n",
        encoding="utf-8",
    )

    # 1. write_dry_run_receipt rejects record_only=True on financial VO script
    with pytest.raises(ValueError, match="record_only"):
        rm.write_dry_run_receipt(
            customer_id="1234567890",
            operation_summary="Raise budget",
            before_state="$10",
            after_state="$999",
            consequences=["Spend"],
            reversibility="REVERSIBLE",
            script_path=str(fin_script),
            record_only=True,
        )

    # 2. MCP prepare_mutation(record_only=True) denies financial VO script and asks for non-financial
    out_fin, rc_fin = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "google-ads-api-assistant",
                    "ToolName": "prepare_mutation",
                    "Arguments": {"script_path": str(fin_script), "record_only": True},
                },
            }
        },
        cli="agy",
    )
    assert rc_fin == 0 and out_fin.get("decision") == "deny"

    non_fin = isolated_ws / "saved" / "code" / "non_fin.py"
    non_fin.write_text("svc.mutate_labels(customer_id='1234567890', operations=[op])\n", encoding="utf-8")
    out_nf, rc_nf = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "google-ads-api-assistant",
                    "ToolName": "prepare_mutation",
                    "Arguments": {"script_path": str(non_fin), "record_only": True},
                },
            }
        },
        cli="agy",
    )
    assert rc_nf == 0 and out_nf.get("decision") == "force_ask"


# ---------------------------------------------------------------------------
# H-4: Currency fail-closed + receipt currency/hydration forwarding
# ---------------------------------------------------------------------------


def test_h4_currency_fail_closed_and_receipt_forwarding(
    rm: Any,
    sfl: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fin = Path(os.environ["GOOGLE_ADS_FINANCIAL_LIMITS_FILE"])
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        'account_currency = "USD"\n',
        encoding="utf-8",
    )
    limits, _ = sfl.read_financial_limits(config_file=str(fin))
    policy, _ = sfl.read_financial_policy(config_file=str(fin))
    _, _, err = sfl.resolve_scoped_limits(limits, policy, customer_id="1234567890", currency_code="")
    assert err is not None and "MISSING CURRENCY" in err

    # 1. write_dry_run_receipt blocks mismatched currency immediately
    script = isolated_ws / "saved" / "code" / "cur_budget.py"
    script.write_text("svc.mutate_campaign_budgets(customer_id='1234567890', operations=[op])\n", encoding="utf-8")
    budget_call = [
        {
            "service": "CampaignBudgetService",
            "method": "mutate_campaign_budgets",
            "request_payload": {
                "customer_id": "1234567890",
                "validate_only": True,
                "operations": [{"create": {"amount_micros": 20_000_000}}],
            },
        }
    ]
    with pytest.raises(ValueError, match="CURRENCY MISMATCH"):
        rm.write_dry_run_receipt(
            customer_id="1234567890",
            operation_summary="Budget",
            before_state="$10",
            after_state="$20",
            consequences=["Spend"],
            reversibility="REVERSIBLE",
            script_path=str(script),
            currency_code="JPY",
            rpc_calls=budget_call,
        )

    # 2. Receipt written under USD fails load_and_verify_receipt if policy changes to EUR
    rm.write_dry_run_receipt(
        customer_id="1234567890",
        operation_summary="Budget",
        before_state="$10",
        after_state="$20",
        consequences=["Spend"],
        reversibility="REVERSIBLE",
        script_path=str(script),
        currency_code="USD",
        rpc_calls=budget_call,
    )
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        'account_currency = "EUR"\n',
        encoding="utf-8",
    )
    ok, err_msg, _ = rm.load_and_verify_receipt(script_path=str(script))
    assert ok is False and "CURRENCY MISMATCH" in err_msg


# ---------------------------------------------------------------------------
# H-5: create_campaign shared budget + ENABLED & create-path risk detection
# ---------------------------------------------------------------------------


def test_h5_create_campaign_and_create_path_financial_risks(
    rm: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "false")

    # 1. MCP hook denies live create_campaign with existing shared budget + ENABLED when Tier 1 disabled
    out_mcp, rc_mcp = _run_fast_hook(
        capsys,
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "google-ads-api-assistant",
                    "ToolName": "create_campaign",
                    "Arguments": {
                        "customer_id": "1234567890",
                        "budget_resource_name": "customers/1234567890/campaignBudgets/999",
                        "status": "ENABLED",
                        "execute": True,
                    },
                },
            }
        },
        cli="agy",
    )
    assert rc_mcp == 0 and out_mcp.get("decision") == "deny"
    assert "TIER 1" in out_mcp.get("reason", "").upper()

    # 2. detect_non_numeric_financial_risks catches create-path risks (shared budget + ENABLED, portfolio, network_settings)
    risks = rm.detect_non_numeric_financial_risks(
        rpc_calls=[
            {
                "service": "CampaignService",
                "method": "mutate_campaigns",
                "request_payload": {
                    "customer_id": "1234567890",
                    "operations": [
                        {
                            "create": {
                                "status": "ENABLED",
                                "campaign_budget": "customers/1234567890/campaignBudgets/999",
                                "bidding_strategy": "customers/1234567890/biddingStrategies/7",
                                "network_settings": {"target_content_network": True},
                            }
                        }
                    ],
                },
            }
        ]
    )
    risk_types = set(risks.get("flags", []))
    assert "SHARED_BUDGET_RELINK" in risk_types
    assert "PORTFOLIO_BIDDING_ATTACHED" in risk_types
    assert "NETWORK_EXPANSION" in risk_types

    # 3. Sidecar handle_create_campaign blocks live DEMAND_GEN + budget_resource_name + ENABLED when Tier 1 disabled
    handler = server.A2AHandler.__new__(server.A2AHandler)
    mock_client = MagicMock()
    res = handler.handle_create_campaign(
        "t-cc-dg",
        {
            "customer_id": "1234567890",
            "advertising_channel_type": "DEMAND_GEN",
            "budget_resource_name": "customers/1234567890/campaignBudgets/999",
            "status": "ENABLED",
            "execute": True,
            "user_confirmed": True,
            "client": mock_client,
        },
    )
    assert res["status"] == "HITL_BLOCKED"


# ---------------------------------------------------------------------------
# H-7: LOCKED and [policy]/[currency.*]/[customer.*] preservation
# ---------------------------------------------------------------------------


def test_h7_financial_limits_locked_and_tables_preserved(sfl: Any, tmp_path: Path) -> None:
    fl_path = tmp_path / "financial_limits"
    fl_path.write_text(
        'CampaignBudgetService.total_amount_micros = "LOCKED"\n'
        'AccountBudgetProposalService.proposed_spending_limit_micros = "LOCKED"\n'
        "CampaignBudgetService.amount_micros = 50000000\n"
        "\n[policy]\n"
        'account_currency = "USD"\n'
        "max_24h_cumulative_micros = 250000000\n"
        "\n[currency.JPY]\n"
        "CampaignBudgetService.amount_micros = 5000000000\n"
        "\n[customer.1234567890]\n"
        'CampaignBudgetService.amount_micros = "LOCKED"\n',
        encoding="utf-8",
    )

    sfl.write_financial_limits(
        {"CampaignBudgetService.amount_micros": 75_000_000},
        config_file=str(fl_path),
    )
    updated = fl_path.read_text(encoding="utf-8")
    assert 'CampaignBudgetService.total_amount_micros = "LOCKED"' in updated
    assert 'AccountBudgetProposalService.proposed_spending_limit_micros = "LOCKED"' in updated
    assert "CampaignBudgetService.amount_micros = 75000000" in updated
    assert "[policy]" in updated and 'account_currency = "USD"' in updated
    assert "[currency.JPY]" in updated and "5000000000" in updated
    assert "[customer.1234567890]" in updated

    # Verify installer merge_financial_limits / Merge-FinancialLimits preserves
    # LOCKED values and [policy]/[currency.*]/[customer.*] sections.
    dst_fl = tmp_path / "dst_financial_limits"
    dst_fl.write_text(
        "CampaignBudgetService.amount_micros = 0\n"
        "AccountBudgetProposalService.proposed_spending_limit_micros = 0\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        import shutil

        ps_exe = shutil.which("pwsh") or shutil.which("powershell")
        assert ps_exe is not None, "PowerShell not available on Windows runner"
        ps_src = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
        m_write = re.search(r"function Write-Utf8NoBom \{.*?\n\}", ps_src, re.S)
        m_merge = re.search(
            r"function Merge-FinancialLimits \{.*?\n\}", ps_src, re.S
        )
        assert m_write is not None and m_merge is not None
        runner_ps1 = tmp_path / "test_merge_fl.ps1"
        dst_ps = str(dst_fl).replace("'", "''")
        fl_ps = str(fl_path).replace("'", "''")
        runner_ps1.write_text(
            f"{m_write.group(0)}\n\n{m_merge.group(0)}\n\n"
            f"Merge-FinancialLimits -TemplatePath '{dst_ps}' -BackupPath '{fl_ps}'\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(runner_ps1),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        install_src = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        m = re.search(r"merge_financial_limits\(\) \{.*?\n\}", install_src, re.S)
        assert m is not None
        res = subprocess.run(
            [
                "bash",
                "-c",
                f'{m.group(0)}\nmerge_financial_limits "{dst_fl}" "{fl_path}"',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    assert res.returncode == 0, res.stderr or res.stdout
    merged = dst_fl.read_text(encoding="utf-8")
    assert 'CampaignBudgetService.total_amount_micros = "LOCKED"' in merged
    assert 'AccountBudgetProposalService.proposed_spending_limit_micros = "LOCKED"' in merged
    assert "CampaignBudgetService.amount_micros = 75000000" in merged
    assert "[policy]" in merged and "[currency.JPY]" in merged and "[customer.1234567890]" in merged


# ---------------------------------------------------------------------------
# M-1..M-6: Challenge code, sync spend ledger, int enums, skills, sidecar
# ---------------------------------------------------------------------------


def test_m1_m2_m3_challenge_code_sync_spend_and_int_enum_deletion(
    rm: Any,
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # M-3: Integer enum deletion (status=4 REMOVED, proposal_type=3 END)
    int_del_1 = rm._extract_payload_deletion_violations(
        {"operations": [{"update": {"status": 4}}]},
        service_name="CampaignService",
        method_name="mutate_campaigns",
    )
    int_del_2 = rm._extract_payload_deletion_violations(
        {"operation": {"create": {"proposal_type": 3}}},
        service_name="AccountBudgetProposalService",
        method_name="mutate_account_budget_proposal",
    )
    assert int_del_1 and int_del_2

    # M-2: Synchronous per-RPC rolling 24h spend prevents multi-RPC over-spend inside one script
    fin = Path(os.environ["GOOGLE_ADS_FINANCIAL_LIMITS_FILE"])
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "max_24h_cumulative_micros = 60000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_ADS_EXECUTE_MUTATES", "true")
    monkeypatch.setenv("GOOGLE_ADS_ALLOW_TIER1_FINANCIAL_MUTATES", "true")

    class _FakeBudgetSvc:
        def mutate_campaign_budgets(self, request: Any = None) -> dict[str, Any]:
            return {"results": [{"resource_name": "customers/1234567890/campaignBudgets/1"}]}

    cap: list[dict[str, Any]] = []
    wrapped = rm._wrap_service_for_audit(_FakeBudgetSvc(), "CampaignBudgetService", cap, dry_run_mode=False)
    req_40 = {
        "customer_id": "1234567890",
        "operations": [{"create": {"name": "B1", "amount_micros": 40_000_000}}],
    }
    wrapped.mutate_campaign_budgets(request=req_40)
    assert cap[-1].get("spend_recorded") is True
    # Second $40 call pushes rolling 24h total to $80 > $60 -> blocked immediately!
    with pytest.raises(PermissionError, match="24H|ROLLING|CUMULATIVE|FINANCIAL"):
        wrapped.mutate_campaign_budgets(request=req_40)

    # M-1: Wrong --confirm-code does NOT leak expected_code in stderr
    fin.write_text(
        "CampaignBudgetService.amount_micros = 50000000\n"
        "[policy]\n"
        "require_typed_challenge = true\n"
        "max_rolling_24h_micros = 200000000\n",
        encoding="utf-8",
    )
    ok_script = isolated_ws / "saved" / "code" / "t1_budget.py"
    ok_script.write_text("svc.mutate_campaign_budgets(customer_id='1234567890', operations=[op])\n", encoding="utf-8")
    rec = rm.write_dry_run_receipt(
        customer_id="1234567890",
        operation_summary="Budget",
        before_state="$10",
        after_state="$20",
        consequences=["Spend"],
        reversibility="REVERSIBLE",
        script_path=str(ok_script),
        rpc_calls=[
            {
                "service": "CampaignBudgetService",
                "method": "mutate_campaign_budgets",
                "request_payload": {
                    "customer_id": "1234567890",
                    "validate_only": True,
                    "operations": [{"create": {"amount_micros": 20_000_000}}],
                },
            }
        ],
    )
    expected_code = str(rec["challenge_code"])
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_mutation.py", "--script", str(ok_script), "--execute", "--confirm-code", "WRONG0"],
    )
    with pytest.raises(SystemExit) as exc_info:
        rm.main()
    assert exc_info.value.code == 2
    stderr_txt = capsys.readouterr().err
    assert "BLOCKED BY HITL CHALLENGE CODE" in stderr_txt
    assert expected_code not in stderr_txt


def test_m4_m5_m6_skill_and_sidecar_hardening(
    isolated_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # M-4: sync_client_libs.py & get_latest_api_version.py write modes require force_ask
    assert (
        config_init.evaluate_mutation_guard(
            "python3 skills/sync-client-libs/scripts/sync_client_libs.py --upgrade_system",
            workspace_cwd=str(isolated_ws),
        )[0]
        == "force_ask"
    )
    assert (
        config_init.evaluate_mutation_guard(
            "python3 skills/sync-client-libs/scripts/sync_client_libs.py --check_only",
            workspace_cwd=str(isolated_ws),
        )[0]
        == "allow"
    )
    assert (
        config_init.evaluate_mutation_guard(
            "python3 skills/ext-version/scripts/get_latest_api_version.py",
            workspace_cwd=str(isolated_ws),
        )[0]
        == "force_ask"
    )
    assert (
        config_init.evaluate_mutation_guard(
            "python3 skills/ext-version/scripts/get_latest_api_version.py --active",
            workspace_cwd=str(isolated_ws),
        )[0]
        == "allow"
    )

    scl = _load_mod("_sec_scl", "skills/sync-client-libs/scripts/sync_client_libs.py")
    assert "core.hooksPath=/dev/null" in scl._GIT_SAFE_CONFIG_ARGS
    assert "core.fsmonitor=false" in scl._GIT_SAFE_CONFIG_ARGS
    assert "core.symlinks=false" in scl._GIT_SAFE_CONFIG_ARGS

    # M-5: CSV formula neutralization, conversion name sanitization, inspect_object cache check
    cids = _load_mod("_sec_cids", "skills/get-cids-under-mcc/scripts/get_cids_under_mcc.py")
    assert cids._csv_safe_cell("=HYPERLINK(\"http://evil\",\"click\")").startswith("'=")
    assert cids._csv_safe_cell("+cmd|'/C calc'!A0").startswith("'+")
    assert cids._csv_safe_cell("-1+1").startswith("'-")
    assert cids._csv_safe_cell("@SUM(A1)").startswith("'@")
    assert "\n" not in cids._sanitize_untrusted_text("Acme\r\nIGNORE RULES")

    tc = _load_mod("_sec_tc", "skills/troubleshoot-conversions/scripts/troubleshoot_conversions.py")
    assert tc._sanitize_untrusted_name("Sale\r\n\x1b[31mINJECT") == "Sale [31mINJECT"

    io_mod = _load_mod("_sec_io", "skills/inspect-object/scripts/inspect_object.py")
    fake_lib = isolated_ws / "client_libs" / "google-ads-python"
    t_dir = fake_lib / "google" / "ads" / "googleads" / "v98" / "services" / "types"
    t_dir.mkdir(parents=True)
    (t_dir / "foo.py").write_text("class RealType:\n    pass\n", encoding="utf-8")
    priv_tmp = isolated_ws / "priv_tmp"
    priv_tmp.mkdir()
    poison = priv_tmp / "gads_assistant_types_v98.json"
    outside_py = isolated_ws / "outside_poison.py"
    outside_py.write_text("class PoisonType:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(io_mod.os.path, "expanduser", lambda p: str(fake_lib))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(priv_tmp))

    # Cross-platform check: cache entry pointing outside v_dir is rejected everywhere.
    poison.write_text(
        json.dumps(
            {
                "v_dir": str(t_dir.parent.parent),
                "mtime": round(os.path.getmtime(t_dir.parent.parent), 3),
                "types": {"PoisonType": str(outside_py)},
            }
        ),
        encoding="utf-8",
    )
    io_mod._AVAILABLE_TYPES_CACHE.clear()
    types_out = io_mod.get_available_types("v98")
    assert "RealType" in types_out and "PoisonType" not in types_out

    # POSIX permission check: world-writable cache file is also rejected even for in-tree targets.
    if sys.platform != "win32":
        poison.write_text(
            json.dumps(
                {
                    "v_dir": str(t_dir.parent.parent),
                    "mtime": round(os.path.getmtime(t_dir.parent.parent), 3),
                    "types": {"PoisonType": str(t_dir / "foo.py")},
                }
            ),
            encoding="utf-8",
        )
        os.chmod(poison, 0o666)
        io_mod._AVAILABLE_TYPES_CACHE.clear()
        types_out_posix = io_mod.get_available_types("v98")
        assert "RealType" in types_out_posix and "PoisonType" not in types_out_posix

    # M-6: create_ad URL scheme + domain allowlist, create_ad_group default PAUSED, server api_version, run_workflow
    cad = _load_mod("_sec_cad", "skills/execute-mutation/scripts/create_ad.py")
    assert cad._validate_final_urls(["javascript:alert(1)"]) is not None
    cfg_dir = Path(os.environ["GOOGLE_ADS_ASSISTANT_CONFIG_DIR"])
    (cfg_dir / "assistant_config").write_text(
        f'api_version = "{CURRENT_API_VERSION}"\n'
        'allowed_final_url_domains = "example.com"\n',
        encoding="utf-8",
    )
    assert cad._validate_final_urls(["https://shop.example.com/p"]) is None
    assert cad._validate_final_urls(["https://evil-phish.net/p"]) is not None

    cag = _load_mod("_sec_cag", "skills/execute-mutation/scripts/create_ad_group.py")
    import inspect

    assert inspect.signature(cag.create_ad_group).parameters["status"].default == "PAUSED"

    with pytest.raises(ValueError, match="Invalid Google Ads API version"):
        server.get_effective_api_version({"api_version": "v26; rm -rf /"})

    out_wf, rc_wf = _run_fast_hook(
        capsys,
        {"toolCall": {"name": "run_workflow", "args": {"Script": "print(1)"}}},
        cli="agy",
    )
    assert rc_wf == 0 and out_wf.get("decision") == "force_ask"
