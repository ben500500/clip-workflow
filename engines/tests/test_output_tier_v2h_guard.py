#!/usr/bin/env python3
"""输出档位 build_output_tier_filter() 的竖转横护栏回归测试。

背景（2026-11-30/12-01 生产实测）：
  补投的竖转横任务 `f987ac2f`／`2903ff66` 的 `output_tier=720p`，成品实测全是
  **720x406**，不是竖转横目标的 1280x720。现网引擎日志原文：

      输出档位: 720p -> scale=720:-2 (源 1280x720@30.000fps, 竖转横目标宽 1280)

  根因：档位表按**宽**封顶（为竖屏素材设计：竖屏 720p＝宽 720 即标准 9:16），
  而旧代码的 `min_width` 护栏**只在 tier==auto 时生效**，显式档位「以用户选择为准」
  于是把竖转横刚升档的 1280x720 又压成 720x406。历史 completed 的竖转横任务档位
  清一色 original/auto，所以这条路径从未在生产暴露（对照实测：auto 出 1280x720／
  2.50Mbps，original 出 1280x720／1.20Mbps）。

  修法：护栏条件从「仅 auto」扩到「tier==auto **或** 输入是横屏（width>=height）」。

为什么需要这个用例：
  `build_output_tier_filter` 此前**零测试覆盖**（`grep -rln build_output_tier_filter
  engines/tests/` 空命中），和 apply_vert2horiz 入口 NameError 是同一类失误——
  纯档位/文案逻辑没有用例兜着。本用例把这个纯函数固化成表驱动断言。

本用例不依赖 OpenCV / ffmpeg / 真实片源：只调纯函数。

用法：
  python3 engines/tests/test_output_tier_v2h_guard.py
退出码：0=通过 / 1=失败。
"""
import importlib.util
import os
import sys

_ENGINES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ENGINES_DIR not in sys.path:
    sys.path.insert(0, _ENGINES_DIR)

_SPEC = importlib.util.spec_from_file_location(
    "slice_tier_guard_mod", os.path.join(_ENGINES_DIR, "slice.py")
)
_slice = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_slice)

_build = _slice.build_output_tier_filter

V2H_W = 1280  # 现网竖转横目标宽（output_size=1280x720）

# (用例名, tier, width, height, fps, min_width, 断言)
CASES = [
    # ---- 缺陷点：护栏必须生效 ----
    ("A 生产实测形状：横屏1280x720+720p+竖转横",
     "720p", 1280, 720, "30/1", V2H_W,
     lambda r: "scale=" not in r),
    ("B 横屏+480p+竖转横：护栏抬到目标宽，不得压到 480",
     "480p", 1280, 720, "30/1", V2H_W,
     lambda r: "scale=" not in r),
    ("C 横屏+1080p+竖转横：1280 宽不该被降到 1080x608",
     "1080p", 1280, 720, "30/1", V2H_W,
     lambda r: "scale=" not in r),
    ("D 横屏+auto+竖转横：既有护栏保持",
     "auto", 1280, 720, "30/1", V2H_W,
     lambda r: "scale=" not in r),
    # ---- 护栏不得越权：以下形状必须维持旧行为 ----
    ("E 普通横屏素材（未开竖转横）+720p：仍按宽等比降档",
     "720p", 1920, 1080, "30/1", 0,
     lambda r: r.startswith("scale=720:-2")),
    ("F 普通竖屏素材（未开竖转横）+720p：仍补齐标准 9:16",
     "720p", 1080, 1920, "30/1", 0,
     lambda r: "scale=720:1280" in r and "pad=720:1280" in r),
    ("G 竖屏输入+720p+开了竖转横（v2h 未产出横屏的兜底）：仍以用户档位为准",
     "720p", 1080, 1920, "30/1", V2H_W,
     lambda r: "scale=720:1280" in r and "pad=720:1280" in r),
    ("H 横屏 2560x1440+720p+竖转横目标 1920：封顶抬到 1920 而非 720",
     "720p", 2560, 1440, "30/1", 1920,
     lambda r: r.startswith("scale=1920:-2")),
    # ---- 与分辨率无关的行为必须原样 ----
    ("I fps 封顶不受护栏影响：横屏60fps+720p+竖转横 → 只出 fps=30",
     "720p", 1280, 720, "60/1", V2H_W,
     lambda r: "scale=" not in r and "fps=30" in r),
    ("J original 任何形状都返回空串",
     "original", 1280, 720, "60/1", V2H_W,
     lambda r: r == ""),
    ("K 未知档位串返回空串（不猜语义）",
     "4k", 1280, 720, "30/1", V2H_W,
     lambda r: r == ""),
    ("L 空档位（None）按 original 处理",
     None, 1280, 720, "30/1", V2H_W,
     lambda r: r == ""),
]


def main():
    failed = 0
    for name, tier, w, h, fps, min_w, check in CASES:
        try:
            got = _build(tier, w, h, fps, min_width=min_w)
        except Exception as exc:  # noqa: BLE001
            print("FAIL %s -> 抛异常 %s: %s" % (name, type(exc).__name__, exc))
            failed += 1
            continue
        ok = False
        try:
            ok = bool(check(got))
        except Exception:  # noqa: BLE001
            ok = False
        print("%s %s -> %r" % ("PASS" if ok else "FAIL", name, got))
        if not ok:
            failed += 1
    print("----")
    if failed:
        print("%d/%d 失败" % (failed, len(CASES)))
        return 1
    print("全部 %d 条通过" % len(CASES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
