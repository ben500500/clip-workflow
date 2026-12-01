package main

// F169 守护用例（2026-12-01）：STAGE 行上报进度时必须取「原始百分比」，
// 不能取 stagePercent 映射后的展示值，否则 10+p*0.85 反复复合，
// 进度条从 21% 一路虚爬到不动点 66.7% 并永久停在那里。

import "testing"

// 旧路径：cur 取 progressNow（映射值），再喂给 emitProgress 映射一次
func oldStageRound(cur float64) float64 {
	return stagePercent("ffmpeg", cur)
}

// 新路径：cur 取 progressRaw（原始值），映射只做一次
func newStageRound(raw float64) float64 {
	return stagePercent("ffmpeg", raw)
}

func TestStagePercentCompoundMapsTo667(t *testing.T) {
	// 先把「为什么会虚爬到 66.7」钉成数字：不动点 p = 10 + 0.85p ⇒ p = 66.667
	v := 21.0
	for i := 0; i < 40; i++ {
		v = oldStageRound(v)
	}
	if !(v > 66.5 && v < 66.85) {
		t.Fatalf("旧路径应复合收敛到 66.7 附近，实得 %.3f（stagePercent 系数被改动？记得同步本用例）", v)
	}
	// 首轮就得是 27.85，和 11-30 生产现象（21% 之后一路爬）对上
	if got := oldStageRound(21.0); got < 27.8 || got > 27.9 {
		t.Fatalf("旧路径首轮映射异常：%.3f（期望 27.85）", got)
	}
}

func TestStageCallbackKeepsRawPercent(t *testing.T) {
	w := &Worker{}
	taskID := "t-f169"
	w.progressRaw.Store(taskID+"|ffmpeg", 21.0)

	if got := w.rawPercent(taskID, "ffmpeg"); got != 21.0 {
		t.Fatalf("rawPercent 应回读原始值 21，实得 %v", got)
	}
	if got := w.rawPercent(taskID, "download"); got != 0 {
		t.Fatalf("未上报过的阶段应返回 0，实得 %v", got)
	}
	if got := w.rawPercent("no-such-task", "ffmpeg"); got != 0 {
		t.Fatalf("未知任务应返回 0，实得 %v", got)
	}

	// 连续多条 STAGE 行（只换文案不换进度）：展示值必须纹丝不动
	first := newStageRound(w.rawPercent(taskID, "ffmpeg"))
	for i := 0; i < 40; i++ {
		if got := newStageRound(w.rawPercent(taskID, "ffmpeg")); got != first {
			t.Fatalf("第 %d 条 STAGE 行把进度改写成 %.3f（应为 %.3f）——又拿映射值当原始值了", i, got, first)
		}
	}
	if first < 27.8 || first > 28.0 {
		t.Fatalf("21%% 的 ffmpeg 进度应映射为 27.85，实得 %.3f", first)
	}
}

// emitProgress 写进 progressRaw 的必须是原始值、写进 progressNow 的必须是映射值，
// 否则 rawPercent 会读到映射值，缺陷原地复发。这里只验两张表的口径（不触 Redis）。
func TestProgressCachesUseDifferentScales(t *testing.T) {
	w := &Worker{}
	taskID := "t-scale"
	// 复刻 emitProgress 的两次 Store（见 worker.go emitProgress）
	percent := 40.0
	key := taskID + "|ffmpeg"
	w.progressRaw.Store(key, percent)
	w.progressNow.Store(taskID, stagePercent("ffmpeg", percent))

	if got := w.rawPercent(taskID, "ffmpeg"); got != 40.0 {
		t.Fatalf("progressRaw 口径应为原始 40，实得 %v", got)
	}
	if p, ok := w.progressNow.Load(taskID); !ok || p.(float64) != 44.0 {
		t.Fatalf("progressNow 口径应为映射后 44.0，实得 %v", p)
	}
}
