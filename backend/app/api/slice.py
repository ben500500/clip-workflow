"""切片任务 API。

支持三种引擎分发方式：
- worker：通过 Redis Stream 将切片任务分发到分布式 Worker 节点（默认）
- local：单机同步执行（SLICE_ENGINE=local，不走队列，直接 await 引擎）
- celery：回退到 Celery 队列（兼容旧版，迁移期可回退）

Worker 完成/失败/进度均通过回调接口上报，回调与上传 URL 申请接口使用
每次任务生成的临时 Token 鉴权，防止伪造回调。

Phase 1 上帝类拆分：原「上帝类」slice.py（~2170 行）中的 Pydantic 模型、
引擎封装辅助函数、序列化器与 Worker/Celery 分发逻辑已拆入 `slice_helpers.py`，
本文件保留业务路由（router）与 Worker 回调路由（worker_router），职责更聚焦于路由。
"""
import asyncio
import json
from types import SimpleNamespace
import logging
import os
import re
import uuid
from datetime import datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

import httpx

from app.auth import get_current_user
from app.config import settings
from app.database import get_db, async_session_factory
from app.models.models import (
    Episode,
    SliceTask,
    SliceOutput,
    ClipCandidate,
    DetectedInterval,
    AutoClipProject,
    AutoClipRun,
    User,
    UserPreference,
)
from app.models.material import SystemConfig
from app.services.data_scope import check_project_access_by_episode
from app.utils.helpers import (
    utc_iso, generate_cutlist, build_clip_name, generate_intervals_file, format_time,
    map_cutlist_output_clip_ids, strip_output_extension,
)
from app.services.minio_service import (
    get_presigned_url,
    get_presigned_upload_url,
    ensure_bucket,
    list_files,
    delete_file,
    upload_file_from_path,
)
from app.services.redis_stream import (
    get_task_redis_status,
    mark_task_cancelled,
    remove_slice_task_from_streams,
    get_redis,
)
from app.api.slice_helpers import (
    BadgeItem,
    TextOverlayItem,
    build_shard_hook_assignments,
    get_slice_sharding_enabled,
    plan_shards_if_eligible,
    plan_shards_with_reason,
    recalc_parent_task_status,

    SliceRunRequest,
    SliceRunResponse,
    SliceTaskResponse,
    SliceOutputResponse,
    SliceTaskCallback,
    UserSliceConfigRequest,
    _serialize_task,
    _serialize_output,
    _resolve_engine,
    _ffprobe_duration,
    _build_watermark_config,
    _build_vert2horiz_config,
    _build_badges_config,
    _build_text_overlays_config,
    _build_subtitle_mask_config,
    _build_watermark_mask_config,
    _build_remotion_mix_config,
    _read_uploaded_subtitle,
    _resolve_source_subtitle_srt,
    _generate_subtitle_config,
    _not_detect_task,
    _acquire_concurrency_slot,
    _output_prefix,
    _refresh_episode_status,
    lock_existing_clip_ids,
    snapshot_candidate_clips,
    refine_clip_boundaries,
    _publish_to_worker,
    _dispatch_celery,
    _dispatch_local,
    _verify_worker_token,
)
# 后端兜底：无候选片段时复用 autoclip 的选点触发流程（仅 auto_autoclip_if_empty 分支导入使用，
# 无循环依赖：autoclip 模块不反向导入 slice）
from app.api.autoclip import AutoClipRunRequest, run_autoclip

# Remotion 混剪增强：任务创建时若启用了 remotion_mix_config，投递渲染任务到 remotion 队列
# （独立 worker-remotion 容器消费；REMOTION_ENABLED 关闭时任务内部直接跳过，零侵入）
from app.celery.remotion_tasks import run_remotion_mix_task

logger = logging.getLogger(__name__)

router = APIRouter()

# 供 Go slice-worker 回调使用的开放 router（走 X-Worker-Token 鉴权，而非用户 JWT），
# 在 main.py 中单独挂载、不套用户鉴权依赖。
worker_router = APIRouter()


# ──────────────────────────────────────────────
# API 端点
# ──────────────────────────────────────────────


@router.post("/slice/badge-upload")
async def upload_badge_image(
    file: UploadFile = File(...),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """上传角标图片（png/jpg/jpeg/webp/gif/bmp），存入 MinIO（raw-footage 桶 badge/ 前缀）。

    返回 file_key，前端将其纳入切片请求的 badges 列表。
    """
    # 注意：角标是图片，不能复用 validate_file_name（它按 ALLOWED_VIDEO_EXTENSIONS
    # 视频白名单校验，png/jpg 会被拒为 unsupported file type）。这里只做安全清洗
    # （取 basename、去路径穿越），扩展名白名单单独校验。
    import posixpath

    raw_name = file.filename or ""
    safe_name = posixpath.basename(raw_name.replace("\\", "/")).strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="empty file name")

    # 仅允许图片类型
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        raise HTTPException(status_code=400, detail="角标仅支持图片文件（png/jpg/jpeg/webp/gif/bmp）")

    upload_id = str(uuid.uuid4())
    local_path = f"/tmp/badge_upload/{upload_id}_{safe_name}"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    size = 0
    with open(local_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.UPLOAD_MAX_SIZE:
                out.close()
                os.unlink(local_path)
                raise HTTPException(status_code=413, detail="文件超过大小上限")
            out.write(chunk)

    if size == 0:
        os.unlink(local_path)
        raise HTTPException(status_code=400, detail="文件为空")

    # 角标图片存入 raw-footage 桶 badge/ 前缀
    file_key = f"badge/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(
        settings.MINIO_BUCKET_RAW,
        file_key,
        local_path,
        content_type=file.content_type or "image/png",
    )
    os.unlink(local_path)
    if not ok:
        raise HTTPException(status_code=500, detail="角标图片上传存储失败")

    return {
        "file_name": safe_name,
        "file_key": file_key,
        "file_size": size,
        "upload_id": upload_id,
    }


@router.get("/slice/badge-list")
async def list_saved_badges(
    current_user: Annotated[User, Depends(get_current_user)] = None,
):
    """列出历史保存的角标图片（raw-footage 桶 badge/ 前缀，按时间倒序，最多 200 条）。

    供前端「从已保存选择」直接复用历史角标，免反复上传。返回 file_key +
    预签名预览 URL（1 小时有效），前端点选后把 file_key 纳入 badges 列表即可。
    """
    from functools import partial

    from app.services.minio_service import _list_objects_sync, get_presigned_url

    try:
        loop = asyncio.get_event_loop()
        objects = await loop.run_in_executor(
            None, partial(_list_objects_sync, settings.MINIO_BUCKET_RAW, "badge/")
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"列举角标库失败: {e}")

    objects.sort(key=lambda o: o.get("last_modified") or "", reverse=True)
    items = []
    for o in objects[:200]:
        preview = await get_presigned_url(settings.MINIO_BUCKET_RAW, o["key"])
        items.append({
            "file_key": o["key"],
            "file_name": os.path.basename(o["key"]),
            "file_size": o.get("size"),
            "last_modified": o.get("last_modified"),
            "preview": preview,
        })
    return {"items": items}


@router.post("/slice/hook-upload")
async def upload_hook_video(
    file: UploadFile = File(...),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """上传钩子视频（mp4/avi/mov/mkv/webm），存入 MinIO（raw-footage 桶 hook/ 前缀）。

    返回 file_key，前端将其作为 hook_video_key 传入切片请求；
    切片引擎把钩子视频作为片头拼接在封面首帧与本体之间（[封面][钩子][本体]）。
    """
    # 钩子视频按视频白名单校验（与 validate_file_name 一致），并做安全清洗。
    import posixpath

    raw_name = file.filename or ""
    safe_name = posixpath.basename(raw_name.replace("\\", "/")).strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="empty file name")

    ext = os.path.splitext(safe_name)[1].lower()
    allowed_video = {e.strip().lower() for e in settings.ALLOWED_VIDEO_EXTENSIONS.split(",")}
    if ext not in allowed_video:
        raise HTTPException(status_code=400, detail=f"钩子仅支持视频文件（{settings.ALLOWED_VIDEO_EXTENSIONS}）")

    upload_id = str(uuid.uuid4())
    local_path = f"/tmp/hook_upload/{upload_id}_{safe_name}"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    size = 0
    with open(local_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.UPLOAD_MAX_SIZE:
                out.close()
                os.unlink(local_path)
                raise HTTPException(status_code=413, detail="文件超过大小上限")
            out.write(chunk)

    if size == 0:
        os.unlink(local_path)
        raise HTTPException(status_code=400, detail="文件为空")

    # 钩子视频归一化（2026-11-23 用户需求）：上传即统一到 720P@30 h264/aac，
    # 切片时若本体规格一致可直接流拷贝拼接（免重编码）。小文件秒级完成。
    try:
        from app.utils.source_media import probe_media, needs_normalize, normalize_media_file
        _p = probe_media(local_path)
        if _p and needs_normalize(_p):
            _norm = local_path + ".n.mp4"
            if normalize_media_file(local_path, _norm):
                os.replace(_norm, local_path)
                size = os.path.getsize(local_path)
                logger.info("钩子已归一化 720P@30：%s（原 %sx%s@%.0ffps）", safe_name, _p["width"], _p["height"], _p["fps"])
        elif _p:
            logger.info("钩子无需归一化 %s：已是 ≤720P@30", safe_name)
    except Exception as e:  # noqa: BLE001 - 归一化失败保留原始钩子
        logger.warning("钩子归一化异常 %s：%s（保留原始规格）", safe_name, e)

    # 钩子视频存入 raw-footage 桶 hook/ 前缀
    file_key = f"hook/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(
        settings.MINIO_BUCKET_RAW,
        file_key,
        local_path,
        content_type=file.content_type or "video/mp4",
    )
    os.unlink(local_path)
    if not ok:
        raise HTTPException(status_code=500, detail="钩子视频上传存储失败")

    return {
        "file_name": safe_name,
        "file_key": file_key,
        "file_size": size,
        "upload_id": upload_id,
    }


@router.post("/slice/hook-folder-upload")
async def upload_hook_folder(
    files: List[UploadFile] = File(...),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """上传整个钩子视频文件夹（多个视频），存入 MinIO（raw-footage 桶 hook/ 前缀）。

    需求：钩子视频选择改成选择文件夹，文件夹中含多个钩子视频，切片时按顺序循环取用。
    把所有文件统一存到同一个文件夹前缀 hook/<folder_id>/ 下，返回每个文件的
    file_key；前端将其作为 hook_video_keys 列表传入切片请求，引擎在每个成品
    切片时按顺序循环取一个钩子作为片头（round-robin，确保所有钩子都被用到）。
    """
    import posixpath

    folder_id = str(uuid.uuid4())
    allowed_video = {e.strip().lower() for e in settings.ALLOWED_VIDEO_EXTENSIONS.split(",")}
    uploaded: list = []
    errors: list = []

    for file in files:
        raw_name = file.filename or ""
        safe_name = posixpath.basename(raw_name.replace("\\", "/")).strip()
        if not safe_name:
            continue
        ext = os.path.splitext(safe_name)[1].lower()
        if ext not in allowed_video:
            errors.append(f"{safe_name}: 仅支持视频文件（{settings.ALLOWED_VIDEO_EXTENSIONS}）")
            continue

        local_path = f"/tmp/hook_upload/{folder_id}_{safe_name}"
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        size = 0
        try:
            with open(local_path, "wb") as out:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > settings.UPLOAD_MAX_SIZE:
                        out.close()
                        os.unlink(local_path)
                        raise HTTPException(status_code=413, detail=f"文件超过大小上限: {safe_name}")
                    out.write(chunk)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            errors.append(f"{safe_name}: 读取失败 {e}")
            if os.path.exists(local_path):
                os.unlink(local_path)
            continue

        if size == 0:
            if os.path.exists(local_path):
                os.unlink(local_path)
            errors.append(f"{safe_name}: 文件为空")
            continue

        # 文件夹钩子同样归一化 720P@30（与单钩子上传一致）
        try:
            from app.utils.source_media import probe_media as _pm, needs_normalize as _nn, normalize_media_file as _nm
            _p2 = _pm(local_path)
            if _p2 and _nn(_p2):
                _n2 = local_path + ".n.mp4"
                if _nm(local_path, _n2):
                    os.replace(_n2, local_path)
                    size = os.path.getsize(local_path)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{safe_name}: 归一化失败（保留原始规格） {e}")

        # 整个文件夹统一存到同一前缀 hook/<folder_id>/ 下
        file_key = f"hook/{folder_id}/{safe_name}"
        ok = await upload_file_from_path(
            settings.MINIO_BUCKET_RAW,
            file_key,
            local_path,
            content_type=file.content_type or "video/mp4",
        )
        if os.path.exists(local_path):
            os.unlink(local_path)
        if not ok:
            errors.append(f"{safe_name}: 上传存储失败")
            continue
        uploaded.append({
            "file_name": safe_name,
            "file_key": file_key,
            "file_size": size,
        })

    if not uploaded:
        raise HTTPException(
            status_code=400,
            detail="钩子文件夹中没有可用的视频文件" + (f"（{'；'.join(errors)}）" if errors else ""),
        )

    return {
        "folder_id": folder_id,
        "items": uploaded,
        "errors": errors,
    }




@router.post("/slice/outro-upload")
async def upload_outro_video(
    file: UploadFile = File(...),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """上传片尾视频（mp4/avi/mov/mkv/webm），存入 raw-footage 桶 outro/ 前缀。

    返回 file_key，前端作为 outro_video_key 传入切片请求；
    引擎把片尾视频拼接到每个成品末尾（[...][本体][片尾]），与钩子独立。
    上传后进入「已保存片尾库」，可跨剧集/项目复用。
    """
    import posixpath

    raw_name = file.filename or ""
    safe_name = posixpath.basename(raw_name.replace("\\", "/")).strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="empty file name")

    ext = os.path.splitext(safe_name)[1].lower()
    allowed_video = {e.strip().lower() for e in settings.ALLOWED_VIDEO_EXTENSIONS.split(",")}
    if ext not in allowed_video:
        raise HTTPException(status_code=400, detail=f"片尾仅支持视频文件（{settings.ALLOWED_VIDEO_EXTENSIONS}）")

    upload_id = str(uuid.uuid4())
    local_path = f"/tmp/outro_upload/{upload_id}_{safe_name}"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    size = 0
    with open(local_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.UPLOAD_MAX_SIZE:
                out.close()
                os.unlink(local_path)
                raise HTTPException(status_code=413, detail="文件超过大小上限")
            out.write(chunk)

    if size == 0:
        os.unlink(local_path)
        raise HTTPException(status_code=400, detail="文件为空")

    file_key = f"outro/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(
        settings.MINIO_BUCKET_RAW,
        file_key,
        local_path,
        content_type=file.content_type or "video/mp4",
    )
    os.unlink(local_path)
    if not ok:
        raise HTTPException(status_code=500, detail="片尾视频上传存储失败")

    return {"file_name": safe_name, "file_key": file_key, "file_size": size, "upload_id": upload_id}


@router.get("/slice/outro-videos")
async def list_outro_videos(
    current_user: Annotated[User, Depends(get_current_user)] = None,
):
    """列出已保存的片尾视频库（raw-footage 桶 outro/ 前缀），供前端下拉选择。"""
    try:
        objs = await list_files(settings.MINIO_BUCKET_RAW, prefix="outro/")
        items = [
            {"file_key": o.get("key"), "file_name": os.path.basename(o.get("key") or ""),
             "file_size": o.get("size") or 0, "last_modified": o.get("last_modified")}
            for o in (objs or [])
        ]
        items.sort(key=lambda x: x.get("last_modified") or "", reverse=True)
        return items
    except Exception as e:
        logger.warning("列片尾视频库失败: %s", e)
        return []


@router.get("/slice/raw-preview")
async def get_raw_preview_url(
    file_key: str = Query(..., description="raw-footage 桶内的文件 key（封面/钩子视频/角标等）"),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """为 raw-footage 桶内的已上传文件生成临时 presigned URL，供前端悬停预览封面/钩子视频。

    仅允许解析本桶内的文件，且 file_key 必须是上传类前缀（badge/ 封面角标、hook/ 钩子、
    subtitle/ 字幕等），避免泄露任意对象路径。返回内联可播放/可显示的 URL。
    """
    key = (file_key or "").strip()
    # 规范化并拒绝路径穿越（仅允许 raw-footage 桶内、形如 <前缀>/<文件名> 的相对 key）
    if not key or key.startswith("/") or ".." in key.split("/"):
        raise HTTPException(status_code=400, detail="非法的 file_key")
    top = key.split("/", 1)[0]
    allowed_prefixes = {"badge", "hook", "subtitle", "raw-footage"}
    if top not in allowed_prefixes:
        raise HTTPException(status_code=400, detail="仅支持预览已上传的封面/钩子/角标/字幕等文件")

    try:
        url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            key,
            expires_seconds=3600,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("raw-preview 生成 presigned URL 失败: %s", e)
        raise HTTPException(status_code=404, detail="文件不存在或无法访问")

    if not url:
        raise HTTPException(status_code=404, detail="文件不存在或无法访问")
    return {"file_key": key, "url": url}


async def upload_subtitle_file(
    file: UploadFile = File(...),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """上传字幕文件（srt/vtt），存入 MinIO（raw-footage 桶 subtitle/ 前缀）。

    返回 file_key，前端将其作为 subtitle_file_key 传入切片请求；
    提供字幕文件后，后端直接使用该字幕烧录，跳过 ASR 识别。
    """
    import posixpath

    raw_name = file.filename or ""
    safe_name = posixpath.basename(raw_name.replace("\\", "/")).strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="empty file name")

    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in (".srt", ".vtt"):
        raise HTTPException(status_code=400, detail="字幕仅支持 srt/vtt 文件")

    upload_id = str(uuid.uuid4())
    local_path = f"/tmp/subtitle_upload/{upload_id}_{safe_name}"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    size = 0
    with open(local_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.UPLOAD_MAX_SIZE:
                out.close()
                os.unlink(local_path)
                raise HTTPException(status_code=413, detail="文件超过大小上限")
            out.write(chunk)

    if size == 0:
        os.unlink(local_path)
        raise HTTPException(status_code=400, detail="文件为空")

    file_key = f"subtitle/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(
        settings.MINIO_BUCKET_RAW,
        file_key,
        local_path,
        content_type=file.content_type or "application/x-subrip",
    )
    os.unlink(local_path)
    if not ok:
        raise HTTPException(status_code=500, detail="字幕文件上传存储失败")

    return {
        "file_name": safe_name,
        "file_key": file_key,
        "file_size": size,
        "upload_id": upload_id,
    }


@router.get("/slice/preferences")
async def get_slice_preferences(
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """获取当前用户的切片个人配置（保存到个人账号，跨设备/浏览器持久化）。"""
    result = await db.execute(
        select(UserPreference).where(UserPreference.user_id == current_user.id)
    )
    pref = result.scalar_one_or_none()
    return {"slice_config": pref.slice_config if pref else None}


@router.put("/slice/preferences")
async def save_slice_preferences(
    data: UserSliceConfigRequest,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """保存当前用户的切片个人配置到个人账号。"""
    result = await db.execute(
        select(UserPreference).where(UserPreference.user_id == current_user.id)
    )
    pref = result.scalar_one_or_none()
    if pref:
        pref.slice_config = data.slice_config
    else:
        pref = UserPreference(user_id=current_user.id, slice_config=data.slice_config)
        db.add(pref)
    await db.commit()
    return {"ok": True, "slice_config": data.slice_config}


async def _resolve_slice_inputs(
    db: AsyncSession,
    eid: uuid.UUID,
    episode: Episode,
    data: SliceRunRequest,
    source_file_key: Optional[str],
    source_bucket: str,
    episode_id: str,
    current_user: Optional[User] = None,
) -> tuple:
    """解析源视频来源并生成 cutlist / intervals。

    返回 (source_file_key, source_bucket, cutlist, intervals_content, fallback_whole_video)。
    run_slice 三阶段之「输入解析」。
    """
    # 免审核一键切片：选点未产出候选片段时是否回退为整片切片（仅 auto_accept_all 分支会置 True）
    fallback_whole_video = False

    if data.video_path and not os.path.isfile(data.video_path):
        raise HTTPException(
            status_code=400,
            detail=f"video_path 指向的文件不存在: {data.video_path}",
        )
    if not data.video_path and not source_file_key:
        raise HTTPException(
            status_code=400,
            detail="Episode has no source file. Upload a video first or provide video_path.",
        )

    # ── 快速转换：跳过 AI 选点/区间检测，直接整片应用下方配置转换输出 ──
    if data.no_cut:
        # 无需候选片段/区间，整段源视频作为单个片段处理。
        # 时长优先取剧集已探测的 duration；缺失时下载源视频用 ffprobe 探测，
        # 保证「快速转换」在尚未做过选点（episode.duration 为空）时也能直接出片。
        duration = episode.duration
        if not duration:
            if data.video_path and os.path.isfile(data.video_path):
                duration = _ffprobe_duration(data.video_path)
            elif source_file_key:
                from app.services.minio_service import download_to_file
                local_path = (
                    f"/tmp/nocut_{uuid.uuid4().hex}"
                    f"{os.path.splitext(source_file_key)[1] or '.mp4'}"
                )
                try:
                    if await download_to_file(source_bucket, source_file_key, local_path):
                        duration = _ffprobe_duration(local_path)
                finally:
                    if os.path.isfile(local_path):
                        try:
                            os.unlink(local_path)
                        except OSError:
                            pass
        if not duration or float(duration) <= 0:
            raise HTTPException(
                status_code=400,
                detail="该剧集未记录视频时长，且探测源视频时长失败，无法快速转换。请重新上传视频。",
            )
        cutlist = f"{format_time(0.0)} {format_time(float(duration))} {build_clip_name(episode.title if episode else None, 1)}"
        intervals_content = ""

    # ── 成品重新剪辑：以某个切片输出（成品）为源，重新裁剪出一个新片段 ──
    elif data.output_id:
        if data.video_path:
            raise HTTPException(
                status_code=400,
                detail="指定 output_id 重新剪辑时不能同时传 video_path",
            )
        try:
            out_id = uuid.UUID(data.output_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="output_id 格式不合法")

        out_res = await db.execute(select(SliceOutput).where(SliceOutput.id == out_id))
        output = out_res.scalar_one_or_none()
        if not output:
            raise HTTPException(status_code=404, detail="输出文件不存在")

        # 校验输出属于当前剧集
        out_task_res = await db.execute(select(SliceTask).where(SliceTask.id == output.task_id))
        out_task = out_task_res.scalar_one_or_none()
        if not out_task or str(out_task.episode_id) != str(eid):
            raise HTTPException(status_code=400, detail="输出文件不属于当前剧集")
        if not output.file_key:
            raise HTTPException(status_code=400, detail="输出文件缺少存储对象，无法重新剪辑")

        src_duration = output.duration or episode.duration or 0.0
        start = data.cut_start if data.cut_start is not None else 0.0
        end = data.cut_end if data.cut_end is not None else src_duration
        if start < 0 or end <= start:
            raise HTTPException(
                status_code=400,
                detail="剪辑区间不合法：需要 0 <= 开始时间 < 结束时间",
            )

        source_file_key = output.file_key
        source_bucket = settings.MINIO_BUCKET_SLICED
        cutlist = f"{format_time(start)} {format_time(end)} {build_clip_name(episode.title if episode else None, 1)}"
        intervals_content = ""
    else:
        # Generate cutlist from accepted clips
        clips_result = await db.execute(
            select(ClipCandidate).where(
                ClipCandidate.episode_id == eid,
                ClipCandidate.status == "accepted",
            )
        )
        accepted_clips = clips_result.scalars().all()

        if data.auto_accept_all:
            # 免审核一键切片：不要求审核通过，直接把所有候选片段纳入切片
            all_clips_result = await db.execute(
                select(ClipCandidate)
                .where(ClipCandidate.episode_id == eid)
                .order_by(ClipCandidate.clip_index.asc().nullslast())
            )
            all_clips = all_clips_result.scalars().all()
            if not all_clips:
                # 竞态防护：autoclip 服务标 completed 先于候选写入本库（celery 回调
                # _save_autoclip_results 滞后约 1-2s），一键切片在选点刚完成时可能查到
                # 空候选 → 静默回退整片（表现为「选点 N 个高光、切片只出 1 个整片」）。
                # 短轮询等待候选落库（最多 ~20s），消除竞态窗口。
                for _ in range(10):
                    await asyncio.sleep(2)
                    retry_result = await db.execute(
                        select(ClipCandidate)
                        .where(ClipCandidate.episode_id == eid)
                        .order_by(ClipCandidate.clip_index.asc().nullslast())
                    )
                    retry_clips = retry_result.scalars().all()
                    if retry_clips:
                        logger.info(
                            "Episode %s 选点候选已落库（等待 %d 轮），纳入 %d 个候选",
                            eid, _, len(retry_clips),
                        )
                        all_clips = retry_clips
                        break
            if not all_clips and data.slice_autoclip_run_id:
                # 从选点历史恢复候选：最近一次选点失败会清空候选（regenerate 创建新
                # project 后即删旧候选），此时即使用户选了之前成功的选点历史仍会因
                # 无候选报错。用指定 run 的选点结果恢复候选后再切片。
                restored = await _restore_clips_from_run(
                    db, eid, data.slice_autoclip_run_id, current_user
                )
                if restored:
                    all_clips = restored
                    logger.info(
                        "Episode %s 已从选点历史 %s 恢复 %d 个候选片段",
                        eid, data.slice_autoclip_run_id, len(restored),
                    )
            if data.auto_autoclip_if_empty and (not all_clips or data.autoclip_force):
                # 后端兜底：无候选片段时自动补一轮 AI 选点（复用 autoclip run 流程），
                # 等待选点完成后重新取候选再切片——前端提交即走、关窗口安全。
                #
                # 事务安全（P0，Issue #236）：本分支复用接口主事务 db 调用 run_autoclip
                # 后再长轮询，若复用同一 db 事务，run_autoclip 末尾 flush 开启的新事务会
                # 持 autoclip_runs 的 RowExclusiveLock 跨最长 10 分钟轮询悬挂，挡死
                # worker-selection 的 UPDATE（statement_timeout）→ 任务死在 pending。
                # 因此：调用前先提交主事务，轮询改用独立 session（每轮 rollback），
                # 任何路径（成功/异常/超时）都不把事务带锁悬挂。
                logger.info(
                    "Episode %s 无候选片段，自动补一轮 AI 选点（后端兜底）", eid
                )
                # 先提交接口主事务，避免与 run_autoclip 的写操作混在同一事务里
                #（共享事务会让 autoclip_runs 锁延续到后续长轮询）
                await db.commit()
                try:
                    await run_autoclip(
                        episode_id,
                        AutoClipRunRequest(config=data.autoclip_config),
                        current_user,
                        db,
                    )
                except HTTPException as e:
                    # 选点触发失败（如 autoclip 服务不可达）不阻断，继续走整片回退/报错分支；
                    # 回滚 run_autoclip 中途可能留下的未提交事务，确保不悬挂锁
                    await db.rollback()
                    logger.warning(
                        "Episode %s 自动补选点触发失败: %s", eid, e.detail
                    )
                else:
                    # run_autoclip 末尾 flush 会开启新事务并持有 autoclip_runs 锁，
                    # 先提交把锁释放，再开始轮询（轮询改独立 session，不再复用主事务）
                    await db.commit()
                    # 轮询等待选点完成（最长 ~10 分钟，每 5s 查一次 DB 状态）
                    # 用独立 session，每轮结束 rollback 归还事务，避免主事务跨轮询悬挂
                    async with async_session_factory() as poll:
                        # 双配模式（autoclip_force）选点全程 15-25 分钟，10 分钟轮询上限
                        # 会在选点进行中就放弃等待 → 整片回退（2026-11-23 实测），放宽到 45 分钟
                        poll_rounds = 540 if data.autoclip_force else 120
                        for _ in range(poll_rounds):
                            await asyncio.sleep(5)
                            st_result = await poll.execute(
                                select(AutoClipProject.pipeline_status).where(
                                    AutoClipProject.episode_id == eid
                                )
                            )
                            st = st_result.scalar_one_or_none()
                            # 每轮结束 rollback，不留空事务跨轮悬挂（读多轮无需保留状态）
                            await poll.rollback()
                            if st in ("completed", "failed"):
                                break
                    # 重新取候选（含竞态：选点标 completed 后候选落库约滞后 1-2s）
                    for _ in range(10):
                        retry_result = await db.execute(
                            select(ClipCandidate)
                            .where(ClipCandidate.episode_id == eid)
                            .order_by(ClipCandidate.clip_index.asc().nullslast())
                        )
                        all_clips = retry_result.scalars().all()
                        if all_clips:
                            break
                        await asyncio.sleep(2)
                    if all_clips:
                        logger.info(
                            "Episode %s 自动补选点完成，纳入 %d 个候选",
                            eid, len(all_clips),
                        )
                    else:
                        logger.warning(
                            "Episode %s 自动补选点后仍无候选片段", eid
                        )
            if not all_clips:
                if not data.allow_fallback_whole_video:
                    # 显式关闭整片回退：选点未产出候选片段时明确报错，
                    # 供自动化脚本识别并单独处理，而不是静默整片切片。
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "AI 选点未产出任何候选片段，且 allow_fallback_whole_video=false "
                            "已关闭整片回退。请先检查选点结果或重新触发选点，再发起切片。"
                        ),
                    )
                # 一键切片全自动兜底：选点未产出候选片段时不再报错，
                # 直接回退为「整片切片」，保证自动化流程一定出片。
                logger.warning(
                    "Episode %s 无候选片段，一键切片回退为整片切片", eid
                )
                fallback_whole_video = True
            else:
                fallback_whole_video = False
                # 自动通过待审核片段，方便后续在切片任务/成品预览中看到关联关系。
                # 一键切片=候选自动全部通过审核：不仅 pending，之前被手动拒绝(rejected)的
                # 候选也一并恢复为 accepted，确保一次一键切片后所有候选都处于「已通过」状态。
                # auto_accept_min_score（选点后自动切片传入）：仅通过达标候选并纳入切片；
                # 全量入库模式下低分候选保持 pending，供审核页按分数筛选。
                floor = data.auto_accept_min_score
                for clip in all_clips:
                    if clip.status in ("pending", "rejected"):
                        if floor is None or (clip.score is not None and clip.score >= floor):
                            clip.status = "accepted"
                await db.flush()
                # cutlist 只吃达标片段：低分候选不入切片（区别于 status 标记）
                accepted_clips = [
                    c for c in all_clips
                    if floor is None or (c.score is not None and c.score >= floor)
                ]
        else:
            fallback_whole_video = False

        if not fallback_whole_video and not accepted_clips:
            raise HTTPException(
                status_code=400,
                detail="没有已通过的候选片段，无法生成切片。请先在片段审核中通过至少一个片段，或重新触发选点。",
            )

        if fallback_whole_video:
            # 空 cutlist：切片引擎收到后自动按整片时长切片（见 engines/slice.py 兜底逻辑）
            cutlist = ""
            intervals_content = ""
        else:
            # 选点结尾优化：boundary_refine="silence" 时，生成 cutlist 前把每个片段
            # 的 start/end 吸附到最近的自然停顿（静音）处，解决“突然中断”和“高光后拖尾”。
            # 需要本地源视频：优先用 data.video_path；否则下载 MinIO 源到临时文件检测。
            refine_mode = (data.boundary_refine or "off").strip().lower()
            if refine_mode == "silence" and accepted_clips:
                local_video = data.video_path if data.video_path and os.path.isfile(data.video_path) else None
                _tmp_local = None
                try:
                    if not local_video and source_file_key:
                        from app.services.minio_service import download_to_file
                        _tmp_local = (
                            f"/tmp/refine_{uuid.uuid4().hex}"
                            f"{os.path.splitext(source_file_key)[1] or '.mp4'}"
                        )
                        if await download_to_file(source_bucket, source_file_key, _tmp_local):
                            local_video = _tmp_local
                    if local_video:
                        refined_n = refine_clip_boundaries(
                            accepted_clips, local_video, mode="silence"
                        )
                        if refined_n:
                            await db.flush()
                            logger.info("选点结尾优化：%d 个片段已做静音边界吸附", refined_n)
                except Exception as e:  # 边界精修失败不影响主流程，仅记录
                    logger.warning("静音边界吸附失败（回退原边界）: %s", e)
                finally:
                    if _tmp_local and os.path.isfile(_tmp_local):
                        try:
                            os.unlink(_tmp_local)
                        except OSError:
                            pass

            # duration_hard_limit=true 时启用 cutlist 阶段时长硬规整（遗留问题②的安全开关）：
            # 默认关闭，保持 P1 #228 行为（min/max_duration 仅作选点引擎定位参考，不做硬过滤）；
            # 开启后超长段裁剪（只裁不丢）、过短段丢弃（全过短保底最长 1 段），无 0 候选风险。
            trim_over_duration = None
            drop_under_duration = None
            try:
                _cfg_row = (
                    await db.execute(
                        select(SystemConfig).where(SystemConfig.key == "default_autoclip_config")
                    )
                ).scalar_one_or_none()
                if _cfg_row and isinstance(_cfg_row.value, dict):
                    _cfg = _cfg_row.value
                    if bool(_cfg.get("duration_hard_limit", False)):
                        trim_over_duration = float(_cfg.get("max_duration") or 0) or None
                        drop_under_duration = float(_cfg.get("min_duration") or 0) or None
            except Exception as e:  # 配置读取失败不影响主流程，仅跳过时长规整
                logger.warning("读取 duration_hard_limit 配置失败（跳过时长规整）: %s", e)

            cutlist = generate_cutlist(
                accepted_clips,
                episode_title=episode.title if episode else None,
                dual_mix=bool(data.dual_mix_enabled),
                dual_highlight_count=int(data.dual_mix_highlight_count or 2),
                dual_main_count=int(data.dual_mix_main_count or 1),
                dual_highlight_position=data.dual_mix_highlight_position or "head",
                dual_output_count=data.dual_mix_output_count,
                highlight_mix=bool(data.highlight_mix_enabled and not data.dual_mix_enabled),
                max_duration=data.highlight_mix_max_duration,
                max_clip_duration=data.highlight_mix_max_clip_duration,
                order=data.highlight_mix_order or "time",
                mix_output_count=data.highlight_mix_output_count,
                trim_over_duration=trim_over_duration,
                drop_under_duration=drop_under_duration,
            )
            if not cutlist and not fallback_whole_video:
                # 防御性日志：候选非空但 cutlist 为空（如全部候选时间轴无效）。
                # 此前该路径完全静默，空 cutlist 进引擎后会兜底整片切片，难以排查。
                logger.warning(
                    "Episode %s 已通过候选 %d 个但 cutlist 生成结果为空（候选时间轴均无效？），"
                    "引擎将按整片切片",
                    eid, len(accepted_clips),
                )

            # Generate intervals from enabled intervals
            intervals_result = await db.execute(
                select(DetectedInterval).where(
                    DetectedInterval.episode_id == eid,
                    DetectedInterval.enabled == True,
                )
            )
            enabled_intervals = intervals_result.scalars().all()
            intervals_content = generate_intervals_file(enabled_intervals)

    return source_file_key, source_bucket, cutlist, intervals_content, fallback_whole_video


async def _create_slice_task_record(
    db: AsyncSession,
    eid: uuid.UUID,
    episode: Episode,
    data: SliceRunRequest,
    cutlist: str,
    intervals_content: str,
    source_file_key: Optional[str],
    source_bucket: str,
) -> tuple:
    """获取并发闸门、创建 SliceTask 记录并构造全部转换配置。

    run_slice 三阶段之「任务记录构建」。返回 (slice_task, configs)。
    configs 为分派阶段所需的全部 *_config 字典。
    """
    # 多人同时切片的全局并发闸门：超过 max_concurrent_tasks 上限直接拒绝。
    # 在创建任务记录前检查，running_count 为当前在飞任务数（不含本任务），
    # 保证“同时处理的切片任务数不超过 max_concurrent_tasks”。
    await _acquire_concurrency_slot(db)

    # 固化提交时实际 accepted 候选与 cutlist 的内容关系。后续候选被拒绝、删除或
    # 改边界都不影响本任务回调；历史任务没有快照时才按旧口径重建。
    clip_result = await db.execute(
        select(ClipCandidate)
        .where(
            ClipCandidate.episode_id == eid,
            ClipCandidate.status == "accepted",
        )
        .order_by(ClipCandidate.clip_index.asc().nullslast(), ClipCandidate.id.asc())
    )
    accepted_clips = clip_result.scalars().all()
    # auto_accept_min_score 是提交时的实际切片门槛：低于门槛的候选即使仍为
    # accepted，也不在本次 cutlist 中。快照必须使用同一集合，避免重复时间轴
    # 被未入选候选干扰，导致已产出内容无法绑定。
    accepted_clips = snapshot_candidate_clips(
        accepted_clips, data.auto_accept_all, data.auto_accept_min_score
    )
    # no_cut/output_id 的 cutlist 是源片时间轴，不是候选时间轴，不能做内容绑定。
    output_clip_ids = {}
    if not data.no_cut and not data.output_id:
        output_clip_ids = {
            name: str(clip_id) if clip_id is not None else None
            for name, clip_id in map_cutlist_output_clip_ids(
                cutlist, accepted_clips, allow_variant_suffix=False
            ).items()
        }

    # Create slice task record
    slice_task = SliceTask(
        episode_id=eid,
        mode=data.mode,
        cutlist=cutlist,
        output_clip_ids=output_clip_ids,
        intervals=intervals_content,
        dedupe_config=data.dedupe_config,
        variant_count=data.variant_count,
        source_bucket=source_bucket,
        source_file_key=source_file_key,
        subtitle_align_mask=data.subtitle_align_mask,
        status="pending",
        progress=0.0,
    )
    db.add(slice_task)
    await db.flush()
    await db.refresh(slice_task)

    # 构造水印配置（开启后随任务下发给引擎）
    watermark_config = _build_watermark_config(data, episode)
    # 构造竖屏转横屏预处理配置（开启后随任务下发给引擎）
    vert2horiz_config = _build_vert2horiz_config(data)
    # 构造图片角标配置（开启后随任务下发给引擎）
    badges_config = _build_badges_config(data)
    # 解析源视频字幕 SRT（时间轴），供 ASR 字幕烧录与源字幕打码共用。
    # 打码与字幕烧录是相互独立的开关：任意一个开启都解析 SRT，
    # 但只有字幕烧录开启才会真正烧录，只有打码开启才会打码。
    # 优先使用用户上传的字幕文件（跳过 ASR 识别 / 选点字幕复用）。
    source_subtitle_srt = None
    if data.subtitle_file_key:
        uploaded = await _read_uploaded_subtitle(data.subtitle_file_key)
        if uploaded is not None and uploaded.get("srt"):
            source_subtitle_srt = uploaded["srt"]
    if source_subtitle_srt is None and (data.subtitle_enabled or data.subtitle_mask_enabled) and source_file_key:
        source_subtitle_srt = await _resolve_source_subtitle_srt(
            data, source_file_key, source_bucket, episode, db
        )
    # 构造字幕烧录配置（开启时把源 SRT 随任务下发给引擎烧录）
    subtitle_config = _generate_subtitle_config(data, source_subtitle_srt)
    # 构造固定文字角标配置（文字版角标，无需上传图片）
    text_overlays_config = _build_text_overlays_config(data)
    # 构造源视频字幕打码配置（去片源自带字幕，独立开关，携带打码时间轴 SRT）
    subtitle_mask_config = _build_subtitle_mask_config(data, source_subtitle_srt)
    # 构造恒定水印/角标打码配置（打掉片源固定水印，独立开关）
    watermark_mask_config = _build_watermark_mask_config(data)
    # 构造 Remotion 混剪增强配置（模板化编排，开启时透传给渲染容器；重试时保留）
    remotion_mix_config = _build_remotion_mix_config(data)
    # 持久化竖屏转横屏/角标/字幕/打码/固定文字/混剪增强配置，重试时保留
    slice_task.vert2horiz_config = vert2horiz_config
    slice_task.watermark_config = watermark_config
    slice_task.badges_config = badges_config
    slice_task.badge_default_width = data.badge_default_width or 0
    slice_task.subtitle_config = subtitle_config
    slice_task.subtitle_mask_config = subtitle_mask_config
    slice_task.text_overlays_config = text_overlays_config
    slice_task.watermark_mask_config = watermark_mask_config
    slice_task.remotion_mix_config = remotion_mix_config
    # 视频封面：选择图片作为视频首帧（重试时保留）。
    # 优先请求中的封面；未显式指定时回退到该集独立封面（按剧集存储），
    # 仍为空则引擎使用源视频首帧。
    cover_key = data.cover_image_key or (getattr(episode, "cover_image_key", None) if episode else None)
    slice_task.cover_image_key = cover_key or None
    # Remotion 片头封面：前端勾选「使用剧集封面」（cover_use_episode）时自动带出，
    # 无需手填文件 key；找不到封面时静默跳过（片头不带图）。
    if remotion_mix_config and remotion_mix_config.get("intro", {}).get("cover_use_episode"):
        remotion_mix_config["intro"].pop("cover_use_episode", None)
        if cover_key:
            remotion_mix_config["intro"]["cover_file_key"] = cover_key
    # 钩子视频：作为片头/片尾拼接（[封面][钩子][本体] 或 [封面][本体][钩子]）。钩子是临时素材，
    # 不按剧集持久化，仅随本次切片请求透传（重试时保留）。
    # 文件夹方式优先：勾选了文件夹（多个钩子）时保存 hook_video_keys 列表；
    # 否则回退到单钩子 hook_video_key。
    slice_task.hook_video_key = data.hook_video_key or None
    slice_task.hook_video_keys = data.hook_video_keys or None
    # 片尾视频：拼接到每个成品末尾（重试时保留，同钩子语义）
    slice_task.outro_video_key = data.outro_video_key or None
    # 钩子混搭模式（sequential/random/combine，重试时保留）
    # 双批混拼配置持久化（审计/重试参考；0072 迁移列）
    try:
        slice_task.dual_mix_config = json.dumps({
            "enabled": bool(data.dual_mix_enabled),
            "highlight_count": int(data.dual_mix_highlight_count or 2),
            "main_count": int(data.dual_mix_main_count or 1),
            "highlight_position": data.dual_mix_highlight_position or "head",
            "output_count": data.dual_mix_output_count,
        }, ensure_ascii=False) if data.dual_mix_enabled else None
    except Exception:
        slice_task.dual_mix_config = None
    slice_task.hook_mix_mode = data.hook_mix_mode or None
    # 钩子混搭输出数量。
    # 冲突规则：高光混剪的输出个数由 cutlist 组数决定，钩子变体数会在引擎里按组扩量，
    # 两者并存会相乘（N 组 × M 变体）导致输出数远超预期 → 高光混剪开启时强制忽略。
    slice_task.hook_mix_output_count = None if data.highlight_mix_enabled else (data.hook_mix_output_count or None)
    # 钩子拼接位置（head=片头默认 / tail=片尾；重试时保留）
    slice_task.hook_position = data.hook_position if data.hook_position in ("head", "tail") else None
    # 外部素材接缝转场开关（2026-11-28 用户需求，默认关；重试时保留）
    slice_task.hook_transition_enabled = bool(data.hook_transition_enabled)
    # 输出档位：高分辨率/高 fps 素材降档提速（重试时保留）
    slice_task.output_tier = data.output_tier or "auto"

    configs = {
        "watermark": watermark_config,
        "vert2horiz": vert2horiz_config,
        "badges": badges_config,
        "subtitle": subtitle_config,
        "text_overlays": text_overlays_config,
        "subtitle_mask": subtitle_mask_config,
        "watermark_mask": watermark_mask_config,
        "remotion_mix": remotion_mix_config,
    }

    # Remotion 混剪增强：启用时投递渲染任务到 remotion 队列（独立 worker-remotion 消费）。
    # 仅对「高光混剪 + 有效 cutlist」生效（Remotion 即拼接者；普通逐段切片/整片回退
    # 不适用增强渲染）。任务内部由系统设置「Remotion 渲染」开关兜底。
    if slice_task.remotion_mix_config and data.highlight_mix_enabled and slice_task.cutlist and slice_task.cutlist.strip():
        # 冲突规则：Remotion 渲染管线不消费钩子视频（钩子由 ffmpeg 引擎拼接），
        # 两者同时开启时钩子会被忽略——前端已拦截并提示，这里显式记日志便于排查。
        if slice_task.hook_video_key or slice_task.hook_video_keys:
            logger.warning(
                "任务 %s 同时开启 Remotion 增强与钩子视频：Remotion 渲染管线不消费钩子，本次钩子将被忽略",
                slice_task.id,
            )
        try:
            run_remotion_mix_task.delay(str(slice_task.id))
        except Exception as e:
            # 投递失败不阻塞主切片链路：记录日志，渲染状态置 failed 供重试
            logger.error("投递 Remotion 渲染任务失败 slice_task=%s: %s", slice_task.id, e)
            slice_task.remotion_status = "failed"
            slice_task.error_message = f"投递 Remotion 渲染任务失败: {e}"
            await db.flush()

    return slice_task, configs


async def _dispatch_sharded_task(
    db: AsyncSession,
    episode: Episode,
    parent_task: SliceTask,
    data: SliceRunRequest,
    source_file_key: Optional[str],
    source_bucket: str,
    full_cutlist: str,
    intervals_content: str,
    configs: dict,
    shard_cutlists: list,
) -> SliceRunResponse:
    """真分片派发（docs/1128-v2 §4.1/§4.3）。

    父行（已含全集 cutlist 与全集绑定快照）不派发，作为聚合行存在；
    每个分片行携带子 cutlist + 从全集快照派生的绑定子集（V3/V4 保证子集
    不重不漏，绑定为全集快照的精确子集——分片回调按自己的快照绑定），
    经同一 _publish_to_worker 发布（内部逐片 commit，Issue #355 契约）。
    全部发布成功后父行置 running；任一片失败则整体失败（不留半套分片）。
    """
    full_snapshot = parent_task.output_clip_ids or {}
    k = len(shard_cutlists)
    shards: list = []
    try:
        for i, shard_cutlist in enumerate(shard_cutlists, 1):
            shard_names = set(parse_cutlist_groups_local(shard_cutlist).keys())
            # 绑定子集 = 全集快照的精确子集（校验器已保证不重不漏）
            shard_clip_ids = {name: full_snapshot[name] for name in shard_names if name in full_snapshot}
            # 真分片二期：钩子任务按片预排显式分配表（random 多输出按组占比缩放 Ns）
            shard_assign = None
            shard_hook_mix_count = None
            if parent_task.hook_video_keys or parent_task.hook_video_key:
                hook_count = len(parent_task.hook_video_keys or []) or (1 if parent_task.hook_video_key else 0)
                built = build_shard_hook_assignments(
                    full_cutlist, shard_cutlist, hook_count,
                    parent_task.hook_mix_output_count or 0,
                )
                if built:
                    shard_assign, shard_hook_mix_count = built
            shard = SliceTask(
                episode_id=parent_task.episode_id,
                mode=parent_task.mode,
                cutlist=shard_cutlist,
                output_clip_ids=shard_clip_ids,
                intervals=None,  # intervals 仅 scrub 模式使用；分片不含 scrub
                dedupe_config=parent_task.dedupe_config,
                variant_count=parent_task.variant_count,
                source_bucket=parent_task.source_bucket,
                source_file_key=parent_task.source_file_key,
                subtitle_align_mask=parent_task.subtitle_align_mask,
                vert2horiz_config=parent_task.vert2horiz_config,
                watermark_config=parent_task.watermark_config,
                badges_config=parent_task.badges_config,
                badge_default_width=parent_task.badge_default_width,
                subtitle_config=parent_task.subtitle_config,
                subtitle_mask_config=parent_task.subtitle_mask_config,
                text_overlays_config=parent_task.text_overlays_config,
                watermark_mask_config=parent_task.watermark_mask_config,
                remotion_mix_config=None,
                cover_image_key=parent_task.cover_image_key,
                hook_video_key=parent_task.hook_video_key,
                hook_video_keys=parent_task.hook_video_keys,
                outro_video_key=parent_task.outro_video_key,
                hook_mix_mode=parent_task.hook_mix_mode,
                hook_mix_output_count=shard_hook_mix_count,
                hook_position=parent_task.hook_position,
                hook_transition_enabled=parent_task.hook_transition_enabled,
                dual_mix_config=None,
                output_tier=parent_task.output_tier,
                parent_task_id=parent_task.id,
                shard_index=i,
                shard_total=k,
                status="pending",
                progress=0.0,
            )
            db.add(shard)
            shards.append((shard, shard_assign))
        await db.flush()
    except Exception as e:  # noqa: BLE001 - 建片失败：父行置 failed，无半套分片
        parent_task.status = "failed"
        parent_task.error_message = f"分片创建失败: {e}"[:500]
        parent_task.completed_at = datetime.utcnow()
        await db.commit()
        raise HTTPException(status_code=500, detail="分片创建失败")

    # 逐片发布（_publish_to_worker 内部逐片 commit；分片行+父行对 worker 可见）
    published_shards: list = []
    for shard, shard_assign in shards:
        ok = await _publish_to_worker(
            db,
            shard,
            episode,
            shard.cutlist,
            None,  # intervals 仅 scrub 使用
            source_file_key,
            shard.dedupe_config,
            shard.watermark_config,
            data.encoder,
            shard.vert2horiz_config,
            shard.badges_config,
            shard.badge_default_width or 0,
            source_bucket,
            shard.subtitle_config,
            shard.text_overlays_config,
            shard.subtitle_mask_config,
            shard.watermark_mask_config,
            bool(shard.subtitle_align_mask) if shard.subtitle_align_mask is not None else True,
            shard.cover_image_key,
            shard.output_tier,
            shard.hook_video_key,
            shard.hook_video_keys,
            shard.outro_video_key,
            shard.hook_mix_mode,
            shard.hook_mix_output_count,
            shard.hook_position,
            data.priority,
            target_node_id=None,  # 分片全走公共流（v2 §2）
            hook_assignments=json.dumps(shard_assign) if shard_assign is not None else None,
            hook_transition_enabled=bool(shard.hook_transition_enabled),
        )
        if not ok:
            break
        published_shards.append(shard)

    if len(published_shards) != k:
        failed_msg = f"分片发布失败（{len(published_shards)}/{k} 片成功），已整体置失败"
        for shard, _assign in shards:
            shard.status = "failed"
            shard.error_message = failed_msg
            shard.completed_at = datetime.utcnow()
        parent_task.status = "failed"
        parent_task.error_message = failed_msg
        parent_task.completed_at = datetime.utcnow()
        await db.commit()
        raise HTTPException(status_code=500, detail="分片任务发布失败，请检查 Redis 连接")

    # 全部发布成功：父行置 running（终态由分片回调事务内重算推进）
    parent_task.status = "running"
    parent_task.progress = 0.0
    await db.commit()
    logger.info(
        "Sharded slice task %s dispatched: %d shards, outputs=%s",
        parent_task.id, k, len((parent_task.output_clip_ids or {})),
    )
    return SliceRunResponse(
        task_id=str(parent_task.id),
        engine="worker",
        message=f"切片任务已按 {k} 个分片并行派发（父任务 {parent_task.id}），完成后自动聚合",
        fallback_whole_video=False,
    )


def parse_cutlist_groups_local(cutlist: str) -> dict:
    """薄封装：切片模块内复用 slice_helpers 的组解析（避免循环导入敏感面）。"""
    from app.api.slice_helpers import parse_cutlist_groups
    return parse_cutlist_groups(cutlist)


async def _dispatch_slice_task(
    db: AsyncSession,
    engine: str,
    episode: Episode,
    slice_task: SliceTask,
    data: SliceRunRequest,
    source_file_key: Optional[str],
    source_bucket: str,
    cutlist: str,
    intervals_content: str,
    configs: dict,
    fallback_whole_video: bool,
) -> SliceRunResponse:
    """按引擎（worker/celery）分发切片任务并推进状态。

    run_slice 三阶段之「分发与收尾」。返回 SliceRunResponse。
    """
    watermark_config = configs["watermark"]
    vert2horiz_config = configs["vert2horiz"]
    badges_config = configs["badges"]
    subtitle_config = configs["subtitle"]
    text_overlays_config = configs["text_overlays"]
    subtitle_mask_config = configs["subtitle_mask"]
    watermark_mask_config = configs["watermark_mask"]

    if engine == "worker":
        # 确保输出桶存在（全新部署时 sliced 桶可能未初始化）
        await ensure_bucket(settings.MINIO_BUCKET_SLICED)

        published = await _publish_to_worker(
            db,
            slice_task,
            episode,
            cutlist,
            intervals_content,
            source_file_key,
            data.dedupe_config,
            watermark_config,
            data.encoder,
            vert2horiz_config,
            badges_config,
            data.badge_default_width,
            source_bucket,
            subtitle_config,
            text_overlays_config,
            subtitle_mask_config,
            watermark_mask_config,
            data.subtitle_align_mask,
            data.cover_image_key,
            data.output_tier,
            data.hook_video_key,
            data.hook_video_keys,
            getattr(data, "outro_video_key", None),
            data.hook_mix_mode,
            data.hook_mix_output_count,
            data.hook_position,
            data.priority,
            target_node_id=data.target_node_id,
            # hook_assignments：普通路径无显式分配表（只有分片路径预排）
            hook_transition_enabled=data.hook_transition_enabled,
        )

        if not published:
            # 如果发布失败，标记任务为失败。
            # 任务行已由 _publish_to_worker 在投递前提交（Issue #355），其失败分支
            # 也已写入 failed + error_message 并提交；这里保底再写一次并提交，确保
            # 不留「已提交但无人消费」的悬挂行。
            slice_task.status = "failed"
            slice_task.error_message = "发布到 Worker 队列失败，请检查 Redis 连接"
            # 补 completed_at（2026-11-21 SRE 复评 P2-4）：否则 task_failed 24h 口径漏计
            slice_task.completed_at = datetime.utcnow()
            await db.commit()
            raise HTTPException(
                status_code=500,
                detail="发布切片任务到 Worker 队列失败，请检查 Redis 连接",
            )
    elif engine == "local":
        # 单机同步执行：直接 await 引擎（复用 run_slice_fast/scrub），不走队列。
        # 成功时 _dispatch_local 内部已复用现有收尾（上传 MinIO + 更新 DB，任务落为 completed）；
        # 失败时内部已回写 failed + error_message 并抛出 HTTPException。
        # 先 commit 任务记录，确保 _save_slice_outputs 的独立会话能读到刚创建的 slice_task。
        await db.commit()
        try:
            await _dispatch_local(
                slice_task,
                episode,
                cutlist,
                intervals_content,
                source_file_key,
                data.dedupe_config,
                data.video_path,
                source_bucket,
                watermark_config,
                data.encoder,
                vert2horiz_config,
                badges_config,
                data.badge_default_width,
                subtitle_config,
                text_overlays_config,
                subtitle_mask_config,
                watermark_mask_config,
                data.subtitle_align_mask,
                data.cover_image_key,
                data.output_tier,
                data.hook_video_key,
                data.hook_video_keys,
            getattr(data, "outro_video_key", None),
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Local 切片任务执行失败: %s", e)
            raise HTTPException(status_code=500, detail=f"本地同步切片失败: {e}")
    else:
        try:
            dispatched = await _dispatch_celery(
                slice_task,
                episode,
                cutlist,
                intervals_content,
                source_file_key,
                data.dedupe_config,
                data.video_path,
                watermark_config,
                data.encoder,
                vert2horiz_config,
                badges_config,
                data.badge_default_width,
                source_bucket,
                subtitle_config,
                text_overlays_config,
                subtitle_mask_config,
                watermark_mask_config,
                data.subtitle_align_mask,
                data.cover_image_key,
                data.output_tier,
                data.hook_video_key,
                data.hook_video_keys,
            getattr(data, "outro_video_key", None),
            )
        except Exception as e:
            logger.error("Celery 分发切片任务失败: %s", e)
            slice_task.status = "failed"
            slice_task.error_message = f"Celery 分发失败: {e}"
            await db.flush()
            raise HTTPException(status_code=500, detail=f"Celery 分发切片任务失败: {e}")
        if not dispatched:
            slice_task.status = "failed"
            slice_task.error_message = "Celery 分发失败"
            await db.flush()
            raise HTTPException(status_code=500, detail="Celery 分发切片任务失败")

    # 切片启动时推进剧集状态，使工作流步骤条正确展示到“切片执行”
    # （local 同步模式在 _dispatch_local 内已把任务/剧集推进到 completed，跳过）
    if engine != "local":
        if episode.status not in ("slicing", "completed"):
            episode.status = "slicing"
        await db.flush()

        slice_task.status = "running"
        slice_task.started_at = datetime.utcnow()
        await db.flush()

        return SliceRunResponse(
            task_id=str(slice_task.id),
            engine=engine,
            fallback_whole_video=fallback_whole_video,
            message=(
                "切片任务已发布到 %s 队列（模式: %s），正在处理中…"
                % (engine, data.mode)
            )
            + ("（已整片回退：AI 选点未产出候选片段）" if fallback_whole_video else ""),
        )

    # local 同步模式：任务已同步完成
    return SliceRunResponse(
        task_id=str(slice_task.id),
        engine=engine,
        fallback_whole_video=fallback_whole_video,
        message=(
            "切片任务已同步完成（模式: %s）" % data.mode
        )
        + ("（已整片回退：AI 选点未产出候选片段）" if fallback_whole_video else ""),
    )


async def _restore_clips_from_run(
    db: AsyncSession, eid, run_id: str, current_user
):
    """从选点历史 run 恢复候选片段（autoclip 引擎结果 → clip_candidates）。

    最近一次选点失败会清空当前候选（regenerate 在创建新 autoclip project 后即删
    旧候选，执行失败后候选就没了）。此时若用户指定了之前成功的选点历史
    （slice_autoclip_run_id），用该 run 的 autoclip_project_id 从引擎拉回那次的
    片段结果并恢复为候选（status=accepted），让「选点历史」真正复用它那次的候选。

    返回恢复后的候选列表；任何失败/无结果返回 None（走原有补选点/整片回退逻辑）。
    """
    try:
        rid = uuid.UUID(run_id)
    except (ValueError, TypeError):
        return None
    run = (
        await db.execute(select(AutoClipRun).where(AutoClipRun.id == rid))
    ).scalar_one_or_none()
    if not run or run.episode_id != eid:
        return None
    # 数据隔离：校验当前用户对该剧集所属项目的访问权限
    episode = (
        await db.execute(select(Episode).where(Episode.id == eid))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)
    project_id = run.autoclip_project_id
    if not project_id:
        return None
    # 从 autoclip 引擎拉该次选点的历史片段结果
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{settings.AUTOCLIP_URL}/api/v1/clips",
                params={"project_id": project_id, "max_clips": 200},
            )
            resp.raise_for_status()
            engine_clips = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("从 autoclip 引擎拉选点历史结果失败 run=%s: %s", run_id, exc)
        return None
    if not engine_clips:
        return None
    # 删除现有候选（若有）并写入历史候选（accepted，切片直接用）
    await db.execute(delete(ClipCandidate).where(ClipCandidate.episode_id == eid))
    rows: list = []
    for i, c in enumerate(engine_clips, start=1):
        start = c.get("start_time")
        end = c.get("end_time")
        if start is None or end is None:
            continue
        rows.append(ClipCandidate(
            episode_id=eid,
            clip_index=c.get("clip_index", i),
            start_time=start,
            end_time=end,
            duration=c.get("duration", 0.0),
            title=c.get("title"),
            content=c.get("content"),
            outline=c.get("outline"),
            score=c.get("score"),
            recommend_reason=c.get("recommend_reason"),
            clip_type=c.get("clip_type"),
            status="accepted",
        ))
    if not rows:
        return None
    db.add_all(rows)
    await db.flush()
    return rows


async def _validate_cutlist_fits_source(
    source_bucket: str, source_file_key: Optional[str], cutlist: str, episode_id
) -> None:
    """派发前校验（2026-11-24 用户需求，源于赶海集实锤事故）：

    cutlist 的最大窗口结束点必须落在源片实际时长内。源片绑错/成品再处理时
    时长更短，选点窗口整体错位到源片时间轴之外，成品会变成无关内容+不规则
    时长（如候选 196.5s 窗口切出 308.1s 成品）。不满足直接 400 拒派。

    ffprobe 探测失败（网络/文件损坏）时跳过校验放行——校验是防呆不是闸门，
    不能把探测抖动变成切片不可用。
    """
    if not source_file_key or not cutlist:
        return
    max_end = 0.0
    for line in cutlist.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            h, m, s = parts[1].split(":")
            max_end = max(max_end, int(h) * 3600 + int(m) * 60 + float(s))
        except (ValueError, IndexError):
            continue
    if max_end <= 0:
        return
    import subprocess
    try:
        url = await get_presigned_url(source_bucket, source_file_key, expires_seconds=120, internal=True)
        if not url:
            return
        proc = await asyncio.to_thread(
            subprocess.run,
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", url],
            capture_output=True, text=True, timeout=90,
        )
        src_dur = float(proc.stdout.strip())
    except Exception:  # noqa: BLE001 - 探测抖动不拦主流程
        logger.warning("派发前源片时长校验探测失败（跳过校验）: episode=%s", episode_id)
        return
    if src_dur > 0 and max_end > src_dur + 0.5:
        raise HTTPException(
            status_code=400,
            detail=(
                f"源片实际时长 {src_dur:.1f}s 覆盖不了选点窗口（最大 {max_end:.1f}s）——"
                "本集绑定的源视频与选点所用素材很可能不是同一条（源片错绑/再处理成品时长更短）。"
                "请重新绑定正确源视频并重新选点后再切片。"
            ),
        )


@router.post("/episodes/{episode_id}/slice/run", response_model=SliceRunResponse)
async def run_slice(
    episode_id: str,
    data: SliceRunRequest,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Trigger video slicing for an episode via Worker node or Celery（数据隔离）.

    三阶段编排：① 解析源视频并生成 cutlist → ② 创建任务记录与配置 → ③ 按引擎分发。
    """
    engine = _resolve_engine(data.engine)

    try:
        eid = uuid.UUID(episode_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid episode ID format")

    # Get episode
    result = await db.execute(select(Episode).where(Episode.id == eid))
    episode = result.scalar_one_or_none()
    if not episode:
        raise HTTPException(status_code=404, detail="Episode not found")

    # 数据隔离
    await check_project_access_by_episode(db, episode, current_user)

    source_file_key = episode.source_file_key
    source_bucket = settings.MINIO_BUCKET_RAW

    source_file_key, source_bucket, cutlist, intervals_content, fallback_whole_video = (
        await _resolve_slice_inputs(
            db, eid, episode, data, source_file_key, source_bucket, episode_id, current_user
        )
    )
    # 派发前防呆：源片时长必须覆盖 cutlist 最大窗口（赶海集实锤事故，见助手 docstring）
    await _validate_cutlist_fits_source(source_bucket, source_file_key, cutlist, eid)
    slice_task, configs = await _create_slice_task_record(
        db, eid, episode, data, cutlist, intervals_content, source_file_key, source_bucket
    )

    # Remotion 模式：规划出有效 cutlist 且启用增强时，**拼接由 Remotion 渲染完成**
    # （从源视频按段时间轴截取+转场/字幕/片头片尾），不再派发 ffmpeg concat，
    # 避免同一批段被拼接两遍的重复劳动。整片回退（无候选）仍走 ffmpeg。
    # 条件必须与 _create_slice_task_record 的渲染投递条件（highlight_mix_enabled）一致：
    # 仅开「Remotion 增强」未开「高光混剪」时投递不会发生，若这里仍短路返回，
    # 任务会永远卡在 processing/1% 且不被 stale recovery 回收（remotion_status 为 NULL）。
    if slice_task.remotion_mix_config and data.highlight_mix_enabled and not fallback_whole_video and cutlist.strip():
        slice_task.status = "processing"
        slice_task.progress = 1.0
        await db.commit()
        return SliceRunResponse(
            task_id=str(slice_task.id),
            engine="remotion",
            message="Remotion 增强混剪已启动：高光片段将由 Remotion 渲染拼接（片头/转场/字幕/片尾），完成后可在成品列表查看",
            fallback_whole_video=False,
        )

    # ── 任务内真分片（docs/1128-工程方案-v2 §4.1/§4.3）─────────────────────
    # 旋钮开启且任务符合一期准入（worker 引擎/无钩子/remotion/直投/no_cut）时，
    # 按「输出名组」把整表 cutlist 切 k 片：父行=聚合行（不派发，由分片回调
    # 事务内重算终态），k 个分片行各自携带子 cutlist 与按全集快照派生的绑定
    # 子集，逐片走同一 _publish_to_worker（公共流，subtitle 隔离随配置继承）。
    # 任一片发布失败 → 全体（含父行）置 failed，不留半套分片。
    if engine == "worker" and cutlist and cutlist.strip():
        try:
            sharding_enabled = await get_slice_sharding_enabled(db)
        except Exception:  # noqa: BLE001
            sharding_enabled = False
        shard_cutlists, shard_reason = plan_shards_with_reason(
            sharding_enabled=sharding_enabled,
            engine=engine,
            data=data,
            remotion_mix_config=slice_task.remotion_mix_config,
            cutlist=cutlist,
        )
        # 派发决策日志（评审 P1，可观测）：12-01 曾有 4 条合格任务静默整批跑，
        # 不可考即因无此日志——每任务一行，任何静默失效都可被巡检捕获。
        logger.info(
            "分片决策 task=%s: %s",
            slice_task.id,
            f"sharded={len(shard_cutlists)}" if shard_cutlists else f"skipped ({shard_reason})",
        )
        if shard_cutlists and len(shard_cutlists) > 1:
            return await _dispatch_sharded_task(
                db, episode, slice_task, data, source_file_key, source_bucket,
                cutlist, intervals_content, configs, shard_cutlists,
            )

    return await _dispatch_slice_task(
        db, engine, episode, slice_task, data, source_file_key, source_bucket,
        cutlist, intervals_content, configs, fallback_whole_video,
    )


@router.get("/episodes/{episode_id}/slice/tasks", response_model=List[SliceTaskResponse])
async def list_slice_tasks(
    episode_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """List all slice tasks for an episode（数据隔离）. """
    try:
        eid = uuid.UUID(episode_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid episode ID format")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == eid))
    ).scalar_one_or_none()
    if not episode:
        raise HTTPException(status_code=404, detail="Episode not found")
    await check_project_access_by_episode(db, episode, current_user)

    # 排除 detect_* 内部进度跟踪记录（区间检测复用了 slice_tasks 表）。
    # 真分片（docs/1128-v2 §4.1）：分片行不单独展示——父行经聚合重算持有
    # 整体进度/成品数/终态，用户视角与普通任务一致（一期前端零改动）。
    result = await db.execute(
        select(SliceTask)
        .where(SliceTask.episode_id == eid)
        .where(_not_detect_task())
        .where(SliceTask.parent_task_id.is_(None))
        .order_by(SliceTask.created_at.desc())
    )
    tasks = result.scalars().all()

    # 最后进度心跳（2026-11-20 评审 UX/SRE）：slice_tasks 表没有 updated_at 列，
    # 活任务的「最后活动」以 Redis 任务 hash 的 lease 为准（worker 每条进度行续约）。
    # 历史终态行若缺少 completed_at，也读取一次 Redis lease 供前端冻结耗时；
    # 没有心跳的旧行由前端显示 '-'，不会退回当前时间一直增长。
    # 顺带把 hash 里的实时进度同步回 DB（前端轮询本列表端点刷进度条；worker 只在
    # 终态回调写 DB，进度此前长期停在 0）。进度回写只针对运行中任务。
    # 2026-11-21 架构复评：hgetall 走 pipeline（活跃任务多时省 RTT）；进度回写的
    # commit 失败不让列表 500（回滚后仍返回 payload，下轮轮询再写）。
    payloads = []
    _redis = None
    pipe = None
    from app.services.redis_stream import get_redis as _get_redis
    heartbeat_tasks = [
        t for t in tasks
        if t.status in ("running", "pending")
        or (t.status in ("cancelled", "completed", "failed") and not t.completed_at)
    ]
    if heartbeat_tasks:
        try:
            _redis = await _get_redis()
            pipe = _redis.pipeline(transaction=False)
            for t in heartbeat_tasks:
                pipe.hgetall(f"slice:task:{t.id}")
            hash_rows = await pipe.execute()
        except Exception:  # noqa: BLE001 - Redis 不可达时退化为纯 DB 视图
            hash_rows = [dict() for _ in heartbeat_tasks]
    else:
        hash_rows = []
    hash_map = {str(t.id): (data or {}) for t, data in zip(heartbeat_tasks, hash_rows)}
    for t in tasks:
        d = _serialize_task(t)
        data = hash_map.get(str(t.id)) or {}
        try:
            lease = data.get("lease")
            if lease:
                d["last_progress_at"] = utc_iso(datetime.utcfromtimestamp(float(lease)))
            rs_prog = data.get("progress")
            if rs_prog and t.status in ("running", "pending"):
                p = float(rs_prog)
                if p > (t.progress or 0):
                    t.progress = p
                d["progress"] = t.progress
            if data.get("detail"):
                d["progress_message"] = data.get("detail")
            if data.get("outputs_done") is not None:
                d["outputs_done"] = int(data.get("outputs_done"))
        except Exception:  # noqa: BLE001 - 心跳缺失不影响列表主流程
            pass
        payloads.append(d)
    try:
        await db.commit()
    except Exception:  # noqa: BLE001 - 进度回写失败不影响列表返回
        await db.rollback()
    return payloads


@router.get("/slice-tasks/{task_id}", response_model=SliceTaskResponse)
async def get_slice_task(
    task_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Get a slice task's details and progress（数据隔离）. 

    同时从 Redis 获取 Worker 上报的实时进度，同步到数据库。
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)

    # 从 Redis 获取 Worker 上报的实时状态
    try:
        redis_status = await get_task_redis_status(task_id)
        if redis_status:
            rs = redis_status
            # 终态守卫（2026-11-21 SRE 复评 P1-1）：终态行不允许被 hash 翻转——
            # 取消后 worker 进度写曾把 hash status 覆盖回 running，任务跑完又把
            # DB cancelled 翻成 completed（无产出的假完成）。终态行仅同步进度数值。
            if task.status in ("cancelled", "completed", "failed"):
                if rs.get("progress") is not None:
                    task.progress = max(task.progress or 0, rs["progress"])
            else:
                if rs.get("status") == "completed" and task.status != "completed":
                    task.status = "completed"
                    task.progress = 100.0
                    task.completed_at = datetime.utcnow()
                elif rs.get("status") == "failed" and task.status != "failed":
                    task.status = "failed"
                    task.error_message = rs.get("error", "Worker 报告错误")
                    task.completed_at = datetime.utcnow()
                elif rs.get("status") == "cancelled" and task.status != "cancelled":
                    task.status = "cancelled"
                    task.error_message = rs.get("error", "任务已取消")
                    task.completed_at = datetime.utcnow()
                elif rs.get("progress") is not None:
                    task.progress = max(task.progress or 0, rs["progress"])
            # 细粒度文案透出（终态行也保留最后一次文案，便于回看）
            if rs.get("detail"):
                payload_detail = rs.get("detail")
            # 已出成品数透出（2026-11-24 用户需求：进度旁实时「已出 N 条」）
            if rs.get("outputs_done") is not None:
                payload_outputs_done = int(rs.get("outputs_done"))
    except Exception as e:
        logger.warning("Failed to get Redis status for task %s: %s", task_id, e)

    await db.flush()
    payload = _serialize_task(task)
    try:
        if payload_detail:
            payload["progress_message"] = payload_detail
    except NameError:
        pass
    try:
        if payload_outputs_done is not None:
            payload["outputs_done"] = payload_outputs_done
    except NameError:
        pass
    return payload


@router.get("/slice-tasks/{task_id}/outputs", response_model=List[SliceOutputResponse])
async def get_slice_outputs(
    task_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """List all outputs for a slice task（数据隔离）. """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    # Verify task exists
    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)

    # 真分片（docs/1128-v2 §4.2）：SliceOutput 外键挂分片行，父行只持有聚合
    # 字段不持有成品。读取侧按分片序聚合，否则父行预览页成品列表恒为空。
    shard_ids = (
        await db.execute(
            select(SliceTask.id)
            .where(SliceTask.parent_task_id == tid)
            .order_by(SliceTask.shard_index.asc())
        )
    ).scalars().all()
    if shard_ids:
        outputs = []
        for sid in shard_ids:
            outputs_result = await db.execute(
                select(SliceOutput)
                .where(SliceOutput.task_id == sid)
                .order_by(SliceOutput.created_at.asc())
            )
            outputs.extend(outputs_result.scalars().all())
    else:
        outputs_result = await db.execute(
            select(SliceOutput)
            .where(SliceOutput.task_id == tid)
            .order_by(SliceOutput.created_at.asc())
        )
        outputs = outputs_result.scalars().all()

    # Generate presigned URLs for each output
    result_list = []
    for output in outputs:
        url = None
        if output.file_key:
            url = await get_presigned_url("sliced", output.file_key, expires_seconds=3600)
        result_list.append(_serialize_output(output, url))

    return result_list


@router.get("/slice-outputs/{output_id}", response_model=SliceOutputResponse)
async def get_slice_output(
    output_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """按 output_id 单查切片输出（方案A：本机发布执行器据此拿 file_key/下载地址）。"""
    try:
        oid = uuid.UUID(output_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid output ID format")

    result = await db.execute(select(SliceOutput).where(SliceOutput.id == oid))
    output = result.scalar_one_or_none()
    if not output:
        raise HTTPException(status_code=404, detail="Slice output not found")

    # 数据隔离（复用现有权限校验）
    task = (
        await db.execute(select(SliceTask).where(SliceTask.id == output.task_id))
    ).scalar_one_or_none()
    if task:
        episode = (
            await db.execute(select(Episode).where(Episode.id == task.episode_id))
        ).scalar_one_or_none()
        if episode:
            await check_project_access_by_episode(db, episode, current_user)

    url = None
    if output.file_key:
        url = await get_presigned_url("sliced", output.file_key, expires_seconds=3600)
    return _serialize_output(output, url)


@worker_router.get("/slice-tasks/{task_id}/upload-url")
async def get_slice_upload_url(
    task_id: str,
    file_name: str,
    x_worker_token: Optional[str] = Header(default=None, alias="X-Worker-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Worker 上传每个输出文件前，逐一申请精确绑定 object key 的 presigned PUT URL。

    修复"单 URL 拼文件名导致 MinIO 签名失效（403 SignatureDoesNotMatch）"问题。
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    # 鉴权
    if not await _verify_worker_token(task_id, x_worker_token):
        raise HTTPException(status_code=401, detail="无效的 Worker Token")

    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    if not file_name or file_name != os.path.basename(file_name):
        raise HTTPException(status_code=400, detail="file_name 不合法")

    # 精确生成该文件的上传 URL（避免路径拼接导致签名失效）
    # 用外部 endpoint（2026-11-24 三机实测）：跨机节点（Mac/180）不可达容器内
    # minio:9000；in-cluster worker 走宿主 IP:9000 同样可用
    file_key = f"{_output_prefix(task)}{file_name}"
    upload_url = await get_presigned_upload_url(
        "sliced",
        file_key,
        expires_seconds=7200,
    )
    if not upload_url:
        raise HTTPException(status_code=500, detail="生成上传 URL 失败")

    return {"upload_url": upload_url, "file_key": file_key}


@worker_router.get("/slice-tasks/{task_id}/source-urls")
async def refresh_slice_source_urls(
    task_id: str,
    x_worker_token: Optional[str] = Header(default=None, alias="X-Worker-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Worker 下载素材前/下载报 403 时，按任务行重新签发一组 presigned GET URL。

    缺陷（F172，2026-11-30 实测）：`_publish_to_worker` 投递时把
    source/cover/badge/hook/outro 的 presigned GET URL 烤进 Redis 消息，
    `expires_seconds=7200`。任务被看门狗判卡死后 `requeueStuckTask` 沿用**同一份
    task JSON** 重投，节点重新认领时消息里的 URL 早已过期，下载第一步 40 ms 就报
    「下载素材失败: HTTP 403」二次死亡——历史 403 全是这一条，与 MinIO/网络无关。
    Worker 回调 Token 的 TTL 是 86400 秒且非一次性，所以**只有 URL 会过期**，
    正确解法是重新签发而不是重新投递整条消息。

    口径与 `_publish_to_worker` 逐字对齐（桶、有效期、钩子顺序）：
      - 源：`task.source_bucket or MINIO_BUCKET_RAW` + `task.source_file_key`
        （成品重新剪辑时源在 sliced 桶，靠 source_bucket 还原）
      - 封面/角标/钩子/片尾：一律 `MINIO_BUCKET_RAW`
      - `hook_video_keys` 优先于 `hook_video_key`，且**保持列表原序**——
        `hook_assignments` 是按下标引用钩子的，重新签发绝不能重排
      - 有效期同为 7200 秒

    响应形状刻意与投递 payload 的子结构一致，Worker 侧可直接原地覆盖。
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    if not await _verify_worker_token(task_id, x_worker_token):
        raise HTTPException(status_code=401, detail="无效的 Worker Token")

    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    expires = 7200

    source_url = None
    if task.source_file_key:
        source_url = await get_presigned_url(
            task.source_bucket or settings.MINIO_BUCKET_RAW,
            task.source_file_key,
            expires_seconds=expires,
        )

    cover_url = None
    if task.cover_image_key:
        cover_url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            task.cover_image_key,
            expires_seconds=expires,
        )

    badge_items = None
    if task.badges_config:
        badge_items = []
        for b in task.badges_config:
            file_key = (b or {}).get("file_key")
            if not file_key:
                continue
            url = await get_presigned_url(
                settings.MINIO_BUCKET_RAW,
                file_key,
                expires_seconds=expires,
            )
            if url:
                badge_items.append({
                    "url": url,
                    "position": b.get("position", "top-left"),
                    "width": b.get("width"),
                    "offset": b.get("offset"),
                    "opacity": b.get("opacity"),
                })

    hook_urls: List[str] = []
    hook_keys = list(task.hook_video_keys or [])
    if not hook_keys and task.hook_video_key:
        hook_keys = [task.hook_video_key]
    for hk in hook_keys:
        url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            hk,
            expires_seconds=expires,
        )
        if url:
            hook_urls.append(url)

    outro_url = None
    if task.outro_video_key:
        outro_url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            task.outro_video_key,
            expires_seconds=expires,
        )

    return {
        "source": {"url": source_url or ""},
        "cover": {"url": cover_url} if cover_url else None,
        "hook": [{"url": u} for u in hook_urls] if hook_urls else None,
        "outro": {"url": outro_url} if outro_url else None,
        "badges": badge_items or None,
        "expires_seconds": expires,
    }


@worker_router.post("/slice-tasks/{task_id}/callback")
async def slice_task_callback(
    task_id: str,
    data: SliceTaskCallback,
    x_worker_token: Optional[str] = Header(default=None, alias="X-Worker-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Worker 完成任务后的回调。

    Worker 在处理完切片任务后，调用此接口通知后端结果。
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    # 鉴权：防止伪造任务完成/失败回调
    if not await _verify_worker_token(task_id, x_worker_token):
        raise HTTPException(status_code=401, detail="无效的 Worker Token")

    # 行锁贯穿取消/回调两种写路径：谁先提交终态，另一方必须在锁内看到它，
    # 不能用请求开始时的旧快照把 cancelled/completed/failed 覆盖掉。
    result = await db.execute(
        select(SliceTask).where(SliceTask.id == tid).with_for_update()
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    now = datetime.utcnow()

    # 本次新建的切片输出（variant_count>1 时用于投递变体生成；非 completed 分支保持空列表）
    created_outputs: list = []

    # 失败保留辅助：把 worker 已上传的部分成品入库（file_key 去重防重复回调叠加）。
    # 失败回调主分支与「取消任务的迟到回调」守卫共用（2026-11-24 用户需求）。
    async def _record_kept_outputs() -> int:
        kept = 0
        for out in data.outputs or []:
            fname = out.get("file_name", "")
            file_key = out.get("file_key", "")
            if not file_key:
                continue
            existing_out = await db.execute(
                select(SliceOutput).where(
                    SliceOutput.task_id == tid,
                    SliceOutput.file_key == file_key,
                )
            )
            if existing_out.scalar_one_or_none():
                continue
            db.add(SliceOutput(
                task_id=tid,
                file_key=file_key,
                file_name=fname,
                duration=out.get("duration"),
                file_size=out.get("file_size"),
                created_at=now,
            ))
            kept += 1
        if kept:
            task.output_count = (task.output_count or 0) + kept
            logger.info("Task %s kept %d outputs (total %s, status=%s)", task_id, kept, task.output_count, task.status)
        return kept

    if data.status == "completed":
        # ── 幂等保护 ──
        # 任务可能因 PEL 重新认领 / 回调重发被重复上报 completed。
        # 若任务已处于终态且输出已落库，直接返回，避免切片输出重复添加。
        if task.status == "completed":
            return {"ok": True, "duplicate": True}
        # 终态不可逆：已取消/失败任务的迟到回调仍保留完整成品，但不复活任务。
        if task.status == "cancelled":
            if data.node_id and not task.node_id:
                task.node_id = data.node_id
            kept = await _record_kept_outputs()
            return {"ok": True, "suppressed": True, "kept_outputs": kept}
        if task.status == "failed":
            if data.node_id and not task.node_id:
                task.node_id = data.node_id
            kept = await _record_kept_outputs()
            return {"ok": True, "suppressed": True, "kept_outputs": kept}

        # 记录实际执行节点；取消分支提前返回而遗漏回填是原 node_id 缺口来源。
        if data.node_id:
            task.node_id = data.node_id

        # 优先使用创建任务时固化的快照，避免回调时候选现状变化造成错绑。
        output_clip_ids = task.output_clip_ids
        if output_clip_ids is None:
            # 历史任务没有冻结快照时不再按“当前候选”猜绑定：no_cut/output_id
            # 的源片时间轴尤其可能碰巧与候选重合。宁可保留无关联，也不能制造
            # 错误元数据；重试新任务会继续携带 NULL，回调同样保持不绑定。
            output_clip_ids = {}

        # 快照里的候选可能在长任务执行期间被删除。锁定仍存在的候选行，既避免
        # 回调插入悬空 FK，也与删除/清空候选的写路径形成串行化。
        existing_clip_ids = await lock_existing_clip_ids(
            db, (output_clip_ids or {}).values()
        )

        for out in data.outputs:
            fname = out.get("file_name", "")
            file_key = out.get("file_key", "")
            base = strip_output_extension(fname)
            clip_id = output_clip_ids.get(base)
            if clip_id is None and int(task.hook_mix_output_count or 1) > 1 \
                    and task.hook_mix_mode in ("random", "combine"):
                clip_id = output_clip_ids.get(re.sub(r"-v\d+$", "", base))
            if isinstance(clip_id, uuid.UUID) and clip_id not in existing_clip_ids:
                clip_id = None
            elif isinstance(clip_id, str):
                try:
                    clip_id = uuid.UUID(clip_id)
                except ValueError:
                    clip_id = None
                else:
                    if clip_id not in existing_clip_ids:
                        clip_id = None

            # 同一 file_key 已存在则跳过，避免重复回调/重跑时输出记录叠加
            if file_key:
                existing_out = await db.execute(
                    select(SliceOutput).where(
                        SliceOutput.task_id == tid,
                        SliceOutput.file_key == file_key,
                    )
                )
                if existing_out.scalar_one_or_none():
                    continue

            db_output = SliceOutput(
                task_id=tid,
                clip_id=clip_id,
                file_key=file_key,
                file_name=fname,
                duration=out.get("duration"),
                file_size=out.get("file_size"),
                created_at=now,
            )
            db.add(db_output)
            created_outputs.append(db_output)

        task.status = "completed"
        task.progress = 100.0
        task.output_count = data.output_count or len(data.outputs)
        task.completed_at = now
        task.error_message = None
        logger.info("Slice task %s completed with %d outputs", task_id, task.output_count)
        # 真分片聚合：分片行终态写入的同一事务内重算父行（FOR UPDATE 行锁+纯函数重算）
        if task.parent_task_id:
            await recalc_parent_task_status(db, task.parent_task_id)

        # 完成时清理 Redis hash 里的 error 字段：任务成功但 error 残留会误导
        # 查状态（"completed 但 error 还在"）。失败路径由 worker 写 error，成功路径在此清掉。
        try:
            _redis = await get_redis()
            await _redis.hdel(f"slice:task:{task_id}", "error")
        except Exception:  # noqa: BLE001 - 清理失败不影响主流程
            logger.warning("清理任务 %s 的 Redis error 字段失败", task_id)

        # 推进剧集状态：所有切片任务完成后置为 completed（而非仅依赖最近一条）
        await _refresh_episode_status(db, task.episode_id)

    elif data.status == "progress":
        # 终态任务的迟到进度不改变已完成/失败/取消的展示状态。
        if task.status in ("completed", "failed", "cancelled"):
            return {"ok": True, "suppressed": True}
        if data.progress is not None:
            task.progress = max(task.progress or 0, data.progress)
        # 真分片聚合：进度回调同样重算父行（k≤3 重算成本可忽略，父进度实时爬动）
        if task.parent_task_id:
            await recalc_parent_task_status(db, task.parent_task_id)

    else:  # failed
        # 终态守卫：已取消/已完成/失败任务不再被迟到失败覆盖。
        if task.status in ("cancelled", "completed", "failed"):
            if task.status in ("cancelled", "failed"):
                if data.node_id and not task.node_id:
                    task.node_id = data.node_id
                kept = await _record_kept_outputs()
                return {"ok": True, "suppressed": True, "kept_outputs": kept}
            return {"ok": True, "suppressed": True}
        task.status = "failed"
        if data.node_id:
            task.node_id = data.node_id
        task.error_message = (data.error or "Worker 报告错误")[:2000]
        task.completed_at = now
        logger.warning("Slice task %s failed: %s", task_id, task.error_message)

        # 失败保留已出成品（2026-11-24 用户需求）：worker 已把引擎失败前完整产出
        # 的成品上传，这里入库为该任务的可下载成品。clip_id 不映射（选点可能未定稿）。
        await _record_kept_outputs()

        # 任务失败也刷新剧集状态（保证不是"最近一条未完成就永远切片中"）
        await _refresh_episode_status(db, task.episode_id)
        # 真分片聚合：分片行失败同一事务内重算父行（部分失败口径见 recalc）
        if task.parent_task_id:
            await recalc_parent_task_status(db, task.parent_task_id)

    await db.flush()

    # 多视频号素材去重：variant_count>1 时对本次新建的每个切片输出触发变体生成（异步，不阻塞主链路）
    # 对齐 celery slice_task（backend/app/celery/tasks.py 1214-1227）逻辑：零侵入，variant_count<=1 直接跳过。
    variant_count = int(task.variant_count or 1) if task.variant_count else 1
    if variant_count > 1 and created_outputs:
        try:
            from app.celery.variant_tasks import generate_variants_task
            for out in created_outputs:
                generate_variants_task.delay(
                    str(out.id),
                    count=variant_count,
                    base_dedupe=task.dedupe_config,
                    created_by=None,
                )
            logger.info(
                "已投递变体生成任务: task=%s outputs=%s variant_count=%s",
                task_id, len(created_outputs), variant_count,
            )
        except Exception as e:  # noqa: BLE001 - 投递失败不阻塞回调主流程
            logger.exception("投递变体生成任务失败 task=%s: %s", task_id, e)

    return {"ok": True}


@worker_router.post("/slice-tasks/{task_id}/progress")
async def update_slice_progress(
    task_id: str,
    data: dict,
    x_worker_token: Optional[str] = Header(default=None, alias="X-Worker-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Worker 实时进度上报端点。"""
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    # 鉴权
    if not await _verify_worker_token(task_id, x_worker_token):
        raise HTTPException(status_code=401, detail="无效的 Worker Token")

    result = await db.execute(
        select(SliceTask).where(SliceTask.id == tid).with_for_update()
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    progress = data.get("progress")
    # 独立 progress 端点同样受终态守卫约束，避免取消后耗时/进度继续增长。
    if task.status in ("completed", "failed", "cancelled"):
        return {"ok": True, "suppressed": True}
    if progress is not None:
        task.progress = max(task.progress or 0, progress)
    # 真分片聚合：独立进度端点同口径重算父行
    if task.parent_task_id:
        await recalc_parent_task_status(db, task.parent_task_id)
        task.progress = max(task.progress or 0, float(progress))

    await db.flush()
    return {"ok": True}


async def _load_shard_children(db: AsyncSession, parent_id) -> list:
    """真分片：加载某父行下的全部分片行（按 shard_index 序）。"""
    return (
        await db.execute(
            select(SliceTask)
            .where(SliceTask.parent_task_id == parent_id)
            .order_by(SliceTask.shard_index.asc())
        )
    ).scalars().all()


async def _reset_shard_for_rerun(db: AsyncSession, shard: SliceTask) -> None:
    """真分片父级重试：把失败/取消的分片行原行复位重投（聚合关系保留）。

    原行复用（而非新建任务行）避免父聚合 output_count 双计；Redis 旧 hash
    （含终态标记与取消标记）整体清除，回调 Token 由 _publish_to_worker 重发。
    断点续传临时目录已被原节点清理，接管方全量重跑该分片（终态 hash 清除后
    不会被 ACK 跳过）；成品 file_key 回调去重防重复行。
    """
    shard.status = "pending"
    shard.progress = 0.0
    shard.error_message = None
    shard.completed_at = None
    try:
        _redis = await get_redis()
        await _redis.delete(f"slice:task:{shard.id}")
    except Exception:  # noqa: BLE001 - Redis 清理失败不阻断重投
        logger.warning("清除分片 %s 旧任务 hash 失败（重投继续）", shard.id)
    await remove_slice_task_from_streams(str(shard.id))


async def _republish_shard(db: AsyncSession, shard: SliceTask, episode: Episode, source_file_key, source_bucket: str) -> bool:
    """按分片行自身字段重建 payload 并发布（与创建期同一发布函数）。

    真分片二期：钩子任务的显式分配表不落列——有父行时从父行全集 cutlist 现场重算
    （公式与创建期同源 build_shard_hook_assignments），保证重跑/补投不退化为随机。
    """
    hook_assignments_json = None
    if shard.parent_task_id and (shard.hook_video_keys or shard.hook_video_key):
        parent = (
            await db.execute(select(SliceTask).where(SliceTask.id == shard.parent_task_id))
        ).scalar_one_or_none()
        if parent and parent.cutlist:
            hook_count = len(parent.hook_video_keys or []) or (1 if parent.hook_video_key else 0)
            built = build_shard_hook_assignments(
                parent.cutlist, shard.cutlist, hook_count,
                parent.hook_mix_output_count or 0,
            )
            if built:
                hook_assignments_json = json.dumps(built[0])
    return await _publish_to_worker(
        db,
        shard,
        episode,
        shard.cutlist,
        None,  # intervals 仅 scrub 使用
        source_file_key,
        shard.dedupe_config,
        shard.watermark_config,
        None,  # encoder：引擎自动探测（与既有 retry 口一致）
        shard.vert2horiz_config,
        shard.badges_config,
        shard.badge_default_width or 0,
        source_bucket or settings.MINIO_BUCKET_RAW,
        shard.subtitle_config,
        shard.text_overlays_config,
        shard.subtitle_mask_config,
        shard.watermark_mask_config,
        bool(shard.subtitle_align_mask) if shard.subtitle_align_mask is not None else True,
        shard.cover_image_key,
        shard.output_tier,
        shard.hook_video_key,
        shard.hook_video_keys,
        shard.outro_video_key,
        shard.hook_mix_mode,
        shard.hook_mix_output_count,
        shard.hook_position,
        hook_assignments=hook_assignments_json,
        hook_transition_enabled=bool(shard.hook_transition_enabled),
    )


@router.post("/slice-tasks/{task_id}/retry", response_model=SliceRunResponse)
async def retry_slice_task(
    task_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Retry a failed or cancelled slice task by re-dispatching it to Worker（数据隔离）. """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)

    # 2026-11-20 评审（SRE P0-2）：processing 也是可重试状态——Remotion 短路/回收
    # 缺位时任务会永久 processing（PR402 同族），此前 cancel/retry 双门全关，
    # 用户只能干瞪眼。
    if task.status not in ("failed", "cancelled", "completed", "processing"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot retry task with status '{task.status}'",
        )
    # ── 真分片父级语义（docs/1128-v2 §4.4）─────────────────────────────────
    # 分片行/父行的 retry 一律父级：只重跑失败/取消的分片（已完成分片不重跑、
    # 成品不重复），聚合关系保留——禁止现有「新建独立任务复制 cutlist」路径
    # 作用于分片任务（会散落孤儿、父聚合永远收不到）。
    children = await _load_shard_children(db, task.id)
    if children:
        rerun = [c for c in children if c.status in ("failed", "cancelled")]
        if not rerun:
            raise HTTPException(status_code=400, detail="没有可重试的分片（全部成功或仍在运行）")
        episode = (
            await db.execute(select(Episode).where(Episode.id == task.episode_id))
        ).scalar_one_or_none()
        source_file_key = task.source_file_key or (episode.source_file_key if episode else None)
        if not source_file_key:
            raise HTTPException(status_code=400, detail="Episode has no source file")
        source_bucket = task.source_bucket or settings.MINIO_BUCKET_RAW
        for c in rerun:
            await _reset_shard_for_rerun(db, c)
        for c in rerun:
            ok = await _republish_shard(db, c, episode, source_file_key, source_bucket)
            if not ok:
                c.status = "failed"
                c.error_message = "分片重投发布失败"
                await db.commit()
                raise HTTPException(status_code=500, detail="分片重投发布失败，请检查 Redis 连接")
        task.status = "running"
        task.progress = 0.0
        task.error_message = None
        await db.commit()
        return SliceRunResponse(
            task_id=str(task.id),
            engine="worker",
            message=f"已重投 {len(rerun)}/{len(children)} 个失败分片（其余分片成品保留），父任务继续聚合",
            fallback_whole_video=False,
        )
    if task.parent_task_id is not None:
        # 分片行上点重试 = 父级语义只重跑该片（其余分片不动）
        if task.status not in ("failed", "cancelled"):
            raise HTTPException(status_code=400, detail="该分片仍在运行，无需重试")
        parent = (
            await db.execute(select(SliceTask).where(SliceTask.id == task.parent_task_id).with_for_update())
        ).scalar_one_or_none()
        if parent is None:
            raise HTTPException(status_code=404, detail="Parent slice task not found")
        episode = (
            await db.execute(select(Episode).where(Episode.id == task.episode_id))
        ).scalar_one_or_none()
        source_file_key = task.source_file_key or (episode.source_file_key if episode else None)
        if not source_file_key:
            raise HTTPException(status_code=400, detail="Episode has no source file")
        source_bucket = task.source_bucket or settings.MINIO_BUCKET_RAW
        await _reset_shard_for_rerun(db, task)
        ok = await _republish_shard(db, task, episode, source_file_key, source_bucket)
        if not ok:
            task.status = "failed"
            task.error_message = "分片重投发布失败"
            await db.commit()
            raise HTTPException(status_code=500, detail="分片重投发布失败，请检查 Redis 连接")
        await recalc_parent_task_status(db, parent.id)
        await db.commit()
        return SliceRunResponse(
            task_id=str(parent.id),
            engine="worker",
            message=f"分片 {task.shard_index}/{task.shard_total} 已重投",
            fallback_whole_video=False,
        )

    # processing 任务重试＝旧任务放弃：显式置 cancelled 留痕（否则旧行永远 processing）
    if task.status == "processing":
        task.status = "cancelled"
        task.error_message = "用户手动重试：原任务放弃重切"
        task.completed_at = datetime.utcnow()

    episode = await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ep = episode.scalar_one_or_none()
    if not ep:
        raise HTTPException(status_code=404, detail="Episode not found")

    source_file_key = task.source_file_key or ep.source_file_key
    source_bucket = task.source_bucket or settings.MINIO_BUCKET_RAW
    if not source_file_key:
        raise HTTPException(status_code=400, detail="Episode has no source file")

    # 派发前防呆（同 run_slice）：重试用旧 cutlist+旧源，源若被换短同样会错位
    # 末参只进日志，传 task.episode_id（retry 口没有 run_slice 里那个 `eid` 局部变量，
    # 钉住它的用例是 test_publish_dispatch_commit_race.py::
    #   test_publish_to_worker_retry_entry_slice_task_visible_at_dispatch_time
    # （11-25 全套跑出来那次红就是这里的 NameError：重试口没有 eid，只有 tid）
    await _validate_cutlist_fits_source(
        source_bucket, source_file_key, task.cutlist or "", task.episode_id
    )

    engine = _resolve_engine(None)  # 沿用默认引擎

    new_task = SliceTask(
        episode_id=task.episode_id,
        mode=task.mode,
        cutlist=task.cutlist,
        intervals=task.intervals,
        dedupe_config=task.dedupe_config,
        variant_count=getattr(task, "variant_count", None),
        # 重试时保留原任务的源与水印/角标配置
        source_bucket=source_bucket,
        source_file_key=source_file_key,
        watermark_config=task.watermark_config,
        badges_config=task.badges_config,
        vert2horiz_config=task.vert2horiz_config,
        subtitle_config=task.subtitle_config,
        subtitle_align_mask=getattr(task, "subtitle_align_mask", True),
        subtitle_mask_config=task.subtitle_mask_config,
        text_overlays_config=task.text_overlays_config,
        watermark_mask_config=task.watermark_mask_config,
        cover_image_key=task.cover_image_key,
        hook_video_key=getattr(task, "hook_video_key", None),
        hook_video_keys=getattr(task, "hook_video_keys", None),
        outro_video_key=getattr(task, "outro_video_key", None),
        hook_mix_mode=getattr(task, "hook_mix_mode", None),
        hook_mix_output_count=getattr(task, "hook_mix_output_count", None),
        hook_position=getattr(task, "hook_position", None),
        hook_transition_enabled=bool(getattr(task, "hook_transition_enabled", False)),
        remotion_mix_config=getattr(task, "remotion_mix_config", None),
        output_tier=getattr(task, "output_tier", None) or "auto",
        output_clip_ids=getattr(task, "output_clip_ids", None),
        status="pending",
        progress=0.0,
    )

    # 全局并发闸门：重试同样受 max_concurrent_tasks 限制，避免堆积
    await _acquire_concurrency_slot(db)

    db.add(new_task)
    await db.flush()
    await db.refresh(new_task)

    # ── 评审 P0（2026-12-03 调度专家）：retry 接分片────────────────────────
    # 重试从不分片曾让 87 输出的重试白付 ~3 小时（7a2bc60d）。新建任务即父行：
    # 子行复制其列并按父 cutlist 切块，逐片 _republish_shard（分配表从父行现场
    # 重算，见该函数注释）；失败 → 父行+全部子行置 failed，不留半套。
    if engine == "worker" and new_task.cutlist and new_task.cutlist.strip():
        try:
            _sharding_on = await get_slice_sharding_enabled(db)
        except Exception:  # noqa: BLE001
            _sharding_on = False
        _retry_shim = SimpleNamespace(
            target_node_id=None,
            no_cut=False,
            output_id=(new_task.source_bucket == "sliced") or None,
            hook_video_key=new_task.hook_video_key,
            hook_video_keys=new_task.hook_video_keys,
            outro_video_key=new_task.outro_video_key,
            hook_mix_mode=new_task.hook_mix_mode,
            hook_mix_output_count=new_task.hook_mix_output_count,
            dual_mix_enabled=bool(
                new_task.dual_mix_config
                and json.loads(new_task.dual_mix_config).get("enabled") is True
            ),
        )
        retry_shards, retry_reason = plan_shards_with_reason(
            sharding_enabled=_sharding_on,
            engine=engine,
            data=_retry_shim,
            remotion_mix_config=new_task.remotion_mix_config,
            cutlist=new_task.cutlist,
        )
        logger.info(
            "分片决策(重试) task=%s: %s",
            new_task.id,
            f"sharded={len(retry_shards)}" if retry_shards else f"skipped ({retry_reason})",
        )
        if retry_shards and len(retry_shards) > 1:
            _episode_row = (
                await db.execute(select(Episode).where(Episode.id == new_task.episode_id))
            ).scalar_one_or_none()
            _src_key = new_task.source_file_key or (
                _episode_row.source_file_key if _episode_row else None
            )
            if not _src_key:
                raise HTTPException(status_code=400, detail="Episode has no source file")
            _src_bucket = new_task.source_bucket or settings.MINIO_BUCKET_RAW
            _k = len(retry_shards)
            _full_snapshot = new_task.output_clip_ids or {}
            _children = []
            for _si, _sc in enumerate(retry_shards, 1):
                _shard_names = set(parse_cutlist_groups(_sc).keys())
                _child = SliceTask(
                    episode_id=new_task.episode_id,
                    mode=new_task.mode,
                    cutlist=_sc,
                    output_clip_ids={n: _full_snapshot[n] for n in _shard_names if n in _full_snapshot},
                    intervals=None,
                    dedupe_config=new_task.dedupe_config,
                    variant_count=new_task.variant_count,
                    source_bucket=new_task.source_bucket,
                    source_file_key=new_task.source_file_key,
                    subtitle_align_mask=new_task.subtitle_align_mask,
                    vert2horiz_config=new_task.vert2horiz_config,
                    watermark_config=new_task.watermark_config,
                    badges_config=new_task.badges_config,
                    badge_default_width=new_task.badge_default_width,
                    subtitle_config=new_task.subtitle_config,
                    subtitle_mask_config=new_task.subtitle_mask_config,
                    text_overlays_config=new_task.text_overlays_config,
                    watermark_mask_config=new_task.watermark_mask_config,
                    remotion_mix_config=None,
                    cover_image_key=new_task.cover_image_key,
                    hook_video_key=new_task.hook_video_key,
                    hook_video_keys=new_task.hook_video_keys,
                    outro_video_key=new_task.outro_video_key,
                    hook_mix_mode=new_task.hook_mix_mode,
                    hook_mix_output_count=None,  # 由 _republish_shard 按分配表长度缩放
                    hook_position=new_task.hook_position,
                    dual_mix_config=None,
                    output_tier=new_task.output_tier,
                    parent_task_id=new_task.id,
                    shard_index=_si,
                    shard_total=_k,
                    status="pending",
                    progress=0.0,
                )
                db.add(_child)
                _children.append(_child)
            await db.flush()
            new_task.status = "running"
            new_task.progress = 0.0
            if not new_task.started_at:
                new_task.started_at = datetime.utcnow()
            for _child in _children:
                _ok = await _republish_shard(
                    db, _child, _episode_row, _src_key, _src_bucket
                )
                if not _ok:
                    for _c in _children:
                        _c.status = "failed"
                        _c.error_message = "分片重试发布失败"
                        _c.completed_at = datetime.utcnow()
                    new_task.status = "failed"
                    new_task.error_message = "分片重试发布失败，请检查 Redis 连接"
                    new_task.completed_at = datetime.utcnow()
                    await db.commit()
                    raise HTTPException(status_code=500, detail="分片重试发布失败，请检查 Redis 连接")
            await db.commit()
            return SliceRunResponse(
                task_id=str(new_task.id),
                engine="worker",
                message=f"重试已按 {len(retry_shards)} 个分片并行派发（父任务 {new_task.id}），完成后自动聚合",
                fallback_whole_video=False,
            )

    # Remotion 任务重试：沿用渲染管线（2026-11-21 SRE P2-2 落地 + bb85a0c0 实测教训：
    # 此前 retry 一律走 ffmpeg 分发，remotion_mix_config 残留但增强静默丢失，
    # 20 个普通切片顶包 Remotion 成品）。重试条件与原派发一致：remotion_mix_config 存在
    # 即代表原任务走了渲染管线（原派发还要求 highlight_mix_enabled，能进到
    # remotion_mix_config 落库的必然满足）。
    # 专项评审修正（2026-11-23）：remotion_mix_config 的落库只代表「Remotion 开关
    # 开启」，与 highlight_mix_enabled 互相独立——仅开 Remotion 未开高光混剪的历史
    # 任务当年走的是 ffmpeg（slice.py 短路注释自证）。用 remotion_status 是否落库
    # 判定原任务是否真的走过渲染管线（渲染流程必置 rendering/failed/done），
    # 避免把 ffmpeg 历史任务错误顶进渲染管线。
    if (
        new_task.remotion_mix_config
        and new_task.remotion_mix_config.get("enabled")
        and getattr(task, "remotion_status", None)
        and new_task.cutlist and new_task.cutlist.strip()
    ):
        new_task.status = "processing"
        new_task.progress = 1.0
        new_task.remotion_status = None
        await db.commit()
        try:
            run_remotion_mix_task.delay(str(new_task.id))
        except Exception as e:
            # 专项评审修正：投递失败必须连 status 一起落 failed——
            # 停留在 processing/1% 无任何自动回收（巡检只扫 running/pending）
            new_task.status = "failed"
            new_task.remotion_status = "failed"
            new_task.error_message = f"投递 Remotion 渲染任务失败: {e}"
            await db.commit()
            raise HTTPException(status_code=500, detail="投递 Remotion 渲染任务失败")
        return SliceRunResponse(
            task_id=str(new_task.id),
            engine="remotion",
            message="Remotion 增强混剪重试已启动（沿用原任务渲染配置），完成后可在成品列表查看",
            fallback_whole_video=False,
        )

    if engine == "worker":
        await ensure_bucket(settings.MINIO_BUCKET_SLICED)
        published = await _publish_to_worker(
            db,
            new_task,
            ep,
            task.cutlist or "",
            task.intervals or "",
            source_file_key,
            task.dedupe_config,
            task.watermark_config,
            None,
            task.vert2horiz_config,
            task.badges_config,
            task.badge_default_width or 0,
            source_bucket,
            task.subtitle_config,
            task.text_overlays_config,
            task.subtitle_mask_config,
            task.watermark_mask_config,
            getattr(task, "subtitle_align_mask", True),
            task.cover_image_key,
            getattr(task, "output_tier", None) or "auto",
            getattr(task, "hook_video_key", None),
            getattr(task, "hook_video_keys", None),
            getattr(task, "outro_video_key", None),
            getattr(task, "hook_mix_mode", None),
            getattr(task, "hook_mix_output_count", None),
            getattr(task, "hook_position", None),
            hook_transition_enabled=bool(getattr(task, "hook_transition_enabled", False)),
        )

        if not published:
            # 同 run 路径：行已在投递前提交，失败分支必须提交终态而非仅 flush，
            # 避免留下悬挂的 pending 行（Issue #355）。
            new_task.status = "failed"
            new_task.error_message = "发布到 Worker 队列失败"
            new_task.completed_at = datetime.utcnow()
            await db.commit()
            raise HTTPException(
                status_code=500,
                detail="发布切片任务到 Worker 队列失败",
            )
    elif engine == "local":
        # 单机同步执行：直接 await 引擎（复用 run_slice_fast/scrub），不走队列。
        # 先 commit 任务记录，确保 _save_slice_outputs 的独立会话能读到刚创建的 slice_task。
        await db.commit()
        try:
            await _dispatch_local(
                new_task,
                ep,
                task.cutlist or "",
                task.intervals or "",
                source_file_key,
                task.dedupe_config,
                None,
                source_bucket,
                task.watermark_config,
                None,
                task.vert2horiz_config,
                task.badges_config,
                task.badge_default_width or 0,
                task.subtitle_config,
                task.text_overlays_config,
                task.subtitle_mask_config,
                task.watermark_mask_config,
                getattr(task, "subtitle_align_mask", True),
                task.cover_image_key,
                getattr(task, "output_tier", None) or "auto",
                getattr(task, "hook_video_key", None),
                getattr(task, "hook_video_keys", None),
                getattr(task, "hook_mix_mode", None),
                getattr(task, "hook_mix_output_count", None),
                getattr(task, "hook_position", None),
                None,
            )
        except HTTPException:
            raise
        except Exception as e:
            new_task.status = "failed"
            new_task.error_message = f"本地同步切片失败: {e}"
            await db.flush()
            raise HTTPException(status_code=500, detail=f"本地同步切片任务失败: {e}")
    else:
        try:
            await _dispatch_celery(
                new_task,
                ep,
                task.cutlist or "",
                task.intervals or "",
                source_file_key,
                task.dedupe_config,
                None,
                task.watermark_config,
                None,
                task.vert2horiz_config,
                task.badges_config,
                task.badge_default_width or 0,
                source_bucket,
                task.subtitle_config,
                task.text_overlays_config,
                task.subtitle_mask_config,
                task.watermark_mask_config,
                getattr(task, "subtitle_align_mask", True),
                task.cover_image_key,
                getattr(task, "output_tier", None) or "auto",
                getattr(task, "hook_video_key", None),
                getattr(task, "hook_video_keys", None),
                getattr(task, "hook_mix_mode", None),
                getattr(task, "hook_mix_output_count", None),
                getattr(task, "hook_position", None),
                None,
            )
        except Exception as e:
            new_task.status = "failed"
            new_task.error_message = f"Celery 分发失败: {e}"
            await db.flush()
            raise HTTPException(status_code=500, detail=f"Celery 分发切片任务失败: {e}")

    if engine != "local":
        new_task.status = "running"
        new_task.started_at = datetime.utcnow()
        if ep.status not in ("slicing", "completed"):
            ep.status = "slicing"
        await db.flush()

        return SliceRunResponse(
            task_id=str(new_task.id),
            engine=engine,
            message="切片任务已重新发布到 Worker 队列",
        )

    # local 同步模式：重试已同步完成
    return SliceRunResponse(
        task_id=str(new_task.id),
        engine=engine,
        message="切片任务已同步完成",
    )


@router.post("/slice-tasks/{task_id}/cancel", response_model=dict)
async def cancel_slice_task(
    task_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Cancel a running slice task（数据隔离）. 

    Worker 模式下，取消操作会同时更新数据库状态并写入 Redis 任务 Hash，
    Worker 端通过轮询任务 Hash 感知取消并强杀 ffmpeg 进程。
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    # 取消与回调用同一行锁串行化终态写入，避免取消后仍被迟到 running/failed 覆盖。
    result = await db.execute(
        select(SliceTask).where(SliceTask.id == tid).with_for_update()
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)

    # 2026-11-20 评审（SRE P0-2）：processing 同样可取消——Remotion 路径派发后
    # 钉在 processing/1%，此前 cancel/retry 双门全关形成「三无死角」。
    # 取消 processing 依赖 Remotion 回写的终态守卫防复活（见 remotion_tasks）。
    if task.status not in ("pending", "running", "processing"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel task with status '{task.status}'",
        )

    # ── 真分片父级扇出（docs/1128-v2 §4.3）─────────────────────────────────
    # 取消父任务 = 逐分片走现有取消出口（DB 终态 + Redis 取消标记 + 流清理），
    # 终态守卫天然挡住迟到回调复活；父行先幂等写 cancelled（本函数行锁已持）。
    shard_children = await _load_shard_children(db, task.id)
    if shard_children:
        for c in shard_children:
            if c.status in ("pending", "running", "processing"):
                c.status = "cancelled"
                c.completed_at = datetime.utcnow()
                await mark_task_cancelled(str(c.id))
                try:
                    await remove_slice_task_from_streams(str(c.id))
                except Exception:  # noqa: BLE001 - 流清理失败不阻断取消
                    logger.warning("清理分片 %s 流消息失败（取消继续）", c.id)
        task.status = "cancelled"
        task.completed_at = datetime.utcnow()
        await db.flush()
        await _refresh_episode_status(db, task.episode_id)
        return {
            "message": f"父任务已取消（{len(shard_children)} 个分片全部终止，Worker 端将收到取消信号并终止 ffmpeg）",
            "task_id": task_id,
        }

    task.status = "cancelled"
    # 取消即终态：写入完成时间，前端耗时才会停在取消时刻，而不是一直累计到现在。
    # 兼容历史 cancelled 行：前端在缺少 completed_at 时回退最后进度心跳。
    task.completed_at = datetime.utcnow()
    await db.flush()
    # 真分片：分片行被直接取消 → 同事务重算父行（可能提前到终态）
    if task.parent_task_id is not None:
        await recalc_parent_task_status(db, task.parent_task_id)
    # 取消本身也是终态变化；不能依赖迟到回调刷新，否则最后一条任务取消后
    # 剧集会永久停留在 slicing。
    await _refresh_episode_status(db, task.episode_id)

    # 写入 Redis，通知 Worker 端强杀任务
    await mark_task_cancelled(task_id)

    # 本地引擎（SLICE_ENGINE=local）同步路径：引擎子进程由后端进程内运行，
    # 这里直接查杀（连带 ffmpeg 子进程），避免「前端停任务后 ffmpeg 白跑」。
    # Worker/Celery 路径无本地进程登记，kill 返回 False 由 Worker 端 Redis 轮询处理。
    from app.services.slice_service import kill_slice_proc
    killed = await kill_slice_proc(task_id)
    if killed:
        logger.info("Local slice 引擎子进程已终止 task=%s", task_id)

    return {"message": "任务已取消（Worker 端将收到取消信号并终止 ffmpeg）", "task_id": task_id}


@router.delete("/slice-tasks/{task_id}", status_code=200)
async def delete_slice_task(
    task_id: str,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """删除切片任务，同时删除其输出文件（MinIO 临时资源，数据隔离）。

    - 若任务正在运行/排队，先取消（写入 Redis 取消标记，Worker 端会强杀 ffmpeg）
    - 删除该任务在 MinIO sliced 桶中的全部输出对象
    - 级联删除数据库中的 SliceOutput / Publication 等关联记录
    """
    try:
        tid = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID format")

    result = await db.execute(select(SliceTask).where(SliceTask.id == tid))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Slice task not found")

    # 数据隔离
    episode = (
        await db.execute(select(Episode).where(Episode.id == task.episode_id))
    ).scalar_one_or_none()
    if episode:
        await check_project_access_by_episode(db, episode, current_user)

    # ── 真分片父级扇出（docs/1128-v2 §4.3）─────────────────────────────────
    # 删除父任务 = 逐分片清理（各分片独立 MinIO 前缀，父删除清不到子前缀）+
    # 级联删除 DB 行；删除父行时其行也会被分片行的 FK 级联（parent 无 FK 约束，
    # 用显式循环保证顺序与日志）。
    shard_children = await _load_shard_children(db, task.id)
    if shard_children:
        removed = 0
        for c in shard_children:
            if c.status in ("pending", "running", "processing"):
                c.status = "cancelled"
                await mark_task_cancelled(str(c.id))
            try:
                await remove_slice_task_from_streams(str(c.id))
            except Exception:  # noqa: BLE001
                pass
            try:
                objs = await list_files(settings.MINIO_BUCKET_SLICED, prefix=_output_prefix(c))
                for obj in objs:
                    await delete_file(settings.MINIO_BUCKET_SLICED, obj["key"])
            except Exception as e:  # noqa: BLE001 - MinIO 清理失败不阻断 DB 删除
                logger.warning("Failed to delete MinIO outputs for shard %s: %s", c.id, e)
            await db.delete(c)
            removed += 1
        logger.info("Sharded task %s deleted with %d shards", task.id, removed)

    # 真分片：直接删除分片行仅在父行已终态时允许（运行中的父任务请先取消，否则
    # 聚合语义混乱——剩余分片继续跑而父行少一块）
    if task.parent_task_id is not None:
        parent_row = (
            await db.execute(select(SliceTask).where(SliceTask.id == task.parent_task_id))
        ).scalar_one_or_none()
        if parent_row and parent_row.status not in ("completed", "failed", "cancelled"):
            raise HTTPException(
                status_code=400,
                detail="该分片所属父任务仍在运行：请先取消父任务再删除分片",
            )

    # 正在运行/排队中的任务先取消，避免 Worker 还在写入
    if task.status in ("pending", "running"):
        task.status = "cancelled"
        await mark_task_cancelled(task_id)
        # 本地引擎同步路径：直接查杀引擎子进程（连带 ffmpeg），避免删任务后白跑
        from app.services.slice_service import kill_slice_proc
        if await kill_slice_proc(task_id):
            logger.info("Local slice 引擎子进程已终止（删除任务） task=%s", task_id)
        await db.flush()

    # 清理该任务在 Redis Stream（含消费者组 PEL）中的残留消息，
    # 避免 Worker 读到已删除任务的 task_id 反复重试而卡死队列
    await remove_slice_task_from_streams(task_id)

    # 删除该任务在 MinIO 中的输出文件（slices/{episode}/{task}/ 前缀）
    prefix = _output_prefix(task)
    try:
        objs = await list_files(settings.MINIO_BUCKET_SLICED, prefix=prefix)
        for obj in objs:
            await delete_file(settings.MINIO_BUCKET_SLICED, obj["key"])
        if objs:
            logger.info("Deleted %d output files for slice task %s from MinIO", len(objs), task_id)
    except Exception as e:
        logger.warning("Failed to delete MinIO outputs for task %s: %s", task_id, e)

    # 删除数据库记录（级联删除 SliceOutput / Publication / PublishTask）
    episode_id_for_refresh = task.episode_id
    await db.delete(task)
    await db.flush()

    # 删除后刷新剧集状态（避免删除了任务仍停留在 slicing）
    await _refresh_episode_status(db, episode_id_for_refresh)
    await db.flush()

    return {"message": "任务已删除，相关输出文件已清理", "task_id": task_id}
