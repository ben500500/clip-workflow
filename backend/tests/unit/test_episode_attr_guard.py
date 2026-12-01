"""静态守卫：Celery 任务里读模型对象的属性，必须是该模型真实存在的列/属性。

背景（2026-12-01 生产事故）：`compress_episode_720p_task` 里写了

    return ep.source_file_key, ep.source_bucket, ep.status

而 `source_bucket` 属于 `SliceTask` / `WatermarkVideo`，**`Episode` 没有这一列**
（生产 `episodes` 表同样没有）。因为整个表达式包在 `try` 外层、任务异常只落
worker 日志，结果是：所有「源分辨率 >720p 自动压缩」在 30 秒内静默失败，接口
却已经回了「已排队自动压缩」的 warning。用户在界面上看到的就是「一集压了、
一集没压」。

本用例不靠人眼 review，而是把「`select(Model)` 的结果变量 → 后续属性读取」
做成 AST 检查：属性若在模型类上不存在（既不是列也不是方法/property）即失败。

口径说明：
* 只统计显式 `x = (await db.execute(select(Model)...)).<terminal>()` 这种绑定，
  且模型名必须能在 `app.models.*` 里解析到唯一/可判定的类；解析不到就不判，
  避免误红。
* 属性存在性用 `hasattr(Model, attr)`，因此关系、hybrid_property、普通方法都
  算通过；只有真正拼错/张冠李戴的属性才会红。
"""

import ast
import importlib
import inspect
import pkgutil
from typing import Dict, List, Optional

import pytest

from app.database import Base
import app.models


# ─────────────────────────────────────────────────────────────
# 真值来源
# ─────────────────────────────────────────────────────────────

def _collect_models() -> Dict[str, List[type]]:
    """app.models 包下所有声明式模型类，按类名归堆（同名可能跨模块存在）。"""
    out: Dict[str, List[type]] = {}
    for mod in pkgutil.iter_modules(app.models.__path__):
        try:
            module = importlib.import_module(f"app.models.{mod.name}")
        except Exception:  # pragma: no cover - 模型包不该导入失败
            continue
        for name, obj in vars(module).items():
            if isinstance(obj, type) and issubclass(obj, Base) and obj is not Base:
                out.setdefault(name, []).append(obj)
    return out


MODELS = _collect_models()

# `select` 常被局部改名（`from sqlalchemy import select as _select`）
SELECT_NAMES = {"select"}
# 只会返回「单个模型实例」的收尾方法（返回列表的 scalals()/all() 不在内）
SINGLE_RESULT_METHODS = {
    "scalar_one_or_none",
    "scalar_one",
    "scalar",
    "first",
    "one",
    "one_or_none",
    "get",
}


def _unwrap(node):
    """去掉 Await / walrus 包装，拿到真正的表达式节点。"""
    while True:
        if isinstance(node, ast.Await):
            node = node.value
        elif isinstance(node, ast.NamedExpr):
            node = node.value
        else:
            return node


def _select_model_name(node) -> Optional[str]:
    """在一段表达式里找 select(Model) 的 Model 名（要求能在 app.models 解析）。"""
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)):
            continue
        if sub.func.id.lstrip("_") not in SELECT_NAMES:
            continue
        for arg in sub.args:
            if isinstance(arg, ast.Name) and arg.id in MODELS:
                return arg.id
    return None


def _bound_models(stmt: ast.AST) -> Dict[str, List[str]]:
    """在该作用域内收集 `var = ...select(Model)...first()` 形态的变量 → 模型名。"""
    binds: Dict[str, List[str]] = {}
    for sub in ast.walk(stmt):
        if not isinstance(sub, ast.Assign):
            continue
        for tgt in sub.targets:
            if not isinstance(tgt, ast.Name):
                continue
            value = _unwrap(sub.value)
            if not (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr in SINGLE_RESULT_METHODS
            ):
                continue
            model = _select_model_name(value)
            if model:
                binds.setdefault(tgt.id, [])
                if model not in binds[tgt.id]:
                    binds[tgt.id].append(model)
    return binds


def _violations_in(source: str, filename: str) -> List[str]:
    tree = ast.parse(source, filename=filename)
    found: List[str] = []

    def scan(scope_node, scope_name: str):
        binds = _bound_models(scope_node)
        if not binds:
            return
        for sub in ast.walk(scope_node):
            if not isinstance(sub, ast.Attribute):
                continue
            if not isinstance(sub.value, ast.Name):
                continue
            names = binds.get(sub.value.id)
            if not names or sub.attr.startswith("_"):
                continue
            # 同名变量在一个作用域里可能被绑成不同模型（或被复用），
            # 只要任一候选模型上存在该属性就放行，避免误红。
            if any(hasattr(c, sub.attr) for name in names for c in MODELS[name]):
                continue
            found.append(
                f"{scope_name}: {sub.value.id}.{sub.attr} "
                f"(line {sub.lineno}) — 模型 {'/'.join(names)} 上没有该属性"
            )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan(node, node.name)
    return found


TASKS_PATH = inspect.getsourcefile(inspect.getmodule(importlib.import_module("app.celery.tasks")))


def test_tasks_module_was_parsed():
    assert MODELS, "app.models 下没有解析到任何模型类，守卫已失效"
    assert "Episode" in MODELS and "SliceTask" in MODELS
    assert TASKS_PATH and TASKS_PATH.endswith("celery/tasks.py")


def test_episode_has_no_source_bucket_column():
    """钉住前提：Episode 没有 source_bucket（生产 episodes 表同样没有）。

    若将来给 episodes 加了这一列并让任务改读它，本用例会红——那是提醒：
    确认 DDL 迁移已上线后，再把这条前提断言删掉即可。
    """
    cols = {c.name for c in MODELS["Episode"][0].__table__.columns}
    assert "source_bucket" not in cols, f"Episode 出现了 source_bucket 列，请复核本守卫前提: {sorted(cols)}"
    assert "source_file_key" in cols


def test_no_hallucinated_model_attributes_in_celery_tasks():
    """`select(Model)` 结果变量的属性读取必须真实存在。"""
    violations = _violations_in(open(TASKS_PATH, encoding="utf-8").read(), TASKS_PATH)
    assert not violations, "Celery 任务里读到模型上不存在的属性（运行期必 AttributeError）:\n" + "\n".join(
        violations
    )


def test_guard_actually_catches_the_pinned_defect():
    """守卫自检：把事故原句喂给它必须报红，否则这条守卫是空转。"""
    bad = (
        "async def compress_episode_720p_task_probe():\n"
        "    ep = (await db.execute(_select(Episode).where(Episode.id == episode_id)))"
        ".scalar_one_or_none()\n"
        "    return ep.source_file_key, ep.source_bucket, ep.status\n"
    )
    hits = _violations_in(bad, "<probe>")
    assert any("ep.source_bucket" in h for h in hits), f"守卫没抓到已知缺陷: {hits}"
    good = bad.replace("ep.source_bucket", "ep.source_url")
    assert not any("ep.source_url" in h for h in _violations_in(good, "<probe>"))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
