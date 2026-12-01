#!/usr/bin/env python3
"""
vert2horiz_crop.py — 竖屏转横屏 + 人脸跟踪裁切

功能：
  将竖屏视频（9:16）转为横屏（16:9），支持两种裁切模式：
  - 固定裁切：取画面固定区域（适合人物居中场景，速度快）
  - 动态跟踪：逐帧检测人脸，动态调整裁切窗口（适合人物走动场景）

原理：
  1. 固定模式：先抽样检测视频中人脸的平均位置，以人脸为锚点定位裁切窗口
     （保证面部完整），检测不到人脸时回退到顶部保护更好的默认位置。
  2. 动态模式：逐帧检测人脸 → 以「人脸顶部 + 头顶预留 margin」为锚生成裁切
     窗口（确保额头/头发完整入镜）→ 平滑处理 → 输出。
  3. 最终用 ffmpeg 执行裁切 + 缩放。

  人脸检测器优先使用 YuNet（cv2.FaceDetectorYN，OpenCV≥4.5.1，检测稳定、
  支持多脸），OpenCV 5.0 已移除 Haar cascade，故 Haar 仅作降级 fallback。

用法：
  # 固定裁切（默认，快速）
  python vert2horiz_crop.py input.mp4 output.mp4

  # 动态跟踪（慢但准）
  python vert2horiz_crop.py input.mp4 output.mp4 --mode dynamic

  # 指定裁切高度比例（0.0-1.0，默认 0.5625 = 9/16）
  python vert2horiz_crop.py input.mp4 output.mp4 --ratio 0.6

  # 指定输出分辨率（默认 1280x720）
  python vert2horiz_crop.py input.mp4 output.mp4 --output-size 1280x720

  # 动态模式加大人脸舒适区边距（人脸大部分在画面内时更不移动，更稳）
  python vert2horiz_crop.py input.mp4 output.mp4 --mode dynamic --face-margin 0.35

依赖：
  - OpenCV: pip install opencv-python (≥4.5.1 推荐)
  - FFmpeg: 系统安装

作者: Ben + AI协作
日期: 2026-08-06 (2026-08-11 修复面部完整性)
"""

import cv2
import json
import subprocess
import numpy as np
from pathlib import Path
import argparse
import sys
import tempfile
import time
import os

# 人脸框顶部上方需额外预留的头部空间（头发/前额），占人脸框高度的比例。
# 人脸检测框通常刚好框住面部，头顶的头发/发际线上方需要额外 margin，
# 否则直接把窗口顶部对齐人脸框会把额头/头发裁掉。
HEAD_MARGIN_RATIO = 0.35
# 固定裁切在检测不到人脸时采用的顶部保护偏移（画面高度的比例）。
# 竖屏人物素材中头部通常位于画面上部 1/3 以内，窗口顶部需尽量靠上以保住头顶。
FIXED_FALLBACK_TOP_RATIO = 0.12
# 抽样检测帧数上限（固定模式用于定位人脸平均位置）。
FIXED_SAMPLE_MAX = 24
# 动态模式抗抖：crop_y 最小移动阈值（像素，源画面坐标）。
# 裁切窗口内 1px 放大到输出后约为 `out_w/src_w` 倍，检测噪声（±2~3px）
# 在放大后尤为明显。默认 5px 可显著抑制逐帧微平移，同时保留人物整体运动；
# 可通过 --min-step / vert2horiz_min_step 配置（值越大越稳、越小越跟手）。
MIN_STEP_DEFAULT = 5
# 动态模式抗抖：crop_y Savitzky-Golay 平滑窗口（帧，须为奇数）。
# 越大越平滑（更稳），但会引入滞后（更不跟手）。默认 15（30fps 约 0.5s）。
SAVGOL_WINDOW_DEFAULT = 15
# 动态模式「人脸舒适区」边距（占人脸高度的比例）。
# 当人脸中心仍处于当前裁切窗口内、且距窗口上/下边缘的余量均不小于该边距时，
# 认为「人脸头像大部分都出现在画面中」，此时保持裁切窗口不动——即使人脸发生了
# 不超过安全范围的微位移也不跟随。这是对纯像素 min_step 去抖的补充：min_step 只
# 抑制「位移像素数」小于阈值的抖动，而舒适区规则是从「人脸是否仍在画面内」的
# 角度出发，把人脸仍在窗口内的整段移动都吞掉，从根本上避免频繁移动带来的抖动。
# 值越大越稳（但跟手性变差），越小越跟手。可通过 --face-margin / vert2horiz_face_margin 配置。
FACE_MARGIN_DEFAULT = 0.30
# 动态模式缓动：裁切窗重定位时每帧最多移动的像素数（源画面坐标）。
# apply_dynamic_crop 用 ffmpeg sendcmd 让 crop_y 跳变，若目标一次移动几十~上百
# 像素会整帧“瞬移”，观感即画面跳动（2026-09-03 40 生产 9月1日.mp4 反馈）。本常量把
# 每次重定位限速为每帧最多移动该像素数，让裁切窗平滑平移（约 5px/帧@30fps≈150px/s）。
# 可经 apply_dynamic_crop 的 ease_px_per_frame 参数覆盖；越小越平滑、跟随越滞后。
DYNAMIC_EASE_PX_PER_FRAME = 5

# ---------------------------------------------------------------------------
# worker 心跳（长阶段必须发，否则任务会被看门狗误杀）
#
# slice-worker 靠引擎 stdout 判断任务还活不活着，只认三种前缀行
# （slice-worker/task_executor.go parseEngineLine）：
#     PROGRESS:<百分比>   → 覆盖数字进度
#     STAGE:<阶段文案>    → 只更新阶段文案，数字进度保持原值
#     OUTPUT:<文件>:<时长> → 登记成品
# 其它行（包括本模块原来的裸文本「分析进度: N/M」）直接丢弃，不会走到
# worker.go 的 emitProgress → RunningTask.LastProgress 不刷新 →
# stuckTaskLoop 按 worker.json 的 stuck_task_minutes（现网 30 分钟）判定卡死，
# 强杀重投；max_retries=2 耗尽后任务判 failed。
# ⇒ 竖转横的两个整片级长阶段（逐帧人脸分析 ≈ 源时长/20、ffmpeg 重编码）
#   只要单段超过 30 分钟就会被误杀，必须发前缀心跳。2026-11-30 实测：
#   21 分钟竖屏源分析段 31 分钟无心跳 → 两次被 kill 重投。
#
# 心跳只用 STAGE，不用 PROGRESS：数字进度归 slice.py 的切片主循环
# （按已完成分片数计算）所有，预处理阶段报百分比会让进度条来回跳。
# ---------------------------------------------------------------------------
HB_MIN_INTERVAL_S = 15.0   # 心跳最小间隔（秒），避免长视频刷屏
HB_MAX_RATIO = 0.99        # 心跳里最多报到 99%，100% 留给真完成


def emit_heartbeat(text):
    """发一条 worker 认得的阶段心跳行。"""
    print(f"STAGE:{text}", flush=True)


class Heartbeat:
    """节流心跳发报器。

    刻意不做「定时无条件发」：那样 ffmpeg 或解码真卡死时心跳照发，
    stuckTaskLoop 的防挂起保护就形同废掉。调用方只在观察到推进
    （帧号前进 / ffmpeg out_time 前进）时 beat。
    """

    def __init__(self, label):
        self.label = label
        self.started = time.time()
        self._last = 0.0

    def beat(self, ratio=None, force=False):
        """ratio: 0.0-1.0 的阶段完成比（None 则只报已耗时）。"""
        now = time.time()
        if not force and now - self._last < HB_MIN_INTERVAL_S:
            return False
        self._last = now
        elapsed = int(now - self.started)
        el = f"{elapsed // 60}分{elapsed % 60:02d}秒"
        if ratio is None:
            emit_heartbeat(f"{self.label}（已 {el}）")
        else:
            pct = max(0, min(int(HB_MAX_RATIO * 100), int(ratio * 100)))
            emit_heartbeat(f"{self.label} {pct}%（已 {el}）")
        return True


def duration_seconds(video_path):
    """源视频总时长（秒）；拿不到返回 0.0，心跳退化为只报耗时。"""
    try:
        _w, _h, fps, total = get_video_info(video_path)
    except Exception:
        return 0.0
    if not fps or fps <= 0 or total <= 0:
        return 0.0
    return total / float(fps)


def run_ffmpeg_with_heartbeat(cmd, label):
    """跑 ffmpeg，把它自己的进度换算成 worker 心跳。

    原来的 `subprocess.run(cmd, check=True)` 在整段重编码期间不往 stdout 写
    任何东西，长素材必然超过 stuck_task_minutes 被误杀。这里插入
    `-progress pipe:1`，读 ffmpeg 吐的 key=value 块，仅在 out_time 真的前进时
    按 HB_MIN_INTERVAL_S 节流发 STAGE 心跳；out_time 不前进（真卡死）就不发，
    保留看门狗该杀的能力。stderr 维持原样继承，报错照旧可见。
    """
    if cmd[:1] != ["ffmpeg"]:
        cmd = ["ffmpeg"] + list(cmd)
    # 全局选项紧跟程序名，避免落到输出文件之后被当成输出选项。
    # 2026-12-01 F171 配套（引擎侧自保，不依赖 worker 版本）：
    #   -nostats     关掉 ffmpeg 用 \r 刷新的进度行。worker 侧旧版按 \n 分行读
    #                stderr，攒够 64KB 就抛 ErrTooLong 停止排空 → 管道写满把
    #                ffmpeg 憋停（编码开始约 4~5 分钟），心跳断供后被看门狗误杀。
    #                进度已由 -progress pipe:1 提供，stats 纯属噪音与风险源。
    #   -hide_banner 省掉每次调用 ~1.5KB 的版本横幅。
    #   -nostdin     明确不读 stdin，避免继承的终端/管道把子进程挂住。
    # 实测（ffmpeg 6.1 / 9.0 一致）：加这三个全局参数后 -progress 仍正常吐
    # out_time_us，stderr 只剩少量日志，长编码不再填满管道。
    full = [cmd[0], "-nostdin", "-hide_banner", "-nostats", "-progress", "pipe:1"] + cmd[1:]

    total = duration_seconds(cmd[cmd.index("-i") + 1]) if "-i" in cmd else 0.0
    hb = Heartbeat(label)
    pos_us = 0

    proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=None,
                            text=True, bufsize=1)
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            # out_time_ms 历史上是微秒（与 out_time_us 同值），两个键都按微秒处理
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    val = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                if val > pos_us:
                    pos_us = val
                    ratio = min(HB_MAX_RATIO, (pos_us / 1e6) / total) if total > 0 else None
                    hb.beat(ratio)
            elif line.startswith("progress=end"):
                hb.beat(HB_MAX_RATIO, force=True)
    finally:
        proc.stdout.close()

    rc = proc.wait()
    if rc != 0:
        raise subprocess.CalledProcessError(rc, full)
    return rc


def get_video_info(path):
    """获取视频宽高和帧率"""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise ValueError(f"无法打开视频: {path}")

    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()

    return w, h, fps, total


class FaceDetector:
    """人脸检测器封装：优先 YuNet（OpenCV 4.5.1+），Haar 作为降级备选。

    detect(frame) -> list[(x, y, w, h, confidence)]，坐标为画面像素。
    返回空列表表示本帧未检测到人脸。
    """

    def __init__(self):
        self._yunet = None
        self._haar = None
        self._width = None
        self._height = None

    def _ensure_yunet(self, w, h):
        if self._yunet is None:
            try:
                model = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "yunet.onnx"
                )
                if not os.path.exists(model):
                    model = cv2.samples.findFile("yunet.onnx")
                self._yunet = cv2.FaceDetectorYN_create(model, "", (w, h))
            except Exception:
                self._yunet = False
        if self._yunet and (self._width != w or self._height != h):
            self._yunet.setInputSize((w, h))
            self._width, self._height = w, h
        return self._yunet

    def _ensure_haar(self):
        if self._haar is None:
            try:
                self._haar = cv2.CascadeClassifier(
                    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
                )
            except Exception:
                self._haar = False
        return self._haar

    def detect(self, frame):
        h, w = frame.shape[:2]
        yunet = self._ensure_yunet(w, h)
        if yunet:
            try:
                _, faces = yunet.detect(frame)
                if faces is not None and len(faces):
                    out = []
                    for f in faces:
                        x, y, fw, fh = f[:4]
                        # YuNet 前 14 列为 bbox + 关键点，最后一列为置信度
                        score = float(f[-1]) if len(f) >= 15 else 1.0
                        if fw > 0 and fh > 0:
                            out.append((int(x), int(y), int(fw), int(fh), score))
                    if out:
                        return out
            except Exception:
                pass  # 降级到 Haar

        haar = self._ensure_haar()
        if haar:
            try:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                rects = haar.detectMultiScale(
                    gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60)
                )
                return [(int(x), int(y), int(w2), int(h2), 1.0)
                        for (x, y, w2, h2) in rects]
            except Exception:
                pass
        return []


def sample_avg_face(detector, video_path, src_w, src_h, max_frames=FIXED_SAMPLE_MAX):
    """抽样若干帧，返回主体人脸框的中位数，用于固定裁切定位。

    使用中位数而非均值，避免个别帧被背景路人/误检拉偏主体位置。
    返回 (avg_fx, avg_fy, avg_fw, avg_fh) 或 None（始终未检测到人脸）。
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None

    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    total = max(total, 1)
    # 均匀采样，最多 max_frames 帧
    step = max(1, total // max_frames)
    bboxes = []
    idx = 0
    # 顺序解码整片只为抽 max_frames 帧：20 分钟源实测 5-15 分钟全程无输出，
    # 同样会撞上 worker 的 30 分钟看门狗（F171 同类隐患）。逐帧读成功算一次
    # 推进，由 Heartbeat 按 HB_MIN_INTERVAL_S 节流发 STAGE。
    hb = Heartbeat("固定裁切人脸抽样")
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        hb.beat(min(HB_MAX_RATIO, idx / total))
        if idx % step == 0:
            faces = detector.detect(frame)
            main = pick_main_face(faces)
            if main:
                bboxes.append(main[:4])
        idx += 1
        if len(bboxes) >= max_frames:
            break
    cap.release()

    if not bboxes:
        return None
    arr = np.array(bboxes, dtype=np.float64)
    avg = np.median(arr, axis=0)
    return (int(avg[0]), int(avg[1]), int(avg[2]), int(avg[3]))


def pick_main_face(faces):
    """从多个检测到的人脸中选择主体人脸。

    评分 = 面积 x 置信度 x 位置偏好。
    - 面积最大通常代表离镜头最近、最清晰的主角；
    - 位置偏好：竖屏人物素材中主体/讲述者通常位于画面上部，
      对同样大小的多个人脸，优先选择更靠上（y 更小）的那个，
      避免被画面下方/边角的背景路人抢占主体。
    返回单个人脸 (x, y, w, h, confidence)，无可用人脸返回 None。
    """
    if not faces:
        return None

    def score(f):
        x, y, w, h, conf = f
        area = w * h
        # 位置权重：y 越小（越靠上）权重越大。归一化到 0.5~1.0。
        pos = max(0.5, 1.0 - y / 2000.0)
        return area * max(conf, 0.0) * pos

    best = max(faces, key=score)
    return best


def compute_crop_y_keep_face(face_box, src_h, crop_h):
    """根据人脸框计算能保证「面部完整 + 头顶 margin」的裁切窗口顶部 y。

    face_box: (fx, fy, fw, fh)
    约束：
      - 窗口顶部尽量在人脸顶部上方留 HEAD_MARGIN_RATIO*fh 的头部空间
      - 人脸底部必须在窗口内（fy+fh <= crop_y+crop_h）
      - crop_y ∈ [0, src_h-crop_h]
    """
    fx, fy, fw, fh = face_box
    top_margin = int(fh * HEAD_MARGIN_RATIO)

    # 期望窗口顶部 = 人脸顶部上方留 margin
    crop_y = fy - top_margin
    # 但不能为了留 margin 而把人脸底部挤出窗口
    min_y_for_face = fy + fh - crop_h  # 满足人脸底部在窗口内的最小 crop_y
    crop_y = max(crop_y, min_y_for_face)
    # 边界约束
    crop_y = max(0, min(src_h - crop_h, crop_y))
    return int(crop_y)


def generate_fixed_crop_params(detector, video_path, src_w, src_h, crop_ratio=9 / 16):
    """
    生成固定裁切参数（智能定位人脸，保证面部完整）。

    Args:
        detector: FaceDetector 实例
        video_path: 源视频路径
        src_w: 源视频宽度
        src_h: 源视频高度
        crop_ratio: 裁切高度比例（默认 9/16 = 0.5625）

    Returns:
        dict: {crop_w, crop_h, crop_x, crop_y}
    """
    crop_w = src_w
    crop_h = int(src_w * crop_ratio)

    # 若裁切高度大于源高度，反过来
    if crop_h > src_h:
        crop_h = src_h
        crop_w = int(src_h / crop_ratio)

    # 智能定位：抽样检测主体人脸，以其为锚保证面部完整
    avg_face = sample_avg_face(detector, video_path, src_w, src_h)
    if avg_face is not None:
        crop_y = compute_crop_y_keep_face(avg_face, src_h, crop_h)
    else:
        # 未检测到人脸：回退到顶部保护更好的默认位置（上移，保住头顶）
        crop_y = int(src_h * FIXED_FALLBACK_TOP_RATIO)

    crop_y = max(0, min(src_h - crop_h, crop_y))
    crop_x = (src_w - crop_w) // 2

    return {
        "crop_w": crop_w,
        "crop_h": crop_h,
        "crop_x": crop_x,
        "crop_y": crop_y,
    }


def analyze_faces(video_path, detect_interval=2, smooth_window=15, detector=None):
    """
    逐帧分析人脸位置（动态模式用）。

    Args:
        video_path: 视频路径
        detect_interval: 每隔 N 帧检测一次（减少计算量）
        smooth_window: 平滑窗口大小
        detector: 可选 FaceDetector 实例

    Returns:
        faces: [主体人脸 bbox (x,y,w,h) 或 None] 每帧一个
        positions: [主体人脸中心 (cx, cy)] 每帧一个（兼容旧接口）
    """
    print("开始人脸分析...")
    hb = Heartbeat("竖转横人脸分析中")
    emit_heartbeat("竖转横人脸分析开始")

    if detector is None:
        detector = FaceDetector()

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError(f"无法打开视频: {video_path}")

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    total_frames = max(total_frames, 1)
    faces = []
    positions = []
    frame_idx = 0
    last_face = None  # (x,y,w,h) 上一帧主体人脸，用于未检测到时保持

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        # 每隔 N 帧检测一次
        if frame_idx % detect_interval == 0:
            detected = detector.detect(frame)
            main = pick_main_face(detected)
            if main is not None:
                last_face = main[:4]
            face = last_face
        else:
            face = last_face

        if face is not None:
            x, y, w, h = face
            faces.append((x, y, w, h))
            positions.append((x + w // 2, y + h // 2))
        else:
            # 未检测到人脸：回退到画面中心
            fw, fh = frame.shape[1], frame.shape[0]
            faces.append(None)
            positions.append((fw // 2, fh // 2))

        frame_idx += 1

        # 进度显示
        # 裸文本 print 不进 worker 的心跳通道（只认 STAGE:/PROGRESS:/OUTPUT:），
        # 21 分钟级源这一段 30+ 分钟无心跳会被 stuckTaskLoop 误杀重投，
        # 所以每 100 帧同时发一条 STAGE 心跳（Heartbeat 内部按 15s 节流）。
        if frame_idx % 100 == 0:
            progress = frame_idx / total_frames * 100
            print(f"  分析进度: {frame_idx}/{total_frames} ({progress:.1f}%)")
            hb.beat(progress / 100.0)

    cap.release()
    print(f"  分析完成: {len(positions)} 帧")

    # 平滑处理
    print("平滑处理中...")
    emit_heartbeat("竖转横人脸分析完成，轨迹平滑中")
    faces = smooth_face_boxes(faces, window=smooth_window)

    return faces, positions


def smooth_face_boxes(faces, window=15):
    """对人脸框做滑动窗口平均，避免裁切窗口抖动。

    faces: [(x,y,w,h) 或 None]
    """
    smoothed = []
    n = len(faces)
    for i in range(n):
        start = max(0, i - window // 2)
        end = min(n, i + window // 2 + 1)
        valid = [f for f in faces[start:end] if f is not None]
        if not valid:
            smoothed.append(faces[i])
            continue
        arr = np.array(valid, dtype=np.float64).mean(axis=0)
        smoothed.append((int(arr[0]), int(arr[1]), int(arr[2]), int(arr[3])))
    return smoothed


def savgol_smooth(values, window=11, polyorder=2):
    """对一维序列做 Savitzky-Golay 平滑（低通滤波，抑制高频抖动）。

    比简单滑动均值保形更好（能保留人物的低频运动趋势，同时滤掉
    检测噪声导致的帧间高频抖动）。窗口须为奇数且 >= polyorder+1。
    边界用最近有效窗口做局部拟合，保证输出长度与输入一致。
    """
    vals = np.asarray(values, dtype=np.float64)
    n = len(vals)
    if n == 0:
        return vals.copy()
    if n < 3:
        return vals.copy()
    window = int(window)
    if window < 3 or window % 2 == 0:
        window = 11
    window = min(window, n if n % 2 == 1 else n - 1)
    if window < 3:
        return vals.copy()
    polyorder = int(min(polyorder, window - 1))
    polyorder = max(1, polyorder)

    half = window // 2
    out = np.empty_like(vals)
    # 逐点局部最小二乘拟合（scipy 不可用时也能工作，纯 numpy 实现）
    for i in range(n):
        s = max(0, i - half)
        e = min(n, i + half + 1)
        idx = np.arange(s, e, dtype=np.float64)
        if e - s < polyorder + 1:
            out[i] = vals[i]
            continue
        # 局部多项式拟合（零阶即窗口均值）
        A = np.vander(idx - i, polyorder + 1, increasing=True)
        coef, *_ = np.linalg.lstsq(A, vals[s:e], rcond=None)
        out[i] = coef[0]
    return out


def debounce_crop_y(crop_ys, min_step=5):
    """对 crop_y 序列做最小移动死区去抖（纯阈值）：变化小于 min_step 时保持不动。

    这是消除画面抖动最直接的一环——即便做了平滑，只要相邻帧 crop_y
    差 1~2 像素就会让整个裁切窗口逐帧平移，人眼看就是画面「呼吸式」抖动。
    施加阈值后，微小波动被吞掉，只有位置真正移动超过 min_step 才更新，
    画面在人物静止时完全稳定；人物移动时以 min_step 为步长平滑跟随（配合
    前置 savgol 低通平滑，跟随轨迹连续无卡顿）。

    crop_ys: 逐帧 crop_y 列表
    min_step: 最小移动像素阈值（像素），越大越稳、越小越跟手
    """
    if not len(crop_ys):
        return list(crop_ys)
    out = []
    last = crop_ys[0]
    for v in crop_ys:
        if abs(v - last) >= min_step:
            last = v
        out.append(int(round(last)))
    return out


def keep_window_when_face_in_frame(crop_ys, faces, src_h, crop_h, face_margin=FACE_MARGIN_DEFAULT):
    """在已平滑/去抖的 crop_y 序列上再施加「人脸在画面内则不移动」的舒适区死区。

    这是针对「还是会抖」的最关键一层：即便 crop_y 的像素变化已经超过 min_step
    （因此 debounce 不会拦下它），只要人脸头像大部分仍处于当前裁切窗口内，就
    保持窗口不动。只有当人脸逼近窗口上/下边缘（即将出画或被裁到面部）时才跟随
    移动。

    判定依据（纯竖向，因裁切窗口宽度=源宽、只沿 y 移动）：
      - 人脸中心距窗口顶部、底部的余量均 >= face_margin * 人脸高度
        → 人脸在竖向足够居中，视为「大部分出现在画面中」，保持不动；
      - 同时要求人脸框未被裁得太多（人脸顶部不低于窗口顶太多、底部不超出
        窗口底太多），保证面部完整。

    该规则在 savgol 平滑 + min_step 去抖之后施加，直接以「上一帧实际输出位置」
    为基准，形成窗口位置的保持惯性，可最大程度减少频繁移动带来的画面抖动。

    crop_ys: 逐帧 crop_y（已平滑+去抖）
    faces: 逐帧主体人脸 bbox (x,y,w,h) 或 None
    face_margin: 舒适区边距（占人脸高度的比例），越大越稳、越小越跟手
    """
    if not len(crop_ys):
        return list(crop_ys)
    out = []
    cur_y = crop_ys[0]
    for i, crop_y in enumerate(crop_ys):
        face = faces[i] if i < len(faces) else None
        if face is not None:
            fx, fy, fw, fh = face
            face_cy = fy + fh / 2.0
            win_top = cur_y
            win_bottom = cur_y + crop_h
            margin = fh * face_margin
            # 人脸大部分在窗内：中心距上下边缘余量都够，且面部未被明显裁切
            in_vertical = (face_cy - win_top) >= margin and (win_bottom - face_cy) >= margin
            not_cut = fy >= win_top - fh * 0.5 and (fy + fh) <= win_bottom + fh * 0.5
            if in_vertical and not_cut:
                # 人脸仍在舒适区内：保持窗口不动（不跟随目标 crop_y）
                out.append(int(round(cur_y)))
                continue
        # 人脸逼近边界/未检测到：跟随平滑后的目标位置
        cur_y = crop_y
        out.append(int(round(crop_y)))
    return out


def generate_dynamic_crop_params(faces, src_w, src_h, crop_ratio=9 / 16, min_step=MIN_STEP_DEFAULT, face_margin=FACE_MARGIN_DEFAULT):
    """
    生成动态裁切参数（以人脸为锚，保证面部完整，并做抗抖动处理）。

    Args:
        faces: 每帧主体人脸 bbox (x,y,w,h) 或 None
        src_w: 源视频宽度
        src_h: 源视频高度
        crop_ratio: 裁切高度比例
        min_step: 最小移动阈值（像素）。值越大画面越平稳（人物静止时不抖），
                  越小越跟手（人物移动时响应更快）。为「稳/跟手」的调节旋钮。
        face_margin: 人脸舒适区边距（占人脸高度的比例）。当人脸大部分仍在当前
                  裁切窗口内（中心距上下边缘余量均 >= face_margin*人脸高度）时不
                  移动窗口，只有逼近窗口边界才跟随，进一步抑制频繁移动造成的抖动。

    Returns:
        list: [{frame, crop_w, crop_h, crop_x, crop_y}, ...]
    """
    crop_w = src_w
    crop_h = int(src_w * crop_ratio)

    if crop_h > src_h:
        crop_h = src_h
        crop_w = int(src_h / crop_ratio)

    raw_crop_ys = []
    for face in faces:
        if face is not None:
            crop_y = compute_crop_y_keep_face(face, src_h, crop_h)
        else:
            crop_y = int(src_h * FIXED_FALLBACK_TOP_RATIO)
        crop_y = max(0, min(src_h - crop_h, crop_y))
        raw_crop_ys.append(int(crop_y))

    # 抗抖动三级处理：
    # 1) Savitzky-Golay 低通平滑（滤掉高频检测噪声，保留低频运动趋势）
    # 2) 最小移动死区去抖（微小位置变化直接吞掉，杜绝逐帧微平移）
    # 3) 人脸舒适区死区（人脸头像大部分仍在画面内则保持窗口不动，
    #    从「人脸是否还在画面内」的角度避免频繁移动，抑制剩余抖动）
    crop_ys = savgol_smooth(raw_crop_ys, window=SAVGOL_WINDOW_DEFAULT, polyorder=2)
    crop_ys = debounce_crop_y(crop_ys, min_step=min_step)
    crop_ys = keep_window_when_face_in_frame(
        crop_ys, faces, src_h, crop_h, face_margin=face_margin
    )

    params = []
    for i, crop_y in enumerate(crop_ys):
        crop_y = max(0, min(src_h - crop_h, int(round(crop_y))))
        params.append({
            "frame": i,
            "crop_w": crop_w,
            "crop_h": crop_h,
            "crop_x": 0,
            "crop_y": crop_y,
        })

    return params


def apply_fixed_crop(video_path, output_path, crop_params, output_size="1280x720"):
    """
    用 ffmpeg 应用固定裁切
    """
    crop_w = crop_params["crop_w"]
    crop_h = crop_params["crop_h"]
    crop_x = crop_params["crop_x"]
    crop_y = crop_params["crop_y"]

    out_w, out_h = output_size.split("x")

    print(f"固定裁切: crop={crop_w}:{crop_h}:{crop_x}:{crop_y}, scale={out_w}x{out_h}")

    cmd = [
        "ffmpeg", "-i", video_path,
        "-vf", f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y},scale={out_w}:{out_h},setsar=1",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-y",
        output_path
    ]

    print(f"执行 FFmpeg...")
    # 整片重编码同样是长阶段，走带心跳的 runner（原 subprocess.run 静默 >30 分钟即被误杀）
    run_ffmpeg_with_heartbeat(cmd, "竖转横固定裁切编码中")
    print(f"输出: {output_path}")


def apply_dynamic_crop(video_path, output_path, crop_params, fps, output_size="1280x720",
                       min_step=MIN_STEP_DEFAULT, ease_px_per_frame=DYNAMIC_EASE_PX_PER_FRAME):
    """
    用 ffmpeg sendcmd 应用动态裁切

    Args:
        min_step: 最小移动阈值（像素，源画面坐标），保留用于兼容；
                  目标位置序列已在 generate_dynamic_crop_params 阶段做过
                  平滑/死区/舒适区处理，此处主要依赖缓动保证平滑。
        ease_px_per_frame: 每帧最多移动像素数（缓动限速）。若目标 crop_y
                  一次移动较大，会分成多帧逐步逼近，把“瞬移”变成平滑平移，
                  消除画面跳动；越小越平滑但跟随滞后越大。
    """
    if not crop_params:
        raise ValueError("裁切参数为空")

    crop_w = crop_params[0]["crop_w"]
    crop_h = crop_params[0]["crop_h"]

    out_w, out_h = output_size.split("x")

    # 目标 crop_y 序列（generate 阶段已做 Savitzky-Golay 平滑 + 死区 + 舒适区）
    ys = [p["crop_y"] for p in crop_params]
    # 逐帧限速缓动：把目标序列中的“大跳变”重定位转成平滑平移。
    # 目标每帧最多逼近 ease_px_per_frame px，避免 sendcmd 直接跳变造成的画面跳动。
    eased = []
    cur = float(ys[0])
    for y in ys:
        target = float(y)
        if abs(target - cur) > 0.5:
            d = target - cur
            if abs(d) <= ease_px_per_frame:
                cur = target
            else:
                cur += ease_px_per_frame if d > 0 else -ease_px_per_frame
        eased.append(int(round(cur)))

    # 稀疏化写入 sendcmd：缓动后相邻帧最多移动 ease_px_per_frame px，
    # 只在位置确实变化时写命令（平滑平移期间逐帧小步写入，静止帧自动保持）。
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        cmd_file = f.name
        last_y = None
        written = 0
        for p, y in zip(crop_params, eased):
            if last_y is None or y != last_y:
                timestamp = p["frame"] / fps
                # ffmpeg sendcmd 要求每条命令以分号结尾，否则解析报错
                # （“Missing terminator or extraneous data”），这里补上；
                # 首帧时间戳为 0，天然作为裁切窗口的初始位置
                f.write(f"{timestamp} crop y {y};\n")
                last_y = y
                written += 1

    try:
        print(f"动态裁切: {len(crop_params)} 帧, 写入 {written} 条 sendcmd, scale={out_w}x{out_h}")

        cmd = [
            "ffmpeg", "-i", video_path,
            "-filter_complex",
            f"[0:v]sendcmd=f={cmd_file},crop={crop_w}:{crop_h}:0:0,scale={out_w}:{out_h},setsar=1[v]",
            "-map", "[v]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            "-y",
            output_path
        ]

        print(f"执行 FFmpeg（动态裁切）...")
        # 整片重编码（preset medium + libx264）在 20 分钟级源上单段就能超过
        # stuck_task_minutes，必须用带心跳的 runner；sendcmd 时间轴以 fps 换算，
        # 这里让 runner 自己按源时长算比例。
        run_ffmpeg_with_heartbeat(cmd, "竖转横动态裁切编码中")
        print(f"输出: {output_path}")

    finally:
        # 清理临时文件
        if os.path.exists(cmd_file):
            os.remove(cmd_file)


def main():
    parser = argparse.ArgumentParser(
        description="竖屏转横屏 + 人脸跟踪裁切",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 固定裁切（默认，快速）
  python vert2horiz_crop.py input.mp4 output.mp4

  # 动态跟踪（慢但准）
  python vert2horiz_crop.py input.mp4 output.mp4 --mode dynamic

  # 指定裁切比例和输出分辨率
  python vert2horiz_crop.py input.mp4 output.mp4 --ratio 0.6 --output-size 1280x720
        """
    )

    parser.add_argument("input", help="输入视频路径")
    parser.add_argument("output", help="输出视频路径")
    parser.add_argument("--mode", choices=["fixed", "dynamic"], default="fixed",
                        help="裁切模式: fixed=固定裁切（默认）, dynamic=动态跟踪")
    parser.add_argument("--ratio", type=float, default=9 / 16,
                        help="裁切高度比例（默认 0.5625 = 9/16）")
    parser.add_argument("--output-size", default="1280x720",
                        help="输出分辨率（默认 1280x720）")
    parser.add_argument("--detect-interval", type=int, default=2,
                        help="人脸检测间隔帧数（默认 2，减少计算量）")
    parser.add_argument("--smooth-window", type=int, default=15,
                        help="平滑窗口大小（默认 15）")
    parser.add_argument("--min-step", type=int, default=MIN_STEP_DEFAULT,
                        help=f"最小移动阈值 px（默认 {MIN_STEP_DEFAULT}）：越大越平稳、越小越跟手")
    parser.add_argument("--face-margin", type=float, default=FACE_MARGIN_DEFAULT,
                        help=f"人脸舒适区边距比例（默认 {FACE_MARGIN_DEFAULT}）：人脸头像大部分仍在画面内时保持窗口不动，抑制频繁移动抖动；越大越稳、越小越跟手")
    parser.add_argument("--save-params", action="store_true",
                        help="保存裁切参数到 JSON 文件")

    args = parser.parse_args()

    # 检查输入文件
    if not os.path.exists(args.input):
        print(f"错误: 输入文件不存在: {args.input}", file=sys.stderr)
        sys.exit(1)

    # 获取视频信息
    print(f"分析视频: {args.input}")
    src_w, src_h, fps, total = get_video_info(args.input)
    print(f"  源视频: {src_w}x{src_h}, {fps:.2f}fps, {total} 帧")

    # 检查是否为竖屏
    if src_w >= src_h:
        print(f"警告: 源视频不是竖屏（{src_w}x{src_h}），继续处理...")

    detector = FaceDetector()

    if args.mode == "fixed":
        # 固定裁切（智能定位人脸）
        print("\n模式: 固定裁切")
        crop_params = generate_fixed_crop_params(
            detector, args.input, src_w, src_h, args.ratio
        )
        print(f"  裁切窗口: {crop_params['crop_w']}x{crop_params['crop_h']}")
        print(f"  裁切位置: x={crop_params['crop_x']}, y={crop_params['crop_y']}")

        apply_fixed_crop(args.input, args.output, crop_params, args.output_size)

        if args.save_params:
            params_file = args.output + ".crop_params.json"
            with open(params_file, "w") as f:
                json.dump([crop_params], f, indent=2)
            print(f"参数已保存: {params_file}")

    else:
        # 动态跟踪
        print("\n模式: 动态跟踪")
        faces, _positions = analyze_faces(
            args.input,
            detect_interval=args.detect_interval,
            smooth_window=args.smooth_window,
            detector=detector,
        )

        crop_params = generate_dynamic_crop_params(
            faces, src_w, src_h, args.ratio, min_step=args.min_step,
            face_margin=args.face_margin,
        )
        print(f"  生成 {len(crop_params)} 帧裁切参数")

        apply_dynamic_crop(
            args.input, args.output, crop_params, fps, args.output_size,
            min_step=args.min_step,
        )

        if args.save_params:
            params_file = args.output + ".crop_params.json"
            with open(params_file, "w") as f:
                json.dump(crop_params, f, indent=2)
            print(f"参数已保存: {params_file}")

    print("\n完成!")


if __name__ == "__main__":
    main()
