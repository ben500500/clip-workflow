package main

// 引擎管道排空（2026-12-01 F171 根修）。
//
// 缺陷：task_executor.go 用 bufio.NewScanner 读引擎 stdout/stderr，默认
// bufio.ScanLines 只把 \n 当行终止符，且单行上限 64KB。ffmpeg 的进度行是
// 「同一行反复用 \r 刷新」——整段编码期间可以一条 \n 都没有，于是：
//
//	① scanner 把几万次 \r 刷新攒成一个 >64KB 的 token → 返回 bufio.ErrTooLong；
//	② 读取协程退出，此后**再没有人排空 stderr 管道**（原代码连 scanner.Err() 都没记）；
//	③ 内核 64KB 管道被写满 → ffmpeg 阻塞在 write(fd2) → 整个转码冻结；
//	④ 引擎拿不到 out_time 前进 ⇒ 心跳停发 → 30 分钟后 stuckTaskLoop 判卡死杀掉。
//
// 实测指纹（生产 bedda067，21 分钟竖屏源）：ffmpeg banner 最后一条 \n 行停在
// 11:24:34.677，之后 [engine] 零行；最后一条心跳 STAGE 在 11:30:10（编码开始后
// 5分36秒）—— 与「~121 字节/次 × 每 ~0.5 秒一次刷新 ⇒ 64KB 约 4.5 分钟填满」同量级。
// 同源同参数的独立复现（不经 worker，stdout/stderr 全落文件）跑到 8分52秒
// 输出时间点仍在 1.88x 正常推进，证明停摆不是 ffmpeg/滤镜/素材本身的问题。
//
// 因此这里自己实现「\n 或 \r 都算换行」的读取器，并保证**永不中断排空**：
// 即使出现无终止符的超长流，也只是切成多段继续读，绝不会像 scanner 那样
// 抛错退出、把子进程憋死。

import (
	"io"
	"strings"
)

// maxEngineLine 单段最大字节数：无换行符的超长流按此长度切段，避免无界增长。
const maxEngineLine = 32 * 1024

// drainEngineStream 逐行消费引擎输出流（\n 与 \r 都视为换行），onLine 回调在
// 当前协程内同步执行。函数返回即代表读到 EOF 或读错，返回前一定把残留段吐完。
//
// 关键契约：**本函数不会因为「行太长」而提前返回**——超长内容会被切段后继续读，
// 直到对端关闭。这是防止子进程因管道写满而停摆的唯一保证。
func drainEngineStream(r io.Reader, onLine func(string)) {
	if r == nil || onLine == nil {
		return
	}
	buf := make([]byte, 0, 8*1024)
	chunk := make([]byte, 8*1024)
	flush := func() {
		if len(buf) == 0 {
			return
		}
		// 去掉可能残留的 \r（\r\n 组合行尾）与 NUL，保持与原 scanner.Text() 一致
		line := strings.TrimRight(string(buf), "\r")
		buf = buf[:0]
		if line != "" {
			onLine(line)
		}
	}
	for {
		n, err := r.Read(chunk)
		if n > 0 {
			for _, b := range chunk[:n] {
				switch {
				case b == '\n' || b == '\r':
					flush()
				case b == 0:
					// 丢弃 NUL，避免污染日志与正则
				default:
					buf = append(buf, b)
					if len(buf) >= maxEngineLine {
						flush()
					}
				}
			}
		}
		if err != nil {
			flush()
			return
		}
	}
}

// isFFmpegStats 判断是否是 ffmpeg 用 \r 刷新的进度行（frame=/time=/speed=）。
// 这类行每 ~0.5 秒一条，整段编码可上万条：不写 worker 日志（刷屏），只保留最新
// 一条用于失败时定位「停在哪个时间点」。
func isFFmpegStats(line string) bool {
	return strings.HasPrefix(line, "frame=") &&
		strings.Contains(line, "time=") &&
		strings.Contains(line, "speed=")
}
