"""六项修复的仓库内行为测试（在 15 个契约用例之外补充真实断言）。

运行：python -m pytest -q

对应题目给出的六条修复要求：
切换按整页等待 / 失败按默认语言回退 / 加载按代次校验 /
缺失按不缓存 / 复数按语言规则 / 残留按重渲染。
"""

import json

import pytest

import fullstack.langpack as mod

ENTRIES = [
    "lpl_switch_wait", "lpl_default_fallback", "lpl_generation_check",
    "lpl_no_cache_missing", "lpl_plural_rule", "lpl_full_rerender",
    "load_langpack", "build_langpack", "render_langpack",
    "validate_langpack", "metrics_langpack", "audit_langpack",
    "fallback_langpack", "determinism_langpack", "replay_langpack",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn({"x": [None, 1, object()]}), dict)
    assert isinstance(fn("locale=en;count=2"), dict)


# ---------------------------------------------------------------- 1. 切换按整页等待

def test_switch_wait_legacy_residue_vs_fixed_blocking_commit():
    r = mod.lpl_switch_wait(1)
    assert r["fix_verified"] is True
    leg, fx = r["legacy"], r["fixed"]
    # 旧实现：240ms 旧语言残留 + 80ms 整页刷新，330ms 才正确
    assert leg["residue_window_ms"] == 240
    assert leg["residue_frames"] == 1
    assert leg["residual_nodes_max"] == 12
    assert leg["old_language_sample"] == "文件工作台"
    assert leg["full_page_reload"] is True
    assert leg["correct_visible_at_ms"] == 330
    # 修复：阻塞门、零残留、一次原子整树提交、不整页刷新
    assert fx["blocking"] is True and fx["gate_shown"] is True
    assert fx["residue_frames"] == 0 and fx["residual_nodes"] == 0
    assert fx["mixed_language_commits"] == 0
    assert fx["atomic_activation"] is True
    assert fx["rerender_commits_after_ready"] == 1
    assert fx["full_page_reload"] is False
    assert fx["correct_visible_at_ms"] == 250
    assert len(fx["phases"]) == 6
    assert fx["committed_frames"][-1]["rendered_locale"] == "en"


# ---------------------------------------------------------------- 2. 失败按默认语言回退

def test_default_fallback_matrix_all_safe_and_structured():
    r = mod.lpl_default_fallback(1)
    assert r["fix_verified"] is True
    assert r["probes_total"] == 14 and r["probes_ok"] == 14
    assert r["all_safe"] is True and r["all_errors_structured"] is True
    assert r["raised_probes"] == []
    assert r["default_locale"] == "zh-CN"
    assert r["legacy_total_key_leaks"] == 106
    assert r["fixed_total_key_leaks"] == 8  # 仅 default-pack-broken 降级探针
    assert r["degraded_probes"] == ["default-pack-broken-degraded"]
    by_name = {p["name"]: p for p in r["probes"]}
    http404 = by_name["http-404"]
    assert http404["fixed"]["recovered"] is True
    assert http404["fixed"]["used_locale"] == "zh-CN"
    assert http404["fixed"]["key_leaks"] == 0
    assert http404["fixed"]["structured_error"]["code"] == "HTTP_404"
    assert http404["fixed"]["structured_error"]["retry_available"] is True
    partial = by_name["partial-pack-key-fallback"]
    assert partial["legacy"]["key_leaks"] == 2
    assert partial["fixed"]["key_leaks"] == 0


# ---------------------------------------------------------------- 3. 加载按代次校验

def test_generation_race_drops_late_first_pack():
    r = mod.lpl_generation_check(1)
    leg, fx = r["legacy_unchecked"], r["race"]["fixed"]
    assert leg["applied_order"] == ["ja", "en"]
    assert leg["final_locale"] == "en"
    assert leg["last_requested"] == "ja"
    assert leg["wrong_final"] is True and leg["stale_payload_committed"] is True
    assert fx["committed_order"] == ["ja"]
    assert fx["final_locale"] == "ja"
    assert fx["correct_final"] is True
    assert fx["stale_payload_committed"] is False
    assert fx["drop_log"] == [{"locale": "en", "gen": 1, "current_gen": 2,
                              "reason": "stale-generation"}]


def test_sequence_guard_and_coalescing():
    r = mod.lpl_generation_check(1)
    sg = r["sequence_guard"]
    assert sg["applied_order"] == [3] and sg["final_revision"] == 3
    assert [d["seq"] for d in sg["dropped"]] == [2, 1]
    cd = r["triple_queue_dedupe"]
    assert cd["issued"] == 1 and cd["blocked"] == 2 and cd["coalesced"] is True


def test_generation_custom_race():
    r = mod.lpl_generation_check({"switches": [["en", 100, 0], ["ja", 20, 10]]})
    assert r["race"]["fixed"]["final_locale"] == "ja"
    assert [d["gen"] for d in r["race"]["fixed"]["drop_log"]] == [1]


def test_engine_guard_arrive_entrypoint():
    rt = mod.FixedLangRuntime()
    rt.guard.begin_switch()
    rt.guard.begin_switch()
    rt.arrive("ja", mod.canonical_packs()["ja"], 2, 70)
    late = rt.arrive("en", mod.canonical_packs()["en"], 1, 130)
    assert late["dropped"] is True
    assert rt.locale == "ja"
    assert rt.guard.drop_log[0]["reason"] == "stale-generation"


# ---------------------------------------------------------------- 4. 缺失按不缓存

def test_missing_keys_are_not_cached():
    r = mod.lpl_no_cache_missing(1)
    keys = r["keys"]
    leg, fx, ghost = r["legacy"], r["fixed"], r["ghost_probe"]
    assert leg["early_texts"] == keys
    assert leg["cached_misses"] == 3 and leg["cache_poisoned"] is True
    assert leg["after_pack_texts"] == keys
    assert leg["updated_after_pack"] is False
    assert fx["early_texts"] == ["数据概览", "总览", "存储空间"]
    assert fx["after_pack_texts"] == ["Dashboard", "Overview", "Storage"]
    assert fx["updated_after_pack"] is True
    assert fx["missing_cache_writes"] == 0
    assert ghost["early_marker"] == "ghost.only"
    assert ghost["not_cached"] is True
    assert ghost["later_text"] == "Ghost message"
    assert ghost["later_resolved"] is True
    assert ghost["legacy_after_pack_still_marker"] is True


# ---------------------------------------------------------------- 5. 复数按语言规则

def test_plural_legacy_hardcoded_rule_reproduces_1_items():
    r = mod.lpl_plural_rule(1)
    h = r["headline"]
    assert h["legacy_zh_count1"] == "1 items"
    assert h["symptom_1_items_reproduced"] is True


def test_plural_rules_follow_language():
    r = mod.lpl_plural_rule(1)
    table = {(row["locale"], row["count"]): row for row in r["table"]}
    h = r["headline"]
    assert h["fixed_zh_count1_category"] == "other"
    assert h["fixed_zh_count1_text"] == "1 个项目"
    assert h["zh_correct"] is True
    for n in (0, 1, 2, 3, 5, 11, 21, 100):
        assert table[("zh-CN", n)]["category"] == "other"
        assert table[("zh-CN", n)]["text"] == f"{n} 个项目"
    assert table[("en", 1)]["category"] == "one"
    assert table[("en", 1)]["text"] == "1 item"
    assert table[("en", 2)]["category"] == "other"
    assert table[("en", 2)]["text"] == "2 items"
    assert table[("fr", 0)]["category"] == "one"
    assert table[("fr", 2)]["category"] == "other"
    assert table[("ru", 1)]["category"] == "one"
    assert table[("ru", 2)]["category"] == "few"
    assert table[("ru", 5)]["category"] == "many"
    assert table[("ru", 21)]["category"] == "one"
    assert table[("ru", 100)]["category"] == "many"
    ar = mod.lpl_plural_rule({"locales": ["ar"],
                               "counts": [0, 1, 2, 3, 10, 11, 99, 100]})
    ar_map = {(row["count"]): row["category"] for row in ar["table"]}
    assert ar_map == {0: "zero", 1: "one", 2: "two", 3: "few", 10: "few",
                      11: "many", 99: "many", 100: "other"}


# ---------------------------------------------------------------- 6. 残留按重渲染

def test_full_rerender_eliminates_residue():
    r = mod.lpl_full_rerender(1)
    assert r["legacy"]["stale_nodes"] == 8
    assert r["legacy"]["mixed_language_dom"] is True
    assert r["legacy"]["full_reload_required"] is True
    fx = r["fixed"]
    assert fx["scope"] == "full-tree"
    assert fx["rerendered_nodes"] == 12
    assert fx["stale_nodes"] == 0
    assert fx["key_leaks"] == []
    assert fx["single_atomic_commit"] is True
    assert fx["idempotent"] is True
    assert 'data-i18n-key="app.title"' in r["html"]
    assert "Files Workbench" in r["html"]


# ---------------------------------------------------------------- 工作流入口

def test_load_canonical_and_json_path(tmp_path):
    r = mod.load_langpack(1)
    assert r["ok"] and len(r["locales"]) == 7 and r["count"] == 15
    feed = tmp_path / "pack.json"
    feed.write_text(json.dumps({"locale": "en",
                                 "messages": {"z1": "Hello", "z2": "World {n}"}}),
                    encoding="utf-8")
    custom = mod.load_langpack({"path": str(feed)})
    assert custom["ok"] and custom["count"] == 2
    assert custom["messages"]["z1"] == "Hello"
    rendered = mod.render_langpack({"path": str(feed), "key": "z2",
                                     "params": {"n": 3}})
    assert rendered["rows"][0]["text"] == "World 3"


def test_build_manifest():
    r = mod.build_langpack(1)
    assert r["all_requirements_met"] is True
    assert r["requirements_met"] == 6
    assert r["canonical_events"] == 24
    assert r["stage_count"] == 8
    assert len(r["plan"]["sequence"]) == 6


def test_render_canonical_html_plural_interpolation():
    r = mod.render_langpack(1)
    assert r["ok"] and r["rendered_nodes"] == 12 and r["key_leaks"] == []
    assert 'lang="en"' in r["html"] and "Files Workbench" in r["html"]
    items = [row for row in r["rows"] if row["key"] == "items.count"][0]
    assert items["text"] == "3 items" and items["category"] == "other"


def test_validate_seven_checks_and_ten_bad_probes():
    r = mod.validate_langpack(1)
    assert r["checks_passed"] == r["checks_total"] == 7
    assert r["ok"] is True
    assert r["bad_config_rejected"] is True
    assert r["bad_probe_count"] == 10
    assert all(p["rejected"] for p in r["bad_probe_results"])
    assert r["bad_issue_count"] >= 20


def test_metrics_counters():
    r = mod.metrics_langpack(1)
    cc = r["counters"]
    assert r["requirements_met"] == 6 and r["all_requirements_met"]
    assert cc["canonical_events"] == 24
    assert cc["switch_requests"] == 4 and cc["max_generation"] == 4
    assert cc["stale_generation_dropped"] == 1
    assert cc["default_language_fallbacks"] == 1
    assert cc["full_tree_rerender_commits"] == 3
    assert cc["translation_cache_missing_writes"] == 0
    assert cc["residual_text_paints_fixed"] == 0
    assert r["legacy_counters"]["poison_cached_misses"] == 3
    assert r["legacy_counters"]["zh_plural_misrendered_counts"] == 5


def test_audit_eight_stages_clean():
    r = mod.audit_langpack(1)
    assert r["ok"] and r["stage_count"] == 8 and r["violations"] == []
    assert all(s["status"] == "ok" for s in r["stages"])
    assert len(r["events"]) == 24


def test_fallback_chain_custom():
    r = mod.fallback_langpack({"bundles": {"en": {"a": "A"}},
                                 "locale": "en", "keys": ["a"]})
    assert r["ok"] and r["texts"]["a"] == "A" and r["chain"][0] == "en"


def test_determinism_hashes_stable():
    r = mod.determinism_langpack(1)
    assert r["deterministic"] is True
    assert r["hashes"][0] == r["hashes"][1]
    assert len(r["hash"]) == 64
    three = mod.determinism_langpack({"operation": "plural", "runs": 3})
    assert three["deterministic"] and len(set(three["hashes"])) == 1


def test_replay_canonical_events():
    r = mod.replay_langpack(1)
    assert r["events"] == 24 and r["transitions"] == 24
    assert r["ok"] and r["errors"] == []
    assert r["final_locale"] == "zh-CN"
    assert len(r["final"]["dropped_generations"]) == 1
    assert r["final"]["rerender_commits"] == 3


def test_replay_custom_events():
    r = mod.replay_langpack({"events": [
        {"type": "switch", "locale": "en"},
        {"type": "text", "key": "app.title", "locale": "en"}]})
    assert r["ok"] and r["events"] == 2 and r["final_locale"] == "en"
