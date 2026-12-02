import pytest
import fullstack.langpack as mod

CASES = [
    ("lpl_switch_wait", (1,)),
    ("lpl_default_fallback", (1,)),
    ("lpl_generation_check", (1,)),
    ("lpl_no_cache_missing", (1,)),
    ("lpl_plural_rule", (1,)),
    ("lpl_full_rerender", (1,)),
    ("load_langpack", (1,)),
    ("build_langpack", (1,)),
    ("render_langpack", (1,)),
    ("validate_langpack", (1,)),
    ("metrics_langpack", (1,)),
    ("audit_langpack", (1,)),
    ("fallback_langpack", (1,)),
    ("determinism_langpack", (1,)),
    ("replay_langpack", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
