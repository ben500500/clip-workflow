"""
语音识别工具。

支持以下方式（通过 SpeechRecognitionConfig.method 或环境变量 AUTOCLIP_ASR_METHOD 选择）：
  - aliyun_speech: 阿里云百炼 DashScope qwen3-asr-flash（默认；只返回整段文本，时间轴靠分段+VAD）
  - qwen_platform_asr: 千问平台按量付费 qwen-audio-3.0-asr-flash（返回词级毫秒时间轴，按标点/停顿聚合成字幕）
  - whisper: 本地 faster-whisper（CPU 推理，无需 API Key，可离线）
  - funasr_local: 本地 FunASR（生产默认 Paraformer-Large）
  - mimo_asr: 小米 MiMo ASR
"""
import logging
import subprocess
import os
import re
import shutil
import tempfile
from typing import Optional, List, Dict, Any
from pathlib import Path
from enum import Enum
import requests
from dataclasses import dataclass
from .ffmpeg_utils import get_ffmpeg_path, get_ffprobe_path

logger = logging.getLogger(__name__)

# 阿里云百炼 qwen3-asr-flash 单次请求的限制：
#   - 时长上限约 300 秒；16kHz 单声道 16bit PCM 文件大小上限约 10MB。
# 16kHz 单声道 16bit PCM 每秒 32000 字节，270s → 8.64MB，安全且兼顾分段数量。
# 可通过环境变量 AUTOCLIP_ASR_SEGMENT_SECONDS 覆盖。
SEGMENT_SECONDS = int(os.getenv("AUTOCLIP_ASR_SEGMENT_SECONDS", "270"))

# 千问平台（按量付费）ASR 配置：
#   - ASR 原生端点必须打「地域域」cn-beijing.maas.qianwenaiapi.com（不是 token-plan 域）
#   - 单次请求硬上限 300 秒（实测 296s 通过、300.67s 400 空 body），分段取 270s 留余量
#   - 请求体必须是 input_audio{data:dataURI} + parameters{format,sample_rate} 形态
QWEN_PLATFORM_ASR_DEFAULT_ENDPOINT = (
    "https://cn-beijing.maas.qianwenaiapi.com"
    "/api/v1/services/aigc/multimodal-generation/generation"
)
QWEN_PLATFORM_ASR_DEFAULT_MODEL = "qwen-audio-3.0-asr-flash"
QWEN_PLATFORM_SEGMENT_SECONDS = int(os.getenv("AUTOCLIP_ASR_QWEN_SEGMENT_SECONDS", "270"))


class SpeechRecognitionMethod(str, Enum):
    """语音识别方法枚举"""
    ALIYUN_SPEECH = "aliyun_speech"
    WHISPER = "whisper"
    FUNASR_LOCAL = "funasr_local"
    MIMO_ASR = "mimo_asr"
    QWEN_PLATFORM_ASR = "qwen_platform_asr"


class LanguageCode(str, Enum):
    """支持的语言代码"""
    CHINESE_SIMPLIFIED = "zh"
    ENGLISH = "en"
    AUTO = "auto"


@dataclass
class SpeechRecognitionConfig:
    """语音识别配置"""
    method: SpeechRecognitionMethod = SpeechRecognitionMethod.ALIYUN_SPEECH
    language: LanguageCode = LanguageCode.AUTO
    model: str = "base"
    timeout: int = 0  # 超时时间（秒），0表示使用默认 300s
    output_format: str = "srt"
    enable_timestamps: bool = True
    enable_punctuation: bool = True
    enable_speaker_diarization: bool = False
    enable_fallback: bool = False
    fallback_method: SpeechRecognitionMethod = SpeechRecognitionMethod.ALIYUN_SPEECH

    # API配置
    openai_api_key: Optional[str] = None
    azure_speech_key: Optional[str] = None
    azure_speech_region: Optional[str] = None
    google_credentials_path: Optional[str] = None
    aliyun_access_key: Optional[str] = None
    aliyun_access_secret: Optional[str] = None
    custom_api_url: Optional[str] = None
    custom_api_key: Optional[str] = None

    # 本地 FunASR 模型标识（如 iic/SenseVoiceSmall），None 时走默认值/环境变量
    funasr_model: Optional[str] = None

    # MiMo ASR API Key
    mimo_api_key: Optional[str] = None

    # 千问平台（按量付费）ASR API Key；缺省回退环境变量 QWEN_ASR_API_KEY
    qwen_platform_api_key: Optional[str] = None


class SpeechRecognitionError(Exception):
    """语音识别错误"""
    pass


class SpeechRecognizer:
    """语音识别器（阿里云百炼 qwen3-asr-flash）"""

    def __init__(self, config: Optional[SpeechRecognitionConfig] = None):
        self.config = config or SpeechRecognitionConfig()
        self.available_methods = {
            SpeechRecognitionMethod.ALIYUN_SPEECH: self._check_aliyun_speech_availability(),
            SpeechRecognitionMethod.WHISPER: self._check_whisper_availability(),
            SpeechRecognitionMethod.FUNASR_LOCAL: self._check_funasr_availability(),
            SpeechRecognitionMethod.QWEN_PLATFORM_ASR: self._check_qwen_platform_availability(),
        }

    def _check_whisper_availability(self) -> bool:
        """检查本地 faster-whisper 是否可用（无需 API Key）。"""
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            logger.warning("faster-whisper 未安装，whisper 方式不可用")
            return False

    def _check_aliyun_speech_availability(self) -> bool:
        """检查阿里云语音识别是否可用"""
        try:
            access_key = (os.getenv("ALIYUN_API_KEY")
                          or os.getenv("DASHSCOPE_API_KEY")
                          or os.getenv("API_DASHSCOPE_API_KEY")
                          or (self.config.aliyun_access_key if hasattr(self, 'config') else None))
            return bool(access_key)
        except Exception:
            return False

    def _check_funasr_availability(self) -> bool:
        """检查本地 FunASR 运行时是否可用（无需 API Key）。"""
        try:
            import funasr  # noqa: F401
            return True
        except Exception:
            logger.debug("本地 FunASR 未安装（import funasr 失败）")
            return False

    def _qwen_platform_api_key(self) -> str:
        """解析千问平台（按量付费）ASR Key：config 显式传入优先，其次环境变量。"""
        return (getattr(self.config, "qwen_platform_api_key", None)
                or os.getenv("QWEN_ASR_API_KEY")
                or "").strip()

    def _check_qwen_platform_availability(self) -> bool:
        """检查千问平台（按量付费）ASR 是否可用（需要 QWEN_ASR_API_KEY）。"""
        return bool(self._qwen_platform_api_key())

    def _extract_audio_from_video(self, video_path: Path, output_dir: Path) -> Path:
        """从视频文件中提取 16kHz 单声道 PCM wav"""
        try:
            ffmpeg_bin = get_ffmpeg_path()
            result = subprocess.run([ffmpeg_bin, '-version'],
                                    capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                raise SpeechRecognitionError("ffmpeg不可用，请安装ffmpeg")

            audio_filename = f"{video_path.stem}_audio.wav"
            audio_path = output_dir / audio_filename

            if audio_path.exists():
                logger.info(f"音频文件已存在: {audio_path}")
                return audio_path

            logger.info(f"正在从视频提取音频: {video_path} -> {audio_path}")
            cmd = [
                ffmpeg_bin,
                '-i', str(video_path),
                '-vn',
                '-acodec', 'pcm_s16le',
                '-ar', '16000',
                '-ac', '1',
                '-y',
                str(audio_path)
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode != 0:
                raise SpeechRecognitionError(f"音频提取失败: {result.stderr}")
            if not audio_path.exists():
                raise SpeechRecognitionError("音频提取失败，输出文件不存在")

            logger.info(f"音频提取成功: {audio_path}")
            return audio_path

        except subprocess.TimeoutExpired:
            raise SpeechRecognitionError("音频提取超时")
        except Exception as e:
            raise SpeechRecognitionError(f"音频提取失败: {e}")

    def generate_subtitle(self, video_path: Path, output_path: Optional[Path] = None,
                          config: Optional[SpeechRecognitionConfig] = None) -> Path:
        """
        生成字幕文件（仅支持 aliyun_speech）

        Args:
            video_path: 视频文件路径
            output_path: 输出字幕文件路径
            config: 语音识别配置

        Returns:
            生成的字幕文件路径
        """
        if not video_path.exists():
            raise SpeechRecognitionError(f"视频文件不存在: {video_path}")

        config = config or self.config

        if output_path is None:
            output_path = video_path.parent / f"{video_path.stem}.{config.output_format}"

        if config.method == SpeechRecognitionMethod.ALIYUN_SPEECH:
            return self._generate_subtitle_aliyun_speech(video_path, output_path, config)
        if config.method == SpeechRecognitionMethod.WHISPER:
            return self._generate_subtitle_whisper(video_path, output_path, config)
        if config.method == SpeechRecognitionMethod.FUNASR_LOCAL:
            return self._generate_subtitle_funasr_local(video_path, output_path, config)
        if config.method == SpeechRecognitionMethod.MIMO_ASR:
            return self._generate_subtitle_mimo_asr(video_path, output_path, config)
        if config.method == SpeechRecognitionMethod.QWEN_PLATFORM_ASR:
            return self._generate_subtitle_qwen_platform(video_path, output_path, config)
        raise SpeechRecognitionError(f"不支持的语音识别方法: {config.method}")

    @staticmethod
    def _format_srt_timestamp(seconds: float) -> str:
        if seconds is None or seconds < 0:
            seconds = 0.0
        ms = int(round(seconds * 1000.0))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    @classmethod
    def _segments_to_srt(cls, segments: List[Dict[str, Any]]) -> str:
        lines = []
        for i, seg in enumerate(segments, start=1):
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            start = cls._format_srt_timestamp(seg.get("start", 0.0))
            end = cls._format_srt_timestamp(seg.get("end", 0.0))
            lines.append(f"{i}\n{start} --> {end}\n{text}\n")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _aggregate_word_timestamps(words: list) -> List[Dict[str, Any]]:
        """把 whisper 的词级时间戳聚合成短句级别的字幕段。

        faster-whisper 的 word_timestamps=True 返回每个词的 (start, end, word)。
        这里按以下规则把词聚合成一条条字幕：
          - 目标时长约 2~5 秒（MAX_SUB_DURATION=5.0，MIN_SUB_DURATION=1.2）；
          - 遇到标点（。！？，、；：）或停顿 >0.5s 时优先断句；
          - 每段最少 2 个词，避免字幕过于碎片。
        """
        MAX_DURATION = 5.0
        MIN_DURATION = 1.2
        PAUSE_BREAK = 0.5

        # 规范化 words：词可能带前后空格/标点，记录原始文本供拼接
        items = []
        for w in words:
            try:
                start = float(getattr(w, "start", 0.0))
                end = float(getattr(w, "end", start))
            except (TypeError, ValueError):
                continue
            text = (getattr(w, "word", "") or "").strip()
            if not text:
                continue
            items.append({"start": start, "end": end, "text": text})
        if not items:
            return []

        result = []
        cur_words = []
        cur_start = None
        cur_end = None

        def flush():
            nonlocal cur_words, cur_start, cur_end
            if cur_words:
                txt = " ".join(cur_words).strip()
                # 中文/日文等紧凑文字去掉词间多余空格
                txt = re.sub(r"\s+([，。！？；：、,.!?;])", r"\1", txt)
                if cur_start is not None and cur_end is not None and txt:
                    result.append({"start": cur_start, "end": cur_end, "text": txt})
                cur_words = []
                cur_start = None
                cur_end = None

        for it in items:
            if cur_start is None:
                cur_start = it["start"]
                cur_words = [it["text"]]
                cur_end = it["end"]
                continue
            # 停顿过长：断句
            if it["start"] - cur_end > PAUSE_BREAK:
                flush()
                cur_start = it["start"]
                cur_words = [it["text"]]
                cur_end = it["end"]
                continue
            # 句末标点且已到最小时长：断句
            last_text = cur_words[-1]
            cur_dur = it["end"] - (cur_start or 0.0)
            if last_text.endswith(("。", "！", "？", "，", "、", "；", ".", "!", "?")) \
                    and cur_dur >= MIN_DURATION:
                flush()
                cur_start = it["start"]
                cur_words = [it["text"]]
                cur_end = it["end"]
                continue
            # 超时强制断句
            if it["end"] - (cur_start or 0.0) > MAX_DURATION:
                flush()
                cur_start = it["start"]
                cur_words = [it["text"]]
                cur_end = it["end"]
                continue
            cur_words.append(it["text"])
            cur_end = it["end"]
        flush()
        return result

    @staticmethod
    def _merge_short_segments(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """合并过短的相邻字幕段，避免字幕频繁闪断。

        相邻两条字幕都 <0.8s 且间隔 <0.3s 时合并为一条；
        单条 <0.4s 时也尝试与下一条合并。
        """
        MIN_KEEP = 0.4
        if not segments:
            return segments
        merged = []
        for seg in segments:
            dur = seg.get("end", 0.0) - seg.get("start", 0.0)
            if not merged:
                merged.append(seg)
                continue
            last = merged[-1]
            last_dur = last.get("end", 0.0) - last.get("start", 0.0)
            gap = seg.get("start", 0.0) - last.get("end", 0.0)
            # 两条都很短、间隔又近 → 合并
            if dur < MIN_KEEP and last_dur < 0.8 and gap < 0.3:
                merged[-1] = {
                    "start": last["start"],
                    "end": seg.get("end", seg.get("start", 0.0)),
                    "text": (last.get("text", "") + " " + seg.get("text", "")).strip(),
                }
            else:
                merged.append(seg)
        return merged

    @staticmethod
    def _detect_speech_windows(audio_path: Path,
                              silence_threshold: float = -35.0,
                              min_silence: float = 0.5) -> list:
        """用 ffmpeg silencedetect 检测音频中的语音（非静音）区间。

        返回有序的 (start, end) 秒级区间列表；失败或无语音时返回 []。
        用于后续对无时间戳的 ASR（如阿里云）做字幕时间轴精修：
        让每条字幕只在语音出现时显示。
        """
        try:
            ffmpeg_bin = get_ffmpeg_path()
            cmd = [
                ffmpeg_bin, '-i', str(audio_path),
                '-af', f'silencedetect=noise={silence_threshold}dB:d={min_silence}',
                '-f', 'null', '-',
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=3600)
            out = proc.stderr.decode(errors='replace')
            if proc.returncode != 0:
                logger.warning('silencedetect 失败，跳过语音窗口检测')
                return []
        except Exception as e:
            logger.warning('silencedetect 失败: %s', e)
            return []

        silence_starts = []
        silence_ends = []
        for line in out.splitlines():
            if 'silence_start:' in line:
                try:
                    silence_starts.append(float(line.split('silence_start:')[1].strip()))
                except ValueError:
                    pass
            elif 'silence_end:' in line:
                try:
                    # silence_end 行形如: silence_end: 2.345 | silence_duration: 1.234
                    silence_ends.append(float(line.split('silence_end:')[1].strip().split()[0]))
                except ValueError:
                    pass

        if not silence_starts:
            # 没有检测到静音 → 全程都在说话
            return []

        duration = SpeechRecognizer._get_media_duration(audio_path)

        # 合并静音区间
        silences = list(zip(silence_starts, silence_ends))
        if len(silence_starts) > len(silence_ends):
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

    @staticmethod
    def _split_text_by_punctuation(text: str, max_chars: int = 40) -> list:
        """把一段长文本按标点/换行切成短句，用于分配到语音区间。

        优先在句末标点（。！？）断句，其次逗号/分号，再次长句硬切。
        """
        if not text:
            return []
        text = text.strip()
        if not text:
            return []

        # 先把已有换行展开
        text = re.sub(r'\s+', ' ', text)
        pieces = []

        # 按句末标点切
        sentences = re.split(r'(?<=[。！？.!?])', text)
        for sent in sentences:
            sent = sent.strip()
            if not sent:
                continue
            # 句子里仍太长 → 按逗号/分号/顿号切
            while len(sent) > max_chars:
                # 找最近的逗号类标点切点
                cut = -1
                for punct in ['，', '；', '、', ',', ';', '：', ':']:
                    idx = sent.rfind(punct, 0, max_chars)
                    if idx > 0:
                        cut = idx + 1
                        break
                if cut <= 0:
                    # 没有标点，硬切到 max_chars
                    cut = max_chars
                pieces.append(sent[:cut].strip())
                sent = sent[cut:].strip()
            if sent:
                pieces.append(sent)
        return [p for p in pieces if p]

    @classmethod
    def _refine_srt_with_speech_windows(cls, srt_content: str,
                                        speech_windows: list) -> str:
        """根据语音窗口精修 SRT 字幕时间轴。

        核心思路：把每条 SRT 记录的显示时间精确对齐到语音区间。
        - 若一条字幕完全落在一个语音窗口内，保持原样（最多微调）；
        - 若一条字幕跨越多个语音窗口/含静音段，按语音窗口裁剪其显示时间；
        - 若一条字幕时间跨度远大于语音窗口总时长（如整段 ASR），按语音窗口
          把文本切成多条，每条对应一个语音窗口。

        speech_windows 为空时原样返回（无法精修）。
        """
        if not speech_windows:
            return srt_content
        if not srt_content or not srt_content.strip():
            return srt_content

        records = cls._parse_srt_records(srt_content)
        if not records:
            return srt_content

        refined = []
        for r in records:
            text = r.get('text', '').strip()
            if not text:
                continue
            s = r.get('start', 0.0)
            e = r.get('end', s)

            # 找出与这条字幕时间区间相交的语音窗口
            overlap = []
            for ws, we in speech_windows:
                os_ = max(s, ws)
                oe = min(e, we)
                if oe - os_ >= 0.05:
                    overlap.append((os_, oe))
            if not overlap:
                # 没有语音窗口 → 静音，跳过该条字幕
                continue

            # 只有一个语音窗口且基本覆盖整条字幕 → 保持一条，微调边界
            total_overlap = sum(oe - os_ for os_, oe in overlap)
            if len(overlap) == 1 and total_overlap >= (e - s) * 0.8:
                refined.append({'start': overlap[0][0], 'end': overlap[0][1], 'text': text})
                continue

            # 多个语音窗口（或覆盖不足）：尝试按文本切分分配
            # 把文本切成短句，然后均匀分配到各语音窗口
            pieces = cls._split_text_by_punctuation(text)
            if len(pieces) <= 1:
                # 无法切分 → 只保留最长的语音窗口，显示该条字幕
                best = max(overlap, key=lambda x: x[1] - x[0])
                refined.append({'start': best[0], 'end': best[1], 'text': text})
                continue

            # 把 pieces 分配到 overlap 窗口：同一窗口内的多条 pieces 合并成一条
            # 字幕（避免时间重叠），整条字幕在窗口时间内显示。
            win_count = len(overlap)
            if win_count == 0:
                continue
            win_durs = [max(0.0, we - ws) for ws, we in overlap]
            total_dur = sum(win_durs) or 1.0
            n_pieces = len(pieces)
            # 按权重计算每个窗口应得的条数；若窗口数 > pieces 数，只保留
            # 时长最长的 n_pieces 个窗口，每个窗口 1 条。
            if win_count >= n_pieces:
                sorted_idx = sorted(range(win_count), key=lambda i: win_durs[i], reverse=True)
                keep = sorted(sorted_idx[:n_pieces])
                alloc = [0] * win_count
                for ki in keep:
                    alloc[ki] = 1
            else:
                alloc = [max(1, int(round(d / total_dur * n_pieces))) for d in win_durs]
                # 修正：分配总数不能超过 pieces 数
                while sum(alloc) > n_pieces:
                    idx = max(range(win_count), key=lambda i: alloc[i])
                    if alloc[idx] > 1:
                        alloc[idx] -= 1
                    else:
                        idx2 = max([i for i in range(win_count) if alloc[i] > 1],
                                   key=lambda i: alloc[i], default=-1)
                        if idx2 < 0:
                            break
                        alloc[idx2] -= 1
                extra = n_pieces - sum(alloc)
                if extra > 0:
                    alloc[-1] += extra

            # 按分配把 pieces 分到各窗口，同一窗口的 pieces 合并为一条字幕
            piece_idx = 0
            for wi in range(win_count):
                count = alloc[wi]
                if count <= 0:
                    continue
                ws, we = overlap[wi]
                window_pieces = pieces[piece_idx:piece_idx + count]
                piece_idx += count
                if not window_pieces:
                    continue
                # 同一窗口的多条 pieces 合并为一条，时间覆盖整个窗口
                merged_text = ' '.join(window_pieces).strip()
                refined.append({'start': ws, 'end': we, 'text': merged_text})
            # 若还有未分配的 pieces，追加到最后一个窗口（合并成一条）
            if piece_idx < len(pieces):
                rest = ' '.join(pieces[piece_idx:])
                ws, we = overlap[-1]
                refined.append({'start': ws, 'end': we, 'text': rest})

        if not refined:
            return srt_content

        # 排序并重写 SRT
        refined.sort(key=lambda x: x['start'])
        lines = []
        for i, r in enumerate(refined, start=1):
            start = cls._format_srt_timestamp(r['start'])
            end = cls._format_srt_timestamp(r['end'])
            lines.append(f"{i}\n{start} --> {end}\n{r['text']}\n")
        return '\n'.join(lines) + '\n'

    @classmethod
    def _parse_srt_records(cls, srt_content: str) -> list:
        """解析 SRT 内容为有序记录 [{start, end, text}]。"""
        records = []
        if not srt_content:
            return records
        blocks = [b for b in srt_content.replace('\r\n', '\n').split('\n\n') if b.strip()]
        for block in blocks:
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            time_idx = None
            for i, ln in enumerate(lines):
                if '-->' in ln:
                    time_idx = i
                    break
            if time_idx is None:
                continue
            time_line = lines[time_idx]
            try:
                left, right = time_line.split('-->', 1)
            except ValueError:
                continue
            start = cls._parse_srt_time(left.strip())
            end = cls._parse_srt_time(right.strip())
            text = ' '.join(lines[time_idx + 1:])
            if end <= start:
                end = start + 1.0
            records.append({'start': start, 'end': end, 'text': text})
        return records

    @staticmethod
    def _parse_srt_time(ts: str) -> float:
        """解析 SRT 时间戳 "HH:MM:SS,mmm" 为秒。"""
        ts = ts.strip().replace(',', '.')
        parts = ts.split(':')
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])

    @staticmethod
    def _get_media_duration(media_path: Path) -> float:
        """获取媒体文件时长（秒），失败时回退到 30.0。"""
        try:
            result = subprocess.run(
                [get_ffprobe_path(), '-v', 'error',
                 '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', str(media_path)],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0 and result.stdout.strip():
                return float(result.stdout.strip())
        except Exception:
            pass
        return 30.0

    def _aliyun_speech_transcribe_audio(self, audio_path: Path, config: SpeechRecognitionConfig,
                                        api_key: str) -> str:
        """
        调用阿里云百炼 qwen3-asr-flash 转写单个音频文件，返回纯文本。
        无语音内容时返回空字符串（不抛异常，交由上层生成空 SRT）。
        """
        import base64

        with open(audio_path, 'rb') as audio_file:
            audio_data = base64.b64encode(audio_file.read()).decode('utf-8')

        request_data = {
            "model": "qwen3-asr-flash",
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"audio": f"data:audio/wav;base64,{audio_data}"}
                        ]
                    }
                ]
            },
            "parameters": {
                "result_format": "text"
            }
        }

        headers = {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json'
        }

        response = requests.post(
            'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation',
            headers=headers,
            json=request_data,
            timeout=config.timeout if config.timeout > 0 else 300
        )

        if response.status_code == 200:
            result = response.json()
            transcript = None
            try:
                choices = result.get('output', {}).get('choices') or []
                if choices:
                    content = (choices[0].get('message') or {}).get('content')
                    if isinstance(content, list) and content:
                        transcript = content[0].get('text')
                    elif isinstance(content, str):
                        transcript = content
            except (KeyError, IndexError, TypeError, AttributeError):
                transcript = None

            if not transcript:
                logger.warning("阿里云语音识别返回结果为空（可能为静音视频）")
                return ""
            return transcript
        else:
            error_detail = (response.json().get('message', '未知错误')
                            if response.headers.get('content-type', '').startswith('application/json')
                            else response.text)
            raise SpeechRecognitionError(
                f"阿里云语音识别API调用失败: {response.status_code} - {error_detail}")


    def _mimo_asr_transcribe_audio(self, audio_path, config, api_key):
        """调用小米 MiMo-V2.5-ASR 转写单个音频文件，返回纯文本。"""
        import base64

        with open(audio_path, 'rb') as f:
            audio_data = base64.b64encode(f.read()).decode('utf-8')

        suffix = audio_path.suffix.lower()
        if suffix == '.mp3':
            mime_type, fmt = 'audio/mpeg', 'mp3'
        else:
            mime_type, fmt = 'audio/wav', 'wav'

        request_data = {
            "model": "mimo-v2.5-asr",
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {
                        "data": f"data:{mime_type};base64,{audio_data}",
                        "format": fmt
                    }
                }]
            }],
            "asr_options": {
                "language": str(config.language).split("-")[0] if config.language != LanguageCode.AUTO else "auto"
            }
        }

        headers = {'api-key': api_key, 'Content-Type': 'application/json'}
        # 根据 key 格式选择 endpoint: tp- 用 Token Plan, sk- 用按量付费
        if api_key.startswith("tp-"):
            base_url = "https://token-plan-cn.xiaomimimo.com/v1"
        else:
            base_url = "https://api.xiaomimimo.com/v1"
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers=headers, json=request_data,
            timeout=config.timeout if config.timeout > 0 else 300
        )
        if resp.status_code == 200:
            result = resp.json()
            transcript = None
            try:
                choices = result.get('choices') or []
                if choices:
                    transcript = (choices[0].get('message') or {}).get('content')
            except Exception:
                transcript = None
            if not transcript:
                logger.warning("MiMo ASR 返回结果为空（可能为静音视频）")
                return ""
            return transcript
        else:
            err = resp.json().get('error', {}).get('message', resp.text) if 'json' in resp.headers.get('content-type', '') else resp.text
            raise SpeechRecognitionError(f"MiMo ASR API 调用失败: {resp.status_code} - {err}")

    # ---------------- 千问平台（按量付费）qwen-audio-3.0-asr-flash ----------------

    def _qwen_platform_transcribe_audio(self, audio_path: Path,
                                        config: SpeechRecognitionConfig,
                                        api_key: str) -> Dict[str, Any]:
        """调用千问平台 ASR 转写单个 ≤300s 的 wav，返回 {"text", "words"}。

        注意：该端点必须打「地域域」cn-beijing.maas.qianwenaiapi.com；
        请求体是 input_audio{data:dataURI} + parameters{format,sample_rate}
        （旧的 {"audio": …} / input.audio 形态一律 400 空 body）。
        SSE 关闭时整段会合并成一个 sentence，靠 words 的标点/停顿自行切字幕。
        """
        import base64

        endpoint = (os.getenv("QWEN_ASR_ENDPOINT")
                    or QWEN_PLATFORM_ASR_DEFAULT_ENDPOINT).strip()
        model = (os.getenv("QWEN_ASR_MODEL")
                 or QWEN_PLATFORM_ASR_DEFAULT_MODEL).strip()

        audio_b64 = base64.b64encode(audio_path.read_bytes()).decode("utf-8")
        request_data = {
            "model": model,
            "input": {
                "messages": [{
                    "role": "user",
                    "content": [{
                        "type": "input_audio",
                        "input_audio": {"data": f"data:audio/wav;base64,{audio_b64}"},
                    }],
                }]
            },
            "parameters": {"format": "wav", "sample_rate": "16000"},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-DashScope-SSE": "disable",
        }

        response = requests.post(
            endpoint,
            headers=headers,
            json=request_data,
            timeout=config.timeout if config.timeout > 0 else 300,
        )
        if response.status_code != 200:
            try:
                detail = response.json().get("message") or response.text
            except Exception:
                detail = response.text
            raise SpeechRecognitionError(
                f"千问平台语音识别调用失败: {response.status_code} - {str(detail)[:500]}")

        body = response.json()
        output = body.get("output") or {}
        sentence = output.get("sentence") or body.get("sentence") or {}

        words: List[Dict[str, Any]] = []
        if isinstance(sentence, dict):
            words = sentence.get("words") or []
            text = output.get("text") or body.get("text") or sentence.get("text") or ""
        elif isinstance(sentence, list):
            for s in sentence:
                if isinstance(s, dict):
                    words.extend(s.get("words") or [])
            text = output.get("text") or body.get("text") or ""
        else:
            text = output.get("text") or body.get("text") or ""

        logger.info("千问平台 ASR 完成: %s（%d 词，文本 %d 字）",
                    audio_path.name, len(words), len(text or ""))
        return {"text": text or "", "words": words}

    @staticmethod
    def _qwen_words_to_cues(words: List[Dict[str, Any]], offset: float = 0.0,
                            max_chars: int = 24, max_duration: float = 6.0,
                            min_duration: float = 1.0,
                            pause_break: float = 0.8) -> List[Dict[str, Any]]:
        """把千问的词级毫秒时间轴聚合成字幕段（中文直接拼接，不插空格）。

        断句优先级：句末标点（。！？…）> 逗号/顿号/分号 + 时长下限 >
        停顿超过 pause_break 秒 > 超过 max_chars/max_duration。
        """
        SENT_END = ("。", "！", "？", "!", "?", "…", "...")
        SOFT_END = ("，", "、", "；", "：", ",", ";", ":")

        cues: List[Dict[str, Any]] = []
        buf: List[str] = []
        start: Optional[float] = None
        end: Optional[float] = None
        prev_end: Optional[float] = None

        def flush() -> None:
            nonlocal buf, start, end
            text = "".join(buf).strip()
            if text and start is not None and end is not None and end > start:
                cues.append({"start": start, "end": end, "text": text})
            buf = []
            start = None
            end = None

        for w in words:
            try:
                b = float(w.get("begin_time", 0)) / 1000.0 + offset
                e = float(w.get("end_time", 0)) / 1000.0 + offset
            except (TypeError, ValueError):
                continue
            token = (w.get("text") or "").strip()
            punct = (w.get("punctuation") or "").strip()
            if not token and not punct:
                continue

            if prev_end is not None and b - prev_end > pause_break:
                flush()
            if start is None:
                start = b
            if token:
                buf.append(token)
            if punct:
                buf.append(punct)
            end = e
            prev_end = e

            joined = "".join(buf)
            if punct and punct in SENT_END:
                flush()
            elif len(joined) >= max_chars:
                flush()
            elif end - start >= max_duration:
                flush()
            elif punct and punct in SOFT_END and end - start >= min_duration:
                flush()
        flush()
        return cues

    def _generate_subtitle_qwen_platform(self, video_path: Path, output_path: Path,
                                         config: SpeechRecognitionConfig) -> Path:
        """千问平台（按量付费）ASR 生成字幕：≤300s 单次、超长自动分段并按偏移拼接。"""
        if not self.available_methods.get(SpeechRecognitionMethod.QWEN_PLATFORM_ASR):
            raise SpeechRecognitionError("千问平台语音识别不可用，请配置 QWEN_ASR_API_KEY")
        api_key = self._qwen_platform_api_key()
        if not video_path.exists():
            raise SpeechRecognitionError(f"视频文件不存在: {video_path}")

        try:
            logger.info(f"开始使用千问平台 ASR 生成字幕: {video_path}")
            audio_path = self._extract_audio_from_video(video_path, output_path.parent)
            duration = self._get_media_duration(audio_path)
            cues: List[Dict[str, Any]] = []

            if duration <= QWEN_PLATFORM_SEGMENT_SECONDS:
                logger.info("音频时长 %.1fs <= 阈值 %ss，单次转写", duration, QWEN_PLATFORM_SEGMENT_SECONDS)
                result = self._qwen_platform_transcribe_audio(audio_path, config, api_key)
                cues = self._qwen_words_to_cues(result.get("words") or [])
                if not cues and result.get("text"):
                    cues = [{"start": 0.0, "end": max(duration, 1.0), "text": result["text"]}]
            else:
                logger.info("音频时长 %.1fs 超过阈值 %ss，开始分段转写",
                            duration, QWEN_PLATFORM_SEGMENT_SECONDS)
                ffmpeg_bin = get_ffmpeg_path()
                seg_dir = Path(tempfile.mkdtemp(prefix="qwen_asr_seg_", dir=str(output_path.parent)))
                try:
                    cmd = [
                        ffmpeg_bin, "-y", "-i", str(audio_path),
                        "-f", "segment",
                        "-segment_time", str(QWEN_PLATFORM_SEGMENT_SECONDS),
                        "-ac", "1", "-ar", "16000",
                        str(seg_dir / "seg_%04d.wav"),
                    ]
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
                    if result.returncode != 0:
                        raise SpeechRecognitionError(f"音频分段失败: {(result.stderr or '')[-2000:]}")

                    seg_files = sorted(seg_dir.glob("seg_*.wav"))
                    if not seg_files:
                        raise SpeechRecognitionError("音频分段失败：未生成任何分段")

                    logger.info("音频已切分为 %d 段: %s", len(seg_files), seg_dir)
                    cursor = 0.0
                    success_count = 0
                    for idx, seg_path in enumerate(seg_files, start=1):
                        seg_duration = self._get_media_duration(seg_path)
                        try:
                            seg_result = self._qwen_platform_transcribe_audio(seg_path, config, api_key)
                            seg_cues = self._qwen_words_to_cues(
                                seg_result.get("words") or [], offset=cursor)
                            if not seg_cues and seg_result.get("text"):
                                seg_cues = [{
                                    "start": cursor,
                                    "end": cursor + max(seg_duration, 1.0),
                                    "text": seg_result["text"],
                                }]
                            cues.extend(seg_cues)
                            success_count += 1
                            logger.info(
                                "千问平台 ASR 第 %d/%d 段完成（%.1fs，起点 %.1fs）",
                                idx, len(seg_files), seg_duration, cursor)
                        except Exception as seg_error:  # noqa: BLE001
                            logger.error("千问平台 ASR 第 %d/%d 段失败: %s", idx, len(seg_files), seg_error)
                        cursor += seg_duration

                    if success_count == 0:
                        raise SpeechRecognitionError("千问平台语音识别全部分段失败")
                    if success_count < len(seg_files):
                        logger.warning("千问平台 ASR 有 %d 段转写失败，已跳过",
                                       len(seg_files) - success_count)
                finally:
                    shutil.rmtree(seg_dir, ignore_errors=True)

            if not cues:
                logger.warning("千问平台 ASR 未识别到语音内容（视频可能无声音/静音）")
            srt_content = self._segments_to_srt(cues) if cues else ""
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(srt_content)
            logger.info(f"千问平台 ASR 字幕生成成功（{len(cues)} 条）: {output_path}")
            return output_path
        except SpeechRecognitionError:
            raise
        except Exception as e:  # noqa: BLE001
            error_msg = f"千问平台语音识别生成字幕时发生错误: {e}"
            logger.error(error_msg)
            raise SpeechRecognitionError(error_msg)

    def _generate_subtitle_whisper(self, video_path: Path, output_path: Path,
                                   config: SpeechRecognitionConfig) -> Path:
        """使用本地 faster-whisper 生成字幕（CPU 推理，无需 API Key）。

        模型通过环境变量 WHISPER_MODEL 选择（默认 small），例如 small / medium / large-v3。
        可通过 HF_ENDPOINT=https://hf-mirror.com 走国内镜像下载模型。
        """
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise SpeechRecognitionError(
                "faster-whisper 未安装，无法使用 whisper 方式。"
                "请先 pip install faster-whisper") from e

        model_name = os.getenv("WHISPER_MODEL", "small").strip()
        compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
        device = os.getenv("WHISPER_DEVICE", "cpu")

        logger.info("加载 faster-whisper 模型: %s (device=%s, compute=%s)", model_name, device, compute_type)
        model = WhisperModel(model_name, device=device, compute_type=compute_type)

        with tempfile.TemporaryDirectory() as tmp:
            audio_path = self._extract_audio_from_video(video_path, Path(tmp))
            language = config.language.value if config.language != LanguageCode.AUTO else None
            logger.info("开始 whisper 转写: %s (language=%s)", audio_path, language or "auto")
            segments, info = model.transcribe(
                str(audio_path),
                language=language,
                vad_filter=True,
                beam_size=5,
                word_timestamps=True,
            )
            seg_list = []
            for s in segments:
                if not s.text or not s.text.strip():
                    continue
                # 优先使用词级时间戳，聚合成更细粒度的短句字幕（每条约 2~5 秒，
                # 让字幕与语音精确对齐，避免一句长台词长时间挂在屏幕上）。
                words = list(getattr(s, "words", None) or [])
                if words:
                    seg_list.extend(self._aggregate_word_timestamps(words))
                else:
                    seg_list.append({"start": float(s.start), "end": float(s.end), "text": s.text.strip()})
            # 合并相邻过短的段，避免字幕闪断
            seg_list = self._merge_short_segments(seg_list)
            logger.info("whisper 转写完成: %d 段（detected language=%s）", len(seg_list), info.language or "?")

            # whisper 通过 word_timestamps=True 已获得词级精确时间戳，
            # 并聚合成短句级字幕，无需再做 VAD 二次裁剪（避免破坏精确边界）。
            srt_content = self._segments_to_srt(seg_list)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(srt_content, encoding="utf-8")
            if not seg_list:
                logger.warning("whisper 未识别到语音内容（可能为静音视频）")
            return output_path

    @staticmethod
    def _aggregate_funasr_char_timestamps(text: str, timestamps: list) -> List[Dict[str, Any]]:
        """把 FunASR(Paraformer) 的逐字时间戳聚合成短句级字幕段。

        ``res[0]["timestamp"]`` 是逐「非标点字符」的 ``[start_ms, end_ms]`` 列表，
        ``res[0]["text"]`` 是经 ct-punc 加入标点的文本，二者长度不等（标点字符没有
        对应时间戳）。这里按字符遍历：标点字符沿用上一个语音字符的时间戳；语音字符
        依次消费 ``timestamps`` 中的下一个值，得到逐字时间轴后再聚合成短句。

        聚合规则（与 Whisper 分支接近，但不加词间空格，避免中文出现空隙）：
          - 句末标点（。！？）处断句，且标点归入上一条；
          - 其他标点（，、；：等）内联，不断句；
          - 相邻字符停顿 >0.4s 断句；
          - 单条最长 ~3.5s / 最多 ~14 字，超限时优先在最近的逗号处断句；
          - 最少 2 字，避免过于碎片。
        """
        MAX_DURATION = 3.5
        PAUSE_BREAK = 0.4
        MAX_CHARS = 14
        SENT_PUNCT = set("。！？")
        INLINE_PUNCT = set("，、；：,.!?;: \u3000\t\n\r")
        PUNCT = SENT_PUNCT | INLINE_PUNCT

        # 1) 构建逐字（含标点）时间轴：标点沿用上一语音字符时间
        units: List[Dict[str, Any]] = []
        ti = 0
        n_ts = len(timestamps) if timestamps else 0
        for ch in text:
            if ch in PUNCT:
                if units:
                    units.append({"ch": ch, "start": units[-1]["end"], "end": units[-1]["end"]})
                else:
                    units.append({"ch": ch, "start": 0.0, "end": 0.0})
                continue
            if ti < n_ts:
                s, e = timestamps[ti]
                ti += 1
                units.append({"ch": ch, "start": float(s) / 1000.0, "end": float(e) / 1000.0})
            elif units:
                units.append({"ch": ch, "start": units[-1]["end"], "end": units[-1]["end"]})
            else:
                units.append({"ch": ch, "start": 0.0, "end": 0.0})

        if not units:
            return []

        # 2) 聚合成短句
        result: List[Dict[str, Any]] = []
        cur: List[Dict[str, Any]] = []
        cur_start: float = 0.0

        def emit(items: List[Dict[str, Any]]) -> None:
            seg_text = "".join(u["ch"] for u in items).strip()
            if seg_text:
                result.append({"start": items[0]["start"], "end": items[-1]["end"], "text": seg_text})

        for u in units:
            ch = u["ch"]
            if ch in SENT_PUNCT:
                # 句末标点：并入当前句并立即断句（标点留在上一条）
                if cur:
                    cur.append(u)
                    emit(cur)
                    cur = []
                    cur_start = 0.0
                # 孤立句末标点（前无内容）直接丢弃
                continue
            if ch in INLINE_PUNCT:
                if cur:
                    cur.append(u)
                continue
            # 语音字符
            if not cur:
                cur = [u]
                cur_start = u["start"]
                continue
            pause = u["start"] - cur[-1]["end"]
            if pause > PAUSE_BREAK:
                emit(cur)
                cur = [u]
                cur_start = u["start"]
                continue
            if len(cur) + 1 > MAX_CHARS or (u["end"] - cur_start) > MAX_DURATION:
                # 超限：优先在最近的逗号处断句
                cut = None
                for i in range(len(cur) - 1, 0, -1):
                    if cur[i]["ch"] in "，、；：":
                        cut = i
                        break
                if cut is not None:
                    emit(cur[: cut + 1])
                    cur = cur[cut + 1:]
                    cur_start = cur[0]["start"] if cur else u["start"]
                else:
                    emit(cur)
                    cur = []
                    cur_start = 0.0
                if not cur:
                    cur = [u]
                    cur_start = u["start"]
                else:
                    cur.append(u)
                continue
            cur.append(u)
        if cur:
            emit(cur)
        return result

    def _generate_subtitle_funasr_local(self, video_path: Path, output_path: Path,
                                        config: SpeechRecognitionConfig) -> Path:
        """使用本地 FunASR（AutoModel）生成字幕（CPU 推理，无需 API Key）。

        默认模型为 iic/SenseVoiceSmall，可通过 config.funasr_model 或
        环境变量 AUTOCLIP_ASR_FUNASR_MODEL 覆盖。
        """
        if not video_path.exists():
            raise SpeechRecognitionError(f"视频文件不存在: {video_path}")
        if video_path.stat().st_size == 0:
            raise SpeechRecognitionError(f"视频文件为空: {video_path}")
        if output_path.exists():
            logger.info(f"字幕文件已存在，跳过 FunASR 处理: {output_path}")
            return output_path
        try:
            from funasr import AutoModel
        except ModuleNotFoundError as e:
            raise SpeechRecognitionError(
                f"FunASR 运行时缺少依赖（{e}）。请安装 funasr / modelscope / torch 后再试。"
            )
        try:
            model_id = (getattr(config, "funasr_model", None)
                        or os.getenv("AUTOCLIP_ASR_FUNASR_MODEL", "iic/SenseVoiceSmall"))
            language = None if config.language == LanguageCode.AUTO else str(config.language).split("-")[0]
            logger.info(f"使用 FunASR 生成字幕: model={model_id} lang={language or 'auto'}")
            import torch
            asr_device = "cuda:0" if torch.cuda.is_available() else "cpu"
            logger.info(f"FunASR 推理设备: {asr_device}")
            audio_path = self._extract_audio_from_video(video_path, output_path.parent)
            model = AutoModel(
                model=model_id,
                vad_model="fsmn-vad",
                vad_kwargs={"max_single_segment_time": 30000},
                punc_model="ct-punc",
                disable_update=True,
                device=asr_device,
            )
            res = model.generate(
                input=[str(audio_path)],
                batch_size_s=300,
                language=language or "auto",
                use_itn=True,
            )
            if not res or not res[0]:
                raise SpeechRecognitionError("FunASR 未识别出任何语音内容")
            text = self._strip_funasr_tags(res[0].get("text", "")).strip()
            timestamps = res[0].get("timestamp") or []
            # 词级/逐字时间戳：聚合成短句级字幕，时间轴与语音精确对齐
            if text and timestamps:
                segments = self._aggregate_funasr_char_timestamps(text, timestamps)
                if segments:
                    segments = self._merge_short_segments(segments)
            else:
                segments = []
            # 退化路径：模型未输出逐字时间戳（如 SenseVoice）时退回句子级；
            # 再退化则整段给一个段
            if not segments:
                sentence_info = res[0].get("sentence_info") or {}
                sent_texts = sentence_info.get("text") or []
                sent_ts = sentence_info.get("timestamp") or []
                if sent_texts and sent_ts and len(sent_texts) == len(sent_ts):
                    segments = []
                    for t, (s, e) in zip(sent_texts, sent_ts):
                        t = self._strip_funasr_tags(t).strip()
                        if t:
                            segments.append({"start": float(s), "end": float(e), "text": t})
                if not segments:
                    if not text:
                        raise SpeechRecognitionError("FunASR 识别结果为空")
                    duration = self._get_media_duration(video_path)
                    segments = [{"start": 0.0, "end": duration, "text": text}]
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(self._segments_to_srt(segments), encoding="utf-8")
            logger.info(f"本地 FunASR 字幕生成成功: {output_path}")
            return output_path
        except SpeechRecognitionError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"本地 FunASR 生成字幕失败: {e}", exc_info=True)
            raise SpeechRecognitionError(f"本地 FunASR 生成字幕失败: {e}")

    @staticmethod

    def _generate_subtitle_mimo_asr(self, video_path, output_path, config):
        """使用小米 MiMo-V2.5-ASR 生成字幕（长音频自动分段转写）"""
        if not self.available_methods.get(SpeechRecognitionMethod.MIMO_ASR):
            raise SpeechRecognitionError("MiMo ASR 不可用，请配置 MIMO_API_KEY")

        try:
            logger.info(f"开始使用 MiMo ASR 生成字幕: {video_path}")
            audio_path = self._extract_audio_from_video(video_path, output_path.parent)
            api_key = config.mimo_api_key or os.getenv("MIMO_API_KEY", "")
            duration = self._get_media_duration(audio_path)

            # MiMo ASR 10MB base64 limit ~ 5 min audio
            mimo_seg = 300

            if duration <= mimo_seg:
                transcript = self._mimo_asr_transcribe_audio(audio_path, config, api_key)
                srt_lines = self._segments_to_srt(
                    [{"start": 0.0, "end": max(duration, 1.0), "text": transcript}])
                sw = self._detect_speech_windows(audio_path)
                if sw:
                    srt_lines = self._refine_srt_with_speech_windows(srt_lines, sw)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(srt_lines, encoding='utf-8')
                logger.info(f"MiMo ASR 字幕生成成功: {output_path}")
                return output_path

            logger.info(f"音频 {duration:.1f}s > {mimo_seg}s，开始分段")
            ffmpeg_bin = get_ffmpeg_path()
            seg_dir = Path(tempfile.mkdtemp(prefix="mimo_seg_", dir=str(output_path.parent)))
            try:
                cmd = [ffmpeg_bin, '-y', '-i', str(audio_path),
                       '-f', 'segment', '-segment_time', str(mimo_seg),
                       '-ac', '1', '-ar', '16000', str(seg_dir / "seg_%04d.wav")]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
                if r.returncode != 0:
                    raise SpeechRecognitionError(f"音频分段失败: {(r.stderr or '')[-2000:]}")
                seg_files = sorted(seg_dir.glob("seg_*.wav"))
                if not seg_files:
                    raise SpeechRecognitionError("音频分段失败：无分段")
                logger.info(f"切分为 {len(seg_files)} 段")

                all_segs, ok, cur = [], 0, 0.0
                for i, sp in enumerate(seg_files, 1):
                    sd = self._get_media_duration(sp)
                    ss, se = cur, cur + sd
                    cur = se
                    try:
                        txt = self._mimo_asr_transcribe_audio(sp, config, api_key)
                        all_segs.append({"start": ss, "end": se, "text": txt})
                        ok += 1
                        logger.info(f"第 {i}/{len(seg_files)} 段 OK ({sd:.1f}s)")
                    except Exception as e:
                        logger.error(f"第 {i}/{len(seg_files)} 段失败: {e}")

                if ok == 0:
                    raise SpeechRecognitionError("MiMo ASR 全部分段失败")

                srt_lines = self._segments_to_srt(all_segs)
                sw = self._detect_speech_windows(audio_path)
                if sw:
                    srt_lines = self._refine_srt_with_speech_windows(srt_lines, sw)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(srt_lines, encoding='utf-8')
                logger.info(f"MiMo ASR 字幕生成成功（{ok}/{len(seg_files)} 段）: {output_path}")
                return output_path
            finally:
                shutil.rmtree(seg_dir, ignore_errors=True)

        except Exception as e:
            logger.error(f"MiMo ASR 生成字幕错误: {e}")
            raise SpeechRecognitionError(f"MiMo ASR 生成字幕错误: {e}")

    @staticmethod
    def _strip_funasr_tags(text: str) -> str:
        """去除 FunASR（SenseVoice）输出中的语言/情感标记，如 [ZH] [NEUTRAL]。"""
        if not text:
            return text
        return re.sub(r"\[[A-Za-z]+\]", "", text)

    def _generate_subtitle_aliyun_speech(self, video_path: Path, output_path: Path,
                                         config: SpeechRecognitionConfig) -> Path:
        """使用阿里云语音识别生成字幕（长音频自动分段转写，按时间偏移合成 SRT）"""
        if not self.available_methods.get(SpeechRecognitionMethod.ALIYUN_SPEECH):
            raise SpeechRecognitionError("阿里云语音识别不可用，请配置API Key")

        try:
            logger.info(f"开始使用阿里云语音识别生成字幕: {video_path}")

            if not video_path.exists():
                raise SpeechRecognitionError(f"视频文件不存在: {video_path}")

            audio_path = self._extract_audio_from_video(video_path, output_path.parent)

            api_key = (config.aliyun_access_key
                       or os.getenv("ALIYUN_API_KEY")
                       or os.getenv("DASHSCOPE_API_KEY")
                       or os.getenv("API_DASHSCOPE_API_KEY"))

            duration = self._get_media_duration(audio_path)

            if duration <= SEGMENT_SECONDS:
                logger.info(f"音频时长 {duration:.1f}s <= 阈值 {SEGMENT_SECONDS}s，单次转写")
                transcript = self._aliyun_speech_transcribe_audio(audio_path, config, api_key)
                srt_lines = self._segments_to_srt(
                    [{"start": 0.0, "end": max(duration, 1.0), "text": transcript}])
                # VAD 时间轴精修：把整段 ASR 文本按语音窗口切分为精确字幕，
                # 让字幕只在语音出现时显示（解决字幕提早出现/延后消失）
                speech_windows = self._detect_speech_windows(audio_path)
                if speech_windows:
                    srt_lines = self._refine_srt_with_speech_windows(srt_lines, speech_windows)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write(srt_lines)
                logger.info(f"阿里云语音识别字幕生成成功: {output_path}")
                return output_path

            logger.info(f"音频时长 {duration:.1f}s 超过阈值 {SEGMENT_SECONDS}s，开始分段转写")
            ffmpeg_bin = get_ffmpeg_path()
            seg_dir = Path(tempfile.mkdtemp(prefix="asr_seg_", dir=str(output_path.parent)))
            try:
                cmd = [
                    ffmpeg_bin, '-y', '-i', str(audio_path),
                    '-f', 'segment', '-segment_time', str(SEGMENT_SECONDS),
                    '-ac', '1', '-ar', '16000',
                    str(seg_dir / "seg_%04d.wav")
                ]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
                if result.returncode != 0:
                    raise SpeechRecognitionError(f"音频分段失败: {(result.stderr or '')[-2000:]}")

                seg_files = sorted(seg_dir.glob("seg_*.wav"))
                if not seg_files:
                    raise SpeechRecognitionError("音频分段失败：未生成任何分段")

                logger.info(f"音频已切分为 {len(seg_files)} 段: {seg_dir}")

                all_segments = []
                success_count = 0
                cursor = 0.0
                for idx, seg_path in enumerate(seg_files, start=1):
                    seg_duration = self._get_media_duration(seg_path)
                    seg_start = cursor
                    seg_end = cursor + seg_duration
                    cursor = seg_end
                    try:
                        seg_text = self._aliyun_speech_transcribe_audio(seg_path, config, api_key)
                        all_segments.append({"start": seg_start, "end": seg_end, "text": seg_text})
                        success_count += 1
                        logger.info(
                            f"第 {idx}/{len(seg_files)} 段转写成功: {seg_path.name} "
                            f"({seg_duration:.1f}s, {seg_start:.1f}s-{seg_end:.1f}s)")
                    except Exception as seg_error:
                        logger.error(f"第 {idx}/{len(seg_files)} 段转写失败: {seg_path.name}: {seg_error}")

                if success_count == 0:
                    raise SpeechRecognitionError("阿里云语音识别全部分段转写失败")
                if success_count < len(seg_files):
                    logger.warning(
                        f"阿里云语音识别有 {len(seg_files) - success_count} 段转写失败，已跳过")

                srt_lines = self._segments_to_srt(all_segments)
                # VAD 时间轴精修：按语音窗口裁剪每条字幕的显示时间，
                # 让字幕只在语音出现时显示（解决字幕提早出现/延后消失）
                speech_windows = self._detect_speech_windows(audio_path)
                if speech_windows:
                    srt_lines = self._refine_srt_with_speech_windows(srt_lines, speech_windows)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write(srt_lines)

                logger.info(f"阿里云语音识别字幕生成成功（{success_count}/{len(seg_files)} 段）: {output_path}")
                return output_path
            finally:
                shutil.rmtree(seg_dir, ignore_errors=True)

        except Exception as e:
            error_msg = f"阿里云语音识别生成字幕时发生错误: {e}"
            logger.error(error_msg)
            raise SpeechRecognitionError(error_msg)


def generate_subtitle_for_video(video_path: Path, output_path: Optional[Path] = None,
                               method: str = "aliyun_speech", language: str = "auto",
                               model: str = "base", enable_fallback: bool = True,
                               api_key: Optional[str] = None) -> Path:
    """
    为视频生成字幕文件的便捷函数。支持 aliyun_speech / whisper / funasr_local / mimo_asr。

    Args:
        video_path: 视频文件路径
        output_path: 输出字幕文件路径
        method: 生成方法（仅 "aliyun_speech" 有效）
        language: 语言代码
        model: 模型参数（保留兼容）
        enable_fallback: 是否启用回退（阿里云方法无需回退）
        api_key: API密钥（缺省时回退到环境变量 DASHSCOPE_API_KEY）

    Returns:
        生成的字幕文件路径

    Raises:
        SpeechRecognitionError: 语音识别失败
    """
    method_lower = method.strip().lower()
    method_map = {
        "mimo_asr": SpeechRecognitionMethod.MIMO_ASR,
        "whisper": SpeechRecognitionMethod.WHISPER,
        "funasr_local": SpeechRecognitionMethod.FUNASR_LOCAL,
        "qwen_platform_asr": SpeechRecognitionMethod.QWEN_PLATFORM_ASR,
    }
    method_enum = method_map.get(method_lower, SpeechRecognitionMethod.ALIYUN_SPEECH)

    config = SpeechRecognitionConfig(
        method=method_enum,
        language=LanguageCode(language) if language != "auto" else LanguageCode.AUTO,
        model=model,
        enable_fallback=False,
    )
    if api_key:
        if method_enum == SpeechRecognitionMethod.MIMO_ASR:
            config.mimo_api_key = api_key
        else:
            config.aliyun_access_key = api_key

    recognizer = SpeechRecognizer()
    return recognizer.generate_subtitle(video_path, output_path, config)
