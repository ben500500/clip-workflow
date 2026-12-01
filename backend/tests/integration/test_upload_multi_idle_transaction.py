"""1201 缺陷守卫：多视频合并上传期间不得存在「开着却不碰库」的事务。

现网事实（12-01，项目 15b5abfa 玄门奶爸 1–20 集混规格合并）：
PG 侧 `idle_in_transaction_session_timeout = 60000 ms`（现网 `pg_settings` 实查，
`idle_session_timeout` 为 0）。该请求墙钟 **398 秒**，而事务自
`SELECT max(episode_no)` 起一直开着、期间一次库都不碰 ⇒ 连接被服务端杀掉，
`backend/app/api/upload.py` 末尾的 `db.flush()` 抛
`sqlalchemy.exc.InterfaceError: connection is closed`：
成品已经落到 MinIO（505.7MB 实测可拉、freezedetect 全片零定格），
**episodes 行却没写进去**，接口回 500。同规格走 `[copy-concat] 免重编码` 只要几秒，
所以这个坑一直潜伏，混规格重编码才把它暴露出来。

本用例不真等 60 秒，而是把规则本身钉住：
**重活（合并 / 传对象存储 / 音画校验）执行期间，请求会话必须处于「无开启事务」状态。**
实现方式是给 SQLAlchemy 同步 Session 挂 after_begin / after_commit / after_rollback
三个事件跟踪事务开关，再在重活替身入口检查——事务还开着就按 PG 的方式抛
`InterfaceError`（照抄现网症状，让接口像生产一样 500）。

A/B 判据（同一用例喂两版代码）：
  A 新代码（重活前 commit、逐集 commit）  → 201，violations 为空，时长等列落库；
  B `git show HEAD:backend/app/api/upload.py`（单个长事务）→ 合并 fake 一进来就
    看到事务仍开着 → 500，violations 非空。
只有 B 真红了，才说明用例钉住了缺陷而不是空转。

运行：cd backend && python -m pytest tests/integration/test_upload_multi_idle_transaction.py -v
"""

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

try:  # 允许在未安装 pytest 的环境下直接 python 运行
    import pytest  # noqa: F401
except ImportError:  # pragma: no cover
    pytest = None

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

_TMPDIR = Path(tempfile.mkdtemp(prefix="upload-multi-idle-"))
_DB_PATH = _TMPDIR / "upload_multi_idle.db"
_DB_URL = f"sqlite+aiosqlite:///{_DB_PATH}"

_TEST_ENV = {
    "DATABASE_URL": _DB_URL,
    "JWT_SECRET": "t" * 64,
    "MINIO_ACCESS_KEY": "test",
    "MINIO_SECRET_KEY": "testtest",
}

# 重编码合并的成品在本用例里不重要，但 `os.path.getsize` 会读它，给个非零体积
MERGED_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024


class _EnvOverride:
    def __init__(self, values):
        self._values = values
        self._saved = {}

    def __enter__(self):
        for k, v in self._values.items():
            self._saved[k] = os.environ.get(k)
            os.environ[k] = v
        return self

    def __exit__(self, *_exc):
        for k, prev in self._saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        return False


for _k, _v in _TEST_ENV.items():
    if _k != "DATABASE_URL":  # 与兄弟用例同口径：库地址只在导入期用 _EnvOverride 注入
        os.environ.setdefault(_k, _v)


def _cleanup_tmpdir():
    shutil.rmtree(_TMPDIR, ignore_errors=True)


import atexit as _atexit  # noqa: E402

_atexit.register(_cleanup_tmpdir)

from sqlalchemy import event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID as _PGUUID  # noqa: E402
from sqlalchemy.exc import InterfaceError  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session as SyncSession  # noqa: E402


@compiles(_PGUUID, "sqlite")
def _pg_uuid_on_sqlite(type_, compiler, **kw):  # pragma: no cover - 编译期钩子
    return "CHAR(36)"


with _EnvOverride(_TEST_ENV):
    import app.database as dbmod
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.auth import get_password_hash
    from app.database import Base
    from app.main import app
    from app.models.models import Project, User

_test_engine = create_async_engine(_DB_URL)

PASSWORD = "pw123456"
UPLOADER = "multi_upload_op"

# ── 事务空闲探针 ────────────────────────────────────────────────────────────────
# 一个请求只有一条会话：`get_current_user` 与 `upload_multi` 都 `Depends(get_db)`，
# FastAPI 的依赖缓存保证两处拿到同一个 session，所以全局开关足够。
_probe = {"tx_open": False, "violations": []}


def _after_begin(session, transaction, connection):
    _probe["tx_open"] = True


def _after_commit(session):
    _probe["tx_open"] = False


def _after_rollback(session):
    _probe["tx_open"] = False


# 事件监听只在用例期间挂（_install_probe / _uninstall_probe），避免污染同进程其它测试。


def _install_probe():
    _probe["tx_open"] = False
    _probe["violations"] = []
    event.listen(SyncSession, "after_begin", _after_begin)
    event.listen(SyncSession, "after_commit", _after_commit)
    event.listen(SyncSession, "after_rollback", _after_rollback)


def _uninstall_probe():
    # 用例 finally 已经摘过一次，atexit 再摘时「没有监听器」是正常状态，别抛异常
    for ident, fn in (
        ("after_begin", _after_begin),
        ("after_commit", _after_commit),
        ("after_rollback", _after_rollback),
    ):
        try:
            event.remove(SyncSession, ident, fn)
        except Exception:
            pass


_atexit.register(_uninstall_probe)


def _guard(label: str) -> None:
    """重活入口检查：事务还开着就等于生产上那条连接即将被 PG 掐死。"""
    if _probe["tx_open"]:
        _probe["violations"].append(label)
        # 照抄现网症状：事务空闲 60 秒 → 服务端杀连接 → 下一条语句 InterfaceError
        raise InterfaceError(
            f"{label} 期间事务空闲被服务端掐断（模拟 idle_in_transaction_session_timeout=60s）",
            {},
            RuntimeError("connection is closed"),
        )


def _run(coro):
    return asyncio.run(coro)


async def _bootstrap():
    # 硬闸门：本用例开头就是 drop_all，跑错库等于清生产。带生产 env 复跑时这一步必须挡住。
    from app.config import settings as _st

    if not str(_st.DATABASE_URL).startswith("sqlite"):
        raise RuntimeError(
            f"守卫用例只允许跑在 sqlite 上，当前 DATABASE_URL={_st.DATABASE_URL}；"
            "用 `-e DATABASE_URL=sqlite+aiosqlite:////tmp/idle_test.db` 复跑"
        )

    _TMPDIR.mkdir(parents=True, exist_ok=True)  # sqlite 文件所在目录（1201 曾误在导入期删掉）
    dbmod.engine = _test_engine
    dbmod.async_session_factory = async_sessionmaker(
        _test_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with _test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with dbmod.async_session_factory() as s:
        s.add(User(
            id=uuid.uuid4(), username=UPLOADER, password_hash=get_password_hash(PASSWORD),
            display_name="Op", role="operator", data_scope="own", is_active=True,
        ))
        await s.commit()


async def _make_project(name: str) -> uuid.UUID:
    pid = uuid.uuid4()
    async with dbmod.async_session_factory() as s:
        s.add(Project(id=pid, name=name, description="守卫用例", config={}, created_by=None))
        await s.commit()
    return pid


async def _client_and_token():
    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test", timeout=60)
    r = await client.post("/api/auth/login", json={"username": UPLOADER, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client, r.json()["access_token"]


async def _episodes_of(project_id):
    from app.models.models import Episode

    async with dbmod.async_session_factory() as s:
        rows = (
            await s.execute(
                select(Episode).where(Episode.project_id == project_id).order_by(Episode.episode_no)
            )
        ).scalars().all()
        return [
            {
                "title": e.title,
                "episode_no": e.episode_no,
                "duration": e.duration,
                "resolution": e.resolution,
                "fps": e.fps,
                "file_size": e.file_size,
                "status": e.status,
                "source_file_key": e.source_file_key,
            }
            for e in rows
        ]


async def _project_count(name: str) -> int:
    from sqlalchemy import func

    async with dbmod.async_session_factory() as s:
        return (
            await s.execute(select(func.count()).select_from(Project).where(Project.name == name))
        ).scalar_one()


def _fake_heavy_steps(*, upload_error=None, upload_fail_after=0):
    """把「合并 / 传 MinIO / 音画校验 / 探测」四个重活换成带探针的替身。

    每个替身入口先 `_guard()`：此刻事务还开着就复现现网 500。
    `upload_error` / `upload_fail_after` 用来造「中途失败」的路径。
    """
    state = {"uploaded": 0}

    async def fake_concat(paths, out_path, notes=None):
        _guard("合并重编码")
        await asyncio.sleep(0)  # 真实混规格合并在这里要跑几分钟
        if notes is not None:
            notes.append("[concat] mock：混规格已按首段 30fps 归一")
        Path(out_path).write_bytes(MERGED_BYTES)
        return True

    async def fake_upload(bucket, key, path):
        _guard("对象存储上传")
        state["uploaded"] += 1
        await asyncio.sleep(0)  # 真实 505MB 上传在这里要几十秒～分钟
        if upload_error is not None:
            raise upload_error
        if upload_fail_after and state["uploaded"] > upload_fail_after:
            raise RuntimeError("mock 存储失败")
        return True

    async def fake_av_sync(path, threshold=0.5):
        _guard("音画同步校验")
        return {"ok": True, "diff": 0.0, "msg": ""}

    async def fake_dims(path):
        return (1080, 1918)

    def fake_probe_media(path):
        return {"fps": 30.0, "duration": 1495.664}

    return fake_concat, fake_upload, fake_av_sync, fake_dims, fake_probe_media


def _patches(fake_concat, fake_upload, fake_av_sync, fake_dims, fake_probe_media):
    """返回覆盖四个重活入口 + celery 压缩投递的 patch 列表。"""
    from app.utils import source_media

    celery_mock = MagicMock()
    return [
        patch("app.api.upload._ffmpeg_concat", new=fake_concat),
        patch("app.api.upload.upload_file_from_path", new=fake_upload),
        patch("app.api.upload._check_av_sync", new=fake_av_sync),
        patch("app.api.upload._probe_dimensions", new=fake_dims),
        patch.object(source_media, "probe_media", fake_probe_media),
        patch("app.celery.tasks.compress_episode_720p_task", celery_mock),
    ]


def _start(stack):
    for p in stack:
        p.start()


def _stop(stack):
    for p in reversed(stack):
        p.stop()


def _files(n: int):
    return [("files", (f"E{i:02d}.mp4", VIDEO_BYTES, "video/mp4")) for i in range(1, n + 1)]


async def _post_multi(client, token, *, files, data):
    """发一次多视频上传，把「未捕获的服务端异常」也收下来。

    ASGITransport 不像真实 uvicorn 那样把异常转成 500，而是原样抛出——生产里那正是
    500（12-01 现场就是 `InterfaceError: connection is closed`）。统一收下来才能
    让 A/B 两组都给出可读的断言消息，而不是让 B 组糊在一条 traceback 上。
    """
    try:
        resp = await client.post(
            "/api/upload/multi",
            headers={"Authorization": f"Bearer {token}"},
            files=files,
            data=data,
        )
        return resp, None
    except Exception as exc:  # noqa: BLE001 - 用例就是要看它抛不抛
        return None, exc


# ── 用例 ───────────────────────────────────────────────────────────────────────


def test_merge_upload_commits_before_heavy_and_persists_episode():
    """merge=true：重活前必须已结束事务，且 episodes 行带时长落库。"""

    async def scenario():
        await _bootstrap()
        _install_probe()
        pid = await _make_project("守卫-混规格合并")
        fakes = _fake_heavy_steps()
        stack = _patches(*fakes)
        _start(stack)
        try:
            client, token = await _client_and_token()
            resp, exc = await _post_multi(
                client, token,
                files=_files(20),
                data={
                    "project_id": str(pid),
                    "merge": "true",
                    "title": "玄门奶爸：下山退婚后，萌宝带我横扫豪门-NHJ",
                    "second_diff_detect": "true",
                },
            )
            assert exc is None, (
                f"重活期间事务被掐（旧代码缺陷）：{type(exc).__name__}: {exc}；"
                f"violations={_probe['violations']}"
            )
            assert resp.status_code == 201, f"接口 {resp.status_code}：{resp.text[:400]}"
            body = resp.json()
            assert len(body["episodes"]) == 1, body
            assert _probe["violations"] == [], f"重活期间存在开启的事务：{_probe['violations']}"
            rows = await _episodes_of(pid)
            assert len(rows) == 1, rows
            row = rows[0]
            # 落库面验收：时长/分辨率/帧率/体积四列都得有值（#62 那条缺陷的口径）
            assert row["duration"] == 1495.664, row
            assert row["resolution"] == "1080x1918", row
            assert row["fps"] == 30.0, row
            assert row["file_size"] == len(MERGED_BYTES), row
            assert row["status"] == "uploaded", row
            assert row["source_file_key"].startswith(f"raw-footage/{pid}/"), row
            await client.aclose()
        finally:
            _stop(stack)
            _uninstall_probe()

    _run(scenario())


def test_sequential_upload_has_no_idle_transaction_between_uploads():
    """merge=false：逐集写库必须一集一提交，别让下一集的大文件上传等空闲闸门。"""

    async def scenario():
        await _bootstrap()
        _install_probe()
        pid = await _make_project("守卫-逐集上传")
        fakes = _fake_heavy_steps()
        stack = _patches(*fakes)
        _start(stack)
        try:
            client, token = await _client_and_token()
            resp, exc = await _post_multi(
                client, token,
                files=_files(3),
                data={"project_id": str(pid), "merge": "false", "title": "守卫逐集"},
            )
            assert exc is None, (
                f"逐集口同样不许在重活期间留事务：{type(exc).__name__}: {exc}；"
                f"violations={_probe['violations']}"
            )
            assert resp.status_code == 201, f"接口 {resp.status_code}：{resp.text[:400]}"
            assert len(resp.json()["episodes"]) == 3, resp.json()
            assert _probe["violations"] == [], f"重活期间存在开启的事务：{_probe['violations']}"
            rows = await _episodes_of(pid)
            assert [x["episode_no"] for x in rows] == [1, 2, 3], rows
            assert all(x["duration"] for x in rows), rows
            await client.aclose()
        finally:
            _stop(stack)
            _uninstall_probe()

    _run(scenario())


def test_first_file_failure_removes_project_created_by_this_request():
    """早提交后 rollback 兜不住了：按名新建的项目若一集都没写出，必须回收。"""

    async def scenario():
        await _bootstrap()
        _install_probe()
        name = f"守卫-失败回收-{uuid.uuid4().hex[:8]}"
        fakes = _fake_heavy_steps(upload_error=RuntimeError("mock MinIO 挂了"))
        stack = _patches(*fakes)
        _start(stack)
        try:
            client, token = await _client_and_token()
            resp, exc = await _post_multi(
                client, token,
                files=_files(1),
                data={"project_name": name, "merge": "false"},
            )
            assert exc is not None or resp.status_code >= 500, "本用例要造一条失败路径"
            assert await _project_count(name) == 0, "上传失败却留下了空项目"
            await client.aclose()
        finally:
            _stop(stack)
            _uninstall_probe()

    _run(scenario())


def test_existing_project_failure_keeps_the_project():
    """传了 project_id 的失败路径不能顺手删掉别人的项目。"""

    async def scenario():
        await _bootstrap()
        _install_probe()
        name = f"守卫-保留既有项目-{uuid.uuid4().hex[:8]}"
        pid = await _make_project(name)
        fakes = _fake_heavy_steps(upload_error=RuntimeError("mock MinIO 挂了"))
        stack = _patches(*fakes)
        _start(stack)
        try:
            client, token = await _client_and_token()
            resp, exc = await _post_multi(
                client, token,
                files=_files(1),
                data={"project_id": str(pid), "merge": "false"},
            )
            assert exc is not None or resp.status_code >= 500, "本用例要造一条失败路径"
            assert await _project_count(name) == 1, "既有项目被误删"
            assert await _episodes_of(pid) == [], "失败路径不该留下剧集行"
            await client.aclose()
        finally:
            _stop(stack)
            _uninstall_probe()

    _run(scenario())


if __name__ == "__main__":
    import sys as _sys

    _sys.exit(pytest.main([__file__, "-v"]) if pytest else 1)
