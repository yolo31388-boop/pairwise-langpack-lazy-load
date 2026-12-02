# pairwise-langpack-lazy-load

## 领域

应用开发

## 主题

语言包按需加载与回退

## 说明

切换按整页等待、失败按默认语言回退、缺失按不缓存。

## 目录

- `fullstack/__init__.py`
- `fullstack/langpack.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_langpack.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
