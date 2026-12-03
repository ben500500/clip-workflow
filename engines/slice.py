#!/usr/bin/env python3
"""ffmpeg-based slice engine for Clip Workflow.

Usage:
  slice.py <source> <cutlist> <output_dir> --mode fast|dedupe|scrub [--intervals FILE] [--watermark JSON]

Cutlist format (per line):  start end name   (HH:MM:SS.mmm times)
Interval format (per line): start end

Prints OUTPUT:<name>:<duration> and PROGRESS:<pct> lines to stdout.
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional

# 允许导入同目录下的竖屏转横屏引擎（vert2horiz_crop.py 依赖 OpenCV）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import vert2horiz_crop
except ImportError:  # pragma: no cover - OpenCV 未安装时动态模式不可用
    vert2horiz_crop = None

# 去重扩展特效（三方向：星星点/小光环 sparkle、mask 加速、人脸跟踪水印）。
# 与 vert2horiz_crop 一样做可选导入，OpenCV/依赖缺失时特效自动禁用，不影响既有链路。
try:
    from dedupe_effects import build_sparkle_filter, build_face_watermark_filter
except ImportError:  # pragma: no cover
    build_sparkle_filter = None
    build_face_watermark_filter = None

# ── sparkle 生产安全开关（与 backend/app/services/variant_service.py 的
#    _SPARKLE_ENABLED 对齐）──
# sparkle 走 ffmpeg geq 全分辨率渲染约 0.5fps，1080p 竖屏 + 多光点会把切片任务
# 拖到超时/进程被杀（2026-08-20 实测 8 个 geq 让 ffmpeg 卡 6.5h+、2 个僵尸进程
# 卡 13h）。生产默认关闭：即使 dedupe_config.manual 传入 sparkle 也被强制忽略。
SPARKLE_ENABLED = False  # 生产默认关闭；True 时 manual.sparkle 生效（测试/受控使用）


# 引擎使用了 PEP 604 联合类型（str | None 等），要求 Python 3.10+。
# 版本检查必须放在任何 def 之前（注解在模块加载时求值，低版本会抛
# "unsupported operand type(s) for |" 的 TypeError，误导排查）。
# 快速失败 + 明确报错，避免在错误版本下运行到一半才炸。
if sys.version_info < (3, 10):
    sys.stderr.write(
        f"[slice.py] 需要 Python 3.10+（当前 {sys.version_info.major}.{sys.version_info.minor}），"
        f"引擎使用了 PEP 604 联合类型（str | None）。\n"
        f"请用 Python 3.10+ 运行（如: SLICE_PYTHON=/usr/local/bin/python3 或调整 worker PATH）。\n"
    )
    sys.exit(1)


# 默认 CPU 资源分配比例（%）：切片时限制 ffmpeg 编码线程数，避免占满整机 CPU
DEFAULT_CPU_PERCENT = 50


# ──────────────────────────────────────────────
# 去重（老电视质感）滤镜链：轻/标准/重 三档
# ──────────────────────────────────────────────
# 去重不是堆得越多越好，而是"空间 + 时域 + 色彩 + 质感"四层组合，
# 让成品与原素材在帧级特征、色彩直方图、时域指纹三个维度同时拉开距离。
# 老电视效果本质是质感层，同时天然改变亮度（扫描线）、噪点结构（颗粒）、色调
# （复古偏色），本身即是一种很「润」的去重手段。
#
# 每档参数：
#   crop      空间层：相对裁切比例（裁掉四周后缩放回原尺寸，改像素对齐/构图）
#   hflip     空间层：是否水平镜像（直接破坏帧哈希）
#   speed     时域层：变速系数（改时长与帧对齐）
#   saturation/gamma/contrast/brightness  色彩层：降饱和 + 复古调色
#   colorbalance / colortemperature       色彩层：复古偏色（暖黄/冷调）
#   noise     质感层：颗粒噪点强度（alls，时域+空域）
#   scanline  质感层：扫描线（drawgrid h 间隔 / 黑条透明度）
#   vignette  质感层：暗角角度
#   roll_band 质感层：滚动暗带强度（0 关闭）
#   jitter    质感层：画面微抖动（0 关闭）
#   sharpen   质感层：锐化/降噪强度（unsharp 亮度锐化量，0 关闭）
#   watermark 质感层：叠加半透明贴纸水印（dict 或 None；见 build_dedupe_watermark）
#
# 手动配置：调用方可传入 manual 覆盖字典（可单独覆盖上述任一字段，
# 不指定时沿用 preset 预设值），实现"所有去重手段均可手动配置"。
DEDUPE_PRESETS = {
    # 画质优先：所有默认档位统一不做镜像（hflip=False），并将明显影响画质的
    # 效果（颗粒噪点 noise / 扫描线 scanline / 复古偏色 colorbalance /
    # 暖冷色温 colortemperature / 暗角 vignette / 滚动暗带 roll_band / 抖动 jitter）
    # 去掉或降到最低值。保留对画面影响小但同样能拉低查重风险的手段：
    # 轻微裁切 crop / 变速 speed / 轻微降饱和 saturation / 轻微亮度与锐化。
    "light": {
        "crop": 0.02,
        "hflip": False,
        "speed": 1.02,
        "saturation": 0.92,
        "hue": 0.0,  # P1 色相旋转（度），0 不旋转；变体生成按配方池随机，普通去重不生效
        "gamma": 1.02,
        "contrast": 1.01,
        "brightness": 0.005,
        "colorbalance": "rs=0:gs=0:bs=0:rm=0:gm=0:bm=0",
        "colortemperature": "temperature=6500",
        "noise": 0,
        "scanline": None,
        "vignette": None,
        "roll_band": 0,
        "jitter": 0,
        "sharpen": 0,
        "watermark": None,
        "audio": None,  # 音频指纹差异化（L3），None 不叠加，仅多版本变体使用
        "sparkle": None,  # 方向一：若隐若现星星点/小光环（dict 或 None，None 关闭）
        "face_watermark": None,  # 方向三：人脸跟踪漂浮淡色水印（dict 或 None，None 关闭）
    },
    "standard": {
        "crop": 0.03,
        "hflip": False,
        "speed": 1.03,
        "saturation": 0.88,
        "hue": 0.0,  # P1 色相旋转（度），0 不旋转；变体生成按配方池随机，普通去重不生效
        "gamma": 1.02,
        "contrast": 1.02,
        "brightness": 0.008,
        "colorbalance": "rs=.02:gs=.01:bs=-.02:rm=.02:gm=.01:bm=-.02",
        "colortemperature": "temperature=6400",
        "noise": 1,
        "scanline": None,
        "vignette": None,
        "roll_band": 0,
        "jitter": 0,
        "sharpen": 0.4,
        "watermark": None,
        "audio": None,  # 音频指纹差异化（L3），None 不叠加，仅多版本变体使用
        "sparkle": None,  # 方向一：若隐若现星星点/小光环（dict 或 None，None 关闭）
        "face_watermark": None,  # 方向三：人脸跟踪漂浮淡色水印（dict 或 None，None 关闭）
    },
    "heavy": {
        "crop": 0.05,
        "hflip": False,
        "speed": 1.05,
        "saturation": 0.84,
        "hue": 0.0,  # P1 色相旋转（度），0 不旋转；变体生成按配方池随机，普通去重不生效
        "gamma": 1.03,
        "contrast": 1.03,
        "brightness": 0.012,
        "colorbalance": "rs=.03:gs=.02:bs=-.03:rm=.03:gm=.02:bm=-.03",
        "colortemperature": "temperature=6300",
        "noise": 2,
        "scanline": None,
        "vignette": None,
        "roll_band": 0,
        "jitter": 0,
        "sharpen": 0.6,
        "watermark": None,
        "audio": None,  # 音频指纹差异化（L3），None 不叠加，仅多版本变体使用
        "sparkle": None,  # 方向一：若隐若现星星点/小光环（dict 或 None，None 关闭）
        "face_watermark": None,  # 方向三：人脸跟踪漂浮淡色水印（dict 或 None，None 关闭）
    },
    # 实测推荐的配方（对原画面影响最小 + 平台查重风险最低），无镜像。
    # 默认配方切为 std_crop_desat（保守裁切降饱和）：裁切 + 变速 + 轻微降饱和，
    #   画面几乎无感，把明显影响画质的噪点/扫描线/偏色/色温/暗角均去掉或降到最低。
    "std_crop_desat": {
        "crop": 0.05,
        "hflip": False,
        "speed": 1.03,
        # 颜色参数按真实短剧素材校准（对齐 de-du b22a8f0）：saturation 从 0.90 收敛到 0.95，
        # 避免与 crop 叠加后 Δsat 超阈、画面发灰变色；colorbalance 保持中性，colortemperature 6500K（不偏冷）。
        "saturation": 0.95,
        "hue": 0.0,  # P1 色相旋转（度），0 不旋转；变体生成按配方池随机，普通去重不生效
        "gamma": 1.02,
        "contrast": 1.02,
        "brightness": 0.008,
        "colorbalance": "rs=0:gs=0:bs=0:rm=0:gm=0:bm=0",
        "colortemperature": "temperature=6500",
        "noise": 0,
        "scanline": None,
        "vignette": None,
        "roll_band": 0,
        "jitter": 0,
        "sharpen": 0.3,
        "watermark": None,
        "audio": None,  # 音频指纹差异化（L3），None 不叠加，仅多版本变体使用
        "sparkle": None,  # 方向一：若隐若现星星点/小光环（dict 或 None，None 关闭）
        "face_watermark": None,  # 方向三：人脸跟踪漂浮淡色水印（dict 或 None，None 关闭）
    },
    # std_retro_scan 复古扫描（第二选择，非默认）：还原老电视扫描线+噪点质感——
    #   复古暖调（偏色+色温5800）+ 噪点 + 扫描线 + 暗角，适合追求复古出片质感的场景。
    #   默认仍是 std_crop_desat（画质优先），本档位保留作为手动选择的第二档。
    "std_retro_scan": {
        "crop": 0.05,
        "hflip": False,
        "speed": 1.04,
        "saturation": 0.85,
        "hue": 0.0,  # P1 色相旋转（度），0 不旋转；变体生成按配方池随机，普通去重不生效
        "gamma": 1.03,
        "contrast": 1.03,
        "brightness": 0.01,
        "colorbalance": "rs=.06:gs=.03:bs=-.06:rm=.06:gm=.03:bm=-.06",
        "colortemperature": "temperature=5800",
        "noise": 7,
        "scanline": {"h": 3, "color": "black@0.10"},
        "vignette": "PI/5",
        "roll_band": 0,
        "jitter": 0,
        "sharpen": 0.4,
        "watermark": None,
        "audio": None,  # 音频指纹差异化（L3），None 不叠加，仅多版本变体使用
        "sparkle": None,  # 方向一：若隐若现星星点/小光环（dict 或 None，None 关闭）
        "face_watermark": None,  # 方向三：人脸跟踪漂浮淡色水印（dict 或 None，None 关闭）
    },
}


def _even(n: int) -> int:
    """把整数收敛为偶数（保证 yuv420p 编码时宽高为偶数）。"""
    n = int(n)
    if n < 2:
        return 2
    return n if n % 2 == 0 else n - 1


# ── drawtext 滤镜可用性检测（watermark / face_watermark 依赖）──
# watermark / face_watermark 依赖 ffmpeg 的 drawtext 滤镜（需 libfreetype/fontconfig
# 编译支持）。若当前 ffmpeg 构建未启用该滤镜（如 Homebrew 默认 build），叠加 drawtext
# 会直接失败导致整个去重任务报错。这里缓存检测结果，不可用时上层自动跳过
# watermark / face_watermark，避免整个去重任务失败（优雅降级，对齐 de-du）。
_DRAWTEXT_SUPPORTED: Optional[bool] = None


def _ffmpeg_has_drawtext() -> bool:
    """检测当前 ffmpeg 是否支持 drawtext 滤镜（结果缓存）。

    通过 `ffmpeg -hide_banner -filters` 输出中是否含 drawtext 判断。
    检测失败 / 找不到 ffmpeg 时保守返回 False（宁可不加水印，不冒险失败）。
    """
    global _DRAWTEXT_SUPPORTED
    if _DRAWTEXT_SUPPORTED is not None:
        return _DRAWTEXT_SUPPORTED
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True, text=True, timeout=15,
        )
        _DRAWTEXT_SUPPORTED = "drawtext" in (r.stdout + r.stderr)
    except Exception:  # noqa: BLE001
        _DRAWTEXT_SUPPORTED = False
    return _DRAWTEXT_SUPPORTED


def drawtext_available() -> bool:
    """对外暴露 drawtext 滤镜可用性（供变体配方生成决定是否启用 watermark）。"""
    return _ffmpeg_has_drawtext()


def _resolve_dedupe_config(cfg: dict) -> dict:
    """解析去重配置，返回合并后的完整参数 dict。

    cfg 支持：
      - preset: "light|standard|heavy"（基础档位）或推荐配方
        "std_crop_desat"（默认/首选，保守裁切降饱和）/ "std_retro_scan"，作为基础档位；
      - manual: 手动覆盖字典，可覆盖四层中任一手段参数（crop/hflip/speed/
        saturation/gamma/contrast/brightness/colorbalance/colortemperature/
        noise/scanline/vignette/roll_band/jitter/sharpen/watermark）。

    未指定 manual 时沿用 preset 预设值，实现"所有去重手段均可手动配置"。
    兼容旧式扁平配置：manual 为空时仍优先读取 cfg 顶层同名字段作为覆盖。
    """
    cfg = cfg or {}
    preset = str(cfg.get("preset") or "std_crop_desat").lower()
    if preset not in DEDUPE_PRESETS:
        preset = "std_crop_desat"
    p = dict(DEDUPE_PRESETS[preset])  # 以预设为基础

    # 手动覆盖字典优先
    manual = cfg.get("manual")
    if not isinstance(manual, dict):
        manual = {}
    # 兼容旧式扁平配置（把顶层同名字段也作为覆盖，manual 优先）
    for key in list(p.keys()):
        if key in cfg and key != "preset":
            manual.setdefault(key, cfg[key])

    # 应用手动覆盖
    for key, val in manual.items():
        if key in p:
            p[key] = val
    return p


def build_dedupe_filter(cfg: dict, width: int = 0, height: int = 0, framerate: str = "", source_path: str = "") -> tuple[str, str, Optional[dict]]:
    """根据去重配置构造 (vf, af) 滤镜链。

    cfg 支持 preset（light/standard/heavy 基础档位，或推荐配方 std_crop_desat/
    std_retro_scan）与 manual（每项手段手动覆盖），
    四层组合：空间（缩放裁切 + 可选镜像）、时域（变速）、色彩（降饱和 + 复古偏色 + 轻微亮度）、
    质感（噪点 / 扫描线 / 暗角 / 滚动暗带 / 画面抖动 / 锐化 / 贴纸水印）。
    默认档位为 std_crop_desat（保守裁切降饱和）：统一不做镜像，明显影响画质的
    噪点/扫描线/复古偏色/色温/暗角/滚动暗带/抖动均去掉或降到最低值。

    width/height 用于在裁切后缩放回原始分辨率（保持输出尺寸一致）；未提供或为 0 时
    仅做相对裁切（轻微改变分辨率，同样有效）。

    framerate：源视频帧率（ffmpeg fps 参数形式，如 '30000/1001'）。变速会压缩视频
    PTS 但不会自动调整帧率，若不在 setpts 后追加 fps 重采样，ffmpeg 会按原帧率重新
    对齐帧并丢帧，使视频实际变速比例偏离 speed，与音频 atempo 产生漂移、音画逐渐
    不同步。传入源帧率并在 setpts 后追加 fps 即可把视频时间轴拉回与音频精确一致。
    未提供/未知时回退为旧行为（不追加 fps）。
    """
    p = _resolve_dedupe_config(cfg or {})

    crop = float(p["crop"])
    speed = float(p["speed"])

    # 空间层：裁切（改构图/像素对齐），有原始分辨率则缩放回原尺寸
    if width > 0 and height > 0:
        cw = _even(width * (1.0 - crop))
        ch = _even(height * (1.0 - crop))
        spatial = f"crop={cw}:{ch},scale={width}:{height}"
    else:
        spatial = f"crop=iw*{1.0 - crop:.4f}:ih*{1.0 - crop:.4f}"
    if p["hflip"]:
        spatial += ",hflip"

    # 时域层：变速（视频 setpts 与音频 atempo 需一一对应）。
    # setpts 只压缩 PTS 不改帧率；变速后需用 fps 按源帧率重采样帧，否则视频实际
    # 变速比例偏离 speed、与音频 atempo 漂移导致音画不同步（见函数 docstring）。
    vf_parts = [spatial, f"setpts=PTS/{speed:.3f}"]
    if speed != 1.0 and framerate:
        vf_parts.append(f"fps={framerate}")
    af = f"atempo={speed:.3f}"

    # 音频层（L3 盲区覆盖）：在 atempo 之后追加音频指纹差异化滤镜。
    # 仅用于多视频号素材去重的变体生成；普通去重模式 manual.audio 为空则不叠加。
    # BGM 模式（audio 为 dict {"mode":"bgm",...}）不叠加 -af 字符串滤镜，改由
    # slice_segment 的双输入 filter_complex 混音（见下方 bgm_audio 第三返回值）。
    audio_cfg = p.get("audio")
    if isinstance(audio_cfg, dict) and audio_cfg.get("mode") == "bgm":
        af_extra = ""
    else:
        af_extra = build_dedupe_audio_filter(audio_cfg)
    if af_extra:
        af = f"{af},{af_extra}"

    # 色彩层：降饱和 + 复古调色 + 轻微亮度
    vf_parts.append(
        f"eq=saturation={p['saturation']}:gamma={p['gamma']}"
        f":contrast={p['contrast']}:brightness={p['brightness']}"
    )
    # 空串（manual 关闭偏色/色温）时不追加空滤镜段，避免 ffmpeg 'No such filter' 报错
    if p.get("colorbalance"):
        vf_parts.append(f"colorbalance={p['colorbalance']}")
    if p.get("colortemperature"):
        vf_parts.append(f"colortemperature={p['colortemperature']}")

    # P1 色相旋转（hue 滤镜）：标准 libavfilter 滤镜，按配方池随机 ±6° 微调色相，
    # 在不动画质的前提下增加画面 pHash 差异（de-du P1 画面差异化加强）。
    # hue 为 0 时不叠加滤镜（普通去重默认 0，无影响）。
    hue_deg = float(p.get("hue") or 0.0)
    if hue_deg != 0.0:
        vf_parts.append(f"hue=H={hue_deg:.1f}")

    # 质感层：颗粒噪点（时域+空域，老电视颗粒感；>0 才叠加，0 不引入颗粒）
    if float(p["noise"] or 0) > 0:
        vf_parts.append(f"noise=alls={p['noise']}:allf=t+u")

    # 质感层：扫描线（每 N px 一条 1px 暗线）
    if p["scanline"]:
        h = p["scanline"]["h"]
        color = p["scanline"]["color"]
        vf_parts.append(f"drawgrid=w=iw:h={h}:t=1:color={color}")

    # 质感层：暗角（老电视边缘压暗）
    if p["vignette"]:
        vf_parts.append(f"vignette=angle={p['vignette']}")

    # 质感层：滚动暗带（上下缓慢滚动的亮度条带，重档开启）
    if p["roll_band"]:
        band = float(p["roll_band"])
        vf_parts.append(f"geq=lum='lum(X,Y)-{band}*sin(2*PI*T*0.4+2*PI*Y/H)'")

    # 质感层：画面微抖动（正弦摆动裁切后缩放回原尺寸，重档开启）
    if p["jitter"]:
        j = float(p["jitter"])
        if width > 0 and height > 0:
            cw = _even(width - 2 * j)
            ch = _even(height - 2 * j)
            vf_parts.append(
                f"crop={cw}:{ch}:x='{j}+{j}*sin(2*PI*t*3)':y='{j}+{j}*cos(2*PI*t*2)'"
                f",scale={width}:{height}"
            )
        else:
            vf_parts.append(
                f"crop=iw-{int(2*j)}:ih-{int(2*j)}"
                f":x='{j}+{j}*sin(2*PI*t*3)':y='{j}+{j}*cos(2*PI*t*2)'"
            )

    # 质感层：锐化/降噪（unsharp，微调画质细节差异；0 关闭）
    sharpen = float(p.get("sharpen") or 0)
    if sharpen > 0:
        vf_parts.append(f"unsharp=5:5:{sharpen:.2f}:5:5:0.0")

    # 质感层：贴纸水印叠加（半透明标识，去重差异化；None 关闭）
    # drawtext 不可用时跳过 watermark（优雅降级，避免整个去重任务因 ffmpeg
    # 不支持 drawtext 而失败；对齐 de-du 的行为）。
    wm = p.get("watermark")
    if wm and _ffmpeg_has_drawtext():
        wm_filter = build_dedupe_watermark(wm, width, height)
        if wm_filter:
            vf_parts.append(wm_filter)

    # ── 扩展特效层（三方向，均默认关闭，可选开启） ──
    # 方向一：若隐若现星星点/小光环（sparkle）。复用 dedupe_effects 生成带正弦
    #   呼吸透明度的光点 sprite 叠加，几乎不可察觉，却在帧级特征上增加差异化。
    # 生产安全：SPARKLE_ENABLED=False 时强制忽略 manual.sparkle（geq 0.5fps 会
    #   把 1080p 切片拖到超时/进程被杀，2026-08-20 实测卡 6.5h+）。
    sparkle = p.get("sparkle")
    if (SPARKLE_ENABLED and isinstance(sparkle, dict) and sparkle.get("enabled")
            and build_sparkle_filter is not None):
        eff_parts = build_sparkle_filter(sparkle, width=width, height=height)
        if eff_parts:
            vf_parts.extend(eff_parts)

    # 方向三：人脸跟踪 + 动态漂浮淡色水印（face_watermark）。
    #   复用 vert2horiz_crop.FaceDetector 算出脸中心轨迹，用 drawtext 跟随漂浮。
    #   drawtext 不可用时跳过（优雅降级，避免整个去重任务失败）。
    face_wm = p.get("face_watermark")
    if (isinstance(face_wm, dict) and face_wm.get("enabled") and source_path
            and build_face_watermark_filter is not None and _ffmpeg_has_drawtext()):
        fw_filter = build_face_watermark_filter(
            face_wm, source_path, width=width, height=height
        )
        if fw_filter:
            vf_parts.append(fw_filter)

    # 过滤空段（个别滤镜手动关闭时可能留下空串），避免 ffmpeg 'No such filter' 报错
    vf_parts = [s for s in vf_parts if s]
    bgm_audio = audio_cfg if (isinstance(audio_cfg, dict) and audio_cfg.get("mode") == "bgm") else None
    return ",".join(vf_parts), af, bgm_audio


def build_dedupe_audio_filter(mode) -> str:
    """构造音频指纹差异化滤镜（L3 盲区覆盖）。

    模式（mode）：
      - None / "" / "none"：不叠加（默认，普通去重保持不变）。
      - "volume"：音量增益（默认 1.28，改变响度分布；此前 1.12 实测音频距离不稳超 0.15）。
      - "eq_mild"：中频 EQ（提升/压低），改变频谱指纹。
      - "eq_strong"：更强 EQ（多频段均衡），频谱指纹差异更明显。
      - "pitch" / "pitch_down"：降调（asetrate+aresample），改音高/节奏指纹。
      - "pitch_up"：升调（asetrate+aresample）。
      - "bandpass"：带通滤波（切除极低/极高），改频谱包络。
      - "bass_boost"：低频增强 + 高频衰减。
      - "vocal_boost"：人声带通增强（350Hz~9kHz 带通 + 1.8kHz 人声带提升）。
    返回空字符串表示不叠加。
    """
    if not mode:
        return ""
    m = str(mode).lower()
    if m in ("none", "null"):
        return ""
    if m == "volume":
        return "volume=1.28"
    if m == "eq_mild":
        return ("equalizer=f=2500:t=q:w=0.8:g=5,equalizer=f=400:t=q:w=0.8:g=-3,"
                "equalizer=f=8000:t=q:w=0.8:g=2")
    if m == "eq_strong":
        return ("equalizer=f=300:t=q:w=0.6:g=7,equalizer=f=1000:t=q:w=0.6:g=-5,"
                "equalizer=f=3500:t=q:w=0.7:g=6,equalizer=f=8000:t=q:w=0.6:g=-4,"
                "equalizer=f=12000:t=q:w=0.6:g=3")
    if m in ("pitch", "pitch_down"):
        # 降调加深（0.90 → 0.85）并叠轻 EQ：安静音轨频谱区分度提升，实测音频距离稳定过 0.15。
        return ("asetrate=44100*0.85,aresample=44100,"
                "equalizer=f=2000:t=q:w=0.8:g=4,equalizer=f=200:t=q:w=0.8:g=-2")
    if m == "pitch_up":
        # 升调对称加深（1.12 → 1.18，与降调 0.85 互为镜像），同样叠轻 EQ 拉开频谱指纹。
        return ("asetrate=44100*1.18,aresample=44100,"
                "equalizer=f=2000:t=q:w=0.8:g=4,equalizer=f=200:t=q:w=0.8:g=-2")
    if m == "bandpass":
        return "highpass=f=150,lowpass=f=8000"
    if m == "bass_boost":
        return ("equalizer=f=120:t=q:w=0.8:g=8,equalizer=f=5000:t=q:w=0.8:g=-4")
    if m == "vocal_boost":
        return ("highpass=f=350,lowpass=f=9000,equalizer=f=1800:t=q:w=0.7:g=7,"
                "equalizer=f=6000:t=q:w=0.7:g=-4")
    return ""


def build_dedupe_watermark(wm: dict, width: int = 0, height: int = 0) -> str:
    """构造去重贴纸水印 filter（drawtext，半透明静态/缓慢漂移标识）。

    与动态文字水印（build_watermark_filter）区别：贴纸水印作为去重手段，
    默认静态固定在角落（避免遮挡内容），可配置透明度/字号/位置；
    仅叠加文字标识，无背景图（如需图片贴纸走 --badges 角标通道）。
    """
    if not isinstance(wm, dict):
        return ""
    text = wm.get("text") or "Clip"
    font_size = int(wm.get("font_size") or 28)
    opacity = float(wm.get("opacity") or 0.25)
    position = (wm.get("position") or "bottom-right").lower()
    drift = bool(wm.get("drift", False))  # 是否缓慢漂移（默认静态）

    opacity = max(0.05, min(0.9, opacity))
    font_size = max(12, min(120, font_size))
    font_opt = _resolve_drawtext_font()

    # 位置 -> x/y 坐标表达式（带 10px 外边距）
    pos_map = {
        "top-left": ("20", "30"),
        "top-right": ("w-tw-20", "30"),
        "top-center": ("(w-tw)/2", "30"),
        "bottom-left": ("20", "h-th-40"),
        "bottom-right": ("w-tw-20", "h-th-40"),
        "bottom-center": ("(w-tw)/2", "h-th-40"),
        "center": ("(w-tw)/2", "(h-th)/2"),
    }
    if position not in pos_map:
        position = "bottom-right"
    x_expr, y_expr = pos_map[position]

    if drift:
        # 缓慢漂移（8px/s），增强时序差异化（\\, 产出字面反斜杠逗号，ffmpeg 滤镜逗号转义）
        x_expr = f"({x_expr})+mod({10}*t\\,{40})-{20}"

    text_esc = text.replace("\\", "\\\\").replace(";", "\\;")
    return (
        f"drawtext={font_opt}:text='{text_esc}':fontcolor=white@{opacity:.2f}"
        f":fontsize={font_size}:x='{x_expr}':y='{y_expr}'"
    )


def _effective_cpu_cores() -> int:
    """容器内按 cgroup 配额取有效核数，宿主机回退 os.cpu_count。

    2026-11-21 性能复评 P1：163 的 slice-worker 已设 cpus:6（cpu.max=600000/100000），
    但 os.cpu_count() 读到宿主 16 核 → x264 13 线程在 6 核 CFS 配额下周期性节流，
    多 5-15% 同步开销并放大帧缓存内存。线程数应按配额算。
    """
    try:  # cgroup v2
        with open("/sys/fs/cgroup/cpu.max", encoding="utf-8") as fh:
            quota, period = fh.read().split()
            if quota != "max" and int(period) > 0:
                return max(1, int(int(quota) / int(period)))
    except Exception:
        pass
    try:  # cgroup v1
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", encoding="utf-8") as fh:
            quota = int(fh.read().strip())
        with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", encoding="utf-8") as fh:
            period = int(fh.read().strip())
        if quota > 0 and period > 0:
            return max(1, quota // period)
    except Exception:
        pass
    return os.cpu_count() or 1


def cpu_threads_for_percent(percent: int) -> int:
    """根据 CPU 分配比例计算 ffmpeg 使用的线程数（至少 1，最多为有效 CPU 核心数）。

    算法：threads = max(1, round(cores * percent / 100))，
    例如 8 核 + 50%% => 4 线程，8 核 + 100%% => 8 线程。
    核数取 _effective_cpu_cores()（容器内按 cgroup 配额，见其注释）。
    """
    if percent <= 0:
        percent = DEFAULT_CPU_PERCENT
    if percent > 100:
        percent = 100
    try:
        cores = _effective_cpu_cores()
    except Exception:
        cores = os.cpu_count() or 1
    n = int(round(cores * percent / 100.0))
    if n < 1:
        n = 1
    if n > cores:
        n = cores
    return n


def parse_time(s: str) -> float:
    parts = s.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def read_cutlist(path: str):
    cuts = []
    if not path or not os.path.isfile(path):
        return cuts
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                cuts.append((parse_time(parts[0]), parse_time(parts[1]), parts[2]))
            except ValueError:
                continue
    return cuts


def read_intervals(path: str):
    intervals = []
    if not path or not os.path.isfile(path):
        return intervals
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                intervals.append((parse_time(parts[0]), parse_time(parts[1])))
            except ValueError:
                continue
    return intervals


def subtract_intervals(cuts, intervals):
    """Remove interval overlaps from each cut.

    Returns segments as (start, end, name, cut_index).
    """
    segments = []
    for idx, (s, e, name) in enumerate(cuts):
        segs = [(s, e)]
        for is_, ie in intervals:
            if is_ >= e or ie <= s:
                continue
            new = []
            for a, b in segs:
                if is_ <= a and ie >= b:
                    continue
                if is_ > a:
                    new.append((a, min(is_, b)))
                if ie < b:
                    new.append((max(ie, a), b))
            segs = new
        for a, b in segs:
            segments.append((a, b, name, idx))
    return segments


def ffprobe_duration(path: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def ffprobe_resolution(path: str) -> tuple[int, int]:
    """探测视频分辨率 (width, height)，失败返回 (0, 0)。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        parts = out.stdout.split()
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 0, 0


def ffprobe_framerate(path: str) -> str:
    """探测源视频帧率（返回 ffmpeg fps 参数形式，如 '30000/1001'），失败返回 ''。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        fr = (out.stdout or "").strip()
        if "/" in fr:
            num, den = fr.split("/", 1)
            try:
                n, d = float(num), float(den)
                if n > 0 and d > 0:
                    return fr
            except ValueError:
                pass
        try:
            val = float(fr)
        except ValueError:
            return ""
        if val <= 0:
            return ""
        return f"{val:.6f}"
    except Exception:
        return ""


def ffprobe_size(path: str) -> tuple[int, int]:
    """读取视频分辨率 (width, height)，失败返回 (0, 0)。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        line = (out.stdout or "").strip().splitlines()
        if line:
            parts = line[0].split(",")
            if len(parts) >= 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
                return int(parts[0].strip()), int(parts[1].strip())
    except Exception:
        pass
    return 0, 0


def _fallback_libx264_args(args, threads):
    """把命令中的硬件编码器（videotoolbox/nvenc）替换为完整的软件 libx264 编码参数。

    不采用"只替换编码器名 + 跳过硬件专属质量参数"的做法——因为：
    - 跳过的 opt+value 里可能残留硬件专属参数（-preset p5 / -cq 23），libx264 不识别会报
      -22 Invalid argument（163 无 GPU 回退后仍失败即源于此）；
    - 只留 `-c:v libx264` 会让 libx264 缺 -preset，参数不完整。

    因此这里重建一组完整的 libx264 参数（-preset veryfast -crf 23），保证回退稳定。

    返回替换后的命令列表；若命令中没有可识别的硬件编码器则返回 None。
    """
    try:
        i = args.index("-c:v")
    except ValueError:
        return None
    enc = args[i + 1]
    hw = ("h264_videotoolbox", "hevc_videotoolbox", "h264_nvenc", "hevc_nvenc")
    if enc not in hw:
        return None
    # 跳过 -c:v <enc> 之后的硬件专属质量参数（opt+value 对），直到遇到下一个独立选项
    #（如 -c:a / -vf / -af）或输出文件。硬件质量选项均带一个值，逐对跳过即可。
    VALUE_OPTS = {"-q:v", "-preset", "-cq", "-crf", "-b:v", "-maxrate", "-bufsize"}
    j = i + 2
    while j < len(args):
        tok = args[j]
        if tok.startswith("-"):
            if tok in VALUE_OPTS:
                j += 2  # 跳过 opt + value
                continue
            break  # 遇到非质量选项（如 -c:a），停止
        j += 1
    # 重建完整的软件 libx264 编码参数（含 -preset），替换整段硬件编码块 [-c:v enc <opts>]，
    # 避免硬件专属参数（-preset p5 / -cq 23）残留或缺 -preset 导致 libx264 报 -22。
    libx264_block = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    return list(args)[:i] + libx264_block + list(args)[j:]


# ---------------------------------------------------------------------------
# 长 ffmpeg 阶段 → worker 心跳（2026-12-01 F171 同类隐患根修）
#
# slice-worker 只认引擎 stdout 的三种前缀行来判断任务还活着
# （slice-worker/task_executor.go parseEngineLine → worker.go emitProgress 刷新
# LastProgress），stuckTaskLoop 按 worker.json 的 stuck_task_minutes（现网 30 分钟）
# 判卡死强杀重投，max_retries=2 耗尽后任务判 failed。
#
# 本文件 run_ffmpeg 的 11 个调用点里有多个「整片级」重编码：角标预叠加到源片
# （5235 附近）、打码/文字叠加、拼接、片尾转码。原来一律 subprocess.run 阻塞等待，
# 期间引擎 stdout 一条心跳都不发——20 分钟级源在 6 核配额上单段就能跑过 30 分钟，
# 与 11-30 竖转横被误杀是同一机制（竖转横侧已由 vert2horiz_crop.run_ffmpeg_with_heartbeat
# 单独修好，这里补上切片主线共用的咽喉）。
#
# 三条实现取舍：
#   1. 进度走 `-progress <临时文件>` 而不是 `pipe:1`：run_ffmpeg 的 stdout 语义
#      完全不变（有朝一日调用方读 proc.stdout 也不会被进度行污染）；
#   2. 只发 STAGE 不发 PROGRESS：数字进度归切片主循环（按分片数，13 处
#      print("PROGRESS:...")）所有，编码段报百分比会让进度条来回跳；
#   3. 只在 out_time 真的前进时发、且按 HB_MIN_INTERVAL_S 节流：定时无条件发等于
#      把 stuckTaskLoop 的防挂起保护废掉（#242 的语义），真卡死必须照样能被杀。
#
# 顺带统一注入 -nostats：ffmpeg 的 stats 行是用 \r 反复刷同一行、整段编码可以一条
# \n 都没有。worker 侧旧版用 bufio.Scanner 读管道，攒够 64KB 抛 ErrTooLong 后
# 静默停止排空 → 管道写满把 ffmpeg 憋停（F171 根因，见 slice-worker/engine_stream.go）。
# 引擎侧不再往管道灌 \r 流，等于对「只更新了引擎、没换 Go 二进制」的节点也自保。
# ---------------------------------------------------------------------------
HB_MIN_INTERVAL_S = 15.0


def _hms(microseconds):
    """微秒 → HH:MM:SS（心跳文案里的 ffmpeg 输出时间点）。"""
    s = int(microseconds) // 1000000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _parse_out_time_us(line):
    """ffmpeg -progress 行 → 输出时间点（微秒）；不是时间点返回 -1。

    三种写法都要认：out_time_us=（微秒整数）、out_time_ms=（历史上同样是微秒，
    不是毫秒）、out_time=00:01:02.034567（秒表串）。整片级 ffmpeg 会打全这三种，
    只认其中一种会导致心跳永远不触发（12-01 首版就栽在只匹配 out_time=）。
    """
    if line.startswith(b"out_time_us=") or line.startswith(b"out_time_ms="):
        try:
            return int(line.split(b"=", 1)[1])
        except (ValueError, IndexError):
            return -1
    if line.startswith(b"out_time="):
        txt = line.split(b"=", 1)[1].decode(errors="replace").strip()
        try:
            h, m, rest = txt.split(":")
            sec, frac = (rest.split(".") + [""])[:2]
            return ((int(h) * 3600 + int(m) * 60 + int(sec)) * 1000000
                    + int((frac + "000000")[:6]))
        except (ValueError, IndexError):
            return -1
    return -1


class StageBeat:
    """节流心跳发报器：调用方只在观察到推进（帧号/采样点前进）时 beat。

    cv2 逐帧检测循环（字幕区域/时间窗/语音窗）共用，语义与
    vert2horiz_crop.Heartbeat 一致，刻意不做定时无条件发。
    """

    def __init__(self, label):
        self.label = label
        self.started = time.time()
        self._last = 0.0

    def beat(self, done=None, total=None, force=False):
        now = time.time()
        if not force and now - self._last < HB_MIN_INTERVAL_S:
            return False
        self._last = now
        el = int(now - self.started)
        seg = f" {done}/{total}" if (done is not None and total) else ""
        print(f"STAGE:{self.label}{seg}（已 {el // 60}分{el % 60:02d}秒）", flush=True)
        return True


class _ProgressFileHeartbeat:
    """后台轮询 ffmpeg -progress 落盘文件，out_time 前进才发 STAGE 心跳。"""

    def __init__(self, path, label):
        self.path = path
        self.label = label
        self.started = time.time()
        self._stop = threading.Event()
        self._thread = None
        self._pos = 0
        self._last_out = -1
        self._last_beat = 0.0

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop.wait(2.0):
            try:
                with open(self.path, "rb") as f:
                    f.seek(self._pos)
                    data = f.read()
            except OSError:
                return
            cut = data.rfind(b"\n")
            if cut < 0:
                continue  # 还没读满一整行，等下轮
            self._pos += cut + 1
            out_us = -1
            for line in data[:cut].split(b"\n"):
                v = _parse_out_time_us(line)
                if v > out_us:
                    out_us = v
            if out_us <= self._last_out:
                continue  # 没推进 → 不发心跳，把真卡死留给看门狗
            self._last_out = out_us
            now = time.time()
            if now - self._last_beat < HB_MIN_INTERVAL_S:
                continue
            self._last_beat = now
            el = int(now - self.started)
            print(
                f"STAGE:{self.label}（out {_hms(out_us)}，"
                f"已 {el // 60}分{el % 60:02d}秒）",
                flush=True,
            )


def _with_progress_file(args, progress_path):
    """给 ffmpeg 命令插入进度输出（全局选项必须紧跟程序名）。

    非 ffmpeg 命令、或调用方自己已经写了 -progress 的，原样返回、不接管心跳。
    """
    if not args or os.path.basename(args[0]) != "ffmpeg" or "-progress" in args:
        return args, False
    opts = ["-nostdin", "-hide_banner", "-nostats", "-progress", progress_path]
    return [args[0]] + opts + list(args[1:]), True


def _run_ffmpeg_with_heartbeat(args, timeout, env, stage_label):
    """subprocess.run（stdout/stderr 照旧 PIPE）+ 进度文件心跳。"""
    with tempfile.TemporaryDirectory(prefix="clip-ffprog-") as tmp_dir:
        path = os.path.join(tmp_dir, "progress.txt")
        run_args, injected = _with_progress_file(args, path)
        hb = _ProgressFileHeartbeat(path, stage_label)
        if injected:
            hb.start()
        try:
            return subprocess.run(run_args, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout, env=env)
        finally:
            hb.stop()


def run_ffmpeg(args, timeout=3600, threads=1, stage_label="FFmpeg 编码中"):
    # 若未显式设置 -threads，则追加（避免并发切片抢占过多 CPU）。
    # 注意：args 以 "ffmpeg" 可执行文件开头，插入必须放在可执行文件之后，
    # 否则 args[0] 变成 "-threads" 会被 subprocess 当作可执行文件
    # （FileNotFoundError: No such file or directory: '-threads'）。
    if "-threads" not in args:
        if args and args[0] == "ffmpeg":
            args = [args[0], "-threads", str(threads)] + list(args[1:])
        else:
            args = ["-threads", str(threads)] + list(args)
    # 2026-11-22 本地实测：Python PEP 538 locale coercion 会向子进程注入
    # LC_CTYPE=C.UTF-8，该环境下 ffmpeg drawtext/libass 渲染中文大面积豆腐
    # （仅个别字正常）；宿主 sh 环境（无 LC_CTYPE）渲染完全正常。
    # 统一剔除 LC_* / LANG，保证 drawtext 与 libass 的字体选择不受 locale 干扰。
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
    proc = _run_ffmpeg_with_heartbeat(args, timeout, env, stage_label)
    if proc.returncode != 0:
        stderr_txt = proc.stderr.decode(errors="replace")
        # 硬件编码器（videotoolbox/nvenc）探测时可得，但运行时可能不可用
        # （设备忙/不支持，报 -12908 等），自动回退软件 libx264 重试一次，
        # 避免字幕打码等滤镜重编码步骤在 Mac 上静默失败（与 burn_subtitle 一致）。
        sw_args = _fallback_libx264_args(args, threads)
        if sw_args is not None:
            print("[FFMPEG] 硬件编码器运行失败，回退软件 libx264 重试", file=sys.stderr)
            proc2 = _run_ffmpeg_with_heartbeat(sw_args, timeout, env,
                                               stage_label + "（软编回退）")
            if proc2.returncode == 0:
                return proc2
            # 回退也失败：合并硬件原命令与回退命令两侧的 stderr，报错信息更清晰
            sw_stderr = proc2.stderr.decode(errors="replace")
            open("/tmp/ffmpeg_err.log","w").write(stderr_txt + "\n\n===回退命令 stderr===\n" + sw_stderr)
            raise RuntimeError(
                "ffmpeg failed (硬件编码器与 libx264 回退均失败)\n"
                f"原命令 stderr: {stderr_txt[-1200:]}\n"
                f"回退命令 stderr: {sw_stderr[-1200:]}"
            )
        import datetime
        open("/tmp/ffmpeg_err.log","w").write(stderr_txt)
        raise RuntimeError("ffmpeg failed: " + stderr_txt[-2000:])
    return proc


def _encoder_runtime_ok(enc: str) -> bool:
    """运行时验证编码器是否真的可用：实际编码 1 帧测试帧。

    仅查 `ffmpeg -encoders` 静态列表不可靠：无 NVIDIA GPU/驱动时 nvenc 仍会被列出，
    但运行时必然失败（-22 Invalid argument）。软件 libx264 无驱动依赖，直接放行。
    测试帧尺寸必须 ≥ NVENC 最小分辨率（Turing 最小 128x128，取 320x240）——
    曾用 64x64 导致有 GPU 时 nvenc 也报 “Frame Dimension less than the minimum
    supported value” 被误判不可用、永远回退 CPU（2026-09-02 40 生产实测）。
    """
    if not enc or enc == "libx264":
        return True
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.1:r=1",
        "-frames:v", "1", "-c:v", enc,
        "-f", "null", "-",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    except Exception:
        return False


def detect_best_encoder(preferred: str | None = None) -> str:
    """探测可用的最佳编码器。

    三期 GPU 加速编码：优先使用硬件编码器（nvenc/hevc_videotoolbox），不可用则回退
    到软件 libx264。

    三重保障，避免无 GPU 机器（163）上 nvenc 探测通过但运行时必失败：
    1. SLICE_ENCODER 环境变量可**强制**指定编码器（如 libx264），部署在无 GPU 机器时直接覆盖探测；
    2. 硬件编码器探测后额外做**运行时编码测试**（实际编码 1 帧），失败即跳过该编码器；
    3. 最终兜底软件 libx264。
    """
    # 1) 配置强制覆盖：SLICE_ENCODER 显式指定时优先采用（需静态存在）
    try:
        probe = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=15,
        )
        encoders = probe.stdout or ""
    except Exception:
        encoders = ""
    force = os.environ.get("SLICE_ENCODER", "").strip()
    if force:
        if force in encoders and _encoder_runtime_ok(force):
            return force
        print(f"[slice.py] SLICE_ENCODER={force} 不可用（未安装或无 GPU/驱动），忽略，继续自动探测", file=sys.stderr)

    # 2) 运行时验证 + 自动探测
    candidates = []
    if preferred:
        candidates.append(preferred)
    candidates += ["hevc_videotoolbox", "h264_videotoolbox", "h264_nvenc", "hevc_nvenc", "libx264"]
    seen = set()
    for enc in candidates:
        if enc in seen:
            continue
        seen.add(enc)
        if enc not in encoders:
            continue
        # 软件编码直接采用；硬件编码需通过运行时编码测试（无 GPU 时跳过，避免运行时必失败）
        if enc == "libx264" or _encoder_runtime_ok(enc):
            return enc
        print(f"[slice.py] 编码器 {enc} 运行时不可用（无 GPU/驱动），跳过", file=sys.stderr)
    return "libx264"


def build_encoder_args(encoder: str, threads: int) -> list[str]:
    """根据编码器构造 ffmpeg 编码参数."""
    if encoder in ("h264_nvenc", "hevc_nvenc"):
        return ["-c:v", encoder, "-preset", "p5", "-cq", "23"]
    if encoder in ("h264_videotoolbox", "hevc_videotoolbox"):
        return ["-c:v", encoder, "-q:v", "65"]
    # 软件编码回退
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", str(threads)]


def slice_segment(src, start, end, out, vf=None, af=None, threads=1, encoder="libx264", copy_if_possible=True,
                  bgm=None, bgm_volume=0.35, duck=True, enc_args_override=None):
    # 越界钳制（2026-11-23 本地实测）：LLM 幻觉出界时间（超出源片时长）经 -c copy
    # 越界切割行为未定义——曾产出 1194s 垃圾成品。end 超源片时长时钳到 EOF。
    try:
        src_dur = ffprobe_duration(src)
        if src_dur and end > src_dur:
            print(f"切割区间越界钳制：end {end:.1f}s → 源片时长 {src_dur:.1f}s", file=sys.stderr)
            end = src_dur
            if start >= end:
                start = max(0.0, end - 1.0)
    except Exception:
        pass
    """切片单段：支持单输入 -af 音频链（原逻辑）与 BGM 双输入 filter_complex 混音。

    bgm：BGM 模式音频 dict {"mode":"bgm","source":<授权BGM绝对路径>,"volume":0.35,"duck":True}
         （配方分配层 recipe.manual.audio 产出，见 PR #319）。传入时走双输入
         filter_complex：把 BGM 源（-i bgm）按 bgm_volume 叠加到本段音频上，
         duck=True 时用 sidechaincompress 让 BGM 在语音响起时自动压低（不压人声）。
    bgm_volume：BGM 母音量（弱背景，默认 0.35）。duck：是否让 BGM 随本段语音侧链闪避。
    向后兼容：bgm 为 None（或非 BGM dict）时完全走原单输入逻辑，零回归。
    """
    bgm_active = isinstance(bgm, dict) and bgm.get("mode") == "bgm" and bgm.get("source")
    # fast 模式且无滤镜/无 BGM 时走流拷贝（-c copy），只切不重编码，速度 10×+；
    # 需要滤镜（去重/水印/竖转横）或 BGM 混音或显式关闭时回退到重编码分支。
    copy_mode = bool(copy_if_possible and not vf and not af and not bgm_active)
    cmd = [
        "ffmpeg", "-y",
        "-threads", str(threads),
        "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", src,
    ]
    if copy_mode:
        # 无滤镜/无 af/无 BGM 快通道：流拷贝（-c copy）只切不重编码，速度 10×+
        cmd += ["-c", "copy", "-movflags", "+faststart"]
    elif bgm_active:
        # 双输入 BGM 混音：第二个输入为 BGM 源（完整文件），filter_complex 内
        # atrim 对齐本段时长并按 bgm_volume 衰减叠加；duck 时用 sidechaincompress
        # 让 BGM 侧链闪避（本段语音响起自动压低），避免压住人声/旁白。
        bgm_src = bgm["source"]
        try:
            vol = float(bgm.get("volume") if bgm.get("volume") is not None else bgm_volume)
        except (TypeError, ValueError):
            vol = float(bgm_volume or 0.35)
        duck_flag = bool(bgm.get("duck", duck))
        dur = max(end - start, 0.001)
        cmd += ["-i", bgm_src]
        # 视频先走原 vf 链（去重 crop/scale、setpts 变速、fps、eq 降饱和、水印等），
        # 与音频混音一起并入同一个 filter_complex，避免用 -map 0:v 丢帧 vf。
        if vf:
            fc = f"[0:v]{vf}[v];"
        else:
            fc = "[0:v]null[v];"
        # 本段音频先走原 af 链（atempo/eq 等），再与 BGM 混音；af 为空时直通。
        if af:
            fc += f"[0:a]{af}[seg0];"
        else:
            fc += "[0:a]anull[seg0];"
        fc += (
            f"[1:a]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"volume={vol:.3f}[bgm0];"
        )
        if duck_flag:
            # sidechaincompress：主输入为 BGM(被压)，侧链为本段语音。
            # 攻击 20ms/释放 250ms，阈值 0.05/比 8，语音响起 BGM 快速让位。
            fc += (
                f"[seg0]asplit=2[seg_v][seg_sc];"
                f"[bgm0][seg_sc]sidechaincompress=threshold=0.05:ratio=8:"
                f"attack=20:release=250[duckbgm];"
                f"[seg_v][duckbgm]amix=inputs=2:duration=first:"
                f"dropout_transition=0,volume=1.0[a]"
            )
        else:
            fc += (
                f"[seg0][bgm0]amix=inputs=2:duration=first:"
                f"dropout_transition=0,volume=1.0[a]"
            )
        cmd += [
            "-filter_complex", fc,
            "-map", "[v]", "-map", "[a]",
        ]
        # BGM 重编码分支与单输入重编码分支保持一致的编码规格：
        # 视频走 encoder/threads 入参，音频统一 aac 128k，避免 ffmpeg 默认编码。
        cmd += build_encoder_args(encoder, threads)
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        if enc_args_override:
            # 钩子/片尾按本体签名编码（编解码/像素格式/音轨参数对齐 → 可流拷贝拼接）
            cmd += list(enc_args_override)
        else:
            cmd += build_encoder_args(encoder, threads)
            cmd += ["-c:a", "aac", "-b:a", "128k"]
        if vf:
            cmd += ["-vf", vf]
        if af:
            cmd += ["-af", af]
    cmd.append(out)
    run_ffmpeg(cmd, timeout=3600, threads=threads)


def _probe_concat_spec(path: str) -> dict:
    """一次 ffprobe 取拼接要用的规格：有无音轨、容器/视频时长、帧率。

    合成一次而不是三次子进程：拼接是每支成品都会走的热口，逐字段各起一次 ffprobe
    在大批量任务上能多出几十秒。
    探不到音轨（ffprobe 失败／整包没流信息）＝按「有音轨」处理，沿用旧行为让 ffmpeg
    自己报错；只有「确实解析出流列表、里面没有 audio」才判无声。反向默认会把有声悄悄
    变成无声——那种产物能播、时长对，只有耳朵听得出，验收里最难发现。
    """
    try:
        raw = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_streams", "-show_format", path],
            capture_output=True, timeout=30,
        ).stdout
        meta = json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001
        meta = {}
    streams = meta.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None) or {}
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = 0.0
    for candidate in ((meta.get("format") or {}).get("duration"), video.get("duration")):
        try:
            value = float(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value > 0:
            duration = value
            break
    video_duration = 0.0
    try:
        value = float(video.get("duration") or 0.0)
        if value > 0:
            video_duration = value
    except (TypeError, ValueError):
        pass
    try:
        num, _, den = (video.get("r_frame_rate") or "").partition("/")
        n, d = float(num), float(den or 1)
        fps = round(n / d, 3) if n > 0 and d > 0 else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {
        "has_audio": (audio is not None) if streams else True,
        "duration": duration,
        "video_duration": video_duration,
        "fps": fps,
    }


def build_concat_filtergraph(specs, tw, th, final_video_filter=None):
    """按各段实测规格生成 concat 滤镜图（纯函数，不起子进程，单测直接喂 dict）。

    返回 `(filter_complex, 要追加的 lavfi 静音输入个数, 给人看的说明)`。

    三条口径：
    1. 几何统一取**首段**尺寸（`tw/th` 由调用方探好传入），段与段混规格时 pad 补齐；
    2. 帧率归一**只在各段帧率真的不一致时**启用——同帧率时加 `fps=` 等于再做一次
       CFR 重采样，会让切片线既有成功产物逐帧变样；混帧率（AI 成片 24/25 ＋ 切片 30）
       不归一则产出 VFR，时长与抽帧都对不齐。目标帧率取首段，与几何同源；
    3. 无音轨的段接一条后面追加的 `anullsrc` 输入（索引 `len(specs)+k`）并按该段
       时长 `atrim`——anullsrc 是无限长 source，不剪住 concat 永不收尾。
    """
    n = len(specs)
    silent_idx = [i for i, s in enumerate(specs) if not s.get("has_audio")]
    fps_list = [float(s.get("fps") or 0.0) for s in specs]
    mixed_fps = len({f for f in fps_list if f > 0}) > 1
    fps_vf = f",fps={fps_list[0]:g}" if (mixed_fps and fps_list and fps_list[0] > 0) else ""
    notes: list[str] = []
    if silent_idx:
        notes.append(f"{len(silent_idx)} 段无音轨，按段时长补静音轨：索引 {silent_idx}")
    if fps_vf:
        notes.append(f"各段帧率不一致 {fps_list}，按首段 {fps_list[0]:g} 归一")
    aformat = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    chains: list[str] = []
    for i in range(n):
        chains.append(
            f"[{i}:v]scale={tw}:{th}:force_original_aspect_ratio=decrease,"
            f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1{fps_vf}[v{i}]"
        )
    silent_pos = {p: n + k for k, p in enumerate(silent_idx)}
    for i in range(n):
        if i in silent_pos:
            dur = float(specs[i].get("duration") or 0.0) or 0.1
            chains.append(
                f"[{silent_pos[i]}:a]atrim=0:{round(max(dur, 0.1), 3)},"
                f"asetpts=PTS-STARTPTS,{aformat}[a{i}]"
            )
        else:
            chains.append(f"[{i}:a]{aformat}[a{i}]")
    concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(n))
    filter_complex = ";".join(chains) + ";" + concat_inputs + f"concat=n={n}:v=1:a=1"
    if final_video_filter:
        # concat 的音轨仍直接输出 [a]；视频先走独立中间标签，避免与最终输出重名。
        filter_complex += f"[vconcat][a];[vconcat]{final_video_filter}[v]"
    else:
        # 未传最终滤镜时保持原有输出字节级形状不变。
        filter_complex += "[v][a]"
    return filter_complex, len(silent_idx), notes


HOOK_SEAM_WIN = 0.5
HOOK_TRANSITION_TIERS = (
    (0.50, ("fadeblack", "fadewhite", "pixelize", "hblur", "distance", "zoomin",
            "circleopen", "circleclose"), (0.35, 0.50)),
    (0.30, ("dissolve", "hblur", "smoothleft", "smoothright", "smoothup", "smoothdown"),
     (0.25, 0.35)),
    (0.00, ("fade", "fadeslow"), (0.15, 0.25)),
)


def _parse_scene_scores(text: str) -> list[float]:
    scores = []
    for line in (text or "").splitlines():
        for key in ("lavfi.scene_score=", "lavfi.scene="):
            if key in line:
                try:
                    scores.append(float(line.split(key, 1)[1].split()[0]))
                except (ValueError, IndexError):
                    pass
    return scores


def _hook_seam_score(left: str, right: str, left_dur: float = 0.0) -> float | None:
    """只探测接缝两侧的低分辨率画面，返回最大 scene 分数。"""
    win = min(HOOK_SEAM_WIN, max(0.1, left_dur / 2.0)) if left_dur > 0 else HOOK_SEAM_WIN
    left_seek = (["-ss", f"{max(0.0, left_dur - win):.6f}"]
                 if left_dur > 0 else ["-sseof", f"-{win:.6f}"])
    graph = (
        "[0:v]scale=160:90:force_original_aspect_ratio=decrease,"
        "pad=160:90:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=15,format=yuv420p[v0];"
        "[1:v]scale=160:90:force_original_aspect_ratio=decrease,"
        "pad=160:90:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=15,format=yuv420p[v1];"
        "[v0][v1]concat=n=2:v=1:a=0,select='gt(scene,0)',metadata=print[out]"
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "info", "-threads", "1",
        *left_seek, "-t", f"{win:.6f}", "-i", left,
        "-t", f"{win:.6f}", "-i", right,
        "-filter_complex", graph, "-map", "[out]", "-an", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    scores = _parse_scene_scores((proc.stdout or "") + "\n" + (proc.stderr or ""))
    return max(scores) if scores else None


def _pick_hook_transition(score: float | None, fps: float) -> dict:
    if score is None:
        duration = round(0.2 * fps) / fps if fps > 0 else 0.2
        return {"transition": random.choice(("fade", "fadeslow")), "duration": duration,
                "scene_score": None}
    for threshold, pool, bounds in HOOK_TRANSITION_TIERS:
        if score >= threshold:
            duration = random.uniform(*bounds)
            if fps > 0:
                duration = round(duration * fps) / fps
            return {"transition": random.choice(pool), "duration": duration,
                    "scene_score": score}
    return {"transition": "fade", "duration": 0.2, "scene_score": score}


def _head_subtitle_lead_offset(applied, head_seam, hook_duration):
    if head_seam is None:
        return 0.0
    transition = next((item for item in applied if item["seam"] == head_seam), None)
    return transition["offset"] if transition else hook_duration


def build_transition_concat_filtergraph(specs, tw, th, plans, fps=None, final_video_filter=None):
    """拼接各段，只在 plans 指定的外部素材接缝使用 xfade/acrossfade。

    final_video_filter 非空时，在转场/硬切全部完成、输出 [vout] 前统一应用。
    """
    n = len(specs)
    fps_values = [float(s.get("fps") or 0.0) for s in specs]
    target_fps = float(fps or next((v for v in fps_values if v > 0), 25.0))
    durations = []
    for spec in specs:
        duration = float(spec.get("video_duration") or spec.get("duration") or 0.0)
        durations.append(round(duration * target_fps) / target_fps if duration > 0 else 0.0)
    silent_idx = [i for i, spec in enumerate(specs) if not spec.get("has_audio")]
    silent_pos = {segment: n + k for k, segment in enumerate(silent_idx)}
    aformat = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    chains = []
    for i, spec in enumerate(specs):
        video_chain = (
            f"[{i}:v]scale={tw}:{th}:force_original_aspect_ratio=decrease,"
            f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={target_fps:g},format=yuv420p"
        )
        if durations[i] > 0:
            video_chain += f",trim=duration={durations[i]:.6f}"
        video_chain += f",setpts=PTS-STARTPTS,settb=AVTB[v{i}]"
        chains.append(video_chain)

        # 音轨跟视频流时长对齐，避免较长的音频把 xfade 偏移推过视频 EOF。
        audio_dur = durations[i] or max(float(spec.get("duration") or 0.0), 0.1)
        audio_src = f"[{silent_pos[i]}:a]" if i in silent_pos else f"[{i}:a]"
        chains.append(
            f"{audio_src}atrim=duration={audio_dur:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=44100,{aformat},apad=whole_dur={audio_dur:.6f},"
            f"atrim=duration={audio_dur:.6f}[a{i}]"
        )

    current_v, current_a = "v0", "a0"
    current_dur = durations[0]
    applied = []
    for i in range(1, n):
        plan = plans.get(i - 1) if plans else None
        td = min(float(plan.get("duration") or 0.0), current_dur, durations[i]) if plan else 0.0
        if plan and current_dur > 0 and durations[i] > 0 and min(current_dur, durations[i]) >= 0.2 and td >= 0.1:
            offset = current_dur - td
            next_v, next_a = f"vx{i}", f"ax{i}"
            chains.append(
                f"[{current_v}][v{i}]xfade=transition={plan['transition']}:"
                f"duration={td:.6f}:offset={offset:.6f}[{next_v}]"
            )
            chains.append(
                f"[{current_a}][a{i}]acrossfade=d={td:.6f}:c1=tri:c2=tri[{next_a}]"
            )
            applied.append({
                "seam": i - 1,
                "transition": plan["transition"],
                "duration": td,
                "offset": offset,
                "scene_score": plan.get("scene_score"),
            })
            current_v, current_a = next_v, next_a
            current_dur = current_dur + durations[i] - td
        else:
            next_v, next_a = f"vc{i}", f"ac{i}"
            chains.append(f"[{current_v}][v{i}]concat=n=2:v=1:a=0[{next_v}]")
            chains.append(f"[{current_a}][a{i}]concat=n=2:v=0:a=1[{next_a}]")
            current_v, current_a = next_v, next_a
            current_dur += durations[i]

    if final_video_filter:
        chains.append(f"[{current_v}]{final_video_filter}[vfinal]")
        chains.append("[vfinal]null[vout]")
    else:
        chains.append(f"[{current_v}]null[vout]")
    chains.append(f"[{current_a}]anull[aout]")
    notes = []
    if silent_idx:
        notes.append(f"{len(silent_idx)} 段无音轨，按段时长补静音轨：索引 {silent_idx}")
    if applied:
        notes.append("外部素材接缝转场：" + "、".join(
            f"{item['seam']}→{item['seam'] + 1} {item['transition']} {item['duration']:.3f}s"
            for item in applied
        ))
    elif plans:
        notes.append("外部素材接缝过短或计划无效，保持硬切")
    return ";".join(chains), len(silent_idx), notes, applied


def _detect_aac_preroll(path: str) -> dict | None:
    """探测 AAC 首包是否带超过一帧的正常 priming 预滚。"""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_packets", "-read_intervals", "%+#1",
             "-show_entries", "stream=codec_name,sample_rate:packet=pts_time:packet_side_data=skip_samples",
             "-of", "json", path],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode != 0:
            return {"status": "unknown", "error": (proc.stderr or "ffprobe failed").strip()}
        meta = json.loads(proc.stdout or "{}")
    except Exception as e:  # noqa: BLE001
        return {"status": "unknown", "error": str(e)}

    streams = meta.get("streams") or []
    if not streams or streams[0].get("codec_name") != "aac":
        return None
    packets = meta.get("packets") or []
    if not packets:
        return {"status": "unknown", "error": "AAC stream has no readable first packet"}
    packet = packets[0]
    try:
        sample_rate = int(streams[0].get("sample_rate") or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    try:
        pts = float(packet.get("pts_time"))
    except (TypeError, ValueError):
        pts = None
    skip_samples = 0
    for side_data in packet.get("side_data_list") or []:
        try:
            skip_samples = int(side_data.get("skip_samples") or 0)
        except (TypeError, ValueError):
            pass
    normal_preroll = 1024.0 / sample_rate if sample_rate > 0 else 0.0
    excessive_skip = skip_samples > 1024
    excessive_pts = pts is not None and pts < -(normal_preroll + 0.005)
    if not (excessive_skip or excessive_pts):
        return None
    return {
        "status": "risk",
        "pts_time": pts,
        "skip_samples": skip_samples,
        "sample_rate": sample_rate,
        "normal_preroll_seconds": round(normal_preroll, 6),
    }


def _valid_text_overlays(text_overlays) -> list:
    """返回带有效固定文字的配置；供融合门控与两条编码路径共用。"""
    return [
        ov for ov in (text_overlays or [])
        if isinstance(ov, dict) and (ov.get("text") or "").strip()
    ]


def concat_segments(parts, out, threads=1, encoder="libx264", copy_if_possible=True,
                    faststart=False, transition_seams=None, text_overlays=None):
    """多段拼一条；transition_seams 中的接缝使用随机 xfade/acrossfade。

    有效固定文字融合进同一次 concat 编码；融合失败时保留原来的硬切 concat +
    apply_text_overlays 两遍路径。返回值始终只描述实际成功的拼接尝试。
    """
    valid_texts = _valid_text_overlays(text_overlays)
    has_text_overlays = bool(valid_texts)
    if len(parts) == 1:
        if has_text_overlays:
            # 单段也必须经过一次文字叠加编码，不能 move 后丢失文字。
            apply_text_overlays(parts[0], out, valid_texts, threads=threads, encoder=encoder)
            return []
        # 单段时无需重新编码（水印/角标已在源片预叠加阶段完成）。
        # ⚠️ move 会**搬走输入文件**：切片线传的是临时 parts，本来就要清理；
        # 调用方若传的是缓存原片/已入库产物，必须自己保证段数 ≥2（素材库适配层
        # 的 MIN_SEGMENTS=2 就是这条护栏，别下调）。
        shutil.move(parts[0], out)
        return []
    seams = sorted({int(s) for s in (transition_seams or []) if 0 <= int(s) < len(parts) - 1})
    # 带转场或带固定文字必须重编码；无外部素材接缝且无文字时保留既有流拷贝快速通道。
    if copy_if_possible and not seams and not has_text_overlays and all(_is_copy_segment(p) for p in parts):
        sigs = [_av_signature(p) for p in parts]
        uniform = bool(sigs) and all(x is not None for x in sigs) and len(set(sigs)) == 1
        if not uniform:
            global _COPY_MISS_LOGGED
            try:
                _COPY_MISS_LOGGED += 1
            except NameError:
                _COPY_MISS_LOGGED = 1
            if _COPY_MISS_LOGGED <= 3:
                print(f"[copy-concat] 签名不一致，回退重编码：{sigs}", file=sys.stderr)
        if uniform:
            preroll_checks = [(i, _detect_aac_preroll(p)) for i, p in enumerate(parts)]
            risks = [(i, result) for i, result in preroll_checks if result and result.get("status") == "risk"]
            unknowns = [(i, result) for i, result in preroll_checks
                        if result and result.get("status") == "unknown"]
            for i, result in risks:
                print(
                    f"[copy-concat] WARNING AAC_PREROLL_RISK out={out} "
                    f"segment={i} part={parts[i]} pts={result['pts_time']}s "
                    f"skip_samples={result['skip_samples']} "
                    f"normal_preroll={result['normal_preroll_seconds']}s "
                    "仍按当前策略流拷贝拼接",
                    file=sys.stderr,
                )
            for i, result in unknowns:
                print(
                    f"[copy-concat] WARNING AAC_PREROLL_CHECK_FAILED out={out} "
                    f"segment={i} part={parts[i]}: {result['error']}",
                    file=sys.stderr,
                )
            try:
                _concat_demuxer(parts, out)
                expect = sum((ffprobe_duration(p) or 0.0) for p in parts)
                got = ffprobe_duration(out) or 0.0
                if expect > 0 and got > 0 and abs(got - expect) <= max(5.0, expect * 0.05):
                    print(
                        f"[copy-concat] 免重编码拼接 {len(parts)} 段（{got:.1f}s，签名一致）",
                        file=sys.stderr,
                    )
                    _stage(f"成品拼接（{len(parts)} 段，流拷贝 {got:.1f}s）")
                    return []
                print(
                    f"[copy-concat] 时长校验不符（期望 {expect:.1f}s 实际 {got:.1f}s），回退重编码",
                    file=sys.stderr,
                )
            except Exception as e:  # noqa: BLE001
                print(f"[copy-concat] 失败回退重编码: {e}", file=sys.stderr)
            try:
                if os.path.exists(out):
                    os.unlink(out)
            except OSError:
                pass
    # 目标几何取首段实际尺寸；首段=本体/已归一化钩子，代表成品主导几何。
    TW, TH = 720, 1280
    try:
        _tw, _th = ffprobe_resolution(parts[0])
        if _tw and _th:
            TW, TH = int(_tw), int(_th)
    except Exception:
        pass
    specs = [_probe_concat_spec(p) for p in parts]

    # 固定文字只构建一次，同一滤镜同时用于转场图和硬切图。ASS 文件由本函数
    # 持有并在所有成功/失败出口清理，不能把临时文件生命周期泄漏给 ffmpeg。
    fused_video_filter = ""
    fused_ass_path = None
    if has_text_overlays:
        try:
            fd, fused_ass_path = tempfile.mkstemp(
                prefix=".text-overlays-", suffix=".ass",
                dir=os.path.dirname(os.path.abspath(out)),
            )
            os.close(fd)
            fused_video_filter = _build_text_overlays_video_filter(
                valid_texts, TW, TH, fused_ass_path,
            )
        except Exception as e:  # noqa: BLE001
            print(f"[text-overlay] 固定文字滤镜构建失败，转两遍回退: {e}", file=sys.stderr)
            fused_video_filter = ""
        if not fused_video_filter:
            print("[text-overlay] 无法融合固定文字，转两遍回退", file=sys.stderr)

    def build_hardcut_graph(final_filter=None):
        if seams:
            return build_transition_concat_filtergraph(
                specs, TW, TH, {}, final_video_filter=final_filter,
            )
        graph, silent, notes = build_concat_filtergraph(
            specs, TW, TH, final_video_filter=final_filter,
        )
        return graph, silent, notes, []

    try:
        plans = {}
        applied = []
        # 文字滤镜构建失败时不再尝试转场，直接走最终硬切两遍回退。
        if seams and (not has_text_overlays or fused_video_filter):
            for seam in seams:
                score = _hook_seam_score(parts[seam], parts[seam + 1], specs[seam].get("duration") or 0.0)
                plans[seam] = _pick_hook_transition(score, specs[seam].get("fps") or 0.0)
            filter_complex, silent_inputs, notes, applied = build_transition_concat_filtergraph(
                specs, TW, TH, plans, final_video_filter=fused_video_filter or None,
            )
        else:
            filter_complex, silent_inputs, notes, applied = build_hardcut_graph(
                fused_video_filter or None,
            )
        for note in notes:
            print(f"[concat] {note}", file=sys.stderr)
        for item in applied:
            print(
                f"[transition] seam={item['seam']} left={parts[item['seam']]} "
                f"right={parts[item['seam'] + 1]} effect={item['transition']} "
                f"duration={item['duration']:.3f}s scene={item['scene_score']}",
                file=sys.stderr,
            )

        def build_command(graph, silent_count, transition_graph):
            cmd = ["ffmpeg", "-y", "-threads", str(threads)]
            for part in parts:
                cmd += ["-i", part]
            for _ in range(silent_count):
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            cmd += [
                "-filter_complex", graph,
                "-map", "[vout]" if transition_graph else "[v]",
                "-map", "[aout]" if transition_graph else "[a]",
            ]
            cmd += build_encoder_args(encoder, threads)
            cmd += ["-c:a", "aac", "-b:a", "128k"]
            if transition_graph:
                cmd += ["-ar", "44100", "-ac", "2"]
            if faststart:
                cmd += ["-movflags", "+faststart"]
            cmd.append(out)
            return cmd

        # 每项末尾标记是否需要在硬切 concat 成功后单独叠加文字。
        attempts = [(
            filter_complex, silent_inputs, bool(seams),
            f"成品拼接重编码（{len(parts)} 段，{len(applied)} 处转场）" if seams
            else f"成品拼接重编码（{len(parts)} 段）",
            applied, has_text_overlays and not fused_video_filter,
        )]
        if has_text_overlays and fused_video_filter:
            if seams:
                fallback_graph, fallback_silent, fallback_notes, _ = build_hardcut_graph(fused_video_filter)
                for note in fallback_notes:
                    print(f"[concat-fallback] {note}", file=sys.stderr)
                # 先尝试带文字的硬切融合；仍失败才进入原来的两遍路径。
                attempts.append((fallback_graph, fallback_silent, True,
                                 f"成品拼接重编码（{len(parts)} 段）", [], False))
            final_graph, final_silent, _, _ = build_hardcut_graph()
            attempts.append((final_graph, final_silent, bool(seams),
                             f"成品拼接重编码（{len(parts)} 段）", [], True))
        elif seams:
            fallback_graph, fallback_silent, fallback_notes, _ = build_hardcut_graph()
            for note in fallback_notes:
                print(f"[concat-fallback] {note}", file=sys.stderr)
            # 有文字时重试仍必须走 separate-text；绝不能把无文字 concat
            # 当成成功终态。无文字场景保持原来的硬切重试行为。
            attempts.append((fallback_graph, fallback_silent, True,
                             f"成品拼接重编码（{len(parts)} 段）", [], has_text_overlays))

        for attempt_no, (graph, silent_count, transition_graph, stage_text,
                         attempt_applied, needs_separate_text) in enumerate(attempts, 1):
            cmd = build_command(graph, silent_count, transition_graph)
            _stage(stage_text)
            # 角标由源片预叠加阶段统一完成；成品级 apply_badges 仅兜底。
            print(f"[SLICE-DEBUG] concat cmd: filter_complex={graph[:500]}", file=sys.stderr)
            print(f"[SLICE-DEBUG] concat parts: {parts}", file=sys.stderr)
            try:
                run_ffmpeg(cmd, threads=threads)
            except Exception as e:  # noqa: BLE001
                if attempt_no >= len(attempts):
                    raise
                if has_text_overlays and attempts[attempt_no][5]:
                    print(f"[text-overlay] 融合渲染失败，硬切后单独叠加文字: {e}", file=sys.stderr)
                elif has_text_overlays:
                    print(f"[text-overlay] 转场融合渲染失败，降级硬切融合拼接: {e}", file=sys.stderr)
                else:
                    print(f"[transition] 接缝转场渲染失败，降级硬切拼接: {e}", file=sys.stderr)
                try:
                    if os.path.exists(out):
                        os.unlink(out)
                except OSError:
                    pass
                continue

            if needs_separate_text:
                text_out = out + ".textov.mp4"
                try:
                    apply_text_overlays(out, text_out, valid_texts,
                                        threads=threads, encoder=encoder)
                    os.replace(text_out, out)
                finally:
                    try:
                        if os.path.exists(text_out):
                            os.unlink(text_out)
                    except OSError:
                        pass
            return attempt_applied
    finally:
        if fused_ass_path:
            try:
                os.unlink(fused_ass_path)
            except OSError:
                pass


def _stage(msg: str) -> None:
    """细粒度进度文案（worker 解析 STAGE 行 → 前端进度条下实时展示）。"""
    print(f"STAGE:{msg}", flush=True)


def _av_signature(path: str):
    """探测 AV 参数签名（用于判断多段能否 concat demuxer 流拷贝拼接）。

    返回 (vcodec, w, h, pix_fmt, sar, fps_round, (acodec, sample_rate, channels))；
    任一探测失败返回 None。fps 取整比较（30 vs 30000/1001 视为相同）。
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height,pix_fmt,sample_aspect_ratio,r_frame_rate,sample_rate,channels",
             "-of", "json", path],
            capture_output=True, timeout=30,
        ).stdout
        meta = json.loads(out or b"{}")
        streams = meta.get("streams") or []
        v = next((x for x in streams if x.get("codec_type") == "video"), None)
        a = next((x for x in streams if x.get("codec_type") == "audio"), None)
        if not v:
            return None
        try:
            num, _, den = (v.get("r_frame_rate") or "0/1").partition("/")
            fps = round(float(num) / float(den or 1))
        except (ValueError, ZeroDivisionError):
            fps = 0
        sar_raw = v.get("sample_aspect_ratio") or "1:1"
        if sar_raw in ("0:1", "N/A"):
            sar_raw = "1:1"
        try:
            sn, _, sd = sar_raw.partition(":")
            sar = round(float(sn) / float(sd or 1), 2)
        except (ValueError, ZeroDivisionError):
            sar = 1.0
        audio = (a.get("codec_name"), int(a.get("sample_rate") or 0), int(a.get("channels") or 0)) if a else None
        return (v.get("codec_name"), int(v.get("width") or 0), int(v.get("height") or 0),
                v.get("pix_fmt"), sar, fps, audio)
    except Exception:
        return None


def _build_match_encoder_args(sig, encoder: str, threads: int):
    """按本体签名构造钩子/片尾的编码参数，使其 concat 可与本体流拷贝拼接。

    源编码非 h264/hevc（如 mpeg4/av1）时无法用 libx264/5 对齐 → 返回 None
    （调用方回退 filter_complex 重编码，行为与旧版一致）。
    """
    if not sig:
        return None
    vcodec, _w, _h, pix_fmt, _sar, _fps, audio = sig
    if vcodec == "h264":
        args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", str(threads)]
    elif vcodec == "hevc":
        # 12-02 必修：repeat-headers=1。钩子/片尾由 libx265 重编，而本体是源片
        # 流拷贝（vendor 编码），两者 SPS/PPS 参数集不同。mp4 只能写一份 hvcC
        # （取首段），若钩子不带带内参数集，播放器读到接缝处仍按本体的 SPS 解
        # 钩子 slice → "Duplicate POC in a sequence / Invalid number of merging
        # MVP candidates" 类错误后整段停播（08f8d7af 实例：10.43s 停住，ffmpeg
        # 6.1/7.1/9.0 + VideoToolbox 全挂；加 repeat-headers 后同结构 A/B 全解码，
        # 614/614 帧）。h264 的 libx264
        # 默认每次 IDR 都带带内 SPS/PPS，所以历史 h264 任务没踩到；x265 默认不带。
        args = ["-c:v", "libx265", "-preset", "veryfast", "-crf", "20", "-threads", str(threads),
                "-x265-params", "log-level=error:repeat-headers=1"]
    else:
        return None
    if pix_fmt:
        args += ["-pix_fmt", pix_fmt]
    if audio:
        acodec, sr, ch = audio
        if acodec == "aac":
            args += ["-c:a", "aac", "-ar", str(sr or 44100), "-ac", str(ch or 2), "-b:a", "128k"]
        else:
            # 源音轨非 aac（如 mp3）：钩子也编 aac 会音轨编码不一致 → 放弃对齐
            return None
    else:
        args += ["-an"]
    return args


def _is_copy_segment(path: str) -> bool:
    """粗略判断片段是否为流拷贝产出（封装格式 mp4 即可；copy 片段编码/时基一致）。"""
    try:
        return os.path.getsize(path) > 0 and path.lower().endswith(".mp4")
    except OSError:
        return False


def _concat_demuxer(parts, out):
    """用 ffmpeg concat demuxer + -c copy 免重编码拼接多段。"""
    list_file = out + ".concat.txt"
    with open(list_file, "w") as f:
        for p in parts:
            # ffmpeg concat demuxer：单引号内用 '\'' 转义内嵌单引号，路径含引号也能安全解析
            escaped = p.replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")
    try:
        cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", "-movflags", "+faststart", out]
        run_ffmpeg(cmd, timeout=3600)
    finally:
        try:
            os.unlink(list_file)
        except OSError:
            pass


def safe_name(name: str) -> str:
    name = os.path.basename(name)
    if not name.endswith(".mp4"):
        name += ".mp4"
    return name


# 角标位置到 overlay x/y 坐标表达式的映射
# 位置以视频宽高为基准（W/H），角标宽高以 scale 后的 overlay 图为准（w/h）
# {O} 为角标到视频边缘的偏移量占位符，运行时会替换为具体像素值（默认 10）
BADGE_POSITIONS = {
    # 左上 / 中上 / 右上 / 最左侧(中左) / 左下 / 中下 / 右下
    "top-left":      ("{O}", "{O}"),
    "top-center":    ("(W-w)/2", "{O}"),
    "top-right":     ("W-w-{O}", "{O}"),
    "left":          ("{O}", "(H-h)/2"),
    "bottom-left":   ("{O}", "H-h-{O}"),
    "bottom-center": ("(W-w)/2", "H-h-{O}"),
    "bottom-right":  ("W-w-{O}", "H-h-{O}"),
}

# 角标默认偏移量（px，未指定时使用）
BADGE_DEFAULT_OFFSET = 10
# 角标默认宽度（px，未指定且未设置宽度时使用；0 表示保持原图尺寸）
BADGE_DEFAULT_WIDTH = 0
# 角标默认透明度（0~1，未指定时使用）
BADGE_DEFAULT_OPACITY = 1.0


def _badge_scale_and_opacity(badge: dict, default_width: int) -> str:
    """构造单个角标的 scale + 透明度 filter 链。

    默认尺寸：优先使用角标自身 width；否则回退到调用方传入的 default_width；
    再否则保持原图尺寸。透明度通过 colorchannelmixer 的 aa（alpha）通道实现。
    """
    try:
        width = int(badge.get("width") or 0)
    except (TypeError, ValueError):
        width = 0
    if width <= 0:
        width = int(default_width or 0)
    scale = f"scale={width}:-1" if width > 0 else "null"

    try:
        opacity = float(badge.get("opacity") or BADGE_DEFAULT_OPACITY)
    except (TypeError, ValueError):
        opacity = BADGE_DEFAULT_OPACITY
    opacity = min(1.0, max(0.0, opacity))

    chain = scale
    if opacity < 1.0:
        # rgba 保证有 alpha 通道后再调节透明度
        chain += f",format=rgba,colorchannelmixer=aa={opacity:.3f}"
    else:
        chain += ",format=rgba"
    return chain


def build_badges_overlay_args(
    badges: list,
    threads: int,
    encoder: str,
    default_width: int = BADGE_DEFAULT_WIDTH,
) -> list[str]:
    """构造在成品视频上叠加多角标的 ffmpeg 命令参数（-filter_complex 多输入）。

    返回完整的 ffmpeg 参数（含 -y、主视频输入、各角标 -i、filter_complex、
    overlay 叠加、编码输出到 -o）。调用方只需追加输出路径。
    角标全程叠加在视频指定位置上（不随时间消失），支持多角标。

    每个角标支持：position（六角位置）、width（宽度，px）、offset（到边缘偏移，px）、
    opacity（透明度 0~1）。default_width 为所有角标的默认宽度（角标未单独设 width 时生效）。
    """
    # 校验角标图片存在
    valid = []
    for badge in badges:
        path = badge.get("path") or ""
        if path and os.path.isfile(path):
            valid.append(badge)
    if not valid:
        return []

    # 构造 filter_complex
    parts = []
    num = len(valid)
    for i, badge in enumerate(valid):
        position = (badge.get("position") or "top-left").lower()
        if position not in BADGE_POSITIONS:
            position = "top-left"
        chain = _badge_scale_and_opacity(badge, default_width)
        parts.append(f"[{i + 1}:v]{chain}[badge{i}]")

    current = "[0:v]"
    for i in range(num):
        position = (valid[i].get("position") or "top-left").lower()
        if position not in BADGE_POSITIONS:
            position = "top-left"
        x_template, y_template = BADGE_POSITIONS[position]
        raw_offset = valid[i].get("offset")
        try:
            offset = BADGE_DEFAULT_OFFSET if raw_offset is None else int(raw_offset)
        except (TypeError, ValueError):
            offset = BADGE_DEFAULT_OFFSET
        offset = max(0, offset)
        x_expr = x_template.replace("{O}", str(offset))
        y_expr = y_template.replace("{O}", str(offset))
        out_label = f"[vout{i}]" if i < num - 1 else "[vout]"
        current = f"{current}[badge{i}]overlay=x={x_expr}:y={y_expr}:shortest=0{out_label}"
    parts.append(current)
    filter_complex = ";".join(parts)

    # 返回 ["-i", badge1, "-i", badge2, ..., "-filter_complex", fc, "-map", "[vout]", 编码参数]
    # 调用方在开头追加 -i <主视频>
    args = []
    for badge in valid:
        args += ["-i", badge["path"]]
    args += [
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-map", "0:a?",
        "-c:a", "aac", "-b:a", "128k",
    ]
    args += build_encoder_args(encoder, threads)
    return args


def apply_badges(src, out, badges, threads=1, encoder="libx264", default_width: int = BADGE_DEFAULT_WIDTH):
    """对成品视频执行一次角标 overlay 叠加，产出新文件。"""
    badge_args = build_badges_overlay_args(badges, threads, encoder, default_width=default_width)
    if not badge_args:
        # 无有效角标，直接复制
        shutil.copy(src, out)
        return
    cmd = ["ffmpeg", "-y", "-threads", str(threads), "-i", src] + badge_args + [out]
    run_ffmpeg(cmd, timeout=3600, threads=threads)


def prebadge_asset_paths(paths, badges, threads, encoder,
                         default_width: int = BADGE_DEFAULT_WIDTH):
    """把角标一次性叠加到每个外部素材（钩子/片尾），返回替换后的路径列表。

    与源片预叠加同理：源片预叠加只覆盖本体段，钩子/片尾是独立素材，若不单独
    预叠，成品里这些段会缺角标（旧成品级 apply_badges 是整条成品覆盖的）。
    每个素材只编码一次、所有成品复用；后续钩子/片尾归一化仍会按本体签名重编码，
    不影响 concat 流拷贝快速通道。单个素材编码失败时保留原路径（该段无角标）。
    """
    out = []
    for p in paths:
        if not (p and os.path.isfile(p)):
            out.append(p)
            continue
        badge_args = build_badges_overlay_args(badges, threads, encoder,
                                               default_width=default_width)
        if not badge_args:
            out.append(p)
            continue
        badged = os.path.join(os.path.dirname(os.path.abspath(p)),
                              "badged_" + os.path.basename(p))
        try:
            cmd = ["ffmpeg", "-y", "-threads", str(threads),
                   "-i", p] + badge_args + [badged]
            run_ffmpeg(cmd, timeout=3600, threads=threads)
            if os.path.isfile(badged) and os.path.getsize(badged) > 0:
                out.append(badged)
                print(f"角标预叠加(素材): {os.path.basename(p)}", file=sys.stderr)
                continue
        except Exception as e:  # noqa: BLE001
            print(f"角标预叠加(素材)失败，保留原始素材: {os.path.basename(p)}: {e}",
                  file=sys.stderr)
        out.append(p)
    return out


# ──────────────────────────────────────────────
# 固定文字叠加（角标文字版：最左侧 / 左下角 / 右上角）
# ──────────────────────────────────────────────

# 固定文字位置到 drawtext x/y 坐标表达式的映射。
# 坐标以输出视频宽高为基准（w/h 为视频宽高，tw/th 为文本块宽高）。
# {O} 为文字到视频边缘的偏移量占位符，运行时会替换为具体像素值（默认 10）。
# "left" 为最左侧（画面左侧垂直居中，竖排文字）。
TEXT_OVERLAY_POSITIONS = {
    "top-left":     ("{O}", "{O}"),
    "top-center":   ("(w-tw)/2", "{O}"),
    "top-right":    ("w-tw-{O}", "{O}"),
    "left":         ("{O}", "(h-th)/2"),
    "bottom-left":  ("{O}", "h-th-{O}"),
    "bottom-center":("(w-tw)/2", "h-th-{O}"),
    "bottom-right": ("w-tw-{O}", "h-th-{O}"),
}

# 固定文字默认偏移量（px）
TEXT_OVERLAY_DEFAULT_OFFSET = 10
# 固定文字默认字号（px）
TEXT_OVERLAY_DEFAULT_FONT_SIZE = 36
# 固定文字默认颜色（CSS 十六进制，白字）
TEXT_OVERLAY_DEFAULT_COLOR = "#FFFFFF"
# 固定文字默认描边颜色（深色描边，保证任意背景下清晰）
TEXT_OVERLAY_DEFAULT_BORDER_COLOR = "#000000"


# 中文字体候选（容器内通常装有 font-noto-cjk / wqy 等）
# 注意：这里只放单字体文件（.ttf/.otf）。Noto CJK / wqy-zenhei 的 .ttc 是字体集合，drawtext
# 用 fontfile 引用时会默认加载集合里第一个子字体（往往是 JP 日文字形），导致简体字（如"门"）
# 渲染成日式/异常字形，因此 .ttc 一律不放进来、统一走下方 fontconfig 的 font= 精确匹配。
_TEXT_SINGLE_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttf",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
# 仅当没有任何单字体文件时才考虑 ttc 集合（配合 fontconfig FontName 精确匹配简体中文）
_TEXT_TTC_CANDIDATES = [
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto/NotoSansCJK-Regular.ttc",
]

# macOS 节点（Apple Silicon Mac 做切片节点）通常没有 Noto/fontconfig 命中：这些 .ttc 的
# **首个子字体**本身就是简体中文字面（fc-scan 实测：Hiragino Sans GB W3 / Songti SC /
# PingFang SC），可直接 fontfile= 加载，不会像 Noto CJK ttc 那样默认取到日文字形。
# Linux 机器上不存在这些路径 ⇒ 对 163/112 行为零影响。
_MACOS_SC_TTC_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
]

# 用 fc-match 动态解析 Noto Sans CJK SC 真实路径，避免依赖写死的发行版路径（Debian/Alpine 布局不同）。
_FCMATCH_CMD = "fc-match"
# 提取出的 SC 单字体缓存（避免每次调用都重复解析/提取）
_SC_FONTFILE_CACHE = {"path": None}


# 只有当 fc-match 解析到的 family 命中这些 CJK 简体中文字体时才可信。
# 关键：fc-match 找不到目标字体时不会报错/返回空，而是回退到“最接近”的字体
# （如 DejaVu / Droid），此时返回的 file 路径虽存在但**不是**简体中文字体——
# 直接用它 fontfile= 会导致“门”等简体字渲染成异常/缺字字形。
# 所以必须同时校验 family 名称，命中 CJK SC 才信任其 file 路径。
_SC_FAMILY_HINTS = (
    "noto sans cjk sc",
    "noto sans cjk",          # 含 SC 子字体的大集合
    "source han sans sc",
    "source han serif sc",
    "wenquanyi",               # 文泉驿（含简中）
    "wqy",
    "cjk",
    # 注意：不带 Droid Sans Fallback——实测其“门”(U+95E8) 为异常/次选字形，
    # 不可信任，避免再次把“门”渲染错。
)


def _fc_match_sc_font() -> str:
    """用 fontconfig 的 fc-match 动态解析 "Noto Sans CJK SC" 的真实字体路径。

    自适应 Debian/Alpine 等不同发行版，返回匹配字体的绝对路径；无 fc-match、
    匹配失败、或解析到的 family **不是 CJK 简体中文字体**时返回空串。
    通过缓存避免重复调用外部进程。

    核心防护：fc-match 找不到目标字体时会回退到任意“最接近”字体（如 DejaVu），
    其 file 路径存在但渲染不了简体中文，直接使用会导致“门”字异常。因此这里
    额外校验 family 名称，只信任命中 CJK 简体中文字体的结果。
    """
    if _SC_FONTFILE_CACHE["path"] is not None:
        return _SC_FONTFILE_CACHE["path"]
    try:
        # 一次拿回 file 与 family，family 用于校验是否真的是简体中文字体
        proc = subprocess.run(
            [_FCMATCH_CMD, "-f", "%{file}\t%{family}\n", "Noto Sans CJK SC"],
            capture_output=True, text=True, timeout=5,
        )
        line = (proc.stdout or "").strip().splitlines()
        if not line:
            _SC_FONTFILE_CACHE["path"] = ""
            return ""
        parts = line[0].split("\t")
        file_path = parts[0].strip() if parts else ""
        family = (parts[1] if len(parts) > 1 else "").lower()
        if file_path and os.path.isfile(file_path) and any(h in family for h in _SC_FAMILY_HINTS):
            _SC_FONTFILE_CACHE["path"] = file_path
            return file_path
    except (OSError, subprocess.SubprocessError):
        pass
    _SC_FONTFILE_CACHE["path"] = ""
    return ""


def _extract_sc_face(ttc_path: str) -> str:
    """把 Noto CJK .ttc 集合里的 SC 简体中文字面提取成独立单字体 .ttf。

    drawtext 用 fontfile 引用 .ttc 时会默认加载第一个子字体（往往是 JP 日文字形），
    导致简体字"门"等渲染成日式/异常字形。方案 C：用 fontTools 把 SC face 单独提取成
    单字体 .ttf，彻底绕开 fontconfig 的 face 选择歧义。提取产物缓存在系统临时目录，
    一次提取后续复用。依赖 fonttools（backend/slice-worker 镜像均已安装）。
    """
    try:
        from fontTools.ttLib import TTFont
    except Exception:
        return ""
    cache_key = os.path.join(tempfile.gettempdir(),
                             "NotoSansCJKsc-Regular-" + str(abs(hash(ttc_path))) + ".ttf")
    if os.path.isfile(cache_key):
        return cache_key
    try:
        # 遍历 .ttc 集合里所有 face，挑出包含 "SC"/"Simplified" 的简体中文字面
        sc_index = None
        num_fonts = TTFont(ttc_path, fontNumber=0, lazy=True).reader.numFonts
        for i in range(num_fonts):
            try:
                f2 = TTFont(ttc_path, fontNumber=i, lazy=True)
                nm = f2["name"]
                combined = "".join(
                    (nm.getDebugName(n) or "").lower()
                    for n in (1, 4, 6) if nm.getDebugName(n)
                )
                # 精确匹配 "cjk sc" / "cjksc"（PostScript 名 notosanscjksc-Regular）。
                # 旧逻辑用 "sc" in combined 会误命中所有 face——因为 "cjk" 包含子串 "sc"
                # （c**sc**jk），导致永远选到第一个 face[0]=JP 而非真正的 SC face。
                if ("cjk sc" in combined or "cjksc" in combined
                        or "simplified chinese" in combined
                        or "simplified" in combined):
                    sc_index = i
                    break
            except Exception:
                continue
        if sc_index is None:
            return ""
        sc_font = TTFont(ttc_path, fontNumber=sc_index, lazy=True)
        sc_font.save(cache_key)
        return cache_key if os.path.isfile(cache_key) else ""
    except Exception:
        try:
            if os.path.isfile(cache_key):
                os.unlink(cache_key)
        except OSError:
            pass
        return ""



def _subset_sc_font_for_text(ttc_path: str, texts: list) -> str:
    """按当次固定文字子集化 SC face，重编译出本地/任意 ffmpeg 都能稳定渲染的字体。

    背景（2026-11-22 本地实测）：源码自编译 ffmpeg（无 fontconfig 选项）的 drawtext
    对「fontTools 从 Noto CJK ttc 提取的 SC face」渲染部分豆腐（热门短 ✓ 剧✗——
    CFF 重编译不完整所致，fontTools 4.38/4.68 均复现；163 发行版 ffmpeg 7.1.5 正常）。
    pyftsubset 按 --text 重编译出的子集字体经实测渲染完全正常。
    失败时返回空串，调用方回退 _resolve_drawtext_font() 原有逻辑（163 路径不变）。
    """
    import hashlib
    import subprocess
    try:
        from fontTools.ttLib import TTCollection
        ttc = TTCollection(ttc_path, lazy=True)
        sc_index = None
        for i, f in enumerate(ttc.fonts):
            fam = (f["name"].getDebugName(1) or "").lower()
            if any(h in fam for h in _SC_FAMILY_HINTS):
                sc_index = i
                break
        ttc.close()
        if sc_index is None:
            return ""
        joined = "".join(texts)
        out = f"/tmp/NotoSansSC-sub-{hashlib.md5(joined.encode('utf-8')).hexdigest()[:12]}.otf"
        if os.path.isfile(out):
            return out
        cmd = [sys.executable, "-m", "fontTools.subset", ttc_path,
               f"--font-number={sc_index}",
               f"--text={joined}", "--output-file={out}", "--glyph-names",
               "--no-hinting", "--desubroutinize"]
        cmd[-2] = f"--output-file={out}"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or not os.path.isfile(out):
            return ""
        # 自检：子集字体必须覆盖全部用字
        from fontTools.ttLib import TTFont
        font = TTFont(out)
        cmap = font.getBestCmap()
        missing = [ch for ch in set(joined) if ord(ch) not in cmap]
        if missing:
            return ""
        return out
    except Exception:
        return ""


def _fontconfig_has_cjk_sc() -> bool:
    """判断 fontconfig 是否真的能解析到 CJK 简体中文字体（用于 font= 兜底）。

    仅检查 family 是否存在可用字体，不关心具体 file 路径；避免依赖写死的
    ttc 路径。命中则说明 ffmpeg 的 drawtext font= 可用 fontconfig 精确匹配。
    """
    try:
        proc = subprocess.run(
            [_FCMATCH_CMD, "-f", "%{family}\n", "Noto Sans CJK SC"],
            capture_output=True, text=True, timeout=5,
        )
        fam = ((proc.stdout or "").strip().splitlines() or [""])
        fam = fam[0].lower() if fam else ""
        return any(h in fam for h in _SC_FAMILY_HINTS)
    except (OSError, subprocess.SubprocessError):
        return False


def _resolve_drawtext_font() -> str:
    """返回 drawtext 的字体参数片段。

    B+C 结合方案：
      B) 优先用 fc-match 动态解析 "Noto Sans CJK SC" 真实字体路径（自适应 Debian/Alpine），
         命中即用 fontfile= 精确加载该字体（含正确的"门"字形）。
      C) fc-match 解析到的若是 .ttc 集合，则用 fontTools 提取 SC face 为单字体 .ttf
         再加载，彻底绕开 ttc 默认加载日文子字体、避免"门"渲染成日式/异常字形。
    兜底：单字体候选 / fontconfig font=Noto Sans CJK SC。
    """
    # ① B：fc-match 动态解析 Noto Sans CJK SC 真实路径
    sc_path = _fc_match_sc_font()
    if sc_path and os.path.isfile(sc_path):
        # ② C：若命中 .ttc 集合，提取 SC face 为单字体再加载（绕开 face 选择歧义）
        if sc_path.lower().endswith(".ttc"):
            single = _extract_sc_face(sc_path)
            if single:
                return f"fontfile={single}"
            # 提取失败（镜像未装 fontTools 等）：不能回退 fontfile=.ttc——
            # drawtext 加载 .ttc 默认取第一个子字体（JP 日文字形），"门"等简体字
            # 会渲染成日式/异常字形。改走 fontconfig font= 精确匹配 SC face。
            return ":font=Noto Sans CJK SC"
        return f"fontfile={sc_path}"
    # ③ 兜底 A：有 Noto CJK 集合时用 fontconfig font= 精确匹配简体中文
    if _fontconfig_has_cjk_sc() or any(os.path.isfile(f) for f in _TEXT_TTC_CANDIDATES):
        return ":font=Noto Sans CJK SC"
    # ③.5 macOS 兜底：首子字体即简体中文的 .ttc（Linux 无此路径，行为零变化）
    for _mac_ttc in _MACOS_SC_TTC_CANDIDATES:
        if os.path.isfile(_mac_ttc):
            return f"fontfile={_mac_ttc}"
    # ④ 兜底 B：单字体文件
    _text_fontfile = next((f for f in _TEXT_SINGLE_FONT_CANDIDATES if os.path.isfile(f)), "")
    if _text_fontfile:
        return f"fontfile={_text_fontfile}"
    return ""


def _build_text_overlays_filter(text_overlays: list) -> str:
    """构造固定文字的 drawtext filter 链（叠加在视频上）。

    每个元素支持：
      - text: 文字内容（必填）
      - position: 位置（left 最左侧 / bottom-left 左下角 / top-right 右上角 等七位）
      - font_size: 字号（px，可选，默认 36）
      - color: 字体颜色（CSS #RRGGBB，可选，默认白）
      - border_color: 描边颜色（CSS #RRGGBB，可选，默认黑）
      - vertical: 是否竖排（仅 left 位置常用，可选，默认 False）
      - offset: 到边缘偏移（px，可选，默认 10）
    返回 drawtext filter 段（多个用逗号连接），空列表返回空串。
    """
    filters = []
    for ov in text_overlays:
        if not ov:
            continue
        text = ov.get("text") or ""
        if not text:
            continue
        position = (ov.get("position") or "bottom-left").lower()
        if position not in TEXT_OVERLAY_POSITIONS:
            position = "bottom-left"
        try:
            font_size = int(ov.get("font_size") or TEXT_OVERLAY_DEFAULT_FONT_SIZE)
        except (TypeError, ValueError):
            font_size = TEXT_OVERLAY_DEFAULT_FONT_SIZE
        font_size = max(12, min(200, font_size))
        try:
            offset = int(ov.get("offset") or TEXT_OVERLAY_DEFAULT_OFFSET)
        except (TypeError, ValueError):
            offset = TEXT_OVERLAY_DEFAULT_OFFSET
        offset = max(0, offset)
        vertical = bool(ov.get("vertical"))

        # 2026-11-22：字体来源改为「按当次文本子集化 SC face」（本地自编译 ffmpeg
        # 对 ttc 提取 face 渲染豆腐的根治），失败回退原解析逻辑（163 路径不变）
        ttc_path = _fc_match_sc_font()
        sub_path = _subset_sc_font_for_text(ttc_path, [ov.get("text") or "" for ov in text_overlays if ov]) if ttc_path else ""
        if sub_path:
            font_opt = f"fontfile={sub_path}"
        else:
            font_opt = _resolve_drawtext_font()
        # drawtext 的 fontcolor/border 用 0xRRGGBB 十六进制，最可靠。
        # 把 CSS 色值（#RRGGBB / #RGB）统一转为 0xRRGGBB。
        c_hex = _css_to_drawtext(ov.get("color") or TEXT_OVERLAY_DEFAULT_COLOR)
        b_hex = _css_to_drawtext(ov.get("border_color") or TEXT_OVERLAY_DEFAULT_BORDER_COLOR)

        x_tpl, y_tpl = TEXT_OVERLAY_POSITIONS[position]
        x_expr = x_tpl.replace("{O}", str(offset))
        y_expr = y_tpl.replace("{O}", str(offset))

        # 转义 drawtext 特殊字符（冒号/反斜杠/分号/单引号）
        esc = text.replace("\\", "\\\\").replace(":", "\\:").replace(";", "\\;").replace("'", "\\\\'")

        if vertical:
            # 竖排文字：把文字逐字符叠加（drawtext 无原生竖排，用多个 drawtext 逐字下排）
            chars = list(text)
            n = len(chars)
            sub_filters = []
            # 竖排整块高度 = 字符数 × 字号，需按整块高度垂直居中，
            # 否则 (h-th)/2 只居中了第一个字符，整列文字会整体偏上、无法居中。
            for k, ch in enumerate(chars):
                ch_esc = ch.replace("\\", "\\\\").replace(":", "\\:").replace(";", "\\;").replace("'", "\\\\'")
                sub_filters.append(
                    f"drawtext={font_opt}:text='{ch_esc}':fontcolor={c_hex}"
                    f":bordercolor={b_hex}:borderw=2:fontsize={font_size}"
                    f":x={x_expr}:y='(h-{n}*{font_size})/2+{k}*{font_size}'"
                )
            filters.append(",".join(sub_filters))
        else:
            filters.append(
                f"drawtext={font_opt}:text='{esc}':fontcolor={c_hex}"
                f":bordercolor={b_hex}:borderw=2:fontsize={font_size}"
                f":x={x_expr}:y={y_expr}"
            )
    return ",".join(filters)


def _css_to_ass_color(css: str) -> str:
    """CSS #RRGGBB → ASS &HAABBGGRR（注意 ASS 是 BGR 顺序）。"""
    import re as _re
    m = _re.match(r"#([0-9a-fA-F]{6})", (css or "").strip())
    if not m:
        return "&H00FFFFFF"
    h = m.group(1)
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}".upper()


# drawtext 七位 → ASS Alignment（numpad 语义：左中右 × 上中下）
_TEXT_POS_TO_ASS_ALIGN = {
    "top-left": 7, "top-center": 8, "top-right": 9,
    "left": 4, "bottom-left": 1, "bottom-center": 2, "bottom-right": 3,
}


def _build_text_overlays_ass(valid, src, ass_path, width=None, height=None) -> None:
    """把固定文字叠加生成为 ASS 字幕文件（libass 渲染）。

    2026-11-22：替代 drawtext 路线——本地自编译 ffmpeg 的 drawtext 对多字节
    文本存在截断/缺字缺陷（跨字体、跨构建复现，实测热门短剧本故事纯属虚构
    只渲染前 3-5 字），而 libass（字幕烧录同款滤镜）渲染完全正常。
    位置：drawtext 七位 → ASS Alignment + Margin 映射；竖排=逐字 \\N 换行。

    width/height 同时显式传入时不探测 src；融合 concat 的场景由此直接使用
    目标 TW/TH，避免依赖尚不存在的中间视频。旧的三参数调用仍自动探测 src。
    """
    if width is not None and height is not None:
        w, h = int(width), int(height)
    else:
        try:
            w, h = ffprobe_size(src)
        except Exception:
            w, h = 1280, 720
    header = (
        "[Script Info]\n"
        f"ScriptType: v4.00+\n"
        f"PlayResX: {w}\n"
        f"PlayResY: {h}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: OV,Noto Sans CJK SC,36,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,7,10,10,10,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for ov in valid:
        text = (ov.get("text") or "").strip()
        if not text:
            continue
        position = (ov.get("position") or "bottom-left").lower()
        align = _TEXT_POS_TO_ASS_ALIGN.get(position, 1)
        try:
            font_size = max(12, min(200, int(ov.get("font_size") or TEXT_OVERLAY_DEFAULT_FONT_SIZE)))
        except (TypeError, ValueError):
            font_size = TEXT_OVERLAY_DEFAULT_FONT_SIZE
        try:
            offset = max(0, int(ov.get("offset") or TEXT_OVERLAY_DEFAULT_OFFSET))
        except (TypeError, ValueError):
            offset = TEXT_OVERLAY_DEFAULT_OFFSET
        vertical = bool(ov.get("vertical"))
        show_text = "\\N".join(list(text)) if vertical else text
        color = _css_to_ass_color(ov.get("color") or "#FFFFFF")
        border = _css_to_ass_color(ov.get("border_color") or "#000000")
        # Margin 语义：ASS 的 MarginV 在上对齐(7/8/9)=距顶、下对齐(1/2/3)=距底，
        # 与 drawtext 的 y 语义一致；左对齐(1/4/7)用 MarginL，右对齐(3/6/9)用 MarginR。
        ml, mr, mv = 0, 0, 0
        if align in (1, 4, 7):
            ml = offset
        if align in (3, 6, 9):
            mr = offset
        mv = offset
        events.append(
            f"Dialogue: 0,0:00:00.00,9:59:59.99,OV,,{ml},{mr},{mv},,"
            f"{{\\an{align}\\fs{font_size}\\c{color}\\3c{border}\\bord2}}{show_text}"
        )
    content = header + "\n".join(events) + "\n"
    with open(ass_path, "w", encoding="utf-8") as fh:
        fh.write(content)


def _build_text_overlays_video_filter(text_overlays, tw, th, ass_path) -> str:
    """构建可直接插入 concat 图的固定文字滤镜。

    ass_path 由调用方提供并负责清理；ASS 使用显式目标尺寸，不探测中间视频。
    无法生成 ASS 时回退现有 drawtext 链；两者都无法构建时返回空串。
    """
    valid = _valid_text_overlays(text_overlays)
    if not valid:
        return ""
    try:
        tw, th = int(tw), int(th)
    except (TypeError, ValueError):
        return ""
    if tw <= 0 or th <= 0:
        return ""
    try:
        _build_text_overlays_ass(valid, None, ass_path, width=tw, height=th)
    except Exception:
        # 生成失败可能留下半截 ASS，不能让它污染随后的 drawtext 回退。
        try:
            os.unlink(ass_path)
        except OSError:
            pass
    if os.path.isfile(ass_path):
        return f"ass={ass_path}:fontsdir=/usr/share/fonts/opentype/noto"
    try:
        return _build_text_overlays_filter(valid)
    except Exception:
        return ""


def _should_fuse_text_overlays(text_overlays, subtitle_mask=None, subtitle=None,
                               watermark_mask=None, badges=None,
                               badges_preapplied=False) -> bool:
    """纯函数门控：文字与 concat 之间不存在其他成品级处理时才允许融合。"""
    return bool(_valid_text_overlays(text_overlays)) and not (
        subtitle_mask
        or subtitle
        or watermark_mask
        or (badges and not badges_preapplied)
    )


def apply_text_overlays(src, out, text_overlays, threads=1, encoder="libx264"):
    """对成品视频执行一次固定文字叠加，产出新文件。

    text_overlays 为空或全无效时直接复制源文件，不做重编码。
    2026-11-22：渲染改为 ASS/libass 路线（drawtext 在本地自编译 ffmpeg 上
    对多字节文本有截断缺陷），生成失败时回退 drawtext。
    """
    valid = _valid_text_overlays(text_overlays)
    if not valid:
        shutil.copy(src, out)
        return
    ass_path = out + ".overlays.ass"
    try:
        vf = ""
        try:
            _build_text_overlays_ass(valid, src, ass_path)
            if os.path.isfile(ass_path):
                vf = f"ass={ass_path}:fontsdir=/usr/share/fonts/opentype/noto"
        except Exception:
            vf = ""
        if not vf:
            vf = _build_text_overlays_filter(valid)
        cmd = [
            "ffmpeg", "-y", "-threads", str(threads), "-i", src,
            "-vf", vf,
            "-map", "0:v:0", "-map", "0:a:0?",
        ]
        cmd += build_encoder_args(encoder, threads)
        cmd += ["-c:a", "aac", "-b:a", "128k", out]
        run_ffmpeg(cmd, timeout=3600, threads=threads)
    finally:
        if os.path.isfile(ass_path):
            try:
                os.remove(ass_path)
            except OSError:
                pass


def build_watermark_filter(wm: dict) -> str:
    """构造 ffmpeg 动态文字水印 filter（drawtext）。

    支持多种“形态/运动样式”（style），每种形态决定水印在画面中的
    位置 + 运动轨迹 + 可选特效，未指定或非法时回退到默认横滚 scroll。

    可用表达式变量：t（秒）、w/h（画面宽高）、tw/th（文本宽高）。

    形态一览：
      - scroll 横滚（默认）：底部/顶部水平匀速横滚 + 透明度呼吸（原效果）
      - float  斜漂：横向滚动 + 纵向缓慢上下漂移，动态更丰富、避开主体
      - wave   波浪：水平滚动 + 正弦上下浮动，更有节奏感
      - bounce 折返：左右往返折返游走，适合高频发布防查重
      - breath 呼吸：固定居中，透明度明暗脉动，低调常驻不干扰画面
      - blink  闪现：固定位置定时闪现（每 4s 亮 0.7s），定时提醒式水印
    """
    text = wm.get("text") or "Clip Workflow"
    font_size = int(wm.get("font_size") or 28)
    opacity = float(wm.get("opacity") or 0.5)
    position = (wm.get("position") or "bottom").lower()
    style = (wm.get("style") or "scroll").lower()
    if position not in ("top", "bottom"):
        position = "bottom"

    opacity = max(0.05, min(1.0, opacity))
    font_size = max(12, min(120, font_size))

    # 字体：与固定文字共用同一套解析逻辑（优先单字体 .ttf/.otf；无单字体时用
    # fontconfig 的 font=Noto Sans CJK SC 精确匹配简体中文，避免 .ttc 集合默认加载
    # 第一个日文子字体，导致"门"等简体字渲染成日式/异常字形）。
    font_opt = _resolve_drawtext_font()

    # 转义 filter 特殊字符：后端已转义过冒号/逗号，这里再处理反斜杠与分号
    text = text.replace("\\", "\\\\").replace(";", "\\;")

    # 位置基准：横滚/斜漂/波浪/折返在顶部或底部游走；呼吸/闪现固定位置。
    base_y = "40" if position == "top" else "h-th-40"

    # 按形态生成 x/y/alpha 表达式
    x_expr, y_expr, alpha_expr = _watermark_style_exprs(style, base_y)

    return (
        f"drawtext={font_opt}:text='{text}':fontcolor=white@{opacity:.2f}"
        f":fontsize={font_size}:x='{x_expr}':y='{y_expr}':alpha='{alpha_expr}'"
    )


def _watermark_style_exprs(style: str, base_y: str) -> tuple[str, str, str]:
    """按形态生成 drawtext 的 (x, y, alpha) 表达式（内部 helper）。

    style 非法时回退到 scroll。
    """
    s = (style or "scroll").lower()
    if s == "float":
        # 横向匀速横滚 + 纵向缓慢上下漂移（正弦，幅度约 40px，周期 12s）
        return (
            "mod(2*t\\,w+tw)-tw",
            f"{base_y}+40*sin(PI*t/6)",
            "0.4+0.3*sin(2*PI*t)",
        )
    if s == "wave":
        # 水平滚动 + 正弦上下浮动（幅度约 30px，周期 5s）
        return (
            "mod(2*t\\,w+tw)-tw",
            f"{base_y}+30*sin(2*PI*t/5)",
            "0.4+0.3*sin(2*PI*t)",
        )
    if s == "bounce":
        # 左右往返折返游走（三角波，周期 8s）
        return (
            "abs(mod(2*t/8\\,2)-1)*(w-tw)",
            base_y,
            "0.4+0.3*sin(2*PI*t)",
        )
    if s == "breath":
        # 固定居中，透明度明暗脉动（呼吸感，周期 3s）
        return (
            "(w-tw)/2",
            "(h-th)/2",
            "0.35+0.35*sin(2*PI*t/3)",
        )
    if s == "blink":
        # 固定位置，定时闪现：每 4s 亮 0.7s（用阶跃函数逼近“亮/暗”）
        return (
            "(w-tw)/2",
            base_y,
            "if(lt(mod(t\\,4)\\,0.7)\\,1\\,0.1)",
        )
    # 默认 scroll：底部/顶部水平匀速横滚 + 透明度呼吸（原效果）
    return (
        "mod(2*t\\,w+tw)-tw",
        base_y,
        "0.4+0.3*sin(2*PI*t)",
    )


# ──────────────────────────────────────────────
# 字幕烧录（ASR 识别后叠加到成品视频）
# ──────────────────────────────────────────────

# 字幕字号（相对输出高度比例，横屏基准）
# 默认 0.07→FontSize 约 7%（横屏 1280x720→50px、1920x1080→98px）；用户反馈默认偏小，再提一档。
# 竖屏视频因显式设置 PlayResY 抵消了 libass 默认的放大，ASR 字幕会偏小，
# 故对竖屏按下方 PORTRAIT_SUBTITLE_HEIGHT_RATIO 补偿（见 burn_subtitle）。
# 用户可通过配置调大或调小。
SUBTITLE_FONT_RATIO = 0.09  # 2026-11-23 用户反馈横屏成品字幕偏小：7%→9%（竖屏 PORTRAIT 比例不动）
# 竖屏字幕目标字号占画面高度比例：0.055→1080x1920 时 FontSize≈106px、720x1280 时≈70px，
# 竖屏手机全屏观看字幕需更醒目，约 5.5% 画面高度清晰可读且不挡脸。仅作用于走默认字号的竖屏视频。
PORTRAIT_SUBTITLE_HEIGHT_RATIO = 0.055
# 字幕字间距（ASS Spacing，单位像素）。默认 -2 为字体原生字距基础上的轻微收紧；
# 用户实测字距偏宽，已将半角标点归一化、更负 Spacing 等间距实验复原，保留字体原生全角标点字距。
SUBTITLE_SPACING = -2
# 字幕距底边距离（相对输出高度比例）。默认 1/4：字幕块中心落在约 3/4 屏高处
# （偏下但完整可见，避免遮挡画面主体）。用户可通过切片配置 margin_ratio 自定义。
SUBTITLE_BOTTOM_RATIO = 0.25

# 字幕样式：默认（白字黑边 + 半透明黑底）与自定义（可选字体/边框色，无底色）
SUBTITLE_STYLE_DEFAULT = "default"
SUBTITLE_STYLE_CUSTOM = "custom"
# 字幕字体粗细：默认不加粗（Bold=0）；用户可设 -1 或 1 加粗，让字幕文字更醒目
SUBTITLE_BOLD_DEFAULT = 0


def css_hex_to_ass(color: Optional[str]) -> str:
    """把 CSS 十六进制颜色（#RRGGBB）转为 libass 使用的 &HBBGGRR 格式。

    例如 #FFFFFF → &H00FFFFFF，#FF0000 → &H000000FF。
    解析失败或为空时返回 None，由调用方回退到默认值。
    """
    if not color:
        return ""
    c = str(color).strip().lstrip("#")
    if len(c) == 3:  # 简写 #RGB
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return ""
    try:
        r = int(c[0:2], 16)
        g = int(c[2:4], 16)
        b = int(c[4:6], 16)
    except ValueError:
        return ""
    # libass 颜色为 &HAABBGGRR（高位 alpha，后续依次 BGR）
    return f"&H00{b:02X}{g:02X}{r:02X}"


def _css_to_drawtext(color: Optional[str]) -> str:
    """把 CSS 十六进制颜色（#RRGGBB / #RGB）转为 drawtext 使用的 0xRRGGBB 格式。

    例如 #EDD736 → 0xEDD736，#fff → 0xFFFFFF。解析失败返回白色。
    """
    if not color:
        return "0xFFFFFF"
    c = str(color).strip().lstrip("#")
    if len(c) == 3:  # 简写 #RGB
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return "0xFFFFFF"
    try:
        int(c, 16)
    except ValueError:
        return "0xFFFFFF"
    return f"0x{c.upper()}"


def _parse_srt_timestamp(ts: str) -> float:
    """解析 SRT 时间戳 "HH:MM:SS,mmm" 为秒。"""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _format_srt_timestamp(seconds: float) -> str:
    """把秒格式化为 SRT 时间戳 "HH:MM:SS,mmm"。"""
    seconds = max(0.0, seconds)
    ms = int(round(seconds * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def read_srt(path: str) -> list[dict]:
    """解析 SRT 文件为有序字幕记录列表 [{start, end, text}]。

    兼容两种格式：
      - 标准 SRT：记录块之间有空行（split("\\n\\n")）。
      - 紧凑 SRT（无空行分隔）：按"序号行 + 时间行"模式退化解析，
        避免仅解析出第 1 条导致打码时间轴严重缺失。
    """
    records = []
    if not path or not os.path.isfile(path):
        return records
    try:
        with open(path, encoding="utf-8-sig") as f:
            content = f.read()
    except OSError:
        return records
    content = content.replace("\r\n", "\n")
    # 按空行分块
    blocks = [b for b in content.split("\n\n") if b.strip()]
    if len(blocks) <= 1 and "-->" in content and len(content.splitlines()) >= 4:
        # 紧凑格式：整份内容可能只有一块，退化为按行切分：
        # 每条记录 = [可选序号行] + 时间行 + 文本行...
        compact_records = []
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        i = 0
        while i < len(lines):
            # 跳过纯数字序号行
            if lines[i].isdigit():
                i += 1
            if i >= len(lines):
                break
            if "-->" not in lines[i]:
                i += 1
                continue
            time_line = lines[i]
            i += 1
            text_parts = []
            while i < len(lines) and not lines[i].isdigit() and "-->" not in lines[i]:
                text_parts.append(lines[i])
                i += 1
            try:
                left, right = time_line.split("-->", 1)
                start = _parse_srt_timestamp(left)
                end = _parse_srt_timestamp(right)
                if end <= start:
                    end = start + 1.0
                compact_records.append({
                    "start": start, "end": end,
                    "text": " ".join(text_parts),
                })
            except ValueError:
                continue
        if compact_records:
            return compact_records
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        # 找到时间行（含 -->）
        time_idx = None
        for i, ln in enumerate(lines):
            if "-->" in ln:
                time_idx = i
                break
        if time_idx is None:
            continue
        time_line = lines[time_idx]
        try:
            left, right = time_line.split("-->", 1)
        except ValueError:
            continue
        start = _parse_srt_timestamp(left)
        end = _parse_srt_timestamp(right)
        text = " ".join(lines[time_idx + 1:])
        if end <= start:
            end = start + 1.0
        records.append({"start": start, "end": end, "text": text})
    return records


# 语音检测参数：判断"是否有人在说话"的静音阈值与最短静音长度。
# 小于该音量的区间视为静音（无人说话），字幕将不在静音期间显示。
# 阈值 -38dB、最短静音 0.5s（比原 -35dB/0.6s 更灵敏），能识别更多低音量停顿，
# 避免字幕"提早出现/延后消失"。
SILENCE_THRESHOLD_DB = -38.0
# 最短静音时长（秒）：小于该长度的短暂停顿不切断字幕，避免台词因句中换气被频繁闪断。
MIN_SILENCE_SECONDS = 0.5
# 语音窗口边界收缩（秒）：每条字幕在语音窗口基础上前后各收一点，
# 让字幕只贴着说话瞬间显示，不早现不晚退。
SPEECH_EDGE_PADDING = 0.15


def detect_speech_windows(video_path: str,
                         silence_threshold: float = SILENCE_THRESHOLD_DB,
                         min_silence: float = MIN_SILENCE_SECONDS) -> list[tuple]:
    """用 ffmpeg silencedetect 检测源视频的语音（非静音）区间。

    返回有序的 (start, end) 秒级区间列表，仅覆盖有人说话的时间段；
    失败或无法检测时返回 []（调用方回退为不限，即整段都视为说话）。
    """
    if not video_path or not os.path.isfile(video_path):
        return []
    cmd = [
        "ffmpeg", "-i", video_path,
        "-af", (f"silencedetect=noise={silence_threshold}dB:"
                f"d={min_silence}"),
        "-f", "null", "-",
    ]
    try:
        # 整片音频解码跑 silencedetect，20 分钟级源可以静默几十分钟 → 走带心跳的
        # 封装（进度落临时文件，不碰这条命令的 stdout：它的输出本来就是 `-`）。
        proc = _run_ffmpeg_with_heartbeat(
            cmd, 3600, None, "语音静音检测（整片解码）")
    except Exception:
        return []
    out = proc.stderr.decode(errors="replace")
    if proc.returncode != 0:
        return []

    silence_starts: list[float] = []
    silence_ends: list[float] = []
    for line in out.splitlines():
        if "silence_start:" in line:
            try:
                silence_starts.append(float(line.split("silence_start:")[1].strip()))
            except ValueError:
                pass
        elif "silence_end:" in line:
            try:
                silence_ends.append(float(line.split("silence_end:")[1].strip().split()[0]))
            except ValueError:
                pass
    if not silence_starts:
        # 没有检测到静音，说明全程都在说话 → 返回 None 表示"不裁剪"
        return []

    try:
        duration = ffprobe_duration(video_path)
    except Exception:
        duration = 0.0

    # 把静音区间取并集（ffmpeg 可能会输出相邻/重叠的静音段）
    silences = []
    for s, e in zip(silence_starts, silence_ends):
        silences.append((s, e))
    if len(silence_starts) > len(silence_ends):
        # 结尾静音一直持续到文件结束
        silences.append((silence_starts[-1], duration or silence_starts[-1] + 1.0))
    silences.sort()
    merged_sil = []
    for s, e in silences:
        if merged_sil and s <= merged_sil[-1][1]:
            merged_sil[-1] = (merged_sil[-1][0], max(merged_sil[-1][1], e))
        else:
            merged_sil.append([s, e])

    # 非静音区间 = 相邻静音之间的空隙
    speech = []
    cursor = 0.0
    for s, e in merged_sil:
        if s > cursor + 0.05:
            speech.append((cursor, s))
        cursor = max(cursor, e)
    if duration > 0 and cursor < duration - 0.05:
        speech.append((cursor, duration))
    return speech


def _trim_to_speech(start: float, end: float, speech_windows: list[tuple]) -> list[tuple]:
    """把一段 [start, end]（源时间）裁剪为与说话区间重叠的若干子区间。

    speech_windows 为空表示不裁剪（整段视为说话）。
    每条字幕在语音窗口基础上前后各收缩 SPEECH_EDGE_PADDING 秒，
    让字幕只贴着说话瞬间显示，避免提早出现/延后消失。
    """
    if not speech_windows:
        return [(start, end)]
    pad = SPEECH_EDGE_PADDING
    trimmed = []
    for ws, we in speech_windows:
        s = max(start, ws + pad)
        e = min(end, we - pad)
        if e - s >= 0.05:
            trimmed.append((s, e))
    return trimmed


def _filter_and_align_srt(records: list[dict], seg_start: float, seg_end: float,
                          offset: float, out: list[dict],
                          speech_windows: list[tuple] | None = None,
                          scale: float = 1.0) -> None:
    """从源字幕中截取 [seg_start, seg_end] 区间，时间轴减去 seg_start 再叠加 offset，
    写入 out（用于多子段拼接时的连续时间轴对齐）。

    speech_windows: 可选，源时间坐标下的说话区间；传入后字幕仅在说话期间显示，
    跨越静音的字幕会被切分成多段，静音期间不再残留上一句字幕。

    scale: 输出时间轴缩放因子（>1 表示切片时对视频做了变速压缩，如去重 mode 的
        setpts 变速；源时间 t 对应输出画面时间 t/scale）。默认 1 不缩放（普通/快速模式）。
    """
    speech_windows = speech_windows or []
    for r in records:
        # 与片段有交集的字幕才保留；重叠部分做裁剪
        s = max(r["start"], seg_start)
        e = min(r["end"], seg_end)
        if e <= s:
            continue
        # 按说话区间裁剪：静音期间不显示字幕，避免字幕"一直挂在屏幕上"
        for ts, te in _trim_to_speech(s, e, speech_windows):
            if te - ts < 0.05:
                continue
            out.append({
                "start": (ts - seg_start) / scale + offset,
                "end": (te - seg_start) / scale + offset,
                "text": r["text"],
            })


def build_clip_subtitle(src_srt: str, segments: list[tuple], out_srt: str,
                        speech_windows: list[tuple] | None = None,
                        scale: float = 1.0,
                        lead_offset: float = 0.0) -> str:
    """根据一个切片的源时间段列表，从源 SRT 截取并拼接出该切片对应的字幕文件。

    segments: 按拼接顺序排列的源时间段 [(start, end), ...]。
    生成的字幕时间轴从 0 开始（与成品视频一致）。返回 out_srt 路径。

    speech_windows: 可选，源时间坐标下的说话区间；传入后字幕仅在说话期间显示，
    静音/停顿期间字幕自动隐藏（不再"一直出现"）。

    scale: 输出时间轴缩放因子（>1 表示切片时对视频做了变速压缩，如去重 mode 的
        setpts 变速；源时间 t 对应输出画面时间 t/scale）。默认 1 不缩放（普通/快速模式）。

    lead_offset: 输出视频前置时长（如钩子片头），字幕时间轴整体后移该秒数，
        保证与拼接后成品的实际播放时间轴对齐。默认 0。
    """
    records = read_srt(src_srt)
    merged = []
    offset = float(lead_offset or 0.0)
    for start, end in segments:
        _filter_and_align_srt(records, start, end, offset, merged, speech_windows, scale)
        offset += max(0.0, (end - start) / scale)
    # 排序并重新编号
    merged.sort(key=lambda r: r["start"])
    # 安全兜底：若语音窗裁剪把切片区间内全部字幕裁掉（语音检测不可靠 / 静音误判 /
    # 或语音窗与字幕时间轴轻微错位），但源 SRT 在本切片区间确有内容，则回退为
    # 「忽略语音窗、直接保留区间内字幕」，避免用户开启 ASR 字幕后整段无字幕
    # （burn_subtitle 会因此跳过烧录，成品完全没字幕）。仅在正常裁剪结果为空时回退，
    # 正常有内容时保持原行为（字幕仅在说话时显示）。
    if not merged and records and segments:
        merged = []
        offset = float(lead_offset or 0.0)
        for start, end in segments:
            _filter_and_align_srt(records, start, end, offset, merged, None, scale)
            offset += max(0.0, (end - start) / scale)
        merged.sort(key=lambda r: r["start"])
    lines = []
    for i, r in enumerate(merged, start=1):
        lines.append(f"{i}\n{_format_srt_timestamp(r['start'])} --> {_format_srt_timestamp(r['end'])}\n{r['text']}\n")
    with open(out_srt, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return out_srt




def burn_subtitle(video_in: str, subtitle_srt: str, video_out: str,
                  threads: int = 1, encoder: str = "libx264",
                  font_ratio: Optional[float] = None,
                  spacing: Optional[int] = None,
                  style: Optional[str] = None,
                  font_color: Optional[str] = None,
                  border_color: Optional[str] = None,
                  margin_v: Optional[int] = None,
                  margin_ratio: Optional[float] = None,
                  bold: Optional[int] = None) -> None:
    """用 ffmpeg subtitles filter 把字幕烧录到成品视频。

    带字体、样式与描边，保证中文字幕清晰可读；输出为重新编码的视频。
    font_ratio: 字幕字号（相对输出视频高度的比例，不传用默认值 SUBTITLE_FONT_RATIO）。
    spacing: 字幕字间距（ASS Spacing 像素，不传用默认值 SUBTITLE_SPACING）。
    bold: 字幕字体粗细（ASS Bold，0=不加粗，-1/1=加粗）。不传用默认值 SUBTITLE_BOLD_DEFAULT。
    margin_ratio: 字幕距底边距离（相对输出视频高度的比例，可选；默认 SUBTITLE_BOTTOM_RATIO=1/4，
        字幕块中心约在 3/4 屏高处）。
    margin_v: 字幕距底边距离（像素，优先级高于 margin_ratio）。
        开启源字幕对齐时传入检测到的打码区域底边到视频底部的像素距离，
        使 ASR 字幕位置与源字幕打码区域重合。
    style: 字幕样式（SUBTITLE_STYLE_DEFAULT=白字黑边+半透明黑底 / SUBTITLE_STYLE_CUSTOM=可
        自定义字体色与边框色，且无底色）。不传用默认样式。
    font_color / border_color: 自定义样式的字体色/边框色（CSS 十六进制 #RRGGBB）。
    注意：字幕烧录涉及逐帧重编码 + subtitles filter，与硬件编码器（nvenc/videotoolbox）
    组合在某些环境会报 "Error while opening encoder"，故这里强制使用 libx264 软件编码，
    保证烧录稳定可靠（烧录通常单次、数据量不大，速度可接受）。
    """
    # 字幕烧录强制用 libx264 软件编码，避免硬件编码器 + subtitles filter 兼容问题
    encoder = "libx264"
    if not os.path.isfile(subtitle_srt) or os.path.getsize(subtitle_srt) == 0:
        # 无字幕内容时直接复制，避免无谓重编码
        shutil.copy(video_in, video_out)
        return
    # 成品分辨率：libass 未指定 PlayResX/PlayResY 时用默认脚本分辨率，会把
    # force_style 里的 MarginV/FontSize 放大（竖屏 1080x1920 约 6.67 倍），导致
    # 对齐到检测打码区域时 margin_v 较大（≥300）字幕被推出屏幕外不可见
    # （"ASR 字幕没有生效"的根因）。这里显式设为实际视频分辨率，让 MarginV 按
    # 1:1 像素坐标生效。
    vw, vh = ffprobe_size(video_in)
    if vw <= 0 or vh <= 0:
        shutil.copy(video_in, video_out)
        return

    # 字幕字号：用户显式指定 font_ratio 时按「绝对字号」渲染
    # （FontSize = ratio*100，前端「字体大小」10~60 直接对应 ASS FontSize 像素值，
    # PlayResY=视频高 下 1:1 生效）；未指定时按画面高度占比换算（横屏 6%、竖屏 5%），
    # 保证不同分辨率下字幕视觉大小一致。
    # 此前实现无论是否传值都强制按 vh*6%/5% 覆盖，用户设置的字号完全不生效
    # （"ASR 字幕大小不按设置来"的根因），已修正为以用户值为准。
    if font_ratio is None:
        base_ratio = PORTRAIT_SUBTITLE_HEIGHT_RATIO if vh > vw else SUBTITLE_FONT_RATIO
        font_ratio = (vh * base_ratio) / 100.0
    # 字幕字间距：未指定时用默认值（默认 0 更紧凑），用户可通过切片配置调节
    spacing = spacing if spacing is not None else SUBTITLE_SPACING
    # 字幕字体粗细：未指定时用默认值（默认不加粗），用户可通过配置调节
    bold = bold if bold is not None else SUBTITLE_BOLD_DEFAULT
    # 字幕距底边距离（像素）：优先级 margin_v > margin_ratio > SUBTITLE_BOTTOM_RATIO。
    # 未指定时按画面高度比例换算（默认 1/4，字幕块中心约在 3/4 屏高处）；
    # 开启源字幕对齐时由调用方传入打码区域底边到视频底部的像素距离，使 ASR 字幕
    # 默认位置与源字幕打码区域重合（此时忽略 margin_ratio）。
    if margin_v is None:
        if margin_ratio is not None and margin_ratio > 0:
            margin_v = int(vh * margin_ratio)
        else:
            margin_v = int(vh * SUBTITLE_BOTTOM_RATIO)

    # subtitles filter 需要能定位到字幕文件；路径含特殊字符时需转义冒号/逗号/引号
    srt_esc = (subtitle_srt.replace("\\", "\\\\")
               .replace(":", "\\:").replace(",", "\\,").replace("'", "\\\\'"))
    # 规范写法：subtitles=filename='<path>':force_style='...'
    # 不传 fontfile（不同 ffmpeg 版本对 subtitles filter 的 fontfile 选项支持不一），
    # 改用 libass 的 FontName + 系统 fontconfig（Worker 镜像装有 font-noto-cjk）匹配中文字体。
    # 默认样式：白字 + 黑色粗描边 + 半透明黑底（底色），字号按输出高度比例。
    style = style or SUBTITLE_STYLE_DEFAULT
    if style == SUBTITLE_STYLE_CUSTOM:
        # 自定义模式：可自由选择字体色与边框色，无底色（不使用 BorderStyle=3 的实底方框），
        # 以纯描边（BorderStyle=1）呈现，保证任何背景上字幕都清晰且不遮挡画面。
        primary_colour = css_hex_to_ass(font_color) or "&H00FFFFFF"
        outline_colour = css_hex_to_ass(border_color) or "&H00000000"
        back_colour = "&H00000000"  # 透明，去掉底色
        sub_style = (f"PrimaryColour={primary_colour},OutlineColour={outline_colour}"
                     f",BackColour={back_colour},BorderStyle=1,Outline=2,Shadow=0")
    else:
        primary_colour = "&H00FFFFFF"
        outline_colour = "&H00101010"
        back_colour = "&H80000000"
        sub_style = (f"PrimaryColour={primary_colour},OutlineColour={outline_colour}"
                     f",BackColour={back_colour},BorderStyle=3,Outline=2,Shadow=0")
    sub_filter = (
        f"subtitles=filename='{srt_esc}'"
        f":force_style='PlayResX={vw},PlayResY={vh}"
        f",FontName=Noto Sans CJK SC,FontSize={font_ratio * 100:.0f}"
        f",{sub_style},MarginV={int(margin_v)}"
        f",Spacing={int(spacing)},Bold={int(bold)}'"
    )

    cmd = [
        "ffmpeg", "-y",
        "-threads", str(threads),
        "-i", video_in,
        "-vf", sub_filter,
        "-map", "0:v:0", "-map", "0:a:0?",
    ]
    cmd += build_encoder_args(encoder, threads)
    cmd += ["-c:a", "aac", "-b:a", "128k", video_out]
    run_ffmpeg(cmd, timeout=3600, threads=threads)


# ──────────────────────────────────────────────
# 源视频字幕打码（去片源自带字幕）
# ──────────────────────────────────────────────

# 默认打码区域（相对输出视频宽/高比例）。字幕通常位于画面底部一条横带，
# 无需逐帧检测；固定区域 + SRT 时间轴驱动即可，仅在字幕出现时段生效。
# 注意：实际字幕位置可能不在底部（如居中偏下），开启时引擎会优先用 OpenCV 自动
# 检测字幕真实位置，检测失败才回退到下方默认比例。
SUBTITLE_MASK_WIDTH_RATIO = 0.9
SUBTITLE_MASK_HEIGHT_RATIO = 0.12
SUBTITLE_MASK_BOTTOM_RATIO = 0.02
# 默认打码样式
SUBTITLE_MASK_STYLE_DEFAULT = "delogo"
# 打码样式集合
SUBTITLE_MASK_STYLES = ("delogo", "mosaic", "blur", "gblur", "fill")
# 马赛克缩放后的块大小（px），越大马赛克颗粒越粗
SUBTITLE_MASK_BLOCK = 8
# 模糊滤镜核大小（px）
SUBTITLE_MASK_BLUR_RADIUS = 10  # boxblur 的 chroma_param(radius:1) 上限为 11，12 会越界导致 blur 样式转码失败
# 高斯模糊 sigma（gblur 样式）：sigma 越大越柔和、越能盖住字幕文字。相比 boxblur
# 均匀模糊，gblur 的高斯核更自然、视觉更柔，适合对密集多行对话字幕打码（盖死且
# 不突兀，比马赛克/纯色块自然）。
SUBTITLE_MASK_GBLUR_SIGMA = 20
# 自动检测字幕区域时最多采样的帧数（越多越稳，但越慢）。
# 短剧字幕常出现在多个纵向位置（旁白/对话/偶尔更高处），采样过少会漏掉只在
# 部分时段出现、位置又偏的副字幕带。此处取 24，兼顾稳定性与速度。
SUBTITLE_MASK_DETECT_MAX_FRAMES = 24
# 区域检测的"间歇性"打分参数：对话字幕是间歇出现（说话时才在屏），而固定水印/角标
# 几乎每一帧都在。检测时用"出现频率"区分二者，优先挑间歇出现的字幕带，避免被
# 恒定水印误导而打偏。出现频率越接近 PRESENCE_IDEAL 越加分，越接近 0（无内容）
# 或 1（恒定水印）越减分。
SUBTITLE_MASK_PRESENCE_IDEAL = 0.6
SUBTITLE_MASK_PRESENCE_SLOPE = 2.5
SUBTITLE_MASK_PRESENCE_MIN = 0.3
SUBTITLE_MASK_PRESENCE_MAX = 2.0
# 多横带检测：保留文字簇强度达到最强带该比例的候选横带（0~1，越小能捕获越多
# 副字幕带，但也越容易把背景/角标误检为字幕）。此处取 0.5，覆盖"旁白+对话+
# 高位副字幕"等多条字幕带；上方画面噪声由引擎侧"下半区 sanity 过滤"剔除。
SUBTITLE_MASK_MULTI_RELATIVE = 0.5


def _mask_text_clusters(mask):
    """向量化统计每行的"文字簇"数量（横向连续非零段）。

    字幕文字带区别于人物/背景的关键：一行内会分布多个相互分离的文字笔画簇
    （每个汉字一个簇，簇间有空隙），而人物服装/大块色块往往只有少数连续簇。
    mask: (H, W) 布尔掩码。返回长度为 H 的数组，值为每行文字簇个数。
    """
    import numpy as np
    starts = np.hstack([mask[:, :1], (mask[:, 1:] & ~mask[:, :-1])])
    return starts.sum(axis=1)


def _split_tall_band(y0: int, y1: int, smooth, height: int, max_band_h: int):
    """把过高的字幕横带拆分为多个紧凑子横带，避免"打码区域盖住半屏"。

    单个字幕带高度本应在 1~3 行文字范围内（通常 < 6% 屏高）。但当对话字幕在
    不同时间帧处于不同纵向位置时，cluster_peak 跨帧取最大值会把整段纵向浮动范围
    压成一条很宽的横带（如 y≈1028-1300、h≈272），叠加余量与相邻旁白带合并后
    可覆盖近半屏——这正是用户反馈的"打码区域太大"根因。

    这里按 band 内 smooth（文字簇强度）剖面的局部峰值把宽带拆成多个紧凑子带：
    相邻峰值间的低谷作为切分点。这样每个子带都紧贴一处字幕文字位置，未出现字幕
    的纵向间隙不再被打码，区域总面积大幅下降，且不遗漏任何出现字幕的位置。

    y0, y1: 待拆分的原始横带上下边界。
    smooth: 长度为 height 的文字簇强度剖面。
    height: 画面高度。
    max_band_h: 子带高度上限（超过则不再细分，直接按当前范围作为一段，避免无限递归）。

    返回拆分后的子带 [(y0, y1), ...]，每个子带高度 <= max_band_h（或无法再拆）。
    """
    if y1 - y0 + 1 <= max_band_h:
        return [(y0, y1)]
    band = smooth[y0:y1 + 1]
    peak = float(band.max())
    if peak <= 0:
        return [(y0, y1)]
    # 找带内所有局部峰值（比左右相邻行都强），并记录它们之间的低谷。
    n = len(band)
    peaks = []
    for i in range(1, n - 1):
        if band[i] >= band[i - 1] and band[i] >= band[i + 1] and band[i] > peak * 0.25:
            peaks.append(i)
    if not peaks:
        return [(y0, y1)]
    # 局部峰值聚类：相近的峰值（间距 < 8px）归为同一字幕行。
    groups = []
    cur = [peaks[0]]
    for p in peaks[1:]:
        if p - cur[-1] <= 8:
            cur.append(p)
        else:
            groups.append(cur)
            cur = [p]
    groups.append(cur)
    # 每个峰值簇对应一条字幕文字行，取其代表行（簇内最强）。
    rep = []
    for g in groups:
        gi = max(g, key=lambda i: float(band[i]))
        rep.append(gi)
    rep.sort()
    # 若只有一个字幕行且带过宽，说明是单条粗大文字被平滑扩散，取最强核心裁剪。
    if len(rep) == 1:
        mid = rep[0]
        half = max_band_h // 2
        a2 = max(0, mid - half)
        b2 = min(n - 1, a2 + max_band_h - 1)
        return [(y0 + a2, y0 + b2)]
    # 多字幕行：每行取"实际文字纵向范围 + 小余量"的紧凑子带，而不是固定 max_band_h。
    # 旧实现给每行一个 max_band_h（可达屏高 9%）高的子带，多行相邻时这些大子带互相
    # 重叠、合并回一整条宽带（"打码区域盖住半屏"根因之一），且把低密度旁白字幕与
    # 高密度对话字幕压成同一区域，导致旁白密度被稀释到阈值以下而漏打。这里改为按
    # 局部文字簇剖面峰值的谷值截断，得到紧贴该行文字的子带。
    max_row_h = max(18, int(height * 0.045))
    out = []
    for mi in rep:
        base = float(band[mi])
        if base <= 0:
            continue
        thr = base * 0.30
        a = mi
        while a > 0 and band[a] >= thr:
            a -= 1
        b = mi
        while b < n - 1 and band[b] >= thr:
            b += 1
        # 保证最小高度（容纳单行文字+描边），同时限制最大高度防止无限扩散。
        if b - a + 1 < 26:
            half = 13
            a = max(0, mi - half)
            b = min(n - 1, mi + half)
        if b - a + 1 > max_row_h:
            half = max_row_h // 2
            a = max(0, mi - half)
            b = min(n - 1, mi + half)
        out.append((y0 + a, y0 + b))
    # 合并重叠或极接近（间距 < 10px）的子带，避免同一条字幕被切成两段。
    out.sort()
    merged = []
    cur = list(out[0])
    for (a, b) in out[1:]:
        if a <= cur[1] + 10:
            cur[1] = max(cur[1], b)
        else:
            merged.append((cur[0], cur[1]))
            cur = [a, b]
    merged.append((cur[0], cur[1]))
    return merged


def detect_subtitle_region(video: str, srt: str = "") -> Optional[list[tuple[int, int, int, int]]]:
    """用 OpenCV 从源视频采样帧自动检测字幕文字区域（支持多横带）。

    返回多个区域 [(x, y, w, h), ...]，每个区域已按视频宽高裁剪到边界内；检测失败
    或 OpenCV 不可用时返回 None（由调用方回退到固定比例区域）。

    短剧片源常见"旁白字幕 + 对话字幕 + 上/下固定水印"并存、且分别落在不同纵向
    横带上（旁白在居中偏上、对话在居中偏下、水印贴顶/贴底）。因此这里返回**所有**
    通过打分阈值的横带区域（按强度降序），而不是只挑最强的一条——否则漏掉其余
    位置的对话/旁白字幕导致打码不完整。

    采样时机：有 SRT 时取 SRT 出现的时刻（字幕在场），无 SRT 时均匀采样全程。

    检测原理（文字簇投票，针对金色/黄色等彩色字幕更可靠）：
      旧实现按 Canny 边缘密度找"最高密度横带"，在人物画面里容易被服装/背景的
      密集边缘误导而打偏（尤其金色/黄色字幕在复杂画面上边缘梯度弱）。
      本实现改用"颜色 + 文字簇"判别：
        - 颜色通道：金色/黄色 + 白色/浅色字幕（字幕最常见的两种配色）
        - 文字簇特征：一行内横向分布的独立文字笔画簇数量——字幕文字带总是
          有多个文字簇（每个字一个簇），而人物/装饰大块区域簇数很少。
        - 跨帧累积投票 + 位置偏下优先，对「底部/居中偏下/顶部」任意位置自适应。
    """
    width, height = ffprobe_size(video)
    if width <= 0 or height <= 0:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    # 确定采样时刻
    # 注意：不能用「只取前 N 条 SRT cue」——短剧字幕纵向位置会随时间变化（前期旁白在
    # 居中偏上、后期对话在更低处）。若只采样前 24 条 cue（约前几十秒），后期下移的
    # 字幕带不会被纳入检测，导致"后半段字幕没打码"（用户反馈的核心问题之一）。
    # 因此有 SRT 时在**整份 SRT 的 cue 上均匀采样**（最多 MAX_FRAMES 条，跨全片），
    # 无 SRT 时均匀采样全程，确保各时间段的字幕位置都被覆盖。
    times = []
    records = read_srt(srt) if srt and os.path.isfile(srt) else []
    if records:
        n = len(records)
        n_sample = min(SUBTITLE_MASK_DETECT_MAX_FRAMES, n)
        # 均匀抽取覆盖全片的 cue：从第一条到最后一条线性取 n_sample 个下标
        idxs = [int(round(i * (n - 1) / max(1, n_sample - 1))) for i in range(n_sample)]
        # 去重保序（极端情况下几条 cue 时间相同）
        seen = set()
        chosen = []
        for i in idxs:
            if i not in seen:
                seen.add(i)
                chosen.append(i)
        times = [max(0.0, (float(records[i]["start"]) + float(records[i]["end"])) / 2.0)
                 for i in sorted(chosen)]
    else:
        dur = ffprobe_duration(video)
        if not dur or dur <= 0:
            return None
        n = min(SUBTITLE_MASK_DETECT_MAX_FRAMES, max(6, int(dur)))
        times = [dur * (i + 0.5) / n for i in range(n)]

    cap = None
    try:
        cap = cv2.VideoCapture(video)
        if not cap.isOpened():
            return None
        cluster_peak = np.zeros(height, dtype=np.float64)
        dens = np.zeros(height, dtype=np.float64)
        presence = np.zeros(height, dtype=np.float64)
        color_acc = np.zeros((height, width), dtype=np.float64)
        color_peak = np.zeros((height, width), dtype=np.float64)
        frames = 0
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            b = frame[:, :, 0].astype(np.int16)
            g = frame[:, :, 1].astype(np.int16)
            r = frame[:, :, 2].astype(np.int16)
            # 金色/黄色字幕（R 高、G 高、B 低，R/G 接近）
            gold = (r > 130) & (g > 110) & (b < 160) & (r - b > 50) & (g - b > 40) & (abs(r - g) < 110)
            # 白色/浅色字幕
            white = (r > 170) & (g > 170) & (b > 170) & (abs(r - g) < 45) & (abs(g - b) < 45) & (abs(r - b) < 45)
            mask = gold | white
            dens += mask.sum(axis=1)
            cl = _mask_text_clusters(mask)
            # 逐帧最大值：即使字幕只在部分采样帧出现（间歇性对话字幕），其峰值也能被捕捉
            cluster_peak = np.maximum(cluster_peak, cl)
            # 该行在当前帧是否有文字簇内容（用于统计"出现频率"，区分间歇字幕/恒定水印）
            presence += (cl > 3).astype(np.float64)
            color_acc += mask.astype(np.float64)
            color_peak = np.maximum(color_peak, mask.astype(np.float64))
            frames += 1
        if frames == 0:
            return None
        dens /= float(frames)
        presence /= float(frames)

        # 无实际内容的位置不计入文字簇（避免噪声）。
        # 用"峰值文字簇"而非均值做主信号：均值会被恒定水印/角标拉高（几乎每帧都在），
        # 而对话字幕是间歇的；峰值能捕捉到字幕真实出现时的密度。
        combo = cluster_peak.copy()
        combo[dens < 0.5] = 0.0
        k = np.ones(7, dtype=np.float64) / 7.0
        smooth = np.convolve(combo, k, mode="same")
        peak = float(smooth.max())
        if peak < 1.0:
            return None

        # 按文字簇强度找候选横带
        thr = peak * 0.12
        ys = np.where(smooth > thr)[0]
        if ys.size == 0:
            return None
        bands = []
        s = int(ys[0]); p = int(ys[0])
        for y in ys[1:]:
            if int(y) - p > 5:
                bands.append((s, p)); s = int(y)
            p = int(y)
        bands.append((s, p))

        # 打分：文字簇峰值 × 高度紧凑度 × 间歇性（出现频率） × 位置偏下优先
        candidates = []
        for y0, y1 in bands:
            h = y1 - y0 + 1
            val = float(smooth[y0:y1 + 1].max())
            compact = 1.0 if 15 <= h <= 130 else (0.4 if h < 15 else 0.15)
            # 恒定性硬过滤：字幕的本质是间歇性出现；presence 接近 1 的横带几乎
            # 肯定是固定元素（水印/角标/版权声明/标题），直接排除，避免 delogo
            # 打在"每帧都在"的固定小字上而漏掉真正间歇出现的台词字幕。
            band_pr = float(presence[y0:y1 + 1].mean())
            # 注意：不能用 presence 排除"恒定横带"——持续显示的字幕（如全程歌词/
            # 旁白字幕）presence≈1.0，按恒定性过滤会误杀真字幕。字幕与版权字/水印的
            # 区分交给"顶部/底部边缘排除 + 偏下 boost + 间歇性加分"共同完成：
            #   - 最顶部 5%：标题/角标等固定元素，排除
            #   - 最底部 5%：版权声明/水印等固定小字，排除
            if y1 < height * 0.05:
                continue
            if y0 > height * 0.95:
                continue
            # 出现频率越接近理想值（约 0.6，间歇性对话字幕）越加分，越接近 0（无内容）
            # 或 1（恒定水印/角标）越减分，从而把"对话字幕"从"固定水印"中区分出来。
            # 对"接近恒定（pr 很高）"做**二次方重罚**：恒定水印几乎每帧在场，其 pr≈1，
            # 若用线性惩罚不足以抵消其更高的文字簇强度，会导致区域被误选到水印上。
            pr = band_pr
            err = pr - SUBTITLE_MASK_PRESENCE_IDEAL
            # pr 越接近 1（恒定水印）惩罚越剧烈，越接近理想值（间歇字幕）越加分。
            if pr >= 0.85:
                dynamism = SUBTITLE_MASK_PRESENCE_MIN * 0.5   # 几乎恒定的水印：强烈减分
            elif pr <= 0.15:
                dynamism = SUBTITLE_MASK_PRESENCE_MIN * 0.5   # 几乎不出现：无意义
            else:
                dynamism = SUBTITLE_MASK_PRESENCE_MAX - \
                    err * err * SUBTITLE_MASK_PRESENCE_SLOPE * 3.0
            dynamism = max(SUBTITLE_MASK_PRESENCE_MIN * 0.5,
                           min(SUBTITLE_MASK_PRESENCE_MAX, dynamism))
            score = val * compact * dynamism
            if y0 > height * 0.3:
                score *= 1.3
            candidates.append((score, val, y0, y1, h, pr, dynamism))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        best_score = candidates[0][0]
        best_val = candidates[0][1]
        # 保留所有"文字簇强度达到最强带一定比例"的横带（按强度降序），覆盖
        # "旁白 + 对话 + 更高处副字幕"等多个纵向位置的字幕带，避免只打最强一条
        # 而漏掉其余位置的字幕。
        # 用 val（文字簇强度）而非 score（含出现频率加权）作阈值：低频但确实存在的
        # 副字幕带（如只在视频后半段出现的高位对话字幕）score 会因"出现频率低"被
        # 重罚而偏低，直接用 score 阈值会漏掉它。上方画面场景噪声由引擎侧的
        # "下半区 sanity 过滤"剔除，这里只按文字簇强度保底，兼顾不漏打与不过度误检。
        # 单个字幕带高度上限：超过该值视为"对话字幕在不同时间纵向浮动/多条字幕带
        # 被 cluster_peak 跨帧取最大而压成宽带"，按 smooth 剖面峰值拆分为多个紧凑
        # 子带，避免打码区域盖住半屏（用户反馈的核心问题）。
        # 主字幕带参考中心：在偏下(y0>0.3H)且出现频率达一定水平(ppr>=0.3)的候选里，
        # 选 presence 最接近理想值(0.6, 间歇对话字幕)的横带中心。用途：仅当存在明确
        # 的间歇性主字幕带时，才把"更靠下且全程恒定的固定文字/水印字条"从字幕候选中
        # 剔除——既避免它被当成字幕打码(盖住固定文字)，也避免 ASR 字幕对齐到最底部
        # 固定文字位置(用户反馈)。全程字幕(pr≈1 但与主字幕带位置一致)不会因此被排除。
        main_cy = None
        best_pr_err = 1e9
        main_y0 = None
        for (_sc, _vv, _yy0, _yy1, _hh, _ppr, _dyn) in candidates:
            if _yy0 > height * 0.3 and _ppr >= 0.3:
                _err = abs(_ppr - SUBTITLE_MASK_PRESENCE_IDEAL)
                # 平局(出现频率相同)时选更靠上的候选为主字幕带：真字幕通常比
                # 固定文字/水印更靠上，避免 main_cy 误选到更靠下的固定文字带。
                if _err < best_pr_err or (_err == best_pr_err and (_yy0 < main_y0 if main_y0 is not None else True)):
                    best_pr_err = _err
                    main_cy = (_yy0 + _yy1) / 2.0
                    main_y0 = _yy0
        max_band_h = max(18, int(height * 0.09))
        regions = []
        seen_bands = []
        for score, val, y0, y1, h, pr, dynamism in candidates:
            # 用 continue 而非 break：候选已按 score 降序，但这里按 val（文字簇强度）
            # 筛选副字幕带；若用 break，会在第一个"score 高但 val 低"的噪声带处提前
            # 退出，漏掉后面 val 更高但 score 低的副字幕带。
            if val < best_val * SUBTITLE_MASK_MULTI_RELATIVE:
                continue
            # 恒定且明显低于主字幕带的固定文字/水印字条：非间歇真字幕，剔除候选
            # （不打码、不参与 ASR 对齐；若真有全程底部字幕则与 main_cy 位置一致不命中）。
            # 阈值取 0.75：真实间歇对话字幕 pr≈0.6 远在其下不会被误杀，而全程恒定的
            # 固定文字/水印(pr≈0.8~1.0)会被排除；阈值不能太高(如 0.85)，否则合成/实测
            # 中偏低出现的恒定带(pr≈0.8)会漏过、仍被打码并拖累 ASR 对齐基准。
            if main_cy is not None and pr >= 0.75:
                cy = (y0 + y1) / 2.0
                if cy > main_cy + max(40, int(height * 0.08)):
                    continue
            # 过高横带：先按文字簇峰值剖面拆分出多个紧凑子带（贴合每处字幕位置），
            # 每个子带再独立计算横向范围与余量，区域总面积大幅下降且不漏字幕。
            if h > max_band_h:
                sub_bands = _split_tall_band(y0, y1, smooth, height, max_band_h)
            else:
                sub_bands = [(y0, y1)]
            # 子带级恒定排除：当"字幕 + 固定文字"被 cluster_peak 跨帧取最大压成同一条
            # 高候选带、_split_tall_band 才拆成多个子带时，上面的候选级排除够不着。
            # 这里对拆出的子带再过滤——恒定(pr 显著更高)且明显低于最上方子带的，判为
            # 固定文字/水印剔除（不打码、不参与 ASR 对齐）。真实间歇字幕与其浮动产生的
            # 子带 pr 相近(相差 <0.1)，不会被误杀；单子带(常规字幕)不触发本过滤。
            if len(sub_bands) > 1:
                _sb = [((s0 + s1) / 2.0, float(presence[s0:s1 + 1].mean()))
                       for (s0, s1) in sub_bands]
                _ref_cy = min(c for c, p in _sb)
                _ref_pr = min(p for c, p in _sb)
                sub_bands = [
                    (s0, s1) for (s0, s1) in sub_bands
                    if not (float(presence[s0:s1 + 1].mean()) >= 0.75
                            and float(presence[s0:s1 + 1].mean()) > _ref_pr + 0.1
                            and ((s0 + s1) / 2.0) > _ref_cy + max(40, int(height * 0.08)))
                ]
            for (sy0, sy1) in sub_bands:
                sh = sy1 - sy0 + 1
                # 与已选区域纵向重叠的横带合并（同一字幕带可能被切成多段）
                overlap = False
                for (ry0, ry1) in seen_bands:
                    if sy0 <= ry1 and ry0 <= sy1:
                        overlap = True
                        break
                if overlap:
                    continue

                # 上下扩展余量（向下略多，覆盖描边/换行/下延），确保 delogo 完整补平。
                # 子带已紧贴字幕文字，余量仅需覆盖描边/换行，不宜过大，否则区域被
                # 撑高 1.7~2.2 倍（"打码区域太大、盖住半屏"的根因之一），故收窄到 ~30%。
                up = min(36, max(10, int(sh * 0.25)))
                down = min(42, max(14, int(sh * 0.3)))
                ey0 = max(0, sy0 - up)
                ey1 = min(height - 1, sy1 + down)

                # 横向范围
                col = color_peak[ey0:ey1 + 1, :].sum(axis=0)
                col_peak = float(col.max())
                if col_peak <= 1:
                    rx0, rw = 0, width
                else:
                    cols = np.where(col > col_peak * 0.1)[0]
                    if cols.size == 0:
                        rx0, rw = 0, width
                    else:
                        cx0 = max(0, int(cols.min()) - 10)
                        cx1 = min(width - 1, int(cols.max()) + 10)
                        rx0, rw = cx0, (cx1 - cx0)
                regions.append((rx0, ey0, rw, (ey1 - ey0)))
                seen_bands.append((sy0, sy1))
        if not regions:
            return None
        return regions
    finally:
        if cap is not None:
            cap.release()


# 帧级（精细化）检测参数：判断"字幕/水印是否实际出现在区域内"的阈值与采样密度。
# 相比固定区域全程打码，开启 temporal 后只在内容出现的时段打码，画面其余时间零改动。
# 处理速度会变慢（需按时间采样判断内容在场与否），但更精细、画面更干净。
# 判断"在场"改用以字幕专属的"金色/黄色 + 白色/浅色"文字像素密度为信号（与区域/空间
# 检测一致），而非 Canny 边缘密度——因为复杂/繁忙画面在字幕横带内常年有高密度边缘，
# 用边缘会把"无字幕时段"也误判为在场，导致精细化失效（整段都被打码）。
# 字幕文字像素占区域比例超过该绝对下限视为"在场"（避免全黑/全白噪声帧）。
SUBTITLE_MASK_TEMPORAL_COLOR_RATIO = 0.003
# 捕获短句字幕的"噪声地板 → 峰值"相对下限（0~1，越小越能捕获低密度短句）。
SUBTITLE_MASK_TEMPORAL_LOW_FRAC = 0.25
# 阈值不低于噪声地板的该倍数，避免把背景噪声帧误判为在场。
SUBTITLE_MASK_TEMPORAL_NOISE_MULT = 2.0
# 帧级检测采样步长（秒）。越小定位越准，但越慢。
SUBTITLE_MASK_TEMPORAL_STEP = 0.5
# 相邻"在场"采样点合并成时间窗口的最小间距（秒）：小于该间距的相邻窗口合并。
SUBTITLE_MASK_TEMPORAL_MERGE_GAP = 0.6
# 打码窗口前后各扩展的余量（秒），避免字幕开头/结尾裁切不干净。
SUBTITLE_MASK_TEMPORAL_PAD = 0.25


def _low_percentile(values: list[float], p: float) -> float:
    """返回有序列表的低分位（如 25%）作为"背景噪声地板"的稳健估计。

    用线性插值在相邻元素间取分位；空列表返回 0。
    """
    if not values:
        return 0.0
    srt = sorted(values)
    n = len(srt)
    pos = p * (n - 1)
    lo = int(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return srt[lo] + (srt[hi] - srt[lo]) * frac


def _bimodal_threshold(values: list[float]) -> float:
    """Otsu 式双峰阈值：把密度值分成"背景"与"字幕"两簇，返回使簇内方差最小的分割点。

    若所有值几乎相等（单峰/无分割），回退到峰值的一小比例。
    """
    if not values:
        return 0.0
    lo, hi = min(values), max(values)
    if hi - lo < 1e-6:
        return hi
    # 归一化到 [0,1] 并分桶统计直方图
    nbins = min(256, max(16, len(values)))
    hist = [0] * nbins
    for v in values:
        idx = int((v - lo) / (hi - lo) * (nbins - 1) + 0.5)
        idx = max(0, min(nbins - 1, idx))
        hist[idx] += 1
    total = float(sum(hist))
    if total <= 0:
        return lo + (hi - lo) * 0.5
    # 前缀和/加权和
    sum_all = sum(v * hist[i] for i, v in enumerate((lo + (hi - lo) * i / (nbins - 1) for i in range(nbins))))
    w_b = 0.0
    s_b = 0.0
    best_var = -1.0
    best_t = lo
    for i in range(nbins):
        w_b += hist[i]
        if w_b <= 0:
            continue
        w_f = total - w_b
        if w_f <= 0:
            continue
        v = lo + (hi - lo) * i / (nbins - 1)
        s_b += v * hist[i]
        m_b = s_b / w_b
        m_f = (sum_all - s_b) / w_f
        var = w_b * w_f * (m_b - m_f) * (m_b - m_f)
        if var > best_var:
            best_var = var
            best_t = v
    return best_t


def detect_watermark_region(video: str, max_frames: int = 12) -> Optional[list[tuple[int, int, int, int]]]:
    """用 OpenCV 从源视频采样帧自动检测恒定水印/角标区域（支持多个：顶部+底部）。

    与 detect_subtitle_region 相反：字幕是间歇出现的（presence 接近 0.6），
    而水印/角标几乎每帧都在（presence 接近 1.0）。这里以"出现频率"为主信号，
    越接近恒定（pr→1）越加分，间歇出现的对话字幕会被排除。

    片源常在**顶部和底部各有一个固定水印**，因此这里返回**所有**通过恒定阈值的
    横带区域（按强度降序），而不是只挑最强一条——否则会漏掉另一个位置的水印。

    返回多个区域 [(x, y, w, h), ...]；检测失败或 OpenCV 不可用时返回 None（由
    调用方回退到固定比例区域：默认底部水印带）。
    """
    width, height = ffprobe_size(video)
    if width <= 0 or height <= 0:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    dur = ffprobe_duration(video)
    if not dur or dur <= 0:
        return None
    n = min(max_frames, max(6, int(dur)))
    times = [dur * (i + 0.5) / n for i in range(n)]

    cap = None
    try:
        cap = cv2.VideoCapture(video)
        if not cap.isOpened():
            return None
        dens = np.zeros(height, dtype=np.float64)
        presence = np.zeros(height, dtype=np.float64)
        color_acc = np.zeros((height, width), dtype=np.float64)
        frames = 0
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            b = frame[:, :, 0].astype(np.int16)
            g = frame[:, :, 1].astype(np.int16)
            r = frame[:, :, 2].astype(np.int16)
            # 金色/黄色 + 白色/浅色（水印/角标最常见配色，与字幕检测一致）
            gold = (r > 130) & (g > 110) & (b < 160) & (r - b > 50) & (g - b > 40) & (abs(r - g) < 110)
            white = (r > 170) & (g > 170) & (b > 170) & (abs(r - g) < 45) & (abs(g - b) < 45) & (abs(r - b) < 45)
            mask = gold | white
            dens += mask.sum(axis=1)
            cl = _mask_text_clusters(mask)
            presence += (cl > 3).astype(np.float64)
            color_acc += mask.astype(np.float64)
            frames += 1
        if frames == 0:
            return None
        dens /= float(frames)
        presence /= float(frames)

        # 主信号 = 出现频率（恒定水印 pr→1 加分；间歇字幕 pr≈0.6 减分）
        # 同时要求有实际内容（dens 均值 > 0）
        combo = presence.copy()
        combo[dens < 0.5] = 0.0
        k = np.ones(7, dtype=np.float64) / 7.0
        smooth = np.convolve(combo, k, mode="same")
        peak = float(smooth.max())
        if peak < 0.5:
            return None

        thr = peak * 0.7
        ys = np.where(smooth > thr)[0]
        if ys.size == 0:
            return None
        bands = []
        s = int(ys[0]); p = int(ys[0])
        for y in ys[1:]:
            if int(y) - p > 5:
                bands.append((s, p)); s = int(y)
            p = int(y)
        bands.append((s, p))

        # 打分：出现频率（恒定优先） × 文字簇密度 × 高度紧凑度
        candidates = []
        for y0, y1 in bands:
            h = y1 - y0 + 1
            val = float(dens[y0:y1 + 1].max())
            pr = float(presence[y0:y1 + 1].mean())
            # 恒定出现（pr 高）加分；间歇出现（pr 低）减分
            constancy = min(1.0, max(0.0, (pr - 0.4) / 0.6))
            compact = 1.0 if 15 <= h <= 120 else (0.4 if h < 15 else 0.2)
            score = val * constancy * compact
            candidates.append((score, val, y0, y1, h, pr))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        best_score = candidates[0][0]
        # 收集所有通过恒定阈值的横带（顶部水印 + 底部水印等多个固定元素），
        # 避免只打最强一条而漏掉另一个位置的水印/角标。
        regions = []
        seen_bands = []
        for score, val, y0, y1, h, pr in candidates:
            if score < best_score * SUBTITLE_MASK_MULTI_RELATIVE:
                break
            overlap = False
            for (ry0, ry1) in seen_bands:
                if y0 <= ry1 and ry0 <= y1:
                    overlap = True
                    break
            if overlap:
                continue
            # 上下扩展余量
            up = max(8, int(h * 0.25))
            down = max(12, int(h * 0.4))
            ey0 = max(0, y0 - up)
            ey1 = min(height - 1, y1 + down)
            # 横向范围
            col = color_acc[ey0:ey1 + 1, :].sum(axis=0)
            col_peak = float(col.max())
            if col_peak <= 1:
                rx0, rw = 0, width
            else:
                cols = np.where(col > col_peak * 0.1)[0]
                if cols.size == 0:
                    rx0, rw = 0, width
                else:
                    cx0 = max(0, int(cols.min()) - 10)
                    cx1 = min(width - 1, int(cols.max()) + 10)
                    rx0, rw = cx0, (cx1 - cx0)
            regions.append((rx0, ey0, rw, (ey1 - ey0)))
            seen_bands.append((y0, y1))
        if not regions:
            return None
        return regions
    finally:
        if cap is not None:
            cap.release()


def detect_subtitle_temporal_windows(video: str, region: tuple[int, int, int, int],
                                     max_frames: int = 600) -> Optional[list[tuple]]:
    """帧级检测：判断字幕/水印在区域内实际出现的时间窗口列表。

    在指定 region (x, y, w, h) 内，按 SUBTITLE_MASK_TEMPORAL_STEP 步长扫描整段视频，
    对每个采样点判断区域内是否有文字/水印内容（区域内"金色/黄色 + 白色/浅色"字幕文字
    像素密度超过阈值即视为在场）。将连续的"在场"点合并为时间窗口，并前后各扩一点余量后返回。

    返回 [(start, end), ...] 秒级时间窗口（局部时间轴，从 0 开始）；
    检测失败或无字幕/水印时返回 None（由调用方回退为全程打码）。
    该方式不依赖 SRT，适用于任何片源字幕/水印的精细化打码。
    """
    x, y, w, h = region
    if w <= 0 or h <= 0:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    duration = ffprobe_duration(video)
    if not duration or duration <= 0:
        return None
    vw, vh = ffprobe_size(video)
    if vw <= 0 or vh <= 0:
        return None
    # 采样点数量封顶，防止超长视频采样过密导致过慢。
    step = SUBTITLE_MASK_TEMPORAL_STEP
    n = int(duration / step) + 1
    if n > max_frames:
        # 保持封顶采样数，等比例加大步长。
        step = duration / max_frames
        n = max_frames
    x0, x1 = max(0, x), min(x + w - 1, vw - 1)
    y0, y1 = max(0, y), min(y + h - 1, vh - 1)
    box_w = max(1, x1 - x0 + 1)
    box_h = max(1, y1 - y0 + 1)

    cap = None
    try:
        cap = cv2.VideoCapture(video)
        if not cap.isOpened():
            return None
        # 逐点采集：记录每个采样点区域内"金色/黄色 + 白色/浅色"字幕文字像素占比。
        # 字幕文字多为金色/黄色/白字，而画面背景/人物即便很杂也很少大片纯金/纯白像素，
        # 用该信号判断字幕是否在场远比 Canny 边缘可靠（边缘会被繁忙背景常年拉高）。
        present = []  # (t, score)
        hb = StageBeat("字幕时间窗检测")
        for i in range(n):
            # 每个采样点算一次「真实推进」，按 HB_MIN_INTERVAL_S 节流发 STAGE。
            # 这条循环最多 600 个 seek+read+半屏 numpy，长视频实测 15-45 分钟，
            # 原来整段一个字都不发 → 撞上 30 分钟看门狗（F171 同类）。
            hb.beat(i + 1, n)
            t = min(duration - 0.01, i * step)
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            b = frame[y0:y1 + 1, x0:x1 + 1, 0].astype(np.int16)
            g = frame[y0:y1 + 1, x0:x1 + 1, 1].astype(np.int16)
            r = frame[y0:y1 + 1, x0:x1 + 1, 2].astype(np.int16)
            # 金色/黄色字幕（R 高、G 高、B 低，R/G 接近）
            gold = (r > 130) & (g > 110) & (b < 160) & (r - b > 50) & \
                   (g - b > 40) & (abs(r - g) < 110)
            # 白色/浅色字幕
            white = (r > 170) & (g > 170) & (b > 170) & (abs(r - g) < 45) & \
                    (abs(g - b) < 45) & (abs(r - b) < 45)
            mask = gold | white
            density = float(mask.sum()) / float(box_w * box_h)
            present.append((t, density))
        if not present:
            return None
        scores = [s for _, s in present]
        peak = max(scores)
        if peak <= 1e-6:
            return None
        # 在场阈值：用"双峰(背景/字幕)分割"自适应确定，鲁棒地应对不同画面。
        # 密度值大致形成两个簇：背景帧(密度≈噪声地板，较低) 与 字幕帧(密度较高)。
        # 用 Otsu 式穷举找到使两类簇内方差最小的分割点，比固定倍率更稳：
        #   - 背景很杂时（噪声地板高），阈值自动抬高，避免把整段误判为在场；
        #   - 字幕较长/密度较高时，阈值自动落到字幕/背景的分界。
        thr = _bimodal_threshold(scores)
        # Otsu 只看两簇，当画面同时存在"长句字幕(高密度)"与"短句字幕(较低密度)"时，
        # 阈值会被高密度簇拉高，导致短句被漏检。额外用"背景噪声地板 + 峰值小比例"给出
        # 一个更低的下限，取两者较小值，从而也能捕获短句字幕；再保证不低于噪声地板
        # 的固定倍数，避免把背景噪声帧误判为在场。
        # 噪声地板用低分位（10%分位）估计，避免被"字幕在场帧"和"短句字幕"污染。
        noise_floor = _low_percentile(scores, 0.10)
        low_thr = noise_floor + (peak - noise_floor) * SUBTITLE_MASK_TEMPORAL_LOW_FRAC
        thr = min(thr, low_thr)
        thr = max(thr, noise_floor * SUBTITLE_MASK_TEMPORAL_NOISE_MULT)
        # 双峰分割可能偏低，额外保证不低于绝对下限（避免纯噪声帧被误判）。
        thr = max(thr, SUBTITLE_MASK_TEMPORAL_COLOR_RATIO)
        # 连续在场点 → 时间窗口（窗口内若个别点低于阈值但间距小，予以补齐）。
        in_on = False
        cur_start = 0.0
        last_on_t = -1e9
        windows = []
        for t, s in present:
            on = s >= thr
            if on:
                if not in_on:
                    cur_start = t
                    in_on = True
                last_on_t = t
            else:
                # 短暂掉线（间距小于 merge_gap）视为仍在场，保持窗口。
                if in_on and (t - last_on_t) <= SUBTITLE_MASK_TEMPORAL_MERGE_GAP:
                    continue
                if in_on:
                    windows.append((cur_start, last_on_t))
                    in_on = False
        if in_on:
            windows.append((cur_start, last_on_t))
        if not windows:
            return None
        # 合并间距过小的相邻窗口，并扩展余量、裁剪到时长内。
        merged = []
        for s, e in windows:
            if merged and s - merged[-1][1] <= SUBTITLE_MASK_TEMPORAL_MERGE_GAP:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append([s, e])
        result = []
        for s, e in merged:
            result.append((max(0.0, s - SUBTITLE_MASK_TEMPORAL_PAD),
                           min(duration, e + SUBTITLE_MASK_TEMPORAL_PAD)))
        return result
    finally:
        if cap is not None:
            cap.release()


# 空间精细化（仅字幕显示区域）检测参数：
# 在 temporal 已定位的每个时间窗口内，进一步找出该窗口字幕文字实际占用的
# 横向范围，只对这些小块区域打码，而不把整条横带都盖住。
# 单窗口内采样帧数上限（越多越稳，但越慢）。
SUBTITLE_MASK_SPATIAL_MAX_FRAMES = 5
# 子区域横向检测阈值（相对该窗口最大列内容得分的比例）。
SUBTITLE_MASK_SPATIAL_CONTRAST_RATIO = 0.12


def detect_subtitle_spatial_regions(video: str, region: tuple[int, int, int, int],
                                    temporal_windows: list[tuple]) -> Optional[list[tuple]]:
    """对每个时间窗口，在横带区域内进一步检测字幕文字实际占用的横向范围。

    region: 整体横带区域 (x, y, w, h)（源分辨率，temporal 检测所用同一区域）。
    temporal_windows: [(start, end), ...] 源时间窗口（秒）。

    返回 [(start, end, x, w), ...]：每个窗口对应的文字子区域 (x, w) 为该窗口
    字幕文字实际占用的横向范围（x 为绝对列坐标，w 为宽度，均源分辨率）。
    检测失败或无内容返回 None（由调用方回退为整条横带打码）。
    """
    x, y, w, h = region
    if w <= 0 or h <= 0 or not temporal_windows:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    vw, vh = ffprobe_size(video)
    if vw <= 0 or vh <= 0:
        return None
    x0, x1 = max(0, x), min(x + w - 1, vw - 1)
    y0, y1 = max(0, y), min(y + h - 1, vh - 1)
    band_w = max(1, x1 - x0 + 1)
    cap = None
    try:
        cap = cv2.VideoCapture(video)
        if not cap.isOpened():
            return None
        result = []
        for (s, e) in temporal_windows:
            # 时间窗口本身已含前后 PAD 余量（余量处可能无字幕），空间检测需在窗口
            # **内部**采样，避免采到无字幕的余量端点。收敛到窗口中心的核心区间。
            inner_s = s + SUBTITLE_MASK_TEMPORAL_PAD
            inner_e = e - SUBTITLE_MASK_TEMPORAL_PAD
            if inner_e <= inner_s:
                inner_s, inner_e = s, e
            mid = (inner_s + inner_e) / 2.0
            dur = max(0.05, inner_e - inner_s)
            # 采样帧数取上限（不因 dur 取整而缩水），保证能覆盖文字横向全貌。
            n = min(SUBTITLE_MASK_SPATIAL_MAX_FRAMES,
                    max(2, int(round(dur / 0.5)) + 1))
            times = [max(0.0, mid + (i - (n - 1) / 2.0) * (dur / max(1, n - 1)))
                     for i in range(n)]
            col_acc = np.zeros(band_w, dtype=np.float64)
            any_color = False
            for t in times:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                b = frame[y0:y1 + 1, x0:x1 + 1, 0].astype(np.int16)
                g = frame[y0:y1 + 1, x0:x1 + 1, 1].astype(np.int16)
                r = frame[y0:y1 + 1, x0:x1 + 1, 2].astype(np.int16)
                gold = (r > 130) & (g > 110) & (b < 160) & (r - b > 50) & \
                       (g - b > 40) & (abs(r - g) < 110)
                white = (r > 170) & (g > 170) & (b > 170) & (abs(r - g) < 45) & \
                        (abs(g - b) < 45) & (abs(r - b) < 45)
                mask = gold | white
                if bool(mask.any()):
                    any_color = True
                col_acc += mask.sum(axis=0)
            if not any_color:
                # 该窗口未检出彩色字幕，用灰度边缘兜底定位文字横向范围。
                for t in times:
                    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        continue
                    gray = cv2.cvtColor(frame[y0:y1 + 1, x0:x1 + 1],
                                        cv2.COLOR_BGR2GRAY)
                    edges = cv2.Canny(gray, 60, 160)
                    col_acc += edges.sum(axis=0)
            peak = float(col_acc.max())
            if peak <= 1e-6:
                continue
            cols = np.where(col_acc > peak * SUBTITLE_MASK_SPATIAL_CONTRAST_RATIO)[0]
            if cols.size == 0:
                continue
            pad = max(8, int(w * 0.02))
            sx = max(0, x0 + int(cols.min()) - pad)
            ex = min(vw - 1, x0 + int(cols.max()) + pad)
            result.append((s, e, sx, ex - sx + 1))
        return result if result else None
    finally:
        if cap is not None:
            cap.release()


# SRT 时间轴驱动的动态字幕区域检测参数：
# 每个 SRT 字幕窗口内抽帧数（越多越稳，但越慢）。SRT 时间点已经标注了
# "字幕/对话/旁白"出现的时刻，只需在这些时刻抽帧定位字幕文字的实际紧凑位置，
# 无需对整段视频逐帧扫描，检测成本远低于 temporal 的全程采样。
SUBTITLE_MASK_DYNAMIC_FRAMES = 3
# 动态抽帧时在窗口内取样的相对位置（避开首尾过渡帧）。
SUBTITLE_MASK_DYNAMIC_FRAC = (0.35, 0.5, 0.65)
# 动态检测的纵向搜索带：字幕/对话/旁白几乎都在画面下半区，这里限定在下半区
# 内搜索，避免把顶部标题/角标误检为字幕，也减少无关区域的处理量。
SUBTITLE_MASK_DYNAMIC_SEARCH_BOTTOM_RATIO = 0.45


def detect_subtitle_dynamic_regions(video: str, srt: str) -> Optional[list[tuple]]:
    """SRT 时间轴驱动的动态字幕区域检测（每窗口紧凑区域）。

    相比"静态单区域 + 全程打码"与"全时间轴逐帧 temporal 检测"，本方案：
      - 只在 SRT 标注的字幕/对话/旁白出现的时刻抽帧定位，避免逐帧全视频扫描
        （高效，成本远低于 temporal 的 0.5s 步长全程采样）；
      - 每个字幕窗口用自己在该时刻检测到的紧凑文字外接框 (x, y, w, h)，字幕在
        不同时间位于不同纵向位置（旁白 vs 对话）时各自准确覆盖，不会把多个位置
        合并成一条宽大横带（解决"打码区域太大、盖住半屏"）；
      - 无字幕的时间（SRT 无记录）不打码，避免"没字幕也打码"；
      - 用字幕专属的"金色/黄色 + 白色/浅色"文字色做掩码，对金色/黄色短剧字幕可靠。

    srt: 源视频 SRT（ASR 选点阶段已产出，标注对话/旁白出现时刻）。
    返回 [(src_s, src_e, x, y, w, h), ...]：每个 SRT 窗口对应的紧凑字幕区域
    （源时间轴 + 源分辨率绝对坐标）；检测失败或无 SRT 返回 None。
    """
    records = read_srt(srt) if srt and os.path.isfile(srt) else []
    if not records:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    vw, vh = ffprobe_size(video)
    if vw <= 0 or vh <= 0:
        return None
    # 纵向搜索带：画面下半区（字幕常驻区），并适当向上留余量。
    y_top = int(vh * (1.0 - SUBTITLE_MASK_DYNAMIC_SEARCH_BOTTOM_RATIO)) - 20
    y_top = max(0, y_top)

    cap = None
    result = []
    try:
        cap = cv2.VideoCapture(video)
        if not cap.isOpened():
            return None
        # 每条 SRT cue 都要 seek + 抽 2~3 帧 + 全宽 numpy 掩码；20 分钟剧实测
        # 800-1500 条 ≈ 15-40 分钟全程静默（F171 同类隐患），按推进节流发心跳。
        hb = StageBeat("动态字幕区域检测")
        for idx, rec in enumerate(records, 1):
            hb.beat(idx, len(records))
            s = float(rec["start"])
            e = float(rec["end"])
            if e <= s:
                continue
            # 窗口内抽样时刻（相对位置，避开首尾过渡帧）。
            times = [s + (e - s) * f for f in SUBTITLE_MASK_DYNAMIC_FRAC]
            times = times[:SUBTITLE_MASK_DYNAMIC_FRAMES]
            mask_acc = None
            any_text = False
            for t in times:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                sub = frame[y_top:vh, :, :]
                b = sub[:, :, 0].astype(np.int16)
                g = sub[:, :, 1].astype(np.int16)
                r = sub[:, :, 2].astype(np.int16)
                # 金色/黄色字幕（R 高、G 高、B 低，R/G 接近）
                gold = (r > 130) & (g > 110) & (b < 160) & (r - b > 50) & \
                       (g - b > 40) & (abs(r - g) < 110)
                # 白色/浅色字幕
                white = (r > 170) & (g > 170) & (b > 170) & (abs(r - g) < 45) & \
                        (abs(g - b) < 45) & (abs(r - b) < 45)
                m = gold | white
                if not bool(m.any()):
                    continue
                any_text = True
                if mask_acc is None:
                    mask_acc = m.astype(np.float64)
                else:
                    mask_acc += m.astype(np.float64)
            if not any_text or mask_acc is None:
                continue
            # 纵向：用「文字簇强度」而非原始像素投影作主信号。字幕文字带每一行总有
            # 多个横向分离的文字笔画簇（每个字一个簇），而画面中大块浅色/暖色背景
            # （人物、家具、灯光）虽能命中颜色掩码，但一行内文字簇数量很少。若用
            # 像素投影，整段被误判为文字的背景行都会被圈进来，导致区域高度膨胀到
            # 占屏高 40%~55%（“打码区域太大、盖住半屏”的根因）。
            mask_bool = (mask_acc > 0).astype(bool)
            cl_rows = _mask_text_clusters(mask_bool).astype(np.float64)
            rpeak = float(cl_rows.max())
            if rpeak <= 0:
                continue
            # 聚类阈值用文字簇相对峰值（30%），聚焦文字主带，排除只命中一两个簇的
            # 稀疏误判行（背景/装饰）。同时按 6px 间隙把离散簇行聚成子带，避免跨帧
            # 取 min/max 把字幕在不同帧的纵向浮动范围整体压成一条宽带。
            thr = rpeak * 0.30
            ys = np.where(cl_rows >= thr)[0]
            if ys.size == 0:
                continue
            bands = []
            bs = int(ys[0]); bp = int(ys[0])
            for y in ys[1:]:
                if int(y) - bp > 6:
                    bands.append((bs, bp)); bs = int(y)
                bp = int(y)
            bands.append((bs, bp))
            # 单条子带高度上限约屏高 9%，超出按文字簇剖面峰值拆分，避免半屏宽带。
            max_band_h = max(18, int(vh * 0.09))
            sub_regions = []
            for (sy0, sy1) in bands:
                sy0 = int(sy0); sy1 = int(sy1)
                bh = sy1 - sy0 + 1
                if bh > max_band_h:
                    sub = _split_tall_band(sy0, sy1, cl_rows, cl_rows.shape[0], max_band_h)
                else:
                    sub = [(sy0, sy1)]
                for (b0, b1) in sub:
                    b0 = int(b0); b1 = int(b1)
                    yy0 = y_top + b0
                    yy1 = y_top + b1
                    # 横向：按行投影取文字列范围。
                    cols = mask_acc[b0:b1 + 1, :].sum(axis=0)
                    cpeak = float(cols.max())
                    if cpeak <= 0:
                        continue
                    cs = np.where(cols > cpeak * 0.12)[0]
                    if cs.size == 0:
                        continue
                    # 文字外接框加小余量（覆盖描边/换行），并裁剪到画面内。
                    pad = max(6, int((yy1 - yy0) * 0.15))
                    y0 = max(0, yy0 - pad)
                    y1 = min(vh - 1, yy1 + pad)
                    x0 = max(0, int(cs.min()) - pad)
                    x1 = min(vw - 1, int(cs.max()) + pad)
                    hh = y1 - y0 + 1
                    ww = x1 - x0 + 1
                    if hh <= 0 or ww <= 0:
                        continue
                    sub_regions.append((s, e, x0, y0, ww, hh))
            if not sub_regions:
                continue
            # 同一窗口内若出现多个子带（旁白/对话分处不同高度），取文字区域最大的
            # 主字幕带作为该窗口的紧凑区域，避免一个窗口塞入多个重叠大框。
            best = max(sub_regions, key=lambda it: it[4] * it[5])
            x0, y0, ww, hh = best[2], best[3], best[4], best[5]
            # 去重相邻窗口的同一位置区域（纵向重叠则合并时间窗，避免重复打码）。
            if result and result[-1][2] == x0 and result[-1][3] == y0 \
                    and result[-1][4] == ww and result[-1][5] == hh \
                    and s <= result[-1][1] + 0.5:
                result[-1] = (result[-1][0], max(result[-1][1], e), x0, y0, ww, hh)
            else:
                result.append((s, e, x0, y0, ww, hh))
        return result if result else None
    finally:
        if cap is not None:
            cap.release()


def _parse_subtitle_mask_config(raw: str | None) -> dict | None:
    """解析 --subtitle-mask 参数（JSON），未启用返回 None。"""
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None
    return cfg


def _source_intervals_to_local_intervals(src_intervals: list[tuple], seg_times: list[tuple],
                                         scale: float = 1.0) -> list[tuple]:
    """把源时间轴区间列表转换为切片局部时间轴（从 0 开始）的区间列表。

    与 _source_intervals_to_local_enable 逻辑一致，但返回 [(start, end), ...] 列表
    而非 enable 表达式，便于逐区域构建各自的时间窗口。
    """
    if not src_intervals:
        return []
    intervals = []
    offset = 0.0
    for start, end in seg_times:
        for s0, e0 in src_intervals:
            s = max(s0, start)
            e = min(e0, end)
            if e > s:
                intervals.append(((s - start) / scale + offset, (e - start) / scale + offset))
        offset += max(0.0, (end - start) / scale)
    if not intervals:
        return []
    intervals.sort()
    merged = []
    for s, e in intervals:
        if merged and s <= merged[-1][1] + 0.4:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append([s, e])
    return [(s, e) for (s, e) in merged]


def _scale_region(region: tuple, cfg: dict, width: int, height: int) -> tuple:
    """把单个检测分辨率下的区域等比缩放到当前切片分辨率。

    region: (x, y, w, h) 基于 __detect_w/__detect_h 检测分辨率。
    cfg: 含 __detect_w/__detect_h；若未记录或与当前分辨率一致，直接返回原坐标。
    """
    x, y, w, h = region
    dw = int(cfg.get("__detect_w") or 0)
    dh = int(cfg.get("__detect_h") or 0)
    if dw > 0 and dh > 0 and (dw != width or dh != height):
        nx = int(round(x * width / dw))
        ny = int(round(y * height / dh))
        nw = int(round(w * width / dw))
        nh = int(round(h * height / dh))
        return (nx, ny, nw, nh)
    return (x, y, w, h)


def _mask_enable_expr(intervals: list[tuple]) -> str:
    """把区间列表合并为 enable 表达式。"""
    terms = [f"between(t,{s:.3f},{e:.3f})" for s, e in intervals]
    return "+".join(terms)


def _source_intervals_to_local_enable(src_intervals: list[tuple], seg_times: list[tuple],
                                      scale: float = 1.0) -> str:
    """把源时间轴上的区间列表转换为切片局部时间轴（从 0 开始）的 enable 表达式。

    src_intervals: 源时间轴上的 [(start, end), ...]，如 SRT 字幕时段或帧级检测到的
        字幕/水印在场时段。
    seg_times: 按拼接顺序排列的源时间段 [(start, end), ...]，与 build_clip_subtitle 一致。
    scale: 输出时间轴缩放因子（>1 表示切片时对视频做了变速压缩，如去重 mode 的
        setpts 变速；源时间 t 对应输出画面时间 t/scale）。默认 1 不缩放（普通/快速模式）。
    返回局部 enable 表达式；该切片内无内容则返回 ""。
    """
    if not src_intervals:
        return ""
    intervals = []
    offset = 0.0
    for start, end in seg_times:
        for s0, e0 in src_intervals:
            s = max(s0, start)
            e = min(e0, end)
            if e > s:
                intervals.append(((s - start) / scale + offset, (e - start) / scale + offset))
        offset += max(0.0, (end - start) / scale)
    if not intervals:
        return ""
    intervals.sort()
    merged = []
    for s, e in intervals:
        if merged and s <= merged[-1][1] + 0.4:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append([s, e])
    return _mask_enable_expr(merged)


def _spatial_windows_to_local(src_windows: list[tuple], seg_times: list[tuple],
                              cfg: dict, width: int, scale: float = 1.0) -> list[tuple]:
    """把空间精细化窗口（源时间轴 + 源分辨率子区域）转换为切片局部坐标。

    src_windows: [(源_start, 源_end, 源_x, 源_w), ...]，源_x 为绝对列坐标（源分辨率）。
    seg_times: 切片源时间段 [(start, end), ...]。
    cfg: 打码配置（含 __detect_w/__detect_h 用于把源分辨率子区域等比缩放到切片分辨率）。
    width: 切片分辨率宽度。

    返回 [(局部_start, 局部_end, 局部_x, 局部_w), ...]，供 build_subtitle_mask_filter_multi 使用。
    """
    dw = int(cfg.get("__detect_w", 0))
    # 去重 hflip 镜像：子区域 x 需按画面宽度镜像（与整条横带打码的镜像处理一致）。
    hflip = bool(cfg.get("__hflip"))
    out = []
    for (s0, e0, sx, sw) in src_windows:
        if dw > 0 and dw != width:
            ax = int(round(sx * width / dw))
            aw = max(1, int(round(sw * width / dw)))
        else:
            ax = sx
            aw = sw
        if hflip:
            ax = max(0, width - ax - aw)
        if ax >= width or ax + aw <= 0:
            continue
        offset = 0.0
        for start, end in seg_times:
            ls = max(s0, start)
            le = min(e0, end)
            if le > ls:
                out.append(((ls - start) / scale + offset, (le - start) / scale + offset, ax, aw))
            offset += max(0.0, (end - start) / scale)
    # 去重/合并相邻（同子区域）局部区间
    out.sort()
    result = []
    for s, e, x, w in out:
        if result and abs(result[-1][0] - s) < 0.01 and result[-1][2] == x and result[-1][3] == w:
            result[-1] = (result[-1][0], max(result[-1][1], e), x, w)
        else:
            result.append((s, e, x, w))
    return result


def _dynamic_windows_to_local(src_windows: list[tuple], seg_times: list[tuple],
                                   cfg: dict, width: int, height: int,
                                   scale: float = 1.0) -> list[tuple]:
    """把 SRT 驱动的动态字幕窗口（源时间轴 + 源分辨率紧凑区域）转换为切片局部坐标。

    src_windows: [(源_s, 源_e, 源_x, 源_y, 源_w, 源_h), ...]，每个窗口有自己的
        紧凑文字外接框（源分辨率绝对坐标）。
    seg_times: 切片源时间段 [(start, end), ...]。
    cfg: 打码配置（含 __detect_w/__detect_h 用于把源分辨率区域等比缩放到切片分辨率）。
    width/height: 切片分辨率尺寸。
    scale: 去重变速因子（>1 表示变速压缩）。

    返回 [(局部_s, 局部_e, 局部_x, 局部_y, 局部_w, 局部_h), ...]。
    """
    dw = int(cfg.get("__detect_w", 0))
    dh = int(cfg.get("__detect_h", 0))
    hflip = bool(cfg.get("__hflip"))
    out = []
    for (s0, e0, sx, sy, sw, sh) in src_windows:
        if dw > 0 and dh > 0 and (dw != width or dh != height):
            ax = int(round(sx * width / dw))
            ay = int(round(sy * height / dh))
            aw = max(1, int(round(sw * width / dw)))
            ah = max(1, int(round(sh * height / dh)))
        else:
            ax, ay, aw, ah = sx, sy, sw, sh
        if hflip:
            ax = max(0, width - ax - aw)
        if ax >= width or ax + aw <= 0 or ay >= height or ay + ah <= 0:
            continue
        offset = 0.0
        for start, end in seg_times:
            ls = max(s0, start)
            le = min(e0, end)
            if le > ls:
                out.append(((ls - start) / scale + offset, (le - start) / scale + offset,
                            ax, ay, aw, ah))
            offset += max(0.0, (end - start) / scale)
    # 去重/合并相邻（同区域）局部区间
    out.sort()
    result = []
    for s, e, x, y, w, h in out:
        if result and abs(result[-1][0] - s) < 0.01 and result[-1][2] == x \
                and result[-1][3] == y and result[-1][4] == w and result[-1][5] == h:
            result[-1] = (result[-1][0], max(result[-1][1], e), x, y, w, h)
        else:
            result.append((s, e, x, y, w, h))
    return result


def build_subtitle_mask_enable(src_srt: str, seg_times: list[tuple], offset: float = 0.0,
                               scale: float = 1.0) -> str:
    """根据切片源时间段，从源 SRT 生成打码区间（局部时间轴，从 0 开始）。

    seg_times: 按拼接顺序排列的源时间段 [(start, end), ...]，与 build_clip_subtitle 一致。
    生成的区间时间轴与切片成品一致（从 0 开始），可直接用于 overlay/crop 的 enable。
    返回 "" 表示该切片内无字幕（无需打码）。

    offset: 字幕时间轴整体偏移（秒）。用于校正 ASR 字幕时间与画面实际字幕的偏差：
      画面字幕比 SRT 晚出现（字幕滞后）时传正值延后打码；早出现时传负值提前打码。
      默认 0 不偏移。
    """
    records = read_srt(src_srt)
    if not records:
        return ""
    if offset:
        return _source_intervals_to_local_enable(
            [(float(r["start"]) + offset, float(r["end"]) + offset) for r in records], seg_times, scale)
    return _source_intervals_to_local_enable(
        [(float(r["start"]), float(r["end"])) for r in records], seg_times, scale)


def _subtitle_mask_area(cfg: dict, width: int, height: int) -> tuple[int, int, int, int]:
    """根据配置计算打码区域 (x, y, w, h)，均为整数像素。

    支持两种定位方式：
      - 默认比例定位：底部横带，width_ratio / height_ratio / bottom_ratio 相对视频宽高。
      - 绝对定位：显式提供 x / y / width / height 时直接使用（可覆盖任意位置）。
    返回的区域会被裁剪回视频边界内。
    """
    if width <= 0 or height <= 0:
        return 0, 0, 0, 0

    def _f(key, default):
        try:
            v = cfg.get(key)
            if v is None or v == "":
                return default
            return float(v)
        except (TypeError, ValueError):
            return default

    if "x" in cfg and "y" in cfg and ("width" in cfg or "w" in cfg) and ("height" in cfg or "h" in cfg):
        x = int(_f("x", 0))
        y = int(_f("y", 0))
        w = int(_f("width", _f("w", 0)))
        h = int(_f("height", _f("h", 0)))
        # 若区域是按某个检测分辨率得到的，而当前切片分辨率不同（如去重/转场裁切），
        # 按比例等比缩放到当前分辨率，避免打码区域错位。
        dw = int(_f("__detect_w", 0))
        dh = int(_f("__detect_h", 0))
        if dw > 0 and dh > 0 and (dw != width or dh != height):
            x = int(round(x * width / dw))
            y = int(round(y * height / dh))
            w = int(round(w * width / dw))
            h = int(round(h * height / dh))
    else:
        w = int(width * _f("width_ratio", SUBTITLE_MASK_WIDTH_RATIO))
        h = int(height * _f("height_ratio", SUBTITLE_MASK_HEIGHT_RATIO))
        x = int((width - w) / 2)
        y = int(height - h - height * _f("bottom_ratio", SUBTITLE_MASK_BOTTOM_RATIO))

    # 边界裁剪
    if w <= 0 or h <= 0:
        return 0, 0, 0, 0
    x = max(0, min(x, width - 1))
    y = max(0, min(y, height - 1))
    w = min(w, width - x)
    h = min(h, height - y)
    return x, y, w, h


def subtitle_mask_bottom_margin(cfg: dict, width: int, height: int) -> int:
    """计算源字幕打码区域底边到视频底部的像素距离，供 ASR 字幕对齐到打码区域使用。

    开启源字幕对齐时，把 ASR 字幕的 MarginV 设为该值，使新烧录字幕默认落在
    源字幕打码区域内、与被打掉的源字幕位置重合。若区域计算失败返回 -1（调用方
    回退到默认底边距）。

    对齐基准优先取**实际用于打码的字幕区域**的底边，而非固定比例区域：
    - 有 SRT 动态窗口（__dynamic_windows）时，取覆盖时长最长的“主字幕带”底边
      （源字幕最常出现的纵向位置），否则字幕会落到与被打掉源字幕完全不同的
      高度（“ASR 字幕没盖住源字幕/位置错位”的根因）。
    - 其次取多区域（__regions）中最底部字幕带的底边。
    - 均无时回退到 _subtitle_mask_area 的固定区域。
    """
    if width <= 0 or height <= 0:
        return -1

    # ① SRT 动态窗口：把源分辨率窗口换算到当前分辨率，取覆盖时长最长的主字幕带底边。
    dyn = cfg.get("__dynamic_windows")
    if dyn:
        dw = int(cfg.get("__detect_w", 0))
        dh = int(cfg.get("__detect_h", 0))
        cand = []
        for (s0, e0, _sx, sy, _sw, sh) in dyn:
            if dw > 0 and dh > 0 and (dw != width or dh != height):
                ay = int(round(sy * height / dh))
                ah = max(1, int(round(sh * height / dh)))
            else:
                ay, ah = int(sy), int(sh)
            if ay >= height or ay + ah <= 0:
                continue
            cand.append(((ay + ah) * (e0 - s0), ay + ah))
        if cand:
            # 覆盖时长最长的窗口 = 源字幕主带；取其次数加权后的平均底边更稳。
            total = sum(c for c, _ in cand)
            if total > 0:
                bottom = int(round(sum(b * c for c, b in cand) / total))
                return max(0, height - bottom)

    # ② 多区域打码：取最底部区域（通常为主对话字幕带）的底边。
    regions = cfg.get("__regions")
    if regions:
        dw = int(cfg.get("__detect_w", 0))
        dh = int(cfg.get("__detect_h", 0))
        bottoms = []
        for (sx, sy, sw, sh) in regions:
            if dw > 0 and dh > 0 and (dw != width or dh != height):
                ay = int(round(sy * height / dh))
                ah = max(1, int(round(sh * height / dh)))
            else:
                ay, ah = int(sy), int(sh)
            if ay < height and ay + ah > 0:
                bottoms.append(ay + ah)
        if bottoms:
            return max(0, height - max(bottoms))

    # ③ 回退到固定比例/绝对区域。
    x, y, w, h = _subtitle_mask_area(cfg, width, height)
    if w <= 0 or h <= 0:
        return -1
    return max(0, height - (y + h))


def _merge_regions(regions: list[tuple], gap: int = 30) -> list[tuple]:
    """把纵向重叠或相邻（间距 <= gap px）的区域合并为一个。

    多横带检测对相邻很近的字幕带分别扩展上下余量后，区域可能互相重叠（如"旁白"
    与"对话"带只隔几十像素）。重叠区域会被重复打码，虽不影响正确性但浪费且可能
    产生叠加痕迹。这里按纵向合并重叠/相邻区域，横向取并集。
    regions: [(x, y, w, h), ...]。返回合并后的区域列表。
    """
    if not regions:
        return []
    # 按 y 排序
    rs = sorted([(int(r[1]), int(r[0]), int(r[2]), int(r[3])) for r in regions])  # (y, x, w, h)
    merged = [list(rs[0])]
    for (y, x, w, h) in rs[1:]:
        last = merged[-1]
        last_y, last_x, last_w, last_h = last
        # 重叠或相邻
        if y <= last_y + last_h + gap:
            new_y0 = min(last_y, y)
            new_y1 = max(last_y + last_h, y + h)
            new_x0 = min(last_x, x)
            new_x1 = max(last_x + last_w, x + w)
            merged[-1] = [new_y0, new_x0, new_x1 - new_x0, new_y1 - new_y0]
        else:
            merged.append([y, x, w, h])
    # 转回 (x, y, w, h)
    return [(r[1], r[0], r[2], r[3]) for r in merged]


def _scale_regions(regions: list[tuple], cfg: dict, width: int, height: int) -> list[tuple]:
    """把检测分辨率下得到的多区域坐标等比缩放到当前切片分辨率。

    regions: [(x, y, w, h), ...]，基于 __detect_w/__detect_h 检测分辨率。
    若未记录检测分辨率或与当前分辨率一致，直接返回原坐标。
    """
    dw = int(cfg.get("__detect_w") or 0)
    dh = int(cfg.get("__detect_h") or 0)
    if dw > 0 and dh > 0 and (dw != width or dh != height):
        out = []
        for (x, y, w, h) in regions:
            nx = int(round(x * width / dw))
            ny = int(round(y * height / dh))
            nw = int(round(w * width / dw))
            nh = int(round(h * height / dh))
            out.append((nx, ny, nw, nh))
        return out
    return list(regions)


def build_subtitle_mask_filter(cfg: dict, enable: str) -> str:
    """构造源字幕打码 filter_complex 片段（基于 [0:v] 输入，输出标签 [masked]）。

    打码样式：delogo（去字幕/去水印，智能插值，默认）/ mosaic（马赛克）/
    blur（模糊）/ fill（纯色块）。
    enable 非空时仅在字幕时段生效；为空表示全程打码。
    """
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT
    # 区域坐标在调用方预先按实际分辨率计算好，避免 filter 里写表达式
    x = int(cfg.get("__x", 0))
    y = int(cfg.get("__y", 0))
    w = int(cfg.get("__w", 0))
    h = int(cfg.get("__h", 0))
    if w <= 0 or h <= 0:
        return ""
    en = f":enable='{enable}'" if enable else ""

    if style == "delogo":
        # delogo 智能插值：用区域周围像素补平字幕，接近"去水印/去字幕"效果，视觉最自然。
        # 注：部分 ffmpeg 构建（如 Alpine 5.1）的 delogo 未编译 band 选项，这里只传 x/y/w/h。
        return f"[0:v]delogo=x={x}:y={y}:w={w}:h={h}{en}[vout]"
    if style == "mosaic":
        block = int(cfg.get("block") or SUBTITLE_MASK_BLOCK)
        block = max(2, min(64, block))
        bw = max(1, w // block)
        bh = max(1, h // block)
        return (
            f"[0:v]split[src][sub];"
            f"[sub]crop={w}:{h}:{x}:{y},scale={bw}:{bh},scale={w}:{h}"
            f":flags=neighbor[masked];"
            f"[src][masked]overlay={x}:{y}{en}[vout]"
        )
    if style == "blur":
        radius = int(cfg.get("blur_radius") or SUBTITLE_MASK_BLUR_RADIUS)
        radius = max(2, min(11, radius))  # boxblur chroma_param 上限 11
        return (
            f"[0:v]split[src][sub];"
            f"[sub]crop={w}:{h}:{x}:{y},boxblur={radius}:1[masked];"
            f"[src][masked]overlay={x}:{y}{en}[vout]"
        )
    if style == "gblur":
        # 高斯模糊：比 boxblur 更柔和、视觉更自然，且能盖死密集多行字幕。
        sigma = int(cfg.get("blur_sigma") or SUBTITLE_MASK_GBLUR_SIGMA)
        sigma = max(2, min(32, sigma))
        return (
            f"[0:v]split[src][sub];"
            f"[sub]crop={w}:{h}:{x}:{y},gblur=sigma={sigma}[masked];"
            f"[src][masked]overlay={x}:{y}{en}[vout]"
        )
    # fill：纯色块直接盖住
    color = str(cfg.get("color") or "black")
    return f"[0:v]drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill{en}[vout]"


def build_subtitle_mask_filter_multi(cfg: dict, windows: list[tuple],
                                     y: int, h: int, width: int) -> str:
    """构造「仅字幕显示区域」多窗口打码 filter_complex（基于 [0:v]，输出 [vout]）。

    windows: [(local_s, local_e, x, w), ...]，局部时间轴（从 0 开始）与切片分辨率
        坐标；每个窗口只在各自时间段、各自横向子区域打码，而不是整条横带都盖住。
        x 为切片分辨率下的绝对列坐标。
    y/h: 横带区域在切片分辨率的纵向位置与高度（各窗口纵向一致，字幕单行高度固定）。
    width: 视频宽度（用于边界裁剪）。

    各样式实现：
      delogo 直接串联多个 delogo（各带 enable）；
      mosaic/blur 用多路 split+crop+overlay 分支链式叠加；
      fill 串联多个 drawbox（各带 enable）。
    """
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT

    def _clip(x, w, width):
        x = max(0, x)
        w = max(1, min(w, width - x))
        return x, w

    items = []
    for (s, e, x, w) in windows:
        x, w = _clip(x, w, width)
        if w <= 0:
            continue
        items.append((max(0.0, s), max(0.0, e), x, w))
    if not items:
        return ""

    # delogo 要求区域不贴边（需留至少 1px 边界用于周围像素插值），否则会报
    # "Logo area is outside of the frame" 导致转码失败；对 delogo 子区域做边界钳制。
    if style == "delogo":
        for i, (s, e, x, w) in enumerate(items):
            if x < 1:
                w = max(1, w - (1 - x))
                x = 1
            if x + w > width - 1:
                w = max(1, (width - 1) - x)
            items[i] = (s, e, x, w)
        chain = []
        for s, e, x, w in items:
            en = f"between(t,{s:.3f},{e:.3f})"
            chain.append(f"delogo=x={x}:y={y}:w={w}:h={h}:enable='{en}'")
        return "[0:v]" + ",".join(chain) + "[vout]"
    if style == "fill":
        color = str(cfg.get("color") or "black")
        chain = []
        for s, e, x, w in items:
            en = f"between(t,{s:.3f},{e:.3f})"
            chain.append(
                f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill:enable='{en}'")
        return "[0:v]" + ",".join(chain) + "[vout]"
    # mosaic / blur：多路 split + 逐窗口 crop/scale + 链式 overlay
    block = int(cfg.get("block") or SUBTITLE_MASK_BLOCK)
    block = max(2, min(64, block))
    radius = int(cfg.get("blur_radius") or SUBTITLE_MASK_BLUR_RADIUS)
    radius = max(2, min(11, radius))  # boxblur chroma_param 上限 11
    n = len(items)
    split = f"[0:v]split={n + 1}[base]" + "".join(f"[w{i}]" for i in range(n)) + ";"
    parts = []
    for i, (s, e, x, w) in enumerate(items):
        if style == "mosaic":
            bw = max(1, w // block)
            bh = max(1, h // block)
            op = f"scale={bw}:{bh},scale={w}:{h}:flags=neighbor"
        elif style == "gblur":
            sigma = max(2, min(32, int(cfg.get("blur_sigma") or SUBTITLE_MASK_GBLUR_SIGMA)))
            op = f"gblur=sigma={sigma}"
        else:
            op = f"boxblur={radius}:1"
        parts.append(f"[w{i}]crop={w}:{h}:{x}:{y},{op}[m{i}];")
    prev = "[base]"
    for i, (s, e, x, w) in enumerate(items):
        en = f"between(t,{s:.3f},{e:.3f})"
        if i < n - 1:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}:enable='{en}'[v{i + 1}];")
            prev = f"[v{i + 1}]"
        else:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}:enable='{en}'[vout]")
    return split + "".join(parts)


def build_subtitle_mask_filter_multi_region(cfg: dict, regions: list[tuple],
                                        enable: str = "",
                                        width: int = 0, height: int = 0) -> str:
    """构造「多区域打码」filter_complex（基于 [0:v]，输出 [vout]）。

    片源常见"旁白字幕 + 对话字幕 + 顶部/底部水印"等多个文字元素分别落在不同
    纵向横带上，此函数对每个区域各执行一次打码样式，从而把多处文字一并盖掉。

    regions: [(x, y, w, h), ...]，每个区域在切片分辨率下的绝对坐标。
    enable: 打码时间轴表达式；空字符串表示全程打码（所有区域同时生效）。
    width/height: 视频尺寸（用于 delogo 边界钳制）。

    delogo 直接串联多个 delogo；mosaic/blur 用多路 split+crop+overlay 链式叠加；
    fill 串联多个 drawbox。
    """
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT
    en = f":enable='{enable}'" if enable else ""

    def _clip(x, y, w, h):
        if w <= 0 or h <= 0:
            return None
        x = max(0, x); y = max(0, y)
        w = min(w, width - x); h = min(h, height - y)
        if w <= 0 or h <= 0:
            return None
        return x, y, w, h

    items = []
    for (x, y, w, h) in regions:
        r = _clip(x, y, w, h)
        if r is None:
            continue
        items.append(r)
    if not items:
        return ""

    if style == "delogo":
        # delogo 不贴边钳制
        clipped = []
        for (x, y, w, h) in items:
            if x < 1:
                w = max(1, w - (1 - x)); x = 1
            if y < 1:
                h = max(1, h - (1 - y)); y = 1
            if x + w > width - 1:
                w = max(1, (width - 1) - x)
            if y + h > height - 1:
                h = max(1, (height - 1) - y)
            clipped.append((x, y, w, h))
        chain = [f"delogo=x={x}:y={y}:w={w}:h={h}{en}" for (x, y, w, h) in clipped]
        return "[0:v]" + ",".join(chain) + "[vout]"
    if style == "fill":
        color = str(cfg.get("color") or "black")
        chain = [f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill{en}"
                 for (x, y, w, h) in items]
        return "[0:v]" + ",".join(chain) + "[vout]"
    # mosaic / blur：多路 split + 逐区域 crop/scale + 链式 overlay
    block = int(cfg.get("block") or SUBTITLE_MASK_BLOCK)
    block = max(2, min(64, block))
    radius = int(cfg.get("blur_radius") or SUBTITLE_MASK_BLUR_RADIUS)
    radius = max(2, min(11, radius))  # boxblur chroma_param 上限 11
    n = len(items)
    split = f"[0:v]split={n + 1}[base]" + "".join(f"[w{i}]" for i in range(n)) + ";"
    parts = []
    for i, (x, y, w, h) in enumerate(items):
        if style == "mosaic":
            bw = max(1, w // block)
            bh = max(1, h // block)
            op = f"scale={bw}:{bh},scale={w}:{h}:flags=neighbor"
        elif style == "gblur":
            sigma = max(2, min(32, int(cfg.get("blur_sigma") or SUBTITLE_MASK_GBLUR_SIGMA)))
            op = f"gblur=sigma={sigma}"
        else:
            op = f"boxblur={radius}:1"
        parts.append(f"[w{i}]crop={w}:{h}:{x}:{y},{op}[m{i}];")
    prev = "[base]"
    for i, (x, y, w, h) in enumerate(items):
        if i < n - 1:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}{en}[v{i + 1}];")
            prev = f"[v{i + 1}]"
        else:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}{en}[vout]")
    return split + "".join(parts)


def build_subtitle_mask_filter_multi_region_windows(cfg: dict, region_windows: list,
                                                  width: int = 0, height: int = 0) -> str:
    """构造「多区域 × 各自时间窗口」打码 filter_complex（基于 [0:v]，输出 [vout]）。

    片源常含"旁白 + 对话"等多个纵向字幕横带，且各带文字密度/出现时段不同。
    此函数对每个区域 (x, y, w, h) 只在它自己的时间窗口列表内打码，各区域用各自的
    enable 表达式，从而把不同纵向位置、不同时段、不同密度的多带字幕一并盖掉。

    region_windows: [(region, [(src_s, src_e), ...]), ...]，region 为 (x,y,w,h)
        切片分辨率绝对坐标，windows 为局部时间轴（从 0 开始）的出现时段。
    width/height: 视频尺寸（用于 delogo 边界钳制）。
    """
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT

    def _enable(windows: list) -> str:
        if not windows:
            return ""
        terms = [f"between(t,{s:.3f},{e:.3f})" for (s, e) in windows]
        return "+".join(terms)

    # 收集所有 (region, enable) 项
    items = []
    for (x, y, w, h), windows in region_windows:
        if w <= 0 or h <= 0:
            continue
        x = max(0, x); y = max(0, y)
        w = min(w, width - x); h = min(h, height - y)
        if w <= 0 or h <= 0:
            continue
        en = _enable(windows)
        items.append((x, y, w, h, en))
    if not items:
        return ""

    if style == "delogo":
        clipped = []
        for (x, y, w, h, en) in items:
            if x < 1:
                w = max(1, w - (1 - x)); x = 1
            if y < 1:
                h = max(1, h - (1 - y)); y = 1
            if x + w > width - 1:
                w = max(1, (width - 1) - x)
            if y + h > height - 1:
                h = max(1, (height - 1) - y)
            clipped.append((x, y, w, h, en))
        chain = []
        for (x, y, w, h, en) in clipped:
            suffix = f":enable='{en}'" if en else ""
            chain.append(f"delogo=x={x}:y={y}:w={w}:h={h}{suffix}")
        return "[0:v]" + ",".join(chain) + "[vout]"
    if style == "fill":
        color = str(cfg.get("color") or "black")
        chain = []
        for (x, y, w, h, en) in items:
            suffix = f":enable='{en}'" if en else ""
            chain.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill{suffix}")
        return "[0:v]" + ",".join(chain) + "[vout]"
    # mosaic / blur：多路 split + 逐区域 crop/scale + 链式 overlay
    block = int(cfg.get("block") or SUBTITLE_MASK_BLOCK)
    block = max(2, min(64, block))
    radius = int(cfg.get("blur_radius") or SUBTITLE_MASK_BLUR_RADIUS)
    radius = max(2, min(11, radius))
    n = len(items)
    split = f"[0:v]split={n + 1}[base]" + "".join(f"[w{i}]" for i in range(n)) + ";"
    parts = []
    for i, (x, y, w, h, en) in enumerate(items):
        if style == "mosaic":
            bw = max(1, w // block); bh = max(1, h // block)
            op = f"scale={bw}:{bh},scale={w}:{h}:flags=neighbor"
        elif style == "gblur":
            sigma = max(2, min(32, int(cfg.get("blur_sigma") or SUBTITLE_MASK_GBLUR_SIGMA)))
            op = f"gblur=sigma={sigma}"
        else:
            op = f"boxblur={radius}:1"
        parts.append(f"[w{i}]crop={w}:{h}:{x}:{y},{op}[m{i}];")
    prev = "[base]"
    for i, (x, y, w, h, en) in enumerate(items):
        en_suffix = f":enable='{en}'" if en else ""
        if i < n - 1:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}{en_suffix}[v{i + 1}];")
            prev = f"[v{i + 1}]"
        else:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}{en_suffix}[vout]")
    return split + "".join(parts)


def build_subtitle_mask_filter_dynamic(cfg: dict, windows: list, width: int = 0,
                                       height: int = 0) -> str:
    """构造「SRT 驱动动态字幕区域」打码 filter_complex（基于 [0:v]，输出 [vout]）。

    每个窗口有自己的时间区间与紧凑文字外接框 (x, y, w, h)，只在该窗口的时间段、
    该窗口的位置打码。相比固定单区域或空间精细化（y 固定），它能精确覆盖字幕在
    不同时间位于不同纵向/横向位置的情形（旁白 vs 对话），且不会把多个位置合并成
    宽大横带（解决"打码区域太大、盖住半屏"）。

    windows: [(局部_s, 局部_e, 局部_x, 局部_y, 局部_w, 局部_h), ...]，
        局部时间轴（从 0 开始）与切片分辨率绝对坐标。
    width/height: 视频尺寸（用于 delogo 边界钳制）。
    """
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT

    items = []
    for (s, e, x, y, w, h) in windows:
        if w <= 0 or h <= 0 or e <= s:
            continue
        x = max(0, x); y = max(0, y)
        w = min(w, width - x); h = min(h, height - y)
        if w <= 0 or h <= 0:
            continue
        items.append((max(0.0, s), max(0.0, e), x, y, w, h))
    if not items:
        return ""

    if style == "delogo":
        clipped = []
        for (s, e, x, y, w, h) in items:
            if x < 1:
                w = max(1, w - (1 - x)); x = 1
            if y < 1:
                h = max(1, h - (1 - y)); y = 1
            if x + w > width - 1:
                w = max(1, (width - 1) - x)
            if y + h > height - 1:
                h = max(1, (height - 1) - y)
            clipped.append((s, e, x, y, w, h))
        chain = []
        for (s, e, x, y, w, h) in clipped:
            en = f"between(t,{s:.3f},{e:.3f})"
            chain.append(f"delogo=x={x}:y={y}:w={w}:h={h}:enable='{en}'")
        return "[0:v]" + ",".join(chain) + "[vout]"
    if style == "fill":
        color = str(cfg.get("color") or "black")
        chain = []
        for (s, e, x, y, w, h) in items:
            en = f"between(t,{s:.3f},{e:.3f})"
            chain.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill:enable='{en}'")
        return "[0:v]" + ",".join(chain) + "[vout]"
    # mosaic / blur：多路 split + 逐窗口 crop/scale + 链式 overlay
    block = int(cfg.get("block") or SUBTITLE_MASK_BLOCK)
    block = max(2, min(64, block))
    radius = int(cfg.get("blur_radius") or SUBTITLE_MASK_BLUR_RADIUS)
    radius = max(2, min(11, radius))
    n = len(items)
    split = f"[0:v]split={n + 1}[base]" + "".join(f"[w{i}]" for i in range(n)) + ";"
    parts = []
    for i, (s, e, x, y, w, h) in enumerate(items):
        if style == "mosaic":
            bw = max(1, w // block); bh = max(1, h // block)
            op = f"scale={bw}:{bh},scale={w}:{h}:flags=neighbor"
        elif style == "gblur":
            sigma = max(2, min(32, int(cfg.get("blur_sigma") or SUBTITLE_MASK_GBLUR_SIGMA)))
            op = f"gblur=sigma={sigma}"
        else:
            op = f"boxblur={radius}:1"
        parts.append(f"[w{i}]crop={w}:{h}:{x}:{y},{op}[m{i}];")
    prev = "[base]"
    for i, (s, e, x, y, w, h) in enumerate(items):
        en = f"between(t,{s:.3f},{e:.3f})"
        if i < n - 1:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}:enable='{en}'[v{i + 1}];")
            prev = f"[v{i + 1}]"
        else:
            parts.append(f"{prev}[m{i}]overlay={x}:{y}:enable='{en}'[vout]")
    return split + "".join(parts)


def apply_subtitle_mask(video_in: str, video_out: str, cfg: dict,
                        enable: str = "",
                        spatial_windows: Optional[list[tuple]] = None,
                        dynamic_windows: Optional[list[tuple]] = None,
                        seg_times: Optional[list[tuple]] = None,
                        threads: int = 1, encoder: str = "libx264") -> None:
    """对成品视频执行一次源字幕打码（固定区域 + 时间轴驱动）。

    cfg: 打码配置 dict，至少含 enabled 与 style；区域定位字段（比例或绝对坐标）。
    enable: 打码时间轴表达式（局部时间坐标）。空字符串表示全程打码；
        由调用方根据切片源时间段从源 SRT 计算好传入（build_subtitle_mask_enable）。
    spatial_windows: 空间精细化（仅字幕显示区域打码）窗口列表，元素为
        (源_start, 源_end, 源_x, 源_w)。每个窗口只在各自时间段、各自字幕文字实际
        占用的横向子区域打码，而不是整条横带都盖住。提供了则以它为准（忽略 enable）。
    dynamic_windows: SRT 驱动的动态字幕窗口列表，元素为 (源_s, 源_e, 源_x, 源_y,
        源_w, 源_h)。每个窗口有自己的紧凑文字外接框（含纵向），字幕在不同时间位于
        不同位置时各自精确覆盖，且只在 SRT 标注的字幕时段打码。提供了则优先于
        spatial_windows/多区域/全程打码（最精确）。
    seg_times: 切片源时间段 [(start, end), ...]，用于把 spatial_windows/
        dynamic_windows 的源时间轴转换为切片局部时间轴。
    """
    width, height = ffprobe_size(video_in)
    if width <= 0 or height <= 0:
        # 拿不到分辨率时直接复制，避免生成非法 filter
        shutil.copy(video_in, video_out)
        return
    x, y, w, h = _subtitle_mask_area(cfg, width, height)
    if w <= 0 or h <= 0:
        shutil.copy(video_in, video_out)
        return
    # 去重模式若开启了 hflip（水平镜像），画面字幕会被镜像到另一侧，而打码区域
    # 是基于源坐标（未镜像）检测的，这里需把区域 x 同步镜像，否则打码会打到原
    # 字幕已不存在的另一侧（"去重后字幕打码不起作用"的根因之一）。
    if cfg.get("__hflip"):
        x = max(0, width - x - w)
    # delogo 滤镜要求区域完全在画面内且不贴边（需留至少 1px 边界用于周围像素插值）：
    #   x>=1, y>=1, x+w<=width-1, y+h<=height-1。
    # 否则会报 "Logo area is outside of the frame" 导致整次转码失败。
    style = (cfg.get("style") or SUBTITLE_MASK_STYLE_DEFAULT).lower()
    if style not in SUBTITLE_MASK_STYLES:
        style = SUBTITLE_MASK_STYLE_DEFAULT
    if style == "delogo":
        if x < 1:
            w = max(1, w - (1 - x)); x = 1
        if y < 1:
            h = max(1, h - (1 - y)); y = 1
        if x + w > width - 1:
            w = max(1, (width - 1) - x)
        if y + h > height - 1:
            h = max(1, (height - 1) - y)
    cfg["__x"], cfg["__y"], cfg["__w"], cfg["__h"] = x, y, w, h

    # SRT 驱动的动态字幕区域：每个窗口在各自时间段、各自紧凑位置打码，最精确。
    if dynamic_windows:
        scale = float(cfg.get("__scale") or 1.0)
        local = _dynamic_windows_to_local(dynamic_windows, seg_times or [], cfg,
                                          width, height, scale)
        fc = build_subtitle_mask_filter_dynamic(cfg, local, width, height)
    # 空间精细化：仅对字幕文字实际占用的子区域打码。
    elif spatial_windows:
        scale = float(cfg.get("__scale") or 1.0)
        local = _spatial_windows_to_local(spatial_windows, seg_times or [], cfg, width, scale)
        fc = build_subtitle_mask_filter_multi(cfg, local, y, h, width)
    else:
        # 多区域 × 各自时间窗口打码：片源含"旁白+对话字幕"等多个纵向横带，各带
        # 文字密度与出现时段不同（旁白低密度稀出、对话高密度多行）。若只用一个
        # 区域/一个时间轴会漏打（要么旁白被对话的高密度阈值淹没、要么打码 y 只
        # 落在单一高度而漏掉其它高度字幕）。这里对每个区域在其自己的出现时段内
        # 于各自纵向位置打码，从而把不同高度/密度/时段的字幕一并盖掉。
        region_windows = cfg.get("__region_windows")
        if region_windows:
            scale = float(cfg.get("__scale") or 1.0)
            rw_scaled = []
            for (rx, ry, rw, rh), windows in region_windows:
                sx, sy, sw, sh = _scale_region((rx, ry, rw, rh), cfg, width, height)
                if cfg.get("__hflip"):
                    sx = max(0, width - sx - sw)
                # 源时间窗口 → 切片局部时间轴区间（按去重变速 scale 缩放）
                local = _source_intervals_to_local_intervals(windows, seg_times or [], scale)
                rw_scaled.append([(sx, sy, sw, sh), local])
            fc = build_subtitle_mask_filter_multi_region_windows(cfg, rw_scaled, width, height)
        else:
            # 多区域打码：片源含"旁白+对话字幕 + 上下水印"等多个文字横带时，检测出
            # 的 __regions 列表会把所有区域一并打码（覆盖默认单区域，避免漏打其它位置）。
            regions = cfg.get("__regions")
            if regions:
                # 把检测分辨率下的区域等比缩放到当前切片分辨率
                scaled = _scale_regions(regions, cfg, width, height)
                # 去重 hflip 镜像同步（区域 x 镜像到另一侧）
                if cfg.get("__hflip"):
                    scaled = [(max(0, width - rx - rw), ry, rw, rh) for (rx, ry, rw, rh) in scaled]
                fc = build_subtitle_mask_filter_multi_region(cfg, scaled, enable, width, height)
            else:
                fc = build_subtitle_mask_filter(cfg, enable)
    if not fc:
        shutil.copy(video_in, video_out)
        return

    cmd = [
        "ffmpeg", "-y", "-threads", str(threads), "-i", video_in,
        "-filter_complex", fc,
        "-map", "[vout]", "-map", "0:a:0?",
    ]
    cmd += build_encoder_args(encoder, threads)
    cmd += ["-c:a", "aac", "-b:a", "128k", video_out]
    run_ffmpeg(cmd, timeout=3600, threads=threads)


def _video_has_audio(path: str) -> bool:
    """判断视频是否包含音轨，供前置封面片段时决定是否拼接/延迟音频。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_type",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return (out.stdout or "").strip() == "audio"
    except Exception:
        return False


def apply_cover_first_frame(video_path: str, cover_path: str, out_path: str,
                         threads: int = 1, encoder: str = "libx264") -> None:
    """在成品开头置入封面图作为视频首帧（单帧封面）。

    封面图等比缩放裁剪填满输出画面，作为成品的**第一帧**（时长 ≈ 1/帧率，
    约 0.04s，肉眼不可感知的瞬间），随后立即进入源内容——满足「首帧是封面图、
    不是整秒被封面占满」的预期。源音频相应延迟封面帧时长以保持音画同步；
    无音轨时仅拼接视频流。
    """
    if not cover_path or not os.path.isfile(cover_path):
        return
    w, h = ffprobe_resolution(video_path)
    if not w or not h:
        w, h = 1280, 720
    fps = ffprobe_framerate(video_path)
    fps_arg = f"fps={fps}" if fps else "fps=25"
    # 首帧封面时长：单帧（1/帧率 秒）。此前实现为 1.5s 前置静止画面，
    # 用户明确要求「首帧而非整秒封面」，改为单帧时长（约 0.04s / 0.033s）。
    # fps 为 ffmpeg 分数形式（如 '30/1' / '30000/1001'），需解析为数值。
    try:
        if fps and "/" in fps:
            _num, _den = fps.split("/", 1)
            _fpsv = float(_num) / float(_den)
        else:
            _fpsv = float(fps) if fps else 25.0
        cover_dur = 1.0 / _fpsv if _fpsv > 0 else 0.04
    except (ValueError, ZeroDivisionError):
        cover_dur = 0.04
    cover_jpg = out_path + ".cover.jpg"
    try:
        # 将封面图等比缩放+裁剪填满输出画面，输出为单张封面帧
        cmd = [
            "ffmpeg", "-y",
            "-i", cover_path,
            "-vf", (
                f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},setsar=1"
            ),
            "-frames:v", "1",
            cover_jpg,
        ]
        run_ffmpeg(cmd, timeout=3600, threads=threads)
        if not os.path.isfile(cover_jpg):
            return
        # 封面片段：-loop 读封面帧 -> fps 补帧到目标帧率 -> trim=end_frame=1 只留第 1 帧
        # （帧级精确单帧：fps=30 下单帧时长 1/30≈0.033s，肉眼不可感知）。
        # 顺序必须 fps 在前 trim 在后：fps 滤镜按输入流时长（-t 1 = 1s）补帧，
        # 若 trim=duration=cover_dur 在前会失效，实测封面被补成整 1 秒（2026-08-25）。
        cv = (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,{fps_arg},trim=end_frame=1,setpts=PTS-STARTPTS,"
            f"format=yuv420p[cv]"
        )
        # 源视频也归一化到与封面片段一致（分辨率/帧率/像素格式），保证 concat 可拼接
        # 源视频也归一化到与封面片段一致（分辨率/帧率/像素格式/SAR），保证 concat 可拼接。
        # setsar=1 必须加：源视频 SAR 若为非 1:1（如 2116:2115）会与封面段 SAR 1:1 不匹配，
        # concat 报「Input link parameters do not match」→ -22 Invalid argument（2026-08-20 实测）。
        sv = f"[1:v]{fps_arg},setsar=1,format=yuv420p[sv]"
        if _video_has_audio(video_path):
            # 源音频整体延迟封面时长，使源画面出现时音画同步
            delay_ms = int(cover_dur * 1000)
            fc = (
                f"{cv};{sv};"
                f"[cv][sv]concat=n=2:v=1:a=0[vout];"
                f"[1:a]adelay={delay_ms}|{delay_ms},asetpts=PTS-STARTPTS[aout]"
            )
            cmd = [
                "ffmpeg", "-y",
                "-threads", str(threads),
                "-framerate", "1", "-t", "1", "-loop", "1", "-i", cover_jpg,
                "-i", video_path,
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "[aout]",
            ]
        else:
            fc = f"{cv};{sv};[cv][sv]concat=n=2:v=1:a=0[vout]"
            cmd = [
                "ffmpeg", "-y",
                "-threads", str(threads),
                "-framerate", "1", "-t", "1", "-loop", "1", "-i", cover_jpg,
                "-i", video_path,
                "-filter_complex", fc,
                "-map", "[vout]",
            ]
        cmd += build_encoder_args(encoder, threads)
        cmd += ["-c:a", "aac", "-b:a", "128k", out_path]
        run_ffmpeg(cmd, timeout=3600, threads=threads)
        print(f"视频封面已作为首帧叠加: {os.path.basename(out_path)}", file=sys.stderr)
    finally:
        try:
            os.unlink(cover_jpg)
        except OSError:
            pass


OUTPUT_TIER_ORIGINAL = "original"
OUTPUT_TIER_AUTO = "auto"
OUTPUT_TIER_1080P = "1080p"
OUTPUT_TIER_720P = "720p"
OUTPUT_TIER_480P = "480p"
OUTPUT_TIERS = (
    OUTPUT_TIER_ORIGINAL,
    OUTPUT_TIER_AUTO,
    OUTPUT_TIER_1080P,
    OUTPUT_TIER_720P,
    OUTPUT_TIER_480P,
)


def _fps_value(fps: str) -> float:
    """解析 ffmpeg fps 字符串为数值（'30000/1001' -> 29.97）。失败返回 0.0。"""
    try:
        if fps and "/" in fps:
            num, den = fps.split("/", 1)
            return float(num) / float(den)
        return float(fps) if fps else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def build_output_tier_filter(tier: str, width: int, height: int, fps: str, min_width: int = 0) -> str:
    """构造「输出档位」滤镜链（scale + fps）。

    档位语义（仅降档，不升档；等比缩放按宽保持宽高比）：
      - original：不处理（返回空串）
      - auto：源宽>720 或 fps>30 时降到 720P@30，否则原样
      - 1080p：宽封顶 1080 / fps 封顶 60（等比缩放）
      - 720p：宽封顶 720 / fps 封顶 30（等比缩放）
      - 480p：宽封顶 480 / fps 封顶 30（等比缩放）
    竖转横护栏（min_width>0＝本任务开了竖转横，值为 v2h 目标宽）：宽度封顶不低于
      min_width 的条件是「tier==auto **或** 输入是横屏（width>=height）」。
      缺这条护栏时，竖转横刚升档的 1280x720 会被 720p 的「宽封顶 720」压成
      720x406（2026-11-30 生产补投实测）。竖屏输入不受护栏影响，仍以用户档位为准。
    返回要在滤镜链末尾追加的滤镜串；无需降档时返回 ''。
    """
    tier = (tier or OUTPUT_TIER_ORIGINAL).lower()
    if tier == OUTPUT_TIER_ORIGINAL:
        return ""
    cap = {
        OUTPUT_TIER_AUTO: (720, 30),
        OUTPUT_TIER_1080P: (1080, 60),
        OUTPUT_TIER_720P: (720, 30),
        OUTPUT_TIER_480P: (480, 30),
    }.get(tier)
    if cap is None:
        return ""
    cap_w, cap_fps = cap
    # 竖转横的目标分辨率不允许被档位吃掉。min_width>0 表示本任务开了竖转横，
    # 其值就是 v2h 的目标宽（现网实测：`输出档位: 720p -> scale=720:-2
    # (源 1280x720@30.000fps, 竖转横目标宽 1280)` ⇒ 刚升档的 1280x720 又被压成
    # 720x406，11-30 生产成品实测）。档位表本身是「按宽封顶」，那是为竖屏素材写的
    # （竖屏 720p＝宽 720 即标准 9:16），对横屏输入应理解为不违背 v2h 目标。
    # 因此守卫条件从「仅 auto」扩到「auto 或横屏输入」：
    #   - auto：沿用既有保护（行为不变）
    #   - 显式档位 + 横屏（width>=height）+ 开了竖转横：宽度封顶抬到 min_width
    #   - 显式档位 + 竖屏：仍以用户选择为准（v2h 未生效/未产出横屏时不越权）
    #   - 未开竖转横（min_width==0）：横屏素材维持旧的按宽等比降档
    # 副作用（已知并接受）：v2h 横屏成品上 480p/720p/1080p 都不再降分辨率，
    # 档位只剩 fps 封顶生效——横屏素材的档位语义要整体重做时再单独立项。
    if min_width > cap_w and (tier == OUTPUT_TIER_AUTO or width >= height):
        cap_w = min_width
    fps_v = _fps_value(fps)
    need_scale = width > cap_w
    need_fps = fps_v > 0 and fps_v > cap_fps
    if not need_scale and not need_fps:
        return ""
    parts = []
    if need_scale:
        # 竖屏源补齐标准竖屏高（宽*16/9）：-2 取整会产生非 9:16 尺寸（如 1080x1918
        # 源 → 720x1278 而非 720x1280，发布平台可能按非标尺寸加框/拒稿）。等比缩放
        # 后 pad 回标准高，偏差仅 1-2px 黑边，肉眼不可见；横屏源保持旧等比行为
        # （竖转横升档后的横屏与横屏素材语义不变）。
        std_h = int(round(cap_w * 16 / 9))
        if height > width:
            parts.append(
                f"scale={cap_w}:{std_h}:force_original_aspect_ratio=decrease,"
                f"pad={cap_w}:{std_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
            )
        else:
            parts.append(f"scale={cap_w}:-2")
    if need_fps:
        parts.append(f"fps={cap_fps}")
    return ",".join(parts)


def main():
    # stdout 走管道时 Python 默认块缓冲（8KB）。PROGRESS/OUTPUT 行是 worker 的
    # 进度数据源与卡死检测心跳，必须实时冲刷；line_buffering 兜底防长任务被
    # stuckTaskLoop 误判卡死强杀（Go 侧已加 -u，此处自保覆盖非 worker 调用方）。
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("cutlist")
    parser.add_argument("output_dir")
    parser.add_argument("--mode", default="fast", choices=["fast", "dedupe", "scrub"])
    parser.add_argument("--intervals", default=None)
    parser.add_argument(
        "--cpu-percent",
        type=int,
        default=DEFAULT_CPU_PERCENT,
        help=f"CPU 资源分配比例 (%%，默认 {DEFAULT_CPU_PERCENT})，限制 ffmpeg 编码线程数",
    )
    parser.add_argument(
        "--watermark",
        default=None,
        help="动态文字水印配置 JSON（{\"text\":..., \"font_size\":..., \"opacity\":..., \"position\":...}）",
    )
    parser.add_argument(
        "--encoder",
        default=None,
        help="视频编码器（h264_nvenc/hevc_nvenc/h264_videotoolbox/hevc_videotoolbox/libx264），不填自动探测；"
             "可用 SLICE_ENCODER 环境变量强制指定（如 libx264，无 GPU 机器推荐），优先于本参数",
    )
    parser.add_argument(
        "--vert2horiz",
        default=None,
        help="竖屏转横屏预处理配置 JSON（{\"enabled\":true, \"mode\":\"fixed|dynamic\", ...}），切片前把竖屏素材转成横屏",
    )
    parser.add_argument(
        "--badges",
        default=None,
        help="图片角标配置 JSON 数组（[{\"path\":本地图片, \"position\":\"top-left\", \"width\":可选, \"offset\":可选偏移, \"opacity\":可选透明度}]），多角标全程叠加在视频指定位置",
    )
    parser.add_argument(
        "--badge-default-width",
        type=int,
        default=0,
        help="角标默认宽度（px，0=保持原图尺寸）；角标未单独设置 width 时生效",
    )
    parser.add_argument(
        "--text-overlays",
        default=None,
        help="固定文字角标配置 JSON 数组（[{\"text\":文字内容, \"position\":\"left|bottom-left|top-right\", \"font_size\":可选字号, \"color\":可选字体色, \"border_color\":可选描边色, \"vertical\":可选竖排, \"offset\":可选偏移}]），全程叠加在视频指定位置",
    )
    parser.add_argument(
        "--subtitle",
        default=None,
        help="源视频完整 SRT 字幕文件路径（可选）。开启后按每个切片的源时间段截取对应字幕并烧录到成品视频",
    )
    parser.add_argument(
        "--subtitle-font-ratio",
        type=float,
        default=None,
        help="字幕字号（ASS FontSize 像素值=ratio*100，可选；未指定时按画面高度自适应：横屏 7%%/竖屏 5.5%%）。越大字幕越清晰易读",
    )
    parser.add_argument(
        "--subtitle-spacing",
        type=int,
        default=None,
        help="字幕字间距（ASS Spacing 像素，可选，默认 0 更紧凑）。调小/为负可让字幕文字更紧凑，调大则字距变宽",
    )
    parser.add_argument(
        "--subtitle-margin-ratio",
        type=float,
        default=None,
        help="字幕距底边距离（相对输出视频高度的比例，可选，默认 1/4 即字幕块中心约在 3/4 屏高处）。"
             "越大字幕越靠上、越小越贴底；0.05≈贴底，0.5≈居中",
    )
    parser.add_argument(
        "--subtitle-bold",
        type=int,
        default=None,
        help="字幕字体粗细（ASS Bold：0=不加粗，-1 或 1=加粗，可选，默认 0 不加粗）。加粗让字幕文字更醒目",
    )
    parser.add_argument(
        "--subtitle-align-mask",
        type=lambda v: str(v).lower() not in ("0", "false", "no", "off", ""),
        default=True,
        help="字幕对齐源字幕打码区域（布尔，默认开启）。开启源字幕打码并检测到字幕区域时，"
             "把 ASR 字幕默认位置对齐到打码区域（与被打掉的源字幕位置重合）；关闭则用默认底边距。",
    )
    parser.add_argument(
        "--subtitle-style",
        default=None,
        help="字幕样式（default=白字黑边+半透明黑底；custom=自定义字体色/边框色且无底色，可选，默认 default）",
    )
    parser.add_argument(
        "--subtitle-color",
        default=None,
        help="自定义字幕样式下的字体颜色（CSS 十六进制 #RRGGBB，可选）",
    )
    parser.add_argument(
        "--subtitle-border-color",
        default=None,
        help="自定义字幕样式下的边框颜色（CSS 十六进制 #RRGGBB，可选）",
    )
    parser.add_argument(
        "--dedupe-config",
        default=None,
        help="去重档位配置 JSON（{\"preset\":\"light|standard|heavy|std_retro_scan|std_crop_desat\", \"manual\":{...}}，默认 std_crop_desat）。"
             "preset 选择基础档位；manual 可逐项覆盖四层去重手段参数"
             "（crop/hflip/speed/saturation/gamma/contrast/brightness/colorbalance/"
             "colortemperature/noise/scanline/vignette/roll_band/jitter/sharpen/watermark），"
             "未传 manual 时沿用 preset 预设。未传配置时回退到 preset=std_crop_desat（保守裁切降饱和）。",
    )
    parser.add_argument(
        "--subtitle-mask",
        default=None,
        help="源视频字幕打码配置 JSON（{\"enabled\":true, \"style\":\"delogo|mosaic|blur|gblur|fill\", \"preset\":\"auto|fine|quick\", \"width_ratio\":..., \"height_ratio\":..., \"bottom_ratio\":..., \"srt\":打码时间轴SRT路径}）。默认 delogo（去水印），开启后自动检测字幕位置。preset=打码预设三档：auto=自动（SRT动态窗口优先，兼顾效果与速度，推荐默认）、fine=精细（帧级+空间子区域，最精确更慢）、quick=快速（固定区域全程打码，最快）。也可用旧字段 temporal/spatial 显式开关（向后兼容）。独立开关，仅打掉片源自带字幕",
    )
    parser.add_argument(
        "--watermark-mask",
        default=None,
        help="恒定水印/角标打码配置 JSON（{\"enabled\":true, \"style\":\"delogo|mosaic|blur|gblur|fill\", \"width_ratio\":..., \"height_ratio\":..., \"bottom_ratio\":..., \"top_ratio\":..., \"x\":..., \"y\":..., \"width\":..., \"height\":...}）。开启后自动检测恒定出现的水印/角标区域（区别于间歇对话字幕），无检测结果时回退到指定比例区域（默认底部）。独立开关，仅打掉片源恒定水印",
    )
    parser.add_argument(
        "--cover",
        default=None,
        help="视频封面图片路径（可选）。选择图片作为视频首帧：叠加到成品第一帧（仅首帧显示封面，随即切入源视频内容）",
    )
    parser.add_argument(
        "--hook",
        action="append",
        default=None,
        help="钩子视频路径（可选，可重复）。将钩子视频作为片头，拼接在封面首帧与本体视频之间（[封面][钩子][本体]）。传多个时每个成品切片按顺序循环取一个（round-robin，确保所有钩子都被用到）",
    )
    parser.add_argument(
        "--outro",
        default=None,
        help="片尾视频路径（可选）。拼接到每个成品视频的末尾（[...][本体][片尾]），与钩子独立；归一化到输出档位后 concat",
    )
    parser.add_argument(
        "--hook-target",
        default=None,
        help="钩子注入的目标切片名（name）。默认自动取首个切片组，若指定则按 name 精确匹配并在其前拼接钩子视频",
    )
    parser.add_argument(
        "--hook-all",
        action="store_true",
        help="钩子视频注入所有切片组：每个候选片段都拼 [封面][钩子][本体] 片头（默认仅注入首个切片组）",
    )
    parser.add_argument(
        "--hook-mix-mode",
        default=None,
        choices=["sequential", "random", "combine"],
        help="钩子视频混搭模式：sequential=按顺序循环取用（默认）/ random=随机混搭 / combine=把所有钩子拼接成一个完整片头",
    )
    parser.add_argument(
        "--hook-mix-output-count",
        type=int,
        default=None,
        help="钩子混搭输出数量：random/combine 模式且 >1 时，总共生成指定数量的成品"
             "（多于切片组数时按组循环补齐，多出的变体追加 -v2/-v3 后缀；否则维持每组 1 个成品）",
    )
    parser.add_argument(
        "--hook-position",
        default="head",
        choices=["head", "tail"],
        help="钩子拼接位置：head=片头（默认，[封面][钩子][本体]）/ tail=片尾（[封面][本体][钩子]）",
    )
    parser.add_argument(
        "--hook-transition",
        action="store_true",
        help="外部素材接缝转场开关（用户自主控制，默认关）：开=钩子/片尾接缝 xfade/acrossfade "
             "叠化过渡（每接缝时长 -0.2s）；关=硬切（保留 copy-concat 流拷贝快路径，"
             "无固定文字的钩子任务拼接从全片重编码回到秒级）",
    )
    parser.add_argument(
        "--hook-assignments",
        default=None,
        help="钩子显式分配表（真分片二期，JSON 数组）：按输出序给出每个成品用的钩子下标"
             "（0 起，对齐 hook_paths）。后端分片时预排跨片多样性与覆盖，引擎只忠实消费；"
             "长度必须等于输出总数，不符即退出码 2（fail-fast，绝不静默回退随机）。",
    )
    parser.add_argument(
        "--product-concurrency",
        type=int,
        default=int(os.environ.get("SLICE_PRODUCT_CONCURRENCY", "1")),
        help="成品级并发数：同一节点内同时处理多少个成品（默认 1=串行；"
             "环境变量 SLICE_PRODUCT_CONCURRENCY 兜底）。threads 按并发数均分，"
             "combine 钩子链模式自动回退串行。",
    )
    parser.add_argument(
        "--output-tier",
        default="original",
        choices=OUTPUT_TIERS,
        help="输出档位：original=不处理（默认）/ auto=按源规格自动降档 / 1080p / 720p / 480p。"
             "高分辨率/高 fps 素材可降档提速（滤镜链末尾追加 scale+fps，cover concat 同步同档位）。",
    )
    args = parser.parse_args()

    threads = cpu_threads_for_percent(args.cpu_percent)
    print(f"CPU 分配: {args.cpu_percent}%% -> ffmpeg 线程数 {threads} (有效核数 {_effective_cpu_cores()})", file=sys.stderr)

    encoder = detect_best_encoder(args.encoder)
    print(f"编码器: {encoder}", file=sys.stderr)

    if not os.path.isfile(args.source):
        print(f"Source video not found: {args.source}", file=sys.stderr)
        sys.exit(1)

    # 竖屏转横屏预处理：开启时若素材为竖屏，先转成横屏再切片
    vert2horiz_cfg = parse_vert2horiz_config(args.vert2horiz)
    source_path = args.source
    if vert2horiz_cfg:
        source_path = apply_vert2horiz(source_path, vert2horiz_cfg)

    # 字幕字号：用户显式指定 --subtitle-font-ratio 时以用户值为准（绝对字号，
    # FontSize=ratio*100）；未指定时 burn_subtitle 内部按画面高度自适应
    # （横屏 6%/竖屏 5%），保证不同分辨率下视觉大小一致。
    subtitle_font_ratio = args.subtitle_font_ratio
    # 字幕字间距：用户显式指定 --subtitle-spacing 时以用户值为准，未指定时用默认值
    subtitle_spacing = args.subtitle_spacing
    # 字幕距底边距离（相对高度比例）：用户显式指定 --subtitle-margin-ratio 时以用户值为准，
    # 未指定时 burn_subtitle 内部按 SUBTITLE_BOTTOM_RATIO（默认 1/4）换算
    subtitle_margin_ratio = args.subtitle_margin_ratio
    # 字幕字体粗细：用户显式指定 --subtitle-bold 时以用户值为准，未指定时用默认值
    subtitle_bold = args.subtitle_bold
    # 字幕对齐源字幕打码区域开关（默认开启）：开启后 ASR 字幕位置对齐到检测到的源字幕打码区域
    subtitle_align_mask = bool(args.subtitle_align_mask)

    # 输出档位：探测源分辨率+帧率，构造滤镜链末尾的 scale+fps 降档滤镜。
    # 与原档位一致或无需降档时为空串（不改变既有 copy 快速通道行为）。
    # 竖转横启用时，auto 档宽度封顶不低于竖转横目标宽（否则 1280x720 会被 auto 压回 720x406）。
    # 角标预叠加到源片（2026-11-23 用户需求）：对 ×N 变体大批量任务只重编码
    # 一次源片（vs 之前每成品一次全量重编码，110 成品省 >1.5h）。
    # 角标全程覆盖固定位置 → 预叠加不改变时间轴，后续 -c copy 切割照常。
    badges = []
    if args.badges:
        try:
            raw_badges = json.loads(args.badges)
            if isinstance(raw_badges, list):
                badges = raw_badges
        except (ValueError, TypeError):
            badges = []
    badges_preapplied = False
    if badges and os.path.isfile(source_path):
        badged_src = os.path.join(
            os.path.dirname(os.path.abspath(source_path)),
            "badged_" + os.path.basename(source_path),
        )
        badge_args = build_badges_overlay_args(
            badges, threads, encoder, default_width=args.badge_default_width,
        )
        if badge_args:
            _stage("角标预叠加到源片（一次编码，所有成品复用）")
            print(f"角标预叠加: {len(badges)} 个角标 → {badged_src}", file=sys.stderr)
            cmd = ["ffmpeg", "-y", "-threads", str(threads),
                   "-i", source_path] + badge_args + [badged_src]
            run_ffmpeg(cmd, timeout=3600, threads=threads)
            if os.path.isfile(badged_src) and os.path.getsize(badged_src) > 0:
                source_path = badged_src
                badges_preapplied = True
                print(f"角标预叠加完成，后续切割从带角标源片进行", file=sys.stderr)
            else:
                print("警告: 角标预叠加失败，跳过（成品将无角标）", file=sys.stderr)
        else:
            print("角标参数无效，跳过预叠加", file=sys.stderr)

    tier_w, tier_h = ffprobe_resolution(source_path)
    tier_fps = ffprobe_framerate(source_path)
    v2h_min_w = 0
    if vert2horiz_cfg:
        try:
            v2h_min_w = int(str(vert2horiz_cfg.get("output_size") or "1280x720").lower().split("x")[0])
        except (ValueError, IndexError, AttributeError):
            v2h_min_w = 0
    tier_filter = build_output_tier_filter(args.output_tier, tier_w, tier_h, tier_fps, min_width=v2h_min_w)
    if tier_filter:
        print(f"输出档位: {args.output_tier} -> {tier_filter} "
              f"(源 {tier_w}x{tier_h}@{_fps_value(tier_fps):.3f}fps"
              + (f", 竖转横目标宽 {v2h_min_w}" if v2h_min_w else "") + ")", file=sys.stderr)

    os.makedirs(args.output_dir, exist_ok=True)
    cuts = read_cutlist(args.cutlist)
    intervals = read_intervals(args.intervals) if args.mode == "scrub" else []

    # 一键切片整片兜底：候选片段为空时，后端会下发空 cutlist。
    # 非 scrub 模式下这里回退为「整片切片」，保证自动化流程一定出片。
    if not cuts and args.mode != "scrub":
        dur = ffprobe_duration(args.source)
        if dur and dur > 0:
            cuts = [(0.0, dur, "clip_01")]
            print("候选片段为空，一键切片回退为整片切片", file=sys.stderr)

    if args.mode == "scrub":
        segments = subtract_intervals(cuts, intervals)
    else:
        segments = [(s, e, name, idx) for idx, (s, e, name) in enumerate(cuts)]

    if not segments:
        print("PROGRESS:100")
        print("No valid cut segments found", file=sys.stderr)
        # 清理竖屏转横屏临时文件
        if source_path != args.source and os.path.isfile(source_path):
            try:
                os.unlink(source_path)
            except OSError:
                pass
        sys.exit(0)

    vf = None
    af = None
    bgm_audio = None
    # 去重模式的时空变换（影响打码/字幕的坐标与时间轴）：
    #   dedupe_speed  - setpts 变速因子（源时间 t 对应输出画面时间 t/speed）
    #   dedupe_hflip  - 是否水平镜像画面（打码区域需按镜像映射，否则打码位置会错）
    # 仅去重模式开启时非默认值，用于对字幕打码区域/时间轴做同步变换，避免"去重后
    # 字幕打码不起作用、ASR 字幕与语音错位"的问题。
    dedupe_speed = 1.0
    dedupe_hflip = False
    if args.mode == "dedupe":
        # 去重模式：默认采用 std_crop_desat 档（保守裁切降饱和，画质几乎无感；
        # 统一不做镜像，明显影响画质的噪点/扫描线/偏色/色温/暗角等降到最低）。
        # --dedupe-config 支持 preset（light/standard/heavy 基础档位）与
        # manual（每项手段手动覆盖），实现"所有去重手段均可手动配置"。
        dedupe_cfg = {}
        if args.dedupe_config:
            try:
                dedupe_cfg = json.loads(args.dedupe_config)
            except (ValueError, TypeError):
                dedupe_cfg = {}
            if not isinstance(dedupe_cfg, dict):
                dedupe_cfg = {}
        preset = str(dedupe_cfg.get("preset") or "std_crop_desat").lower()
        _dedupe_p = _resolve_dedupe_config(dedupe_cfg)
        try:
            dedupe_speed = float(_dedupe_p.get("speed") or 1.0)
        except (TypeError, ValueError):
            dedupe_speed = 1.0
        dedupe_hflip = bool(_dedupe_p.get("hflip", False))
        w, h = ffprobe_resolution(source_path)
        src_fr = ffprobe_framerate(source_path)
        vf, af, bgm_audio = build_dedupe_filter(dedupe_cfg, width=w, height=h, framerate=src_fr, source_path=source_path)
        print(f"去重档位: {preset} (speed={dedupe_speed:.3f}, hflip={dedupe_hflip})", file=sys.stderr)

    # 动态文字水印：开启后在去重/普通滤镜基础上叠加 drawtext
    watermark = None
    if args.watermark:
        try:
            watermark = json.loads(args.watermark)
        except (ValueError, TypeError):
            watermark = None
    if watermark:
        wm_filter = build_watermark_filter(watermark)
        vf = f"{vf},{wm_filter}" if vf else wm_filter
        print(f"动态文字水印已开启: {watermark.get('text', '')}", file=sys.stderr)

    # 图片角标：解析并缓存本地图片路径（Worker/后端已下载到本地）

    if badges:
        valid_paths = [b.get("path") for b in badges if b.get("path") and os.path.isfile(b["path"])]
        print(f"图片角标已开启: {len(valid_paths)} 个", file=sys.stderr)

    # 固定文字角标：解析并准备绘制（最左侧/左下角/右上角等位置）
    text_overlays = []
    if args.text_overlays:
        try:
            raw_texts = json.loads(args.text_overlays)
            if isinstance(raw_texts, list):
                text_overlays = [o for o in raw_texts if isinstance(o, dict)]
        except (ValueError, TypeError):
            text_overlays = []
    if text_overlays:
        print(f"固定文字角标已开启: {len(text_overlays)} 条", file=sys.stderr)

    # 源视频字幕打码：打掉片源自带字幕（独立开关，不依赖 ASR 字幕烧录）。
    # 时间轴优先用 --subtitle-mask 里携带的 srt，其次回退到 args.subtitle。
    subtitle_mask = _parse_subtitle_mask_config(args.subtitle_mask)
    if subtitle_mask:
        if not subtitle_mask.get("srt") and args.subtitle:
            subtitle_mask["srt"] = args.subtitle
        style = subtitle_mask.get("style") or SUBTITLE_MASK_STYLE_DEFAULT
        temporal = bool(subtitle_mask.get("temporal"))
        spatial = bool(subtitle_mask.get("spatial"))
        # 打码预设：把 temporal/spatial 两个独立开关收敛为 自动/精细/快速 三档，降低
        # 配置出错率。未传 preset 时保持旧的 temporal/spatial 显式开关（向后兼容）。
        preset = (subtitle_mask.get("preset") or "").strip().lower()
        if preset in ("auto", "自动", "fine", "精细", "quick", "快速"):
            if preset in ("fine", "精细"):
                # 精细：帧级 + 空间子区域，最精确（更慢）。
                temporal, spatial = True, True
            elif preset in ("quick", "快速"):
                # 快速：固定区域全程打码，最快（不做帧级/时间轴检测）。
                temporal, spatial = False, False
            else:  # auto / 自动
                # 自动：SRT 动态窗口优先，无 SRT 时帧级检测回退；兼顾效果与速度。
                temporal, spatial = True, False
            print(f"源字幕打码已开启: preset={preset}, style={style}, temporal={temporal}, spatial={spatial}", file=sys.stderr)
        else:
            print(f"源字幕打码已开启: style={style}, temporal={temporal}, spatial={spatial}", file=sys.stderr)
        # 去重模式同步标记：apply_subtitle_mask 需按去重的镜像(hflip)与变速(speed)
        # 对打码区域/时间轴做同步变换，否则"去重后字幕打码不起作用"（区域错位+时间错位）。
        if dedupe_hflip:
            subtitle_mask["__hflip"] = True
        if dedupe_speed and dedupe_speed != 1.0:
            subtitle_mask["__scale"] = dedupe_speed
        if not temporal:
            print("提示: temporal=false 会按检测到的字幕区域全程打码（字幕/水印不在的时段也会被马赛克）。"
                  "若字幕只在几帧出现，建议开启 temporal=true 启用帧级检测。", file=sys.stderr)
        # 自动检测字幕真实位置：字幕常在居中偏下而非底部，固定底部横带会打偏。
        # 用 OpenCV 在字幕出现的时刻采样帧，检测文字横带位置；检测成功则覆盖默认区域。
        # 支持多横带（旁白 + 对话字幕可能落在不同纵向位置），返回 list[区域]。
        detect_srt = subtitle_mask.get("srt") or ""
        detected = detect_subtitle_region(source_path, detect_srt)
        detect_w, detect_h = ffprobe_size(source_path)
        if detected:
            # 过滤掉落在画面上半部（<55%）的误检（上部标题/角标/水印），只保留
            # 字幕真实常驻的中下部区域。
            regions = []
            for (dx, dy, dw, dh) in detected:
                if dy + dh < detect_h * 0.55:
                    print(f"源字幕打码自动定位跳过上部误检 ({dx},{dy},{dw},{dh}) @ {detect_w}x{detect_h}",
                          file=sys.stderr)
                    continue
                regions.append((dx, dy, dw, dh))
            if regions:
                # 保留每个独立的字幕子区域（旁白/对话分处不同纵向位置），供"多区域 ×
                # 各自时间窗口"精细化打码逐区域处理，避免合并成大横带后只用一个 y/一个
                # 阈值导致低密度旁白漏打、其它高度字幕漏打。
                subtitle_mask["__regions"] = regions
                # 合并出一个默认区域，用于无 temporal 的兜底与 x/y/width/height 定位。
                merged_regions = _merge_regions(regions)
                subtitle_mask["x"] = merged_regions[0][0]
                subtitle_mask["y"] = merged_regions[0][1]
                subtitle_mask["width"] = merged_regions[0][2]
                subtitle_mask["height"] = merged_regions[0][3]
                subtitle_mask["__detect_w"] = detect_w
                subtitle_mask["__detect_h"] = detect_h
                print(f"源字幕打码自动定位: {len(regions)} 个字幕区域 @ {detect_w}x{detect_h}"
                      + "".join(f" ({dx},{dy},{dw},{dh})" for (dx, dy, dw, dh) in regions), file=sys.stderr)
            else:
                print("源字幕打码自动定位未命中中下部字幕带，回退默认底部横带", file=sys.stderr)
        else:
            print("源字幕打码自动定位失败，回退默认区域（底部横带）", file=sys.stderr)

        # 精细化（temporal）模式：在检测出的区域内按时间采样判断字幕/水印实际
        # 在哪些时段出现，只在出现时打码，其余画面零改动。不依赖 SRT，适用于
        # 任意片源字幕/水印；检测失败时回退到 SRT 时间轴或全程打码。
        if subtitle_mask.get("temporal"):
            # —— 优先走 SRT 时间轴驱动的动态打码（用户的抽帧方案）——
            # 我们已从 ASR 选点拿到源视频的 SRT（标注对话/旁白/字幕出现时刻）。
            # 据此只需在这些时刻抽帧定位字幕文字的紧凑位置，而不是对整段视频逐帧
            # (0.5s 步长) 扫描，检测成本低得多；且每个窗口用自己检测到的紧凑外接框
            # (x,y,w,h)，字幕在不同时间位于不同纵向位置（旁白 vs 对话）时各自精确
            # 覆盖，不会把多个位置合并成宽大横带（解决"打码区域太大"），也只在
            # SRT 标注的字幕时段打码（解决"没字幕也打码"）。
            dynamic_srt = subtitle_mask.get("srt") or ""
            if dynamic_srt and os.path.isfile(dynamic_srt):
                dyn = detect_subtitle_dynamic_regions(source_path, dynamic_srt)
                if dyn:
                    subtitle_mask["__dynamic_windows"] = dyn
                    # 去重变速会把字幕时间轴压缩，这里按 __scale 缩放到成品时间轴。
                    subtitle_mask["__temporal_windows"] = [(s, e) for (s, e, *_ ) in dyn]
                    print(f"源字幕打码 SRT 动态检测: {len(dyn)} 个字幕窗口"
                          + "".join(f" (t={s:.1f}-{e:.1f} @ {x},{y},{w},{h})"
                                    for (s, e, x, y, w, h) in dyn), file=sys.stderr)
            if not subtitle_mask.get("__dynamic_windows"):
                # 无 SRT 或 SRT 驱动检测未命中时，回退到全时间轴逐帧检测。
                region = (int(subtitle_mask.get("x", 0)), int(subtitle_mask.get("y", 0)),
                          int(subtitle_mask.get("width", 0)), int(subtitle_mask.get("height", 0)))
                # 优先用已检测到的实际区域；若区域检测失败，用默认比例区域兜底。
                if region[2] <= 0 or region[3] <= 0:
                    w0, h0 = ffprobe_size(source_path)
                    region = _subtitle_mask_area(subtitle_mask, w0, h0)
                # 多区域帧级检测：片源含旁白+对话字幕等多个纵向横带时，各带文字密度差异
                # 可能很大（旁白单行稀、对话多行密）。若只对合并后的大区域统一取一个
                # temporal 阈值，会被高密度对话带拉高，导致低密度旁白字幕整段漏检
                # （"旁白字幕没有成功识别并打码"根因）。改为对每个子区域分别做 temporal
                # 检测、各用自己的阈值，记录每个区域自己的出现时段；打码时每个区域只在
                # 各自的时段、各自纵向位置打码，避免"用一个 y 覆盖全部导致其他高度字幕漏打"。
                sub_regions = subtitle_mask.get("__regions")
                region_windows = []
                if sub_regions:
                    for sr in sub_regions:
                        sr_tw = detect_subtitle_temporal_windows(source_path, sr)
                        if sr_tw:
                            region_windows.append([sr, [(s, e) for (s, e) in sr_tw]])
                # 无多区域或检测失败时回退到单一整体区域。
                if not region_windows:
                    tw = detect_subtitle_temporal_windows(source_path, region)
                    if tw:
                        region_windows.append([region, [(s, e) for (s, e) in tw]])
                if region_windows:
                    # 汇总总出现时段（用于展示与日志）
                    all_tw = []
                    for _, rw in region_windows:
                        all_tw.extend(rw)
                    all_tw.sort()
                    merged_tw = []
                    for (s, e) in all_tw:
                        if merged_tw and s <= merged_tw[-1][1] + 0.6:
                            merged_tw[-1][1] = max(merged_tw[-1][1], e)
                        else:
                            merged_tw.append([s, e])
                    subtitle_mask["__temporal_windows"] = [(s, e) for (s, e) in merged_tw]
                    subtitle_mask["__region_windows"] = region_windows
                    print(f"源字幕打码帧级检测: {len(region_windows)} 个区域, "
                          f"{sum(len(rw) for _, rw in region_windows)} 个出现时段", file=sys.stderr)
                else:
                    print("源字幕打码帧级检测未命中，回退 SRT 时间轴或全程打码", file=sys.stderr)

    # 恒定水印/角标打码：打掉片源固定水印（独立开关，与字幕打码互不干扰）。
    # 检测原理与字幕相反：水印几乎每帧都在（presence≈1），对话字幕间歇出现（≈0.6）。
    watermark_mask = _parse_subtitle_mask_config(args.watermark_mask)
    if watermark_mask:
        style = watermark_mask.get("style") or SUBTITLE_MASK_STYLE_DEFAULT
        print(f"恒定水印打码已开启: style={style}", file=sys.stderr)
        # 去重 hflip 镜像同步标记（与字幕打码一致）：打码区域基于源坐标检测，
        # 去重镜像后需在 apply_subtitle_mask 内部做 x 镜像，否则水印打码位置会错。
        if dedupe_hflip:
            watermark_mask["__hflip"] = True
        # 自动检测恒定水印区域；显式提供 x/y/width/height 时跳过检测（信任手动配置）。
        if not (watermark_mask.get("x") is not None and watermark_mask.get("y") is not None
                and (watermark_mask.get("width") or watermark_mask.get("w")) is not None
                and (watermark_mask.get("height") or watermark_mask.get("h")) is not None):
            wm_detected = detect_watermark_region(source_path)
            if wm_detected:
                # 支持多个固定水印（顶部 + 底部角标等），全部分别打码。
                # 注意：检测结果先经 _merge_regions 合并重叠/相邻横带，实际打码用
                # 的是合并后的区域（否则同一位置被拆成多个重叠带、日志与实际不一致）。
                wm_merged = _merge_regions(wm_detected)
                watermark_mask["__regions"] = wm_merged
                wx, wy, ww, wh = wm_merged[0]
                watermark_mask["x"] = wx
                watermark_mask["y"] = wy
                watermark_mask["width"] = ww
                watermark_mask["height"] = wh
                detect_w, detect_h = ffprobe_size(source_path)
                watermark_mask["__detect_w"] = detect_w
                watermark_mask["__detect_h"] = detect_h
                print(f"恒定水印打码自动定位: {len(wm_detected)} 个原始带, 合并为 {len(wm_merged)} 个水印区域 @ {detect_w}x{detect_h}"
                      + "".join(f" ({wx},{wy},{ww},{wh})" for (wx, wy, ww, wh) in wm_merged), file=sys.stderr)
            else:
                print("恒定水印打码自动定位失败，回退默认区域（底部水印带）", file=sys.stderr)

    # 输出档位降档滤镜追加到滤镜链末尾（覆盖到每个切片的重编码滤镜链）。
    # tier_filter 非空时 vf 不再为空，slice_segment 会强制走重编码（而非 copy 快速通道），
    # 从而保证 scale/fps 真正生效；concat 各段同参数可安全拼接。
    if tier_filter:
        vf = f"{vf},{tier_filter}" if vf else tier_filter

    # Group segments by name（而非 idx）：同 name 的多段（如 dedupe 变体拆段）
    # 按顺序拼接为单一输出。scrub 模式下同一 idx 的片段共享同一 name，等效于原行为。
    groups = {}
    for start, end, name, idx in segments:
        groups.setdefault(name, []).append((start, end, name))

    # 钩子拼接：把钩子视频作为片头注入目标切片组（part_0），与本体同一次
    # concat 归一化，只重编码一次，避免在 apply_cover_first_frame 之后再二次拼接。
    # 最终顺序：[封面帧][钩子][本体]（无封面则 [钩子][本体]）。
    hook_part_path = None
    hook_target_key = None
    hook_dur = 0.0
    # combine 钩子链任务级缓存（2026-11-20 评审 P0-1）：None=未构建。
    # combine 模式所有变体共用同一条「全部钩子 concat」片头，此前每个成品都在
    # 自己的 TemporaryDirectory 里重建整条链（518s 链 × N 成品全量重编码 ≈ 任务
    # 总耗时 85%）。改为循环外只建一次、循环内只读复用；缓存目录放 output_dir
    # 同级（任务临时目录内，随任务被 Worker 清理），不落 node 根目录避开
    # cleanupOrphanDirs 的 UUID 清扫，也不会被当成成品上传。finally 里兜底 rmtree。
    combine_hook_part = None
    combine_hook_dur = 0.0
    # 钩子/片尾按本体签名编码（2026-11-23 优化）：使成品 concat 可以走流拷贝，
    # 免去每成品一次全量重编码。源非 h264/hevc 或音轨非 aac 时 match 为 None，
    # 钩子/片尾沿用旧编码 → 签名不一致 → concat 自动回退 filter_complex（零回归）。
    _src_sig = _av_signature(source_path)
    _match_args = _build_match_encoder_args(_src_sig, encoder, threads)
    _src_pix = (_src_sig[3] if _src_sig and _src_sig[3] else "yuv420p")
    # SAR 也须对齐本体（部分源片 SAR 非 1:1，如 1281:1280；强制 1:1 会破坏流拷贝拼接）
    _src_sar = (_src_sig[4] if _src_sig and _src_sig[4] else "1:1")
    print(f"[match] src_sig={_src_sig} sar={_src_sar} match={'on' if _match_args else 'off'}", file=sys.stderr)

    # 片尾视频（2026-11-23 用户需求）：任务级缓存——只归一化转码一次，所有成品
    # 组末尾复用同一段（与钩子同规格对齐：scale+crop 到档位、同 vf 链、同 af）
    outro_part = None
    outro_dur = 0.0
    outro_cache_dir = None
    outro_path_arg = args.outro
    # 源片预叠加只覆盖本体段：片尾是独立素材，需单独预叠一次角标（仅预叠加
    # 成功时做——预叠加失败会走成品级 apply_badges 回退，那里已含片尾，避免双叠）。
    if badges_preapplied and outro_path_arg and os.path.isfile(outro_path_arg):
        outro_path_arg = prebadge_asset_paths(
            [outro_path_arg], badges, threads, encoder,
            default_width=args.badge_default_width)[0]
    if outro_path_arg and os.path.isfile(outro_path_arg):
        outro_dur = ffprobe_duration(outro_path_arg) or 0.0
        if outro_dur > 0:
            outro_cache_dir = tempfile.mkdtemp(
                prefix="outro_",
                dir=os.path.dirname(os.path.abspath(args.output_dir)) or None,
            )
            outro_part = os.path.join(outro_cache_dir, "outro_part.mp4")
            o_w = tier_w or 1280
            o_h = tier_h or 720
            o_fps = _fps_value(tier_fps) if tier_fps else 25.0
            outro_vf = (
                f"scale={o_w}:{o_h}:force_original_aspect_ratio=increase,"
                f"crop={o_w}:{o_h},fps={o_fps:.3f},setsar={_src_sar},format={_src_pix}"
            )
            if vf:
                outro_vf = f"{outro_vf},{vf}"
            _stage(f"片尾转码中（{outro_dur:.1f}s，任务级缓存）")
            slice_segment(outro_path_arg, 0.0, outro_dur, outro_part,
                          vf=outro_vf, af=af, threads=threads, encoder=encoder,
                          bgm=bgm_audio, enc_args_override=_match_args)
            print(f"片尾拼接: {os.path.basename(outro_path_arg)} (时长 {outro_dur:.3f}s) [任务级缓存，所有成品复用]", file=sys.stderr)
        else:
            print("警告: 片尾视频时长探测失败，跳过片尾拼接", file=sys.stderr)
    elif outro_path_arg:
        print("警告: 片尾视频文件不存在，跳过片尾拼接", file=sys.stderr)
    chain_cache_dir = None
    # 钩子任务级缓存目录（2026-12-03 task #109，sequential/random/分配表模式）：
    # 同任务内同一钩子的转码参数严格恒定（tier 几何/fps/sar/pix/vf/af/p_threads/
    # encoder/bgm/_match_args 均在成品外确定）→ 每钩编一次、复用拷贝；
    # 目录在任务输出目录父级下，随任务目录级联清理，finally 再兜底 rmtree。
    hook_cache_dir = None
    # 钩子视频：--hook 可重复传入多个路径（文件夹方式，切片时按顺序循环取用）。
    # 过滤出不存在的文件，保留有效钩子列表。
    hook_paths = [h for h in (args.hook or []) if os.path.isfile(h)]
    if (args.hook or []) and not hook_paths:
        print("警告: 所有钩子视频文件均不存在，跳过钩子拼接", file=sys.stderr)
    if hook_paths:
        if not groups:
            print("警告: 无任何切片分组，跳过钩子拼接", file=sys.stderr)
            hook_paths = []
        elif args.hook_all:
            # 钩子注入所有切片组（每个候选片段都带钩子片头，与封面行为对齐）
            print(f"钩子拼接: {len(hook_paths)} 个钩子（按顺序循环）-> 注入全部切片组 ({len(groups)} 组)", file=sys.stderr)
        else:
            if args.hook_target and args.hook_target in groups:
                hook_target_key = args.hook_target
            else:
                # 未指定或指定不存在时，默认注入首个切片组
                hook_target_key = next(iter(groups))
                if args.hook_target:
                    print(f"警告: 钩子目标切片名 '{args.hook_target}' 不存在，回退到首个切片组 '{hook_target_key}'", file=sys.stderr)
            print(f"钩子拼接: {len(hook_paths)} 个钩子（按顺序循环）-> 注入切片组 '{hook_target_key}'", file=sys.stderr)
    if badges_preapplied and hook_paths:
        # 源片预叠加只覆盖本体段：钩子是独立素材，需单独预叠一次角标（每钩子
        # 文件只编码一次、所有成品复用），否则成品钩子段缺角标（回归旧成品级
        # apply_badges 的整条覆盖语义）。同理仅预叠加成功时做，防双叠。
        hook_paths = prebadge_asset_paths(
            hook_paths, badges, threads, encoder,
            default_width=args.badge_default_width)

    # 字幕开启时，预计算源视频的语音（非静音）区间，用于"只在说话时显示字幕"。
    # 静音/停顿期间字幕自动隐藏，避免字幕一直挂在屏幕上。
    # detect_speech_windows 失败返回 [] 时回退为整段都显示，不影响烧录。
    speech_windows = detect_speech_windows(source_path) if args.subtitle else []

    try:
        outputs = []
        # 钩子混搭输出规划（--hook-mix-output-count）：
        #   random/combine + 指定数量 > 1 时，总共生成指定数量的成品：
        #   先每个切片组出 1 个（v1，沿用组名），多出的按组循环补齐（-v2/-v3… 后缀）。
        #   2026-11-20 放宽：单钩子也支持多输出（N 个成品 = 本体 × 同一钩子组合），
        #   不再要求多钩子；未启用时维持原行为：每组 1 个成品。
        hook_mix_mode = args.hook_mix_mode or "sequential"
        hook_mix_output_count = args.hook_mix_output_count or 0
        hook_position = args.hook_position or "head"
        use_multi_output = (
            hook_mix_output_count > 1
            and hook_mix_mode in ("random", "combine")
            and len(hook_paths) >= 1
            and len(groups) > 0
        )
        group_keys = list(groups.keys())
        if not use_multi_output:
            hook_mix_output_count = len(groups)
        # 生成 (切片组, 变体序号) 序列：i 循环走组序，超出组数后从第 1 组开始补变体
        assignments = []
        for i in range(hook_mix_output_count):
            gk = group_keys[i % len(group_keys)]
            assignments.append((gk, i // len(group_keys) + 1))
        # random 模式：预先为每个输出随机选一个钩子下标（变体间尽量不同）。
        # 2026-12-03 task #109：由存路径改为存下标——下标同时是任务级缓存的键。
        preselected_hooks = []
        if use_multi_output and hook_mix_mode == "random":
            preselected_hooks = [random.randrange(len(hook_paths)) for _ in range(len(assignments))]
        # 真分片二期：后端预排的显式钩子分配表（docs/1128-v2）。提供时完全取代
        # random.choice / sequential round-robin——跨片多样性与覆盖由后端保证，
        # 引擎只消费；长度/类型不符即 fail-fast（退出码 2），绝不静默回退随机。
        hook_assignments = None
        if getattr(args, "hook_assignments", None):
            try:
                hook_assignments = json.loads(args.hook_assignments)
            except (ValueError, TypeError) as _e:
                print(f"错误: --hook-assignments JSON 解析失败: {_e}", file=sys.stderr)
                sys.exit(2)
            if (
                not isinstance(hook_assignments, list)
                or len(hook_assignments) != len(assignments)
                or any(not isinstance(x, int) or x < 0 for x in hook_assignments)
            ):
                got = len(hook_assignments) if isinstance(hook_assignments, list) else type(hook_assignments).__name__
                print(
                    f"错误: --hook-assignments 长度/类型不符（收到 {got}，需要 {len(assignments)} 个非负整数下标）",
                    file=sys.stderr,
                )
                sys.exit(2)
            print(f"钩子显式分配表生效: {len(hook_assignments)} 个输出 ← {len(hook_paths)} 个钩子", file=sys.stderr)
        total = len(assignments)
        # 成品级并发（2026-11-25 用户需求）：P>1 时同一节点内并行处理多个成品
        # （每成品独立临时目录与 ffmpeg 进程），threads 按 P 均分防超卖。
        # combine 模式的钩子链缓存是任务级共享写入文件，暂不并发（自动回退 P=1）。
        product_concurrency = max(1, int(args.product_concurrency or 1))
        if hook_mix_mode == "combine" and use_multi_output and len(hook_paths) > 1:
            product_concurrency = 1
        p_threads = max(1, threads // product_concurrency) if product_concurrency > 1 else threads
        import threading as _threading
        from concurrent.futures import ThreadPoolExecutor as _Pool, as_completed as _as_completed
        _out_lock = _threading.Lock()
        _stage_lock = _threading.Lock()
        _emitted_stages = set()
        _state = {"completed": 0}
        # 钩子缓存：hook_idx -> (cached_path, hook_dur) + per-key 构建锁
        #（P>1 并发命中同一未构建钩子时，锁内双检防重复编码/互相覆盖）
        hook_cache_map = {}
        hook_cache_locks = {}
        _hook_cache_tl = _threading.Lock()

        def _completed():
            with _stage_lock:
                return _state["completed"]

        def _emit_once(key, msg):
            # 原「processed == 0 才打」的首次阶段文案：并发下改为按 key 只打一次
            with _stage_lock:
                if key in _emitted_stages:
                    return
                _emitted_stages.add(key)
            _stage(msg)

        def _process_one(idx, name_key, variant):
            nonlocal hook_cache_dir
            # 钩子视频按顺序循环取用（round-robin）：每个输出依次取下一个钩子，
            # 取完一轮再从第一个开始，确保所有钩子都被用到、且不会饿死末尾钩子。
            group = groups[name_key]
            # 变体命名：v1 沿用组名（向后兼容），v2+ 追加 -vN 后缀避免覆盖。
            # 后缀必须插在扩展名之前（如 clip_01-v2.mp4），否则 ffmpeg 无法按
            # 扩展名识别封装格式导致「Error initializing the muxer: Invalid argument」。
            name = safe_name(name_key)
            if use_multi_output and variant > 1:
                stem, ext = os.path.splitext(name)
                name = f"{stem}-v{variant}{ext or '.mp4'}"
            out_path = os.path.join(args.output_dir, name)
            parts = []
            transition_seams = []
            head_hook_index = None
            tail_hook_part = None
            # _process_one 内任何对 hook_dur 的赋值都会让 Python 将其视为局部变量；
            # 无钩子路径也必须先初始化，否则 concat 后的字幕前置量计算会抛
            # UnboundLocalError（2026-11-26 112 节点真实无钩子重剪验收命中）。
            hook_dur = 0.0
            with tempfile.TemporaryDirectory() as tmp:
                part_offset = 0
                hook_injected = False
                # 钩子注入：目标组把钩子视频作为 part_0，本体各段从 part_1 起编号。
                # 钩子与本体共用同一套 vf/af/threads/encoder 归一化，保证 concat 参数对齐。
                # 注意：钩子是独立视频文件，其原生分辨率/帧率/编码可能与本体(源视频)不同。
                # 若仅复用 vf(无去重/水印/降档时 vf 为空)会让钩子走流拷贝切片，与本体规格
                # 不一致 -> concat demuxer 免重编码拼接产出混规格坏片。故钩子段始终显式归一化
                # 到本体(源/档位)分辨率+帧率+像素格式，并强制本组 concat 走重编码。
                if args.hook_all or name_key == hook_target_key:
                    hook_injected = True
                    if hook_mix_mode == "combine" and len(hook_paths) > 1:
                        # combine 模式：所有钩子依次拼接成完整片头（part_0 为多个钩子 concat）。
                        # 各变体共用同一钩子组合（combine 本身即拼接全部钩子）——
                        # 2026-11-20 评审 P0-1：链提升为任务级缓存，只构建一次，
                        # 后续成品只读复用（缓存目录在任务临时目录内，见循环外注释）。
                        if combine_hook_part is None:
                            if chain_cache_dir is None:
                                chain_cache_dir = tempfile.mkdtemp(
                                    prefix="hookchain_",
                                    dir=os.path.dirname(os.path.abspath(args.output_dir)) or None,
                                )
                            hook_parts_concat = []
                            hook_total_dur = 0.0
                            for ci, chp in enumerate(hook_paths):
                                ch_dur = ffprobe_duration(chp) or 0.0
                                hook_total_dur += ch_dur
                                ch_part = os.path.join(chain_cache_dir, f"hook_{ci}.mp4")
                                hook_w = tier_w or 1280
                                hook_h = tier_h or 720
                                hook_fps = _fps_value(tier_fps) if tier_fps else 25.0
                                hook_vf = (
                                    f"scale={hook_w}:{hook_h}:force_original_aspect_ratio=increase,"
                                    f"crop={hook_w}:{hook_h},fps={hook_fps:.3f},setsar={_src_sar},format={_src_pix}"
                                )
                                if vf:
                                    hook_vf = f"{hook_vf},{vf}"
                                _stage(f"钩子转码 {ci + 1}/{len(hook_paths)}（{os.path.basename(chp)} {ch_dur:.1f}s）")
                                slice_segment(chp, 0.0, ch_dur, ch_part,
                                              vf=hook_vf, af=af, threads=p_threads, encoder=encoder,
                                              bgm=bgm_audio, enc_args_override=_match_args)
                                # 建链心跳（2026-11-21 性能复评 P1）：超长钩子链构建可超
                                # 30min，期间必须刷新卡死检测心跳——同档位百分比在 worker
                                # 侧只续 lease 不重写 Redis，正好只当心跳用
                                print("PROGRESS:0")
                                hook_parts_concat.append(ch_part)
                                print(f"钩子拼接[combine]: {os.path.basename(chp)} (时长 {ch_dur:.3f}s)", file=sys.stderr)
                            # concat 所有钩子段为完整片头 part_0（缓存目录不进 output_dir，
                            # 不会被当成成品上传）
                            hook_part = os.path.join(chain_cache_dir, "part_0.mp4")
                            concat_list = os.path.join(chain_cache_dir, "hook_concat.txt")
                            with open(concat_list, "w") as f:
                                for hp in hook_parts_concat:
                                    f.write(f"file '{hp}'\n")
                            concat_cmd = [
                                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                                "-i", concat_list,
                            ]
                            concat_cmd += build_encoder_args(encoder, threads)
                            concat_cmd += ["-c:a", "aac", "-b:a", "128k", hook_part]
                            subprocess.run(concat_cmd, capture_output=True, check=True)
                            hook_dur = hook_total_dur
                            combine_hook_part = hook_part
                            combine_hook_dur = hook_dur
                            print(f"钩子拼接[combine]: 已拼接 {len(hook_parts_concat)} 个钩子 (总时长 {hook_dur:.3f}s) [任务级缓存，后续成品复用]", file=sys.stderr)
                        else:
                            hook_part = combine_hook_part
                            hook_dur = combine_hook_dur
                            print(f"钩子拼接[combine 缓存复用]: (总时长 {hook_dur:.3f}s) -> 切片 '{name}'", file=sys.stderr)
                    else:
                        # sequential 或 random：取一个钩子作为片头。
                        # 三分支统一产出 hook_idx（下标），随后走任务级缓存
                        #（2026-12-03 task #109）：同任务同一钩子只编码一次，
                        # 其余成品从缓存拷贝 part_0（免重编码，墙钟大头）。
                        if hook_assignments is not None:
                            # 真分片二期：消费后端预排的显式分配表（对齐 assignments 序）
                            hook_idx = hook_assignments[idx] % len(hook_paths)
                        elif hook_mix_mode == "random" and len(hook_paths) > 1:
                            if use_multi_output:
                                # 使用预先随机选好的钩子下标（每个输出一个，变体间尽量不同）
                                hook_idx = preselected_hooks[idx]
                            else:
                                hook_idx = random.randrange(len(hook_paths))
                        else:
                            # 顺序循环取用：从钩子文件夹中依次取一个钩子视频作为片头，
                            # 用完一轮后回到第一个（round-robin），保证所有钩子都被用到。
                            hook_idx = idx % len(hook_paths)
                        hook_path = hook_paths[hook_idx]
                        # ── 任务级缓存（全局锁建目录/per-key 锁构建 + 双检 + 原子落盘）──
                        # 目录创建必须在全局锁内：per-key 锁各自独立，两个首编线程
                        # 会各自 mkdtemp 出两个目录，finally 只能删掉变量指向的那个
                        # （12-03 并发回归实测抓到，残留一个 hookcache_ 目录）。
                        with _hook_cache_tl:
                            if hook_cache_dir is None:
                                hook_cache_dir = tempfile.mkdtemp(
                                    prefix="hookcache_",
                                    dir=os.path.dirname(os.path.abspath(args.output_dir)) or None,
                                )
                            _cache_lock = hook_cache_locks.setdefault(hook_idx, _threading.Lock())
                        with _cache_lock:
                            _ent = hook_cache_map.get(hook_idx)
                            if _ent is None:
                                hook_dur = ffprobe_duration(hook_path) or 0.0
                                hook_w = tier_w or 1280
                                hook_h = tier_h or 720
                                hook_fps = _fps_value(tier_fps) if tier_fps else 25.0
                                hook_vf = (
                                    f"scale={hook_w}:{hook_h}:force_original_aspect_ratio=increase,"
                                    f"crop={hook_w}:{hook_h},fps={hook_fps:.3f},setsar={_src_sar},format={_src_pix}"
                                )
                                if vf:
                                    hook_vf = f"{hook_vf},{vf}"
                                cached = os.path.join(hook_cache_dir, f"hook_{hook_idx}.mp4")
                                building = os.path.join(
                                    hook_cache_dir,
                                    f".building.{hook_idx}.{os.getpid()}.{_threading.get_ident()}.mp4",
                                )
                                _stage(f"钩子转码（{os.path.basename(hook_path)} {hook_dur:.1f}s）")
                                slice_segment(hook_path, 0.0, hook_dur, building,
                                              vf=hook_vf, af=af, threads=p_threads, encoder=encoder,
                                              bgm=bgm_audio, enc_args_override=_match_args)
                                os.replace(building, cached)
                                hook_cache_map[hook_idx] = (cached, hook_dur)
                                print(f"钩子缓存[构建 {hook_idx}]: {os.path.basename(hook_path)} (时长 {hook_dur:.3f}s)", file=sys.stderr)
                            else:
                                cached, hook_dur = _ent
                                print(f"钩子缓存[命中 {hook_idx}]: {os.path.basename(cached)} (时长 {hook_dur:.3f}s)", file=sys.stderr)
                        hook_part = os.path.join(tmp, "part_0.mp4")
                        shutil.copyfile(cached, hook_part)
                        print(f"钩子拼接: {os.path.basename(hook_path)} (时长 {hook_dur:.3f}s) -> 切片 '{name}'", file=sys.stderr)
                    if hook_position == "tail":
                        # 片尾模式：钩子暂存，本体各段拼完后再追加到末尾（[封面][本体][钩子]）
                        tail_hook_part = hook_part
                        # 钩子文件已占用 part_0 命名，本体段必须从 part_1 起编号，
                        # 否则本体首段会覆盖同名钩子文件 -> 成品变成本体重复两遍、钩子丢失。
                        part_offset = 1
                        if hook_mix_mode == "combine" and len(hook_paths) > 1:
                            # combine 场景没有单钩子变量（hook_path 未定义），按组合描述
                            print(f"钩子拼接[片尾][combine]: 已拼接 {len(hook_paths)} 个钩子 (总时长 {hook_dur:.3f}s) -> 切片 '{name}'", file=sys.stderr)
                        else:
                            print(f"钩子拼接[片尾]: {os.path.basename(hook_path)} (时长 {hook_dur:.3f}s) -> 切片 '{name}'", file=sys.stderr)
                    else:
                        parts.append(hook_part)
                        head_hook_index = len(parts) - 1
                        part_offset = 1
                _stage(f"成品 {idx + 1}/{total} 切割（{len(group)} 段）")
                for i, (start, end, _) in enumerate(group):
                    part = os.path.join(tmp, f"part_{i + part_offset}.mp4")
                    slice_segment(source_path, start, end, part, vf=vf, af=af, threads=p_threads, encoder=encoder,
                                  bgm=bgm_audio)
                    parts.append(part)
                # 细分进度（2026-11-20 评审 P0-3）：成品内阶段 tick，格式与成品级一致。
                # 同档位百分比在 worker 侧只续 lease 不重复写 Redis（节流），
                # 但足以刷新卡死检测心跳——单成品耗时再长也不会被 stuckTaskLoop 误杀。
                print(f"PROGRESS:{min(99, int((_completed() + 0.6) * 100 / total))}")
                # 接缝转场开关（2026-11-28 用户需求，默认关）：关=硬切+copy-concat
                # 流拷贝快路径（56.2× 拼接差实测，见 /tmp/transbench 基准）；
                # 开=接缝 xfade 叠化（每接缝时长 -0.2s，全片重编码）。固定文字任务
                # 本就重编码，开关对它们只有观感差异。
                _want_transition = bool(getattr(args, "hook_transition", False))
                if head_hook_index is not None:
                    if _want_transition:
                        transition_seams.append(head_hook_index)
                if tail_hook_part:
                    if _want_transition:
                        transition_seams.append(len(parts) - 1)
                    parts.append(tail_hook_part)
                if outro_part:
                    if _want_transition:
                        transition_seams.append(len(parts) - 1)
                    parts.append(outro_part)
                # 仅外部素材接缝加转场；正片内部仍按原顺序硬切。
                # 只有 concat 与文字叠加之间没有其他成品级处理时，才融合为一次编码。
                fuse_text_overlays = _should_fuse_text_overlays(
                    text_overlays,
                    subtitle_mask=subtitle_mask,
                    subtitle=args.subtitle,
                    watermark_mask=watermark_mask,
                    badges=badges,
                    badges_preapplied=badges_preapplied,
                )
                applied_transitions = concat_segments(
                    parts, out_path, threads=p_threads, encoder=encoder,
                    copy_if_possible=True, transition_seams=transition_seams,
                    text_overlays=text_overlays if fuse_text_overlays else None,
                )
                subtitle_lead_offset = _head_subtitle_lead_offset(
                    applied_transitions, head_hook_index, hook_dur,
                )
                seg_times = [(s, e) for s, e, _ in group]
                print(f"PROGRESS:{min(99, int((_completed() + 0.7) * 100 / total))}")
                # 源字幕打码：打掉片源自带字幕（在烧录自己的新字幕之前）
                if subtitle_mask:
                    _emit_once("src_mask", "源字幕打码中")
                    mask_out = out_path + ".masked.mp4"
                    # 精细化（temporal）模式：优先用帧级检测到的"字幕/水印出现时段"，
                    # 把源时间轴窗口转为切片局部时间轴，只在出现时打码。
                    tw = subtitle_mask.get("__temporal_windows") or []
                    # 空间精细化（仅字幕显示区域打码）：在每个出现时段内只对字幕文字
                    # 实际占用的横向子区域打码，而不把整条横带都盖住（需 temporal 开启）。
                    spatial = subtitle_mask.get("__spatial_windows") or []
                    # 多区域 × 各自时间窗口打码：片源含"旁白+对话字幕"等多个纵向横带，
                    # 各带密度/出现时段不同。这里让每个区域在它自己的出现时段、各自
                    # 纵向位置打码，从而把不同高度/密度/时段的字幕一并盖掉（否则漏打
                    # 低密度旁白字幕或只用单一 y 打码导致其它高度字幕漏打）。
                    region_windows = subtitle_mask.get("__region_windows") or []
                    # SRT 驱动的动态字幕区域：每个窗口在各自字幕时段、各自紧凑位置
                    # (x,y,w,h) 打码（最精确）。优先于 region_windows/spatial/全程打码。
                    dynamic_windows = subtitle_mask.get("__dynamic_windows") or []
                    # 普通/快速模式（temporal 与 spatial 均关闭）：在检测出的字幕区域
                    # 全程（至始至终）打码，不再按 SRT 时间轴驱动——否则 SRT 间隙/缺失会
                    # 导致"有时能打有时不能打"，且不符合"区域至始至终盖住"的预期。
                    if dynamic_windows:
                        apply_subtitle_mask(out_path, mask_out, subtitle_mask,
                                            dynamic_windows=dynamic_windows,
                                            seg_times=seg_times,
                                            threads=p_threads, encoder=encoder)
                        os.replace(mask_out, out_path)
                    elif region_windows:
                        apply_subtitle_mask(out_path, mask_out, subtitle_mask,
                                            seg_times=seg_times,
                                            threads=p_threads, encoder=encoder)
                        os.replace(mask_out, out_path)
                    elif spatial:
                        apply_subtitle_mask(out_path, mask_out, subtitle_mask,
                                            spatial_windows=spatial,
                                            seg_times=seg_times,
                                            threads=p_threads, encoder=encoder)
                        os.replace(mask_out, out_path)
                    elif tw:
                        # 去重变速(speed)会压缩画面时间轴，源时间窗口需按 speed 缩放，
                        # 否则 temporal 打码窗口与变速后的画面错位。
                        mask_enable = _source_intervals_to_local_enable(tw, seg_times, dedupe_speed)
                        # 精细化：仅在字幕出现时段打码；该切片内无字幕出现则不打码。
                        if mask_enable:
                            apply_subtitle_mask(out_path, mask_out, subtitle_mask,
                                                enable=mask_enable,
                                                threads=p_threads, encoder=encoder)
                            os.replace(mask_out, out_path)
                    else:
                        # 普通/快速模式（temporal 与 spatial 均关闭）：
                        # 在自动检测出的字幕区域全程（至始至终）打码，不再按 SRT 时间轴
                        # 驱动——SRT 间隙/缺失会导致"有时能打有时不能打"，且不符合
                        # "定位到字幕区域后至始至终打码"的预期。SRT 时间轴仅用于精细化模式。
                        apply_subtitle_mask(out_path, mask_out, subtitle_mask,
                                            enable="",
                                            threads=p_threads, encoder=encoder)
                        os.replace(mask_out, out_path)
                # 源字幕打码完成（若启用）→ 阶段 tick
                print(f"PROGRESS:{min(99, int((_completed() + 0.75) * 100 / total))}")
                # 字幕烧录：开启后按该切片的源时间段从源 SRT 截取并烧录到成品
                if args.subtitle:
                    sub_srt = os.path.join(tmp, "clip_subtitle.srt")
                    # 去重变速(speed)会压缩视频时长，ASR 字幕时间轴需按 speed 缩放，
                    # 否则字幕与语音/画面错位、末尾字幕超出视频时长而显示不全。
                    build_clip_subtitle(args.subtitle, seg_times, sub_srt, speech_windows,
                                        scale=dedupe_speed,
                                        lead_offset=subtitle_lead_offset)
                    sub_out = out_path + ".sub.mp4"
                    # 源字幕对齐：开启对齐开关且有源字幕打码时，把 ASR 字幕默认位置
                    # 对齐到检测到的打码区域（与被打掉的源字幕位置重合）。
                    margin_v = None
                    if subtitle_align_mask and subtitle_mask:
                        cur_w, cur_h = ffprobe_size(out_path)
                        m = subtitle_mask_bottom_margin(subtitle_mask, cur_w, cur_h)
                        if m >= 0:
                            margin_v = m
                    _emit_once("asr_burn", "ASR 字幕烧录中")
                    burn_subtitle(out_path, sub_srt, sub_out, threads=p_threads, encoder=encoder,
                                  font_ratio=subtitle_font_ratio,
                                  spacing=subtitle_spacing,
                                  style=args.subtitle_style,
                                  font_color=args.subtitle_color,
                                  border_color=args.subtitle_border_color,
                                  bold=subtitle_bold,
                                  margin_v=margin_v,
                                  margin_ratio=subtitle_margin_ratio)
                    os.replace(sub_out, out_path)
                    # 字幕烧录完成 → 阶段 tick
                    print(f"PROGRESS:{min(99, int((_completed() + 0.8) * 100 / total))}")
            # 恒定水印/角标打码：切片+字幕完成后，打掉片源固定水印（全程打码，
            # 水印是恒定元素无时间轴可言；区域由自动检测或手动 x/y/width/height 指定）。
            if watermark_mask:
                _emit_once("wm_mask", "水印打码中")
                wm_out = out_path + ".wmask.mp4"
                apply_subtitle_mask(out_path, wm_out, watermark_mask,
                                    enable="",
                                    threads=p_threads, encoder=encoder)
                os.replace(wm_out, out_path)
                print(f"恒定水印打码完成: {os.path.basename(out_path)}", file=sys.stderr)
            # 恒定水印打码完成 → 阶段 tick
            print(f"PROGRESS:{min(99, int((_completed() + 0.85) * 100 / total))}")
            # 图片角标：预叠加成功时成品天然带角标，跳过成品级 pass（防重复叠加，
            # 也省去每成品一次全量重编码）；仅预叠加失败/不可用时回退到此处。
            if badges and not badges_preapplied:
                _emit_once("badge", "角标叠加中")
                badge_out = out_path + ".badge.mp4"
                apply_badges(
                    out_path, badge_out, badges,
                    threads=p_threads, encoder=encoder,
                    default_width=args.badge_default_width,
                )
                os.replace(badge_out, out_path)
                # 角标叠加完成 → 阶段 tick
                print(f"PROGRESS:{min(99, int((_completed() + 0.88) * 100 / total))}")
            # 固定文字角标：在图片角标之后再叠加文字（文字常叠在角标之上层）。
            # 已融合（含 concat 内两遍回退）时跳过编码，但保留原阶段进度。
            if text_overlays:
                if not fuse_text_overlays:
                    txt_out = out_path + ".textov.mp4"
                    apply_text_overlays(
                        out_path, txt_out, text_overlays,
                        threads=p_threads, encoder=encoder,
                    )
                    os.replace(txt_out, out_path)
                # 固定文字角标完成 → 阶段 tick
                print(f"PROGRESS:{min(99, int((_completed() + 0.91) * 100 / total))}")
            # 视频封面：将封面叠加到成品第一帧作为视频首帧
            if args.cover:
                cover_out = out_path + ".coverout.mp4"
                _emit_once("cover", "封面首帧叠加中")
                apply_cover_first_frame(out_path, args.cover, cover_out, threads=p_threads, encoder=encoder)
                if os.path.isfile(cover_out):
                    os.replace(cover_out, out_path)
                # 封面首帧完成 → 阶段 tick
                print(f"PROGRESS:{min(99, int((_completed() + 0.93) * 100 / total))}")
            duration = ffprobe_duration(out_path)
            with _out_lock:
                outputs.append((name, duration))
                _state["completed"] += 1
                print(f"PROGRESS:{int(_state['completed'] * 100 / total)}", flush=True)
                print(f"OUTPUT:{name}:{duration:.3f}", flush=True)

        if product_concurrency <= 1:
            for _idx, (_nk, _v) in enumerate(assignments):
                _process_one(_idx, _nk, _v)
        else:
            _errs = []
            with _Pool(max_workers=product_concurrency) as _ex:
                _futs = [_ex.submit(_process_one, _i, _nk, _v)
                         for _i, (_nk, _v) in enumerate(assignments)]
                for _f in _as_completed(_futs):
                    try:
                        _f.result()
                    except Exception as _e:  # noqa: BLE001
                        _errs.append(_e)
            if _errs:
                # 并发下兄弟成品可能已继续跑完一段才汇总报错：取首个异常上抛，
                # 语义与串行版一致（任务失败），但失败信息保留第一条根因。
                raise _errs[0]

        print("PROGRESS:100")
    finally:
        # 清理钩子任务级缓存目录（正常由任务目录级联清理，这里兜底防残留；
        # 含崩溃残留的 .building.* 半成品——同目录 rmtree 一并带走）
        if hook_cache_dir and os.path.isdir(hook_cache_dir):
            shutil.rmtree(hook_cache_dir, ignore_errors=True)
        # 清理 combine 钩子链任务级缓存目录（正常由任务目录级联清理，这里兜底防残留）
        if chain_cache_dir and os.path.isdir(chain_cache_dir):
            shutil.rmtree(chain_cache_dir, ignore_errors=True)
        # 清理片尾视频任务级缓存目录（同上兜底）
        if outro_cache_dir and os.path.isdir(outro_cache_dir):
            shutil.rmtree(outro_cache_dir, ignore_errors=True)
        # 清理中间产物源片（source_path 曾被重指向：竖屏转横屏临时片 / 带角标
        # 预叠源片——均为可再生的临时文件，成品已产出，不占任务目录磁盘）
        if source_path != args.source and os.path.isfile(source_path):
            try:
                os.unlink(source_path)
            except OSError:
                pass


def parse_vert2horiz_config(raw: str) -> dict | None:
    """解析 --vert2horiz 参数（后端下发的 JSON 配置），未启用返回 None。"""
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None
    return cfg


def apply_vert2horiz(source: str, cfg: dict) -> str:
    """若素材为竖屏，先执行竖屏转横屏预处理，返回转码后的临时文件路径。

    支持 fixed（固定裁切，快速）与 dynamic（动态人脸跟踪）两种模式；
    横屏/方形素材不做处理，直接返回原路径。
    """
    if vert2horiz_crop is None:
        raise RuntimeError(
            "竖屏转横屏已开启，但未安装 OpenCV（vert2horiz_crop 依赖）。"
            "请安装 opencv-python-headless 后重试。"
        )
    src_w, src_h, fps, _total = vert2horiz_crop.get_video_info(source)
    # 仅竖屏素材需要转换（高 > 宽）
    if src_h <= src_w:
        print(f"素材为横屏/方形（{src_w}x{src_h}），跳过竖屏转横屏预处理", file=sys.stderr)
        return source

    mode = (cfg.get("mode") or "fixed").lower()
    if mode not in ("fixed", "dynamic"):
        mode = "fixed"
    ratio = float(cfg.get("ratio") or (9 / 16))
    output_size = cfg.get("output_size") or "1280x720"
    detect_interval = int(cfg.get("detect_interval") or 2)
    smooth_window = int(cfg.get("smooth_window") or 15)
    # 最小移动阈值（源画面像素）：越大越平稳、越小越跟手；默认取引擎侧默认值
    min_step = int(cfg.get("min_step") or vert2horiz_crop.MIN_STEP_DEFAULT)
    # 人脸舒适区边距（占人脸高度的比例）：人脸头像大部分仍在画面内时保持窗口不动，
    # 抑制频繁移动造成的抖动；默认取引擎侧默认值
    face_margin = float(cfg.get("face_margin") or vert2horiz_crop.FACE_MARGIN_DEFAULT)

    # 输出路径加进程唯一后缀：同一任务可能被多个 Worker 并发认领执行（长任务
    # 超过 Redis 认领超时后被重新认领），若多个引擎进程写同一固定路径会互相
    # 覆盖导致文件损坏（moov atom missing）。各进程写各自文件，互不干扰。
    out_path = f"{source}.vert2horiz-{os.getpid()}.mp4"
    print(f"检测到竖屏素材（{src_w}x{src_h}），执行竖屏转横屏预处理（mode={mode}）…", file=sys.stderr)
    # output_size 即本函数上面按 cfg 算出的目标尺寸（形参是 cfg，不是调用方的 vert2horiz_cfg）
    _stage(f"竖转横预处理中（{src_w}x{src_h} → {output_size}）")

    # 人脸检测器在 vert2horiz_crop 内部创建（动态/固定共用）
    detector = vert2horiz_crop.FaceDetector()

    if mode == "dynamic":
        faces, _positions = vert2horiz_crop.analyze_faces(
            source,
            detect_interval=detect_interval,
            smooth_window=smooth_window,
            detector=detector,
        )
        crop_params = vert2horiz_crop.generate_dynamic_crop_params(
            faces, src_w, src_h, ratio, min_step=min_step, face_margin=face_margin
        )
        vert2horiz_crop.apply_dynamic_crop(
            source, out_path, crop_params, fps, output_size, min_step=min_step
        )
    else:
        crop_params = vert2horiz_crop.generate_fixed_crop_params(
            detector, source, src_w, src_h, ratio
        )
        vert2horiz_crop.apply_fixed_crop(source, out_path, crop_params, output_size)

    print(f"竖屏转横屏预处理完成: {out_path}（{output_size}）", file=sys.stderr)
    return out_path


if __name__ == "__main__":
    main()
