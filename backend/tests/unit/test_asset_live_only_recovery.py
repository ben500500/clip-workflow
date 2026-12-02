"""12-02 现网独有代码回收守卫（任务 #101）。

钉住三件「从干净仓库构建 backend 后会**静默**降级、启动不报错」的事：

1. **两条素材路由**：`frontend/src/api/assets.ts` 早在 11-28（`84035ee`／`048139f`）就在调
   `GET /api/assets/slice-history-picker` 与 `POST /api/assets/outputs/as-hook`，但这两个后端
   端点此前**只存在于 163 工作树**——`git log -S` 在 cnb/main／GitHub／本地三端全仓零命中
   （12-02 漂移盘点实锤）。不回收就部署 main：切片详情「从成片墙选」和成片墙「转去拼接」
   两个按钮点了直接 404，而且只有点到才发现。
2. **`ASSET_API_MODE`／`ASSET_JOB_SWEEP_ENABLED`**：`clip-asset-backend` 独立进程与主 backend
   的分工开关（现网独有，`docs/1201-合并上传混规格-改用切片引擎拼接口-方案.md` 的漂移记录
   第 2 条点过名）。丢了它，`external` 模式下两个进程会同时清扫同一批 queued/running 素材
   后台任务＝重复出文案、重复投板、重复抽帧（都是真花钱的动作）。
3. **`board_date` 走 `board_local_iso`**：`helpers.board_local_iso` 是 11-27（`39d165e`）按
   「服务器的 asset_serializers/misc.py 已 import 依赖」收编进库的，但**调用接线从没进过 git**
   ⇒ 干净构建出来的 backend 会把板面对账日期按 UTC 序列化，16:00 之后前端 tooltip 显示成
   前一天（成片按错误日期归档＝回收漏单）。

判据分两层：路由用真实 ASGI 应用的 **OpenAPI 路径表**跑（两个入口各跑一次，含 external 模式的
反向断言），接线用源码静态断言（同 `test_asset_concat_single_impl.py` 那类守卫）。

⚠️ 为什么不用 `app.routes`（12-02 现网容器实锤，第一版守卫就是这么写红的）：镜像里
FastAPI 已是 **0.165.0**，`include_router` 改成**惰性挂载**——`app.routes` 里只留
`_IncludedRouter` 占位对象（`path="?"`、没有 `methods`），要等 schema/请求期才展开。
按 `hasattr(r, "methods")` 过滤会把**全部业务路由**判成不存在（39 条里只剩 health/docs 和
两个 websocket），三条路由用例一起假红。`app.openapi()["paths"]` 会强制展开，且新旧版本同口径。
TestClient 的状态码也不能当判据：现网 `/api/assets/nope-xyz` 未登录一样回 **401**，
404 被鉴权依赖挡在前面，路由在不在都同一个码。

运行：cd backend && python -m pytest tests/unit/test_asset_live_only_recovery.py -v
"""

import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# app.config 是模块级单例（导入即校验必填项），必须在 import 业务模块前置好 env；
# 导入完立刻还原，污染面只留「本模块导入期」（11-11 测试席 P1 的教训）。
_UNIT_ENV = {
    "DATABASE_URL": "sqlite+aiosqlite:////tmp/_unit_asset_live_only.db",
    "JWT_SECRET": "u" * 64,
    "MINIO_ACCESS_KEY": "test",
    "MINIO_SECRET_KEY": "testtest",
}
_saved_env = {k: os.environ.get(k) for k in _UNIT_ENV}
for _k, _v in _UNIT_ENV.items():
    os.environ.setdefault(_k, _v)

BACKEND_DIR = Path(__file__).resolve().parents[2]

for _k, _prev in _saved_env.items():
    if _prev is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _prev


@pytest.fixture(autouse=True)
def _unit_env(monkeypatch):
    for _k, _v in _UNIT_ENV.items():
        monkeypatch.setenv(_k, os.environ.get(_k) or _v)


def _openapi_routes(application) -> set[tuple[str, str]]:
    """展开后的 (路径, METHOD) 全集——`openapi()` 会把惰性挂载真正落地。"""
    spec = application.openapi()
    return {
        (path, method.upper())
        for path, ops in spec.get("paths", {}).items()
        for method in ops
    }


RECOVERED_ROUTES = {
    ("/api/assets/slice-history-picker", "GET"),
    ("/api/assets/outputs/as-hook", "POST"),
}


def _routes_for_mode(mode: str) -> set[tuple[str, str]]:
    """把 ASSET_API_MODE 钉成 mode、重载 `app.main`、返回展开后的路由集，然后还原。

    宿主 env 可能已经带了 `ASSET_API_MODE=external`（163 素材栈就是这么起的），所以基线
    必须自己钉：靠「碰巧的默认值」起跑，用例会在有的机器上静默空转。
    """
    import app.main as main
    from app.config import settings

    original = settings.ASSET_API_MODE
    settings.ASSET_API_MODE = mode
    try:
        return _openapi_routes(importlib.reload(main).app)
    finally:
        settings.ASSET_API_MODE = original
        importlib.reload(main)


def test_main_backend_registers_recovered_routes():
    """embedded（仓库默认）模式下主 backend 必须挂着这两条路由。"""
    missing = RECOVERED_ROUTES - _routes_for_mode("embedded")
    assert not missing, f"主 backend 缺现网回收路由：{sorted(missing)}"


def test_standalone_asset_api_registers_recovered_routes():
    """独立 asset-api 入口同样要能服务这两条（素材前端只连它）。"""
    from app.asset_main import create_asset_app

    # run_job_sweep=False：只验路由表，不碰数据库夹具
    app = create_asset_app(run_job_sweep=False)
    missing = RECOVERED_ROUTES - _openapi_routes(app)
    assert not missing, f"asset-api 缺现网回收路由：{sorted(missing)}"


def test_asset_api_mode_switch_delegates_routes_to_standalone():
    """external 模式下主 backend 不得再注册素材路由，但入口本身照常起来（A/B 两向都断）。"""
    embedded = _routes_for_mode("embedded")
    assert any(path.startswith("/api/assets/") for path, _ in embedded), (
        "embedded 基线就没挂素材路由，下面的反向断言毫无信息量"
    )

    external = _routes_for_mode("external")
    assert not any(path.startswith("/api/assets/") for path, _ in external), (
        "external 模式下主 backend 仍在注册素材路由＝两个进程会抢同一批后台任务"
    )
    assert ("/api/health", "GET") in external


def test_asset_api_mode_validator_rejects_typo():
    """开关只有两个合法值：写错必须在启动时就炸，不能悄悄按 embedded 跑。"""
    from app.config import Settings

    assert Settings._asset_api_mode("external") == "external"
    assert Settings._asset_api_mode("embedded") == "embedded"
    with pytest.raises(ValueError):
        Settings._asset_api_mode("externl")


def test_asset_job_sweep_setting_exists_for_standalone_entry():
    from app.config import settings

    # 只验「配置项存在且口径合法」，不验宿主机此刻的值——163 的素材栈就是 external 起的
    assert settings.ASSET_API_MODE in {"embedded", "external"}
    assert isinstance(settings.ASSET_JOB_SWEEP_ENABLED, bool)


@pytest.mark.parametrize(
    "rel_path",
    [
        # asset_serializers.py＝生产单列表/详情口，misc.py＝另两条出片列表口；
        # 全仓只有这两处写 board_date（`app/asset_main.py` 根本不碰序列化，别挂它）。
        "app/services/asset_serializers.py",
        "app/api/assets/misc.py",
    ],
)
def test_board_date_uses_board_local_iso(rel_path: str):
    """board_date 必须按板面本地时区序列化，不得回落到 utc_iso（静态守卫）。"""
    src = (BACKEND_DIR / rel_path).read_text(encoding="utf-8")
    assert "board_local_iso" in src, f"{rel_path} 丢了 board_local_iso 的 import/使用"
    assert '"board_date": utc_iso(p.board_date)' not in src, (
        f"{rel_path} 仍有按 UTC 序列化的 board_date——16:00 后前端会显示前一天"
    )
    # 正向断言：确实在调用（只留 import 不算接线，11-27 那次漏的就是接线）
    assert "board_local_iso(p.board_date)" in src, f"{rel_path} 只 import 未接线"


def test_asset_stack_files_are_tracked():
    """独立部署轨道的四件现网独有产物必须在库里（缺一件＝新机器起不了素材栈）。"""
    repo = BACKEND_DIR.parent
    for rel_path in (
        "backend/app/asset_main.py",
        "deploy/nginx-asset.conf",
        "docker-compose.asset.yml",
        "scripts/seed_asset_cookie_key.sh",
    ):
        assert (repo / rel_path).is_file(), f"回收产物缺失：{rel_path}"
    asset_compose = (repo / "docker-compose.asset.yml").read_text(encoding="utf-8")
    assert "app.asset_main:app" in asset_compose
    assert "ASSET_API_MODE: external" in asset_compose or "ASSET_API_MODE:  external" in asset_compose
