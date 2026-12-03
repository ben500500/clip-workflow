"""切片共享辅助模块（Phase 1 上帝类拆分）。

从原「上帝类」api/slice.py 拆出的「Pydantic 模型 + 引擎封装 + 序列化 + Worker/Celery 分发」
辅助层，供业务路由（slice.py 的 router）与 Worker 回调路由（worker_router）复用，
把「业务路由 / Worker 回调 / Pydantic 模型 / 引擎封装」四类关注点分离。

本模块不定义任何路由，仅提供纯函数与数据模型。
"""
import asyncio
import json
import logging
import os
import secrets
import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.models import (
    Episode,
    SliceTask,
    SliceOutput,
    ClipCandidate,
    DetectedInterval,
    SystemConfig,
    AutoClipProject,
)
from app.services.autoclip_service import generate_subtitle
from app.utils.helpers import utc_iso, generate_cutlist, generate_intervals_file, format_time, parse_time, strip_output_extension
from app.services.minio_service import (
    get_presigned_url,
    get_presigned_upload_url,
    ensure_bucket,
    list_files,
    delete_file,
    download_file,
    upload_file_from_path,
)
from app.services.redis_stream import (
    publish_slice_task,
    get_task_redis_status,
    store_task_callback_token,
    get_task_callback_token,
    mark_task_cancelled,
    get_redis,
)

logger = logging.getLogger(__name__)

# 允许的引擎类型
ALLOWED_ENGINES = ("worker", "local", "celery")


# ──────────────────────────────────────────────
# Pydantic 模型
# ──────────────────────────────────────────────


class BadgeItem(BaseModel):
    """图片角标项：在切片成品上叠加一个角标。

    - file_key：上传到 MinIO 的角标图片 key
    - position：七位位置（top-left/top-center/top-right/left/bottom-left/bottom-center/bottom-right）
    - width：角标宽度（px，可选；0/空=用默认尺寸或保持原图）
    - offset：到视频边缘的偏移量（px，可选，默认 10）
    - opacity：角标透明度（0~1，可选，默认 1 不透明）
    """
    file_key: str = ""
    position: str = "top-left"
    width: Optional[int] = None
    offset: Optional[int] = None
    opacity: Optional[float] = None


class TextOverlayItem(BaseModel):
    """固定文字角标项：在成品视频指定位置叠加一段固定文字。

    - text：文字内容（必填）
    - position：七位位置（top-left/top-center/top-right/left/bottom-left/bottom-center/bottom-right）
    - font_size：字号（px，可选，默认 36）
    - color：字体颜色（CSS #RRGGBB，可选，默认白）
    - border_color：描边颜色（CSS #RRGGBB，可选，默认黑）
    - vertical：是否竖排（最左侧常用，可选，默认 False）
    - offset：到视频边缘的偏移量（px，可选，默认 10）
    """
    text: str = ""
    position: str = "bottom-left"
    font_size: Optional[int] = None
    color: Optional[str] = None
    border_color: Optional[str] = None
    vertical: Optional[bool] = None
    offset: Optional[int] = None


class SliceRunRequest(BaseModel):
    mode: str = "fast"
    dedupe_config: Optional[dict] = None
    # 多视频号素材去重：需要生成的素材变体数（null/1=不生成，零侵入；>1=切片后自动派生 N 个去重版本）
    variant_count: Optional[int] = None
    video_path: Optional[str] = None
    engine: Optional[str] = None  # "worker" | "local" | "celery"，默认取配置 SLICE_ENGINE
    # 指定目标 Worker 节点（服务器指定派发）：非空时任务直投该节点专属队列，
    # 否则走公共 Stream（由任意匹配标签的节点消费，与旧行为一致）
    target_node_id: Optional[str] = None
    # 免审核一键切片：为 True 时自动把所有候选片段（含 pending）纳入切片，
    # 不再要求存在 status=accepted 的片段
    auto_accept_all: bool = False
    # auto_accept_all 的分数门控（可选）：仅自动通过 score ≥ 该值的候选，
    # 低分候选保持原状态（pending）供审核页按分数筛选。
    # 场景：选点全量入库后（min_score=0），自动切片仍只应切达标片段。
    # None = 不设门槛（保持旧行为：全部通过），供前端手动一键切片使用。
    auto_accept_min_score: Optional[float] = None
    # 免审核一键切片时选点未产出候选片段的回退策略：
    # - True（默认）：静默回退为「整片切片」，保证自动化流程一定出片（响应会带 fallback_whole_video=true 提示）；
    # - False：不回退，直接返回 400 明确报错，供自动化脚本识别并单独处理。
    allow_fallback_whole_video: bool = True
    # 后端兜底：免审核一键切片时选点未产出候选片段，是否由后端自动补一轮 AI 选点。
    # True 时后端先触发 AI 选点并等待完成，重新取候选后再切片（前端提交即走、关窗口安全）。
    auto_autoclip_if_empty: bool = False
    # 补选点时的 AI 选点配置（max_clips / min_score_threshold / min_duration / max_duration / frame_analysis），
    # 留空则用系统默认选点配置
    autoclip_config: Optional[dict] = None
    # 指定某一次「AI 选点历史」run（autoclip_runs.id）：切片时若当前候选为空
    # （如最近一次选点失败导致候选被清空），用该 run 的选点结果恢复候选后再切片。
    slice_autoclip_run_id: Optional[str] = None
    # 快速转换：为 True 时跳过 AI 选点与区间检测，直接把整段源视频作为单个
    # 片段（0 ~ 源时长），应用下方切片配置（竖屏转横屏/水印/角标/字幕/固定文字等）
    # 做一次整片转换输出，无需候选片段
    no_cut: bool = False
    # ── 选点结尾优化：边界精修 ──
    # 选点（LLM step2）产出的 start/end 是裸时间戳，可能落在句子中间或把高光后的
    # 反应/过渡/废话硬收进结尾，导致切片“突然中断”或“高光之后拖尾几秒”。
    # boundary_refine 开启后，生成 cutlist 前把每个片段的 start/end 吸附到最近的自然
    # 停顿（静音）处，提升切片结尾质感。
    #   "off"（默认）：完全走老逻辑，零影响
    #   "silence"：用 ffmpeg silencedetect 检测静音，把 end 吸附到窗口内最近静音起点、
    #               start 吸附到最近静音终点（话语开始处）
    boundary_refine: Optional[str] = None
    # ── 自定义文字水印 ──
    # 水印开关：开启后会在切片成品视频上叠加动态文字水印
    watermark_enabled: bool = False
    # 水印文字内容（可自定义，默认使用剧集标题 + 日期）
    watermark_text: Optional[str] = None
    # 水印字号（px，默认 28）
    watermark_font_size: int = 28
    # 水印透明度（0~1，默认 0.5）
    watermark_opacity: float = 0.5
    # 水印位置（bottom 底部 / top 顶部，默认 bottom）
    watermark_position: str = "bottom"
    # 水印形态/运动样式（scroll 横滚 / float 斜漂 / wave 波浪 / bounce 折返 /
    # breath 呼吸 / blink 闪现，默认 scroll）。决定水印位置+运动轨迹+特效。
    watermark_style: str = "scroll"
    # ── 三期 GPU 加速编码 ──
    # 视频编码器：h264_nvenc / hevc_nvenc / h264_videotoolbox / hevc_videotoolbox / libx264
    # 不传时引擎自动探测（有 GPU 硬件编码器则优先使用，否则回退 libx264）
    encoder: Optional[str] = None
    # ── 输出档位（高分辨率/高 fps 素材降档提速）──
    # 取值 original（默认，不处理）/ auto（源宽>720 或 fps>30 时自动降 720P@30）/ 1080p / 720p / 480p。
    # 引擎在滤镜链末尾追加 scale+fps，cover concat 同步同档位。
    output_tier: Optional[str] = None
    # ── 成品重新剪辑 ──
    # 指定某个切片输出（成品视频）作为源，重新裁剪出一个新片段。
    # 提供 output_id 时，源视频为该成品的 file_key（sliced 桶），而非剧集原始素材。
    output_id: Optional[str] = None
    # 剪辑区间（相对成品起点，秒）。默认整段（0 ~ 成品时长）
    cut_start: Optional[float] = None
    cut_end: Optional[float] = None
    # ── 图片角标（切片后在成品上叠加角标，全程覆盖指定位置）──
    # 角标列表：每个元素含 file_key（上传的角标图片 MinIO key）、position（位置）、
    # width（可选宽度）、offset（可选边缘偏移）、opacity（可选透明度）。支持同时添加多个角标。
    badges: Optional[List[BadgeItem]] = None
    # 角标默认尺寸（px）：角标未单独设置 width 时的统一宽度；0=保持原图尺寸。可选。
    badge_default_width: int = 0
    # ── 视频封面（选择图片作为视频首帧）──
    # 提供封面图片 MinIO key（通过 /slice/badge-upload 上传）后，切片引擎会在每个
    # 成品开头叠加一张静止封面画面作为视频首帧。可选，不提供则直接按源视频首帧出片。
    cover_image_key: Optional[str] = None
    # ── 钩子视频（片头拼接）──
    # 提供钩子视频 MinIO key（通过 /slice/hook-upload 上传）后，切片引擎会把钩子
    # 视频作为片头拼接在封面首帧与本体视频之间（[封面][钩子][本体]）；无封面则
    # 顺序为 [钩子][本体]。可选。与封面同一次 concat 归一化，只重编码一次。
    hook_video_key: Optional[str] = None
    # 钩子视频文件夹（可选）：选择整个文件夹，含多个钩子视频。值为 MinIO file_key
    # 列表（通过 /slice/hook-folder-upload 上传）。切片时每个成品随机从文件夹中
    # 取一个钩子作为片头。优先于 hook_video_key。
    hook_video_keys: Optional[List[str]] = None
    outro_video_key: Optional[str] = None
    # 钩子视频混搭模式：sequential（默认，顺序循环）/ random（随机混搭）/ combine（拼接所有钩子）
    hook_mix_mode: Optional[str] = None
    # 钩子混搭输出数量：当 hook_mix_mode 为 random/combine 且值 > 1 时，生成多个不同钩子组合的成品（-v1, -v2 后缀）
    hook_mix_output_count: Optional[int] = None
    # 钩子拼接位置：head（默认，片头）/ tail（片尾）
    hook_position: Optional[str] = None
    # 外部素材接缝转场开关（2026-11-28 用户需求，默认关）：关=硬切+copy-concat
    # 流拷贝快路径（56.2× 拼接差实测）；开=接缝 xfade 叠化、全片重编码
    hook_transition_enabled: bool = False
    # ── 优先级流映射（方案A：档位→优先级流）──
    # 取值 high / normal / low（缺省 normal，向后兼容）。路由规则：
    #   标准生产 → normal 流；高清首发 → high 流（优先消费）；实验测试 → low 流。
    # 字幕任务始终走独立 subtitle 流（不受此字段影响）。
    priority: Optional[str] = None
    # ── 高光混剪（AI 高光片段按源时间顺序混剪拼接为一个成品）──
    # 开启后，不再把每个 accepted 高光片段切成独立文件，而是把所有入选高光段按
    # 源视频内 start_time 升序、共用同一输出文件名生成 cutlist，引擎 groups 按
    # name 分组后天然顺序 concat 成单个混剪视频，输出指定时间范围的切片。
    highlight_mix_enabled: bool = False
    # ── 双批混拼（2026-11-23 用户需求）：高光批×N + 正片批×M 组成每条成品 ──
    # 与高光混剪互斥（同开时双批优先）；候选按 clip_type 分批
    dual_mix_enabled: bool = False
    dual_mix_highlight_count: int = 2
    dual_mix_main_count: int = 1
    dual_mix_highlight_position: str = "head"
    dual_mix_output_count: Optional[int] = None
    # 双配一键切片：强制重跑一轮双配选点（有旧候选也重选，双批整体替换），
    # 仅 auto_autoclip_if_empty=true 时生效
    autoclip_force: bool = False
    # 输出总时长上限（秒，可选）。开启混剪时，累计各高光段时长不超过该上限；
    # 最后一段塞入会超额时丢弃该段（不裁剪首尾）。默认 None = 由入选片段自然决定。
    highlight_mix_max_duration: Optional[float] = None
    # 单段最大时长（秒，可选）。开启混剪时仅纳入时长不超过该值的片段（短高光）。
    highlight_mix_max_clip_duration: Optional[float] = None
    # 拼接顺序：time（按源时间顺序，默认）/ score（按评分从高到低）。
    highlight_mix_order: str = "time"
    # 高光混剪输出文件个数（默认 1=单成品）：>1 时把入选段分组填充，
    # 产出 N 个混剪文件（剧名_MMDD_001..N）；highlight_mix_max_duration 语义
    # 变为「每个文件」的时长上限；未设上限时按段数均分到 N 个文件。
    highlight_mix_output_count: Optional[int] = None
    # ── Remotion 混剪增强（模板化编排，替代/增强基础 concat 混剪）──
    # 全部可选、默认关闭，零侵入基础高光混剪。开启后走 Remotion 后处理增强层
    # （独立容器渲染），用片头/片尾/段间转场/动态字幕替代裸 concat 拼贴。
    remotion_mix_enabled: bool = False
    # 模板名：MVP 仅 highlight（高光混剪增强模板）
    remotion_template: str = "highlight"
    # 段间转场帧数（可选，默认 12）
    remotion_transition_frames: Optional[int] = None
    # 片头配置：{title, episode, cover_file_key}
    remotion_intro: Optional[dict] = None
    # 片尾配置：{text}
    remotion_outro: Optional[dict] = None
    # 字幕样式：{fontRatio, color, borderColor}
    remotion_subtitle_style: Optional[dict] = None
    # 输出档位（复用 output_tier 语义：720p/1080p）
    remotion_output_tier: Optional[str] = None
    # ── 竖屏转横屏智能裁切（切片前预处理）──
    # 开启后切片前自动检测素材方向，竖屏素材先转成横屏再切片
    vert2horiz_enabled: bool = False
    # 裁切模式：fixed 固定裁切（快速）/ dynamic 动态人脸跟踪（精准）
    vert2horiz_mode: Optional[str] = None
    # 裁切比例（宽/高，默认 9/16 = 0.5625）
    vert2horiz_ratio: Optional[float] = None
    # 输出分辨率（默认 1280x720）
    vert2horiz_output_size: Optional[str] = None
    # 动态模式：人脸检测间隔（帧，默认 2）
    vert2horiz_detect_interval: Optional[int] = None
    # 动态模式：平滑窗口（帧，默认 15）
    vert2horiz_smooth_window: Optional[int] = None
    # 动态模式：最小移动阈值（源画面像素，默认 5）。值越大画面越平稳、
    # 越小越跟手；画面抖动明显时可调大，人物走动跟不丢时可调小。
    vert2horiz_min_step: Optional[int] = None
    # 动态模式：人脸舒适区边距比例（占人脸高度，默认 0.30）。人脸头像大部分
    # 仍在画面内时保持窗口不动，抑制频繁移动造成的抖动；越大越稳、越小越跟手。
    vert2horiz_face_margin: Optional[float] = None
    # ── ASR 字幕烧录 ──
    # 开启后对源视频做 ASR 语音识别生成字幕，并烧录到每个切片成品上
    subtitle_enabled: bool = False
    # 字幕字号（ASS FontSize 像素值 = ratio*100，前端「字体大小」10~60 即 0.10~0.60；
    # 不传时引擎按画面高度自适应：横屏 7%/竖屏 5.5%）。
    subtitle_font_ratio: Optional[float] = None
    # 字幕字间距（ASS Spacing 像素，默认 0 更紧凑；负值/调小让字幕文字更紧凑，调大则字距变宽）。
    # 不传用引擎默认值 SUBTITLE_SPACING。
    subtitle_spacing: Optional[int] = None
    # 字幕高度（距画面底边的比例，可选；默认 1/4 即字幕块中心约在 3/4 屏高处）。
    # 越大字幕越靠上、越小越贴底；0.05≈贴底，0.5≈居中。
    subtitle_margin_ratio: Optional[float] = None
    # 字幕字体粗细（ASS Bold：0=不加粗，-1 或 1=加粗，默认 0 不加粗）。加粗让字幕文字更醒目。
    subtitle_bold: Optional[int] = None
    # 字幕对齐源字幕打码区域开关（默认 True 开启）：开启源字幕打码并检测到字幕区域时，
    # 把 ASR 字幕默认位置对齐到打码区域（与被打掉的源字幕位置重合）；关闭则用默认底边距。
    subtitle_align_mask: bool = True
    # 字幕样式（default=白字黑边+半透明黑底；custom=自定义字体色/边框色且无底色）。
    # 仅在 subtitle_enabled 开启且为 custom 时生效。
    subtitle_style: Optional[str] = None
    # 上传的字幕文件（MinIO key，通过 /slice/subtitle-upload 上传）。
    # 提供后优先直接使用该字幕文件（跳过 ASR 识别 / 选点字幕复用），烧录到成品。
    subtitle_file_key: Optional[str] = None
    # 自定义字幕样式的字体颜色（CSS 十六进制 #RRGGBB）
    subtitle_color: Optional[str] = None
    # 自定义字幕样式的边框颜色（CSS 十六进制 #RRGGBB）
    subtitle_border_color: Optional[str] = None
    # ── 源视频字幕打码（去片源自带字幕，独立开关）──
    # 开启后把片源自带字幕打码（固定底部横带 + SRT 时间轴驱动）。
    # 与 ASR 字幕烧录相互独立，可单独开启。
    subtitle_mask_enabled: bool = False
    # 打码样式：delogo（去水印，推荐，默认）/ mosaic（马赛克）/ blur（模糊）/ gblur（高斯模糊）/ fill（纯色块）
    subtitle_mask_style: Optional[str] = None
    # 打码预设（三档，推荐用预设替代 temporal/spatial 两个独立开关，降低配置出错率）：
    #   auto=自动（SRT 动态窗口优先，兼顾效果与速度，推荐默认）
    #   fine=精细（帧级 + 空间子区域，最精确、更慢）
    #   quick=快速（固定区域全程打码，最快）
    # 传了 preset 时忽略下方 temporal/spatial 字段；未传则回退到显式 temporal/spatial（向后兼容）。
    subtitle_mask_preset: Optional[str] = None
    # 精细化（帧级检测）开关：开启后只在字幕/水印实际出现的时段打码，
    # 画面其余时间零改动（处理较慢，但更精细）；关闭则用 SRT 时间轴或全程打码（快）。
    subtitle_mask_temporal: bool = False
    # 仅字幕显示区域打码（空间精细化）开关：需在 subtitle_mask_temporal 开启后才能开启。
    # 开启后，在每个字幕出现时段内只对字幕文字实际占用的那部分横向区域打码，
    # 而不是把整条横带都盖住（更精细，处理更慢）。
    subtitle_mask_spatial: bool = False
    # 打码区域（相对输出视频宽高比例，可选，默认宽度 0.9 / 高度 0.12）
    subtitle_mask_width_ratio: Optional[float] = None
    subtitle_mask_height_ratio: Optional[float] = None
    # 打码区域距底边比例（可选，默认 0.02）
    subtitle_mask_bottom_ratio: Optional[float] = None
    # 打码时间轴整体偏移（秒，可选，默认 0）。用于校正 ASR 字幕时间与画面实际字幕的偏差：
    # 画面字幕比 SRT 晚出现（字幕滞后）时传正值延后打码；早出现时传负值提前打码。
    subtitle_mask_srt_offset: Optional[float] = None
    # ── 恒定水印/角标打码（打掉片源固定水印，独立开关，与字幕打码互不干扰）──
    watermark_mask_enabled: bool = False
    # 水印打码样式：delogo（去水印，推荐，默认）/ mosaic（马赛克）/ blur（模糊）/ gblur（高斯模糊）/ fill（纯色块）
    watermark_mask_style: Optional[str] = None
    # 水印打码区域（相对输出视频宽高比例，可选；自动检测失败时回退用）
    watermark_mask_width_ratio: Optional[float] = None
    watermark_mask_height_ratio: Optional[float] = None
    # 水印区域距底边比例（默认 0.02）或距顶边比例（bottom_ratio 与 top_ratio 二选一，
    # 传 top_ratio 则区域按顶部对齐，用于顶部角标/台标）
    watermark_mask_bottom_ratio: Optional[float] = None
    watermark_mask_top_ratio: Optional[float] = None
    # 手动指定水印区域绝对坐标（可选，x/y/width/height 全填时跳过自动检测，直接使用）
    watermark_mask_x: Optional[int] = None
    watermark_mask_y: Optional[int] = None
    watermark_mask_width: Optional[int] = None
    watermark_mask_height: Optional[int] = None
    # ── 固定文字角标（文字版角标，无需上传图片）──
    # 在成品视频指定位置叠加固定文字（最左侧/左下角/右上角等），全程覆盖。
    # 每个元素：text（内容）、position（left/bottom-left/top-right 等七位）、
    # font_size（字号px）、color（字体色#RRGGBB）、border_color（描边色）、
    # vertical（是否竖排，最左侧常用）、offset（边缘偏移px）。
    text_overlays: Optional[List[TextOverlayItem]] = None


class SliceRunResponse(BaseModel):
    task_id: str
    engine: str
    message: str
    # 免审核一键切片时选点未产出候选片段，是否回退为整片切片（True=已整片回退，自动化可据此识别）
    fallback_whole_video: bool = False


class SliceTaskResponse(BaseModel):
    id: str
    episode_id: str
    mode: Optional[str] = None
    status: Optional[str] = None
    progress: float
    # 细粒度进度文案（如「钩子转码 2/3」「成品 5/10 段切割」）
    progress_message: Optional[str] = None
    # 已出成品数 / 计划成品总数（运行中进度由 Redis 实时覆盖）
    outputs_done: Optional[int] = None
    outputs_total: Optional[int] = None
    output_count: int
    error_message: Optional[str] = None
    # 实际执行该任务的 Worker 节点 ID
    node_id: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    created_at: str
    # 最后进度心跳（Redis 任务 hash 的 lease，仅 running/pending 行由列表端点注入）：
    # 任务列表「最后活动」列数据源，用于辨识僵尸任务（2026-11-20 评审 UX/SRE）。
    # 注：slice_tasks 表没有 updated_at 列，勿改回。
    last_progress_at: Optional[str] = None
    # ── 该任务实际应用的配置（用于历史列表悬停展示） ──
    dedupe_config: Optional[dict] = None
    variant_count: Optional[int] = None
    source_bucket: Optional[str] = None
    source_file_key: Optional[str] = None
    watermark_config: Optional[dict] = None
    badges_config: Optional[list] = None
    badge_default_width: Optional[int] = None
    vert2horiz_config: Optional[dict] = None
    subtitle_config: Optional[dict] = None
    subtitle_align_mask: Optional[bool] = None
    subtitle_mask_config: Optional[dict] = None
    watermark_mask_config: Optional[dict] = None
    text_overlays_config: Optional[list] = None
    cover_image_key: Optional[str] = None
    output_tier: Optional[str] = None
    hook_video_key: Optional[str] = None
    hook_video_keys: Optional[List[str]] = None
    outro_video_key: Optional[str] = None
    # 钩子混搭模式（sequential/random/combine，开启时展示）
    hook_mix_mode: Optional[str] = None
    # 钩子混搭输出数量
    hook_mix_output_count: Optional[int] = None
    # 钩子拼接位置（head/tail）
    hook_position: Optional[str] = None
    # 双批混拼配置快照（ORM Text 中的原始 JSON 字符串，前端安全 parse）
    dual_mix_config: Optional[str] = None
    # Remotion 混剪增强配置（开启时展示）
    remotion_mix_config: Optional[dict] = None
    # Remotion 混剪增强渲染产物 MinIO key / 渲染状态（P2 回写，前端任务列表展示）
    remotion_output_file_key: Optional[str] = None
    remotion_status: Optional[str] = None

    model_config = {"from_attributes": True}


class SliceOutputResponse(BaseModel):
    id: str
    task_id: str
    clip_id: Optional[str] = None
    file_key: Optional[str] = None
    file_name: Optional[str] = None
    duration: Optional[float] = None
    file_size: Optional[int] = None
    resolution: Optional[str] = None
    created_at: str
    presigned_url: Optional[str] = None

    model_config = {"from_attributes": True}


class SliceTaskCallback(BaseModel):
    """Worker 回调请求体"""
    task_id: str
    status: str  # "completed" | "failed" | "progress"
    node_id: Optional[str] = None
    # 允许 null：Go 侧 nil slice 序列化为 null（失败回调无保留成品时），
    # 严格 list 校验会把整条失败回调 422 掉（2026-11-24 三机实测）。归一成 []。
    outputs: list[dict] = []

    @field_validator("outputs", mode="before")
    @classmethod
    def _none_to_list(cls, v):
        return v if v is not None else []
    output_count: int = 0
    error: str = ""
    progress: Optional[float] = None
    phase: str = ""
    completed_at: Optional[str] = None


class UserSliceConfigRequest(BaseModel):
    slice_config: dict = {}


# ──────────────────────────────────────────────
# 序列化函数
# ──────────────────────────────────────────────


def _serialize_task(task: SliceTask) -> dict:
    # 计划成品总数（2026-11-24 用户需求：前端「已出 N/总数」）：
    # 混搭批量配置优先（×N 变体任务的计划总数），否则按 cutlist 分组数（每组 1 个成品）
    outputs_total = None
    if task.hook_mix_output_count and int(task.hook_mix_output_count) > 1:
        outputs_total = int(task.hook_mix_output_count)
    if outputs_total is None and task.cutlist:
        names = set()
        for line in task.cutlist.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                names.add(parts[2])
        if names:
            outputs_total = len(names)
    return {
        "id": str(task.id),
        "episode_id": str(task.episode_id),
        "mode": task.mode,
        "status": task.status,
        "progress": task.progress or 0.0,
        # 细粒度进度文案（运行中由 Redis detail 覆盖，见 slice.py 列表/详情端点）
        "progress_message": None,
        # 已出成品数（运行中由 Redis outputs_done 覆盖；失败任务上表示失败保留条数）
        "outputs_done": None,
        "outputs_total": outputs_total,
        "output_count": task.output_count or 0,
        "error_message": task.error_message,
        "node_id": task.node_id,
        "started_at": utc_iso(task.started_at) if task.started_at else None,
        "completed_at": utc_iso(task.completed_at) if task.completed_at else None,
        "created_at": utc_iso(task.created_at) if task.created_at else "",
        # 该任务实际应用的配置（用于历史列表悬停展示）
        "dedupe_config": task.dedupe_config,
        "variant_count": task.variant_count,
        "watermark_config": task.watermark_config,
        "badges_config": task.badges_config,
        "badge_default_width": task.badge_default_width,
        "vert2horiz_config": task.vert2horiz_config,
        "subtitle_config": task.subtitle_config,
        "subtitle_align_mask": task.subtitle_align_mask,
        "subtitle_mask_config": task.subtitle_mask_config,
        "watermark_mask_config": task.watermark_mask_config,
        "text_overlays_config": task.text_overlays_config,
        "cover_image_key": task.cover_image_key,
        "output_tier": task.output_tier,
        "hook_video_key": task.hook_video_key,
        "hook_video_keys": task.hook_video_keys,
        "outro_video_key": task.outro_video_key,
        "hook_mix_mode": task.hook_mix_mode,
        "dual_mix_config": task.dual_mix_config,
        "remotion_mix_config": task.remotion_mix_config,
        "remotion_output_file_key": task.remotion_output_file_key,
        "remotion_status": task.remotion_status,
        "hook_mix_output_count": task.hook_mix_output_count,
        "hook_transition_enabled": bool(getattr(task, "hook_transition_enabled", False)),
        "hook_position": getattr(task, "hook_position", None),
        # 源桶：sliced=源是切片成品（再处理/入库链路），前端据此打「成品再处理」标记，
        # 避免与 AI 选点直接切片的结果混排误导（2026-11-24 赶海集实锤需求）
        "source_bucket": getattr(task, "source_bucket", None),
        "source_file_key": task.source_file_key,
    }


def _serialize_output(output: SliceOutput, presigned_url: Optional[str] = None) -> dict:
    return {
        "id": str(output.id),
        "task_id": str(output.task_id),
        "clip_id": str(output.clip_id) if output.clip_id else None,
        "file_key": output.file_key,
        "file_name": output.file_name,
        "duration": output.duration,
        "file_size": output.file_size,
        "resolution": output.resolution,
        "created_at": utc_iso(output.created_at) if output.created_at else "",
        "presigned_url": presigned_url,
    }


# ──────────────────────────────────────────────
# 辅助函数
# ──────────────────────────────────────────────


def _ffprobe_duration(path: str) -> float:
    """用 ffprobe 探测本地视频时长（秒），失败返回 0.0。"""
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def _resolve_engine(request_engine: Optional[str]) -> str:
    """解析最终使用的引擎类型。"""
    engine = request_engine or settings.SLICE_ENGINE
    if engine not in ALLOWED_ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"engine 参数不合法，仅支持 {'/'.join(ALLOWED_ENGINES)}",
        )
    return engine


def _build_watermark_config(
    data: SliceRunRequest,
    episode: Episode,
) -> Optional[dict]:
    """构造水印配置（字典），未开启时返回 None。

    文字内容支持通过 {title} / {date} / {datetime} 占位符自动填充；
    留空时默认使用剧集标题 + 日期。
    """
    if not data.watermark_enabled:
        return None
    text = (data.watermark_text or "").strip()
    now = datetime.now()
    if not text:
        text = "{title} {date}"
    text = (
        text
        .replace("{title}", (episode.title or "").strip() or "Clip")
        .replace("{date}", now.strftime("%Y-%m-%d"))
        .replace("{datetime}", now.strftime("%Y-%m-%d %H:%M"))
    )
    if not text.strip():
        text = "Clip Workflow"
    # 转义 ffmpeg drawtext 特殊字符（冒号/逗号等）
    text = text.replace(":", "\\:").replace(",", "\\,").replace("'", "\\\\'")
    return {
        "text": text,
        "font_size": max(12, min(120, int(data.watermark_font_size or 28))),
        "opacity": max(0.05, min(1.0, float(data.watermark_opacity or 0.5))),
        "position": "top" if data.watermark_position == "top" else "bottom",
        # 形态/运动样式：透传给引擎 build_watermark_filter（未指定保持默认 scroll）
        "style": (data.watermark_style or "scroll").lower(),
    }


def _build_vert2horiz_config(data: SliceRunRequest) -> Optional[dict]:
    """构造竖屏转横屏预处理配置（字典），未启用时返回 None。

    前端以 vert2horiz_* 平铺参数传入，这里转换为引擎 --vert2horiz
    期望的嵌套 JSON 结构（含 enabled 开关，引擎 parse_vert2horiz_config
    依赖该字段判断是否启用）。
    """
    if not data.vert2horiz_enabled:
        return None
    mode = (data.vert2horiz_mode or "fixed").lower()
    if mode not in ("fixed", "dynamic"):
        mode = "fixed"
    cfg = {
        "enabled": True,
        "mode": mode,
    }
    if data.vert2horiz_ratio is not None:
        ratio = float(data.vert2horiz_ratio)
        if 0 < ratio < 1:
            cfg["ratio"] = ratio
    if data.vert2horiz_output_size:
        cfg["output_size"] = data.vert2horiz_output_size.strip()
    if data.vert2horiz_detect_interval is not None:
        cfg["detect_interval"] = max(1, int(data.vert2horiz_detect_interval))
    if data.vert2horiz_smooth_window is not None:
        cfg["smooth_window"] = max(1, int(data.vert2horiz_smooth_window))
    if data.vert2horiz_min_step is not None:
        # 最小移动阈值：允许 0（完全跟手、不抑制微平移），但至少 >=0
        cfg["min_step"] = max(0, int(data.vert2horiz_min_step))
    if data.vert2horiz_face_margin is not None:
        # 人脸舒适区边距比例：0=关闭该层抗抖（完全跟手），否则限制在合理范围
        cfg["face_margin"] = max(0.0, min(0.8, float(data.vert2horiz_face_margin)))
    return cfg


def _build_badges_config(data: SliceRunRequest) -> Optional[list]:
    """构造图片角标配置列表（引擎 --badges 期望的 JSON 数组）。

    仅保留合法角标；每个角标含 file_key（MinIO 对象 key）、position（位置）、
    width（可选宽度）、offset（可选边缘偏移）、opacity（可选透明度）。
    位置限定为七位：左上/中上/右上/最左侧/左下/中下/右下。
    """
    if not data.badges:
        return None
    # 位置限定：左上/中上/右上/最左侧/左下/中下/右下。
    allowed = {
        "top-left", "top-center", "top-right", "left",
        "bottom-left", "bottom-center", "bottom-right",
    }
    result = []
    for b in data.badges:
        if not b.file_key:
            continue
        position = (b.position or "top-left").lower()
        if position not in allowed:
            position = "top-left"
        item = {
            "file_key": b.file_key,
            "position": position,
        }
        if b.width is not None:
            item["width"] = max(1, int(b.width))
        if b.offset is not None:
            item["offset"] = max(0, int(b.offset))
        if b.opacity is not None:
            item["opacity"] = min(1.0, max(0.0, float(b.opacity)))
        result.append(item)
    return result if result else None


def _build_text_overlays_config(data: SliceRunRequest) -> Optional[list]:
    """构造固定文字角标配置列表（引擎 --text-overlays 期望的 JSON 数组）。

    仅保留含文字内容的条目；位置限定为七位（最左侧/左上/中上/右上/左下/中下/右下）。
    """
    if not data.text_overlays:
        return None
    allowed = {
        "top-left", "top-center", "top-right", "left",
        "bottom-left", "bottom-center", "bottom-right",
    }
    result = []
    for t in data.text_overlays:
        if not t.text or not t.text.strip():
            continue
        position = (t.position or "bottom-left").lower()
        if position not in allowed:
            position = "bottom-left"
        item = {
            "text": t.text.strip(),
            "position": position,
        }
        if t.font_size is not None:
            item["font_size"] = max(12, min(200, int(t.font_size)))
        if t.color:
            item["color"] = t.color
        if t.border_color:
            item["border_color"] = t.border_color
        if t.vertical is not None:
            item["vertical"] = bool(t.vertical)
        if t.offset is not None:
            item["offset"] = max(0, int(t.offset))
        result.append(item)
    return result if result else None


def _build_remotion_mix_config(data: SliceRunRequest) -> Optional[dict]:
    """构造 Remotion 混剪增强配置（整包 JSON），未启用时返回 None。

    开启（remotion_mix_enabled=True）时，把前端的平铺字段收敛为 render.ts
    期望的 HighlightMixProps 数据契约（与 remotion/src/types.ts 一一对应）：

    {
      "template": "highlight",
      "enabled": true,
      "intro": {title, episode, cover_file_key},
      "outro": {text},
      "transition_frames": int,
      "subtitle_style": {fontRatio, color, borderColor},
      "output_tier": "720p" | "1080p",
    }
    """
    if not data.remotion_mix_enabled:
        return None

    cfg: dict = {
        "enabled": True,
        "template": data.remotion_template or "highlight",
    }

    # 段间转场帧数（默认 12，>=0）
    if data.remotion_transition_frames is not None:
        cfg["transition_frames"] = max(0, int(data.remotion_transition_frames))
    else:
        cfg["transition_frames"] = 12

    # 片头配置（可选；不配置 = 无片头直接正片）
    if data.remotion_intro:
        intro: dict = {}
        if data.remotion_intro.get("title"):
            intro["title"] = str(data.remotion_intro["title"]).strip()
        if data.remotion_intro.get("episode"):
            intro["episode"] = str(data.remotion_intro["episode"]).strip()
        if data.remotion_intro.get("cover_file_key"):
            intro["cover_file_key"] = str(data.remotion_intro["cover_file_key"]).strip()
        # 自定义时长（秒，钳制 2~6）与背景色
        if data.remotion_intro.get("duration_seconds") is not None:
            intro["duration_seconds"] = max(2.0, min(6.0, float(data.remotion_intro["duration_seconds"])))
        if data.remotion_intro.get("background"):
            intro["background"] = str(data.remotion_intro["background"]).strip()
        if intro:
            cfg["intro"] = intro

    # 片尾配置（可选；不配置 = 无片尾）
    if data.remotion_outro:
        outro: dict = {}
        if data.remotion_outro.get("text"):
            outro["text"] = str(data.remotion_outro["text"]).strip()
        # 副文案（空串 = 不显示副文案行）
        if data.remotion_outro.get("subtitle") is not None:
            outro["subtitle"] = str(data.remotion_outro["subtitle"]).strip()
        if data.remotion_outro.get("duration_seconds") is not None:
            outro["duration_seconds"] = max(2.0, min(5.0, float(data.remotion_outro["duration_seconds"])))
        if data.remotion_outro.get("background"):
            outro["background"] = str(data.remotion_outro["background"]).strip()
        if outro:
            cfg["outro"] = outro

    # 字幕样式（可选，校验关键字段类型）
    if data.remotion_subtitle_style:
        style: dict = {}
        if data.remotion_subtitle_style.get("fontRatio") is not None:
            style["fontRatio"] = max(0.05, min(0.5, float(data.remotion_subtitle_style["fontRatio"])))
        if data.remotion_subtitle_style.get("color"):
            style["color"] = str(data.remotion_subtitle_style["color"])
        if data.remotion_subtitle_style.get("borderColor"):
            style["borderColor"] = str(data.remotion_subtitle_style["borderColor"])
        if style:
            cfg["subtitle_style"] = style

    # 输出档位（720p/1080p，复用 output_tier 语义）
    tier = (data.remotion_output_tier or "720p").lower()
    cfg["output_tier"] = tier if tier in ("720p", "1080p") else "720p"

    return cfg


def _build_subtitle_mask_config(data: SliceRunRequest, source_srt: Optional[str] = None) -> Optional[dict]:
    """构造源视频字幕打码配置（引擎 --subtitle-mask 期望的 JSON）。

    仅当 subtitle_mask_enabled 开启时返回非空 dict；区域参数未填则用引擎默认值。
    source_srt 为打码时间轴（源视频字幕/ASR 台词）内容，与 ASR 字幕烧录开关相互独立：
    即使未开启字幕烧录，只要开启打码也会解析源 SRT 用于对齐打码时间段。
    """
    if not data.subtitle_mask_enabled:
        return None
    cfg: dict = {"enabled": True}
    style = (data.subtitle_mask_style or "delogo").lower()
    if style not in ("delogo", "mosaic", "blur", "gblur", "fill"):
        style = "delogo"
    cfg["style"] = style
    # 打码预设（三档）优先：auto/fine/quick 收敛 temporal/spatial 两个开关，降低配置出错率。
    preset = (getattr(data, "subtitle_mask_preset", None) or "").strip().lower()
    if preset in ("auto", "fine", "quick", "自动", "精细", "快速"):
        cfg["preset"] = preset
    else:
        # 未传预设时回退到显式 temporal/spatial（向后兼容）。
        # 精细化（帧级检测）：只在字幕/水印实际出现的时段打码。
        cfg["temporal"] = bool(getattr(data, "subtitle_mask_temporal", False))
        # 仅字幕显示区域打码（空间精细化）：只在字幕文字实际占用的横向子区域打码。
        # 需 temporal 开启才生效（引擎侧仅在 temporal 模式下启用该能力）。
        cfg["spatial"] = bool(getattr(data, "subtitle_mask_spatial", False))
    if data.subtitle_mask_width_ratio is not None:
        cfg["width_ratio"] = max(0.1, min(1.0, float(data.subtitle_mask_width_ratio)))
    if data.subtitle_mask_height_ratio is not None:
        cfg["height_ratio"] = max(0.02, min(0.5, float(data.subtitle_mask_height_ratio)))
    if data.subtitle_mask_bottom_ratio is not None:
        cfg["bottom_ratio"] = max(0.0, min(0.5, float(data.subtitle_mask_bottom_ratio)))
    # 打码时间轴整体偏移（秒）：校正 ASR 字幕时间与画面字幕偏差（正值延后、负值提前）
    if getattr(data, "subtitle_mask_srt_offset", None) is not None:
        cfg["srt_offset"] = float(data.subtitle_mask_srt_offset)
    # 独立携带打码时间轴 SRT（与字幕烧录无关），供 Worker/Celery 写入本地文件后透传引擎
    if source_srt and source_srt.strip():
        cfg["srt"] = source_srt
    return cfg


def _build_watermark_mask_config(data: SliceRunRequest) -> Optional[dict]:
    """构造恒定水印/角标打码配置（引擎 --watermark-mask 期望的 JSON）。

    仅当 watermark_mask_enabled 开启时返回非空 dict。区域参数未填则引擎自动检测，
    检测失败回退底部水印带（或 top_ratio 指定的顶部区域）。
    """
    if not getattr(data, "watermark_mask_enabled", False):
        return None
    cfg: dict = {"enabled": True}
    style = (data.watermark_mask_style or "delogo").lower()
    if style not in ("delogo", "mosaic", "blur", "gblur", "fill"):
        style = "delogo"
    cfg["style"] = style
    if data.watermark_mask_width_ratio is not None:
        cfg["width_ratio"] = max(0.1, min(1.0, float(data.watermark_mask_width_ratio)))
    if data.watermark_mask_height_ratio is not None:
        cfg["height_ratio"] = max(0.02, min(0.5, float(data.watermark_mask_height_ratio)))
    if data.watermark_mask_bottom_ratio is not None:
        cfg["bottom_ratio"] = max(0.0, min(0.5, float(data.watermark_mask_bottom_ratio)))
    if data.watermark_mask_top_ratio is not None:
        cfg["top_ratio"] = max(0.0, min(0.5, float(data.watermark_mask_top_ratio)))
    # 手动绝对坐标：x/y/width/height 全填时引擎跳过自动检测直接使用
    if (data.watermark_mask_x is not None and data.watermark_mask_y is not None
            and data.watermark_mask_width is not None and data.watermark_mask_height is not None):
        cfg["x"] = int(data.watermark_mask_x)
        cfg["y"] = int(data.watermark_mask_y)
        cfg["width"] = int(data.watermark_mask_width)
        cfg["height"] = int(data.watermark_mask_height)
    return cfg


# autoclip 选点阶段生成的源视频字幕文件（whisper/aliyun ASR）所在目录
# 与 autoclip 的 MEDIA_DIR 一致（两者都挂载 media_data volume）：
#   autoclip/app/core/shared_config.py -> METADATA_DIR = MEDIA_DIR / "data/output/metadata"
#   字幕文件保存为 {project_id}/subtitle.srt
# 可通过环境变量 AUTOCLIP_METADATA_DIR 覆盖（正常情况下无需设置）。
_AUTOCLIP_METADATA_DIR = os.getenv(
    "AUTOCLIP_METADATA_DIR", "/app/media/data/output/metadata"
).rstrip("/")


async def _read_existing_subtitle(episode: Episode, db: AsyncSession) -> Optional[dict]:
    """尝试复用选点阶段（autoclip whisper/aliyun ASR）已生成的源视频字幕。

    选点流水线 Step 0 已对源视频做 ASR 并生成字幕文件
    `{METADATA_DIR}/{autoclip_project_id}/subtitle.srt`，保存在共享的 media_data volume
    中（backend 与 autoclip 都挂载该卷）。切片烧录字幕时若能找到这份已翻译好的字幕，
    直接按时间轴复用即可，完全避免二次 ASR 转写（省时间、省 API 费用/算力，且与
    选点阶段看到的台词一致）。

    返回 {"enabled": True, "srt": str}；找不到或读不到返回 None（由调用方回退到 ASR）。
    """
    # 查询该剧集关联的 autoclip 项目 id（选点生成字幕所用的 project_id）
    res = await db.execute(
        select(AutoClipProject).where(AutoClipProject.episode_id == episode.id)
    )
    proj = res.scalar_one_or_none()
    if not proj or not proj.autoclip_project_id:
        logger.info("该剧集尚未做过 AI 智能选点，无可用字幕复用，回退到 ASR 生成")
        return None
    srt_path = os.path.join(
        _AUTOCLIP_METADATA_DIR, str(proj.autoclip_project_id), "subtitle.srt"
    )
    try:
        if not os.path.isfile(srt_path) or os.path.getsize(srt_path) == 0:
            logger.info("选点阶段无字幕文件（%s），回退到 ASR 生成", srt_path)
            return None
        with open(srt_path, "r", encoding="utf-8") as f:
            content = f.read()
        if not content.strip():
            return None
        logger.info("复用选点阶段已生成的字幕（%s），跳过二次 ASR", srt_path)
        return {"enabled": True, "srt": content}
    except OSError as e:
        logger.warning("读取选点字幕失败: %s: %s", srt_path, e)
        return None


def _with_subtitle_options(cfg: dict, data: SliceRunRequest) -> dict:
    """把用户设置的字幕样式（字号/字间距/距底位置/自定义字体色/边框色）写入字幕配置，随任务下发给引擎。"""
    if data.subtitle_font_ratio is not None and data.subtitle_font_ratio > 0:
        cfg["font_ratio"] = round(float(data.subtitle_font_ratio), 4)
    if data.subtitle_spacing is not None:
        cfg["spacing"] = int(data.subtitle_spacing)
    # 字幕距底边距离（相对高度比例）：随任务下发，Go worker 透传 --subtitle-margin-ratio
    if data.subtitle_margin_ratio is not None and data.subtitle_margin_ratio > 0:
        cfg["margin_ratio"] = round(float(data.subtitle_margin_ratio), 4)
    if data.subtitle_bold is not None:
        cfg["bold"] = int(data.subtitle_bold)
    if data.subtitle_style:
        cfg["style"] = data.subtitle_style
    if data.subtitle_color:
        cfg["font_color"] = data.subtitle_color
    if data.subtitle_border_color:
        cfg["border_color"] = data.subtitle_border_color
    return cfg


async def _read_uploaded_subtitle(file_key: str) -> Optional[dict]:
    """读取用户上传的字幕文件内容（MinIO raw-footage 桶）。

    上传字幕通过 /slice/subtitle-upload 接口得到 file_key，这里下载其内容作为
    烧录时间轴，优先于 ASR 识别与选点字幕复用。返回 {"enabled": True, "srt": str}；
    读不到返回 None。
    """
    if not file_key:
        return None
    data = await download_file(settings.MINIO_BUCKET_RAW, file_key)
    if not data:
        logger.warning("读取上传字幕失败: %s", file_key)
        return None
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("utf-8", errors="replace")
    if not content.strip():
        logger.warning("上传字幕内容为空: %s", file_key)
        return None
    # VTT 兼容：去掉 WEBVTT 头与内联时间戳，转成 SRT 时间轴格式
    ext = os.path.splitext(file_key)[1].lower()
    if ext == ".vtt":
        content = _vtt_to_srt(content)
    if not content.strip():
        logger.warning("上传字幕解析后为空: %s", file_key)
        return None
    logger.info("使用用户上传的字幕文件（%s），跳过 ASR 识别", file_key)
    return {"enabled": True, "srt": content}


def _vtt_to_srt(content: str) -> str:
    """把 WebVTT 文本转成 SRT 文本（时间戳分隔符与序号）。

    仅做最小转换：去 WEBVTT 头、时间戳 '.' -> ','、补序号。
    无法解析的时间块跳过。
    """
    lines = content.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    index = 0
    i = 0
    # 跳过 WEBVTT 头及 NOTE/STYLE 元数据块
    while i < len(lines):
        line = lines[i].strip()
        if line.upper().startswith("WEBVTT"):
            i += 1
            continue
        if line.upper().startswith(("NOTE", "STYLE", "REGION")):
            i += 1
            while i < len(lines) and lines[i].strip() != "":
                i += 1
            i += 1
            continue
        break
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        # 时间行可能带 cue settings（如 align:start）
        if "-->" in line:
            time_line = line
        else:
            # 非时间行：可能是 cue id，也可能是正文。先看下一行是否时间行
            if i + 1 < len(lines) and "-->" in lines[i + 1]:
                i += 1
                time_line = lines[i].strip()
            else:
                i += 1
                continue
        start_end = time_line.split("-->", 1)
        if len(start_end) != 2:
            i += 1
            continue
        start = start_end[0].strip()
        end = start_end[1].strip().split(" ")[0]  # 去掉 align 等 cue settings
        # 时间戳 '.' -> ','
        start = start.replace(".", ",")
        end = end.replace(".", ",")
        # 收集正文（直到空行）
        texts: List[str] = []
        i += 1
        while i < len(lines) and lines[i].strip() != "":
            texts.append(lines[i].strip())
            i += 1
        index += 1
        out.append(f"{index}")
        out.append(f"{start} --> {end}")
        out.append("\n".join(texts))
        out.append("")
    return "\n".join(out).strip()


async def _resolve_source_subtitle_srt(
    data: SliceRunRequest,
    source_file_key: Optional[str],
    source_bucket: str,
    episode: Optional[Episode] = None,
    db: Optional[AsyncSession] = None,
) -> Optional[str]:
    """解析源视频的字幕 SRT 内容（时间轴），供 ASR 字幕烧录与源字幕打码共用。

    优先复用选点阶段已生成的源视频字幕（whisper/aliyun），否则调用 autoclip ASR 生成
    （带缓存）。返回 SRT 文本；拿不到返回 None。
    """
    if not source_file_key:
        return None
    # 1) 优先复用选点阶段 whisper/aliyun 已翻译好的字幕（仅常规切片；以切片成品为源的
    #    重新剪辑（output_id）时间轴从 0 开始、与原始字幕不同，不适用，走回退）
    if not data.output_id and episode is not None and db is not None:
        reused = await _read_existing_subtitle(episode, db)
        if reused is not None and reused.get("srt"):
            return reused["srt"]
    # 2) 回退：调用 autoclip ASR 生成（复用 ASR 缓存）
    source_url = await get_presigned_url(source_bucket, source_file_key, expires_seconds=7200)
    if not source_url:
        logger.warning("生成源视频下载 URL 失败，无法解析源字幕时间轴")
        return None
    asr_method = None
    if db is not None:
        try:
            cfg_row = (await db.execute(select(SystemConfig).where(SystemConfig.key == "asr_method"))).scalar_one_or_none()
            if cfg_row is not None and cfg_row.value:
                asr_method = str(cfg_row.value)
        except Exception:
            asr_method = None
    result = await generate_subtitle(source_url, asr_method=asr_method)
    if not result or not result.get("srt") or not result["srt"].strip():
        logger.warning("ASR 字幕生成结果为空（视频可能无语音或转写失败）")
        return None
    return result["srt"]


def _generate_subtitle_config(
    data: SliceRunRequest,
    source_srt: Optional[str],
) -> Optional[dict]:
    """构造字幕烧录配置（引擎 --subtitle 期望的 SRT）。

    返回 {"enabled": True, "srt": "..."}；未开启或 SRT 为空返回 None。
    上传了字幕文件（subtitle_file_key）时视为已开启字幕，直接应用上传的字幕。
    """
    if not data.subtitle_enabled and not data.subtitle_file_key:
        return None
    if not source_srt or not source_srt.strip():
        logger.warning("字幕已开启，但源字幕时间轴为空，跳过字幕烧录")
        return None
    return _with_subtitle_options({"enabled": True, "srt": source_srt}, data)


def _not_detect_task():
    """SQLAlchemy 条件：排除 detect_* 内部进度跟踪记录，同时允许 mode 为 NULL 的真实切片任务。

    注意：不能用 `~SliceTask.mode.like("detect_%")`，因为 mode 为 NULL 的历史任务
    在 SQL 三值逻辑下会被一并过滤掉，导致成品预览里没有任务可选。
    """
    return or_(
        SliceTask.mode.is_(None),
        ~SliceTask.mode.like("detect_%"),
    )


async def _get_max_concurrent_tasks(db: AsyncSession) -> int:
    """读取系统配置中的全局最大并发切片任务数（多人同时切片的全局闸门）。

    默认 4；配置不存在或非法时使用默认值。
    """
    try:
        result = await db.execute(
            select(SystemConfig).where(SystemConfig.key == "max_concurrent_tasks")
        )
        cfg = result.scalar_one_or_none()
        if cfg and cfg.value is not None:
            val = int(cfg.value)
            if val > 0:
                return val
    except (TypeError, ValueError):
        pass
    return 4


async def _acquire_concurrency_slot(db: AsyncSession) -> None:
    """全局并发闸门：超过 max_concurrent_tasks 个运行中/排队中的切片任务时拒绝新任务。

    适用于多用户/多剧集同时发起切片，保证重任务不会无限堆积抢占资源。
    """
    max_concurrent = await _get_max_concurrent_tasks(db)
    # 真分片口径（2026-11-28，docs/1128-工程方案-v2 §1）：按「逻辑任务」计数——
    # 分片行（parent_task_id 非空）豁免，父行/普通行（parent_task_id IS NULL）各计 1。
    # 否则 k=3 任务独占默认上限 4，其他用户全 429。
    running_count = (
        await db.execute(
            select(func.count(SliceTask.id)).where(
                SliceTask.status.in_(["running", "pending"]),
                _not_detect_task(),
                SliceTask.parent_task_id.is_(None),
            )
        )
    ).scalar() or 0
    # 注意：调用时新任务尚未写入 DB，因此 running_count 为当前在飞任务数；
    # 允许在 running_count < max 时放行新任务，等于最多同时处理 max 个。
    if running_count >= max_concurrent:
        raise HTTPException(
            status_code=429,
            detail=(
                f"当前已有 {running_count} 个切片任务在运行/排队，"
                f"已达到全局并发上限 {max_concurrent}。"
                "请稍后再试，或到「系统设置」调大 max_concurrent_tasks。"
            ),
        )


def _output_prefix(slice_task: SliceTask) -> str:
    """输出文件在 MinIO 中的 key 前缀。"""
    return f"slices/{str(slice_task.episode_id)}/{str(slice_task.id)}/"


def snapshot_candidate_clips(
    clips: List[ClipCandidate],
    auto_accept_all: bool,
    min_score: Optional[float],
) -> List[ClipCandidate]:
    """返回提交时真正参与 cutlist 的候选集合，用于冻结输出绑定。"""
    if auto_accept_all and min_score is not None:
        return [
            clip for clip in clips
            if clip.score is not None and clip.score >= min_score
        ]
    return list(clips)


async def lock_existing_clip_ids(db: AsyncSession, clip_ids) -> set[uuid.UUID]:
    """锁定仍存在的候选行，供回调安全建立 clip_id 外键。

    删除/清空候选的写路径会等待这些行锁；回调提交后，数据库 ON DELETE SET NULL
    负责解除引用。已删除的候选不会进入返回集合，回调将其输出留空绑定。
    """
    normalized = set()
    for value in clip_ids or []:
        if not value:
            continue
        try:
            normalized.add(uuid.UUID(str(value)))
        except (ValueError, TypeError, AttributeError):
            continue
    if not normalized:
        return set()
    result = await db.execute(
        select(ClipCandidate.id)
        .where(ClipCandidate.id.in_(normalized))
        .with_for_update()
    )
    return set(result.scalars().all())


# ── 任务内真分片（2026-11-28，docs/1128-工程方案-v2评审修订版）─────────────────
# 旋钮/常数/切分/校验。一期范围：fast/dedupe、无钩子、无 remotion、k≤3、
# 30 成品/分片；分片全走公共流（subtitle 隔离随配置自动继承）。
SHARD_MAX_OUTPUTS = 30   # 单分片饱和成品数（一期常数，验收中校准）
SHARD_MAX_K = 3          # 分片数上限

# SystemConfig 运行时旋钮（默认关）：只在创建任务时检查——关=不再产生新分片，
# 在飞父/子行不受影响（聚合代码仍在跑）。
SLICE_SHARDING_KNOB = "slice_sharding_enabled"


async def get_slice_sharding_enabled(db):
    """读取真分片功能旋钮（SystemConfig，默认关闭）。"""
    try:
        result = await db.execute(
            select(SystemConfig).where(SystemConfig.key == SLICE_SHARDING_KNOB)
        )
        cfg = result.scalar_one_or_none()
        if cfg is not None:
            return str(cfg.value).strip().lower() in ("1", "true", "yes", "on")
    except Exception:  # noqa: BLE001 - 配置读取失败按关闭处理
        pass
    return False


def parse_cutlist_groups(cutlist):
    """按输出名把 cutlist 行归组（与引擎 read_cutlist 同规则：逐行 split，<3 token 或
    坏时间戳行按引擎口径丢弃——切分器认的行引擎必认）。

    返回 {输出名: [原始行, ...]}，保持出现顺序（generate_cutlist 的编号即序）。
    """
    groups = {}
    for line in (cutlist or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            start, end = parse_time(parts[0]), parse_time(parts[1])
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        name = strip_output_extension(parts[2])
        groups.setdefault(name, []).append(line)
    return groups


def split_cutlist_groups(cutlist, k):
    """把 cutlist 按「输出名组」连续切 k 片（组不可跨片撕裂——同名多行=混剪组）。

    组按出现顺序连续切块：各分片成品名保持全局编号顺序；k ≥ 组数时钳到组数
    （不允许空分片）。
    """
    groups = list(parse_cutlist_groups(cutlist).items())
    k = max(1, min(k, len(groups)))
    base, extra = divmod(len(groups), k)
    shards = []
    idx = 0
    for i in range(k):
        take = base + (1 if i < extra else 0)
        chunk = groups[idx:idx + take]
        idx += take
        lines = []
        for _name, ls in chunk:
            lines.extend(ls)
        shards.append("\n".join(lines))
    return shards


def validate_shard_cutlists(full_cutlist, shard_cutlists):
    """分片 cutlist 校验器（v2 §6 V1-V8 阻断闸门）：违规抛 ValueError。

    - V2 组跨片撕裂 / V3 跨片重名 / V4 并集完备性（防静默丢成品）
    - V5 行数守恒（parse 与引擎 read_cutlist 同规则，切分行数必须守恒）
    - V8 变体后缀归组（-v2 后缀归属 base 组，strip_output_extension 已处理）
    """
    full_groups = parse_cutlist_groups(full_cutlist)
    seen_names = {}
    total_lines = 0
    for i, sc in enumerate(shard_cutlists, 1):
        sg = parse_cutlist_groups(sc)
        total_lines += sum(len(v) for v in sg.values())
        for name, lines in sg.items():
            if name in seen_names:
                raise ValueError(
                    "V3 跨片重名：输出 %s 同时出现在分片 %d 与 %d" % (name, seen_names[name], i)
                )
            seen_names[name] = i
            if len(lines) != len(full_groups.get(name, [])):
                raise ValueError("V2 组跨片撕裂：输出 %s 的行被拆散（组不可跨片）" % name)
    missing = set(full_groups) - set(seen_names)
    if missing:
        raise ValueError("V4 并集不完备：%s 未被任何分片覆盖" % sorted(missing)[:5])
    extra = set(seen_names) - set(full_groups)
    if extra:
        raise ValueError("分片出现全集之外的输出：%s" % sorted(extra)[:5])
    full_lines = sum(len(v) for v in full_groups.values())
    if total_lines != full_lines:
        raise ValueError("V5 行数守恒失败：全集 %d 行 vs 分片合计 %d 行" % (full_lines, total_lines))


def build_shard_hook_assignments(
    full_cutlist: str,
    shard_cutlist: str,
    hook_count: int,
    hook_mix_output_count: int,
):
    """真分片二期：为单个分片构建显式钩子分配表（docs/1128-v2 二期设计）。

    引擎全局分配语义：第 j 个输出 = (组 j%G, 变体 j//G+1)，钩子 = j % hook_count
    （sequential 语义；random 的随机性由后端确定性预排取代——跨片多样性与覆盖
    由连续切块保证）。分片是全集组的连续块（起点 gs，块内 Gs 组），本地第 i 个
    输出 ↔ 全局 j = (i//Gs)*G + gs + (i%Gs)。

    返回 (分配表, 分片输出数 Ns)；random 多输出时 Ns = ceil(N*Gs/G)（防 ×k 翻倍，
    后端评审 M-缩放）；无钩子返回 None。
    """
    if hook_count <= 0:
        return None
    full_names = list(parse_cutlist_groups(full_cutlist).keys())
    shard_names = list(parse_cutlist_groups(shard_cutlist).keys())
    if not shard_names:
        return None
    gs = full_names.index(shard_names[0])  # 连续切块保证 shard_names 是 full 的子序列
    G, Gs = len(full_names), len(shard_names)
    if hook_mix_output_count and hook_mix_output_count > 1:
        # 精确计数：全局第 j 个输出=（组 j%G，变体 j//G+1），钩子=j%hook_count。
        # 数出落在本片组区间 [gs, gs+Gs) 的全部 j——Σ各片 Ns 恒等于 N（无独立
        # ceil 的溢出），且枚举序与引擎本地 assignments 序严格一致。
        js = [j for j in range(hook_mix_output_count) if gs <= (j % G) < gs + Gs]
        ns = len(js)
        assignments = [j % hook_count for j in js]
    else:
        ns = Gs
        assignments = [(gs + i) % hook_count for i in range(ns)]
    return assignments, ns


def plan_shards_with_reason(*, sharding_enabled, engine, data, remotion_mix_config, cutlist):
    """准入判定+原因（docs/1128 派发决策可观测，评审 P1）：返回 (shards|None, reason)。

    shards 为 None 时 reason 给出未分片原因（用于派发决策日志——12-01 曾有 4 条
    合格任务静默整批跑，不可考即因无此日志）。
    """
    reason = None
    shards = None
    if not sharding_enabled:
        reason = "分片旋钮关闭"
    elif engine != "worker":
        reason = f"引擎 {engine} 非 worker"
    elif data.target_node_id:
        reason = "指定节点直投（分片排除）"
    elif data.no_cut:
        reason = "no_cut 整片转换"
    elif data.output_id:
        reason = "成品再剪辑"
    elif (data.hook_mix_mode or "") == "combine":
        reason = "combine 钩子链（跨片缓存不可复用）"
    elif data.dual_mix_enabled:
        reason = "双批混拼"
    elif remotion_mix_config:
        reason = "Remotion 增强混剪"
    else:
        n_groups = len(parse_cutlist_groups(cutlist))
        if n_groups < 2:
            reason = "组数<2"
        else:
            has_multi_hook = bool(
                (data.hook_video_key or data.hook_video_keys)
                and data.hook_mix_output_count and data.hook_mix_output_count > 1
            )
            workload = max(n_groups, data.hook_mix_output_count or 0) if has_multi_hook else n_groups
            k = min(SHARD_MAX_K, -(-workload // SHARD_MAX_OUTPUTS))
            if k < 2:
                reason = f"工作量 {workload} 不足阈值 {SHARD_MAX_OUTPUTS}×2"
            else:
                shards = split_cutlist_groups(cutlist, k)
                validate_shard_cutlists(cutlist, shards)
    if shards is None and not reason:
        reason = "未知"
    return shards, reason


def plan_shards_if_eligible(*, sharding_enabled, engine, data, remotion_mix_config, cutlist):
    """真分片准入判定（兼容包装）：返回分片 cutlist 列表（k≥2），不合格返回 None。

    二期起钩子任务可分片（docs/1128-v2 二期）：random/sequential 走后端预排
    --hook-assignments（build_shard_hook_assignments）；combine（任务级钩子链缓存
    跨片不可复用）与双批混拼仍排除。其余排除：no_cut / output_id 源 / 指定节点
    直投 / remotion。
    工作量口径：普通任务=组数；钩子多输出任务（hook_mix_output_count>1）=输出
    总数 N（钩子 ×100 任务的组数常 <31，按组数算会漏掉它们）。k = min(SHARD_MAX_K,
    ceil(工作量/SHARD_MAX_OUTPUTS))，且要求组数≥2（组级切分的前提），k≥2 才分片。
    """
    shards, _reason = plan_shards_with_reason(
        sharding_enabled=sharding_enabled, engine=engine, data=data,
        remotion_mix_config=remotion_mix_config, cutlist=cutlist,
    )
    return shards


def compute_parent_aggregate(shards) -> dict:
    """真分片聚合纯函数（docs/1128-v2 §4.2）：由分片行集合计算父行聚合字段。

    status 口径（拍板）：全 completed→completed；混合→completed+partial 标注
    （保留全部成品）；全 failed/cancelled→failed；有非终态→running。
    调用方（回调事务/巡检联动）在行锁内把结果赋回父行，天然幂等。
    """
    statuses = {t.status for t in shards}
    non_terminal = statuses & {"running", "pending", "processing"}
    done = sum(1 for t in shards if t.status == "completed")
    out = {
        "progress": sum(t.progress or 0.0 for t in shards) / len(shards),
        "output_count": sum(t.output_count or 0 for t in shards),
        "error_message": None,
        "completed": False,
    }
    if non_terminal:
        out["status"] = "running"
        return out
    if statuses <= {"completed"}:
        out["status"] = "completed"
    elif statuses <= {"cancelled"}:
        # 用户取消父任务会把全部分片置 cancelled——父行应 cancelled 而非 failed
        out["status"] = "cancelled"
    elif statuses & {"completed"}:
        failed_n = sum(1 for t in shards if t.status in ("failed", "cancelled"))
        kept_outputs = sum(t.output_count or 0 for t in shards if t.status == "completed")
        out["status"] = "completed"
        # 注意：slice_tasks 无 progress_message 列（那是 Redis hash 字段）——
        # partial 标注先落 error_message（completed 态前端不展示，无副作用）；
        # 父行 Redis hash 聚合写入落地后同步写 progress_message。
        out["error_message"] = (
            f"部分分片未完成（{failed_n}/{len(shards)} 片失败或取消），"
            f"已完成分片产出 {kept_outputs} 条成品"
        )
    else:
        out["status"] = "failed"
        out["error_message"] = (
            "全部分片失败："
            + "; ".join((t.error_message or "")[:120] for t in shards if t.status == "failed")[:400]
        )
    out["completed"] = out["status"] in ("completed", "failed", "cancelled")
    return out


async def recalc_parent_task_status(db: AsyncSession, parent_task_id) -> None:
    """真分片聚合（docs/1128-v2 §4.2）：父行终态=分片集合的纯函数重算。

    调用方必须已在「分片终态写入的同一事务」内持有分片行锁（FOR UPDATE）——
    本函数只做重算与赋值，不自行 commit；并发回调以行锁串行化，天然幂等。
    """
    from app.models.material import SliceTask as _ST
    from datetime import datetime as _dt

    shards = (
        await db.execute(
            select(_ST).where(_ST.parent_task_id == parent_task_id).with_for_update()
        )
    ).scalars().all()
    if not shards:
        return
    parent = (
        await db.execute(select(_ST).where(_ST.id == parent_task_id).with_for_update())
    ).scalar_one_or_none()
    if parent is None:
        return
    agg = compute_parent_aggregate(shards)
    parent.status = agg["status"]
    parent.progress = agg["progress"]
    parent.output_count = agg["output_count"]
    parent.error_message = agg["error_message"]
    if agg["completed"] and parent.completed_at is None:
        parent.completed_at = _dt.utcnow()


async def _refresh_episode_status(db: AsyncSession, episode_id) -> None:
    """根据该剧集下所有切片任务的实际状态刷新剧集状态。

    规则：
    - 若存在 running/pending 任务 → 保持/置为 slicing
    - 否则若存在已完成任务且无失败 → completed
    - 否则若全部为失败/取消 → failed（有失败任务时保持 slicing 会导致用户永远看不到
      "已切完还是切片中"的问题，因此这里统一推进到 failed，由前端引导重试）
    - 若没有任何任务 → 从切片相关状态回滚：仍有片段候选 → clips_detected，
      否则 → uploaded（修复：删除全部切片历史后剧集状态冻结在 completed/failed）
    """
    try:
        eid = uuid.UUID(str(episode_id))
    except ValueError:
        return

    # 同剧集多个终态回调可能并发进入；锁剧集行串行化“读全部任务→写状态”，
    # 避免两个回调都看到对方仍 running，最终把剧集永久留在 slicing。
    ep_res = await db.execute(select(Episode).where(Episode.id == eid).with_for_update())
    episode = ep_res.scalar_one_or_none()
    if not episode:
        return

    tasks_res = await db.execute(
        select(SliceTask).where(
            SliceTask.episode_id == eid,
            _not_detect_task(),
        )
    )
    # 真分片口径（2026-11-28）：分片行由其父行代表参与状态判定，防止
    # 「父行 running + 分片行 running」双重计数与父行卡 running 污染。
    all_tasks = [t for t in tasks_res.scalars().all() if t.parent_task_id is None]
    if not all_tasks:
        # 切片任务已全部删除：选点/切片相关状态均回滚（选点历史删光时
        # 片段候选会被一并清空，此时应回到 uploaded 而非停留在
        # clips_detected/intervals_detected），避免误覆盖 uploaded。
        if episode.status in (
            "clips_detected", "intervals_detected", "slicing", "completed", "failed",
        ):
            cand_res = await db.execute(
                select(func.count())
                .select_from(ClipCandidate)
                .where(ClipCandidate.episode_id == eid)
            )
            has_candidates = (cand_res.scalar() or 0) > 0
            episode.status = "clips_detected" if has_candidates else "uploaded"
        return

    has_running = any(t.status in ("running", "pending", "processing") for t in all_tasks)
    has_completed = any(t.status == "completed" for t in all_tasks)
    has_failed = any(t.status in ("failed", "cancelled") for t in all_tasks)

    if has_running:
        if episode.status != "completed":
            episode.status = "slicing"
    elif has_completed and not has_failed:
        episode.status = "completed"
    elif has_completed and has_failed:
        # 部分成功、部分失败：保留 completed 更符合用户预期（有成品可看）
        episode.status = "completed"
    else:
        # 全部失败/取消：置为 failed，避免长期停留在 slicing
        episode.status = "failed"


async def _publish_to_worker(
    db: AsyncSession,
    slice_task: SliceTask,
    episode: Episode,
    cutlist: str,
    intervals_content: str,
    source_file_key: Optional[str],
    dedupe_config: Optional[dict],
    watermark_config: Optional[dict] = None,
    encoder: Optional[str] = None,
    vert2horiz_config: Optional[dict] = None,
    badges_config: Optional[list] = None,
    badge_default_width: int = 0,
    source_bucket: str = "",
    subtitle_config: Optional[dict] = None,
    text_overlays_config: Optional[list] = None,
    subtitle_mask_config: Optional[dict] = None,
    watermark_mask_config: Optional[dict] = None,
    subtitle_align_mask: bool = True,
    cover_image_key: Optional[str] = None,
    output_tier: Optional[str] = None,
    hook_video_key: Optional[str] = None,
    hook_video_keys: Optional[List[str]] = None,
    outro_video_key: Optional[str] = None,
    hook_mix_mode: Optional[str] = None,
    hook_mix_output_count: Optional[int] = None,
    hook_position: Optional[str] = None,
    priority: Optional[str] = None,
    # 指定目标 Worker 节点（服务器指定派发）：非空时任务直投该节点专属队列，
    # 否则走公共 Stream（由任意匹配标签的节点消费，与旧行为一致）
    target_node_id: Optional[str] = None,
    # 钩子显式分配表（真分片二期，后端预排；JSON 字符串，Worker 原样透传引擎）
    *,
    # ↓↓ 2026-12-03 起 keyword-only：位置传参曾把 hook_transition_enabled (bool)
    # 错位进 hook_assignments (str) 槽（12-03 事故：payload 解码失败任务静默不出片）
    hook_assignments: Optional[str] = None,
    # 外部素材接缝转场开关（用户自主控制，默认关）
    hook_transition_enabled: bool = False,
) -> bool:
    """构造 Worker 任务 payload 并发布到 Redis Stream。

    投递前会先 `await db.commit()`：Go slice-worker 消费到消息后会**立刻**按
    task_id 回查 `slice_tasks`（心跳、状态回写、回调鉴权走独立连接）。若本次
    `flush()` 的 pending 行尚未提交，worker 查不到该任务或读到旧状态（Issue #355）。

    Returns:
        是否成功发布
    """
    # 生成源视频的 presigned GET URL（有效期 2 小时）
    # 普通切片源为剧集原始素材（raw-footage 桶）；
    # 成品重新剪辑（output_id）时源为该成品视频（sliced 桶）。
    source_url = None
    if source_file_key:
        source_url = await get_presigned_url(
            source_bucket or settings.MINIO_BUCKET_RAW,
            source_file_key,
            expires_seconds=7200,
            
        )

    # 视频封面：生成 presigned GET URL，Worker 下载后作为视频首帧叠加
    cover_url = None
    if cover_image_key:
        cover_url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            cover_image_key,
            expires_seconds=7200,
            
        )

    # 角标图片：为每个角标生成 presigned GET URL，Worker 下载后供引擎叠加
    badge_items = None
    if badges_config:
        badge_items = []
        for b in badges_config:
            url = await get_presigned_url(
                settings.MINIO_BUCKET_RAW,
                b["file_key"],
                expires_seconds=7200,
                
            )
            if url:
                badge_items.append({
                    "url": url,
                    "position": b.get("position", "top-left"),
                    "width": b.get("width"),
                    "offset": b.get("offset"),
                    "opacity": b.get("opacity"),
                })

    # 钩子视频：文件夹方式（多个）优先，否则回退到单钩子。为每个钩子生成
    # presigned GET URL，Worker 下载后作为片头拼接（[封面][钩子][本体]）。
    hook_urls: list = []
    hook_keys = list(hook_video_keys or [])
    if not hook_keys and hook_video_key:
        hook_keys = [hook_video_key]
    for hk in hook_keys:
        url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            hk,
            expires_seconds=7200,
            
        )
        if url:
            hook_urls.append(url)

    # 片尾视频（2026-11-23）：拼接到每个成品末尾，与钩子独立
    outro_url = None
    if outro_video_key:
        outro_url = await get_presigned_url(
            settings.MINIO_BUCKET_RAW,
            outro_video_key,
            expires_seconds=7200,
            
        )

    # 每次任务生成独立的回调/上传鉴权 Token
    callback_token = secrets.token_hex(16)

    # 判断本任务是否需要字幕烧录能力（ASR 字幕烧录 或 源字幕打码）。
    # 需要字幕能力的任务路由到独立的 slice:tasks:subtitle 流，仅 163 Linux worker
    # （ffmpeg 带 libass）消费；Mac worker 只读 high/normal/low，永不领取，
    # 避免其 ffmpeg 缺 libass 导致字幕烧录失败（退出码 1）。
    def _subtitle_enabled(cfg) -> bool:
        return bool(cfg) and bool(getattr(cfg, "get", lambda k: None)("enabled"))

    needs_subtitle = _subtitle_enabled(subtitle_config) or _subtitle_enabled(subtitle_mask_config)
    # 档位→优先级流映射（方案A）：标准生产→normal / 高清首发→high / 实验测试→low。
    # 字幕任务始终优先走独立 subtitle 流（仅带 libass 的 163 Linux worker 消费）。
    priority = priority or "normal"
    if priority not in ("high", "normal", "low"):
        priority = "normal"
    queue = "subtitle" if needs_subtitle else priority


    # 回调地址使用可配置的基础地址（支持远程 Worker 通过公网/内网访问）
    callback_base = settings.WORKER_CALLBACK_BASE_URL.rstrip("/")
    callback_url = f"{callback_base}/api/slice-tasks/{slice_task.id}/callback"

    # 构造 Worker 任务 payload（匹配 Go Worker 的 SliceTask 结构体）
    task_payload = {
        "task_id": str(slice_task.id),
        "episode_id": str(slice_task.episode_id),
        "priority": queue,
        "mode": slice_task.mode or "fast",
        "required_tags": [],
        "source": {
            "url": source_url or "",
        },
        # 视频封面（可选，Go Worker 下载图片后透传给引擎 --cover）
        "cover": {"url": cover_url or ""} if cover_url else None,
        # 钩子视频列表（可选，Go Worker 下载后透传给引擎 --hook，引擎每个成品按顺序循环取一个）
        "hook": [{"url": u} for u in hook_urls] if hook_urls else None,
        "outro": {"url": outro_url} if outro_url else None,
        # 钩子混搭模式（sequential/random/combine，可选；Worker 透传给引擎 --hook-mix-mode）
        "hook_mix_mode": hook_mix_mode,
        # 钩子混搭输出数量（可选；Worker 透传给引擎 --hook-mix-output-count）
        "hook_mix_output_count": hook_mix_output_count,
        # 钩子拼接位置（head/tail，可选；Worker 透传给引擎 --hook-position）
        "hook_position": hook_position,
        # 钩子显式分配表（真分片二期，可选；Worker 透传给引擎 --hook-assignments）
        "hook_assignments": hook_assignments,
        # 外部素材接缝转场开关（可选；Worker 透传给引擎 --hook-transition）
        "hook_transition_enabled": bool(hook_transition_enabled),
        "cutlist": cutlist,
        "intervals": intervals_content,
        "dedupe_config": dedupe_config or {},
        # 自定义文字水印配置（可选，Go Worker 透传给引擎）
        "watermark": watermark_config,
        # 三期 GPU 加速编码（可选，Go Worker 透传给引擎 --encoder）
        "encoder": encoder,
        # 竖屏转横屏预处理配置（可选，Go Worker 透传给引擎 --vert2horiz）
        "vert2horiz": vert2horiz_config,
        # 图片角标（可选，Go Worker 下载图片后透传给引擎 --badges）
        "badges": badge_items,
        # 角标默认尺寸（px，可选，Go Worker 透传给引擎 --badge-default-width）
        "badge_default_width": badge_default_width or 0,
        # ASR 字幕烧录（可选，Go Worker 把 SRT 写到本地后透传给引擎 --subtitle）
        "subtitle": subtitle_config,
        # 固定文字角标（可选，Go Worker 直接透传给引擎 --text-overlays）
        "text_overlays": text_overlays_config,
        # 源视频字幕打码（可选，Go Worker 透传给引擎 --subtitle-mask）
        "subtitle_mask": subtitle_mask_config,
        # 字幕对齐源字幕打码区域（默认开启，Go Worker 透传给引擎 --subtitle-align-mask）
        "subtitle_align_mask": subtitle_align_mask,
        # 恒定水印/角标打码（可选，Go Worker 透传给引擎 --watermark-mask）
        "watermark_mask": watermark_mask_config,
        # 输出档位（可选，Go Worker 透传给引擎 --output-tier）
        "output_tier": output_tier or "auto",
        "output": {
            "upload_url": f"{callback_base}/api/slice-tasks/{slice_task.id}/upload-url",
            "callback_url": callback_url,
            "output_prefix": _output_prefix(slice_task),
            "callback_token": callback_token,
        },
        "timeout_seconds": settings.SLICE_TASK_TIMEOUT_SECONDS,
        "created_at": utc_iso(datetime.utcnow()),
    }

    # 指定派发：透传目标节点 ID（非空时后端改投节点专属队列 + 唤醒）
    if target_node_id:
        task_payload["target_node_id"] = target_node_id

    # 保存回调 Token 到 Redis（供回调/上传接口鉴权校验）
    await store_task_callback_token(str(slice_task.id), callback_token)

    # ── 投递前显式提交（Issue #355）─────────────────────────────────────────
    # 与 #346 / #354 同一约定：在**业务写路径内、投递之前**提交，使行对被投递方
    # （独立进程/独立连接）可见。注意不可把 get_db() 的 commit() 挪到 yield 之前，
    # 那样响应尚未生成就提交，端点抛异常时无法回滚。
    await db.commit()

    # 发布到 Redis Stream（字幕任务走独立 subtitle 流，仅 163 Linux worker 消费）
    # 指定派发时 target_node_id 非空 → publish_slice_task 改投节点专属队列 + 唤醒
    msg_id = await publish_slice_task(task_payload, queue, target_node_id=target_node_id)
    if not msg_id:
        # 任务行已提交但无人消费：必须显式置为失败并提交，不留「已提交但悬挂」的
        # pending 行（前端会一直显示排队中，且并发闸门把它算作在飞任务）。
        logger.error("Failed to publish slice task %s to Redis Stream", slice_task.id)
        slice_task.status = "failed"
        slice_task.error_message = "发布到 Worker 队列失败，请检查 Redis 连接"
        await db.commit()
        return False

    logger.info(
        "Published slice task %s via %s (msg_id=%s, target_node_id=%s)",
        slice_task.id,
        "direct" if target_node_id else "stream",
        msg_id,
        target_node_id or "",
    )
    return True


async def _dispatch_celery(
    slice_task: SliceTask,
    episode: Episode,
    cutlist: str,
    intervals_content: str,
    source_file_key: Optional[str],
    dedupe_config: Optional[dict],
    video_path: Optional[str],
    watermark_config: Optional[dict] = None,
    encoder: Optional[str] = None,
    vert2horiz_config: Optional[dict] = None,
    badges_config: Optional[list] = None,
    badge_default_width: int = 0,
    source_bucket: str = "",
    subtitle_config: Optional[dict] = None,
    text_overlays_config: Optional[list] = None,
    subtitle_mask_config: Optional[dict] = None,
    watermark_mask_config: Optional[dict] = None,
    subtitle_align_mask: bool = True,
    cover_image_key: Optional[str] = None,
    output_tier: Optional[str] = None,
    hook_video_key: Optional[str] = None,
    hook_video_keys: Optional[List[str]] = None,
    hook_mix_mode: Optional[str] = None,
    hook_mix_output_count: Optional[int] = None,
    hook_position: Optional[str] = None,
    priority: Optional[str] = None,
) -> bool:
    """通过 Celery 队列分发切片任务（回退路径）。"""
    from app.celery.tasks import slice_task as celery_slice_task

    # 与旧版 Celery 路径一致：优先使用本地视频路径
    if video_path:
        source_path = video_path
    elif source_file_key:
        source_path = f"/data/videos/{source_file_key}"
    else:
        source_path = None

    task = celery_slice_task.delay(
        episode_id=str(slice_task.episode_id),
        source_path=source_path,
        cutlist=cutlist,
        intervals=intervals_content,
        mode=slice_task.mode or "fast",
        dedupe_config=dedupe_config,
        task_id=str(slice_task.id),
        source_file_key=source_file_key,
        source_bucket=source_bucket or None,
        watermark_config=watermark_config,
        encoder=encoder,
        vert2horiz_config=vert2horiz_config,
        badges_config=badges_config,
        badge_default_width=badge_default_width,
        subtitle_config=subtitle_config,
        text_overlays_config=text_overlays_config,
        subtitle_mask_config=subtitle_mask_config,
        watermark_mask_config=watermark_mask_config,
        subtitle_align_mask=subtitle_align_mask,
        cover_image_key=cover_image_key,
        output_tier=output_tier or "auto",
        hook_video_key=hook_video_key,
        hook_video_keys=hook_video_keys,
        hook_mix_mode=hook_mix_mode,
        hook_mix_output_count=hook_mix_output_count,
        hook_position=hook_position,
    )
    slice_task.celery_task_id = task.id
    logger.info("Dispatched slice task %s via Celery (celery_task_id=%s)", slice_task.id, task.id)
    return True


async def _dispatch_local(
    slice_task: SliceTask,
    episode: Episode,
    cutlist: str,
    intervals_content: str,
    source_file_key: Optional[str],
    dedupe_config: Optional[dict],
    video_path: Optional[str],
    source_bucket: str = "",
    watermark_config: Optional[dict] = None,
    encoder: Optional[str] = None,
    vert2horiz_config: Optional[dict] = None,
    badges_config: Optional[list] = None,
    badge_default_width: int = 0,
    subtitle_config: Optional[dict] = None,
    text_overlays_config: Optional[list] = None,
    subtitle_mask_config: Optional[dict] = None,
    watermark_mask_config: Optional[dict] = None,
    subtitle_align_mask: bool = True,
    cover_image_key: Optional[str] = None,
    output_tier: Optional[str] = None,
    hook_video_key: Optional[str] = None,
    hook_video_keys: Optional[List[str]] = None,
    hook_mix_mode: Optional[str] = None,
    hook_mix_output_count: Optional[int] = None,
    hook_position: Optional[str] = None,
    priority: Optional[str] = None,
) -> None:
    """单机同步执行切片引擎（SLICE_ENGINE=local）。

    不走 stream / celery 队列：直接在当前进程内 `await` 执行 run_slice_fast / \
    run_slice_scrub，并在成功后复用现有收尾（上传 MinIO + 更新 DB）。
    失败时直接把任务回写为 failed + error_message 并抛出 HTTPException。
    """
    from app.celery.tasks import (
        _ensure_source_video,
        _parse_engine_manifest,
        _save_slice_outputs,
        _fail_slice_task,
    )
    from app.services.slice_service import run_slice_scrub, run_slice_fast
    from app.services.minio_service import upload_file_from_path, download_to_file, ensure_bucket
    from app.utils.helpers import write_temp_file, ensure_dir
    from app.database import async_session_factory

    mode = slice_task.mode or "fast"
    task_id = str(slice_task.id)

    # 创建即置 running：local 同步执行期间，任务对外显示 running 而非 pending。
    # 用独立会话回写并 commit，确保 _save_slice_outputs / _fail_slice_task 等独立会话可见。
    from sqlalchemy import select as _select
    async with async_session_factory() as _sess:
        _row = (await _sess.execute(
            _select(SliceTask).where(SliceTask.id == slice_task.id).with_for_update()
        )).scalar_one_or_none()
        if _row and _row.status in ("pending", "processing"):
            _row.status = "running"
            _row.started_at = datetime.utcnow()
            await _sess.commit()

    downloaded_source_path = None
    output_dir = None
    cutlist_path = None
    intervals_path = None
    finished = False          # 是否已出片（收到取消时决定走收尾还是标记失败）
    output_files = []         # 收尾闭包读取的已上传成果清单

    def _finalize():
        """复用现有收尾：落库 SliceOutput + 推进任务/剧集状态为 completed。

        作为闭包供正常完成路径直接调用；当任务在已出片后收到取消时，
        通过 asyncio.shield(_finalize()) 完成收尾，避免成果丢失。
        """
        async def _do() -> None:
            await _save_slice_outputs(task_id, str(slice_task.episode_id), output_files, mode)
            logger.info(
                "Local slice completed: task=%s episode=%s files=%s",
                task_id, slice_task.episode_id, len(output_files),
            )
        return _do()

    try:
        # 源视频本地化：优先用给定 video_path，否则从 MinIO 下载
        source_path = await _ensure_source_video(
            video_path, source_file_key, source_bucket or None
        )
        if not source_path or not os.path.isfile(source_path):
            raise FileNotFoundError(f"Source video not found: {source_path}")
        downloaded_source_path = source_path

        cutlist_path = write_temp_file(cutlist, suffix=".txt")
        intervals_path = write_temp_file(intervals_content, suffix=".txt")
        output_dir = ensure_dir(f"/tmp/slice_outputs/{slice_task.episode_id}/{task_id}")

        # 图片角标：下载每个角标图片到本地，构造引擎期望的 badge 配置（含 path）
        badge_items = None
        if badges_config:
            badge_items = []
            badge_dir = ensure_dir(f"/tmp/slice_outputs/{slice_task.episode_id}/{task_id}/badges")
            for bi in badges_config:
                fk = bi.get("file_key") or ""
                if not fk:
                    continue
                local = os.path.join(badge_dir, os.path.basename(fk))
                ok = await download_to_file(settings.MINIO_BUCKET_RAW, fk, local)
                if not ok or not os.path.isfile(local):
                    logger.warning("角标图片下载失败，跳过: %s", fk)
                    continue
                item = {"path": local, "position": bi.get("position", "top-left")}
                if bi.get("width"):
                    item["width"] = int(bi["width"])
                if bi.get("offset") is not None:
                    item["offset"] = int(bi["offset"])
                if bi.get("opacity") is not None:
                    item["opacity"] = float(bi["opacity"])
                badge_items.append(item)

        # 视频封面：下载封面图片到本地，作为视频首帧叠加
        cover_path = None
        if cover_image_key:
            cover_local = os.path.join(
                output_dir, f"cover_{os.path.basename(cover_image_key)}"
            )
            ok = await download_to_file(settings.MINIO_BUCKET_RAW, cover_image_key, cover_local)
            if ok and os.path.isfile(cover_local):
                cover_path = cover_local
            else:
                logger.warning("视频封面下载失败，忽略: %s", cover_image_key)

        # 钩子视频：下载到本地，作为片头拼接（[封面][钩子][本体]）。
        # 文件夹方式（多个）优先，否则回退到单钩子；引擎每个成品按顺序循环取一个。
        hook_paths: list = []
        hook_keys = list(hook_video_keys or [])
        if not hook_keys and hook_video_key:
            hook_keys = [hook_video_key]
        for i, hk in enumerate(hook_keys):
            hook_local = os.path.join(
                output_dir, f"hook_{i}_{os.path.basename(hk)}"
            )
            ok = await download_to_file(settings.MINIO_BUCKET_RAW, hk, hook_local)
            if ok and os.path.isfile(hook_local):
                hook_paths.append(hook_local)
            else:
                logger.warning("钩子视频下载失败，忽略: %s", hk)
        hook_path = hook_paths[0] if hook_paths else None

        # 字幕烧录：把 ASR 生成的 SRT 写到本地文件
        subtitle_srt_path = None
        subtitle_font_ratio = None
        subtitle_margin_ratio = None
        subtitle_spacing = None
        subtitle_style = None
        subtitle_color = None
        subtitle_border_color = None
        subtitle_bold = None
        if subtitle_config and subtitle_config.get("enabled"):
            srt_content = subtitle_config.get("srt") or ""
            if srt_content.strip():
                subtitle_srt_path = write_temp_file(srt_content, suffix=".srt")
            fr = subtitle_config.get("font_ratio")
            if isinstance(fr, (int, float)) and fr > 0:
                subtitle_font_ratio = float(fr)
            # 字幕距底边距离（相对高度比例）：默认 1/4 即字幕块中心约在 3/4 屏高处
            mr = subtitle_config.get("margin_ratio")
            if isinstance(mr, (int, float)) and mr > 0:
                subtitle_margin_ratio = float(mr)
            sp = subtitle_config.get("spacing")
            if isinstance(sp, (int, float)):
                subtitle_spacing = int(sp)
            st = subtitle_config.get("style")
            if st:
                subtitle_style = str(st)
            fc = subtitle_config.get("font_color")
            if fc:
                subtitle_color = str(fc)
            bc = subtitle_config.get("border_color")
            if bc:
                subtitle_border_color = str(bc)
            bd = subtitle_config.get("bold")
            if bd is not None:
                subtitle_bold = int(bd)

        # 源字幕打码时间轴 SRT：后端已把内容放进 subtitle_mask_config["srt"]，写本地文件并替换为路径
        if subtitle_mask_config and subtitle_mask_config.get("enabled"):
            mask_srt_content = subtitle_mask_config.get("srt") or ""
            if mask_srt_content.strip():
                mask_srt_path = write_temp_file(mask_srt_content, suffix=".srt")
                subtitle_mask_config["srt"] = mask_srt_path

        if mode == "scrub":
            returncode, stdout, stderr = await run_slice_scrub(
                source_path,
                cutlist_path,
                intervals_path,
                output_dir,
                watermark_config=watermark_config,
                encoder=encoder,
                vert2horiz_config=vert2horiz_config,
                badges_config=badge_items,
                badge_default_width=badge_default_width,
                subtitle_srt_path=subtitle_srt_path,
                subtitle_font_ratio=subtitle_font_ratio,
                subtitle_margin_ratio=subtitle_margin_ratio,
                subtitle_spacing=subtitle_spacing,
                subtitle_style=subtitle_style,
                subtitle_color=subtitle_color,
                subtitle_border_color=subtitle_border_color,
                subtitle_bold=subtitle_bold,
                text_overlays_config=text_overlays_config,
                dedupe_config=dedupe_config,
                subtitle_mask_config=subtitle_mask_config,
                watermark_mask_config=watermark_mask_config,
                subtitle_align_mask=subtitle_align_mask,
                cover_path=cover_path,
                output_tier=output_tier,
                hook_path=hook_path,
                hook_paths=hook_paths,
                hook_mix_mode=hook_mix_mode,
                hook_mix_output_count=hook_mix_output_count,
                hook_position=hook_position,
                task_id=task_id,
            )
        else:
            returncode, stdout, stderr = await run_slice_fast(
                source_path,
                cutlist_path,
                output_dir,
                mode,
                watermark_config=watermark_config,
                encoder=encoder,
                vert2horiz_config=vert2horiz_config,
                badges_config=badge_items,
                badge_default_width=badge_default_width,
                subtitle_srt_path=subtitle_srt_path,
                subtitle_font_ratio=subtitle_font_ratio,
                subtitle_margin_ratio=subtitle_margin_ratio,
                subtitle_spacing=subtitle_spacing,
                subtitle_style=subtitle_style,
                subtitle_color=subtitle_color,
                subtitle_border_color=subtitle_border_color,
                subtitle_bold=subtitle_bold,
                text_overlays_config=text_overlays_config,
                dedupe_config=dedupe_config,
                subtitle_mask_config=subtitle_mask_config,
                watermark_mask_config=watermark_mask_config,
                subtitle_align_mask=subtitle_align_mask,
                cover_path=cover_path,
                output_tier=output_tier,
                hook_path=hook_path,
                hook_paths=hook_paths,
                hook_mix_mode=hook_mix_mode,
                hook_mix_output_count=hook_mix_output_count,
                hook_position=hook_position,
                task_id=task_id,
            )

        if returncode != 0:
            raise RuntimeError(stderr or "Slice script failed")

        await ensure_bucket(settings.MINIO_BUCKET_SLICED)
        manifest = _parse_engine_manifest(stdout, output_dir)
        for entry in manifest:
            file_path = entry["path"]
            if not os.path.isfile(file_path):
                continue
            file_key = f"slices/{slice_task.episode_id}/{task_id}/{entry['name']}"
            ok = await upload_file_from_path(settings.MINIO_BUCKET_SLICED, file_key, file_path)
            if not ok:
                raise RuntimeError(f"Failed to upload slice output to MinIO: {entry['name']}")
            output_files.append({
                "file_key": file_key,
                "file_name": entry["name"],
                "file_size": os.path.getsize(file_path),
                "duration": entry.get("duration"),
            })

        finished = True

        # 复用现有收尾：落库 SliceOutput + 推进任务/剧集状态为 completed
        await _finalize()

    except asyncio.CancelledError:
        # 请求中断兜底：绝不遗留 pending。
        logger.warning("Local slice task cancelled task=%s", task_id)
        if not finished:
            # 未出片：直接标记失败
            try:
                await _fail_slice_task(task_id, "请求中断")
            except Exception:
                logger.exception("取消时 failed 状态回写失败 task=%s", task_id)
        else:
            # 已出片：shield 完成收尾（上传 MinIO + 落库 completed），不因取消而丢失成果
            try:
                await asyncio.shield(_finalize())
            except Exception:
                logger.exception("取消后 shield 收尾失败 task=%s", task_id)
        raise

    except Exception as e:
        logger.error("Local slice task failed task=%s: %s", task_id, e)
        # 失败直接回写 failed + error_message
        try:
            await _fail_slice_task(task_id, str(e))
        except Exception:
            logger.exception("failed 状态回写失败 task=%s", task_id)
        raise HTTPException(status_code=500, detail=f"本地同步切片失败: {e}")
    finally:
        for p in (cutlist_path, intervals_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass
        if output_dir and os.path.isdir(output_dir):
            import shutil
            try:
                shutil.rmtree(output_dir)
            except OSError:
                pass
        if downloaded_source_path and os.path.isfile(downloaded_source_path):
            try:
                os.unlink(downloaded_source_path)
            except OSError:
                pass


async def _verify_worker_token(
    task_id: str,
    x_worker_token: Optional[str],
) -> bool:
    """校验 Worker 回调/上传接口的 Token。"""
    if not x_worker_token:
        return False
    expected = await get_task_callback_token(task_id)
    if not expected:
        return False
    return secrets.compare_digest(expected, x_worker_token)


# ──────────────────────────────────────────────
# 选点结尾优化：静音边界吸附（boundary_refine="silence"）
# ──────────────────────────────────────────────

# 静音检测参数（与 engines/slice.py 的默认值保持一致）
_SILENCE_THRESHOLD_DB = -30.0
_MIN_SILENCE_SECONDS = 0.35
# 边界吸附搜索窗口（秒）：对 end 在 [end-WINDOW, end+WINDOW] 内找最近静音
_REFINE_WINDOW_SECONDS = 1.5


def _detect_silence_points(video_path: str) -> dict:
    """用 ffmpeg silencedetect 检测源视频的静音起点/终点（秒）。

    返回 {"starts": [s1, s2, ...], "ends": [e1, e2, ...]}：
    - starts：静音开始时间戳（上一句讲完、进入停顿）
    - ends：静音结束时间戳（停顿结束、下一句开始）
    失败或无法检测时返回 {"starts": [], "ends": []}（调用方回退为不吸附）。
    """
    import subprocess
    if not video_path or not os.path.isfile(video_path):
        return {"starts": [], "ends": []}
    cmd = [
        "ffmpeg", "-i", video_path,
        "-af", (f"silencedetect=noise={_SILENCE_THRESHOLD_DB}dB:"
                 f"d={_MIN_SILENCE_SECONDS}"),
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3600
        )
    except Exception:
        return {"starts": [], "ends": []}
    if proc.returncode != 0:
        return {"starts": [], "ends": []}
    out = proc.stderr.decode(errors="replace")
    starts: list[float] = []
    ends: list[float] = []
    for line in out.splitlines():
        if "silence_start:" in line:
            try:
                starts.append(float(line.split("silence_start:")[1].strip()))
            except ValueError:
                pass
        elif "silence_end:" in line:
            try:
                ends.append(float(line.split("silence_end:")[1].strip().split()[0]))
            except ValueError:
                pass
    starts.sort()
    ends.sort()
    logger.info(
        "silencedetect 检测到 %d 个静音起点 / %d 个静音终点", len(starts), len(ends)
    )
    return {"starts": starts, "ends": ends}


def _nearest_in_window(points: list[float], target: float, window: float, prefer_after: bool) -> Optional[float]:
    """在 [target-window, target+window] 内找离 target 最近的吸附点。

    prefer_after=True 时优先选 >= target 的点（把结尾略微往后收进自然停顿起点）；
    prefer_after=False 时优先选 <= target 的点（把开头略微往前拉到话语开始）。
    无命中返回 None（保持原值）。
    """
    if not points:
        return None
    lo, hi = target - window, target + window
    candidates = [p for p in points if lo <= p <= hi]
    if not candidates:
        return None
    # 若窗口两侧都有候选，优先取更近的；同距时按 prefer_after 决定方向
    best = min(candidates, key=lambda p: (abs(p - target), 0 if (p >= target) == prefer_after else 1))
    return best


def refine_clip_boundaries(
    clips: List[ClipCandidate],
    video_path: str,
    mode: str = "silence",
) -> int:
    """把每个候选片段的 start/end 吸附到最近的自然停顿（静音）处。

    - end_time：在 [end - WINDOW, end + WINDOW] 内找最近的静音起点（上一句讲完处）并吸附，
      解决“高光之后拖尾”和“句子中间硬切”。
    - start_time：在 [start - WINDOW, start + WINDOW] 内找最近的静音终点（下一句说话开始处）
      并吸附，解决“开头截在半句话”里。

    通过写回 clip.adjusted_end / clip.adjusted_start 生效（generate_cutlist 优先用 adjusted_*）。
    仅在有本地视频且检测到静音时吸附；失败或无损时保持原值。返回发生吸附的 clip 数量。
    """
    if mode != "silence":
        return 0
    points = _detect_silence_points(video_path)
    if not points["starts"] and not points["ends"]:
        logger.info("未检测到静音，跳过边界吸附（保持原边界）")
        return 0
    refined = 0
    for clip in clips:
        if clip is None:
            continue
        start = clip.start_time
        end = clip.end_time
        if start is None or end is None:
            continue
        changed = False
        # end 吸附：往最近的静音起点靠（静音起点 = 上一句讲完）
        new_end = _nearest_in_window(
            points["starts"], end, _REFINE_WINDOW_SECONDS, prefer_after=True
        )
        if new_end is not None and abs(new_end - end) > 0.05:
            clip.adjusted_end = round(new_end, 3)
            changed = True
        # start 吸附：往最近的静音终点靠（静音终点 = 下一句开始）
        new_start = _nearest_in_window(
            points["ends"], start, _REFINE_WINDOW_SECONDS, prefer_after=False
        )
        if new_start is not None and abs(new_start - start) > 0.05:
            clip.adjusted_start = round(new_start, 3)
            changed = True
        if changed:
            refined += 1
            logger.info(
                "边界吸附: clip[%s] start %s->%s, end %s->%s",
                clip.clip_index,
                start, clip.adjusted_start,
                end, clip.adjusted_end,
            )
    return refined
