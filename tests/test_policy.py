"""Policy: classification, gates, anti-gaming, ACL, autonomy, evidence signing."""
from __future__ import annotations

from chipchamp.evidence import build_bundle
from chipchamp.policy import (Budget, ContextACL, Diff, Evidence, FileChange,
                             PolicyEngine, classify, evaluate)


def _rtl(old="always_ff x<=a;", new="always_ff x<=b;"):
    return Diff(files=[FileChange("rtl/dma/wr.sv", "modified", old, new)])


def test_classification():
    assert classify(Diff(files=[FileChange("docs/x.md", "modified")])) == "docs"
    assert classify(_rtl()) == "rtl_functional"
    d = _rtl()
    d.declared_nfc = True
    assert classify(d) == "rtl_nfc"


def test_acl_below_model():
    acl = ContextACL(deny=["secret/**"])
    assert not acl.is_allowed("pdk/tsmc/sram.lib")
    assert not acl.is_allowed("secret/key.txt")
    assert acl.is_allowed("rtl/dma.sv")


def test_protected_paths():
    eng = PolicyEngine()
    ok, _ = eng.can_write(".chipchamp/policy.yaml")
    assert not ok
    ok, _ = eng.can_write("rtl/dma.sv")
    assert ok


def test_antigaming_detects_deletion():
    eng = PolicyEngine()
    gamed = Diff(files=[FileChange("tb/t.sv", "modified",
        old_text="assert property (@(posedge clk) a |-> b);\n if (x!==y) $fatal;",
        new_text="// removed\n // removed")])
    findings = eng.check(gamed).antigaming_findings
    kinds = {f["kind"] for f in findings}
    assert "disabled_assertion" in kinds
    assert "weakened_check" in kinds


def test_report_done_blocks_without_evidence():
    eng = PolicyEngine()
    rep = eng.validate_done(_rtl(), Evidence(jobs=[]))
    assert not rep.all_passed
    assert "lint" in rep.blocking and "smoke_sim" in rep.blocking


def test_lec_inconclusive_is_not_pass():
    class J:
        def __init__(s): s.id="J";s.kind="lec";s.status="failed";s.result={"status":"inconclusive"};s.summary=""
    rep = evaluate("rtl_nfc", Evidence(jobs=[J(),
        type("S",(),{"id":"J2","kind":"lint","status":"passed","summary":"","result":{"diagnostics":[]}})(),
        type("S",(),{"id":"J3","kind":"sim","status":"passed","summary":"","result":{}})()]))
    lec = next(g for g in rep.gates if g.name == "lec")
    assert lec.status == "fail"


def test_evidence_bundle_signed_and_tamper_evident():
    rep = evaluate("docs", Evidence(jobs=[]))
    b = build_bundle("B1", "docs", change_summary={}, semantic_diff={},
                     gate_report=rep, jobs=[], narrative="x")
    assert b.verify()
    b.gate_table.append({"name": "fake", "status": "pass"})
    assert not b.verify()


def test_budget_pause():
    from chipchamp.policy import BudgetLedger
    led = BudgetLedger(Budget(v3_submissions=1))
    led.record_v3()
    ok, msg = led.can_submit_v3()
    assert not ok and "budget" in msg.lower()


# ---- budgets are opt-in -----------------------------------------------------

def test_nothing_is_capped_until_a_ceiling_is_set():
    from chipchamp.policy import BudgetLedger
    led = BudgetLedger()
    for _ in range(50):
        assert led.reserve_v3()[0]
    led.license_seconds = led.cpu_seconds = 10_000 * 3600.0
    led.record_tokens(10**12)
    assert led.can_submit_v3()[0] and led.can_spend_license(3600.0)[0]
    assert led.can_spend_tokens(10**9)[0]
    assert led.v3_remaining() is None
    assert led.cpu_seconds_left() == led.license_seconds_left() == float("inf")
    snap = led.snapshot()
    assert snap["v3_submissions"] == "50 (no limit)"
    assert all("no limit" in v for v in snap.values())


def test_each_ceiling_is_independent_and_zero_is_a_real_one():
    from chipchamp.policy import BudgetLedger
    led = BudgetLedger(Budget(v3_submissions=0, cpu_hours=1.0))
    assert not led.can_submit_v3()[0] and led.v3_remaining() == 0
    led.cpu_seconds = 1800.0
    assert led.cpu_seconds_left() == 1800.0
    assert led.can_spend_tokens(10**9)[0]            # the others stay open
    assert led.license_seconds_left() == float("inf")
    assert led.snapshot()["cpu_hours"] == "0.500/1.0"


def _budget_ws(tmp_path, body):
    from chipchamp.config import Workspace
    (tmp_path / ".chipchamp").mkdir(exist_ok=True)
    (tmp_path / ".chipchamp" / "config.toml").write_text(body)
    return Workspace(str(tmp_path))


def test_config_sets_only_the_ceilings_it_names(tmp_path):
    ws = _budget_ws(tmp_path, '[project]\nname="t"\n')
    assert ws.budget() == Budget()                   # no section: no limits
    assert not ws.config_warnings
    ws = _budget_ws(tmp_path, '[project]\nname="t"\n[budgets.default]\n'
                              'v3_submissions_per_task = 12\nlicense_hours = 2\n')
    b = ws.budget()
    assert (b.v3_submissions, b.license_hours) == (12, 2.0)
    assert b.cpu_hours is None and b.model_tokens is None
    assert not ws.config_warnings


def test_a_local_overlay_can_lift_a_project_ceiling(tmp_path):
    (tmp_path / ".chipchamp").mkdir()
    (tmp_path / ".chipchamp" / "config.local.toml").write_text(
        '[budgets.default]\nv3_submissions_per_task = "unlimited"\n')
    ws = _budget_ws(tmp_path, '[project]\nname="t"\n[budgets.default]\n'
                              'v3_submissions_per_task = 3\nmodel_tokens = 0\n')
    b = ws.budget()
    assert b.v3_submissions is None and b.model_tokens == 0
    assert not ws.config_warnings


def test_an_unreadable_ceiling_is_reported_not_silently_dropped(tmp_path):
    ws = _budget_ws(tmp_path, '[project]\nname="t"\n[budgets.default]\n'
                              'v3_submissions_per_task = "ten"\nlicense_hours = -1\n'
                              'model_tokens = 2.5\ncpu_hours = true\nv3_submissions = 4\n')
    assert ws.budget() == Budget()
    text = "\n".join(ws.config_warnings)
    for key in ("v3_submissions_per_task", "license_hours", "model_tokens", "cpu_hours"):
        assert f"[budgets.default] {key} = " in text, text
    assert "NOT limited" in text
    assert "[budgets.default] v3_submissions is not a setting" in text

