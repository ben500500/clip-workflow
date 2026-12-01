import asyncio
import json
import logging
import os
import shutil
import tempfile
import uuid
from datetime import datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.models import Project, Episode, User
from app.services.upload_service import (
    create_upload_session,
    write_chunk,
    get_upload_progress,
    delete_upload_session,
    finalize_upload,
    validate_file_name,
)
from app.services.minio_service import upload_file_from_path
from app.utils.helpers import utc_iso

logger = logging.getLogger(__name__)

router = APIRouter()


class UploadResumeRequest(BaseModel):
    file_name: str
    file_size: int
    chunk_size: Optional[int] = 5 * 1024 * 1024
    metadata: Optional[dict] = {}


class UploadResumeResponse(BaseModel):
    id: str
    file_name: str
    file_size: int
    chunk_size: int
    offset: int
    metadata: dict


class UploadProgressResponse(BaseModel):
    id: str
    file_name: str
    file_size: int
    offset: int
    completed: bool
    progress_pct: float


class UploadCompleteRequest(BaseModel):
    upload_id: str
    project_id: str
    title: Optional[str] = None
    episode_no: Optional[int] = None


class MultiUploadResponse(BaseModel):
    project_id: str
    project_name: str
    episodes: List[dict]
    message: str
    # 秒差检测（音画同步）命中警告：开启检测后不同步的视频不拦截，仅提示并标注
    warnings: List[str] = []


def _serialize_episode(episode: Episode) -> dict:
    return {
        "id": str(episode.id),
        "project_id": str(episode.project_id),
        "title": episode.title,
        "episode_no": episode.episode_no,
        "source_file_key": episode.source_file_key,
        "cover_image_key": episode.cover_image_key,
        "duration": episode.duration,
        "resolution": episode.resolution,
        "file_size": episode.file_size,
        "status": episode.status,
        "created_at": utc_iso(episode.created_at) if episode.created_at else "",
        "updated_at": utc_iso(episode.updated_at) if episode.updated_at else "",
        # 秒差检测（音画同步）标注
        "av_sync_warning": bool(episode.av_sync_warning) if episode.av_sync_warning is not None else False,
        "av_sync_diff": episode.av_sync_diff,
    }


async def _check_project_access(project: Project, current_user: User):
    """数据隔离：上传素材前校验项目访问权限。

    口径与 services.data_scope.can_access_project 完全一致：运营专员仅可向
    自己创建的项目上传，但**无主项目（created_by IS NULL）视为公共项目**，人人可上传。
    """
    if current_user is None:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.services.data_scope import can_access_project
    if not can_access_project(project, current_user):
        raise HTTPException(status_code=404, detail="Project not found")


async def _store_uploaded_file(
    upload_id: str,
    project_id: uuid.UUID,
    file_name: str,
    file_size: int,
    db: AsyncSession,
    title: Optional[str] = None,
    episode_no: Optional[int] = None,
) -> Episode:
    """Finalize an upload session into MinIO and create an Episode record."""
    project_result = await db.execute(select(Project).where(Project.id == project_id))
    if not project_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    safe_name = validate_file_name(file_name)
    local_path = f"/tmp/uploads/{upload_id}_final.mp4"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    result_path = finalize_upload(upload_id, local_path)
    if not result_path:
        raise HTTPException(status_code=400, detail="Upload session is not complete or invalid")

    # 音画同步粗检：防带病文件静默进入产线（tus 续传入口）
    sync = await _check_av_sync(result_path)
    if not sync["ok"]:
        raise HTTPException(
            status_code=400,
            detail=f"上传被拦截（音画校验未通过）：{sync['msg']}。请使用系统「多视频合并」重新合并后再上传。",
        )

    # 规格探测（tus 续传入口）：分辨率+帧率+时长落库
    res_w = res_fps = res_dur = None
    try:
        from app.utils.source_media import probe_media as _pm
        _pr = _pm(result_path)
        if _pr:
            res_w = f"{_pr['width']}x{_pr['height']}"
            res_fps = round(_pr["fps"], 2)
            res_dur = _pr.get("duration") or None
    except Exception:
        pass

    file_key = f"raw-footage/{project_id}/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(settings.MINIO_BUCKET_RAW, file_key, result_path)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to store file in object storage")

    episode = Episode(
        project_id=project_id,
        title=title or safe_name,
        episode_no=episode_no,
        source_file_key=file_key,
        file_size=file_size,
        resolution=res_w,
        fps=res_fps,
        duration=res_dur,
        status="uploaded",
    )
    db.add(episode)
    await db.flush()
    await db.refresh(episode)

    delete_upload_session(upload_id)
    return episode


@router.post("/upload/resume", response_model=UploadResumeResponse, status_code=201)
async def create_upload(data: UploadResumeRequest):
    """Create a new upload session (tus-like resume protocol)."""
    if data.file_size <= 0:
        raise HTTPException(status_code=400, detail="file_size must be positive")
    if data.file_size > settings.UPLOAD_MAX_SIZE:
        raise HTTPException(status_code=400, detail="file_size exceeds maximum allowed")

    try:
        validate_file_name(data.file_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    session = create_upload_session(
        file_name=data.file_name,
        file_size=data.file_size,
        chunk_size=data.chunk_size,
        metadata=data.metadata,
    )
    return UploadResumeResponse(
        id=session["id"],
        file_name=session["file_name"],
        file_size=session["file_size"],
        chunk_size=session["chunk_size"],
        offset=session["offset"],
        metadata=session["metadata"],
    )


@router.head("/upload/{upload_id}", response_model=None)
async def get_upload_info(
    upload_id: str,
    tus_resumable: Optional[str] = Header(None, alias="Tus-Resumable"),
):
    """Query upload progress (HEAD request, tus-compatible)."""
    progress = get_upload_progress(upload_id)
    if not progress:
        raise HTTPException(status_code=404, detail="Upload session not found")

    from fastapi.responses import Response
    response = Response()
    response.headers["Upload-Offset"] = str(progress["offset"])
    response.headers["Upload-Length"] = str(progress["file_size"])
    if tus_resumable:
        response.headers["Tus-Resumable"] = tus_resumable
    return response


@router.patch("/upload/{upload_id}", response_model=UploadProgressResponse)
async def upload_chunk(
    upload_id: str,
    request: Request,
    upload_offset: Optional[str] = Header(None, alias="Upload-Offset"),
):
    """Upload a chunk of data (PATCH request, tus-compatible)."""
    offset = 0
    if upload_offset is not None:
        try:
            offset = int(upload_offset)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Upload-Offset header")

    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty request body")

    new_offset = write_chunk(upload_id, body, offset)
    if new_offset is None:
        raise HTTPException(status_code=400, detail="Chunk upload failed (offset mismatch or invalid session)")

    progress = get_upload_progress(upload_id)
    return UploadProgressResponse(
        id=progress["id"],
        file_name=progress["file_name"],
        file_size=progress["file_size"],
        offset=progress["offset"],
        completed=progress["completed"],
        progress_pct=progress["progress_pct"],
    )


@router.post("/upload/complete")
async def complete_upload(
    data: UploadCompleteRequest,
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Finalize a tus upload session into an Episode（数据隔离）. """
    try:
        pid = uuid.UUID(data.project_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid project ID format")

    progress = get_upload_progress(data.upload_id)
    if not progress:
        raise HTTPException(status_code=404, detail="Upload session not found")
    if not progress["completed"]:
        raise HTTPException(status_code=400, detail="Upload session is not complete")

    # 数据隔离
    project = (
        await db.execute(select(Project).where(Project.id == pid))
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    await _check_project_access(project, current_user)

    episode = await _store_uploaded_file(
        data.upload_id,
        pid,
        progress["file_name"],
        progress["file_size"],
        db,
        title=data.title,
        episode_no=data.episode_no,
    )
    return _serialize_episode(episode)


@router.post("/upload", status_code=201)
async def upload_single(
    file: UploadFile = File(...),
    project_id: str = Form(...),
    title: Optional[str] = Form(None),
    episode_no: Optional[int] = Form(None),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """Simple single-request upload: stores the file and creates an Episode（数据隔离）. """
    try:
        pid = uuid.UUID(project_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid project ID format")

    # 数据隔离
    project = (
        await db.execute(select(Project).where(Project.id == pid))
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    await _check_project_access(project, current_user)

    try:
        safe_name = validate_file_name(file.filename or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    upload_id = str(uuid.uuid4())
    local_path = f"/tmp/uploads/{upload_id}.bin"
    os.makedirs("/tmp/uploads", exist_ok=True)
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
                raise HTTPException(status_code=413, detail="File exceeds maximum allowed size")
            out.write(chunk)

    # 音画同步粗检：防带病文件（外部合并导致音视频时长差）静默进入产线
    sync = await _check_av_sync(local_path)
    if not sync["ok"]:
        os.unlink(local_path)
        raise HTTPException(
            status_code=400,
            detail=f"上传被拦截（音画校验未通过）：{sync['msg']}。请使用系统「多视频合并」重新合并后再上传。",
        )

    # 规格探测（2026-11-23 用户需求）：分辨率+帧率+时长落库，剧集列表直接显示
    res_w = res_fps = res_dur = None
    try:
        from app.utils.source_media import probe_media
        _pr = probe_media(local_path)
        if _pr:
            res_w = f"{_pr['width']}x{_pr['height']}"
            res_fps = round(_pr["fps"], 2)
            res_dur = _pr.get("duration") or None
    except Exception:
        pass

    file_key = f"raw-footage/{pid}/{upload_id}_{safe_name}"
    ok = await upload_file_from_path(settings.MINIO_BUCKET_RAW, file_key, local_path)
    if not ok:
        os.unlink(local_path)
        raise HTTPException(status_code=500, detail="Failed to store file in object storage")
    os.unlink(local_path)

    episode = Episode(
        project_id=pid,
        title=title or safe_name,
        episode_no=episode_no,
        source_file_key=file_key,
        file_size=size,
        resolution=res_w,
        fps=res_fps,
        duration=res_dur,
        status="uploaded",
    )
    db.add(episode)
    await db.flush()
    await db.refresh(episode)
    return _serialize_episode(episode)


@router.post("/upload/multi", status_code=201)
async def upload_multi(
    files: List[UploadFile] = File(...),
    project_name: str = Form(""),
    project_id: Optional[str] = Form(None),
    merge: str = Form("false"),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    second_diff_detect: str = Form("false"),
    current_user: Annotated[User, Depends(get_current_user)] = None,
    db: AsyncSession = Depends(get_db),
):
    """多视频批量上传正片（数据隔离）。

    - merge=false：每个视频分别创建一条 Episode（按顺序编号）；
    - merge=true：先用 ffmpeg concat 把多个视频拼接成一个，再创建一条 Episode
      （作为「正片」整体进入 AI 选点/切片流水线）。

    归属规则（二选一）：
    - 传入 project_id：直接在当前项目下创建剧集（**不新建项目**，也不做名称查找），
      用于「项目详情页」内的多视频上传；
    - 未传 project_id（仅 project_name）：按「名称 + 当前用户」查找/新建项目，
      用于项目外批量导入；已存在则追加剧集（保留原剧集，编号顺延），
      不存在才新建，避免同名重复项目覆盖原剧集。

    秒差检测（音画同步粗检）开关：`second_diff_detect=true` 或环境变量
    `MULTI_UPLOAD_SECOND_DIFF_DETECT`（1201 起默认 **true**）。开启后对每个视频做
    音画时长差校验，命中（不同步）不拦截逐集上传，而是标注该集（av_sync_warning）
    并在响应 warnings 中提示；但**合并产物**（merge=true）校验不过会直接 400，
    因为那条口只产出一集、坏了对用户就是「传成功了却播不下去」。
    """
    if not files:
        raise HTTPException(status_code=400, detail="至少需要上传一个视频")

    # ── 归属目标：优先按 project_id 落到当前项目，其次按 project_name 查找/新建 ──
    created_new = False
    if project_id:
        try:
            pid = uuid.UUID(project_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid project ID format")
        project = (
            await db.execute(select(Project).where(Project.id == pid))
        ).scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        await _check_project_access(project, current_user)
    else:
        project_name = (project_name or "").strip()
        if not project_name:
            raise HTTPException(status_code=400, detail="项目名称不能为空")
        # 数据隔离：按项目名查找当前用户已有项目，存在则追加剧集（保留原剧集），
        # 不存在才新建，避免产生同名重复项目把原剧集「冲掉」。
        stmt = select(Project).where(Project.name == project_name)
        if current_user is not None:
            from app.services.data_scope import project_scope_filter
            scope = project_scope_filter(current_user)
            if scope is not None:
                stmt = stmt.where(scope)
        stmt = stmt.order_by(Project.created_at.asc())
        res = await db.execute(stmt)
        project = res.scalars().first()
        created_new = project is None
        if created_new:
            project = Project(
                name=project_name,
                description=description or "多视频批量上传创建",
                config={"source": "multi_upload"},
                created_by=current_user.id if current_user else None,
            )
            db.add(project)
            await db.flush()
            await db.refresh(project)

    # 已有最大剧集号：新剧集在其后连续编号，避免与原有剧集号冲突
    base_res = await db.execute(
        select(func.coalesce(func.max(Episode.episode_no), 0)).where(Episode.project_id == project.id)
    )
    base_episode_no = base_res.scalar_one()

    # 校验文件扩展名并落盘到临时目录
    tmp_dir = f"/tmp/uploads/multi_{uuid.uuid4().hex}"
    os.makedirs(tmp_dir, exist_ok=True)
    local_paths: List[str] = []
    names: List[str] = []
    # 秒差检测（音画同步）开关：请求显式 true 或 env 总闸开启时生效；1201 起 env 默认 true。
    sec_diff_on = (
        str(second_diff_detect).strip().lower() in ("1", "true", "yes")
        or settings.MULTI_UPLOAD_SECOND_DIFF_DETECT
    )
    # 检测命中警告（不拦截，仅提示+标注）
    warnings: List[str] = []
    try:
        for f in files:
            try:
                safe_name = validate_file_name(f.filename or "")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            p = os.path.join(tmp_dir, safe_name)
            size = 0
            with open(p, "wb") as out:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > settings.UPLOAD_MAX_SIZE:
                        raise HTTPException(status_code=413, detail=f"{safe_name} 超过最大上传大小")
                    out.write(chunk)
            local_paths.append(p)
            names.append(safe_name)

        # 标题规则：merge=true 时整批产出一条 Episode，直接用传入标题；
        # merge=false 时每个视频一条 Episode，标题作为前缀 + 序号（如「短剧名 第01集」），
        # 未传标题则回退为文件名。
        custom_title = (title or "").strip()

        do_merge = str(merge).strip().lower() in ("1", "true", "yes")
        if do_merge and len(local_paths) > 1:
            merged_path = os.path.join(tmp_dir, f"merged_{uuid.uuid4().hex}.mp4")
            merge_notes: List[str] = []
            merged = await _ffmpeg_concat(local_paths, merged_path, merge_notes)
            if merged:
                # 段级体检里「真缺画面」的那类**不受 sec_diff_on 开关影响**直接拦：
                # 1201 玄门奶爸那两条剧集就是被「开关关着」放行的，成品播到 7:22
                # 画面就不再动了（定格 248.7s ＋ 黑帧 372.8s ＋ 尾段 299.25s 有声无画）。
                defects = [n for n in merge_notes if "无法自动修复" in n]
                if defects:
                    raise HTTPException(
                        status_code=400,
                        detail="分段素材画面缺失，合并已拦下：" + "；".join(defects),
                    )
                # 已自动重定时的段留痕给用户看（修过什么、修到什么程度）
                warnings.extend(merge_notes)
                # 合并产物音画校验：仅在秒差检测开启时执行（与逐集检测共用开关）。
                # 阈值比逐集那条（0.5s）宽到 MERGE_AV_BLOCK_DIFF：分段自带 1~2s 的画面
                # 尾巴会累积成这个量级的差，但只是「某段末尾画面多停一下」，属可用成品；
                # 拦住它只会把能用的片子挡在门外。1201 那两条的差是 299.25s，量级差两个
                # 数量级，宽阈值照样拦得住。
                if sec_diff_on:
                    msync = await _check_av_sync(merged_path, MERGE_AV_BLOCK_DIFF)
                    if not msync["ok"]:
                        raise HTTPException(
                            status_code=400,
                            detail=f"合并产物音画校验未通过：{msync['msg']}。请检查原始分段或改用重编码合并。",
                        )
                local_paths = [merged_path]
                # 合并后的命名：优先用传入的项目名，否则用当前项目名
                names = [f"{(project_name or project.name or 'merged')}.mp4"]
            else:
                # 拼接失败时不阻断：回退为逐集上传
                do_merge = False

        episodes: List[dict] = []
        for idx, (p, name) in enumerate(zip(local_paths, names), start=1):
            file_key = f"raw-footage/{project.id}/{uuid.uuid4().hex}_{name}"
            ok = await upload_file_from_path(settings.MINIO_BUCKET_RAW, file_key, p)
            if not ok:
                raise HTTPException(status_code=500, detail=f"存储 {name} 失败")
            if custom_title:
                if do_merge:
                    episode_title = custom_title
                else:
                    episode_title = f"{custom_title} 第{idx:02d}集" if len(local_paths) > 1 else custom_title
            else:
                episode_title = name

            # 秒差检测（音画同步）：开启时逐个校验，命中则标注+警告（不拦截）
            av_sync_warning = False
            av_sync_diff = None
            if sec_diff_on:
                sync = await _check_av_sync(p)
                if not sync["ok"]:
                    diff = sync.get("diff")
                    av_sync_warning = True
                    av_sync_diff = diff
                    warnings.append(
                        f"{name} 音画不同步（视频/音频时长差 {diff}s）：{sync['msg']}"
                    )

            episode = Episode(
                project_id=project.id,
                title=episode_title,
                episode_no=base_episode_no + idx,
                source_file_key=file_key,
                file_size=os.path.getsize(p),
                status="uploaded",
                av_sync_warning=av_sync_warning,
                av_sync_diff=av_sync_diff,
            )
            # 源分辨率探测（用于 720p 自动压缩判断 + 前端展示）
            dims = await _probe_dimensions(p)
            if dims:
                episode.resolution = f"{dims[0]}x{dims[1]}"
            try:
                from app.utils.source_media import probe_media as _pm2
                _pr2 = _pm2(p)
                if _pr2:
                    episode.fps = round(_pr2["fps"], 2)
                    episode.duration = _pr2.get("duration") or None
            except Exception:
                pass
            db.add(episode)
            await db.flush()
            await db.refresh(episode)
            episodes.append(_serialize_episode(episode))
            # 上传后自动压缩 720p：源超 720p 且开关开启时投递转码任务（video_processing 队列），
            # 转码完成自动替换源视频；失败不影响上传结果（原源保留）。
            if settings.UPLOAD_COMPRESS_720P and dims and max(dims) > 1280:
                from app.celery.tasks import compress_episode_720p_task

                compress_episode_720p_task.apply_async(
                    args=[str(episode.id)], queue="video_processing"
                )
                warnings.append(
                    f"{name} 分辨率 {dims[0]}x{dims[1]} 超过 720p，已排队自动压缩（完成后自动替换源视频）"
                )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    await db.flush()
    return MultiUploadResponse(
        project_id=str(project.id),
        project_name=project.name,
        episodes=episodes,
        message=(
            f"{'已追加到' if not created_new else '已创建'}项目「{project.name}」并上传 {len(episodes)} 个正片"
            + ("（已合并为一个）" if do_merge else "")
        ),
        warnings=warnings,
    )


async def _probe_dimensions(file_path: str) -> Optional[tuple[int, int]]:
    """ffprobe 探测视频宽高（失败返回 None）。用于上传后 720p 自动压缩判断。"""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0",
        file_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
        dims = out_b.decode(errors="replace").strip().split(",")
        if len(dims) >= 2 and dims[0].isdigit() and dims[1].isdigit():
            return int(dims[0]), int(dims[1])
    except Exception:
        pass
    return None


async def _check_av_sync(file_path: str, threshold: float = 0.5) -> dict:
    """音画同步粗检：对比视频流与音频流时长，防带病文件（如外部合并导致
    音视频时长差）静默进入产线。返回 {"ok": bool, "diff": float|None, "msg": str}。

    - 无音频流（无声视频）视为通过；无视频流视为无效文件；
    - 视频/音频时长差绝对值 > threshold（默认 0.5s）判定为音画不同步。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,duration",
            "-of", "json", file_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            return {"ok": False, "diff": None,
                    "msg": f"无法解析视频文件: {err.decode(errors='replace')[-200:]}"}
        data = json.loads(out.decode(errors="replace"))
        v_dur = a_dur = None
        for s in data.get("streams", []):
            if s.get("codec_type") == "video" and s.get("duration"):
                v_dur = float(s["duration"])
            elif s.get("codec_type") == "audio" and s.get("duration"):
                a_dur = float(s["duration"])
        if v_dur is None:
            return {"ok": False, "diff": None, "msg": "文件中未找到视频流，不是有效视频"}
        if a_dur is None:
            return {"ok": True, "diff": None, "msg": "无音频流（无声视频），跳过音画校验"}
        import math
        if not math.isfinite(v_dur) or not math.isfinite(a_dur):
            return {"ok": True, "diff": None, "msg": "时长信息不完整，跳过音画校验"}
        diff = round(v_dur - a_dur, 3)
        if abs(diff) > threshold:
            return {"ok": False, "diff": diff,
                    "msg": f"音画时长不一致：视频 {v_dur:.2f}s / 音频 {a_dur:.2f}s（差 {diff:.2f}s）"}
        return {"ok": True, "diff": diff, "msg": ""}
    except Exception as e:
        logger.error("音画校验异常: %s", e)
        return {"ok": False, "diff": None, "msg": f"音画校验异常: {e}"}


async def _run_ffmpeg(cmd: List[str]) -> bool:
    """运行一条 ffmpeg 命令，返回是否成功（失败记录 stderr 尾部日志）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            logger.error("ffmpeg 失败(%s): %s", " ".join(cmd[:6]), stderr.decode(errors="replace")[-1500:])
            return False
        return True
    except Exception as e:
        logger.error(f"ffmpeg 执行异常: {e}")
        return False


# ── 分段视频轨体检（1201「合并剧集播到 8 分钟就停」复盘后新增）────────────────
# 那两条剧集的根因不在合并，而在分段素材：**帧声明时长（stts）合计 ≈ 音频总长，
# PTS 却按 ~1/15000s 步进**——画面一帧没丢，只是被压进极短的时间区间。`-c copy`
# 拼接不改段内间隔、只按各段声明时长推进偏移，于是把压缩搬成「定格 248.7s ＋
# 黑帧 372.8s ＋ 尾段 299.25s 有声无画」。`_check_av_sync` 只看音视频**总时长**，
# 对成品能报 diff=-299.249，但拦不住也说不清是哪一段、更修不了。
MERGE_PTS_HOLE_WARN = 3.0       # 段内视频 PTS 空洞 ≥3s 且非压缩所致 → 真缺画面
MERGE_STTS_RATIO_RETIME = 1.2   # Σ帧声明时长 / PTS 跨度 ≥1.2 → 时间戳被压缩，可重定时
MERGE_RETIME_SPEED_TOL = 0.11   # 重定时后画面速度偏差超过 ±11% 就在提示里写明
MERGE_AV_BLOCK_DIFF = 3.0       # 合并产物音视频总时长差 ≥3s 才拦（逐集标注仍用 0.5s）
# 压缩的第二判据：帧数 / PTS 跨度。真机短剧素材最高也就 60fps，超出一个量级只能是
# 时间戳被压过（1201 那条实测 ~15000fps）。**必须有这条**：ffmpeg 重定时出来的坏片，
# packet 的 duration_time 常常是 N/A（合成用例实测），只靠 Σstts 会整段失明——
# 失明后还会被「视频轨短于音频」那格误判成不可修复，把本能救的素材挡在门外。
MERGE_COMPRESS_FPS = 100.0


async def _probe_video_track(file_path: str) -> dict:
    """逐包体检一段视频的**时间戳结构**，返回 frames/pts_span/stts_sum/max_gap/audio_dur。

    为什么不能只看 `stream=duration`：那种口径下「画面被压成 1/6 时长」和「画面真的丢了
    5/6」长得一模一样（都是视频总时长 ≪ 音频总时长），但只有前者能自动修。要分开就必须
    把每帧的声明时长加起来跟 PTS 跨度对比。

    ⚠️ packet 是**解码序**，B 帧会让相邻 PTS 差出现负值（实测一段里 -0.033/-0.067s 各
    3000+ 次）。所以空洞一律先排序再算相邻差——直接按解码序相邻差会把 B 帧重排误判成断流。
    """
    empty = {"ok": False, "frames": 0, "pts_span": 0.0, "stts_sum": 0.0,
             "max_gap": 0.0, "audio_dur": None}
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", file_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return empty
        pts: List[float] = []
        stts_sum = 0.0
        for line in out.decode(errors="replace").splitlines():
            cols = line.split(",")
            try:
                p = float(cols[0])
            except (ValueError, IndexError):
                continue
            pts.append(p)
            try:
                stts_sum += float(cols[1])
            except (ValueError, IndexError):
                pass
        if not pts:
            return empty
        pts.sort()
        max_gap = max((b - a for a, b in zip(pts, pts[1:])), default=0.0)

        proc2 = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=duration", "-of", "csv=p=0", file_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out2, _ = await proc2.communicate()
        audio_dur = None
        for tok in out2.decode(errors="replace").replace(",", "\n").splitlines():
            try:
                audio_dur = float(tok)
                break
            except ValueError:
                continue
        return {"ok": True, "frames": len(pts),
                "pts_span": round(pts[-1] - pts[0], 3),
                "stts_sum": round(stts_sum, 3),
                "max_gap": round(max_gap, 3),
                "audio_dur": audio_dur}
    except Exception as e:
        logger.error("分段时间戳体检异常(%s): %s", file_path, e)
        return empty


def _merge_part_verdict(idx: int, prof: dict) -> tuple:
    """判一段该怎么处理 → (状态, 给人看的说明, 重定时帧率)。

    - `ok`     时间戳结构正常，或探不出可信依据（**探不出就别乱动**，交给总时长校验）；
    - `retime` 画面被压进极短区间（Σ帧声明时长 ≫ PTS 跨度，或帧数/跨度远超真实帧率）
               → 按音频时长均匀铺回；
    - `broken` 画面真的少了（段内 ≥3s 空洞，或视频轨覆盖长度短于音频 ≥3s）→ 不可自动修复。

    两类 `broken` 分开说，因为给用户的处置话术不同：空洞是「中间缺一段」，
    短于音频是「尾段播完画面就没了、只剩声音」——1201 那条剧集两个毛病都有
    （中间定格 ＋ 尾段有声无画 299.25s），只查 `max_gap` 会漏掉后者，因为
    「视频轨提前结束」在排序后的 PTS 序列里**不构成空洞**。

    压缩判据走 `or` 而非只有 Σstts：坏素材的 packet `duration_time` 常常是 N/A
    （合成用例实测），那种情况下 stts 合计为 0，只有「帧数 ÷ PTS 跨度」能看出问题。
    覆盖长度取 `max(stts, span)` 也是同一个原因——探不到 stts 时得用跨度兜底。
    """
    if not prof.get("ok") or prof.get("frames", 0) < 2:
        return "ok", "", 0.0
    audio_dur = prof.get("audio_dur")
    if not audio_dur or audio_dur <= 0:
        return "ok", "", 0.0   # 无声段没有对齐基准，不擅自改时间轴
    frames = prof["frames"]
    span = prof["pts_span"] or 0.0
    stts = prof["stts_sum"] or 0.0
    if span > 0:
        stts_ratio = (stts / span) if stts > 0 else 0.0
        fps_implied = frames / span
    else:
        stts_ratio = fps_implied = float("inf")
    if stts_ratio >= MERGE_STTS_RATIO_RETIME or fps_implied >= MERGE_COMPRESS_FPS:
        rate = frames / audio_dur
        caveat = ""
        if stts > 0:
            factor = stts / audio_dur
            if not (1 - MERGE_RETIME_SPEED_TOL <= factor <= 1 + MERGE_RETIME_SPEED_TOL):
                caveat = (f"；帧声明时长合计 {stts:.1f}s 与音频差 {round((factor - 1) * 100)}%，"
                          "重定时后画面速度可能仍有偏差")
        else:
            # 帧声明时长整段是 N/A（ffmpeg 重定时出来的坏片就是这样）→ 没有独立口径
            # 核验铺回去的快慢，只能提示人工看一眼，别硬编一个 -100% 吓人。
            caveat = "；该段帧声明时长缺失，重定时后建议目检画面快慢"
        return "retime", (
            f"第{idx + 1}段视频时间戳被压缩（{frames} 帧只铺了 {span:.3f}s ≈ "
            f"{fps_implied:.0f}fps，音频 {audio_dur:.1f}s）→ 已按 {rate:.2f}fps 重定时对齐{caveat}"
        ), rate
    if prof["max_gap"] >= MERGE_PTS_HOLE_WARN:
        return "broken", (
            f"第{idx + 1}段画面中间缺 {prof['max_gap']:.1f}s"
            f"（帧声明时长合计 {stts:.1f}s ≈ PTS 跨度 {span:.1f}s，不是时间戳压缩）"
            "→ 无法自动修复，需重新导出该段"
        ), 0.0
    short = audio_dur - max(stts, span)
    if short >= MERGE_PTS_HOLE_WARN:
        return "broken", (
            f"第{idx + 1}段视频轨比自己的音频短 {short:.1f}s"
            f"（画面覆盖 {max(stts, span):.1f}s / 音频 {audio_dur:.1f}s，帧率 {frames / span if span else 0:.1f}fps 正常）"
            "→ 播到这段末尾画面会停住只剩声音，无法自动修复，需重新导出该段"
        ), 0.0
    return "ok", "", 0.0


async def _retime_video(src: str, dst: str, rate: float) -> bool:
    """把视频轨按帧序号均匀铺满 src 自己的音频时长（重编码视频，音轨无损拷贝）。

    这是唯一能救「画面被压成 1/6 时长」的做法：帧本身没坏，只是被塞进了错误的区间。
    代价是这一段必须重编码。容器实测（clip-backend 镜像，1080×1918 / veryfast / crf 20）
    **7.7× 实时**：60s 段花 7.8 秒、帧数 1500 → 1500 一帧不丢；换算到 1201 那种
    560s 的分段 ≈ **72 秒**。所以只在体检判成 `retime` 时才走，正常分段仍旧走秒级
    `-c copy`（同批健康段实测 0.5s）。
    """
    return await _run_ffmpeg([
        "ffmpeg", "-y", "-i", src,
        "-filter_complex", f"[0:v]setpts=N/{rate:.6f}/TB[v]",
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-r", f"{rate:.6f}", "-fps_mode", "cfr",
        "-avoid_negative_ts", "make_zero",
        "-c:a", "copy", "-movflags", "+faststart", dst,
    ])


async def _ffmpeg_concat(paths: List[str], out_path: str, notes: List[str] = None) -> bool:
    """用 ffmpeg 把多个视频顺序拼接为一个（优先不转码，参数不一致时回退重编码）。

    ⛔ **仅限「多文件合并上传」这一条口（upload.py:498），禁止新增调用方。**
    第 3 步回退档硬编码 `scale=1920:1080`（下面 :712）：那是给手机横拍合并用的，
    我们素材库全线是 9:16 竖屏（豆包成片恒 720×1280），走这里会被加左右黑边塞进横框
    ——「合并成功但构图坏」。拼接的唯一实现是
    `services/asset_compose_service.py`（目标规格＝最前段、混规格绝不流拷贝、
    缺音轨补 anullsrc 三条结论都在那儿），守卫用例见
    `tests/unit/test_asset_concat_single_impl.py`。
    （1123 §9.3 concat 收口：要么改这边要么改那边，选定「标死这边」——
    改上传合并线要回归真机录屏那批用例，收益 0、风险有。）

    关键修复：手机录制的 MP4 常带 edit list / 非零起始时间戳，各段 DTS 不连续，
    直接 `concat -c copy` 会在接缝处产生 Non-monotonic DTS、时长被严重撑高、
    AAC 音频解码损坏。因此先对每个输入做**无损**时间戳归一化重封装
    （-avoid_negative_ts make_zero -fflags +genpts，不改编码只重打包），消除
    DTS 不连续后再 concat copy；仍失败（编码/分辨率/帧率不一致）再回退重编码拼接。

    1201 追加：归一化之前先给每段做时间戳结构体检（`_probe_video_track`）。
    帧声明时长合计 ≫ PTS 跨度的段＝画面被压缩，走 `_retime_video` 按音频时长铺回；
    真缺画面的段（`broken`）不改、只把说明塞进 `notes` 交调用方拦下——
    静默拼出一部「8 分钟后不动」的剧集比报个错糟得多。守卫用例见
    `tests/unit/test_merge_segment_timeline_repair.py`。
    """
    work_dir = None
    try:
        work_dir = tempfile.mkdtemp(prefix="concat_")
        # 1) 逐段体检 + 归一化：正常段仅重封装（-c copy，秒级）；时间戳被压缩的段
        #    先按自己的音频时长重定时（必须重编码），否则 -c copy 会把压缩原样搬成
        #    成品里的定格/黑屏/尾段有声无画（1201 玄门奶爸那两条就是这么坏的）。
        norm_paths: List[str] = []
        for i, p in enumerate(paths):
            np = os.path.join(work_dir, f"norm_{i}.mp4")
            state, note, rate = _merge_part_verdict(i, await _probe_video_track(p))
            if notes is not None and note:
                notes.append(note)
            if state == "retime":
                ok = await _retime_video(p, np, rate)
            else:
                ok = await _run_ffmpeg([
                    "ffmpeg", "-y", "-i", p, "-c", "copy",
                    "-avoid_negative_ts", "make_zero", "-fflags", "+genpts", np,
                ])
            if not ok or not os.path.isfile(np) or os.path.getsize(np) == 0:
                return False
            norm_paths.append(np)

        # 2) 优先直接流拷贝拼接（无损、最快）
        list_path = os.path.join(work_dir, "list.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for p in norm_paths:
                f.write(f"file '{p}'\n")
        ok = await _run_ffmpeg([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
            "-c", "copy", out_path,
        ])
        if ok and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return True

        # 3) 回退：重编码拼接（编码/分辨率/帧率不一致时，保证合并成功）
        ok2 = await _run_ffmpeg([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2",
            "-r", "25", "-c:a", "aac", "-b:a", "128k", out_path,
        ])
        return bool(ok2 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0)
    except Exception as e:
        logger.error(f"ffmpeg concat 异常: {e}")
        return False
    finally:
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


@router.delete("/upload/{upload_id}", status_code=204)
async def cancel_upload(upload_id: str):
    """Cancel and delete an upload session."""
    if not delete_upload_session(upload_id):
        raise HTTPException(status_code=404, detail="Upload session not found")
