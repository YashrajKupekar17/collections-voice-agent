from collections import Counter

from ops.release import Release, bucket, choose, load


def write(tmp_path, canary, percent):
    path = tmp_path / "releases.yaml"
    path.write_text(f"stable: {{agent: guarded, model: gpt-4.1-mini-2025-04-14}}\ncanary: {canary}\n"
                    f"canary_percent: {percent}\n")
    return path


def test_a_change_to_anything_that_shapes_behaviour_changes_the_release_id():
    a = Release("stable", "guarded", "gpt-4.1-mini-2025-04-14")
    b = Release("canary", "guarded", "gpt-5.4-mini-2026-03-17")
    assert a.id == Release("x", "guarded", "gpt-4.1-mini-2025-04-14").id  # same inputs, same release
    assert a.id != b.id and b.MODEL_OPTIONS == {"reasoning_effort": "none"}
    assert {"prompt", "tools", "rules", "corpus", "memory_fields", "review", "audit", "code"} <= set(a.manifest)


def test_a_case_always_gets_the_same_release_and_the_share_is_about_right(tmp_path):
    stable, canary, percent = load(write(tmp_path, "{agent: guarded, model: gpt-5.4-mini-2026-03-17}", 20))
    picks = Counter(choose(c, stable, canary, percent).name for c in range(5000))
    assert 0.17 < picks["canary"] / 5000 < 0.23
    assert all(choose(c, stable, canary, percent) is choose(c, stable, canary, percent) for c in range(50))
    assert choose(None, stable, canary, percent) is stable  # a browser call has no case: stable


def test_rollback_is_setting_the_share_to_zero(tmp_path):
    stable, canary, percent = load(write(tmp_path, "{agent: guarded, model: gpt-5.4-mini-2026-03-17}", 0))
    assert all(choose(c, stable, canary, percent) is stable for c in range(500))
    assert bucket(7) == bucket(7)


def test_the_gate_holds_compliance_and_escalation_and_allows_a_small_task_drop():
    import yaml

    from ops.gate import RULE, judge

    rule = {**yaml.safe_load(RULE.read_text()), "required_scenarios": ["promise-then-hang-up"]}
    base = {"compliance_failures_main": 1, "compliance_failures_held_out": 1, "escalation_recall": 0.65,
            "false_escalations": 4, "task_success": 0.57, "scenarios": {}}
    good = {**base, "task_success": 0.50, "scenarios": {"promise-then-hang-up": True}}
    assert all(ok for _, ok, _ in judge(base, good, rule))                     # 7 points down: allowed
    worse = {**good, "compliance_failures_main": 2}
    assert [n for n, ok, _ in judge(base, worse, rule) if not ok] == ["compliance (main)"]
    missing = {**base, "scenarios": {"promise-then-hang-up": False}}
    assert [n for n, ok, _ in judge(base, missing, rule) if not ok] == ["required: promise-then-hang-up"]


def test_canary_sample_size_matches_the_two_proportion_formula():
    from ops.canary import calls_needed

    assert 2200 < calls_needed(0.01) < 2400   # ~2,300 answered calls per release for 1% -> 2%
    assert calls_needed(0.05) < calls_needed(0.01)  # a commoner failure is quicker to compare


def test_canary_decisions():
    from ops.canary import decide

    stable = {"worked": 2970, "answered": 3000, "confirmed": 0}
    assert decide(stable, {"worked": 495, "answered": 500, "confirmed": 1})[0] == "ROLLBACK"  # one is enough
    assert decide(stable, {"worked": 495, "answered": 500, "confirmed": 0})[0] == "HOLD"      # too few calls
    assert decide(stable, {"worked": 2945, "answered": 3000, "confirmed": 0})[0] == "PROCEED"  # 1.8% vs 1%
    assert decide(stable, {"worked": 2900, "answered": 3000, "confirmed": 0})[0] == "ROLLBACK"  # 3.3% vs 1%
