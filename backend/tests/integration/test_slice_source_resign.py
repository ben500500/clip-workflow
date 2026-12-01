"""F172 素材 presigned URL 重签端点集成测试（SQLite 临时库，端点级）。

缺陷（2026-11-30 实测）：投递时烤进 Redis 消息的 source/cover/badge/hook/outro
预签名 GET URL 有效期只有 7200 秒。任务被看门狗判卡死后 `requeueStuckTask` 沿用
**同一份 task JSON** 重投，节点重新认领时消息里的 URL 早已过期，下载第一步 40 ms
就报「下载素材失败: HTTP 403」二次死亡。Go 侧新增的 `downloadMaterial` 在 403 时会
调本端点重签一次，所以这里钉住端点自身的契约：

  A. 鉴权/入参闸门：token 无效 401、task_id 非 UUID 400、任务不存在 404
  B. 签发口径与 `_publish_to_worker` 逐字对齐：源用 `source_bucket or MINIO_BUCKET_RAW`，
     封面/角标/钩子/片尾一律 `MINIO_BUCKET_RAW`，有效期同为 7200 秒
  C. `hook_video_keys` 优先于 `hook_video_key`，且**保持列表原序**——
     `hook_assignments` 按下标引用钩子，重排就等于给成品配错钩子
  D. 角标的 position/width/offset/opacity 原样带回（Worker 只换 URL 也要能对齐）
  E. 没配的素材回 null/空串，绝不能凭空造 URL
  F. 响应形状与投递 payload 的素材子结构同形（Worker 侧可原地覆盖）

与 test_slice_shard_fanout.py 同一套 SQLite 装配（PGUUID-on-sqlite 编译钩子 +
独立引擎替换 + 临时库硬断言）。无 pytest 时可直接 `python3 本文件` 跑。
"""
import asyncio
import os
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

try:
    import pytest  # noqa: F401
except ImportError:  # pragma: no cover
    pytest = None

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

_TMP_DB = tempfile.mktemp(suffix=".db", prefix="slice_source_resign_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP_DB}"
os.environ["JWT_SECRET"] = "t" * 64
os.environ["MINIO_ACCESS_KEY"] = "test"
os.environ["MINIO_SECRET_KEY"] = "testtest"

from sqlalchemy.dialects.postgresql import UUID as _PGUUID
from sqlalchemy.ext.compiler import compiles


@compiles(_PGUUID, "sqlite")
def _pg_uuid_on_sqlite(type_, compiler, **kw):  # pragma: no cover
    return "CHAR(36)"


import app.database as dbmod
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_TEST_DB_URL = f"sqlite+aiosqlite:///{_TMP_DB}"
_test_engine = create_async_engine(_TEST_DB_URL)
dbmod.engine = _test_engine
dbmod.async_session_factory = async_sessionmaker(
    _test_engine, class_=AsyncSession, expire_on_commit=False
)

from app.config import settings
from app.database import Base
from app.main import app
from app.models.models import Episode, Project, SliceTask

_TMP_DIR = os.path.abspath(tempfile.gettempdir())


def _assert_disposable_test_engine() -> None:
    """破坏性操作只允许发生在临时目录下的 sqlite 测试库（绝不可能碰到生产库）。"""
    eng = dbmod.engine
    if eng.url.get_backend_name() != "sqlite":
        raise RuntimeError(f"拒绝执行 drop_all：后端 {eng.url.get_backend_name()!r} 非 sqlite")
    db_path = os.path.abspath(eng.url.database or "")
    if not db_path or _TMP_DIR != os.path.commonpath([db_path, _TMP_DIR]):
        raise RuntimeError(f"拒绝执行 drop_all：库路径 {db_path!r} 不在临时目录下")
    if not os.path.basename(db_path).startswith("slice_source_resign_"):
        raise RuntimeError("拒绝执行 drop_all：库文件名无本测试库标记")


async def _reset_db() -> None:
    # 运行期重绑：别的集成测试在收集期可能覆盖过 dbmod.engine（后导入者生效）
    dbmod.engine = _test_engine
    dbmod.async_session_factory = async_sessionmaker(
        _test_engine, class_=AsyncSession, expire_on_commit=False
    )
    _assert_disposable_test_engine()
    async with _test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


async def _make_task(**cols) -> str:
    """建 项目+剧集 + 一条 SliceTask（列按用例需要传），返回 task_id 字符串。"""
    await _reset_db()
    async with dbmod.async_session_factory() as s:
        proj = Project(id=uuid.uuid4(), name="p-resign", status="active")
        s.add(proj)
        await s.flush()
        ep = Episode(id=uuid.uuid4(), project_id=proj.id, title="ep-resign",
                     status="uploaded")
        s.add(ep)
        await s.flush()
        row = SliceTask(id=uuid.uuid4(), episode_id=ep.id, mode="dedupe",
                        status="pending", cutlist="", intervals="", **cols)
        s.add(row)
        await s.commit()
        return str(row.id)


def _fake_presign():
    """按 (bucket, key) 回可断言的假 URL，顺带把签发调用按序记下来。

    真实 get_presigned_url 会打 MinIO，测试环境没有——而且**断言它用的是哪个桶、
    多长有效期、按什么顺序签哪些 key** 才是这些用例的重点（B/C/D 组），
    所以必须拦在函数边界上而不是真去签名。
    假 URL 形如 http://minio.test/<bucket>/<key>?e=<expires>&n=<第几次签发>。
    """
    calls = []

    async def _sign(bucket, object_key, expires_seconds=3600, **kw):
        calls.append({"bucket": bucket, "key": object_key, "expires": expires_seconds})
        return f"http://minio.test/{bucket}/{object_key}?e={expires_seconds}&n={len(calls)}"

    return _sign, calls


async def _get(task_id, token="tok-1", verify=True):
    _sign, calls = _fake_presign()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch("app.api.slice._verify_worker_token", AsyncMock(return_value=verify)), \
             patch("app.api.slice.get_presigned_url", _sign):
            resp = await client.get(
                f"/api/slice-tasks/{task_id}/source-urls",
                headers={"X-Worker-Token": token},
            )
    return resp, calls


def _run(coro):
    return asyncio.run(coro)


def _keys(calls):
    return [c["key"] for c in calls]


# ── A 组：鉴权与入参闸门 ──────────────────────────────────────────────────
def test_a1_bad_token_is_401():
    tid = _run(_make_task(source_file_key="raw/a.mp4", source_bucket="raw-footage"))
    resp, calls = _run(_get(tid, verify=False))
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "无效的 Worker Token"
    # 鉴权失败必须**先于**任何签发（不能白烧 MinIO 调用）
    assert calls == [], f"未鉴权就签发了: {calls}"


def test_a2_invalid_uuid_is_400():
    _run(_make_task(source_file_key="raw/a.mp4"))
    resp, calls = _run(_get("not-a-uuid"))
    assert resp.status_code == 400, resp.text
    assert calls == []


def test_a3_missing_task_is_404():
    _run(_make_task(source_file_key="raw/a.mp4"))
    resp, calls = _run(_get(str(uuid.uuid4())))
    assert resp.status_code == 404, resp.text
    assert calls == []


# ── B 组：签发口径与 _publish_to_worker 对齐 ──────────────────────────────
def test_b1_source_bucket_and_expiry():
    tid = _run(_make_task(source_file_key="raw/b.mp4", source_bucket="sliced"))
    resp, calls = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    assert calls == [{"bucket": "sliced", "key": "raw/b.mp4", "expires": 7200}], calls
    assert resp.json()["source"]["url"].startswith("http://minio.test/sliced/raw/b.mp4")
    assert resp.json()["expires_seconds"] == 7200


def test_b2_source_bucket_falls_back_to_raw_bucket():
    """source_bucket 为空（历史行）时必须回退 MINIO_BUCKET_RAW，与投递路径同口径。"""
    tid = _run(_make_task(source_file_key="raw/c.mp4", source_bucket=None))
    resp, calls = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    assert calls[0]["bucket"] == settings.MINIO_BUCKET_RAW, calls


def test_b3_auxiliary_assets_use_raw_bucket():
    tid = _run(_make_task(
        source_file_key="raw/src.mp4", source_bucket="sliced",
        cover_image_key="raw/cover.jpg",
        badges_config=[{"file_key": "raw/b1.png", "position": "top-right",
                        "width": 120, "offset": 8, "opacity": 0.7}],
        hook_video_keys=["raw/h0.mp4"],
        outro_video_key="raw/outro.mp4",
    ))
    resp, calls = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    by_key = {c["key"]: c for c in calls}
    assert by_key["raw/src.mp4"]["bucket"] == "sliced"
    for k in ("raw/cover.jpg", "raw/b1.png", "raw/h0.mp4", "raw/outro.mp4"):
        assert by_key[k]["bucket"] == settings.MINIO_BUCKET_RAW, (k, by_key[k])
        assert by_key[k]["expires"] == 7200, by_key[k]


# ── C 组：钩子取数优先级与顺序（下标即契约） ──────────────────────────────
def test_c1_hook_keys_win_over_single_key():
    tid = _run(_make_task(
        source_file_key="raw/src.mp4",
        hook_video_key="raw/single.mp4",
        hook_video_keys=["raw/k0.mp4", "raw/k1.mp4", "raw/k2.mp4"],
    ))
    resp, calls = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    assert _keys(calls) == ["raw/src.mp4", "raw/k0.mp4", "raw/k1.mp4", "raw/k2.mp4"], calls
    paths = [h["url"].split("?")[0] for h in resp.json()["hook"]]
    assert paths == [f"http://minio.test/{settings.MINIO_BUCKET_RAW}/raw/k{i}.mp4"
                     for i in range(3)], paths
    assert "raw/single.mp4" not in _keys(calls), "hook_video_keys 非空时不应再签单钩子"


def test_c2_single_hook_key_used_when_no_folder():
    tid = _run(_make_task(source_file_key="raw/src.mp4", hook_video_key="raw/single.mp4"))
    resp, _ = _run(_get(tid))
    body = resp.json()
    assert len(body["hook"]) == 1 and "raw/single.mp4" in body["hook"][0]["url"]


def test_c3_order_preserved_with_multiple_hooks():
    """乱序重排会让 hook_assignments 把成品配错钩子——顺序必须与库里的列表一致。"""
    order = ["raw/z.mp4", "raw/a.mp4", "raw/m.mp4"]
    tid = _run(_make_task(source_file_key="raw/src.mp4", hook_video_keys=order))
    resp, calls = _run(_get(tid))
    hook_keys = [c["key"] for c in calls if c["key"] in order]
    assert hook_keys == order, hook_keys
    urls = [h["url"] for h in resp.json()["hook"]]
    assert [u.split("?")[0].rsplit("/", 1)[1] for u in urls] == [k.rsplit("/", 1)[1] for k in order]


# ── D 组：角标非 URL 字段原样带回 ─────────────────────────────────────────
def test_d1_badge_metadata_roundtrip():
    tid = _run(_make_task(
        source_file_key="raw/src.mp4",
        badges_config=[
            {"file_key": "raw/b0.png", "position": "bottom-left", "width": 200,
             "offset": 12, "opacity": 0.65},
            # 未显式给 position → 与投递路径一致回退 top-left
            {"file_key": "raw/b1.png"},
        ],
    ))
    resp, _ = _run(_get(tid))
    badges = resp.json()["badges"]
    assert len(badges) == 2, badges
    assert badges[0]["position"] == "bottom-left" and badges[0]["width"] == 200
    assert badges[0]["offset"] == 12 and abs(badges[0]["opacity"] - 0.65) < 1e-9
    assert badges[0]["url"].endswith("raw/b0.png?e=7200&n=2")
    assert badges[1]["position"] == "top-left"
    assert badges[1]["width"] is None and badges[1]["offset"] is None


# ── E 组：没配的素材绝不能凭空造 URL ─────────────────────────────────────
def test_e1_only_source():
    tid = _run(_make_task(source_file_key="raw/only.mp4", source_bucket="raw-footage"))
    resp, calls = _run(_get(tid))
    body = resp.json()
    assert len(calls) == 1, calls
    assert body["cover"] is None and body["hook"] is None
    assert body["outro"] is None and body["badges"] is None
    assert body["source"]["url"]


def test_e2_task_without_source_returns_empty_source_url():
    """源缺失（理论上不该发生，但 Worker 会拿空串判「素材地址为空」）→ 200 + 空串。"""
    tid = _run(_make_task(source_file_key=None))
    resp, calls = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"]["url"] == ""
    assert calls == []


def test_e3_badge_without_file_key_is_skipped():
    """脏行（缺 file_key）不能让端点 500——跳过该角标而不是抛 KeyError。"""
    tid = _run(_make_task(
        source_file_key="raw/src.mp4",
        badges_config=[{"file_key": "raw/ok.png"}, {"position": "top-left"}],
    ))
    resp, _ = _run(_get(tid))
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["badges"]) == 1, resp.json()["badges"]


# ── F 组：形状与投递 payload 同形（Go 侧原地覆盖的前提） ──────────────────
def test_f1_payload_shape_matches_dispatch():
    tid = _run(_make_task(
        source_file_key="raw/src.mp4", source_bucket="raw-footage",
        cover_image_key="raw/cover.jpg", outro_video_key="raw/outro.mp4",
        hook_video_keys=["raw/h0.mp4"], badges_config=[{"file_key": "raw/b0.png"}],
    ))
    resp, _ = _run(_get(tid))
    body = resp.json()
    assert set(body) == {"source", "cover", "hook", "outro", "badges", "expires_seconds"}, set(body)
    assert set(body["source"]) == {"url"}
    assert set(body["cover"]) == {"url"}
    assert set(body["badges"][0]) == {"url", "position", "width", "offset", "opacity"}
    assert all(set(h) == {"url"} for h in body["hook"])


if __name__ == "__main__":  # pragma: no cover
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            print(f"== {name}")
            fn()
            print("   OK")
    print("ALL PASS")
