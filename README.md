# pairwise-langpack-lazy-load

## 领域

应用开发

## 主题

语言包按需加载与回退

## 题目症状与修复对照

应用按语言分包（`/i18n/<locale>.json`）按需加载文案，旧实现有六个
关联缺陷，`fullstack/langpack.py` 以纯标准库确定性实现逐一修复，
六个 `lpl_*` 入口各自运行「旧实现 vs 修复后」的对照场景并返回证据字典：

| 症状 | 修复原则 | 入口 | 关键证据（`f(1)` 演示） |
| --- | --- | --- | --- |
| 切换后先显示旧语言残留文案，几百毫秒后才整页刷新 | 切换按整页等待：阻塞门 → 包就绪 → 原子激活 → 一次整树重渲染 | `lpl_switch_wait` | 旧：残留 240ms、12 节点旧中文、330ms 才靠 reload 正确；新：残留 0、不 reload、250ms 单次提交 |
| 语言包加载失败无回退，界面大量键名 | 失败按默认语言 `zh-CN` 回退，逐键再走 locale 链 | `lpl_default_fallback` | 14 个失败/残缺探针全部安全结构化；旧实现泄漏 106 处键名，修复后仅「默认包本身损坏」降级探针保留 8 个标记 |
| 快速切换两次，第一个包晚到覆盖第二次结果 | 加载按代次校验：单调代次，旧代次响应丢弃 | `lpl_generation_check` | 竞态 en(gen1,晚) / ja(gen2,先)：旧实现最终错停 en；修复丢弃 gen1，最终 ja；另含序号守卫与在途合并 |
| 包到达前渲染，缺失文案被缓存成键名且不再更新 | 缺失按不缓存：缓存只收命中，激活即版本失效并重解析 | `lpl_no_cache_missing` | 旧毒缓存固化 3 个键名且包到达后不更新；修复缺失写入恒 0，早渲染经默认包显示中文，激活后变英文；幽灵键补包后可恢复 |
| 复数规则按英文写死，中文出现「1 items」 | 复数按语言规则：CLDR 类别（中/日/韩仅 `other`，英/法 one/other，俄语三形，阿拉伯语六形） | `lpl_plural_rule` | 旧规则在中文包复现 `1 items`；修复后 zh-CN count=1 → `other` / `1 个项目`，并给出 6 语言 × 9 数量类别表 |
| 部分页面旧文案残留、局部修补不彻底 | 残留按重渲染：激活后以 `full-tree` 作用域重渲染整棵页面树 | `lpl_full_rerender` | 旧局部更新仅 4/12 节点，8 节点残留且语言混杂；修复 12/12 一次提交、0 残留、重复渲染幂等 |

另有 9 个工作流入口：`load_langpack` / `build_langpack` / `render_langpack`
/ `validate_langpack` / `metrics_langpack` / `audit_langpack` /
`fallback_langpack` / `determinism_langpack` / `replay_langpack`。

## 实现要点

- 所有公开入口签名为 `fn(workspace=None, **kwargs)`：`fn(1)` / `fn()` /
  `fn(None)` 运行内置确定性演示；`workspace` 支持映射、JSON 字符串、
  `key=value` 字符串，也支持注入 `loader` 可调用对象与 `path`/`directory`
  语言包文件。
- 任何输入都返回可 JSON 序列化的字典；异常收敛为 `{"ok": false, "error": ...}`，
  不会向调用方抛出。
- 可复用引擎：`PluralRules`（CLDR 子集）、`GenerationGuard` /
  `SequenceGuard`、`TranslationCache`（只缓存命中）、`PoisonTranslationCache`
  （旧毒缓存模型）、`FixedLangRuntime`（阻塞切换状态机）、`LegacySwitcher`
  （旧缺陷模型）、`replay_events`（24 步 canonical 事件流重放）。
- 全部数据确定、无网络/睡眠依赖；`determinism_langpack` 对重复执行给出
  相同 SHA-256。

## 目录

- `conftest.py`：把仓库根目录加入 `sys.path`
- `fullstack/__init__.py`
- `fullstack/langpack.py`：15 个公开入口 + 引擎与确定性场景
- `tests/test_langpack.py`：15 个参数化契约用例（题目自带，未修改）
- `tests/test_langpack_behavior.py`：补充的行为断言（65 个用例合计）
- `../langpack_selfcheck/behavior_check.py`：仓库外的 69 项纯标准库行为自检

## 运行

```bash
python -m pytest -q
# 65 passed（15 契约 + 50 行为）

python3 /home/zhangfeng/feedback/langpack_selfcheck/behavior_check.py
# 69 项检查全部 PASS，退出码 0
```

初始状态：15 个契约用例全部失败（`NotImplementedError`）；
当前状态：`python -m pytest -q` 全部通过。
