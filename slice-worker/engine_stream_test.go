package main

// F171 守护用例（2026-12-01，竖转横长任务被看门狗误杀的根因）。
//
// 根因：task_executor.go 用 bufio.Scanner（默认 ScanLines，只认 \n、单行上限 64KB）
// 读引擎 stderr。ffmpeg 的进度行是「同一行用 \r 反复刷新」，整段编码可以一条 \n
// 都没有 ⇒ scanner 攒到 64KB 抛 ErrTooLong、协程静默退出、管道不再排空 ⇒
// 内核 64KB 管道写满把 ffmpeg 憋停 ⇒ 心跳断供 ⇒ stuckTaskLoop 判卡死杀掉。
//
// 用「先灌 >64KB 的 \r-only stderr、全部写完才往 stdout 打 ALIVE」的子进程做 A/B：
//   - TestScannerDefaultWedgesCRChild：复刻旧读法，断言子进程**确实被憋停**
//     （生产故障的最小复现，也是 B 组）；
//   - TestDrainEngineStreamKeepsCRChildAlive：走生产实际使用的 drainEngineStream，
//     断言 ALIVE 正常到达。若有人把读取改回 Scanner，这条会翻红。

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// crFloodBytes 子进程要灌出的 \r-only stderr 体积。
// 必须 > 管道容量(64KB) + Scanner 单行上限(64KB)，否则旧读法也能排空、B 组失去判定力。
const crFloodBytes = 256 * 1024

func TestMain(m *testing.M) {
	if os.Getenv("CLIP_TEST_CR_CHILD") == "1" {
		crChildMain()
		return
	}
	os.Exit(m.Run())
}

// crChildMain 子进程角色：灌 ffmpeg 风格的 \r-only 进度行到 stderr（全程无 \n），
// 写完才 println("ALIVE")。于是「stdout 出现 ALIVE」⇔「stderr 管道被持续排空」。
func crChildMain() {
	line := "frame= 12345 fps= 53 q=24.0 size=  999999kB time=00:21:15.03 bitrate=2900.0kbits/s dup=5 drop=0 speed=1.85x"
	n := 0
	for n < crFloodBytes {
		fmt.Fprintf(os.Stderr, "%s\r", line)
		n += len(line) + 1
	}
	fmt.Println("ALIVE")
	os.Stdout.Sync()
	// TestMain 里 return ⇒ 正常退出 0，不留孤儿
}

func startCRChild(t *testing.T) (*exec.Cmd, io.Reader, io.Reader) {
	t.Helper()
	cmd := exec.Command(os.Args[0], "-test.run=TestNoSuchCaseExists")
	cmd.Env = append(os.Environ(), "CLIP_TEST_CR_CHILD=1")
	// 独立进程组，超时后可整棵杀掉，不留孤儿
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("StdoutPipe: %v", err)
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		t.Fatalf("StderrPipe: %v", err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatalf("start child: %v", err)
	}
	return cmd, stdout, stderr
}

func killChild(cmd *exec.Cmd) {
	if cmd.Process != nil {
		syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	_ = cmd.Wait()
}

// firstLine 带超时地读子进程 stdout 首行；超时返回 ""
func firstLine(r io.Reader, d time.Duration) string {
	type res struct{ s string }
	done := make(chan res, 1)
	go func() {
		line, _ := bufio.NewReader(r).ReadString('\n')
		done <- res{strings.TrimSpace(line)}
	}()
	select {
	case v := <-done:
		return v.s
	case <-time.After(d):
		return ""
	}
}

// TestScannerDefaultWedgesCRChild 复刻旧读法：只认 \n、单行 64KB 上限，
// 抛错即退出、不再排空管道。断言这套读法会把子进程憋停在管道写满处。
func TestScannerDefaultWedgesCRChild(t *testing.T) {
	cmd, stdout, stderr := startCRChild(t)
	var wg sync.WaitGroup
	wg.Add(1)
	scannerErr := make(chan error, 1)
	go func() {
		defer wg.Done()
		scanner := bufio.NewScanner(stderr) // 生产旧写法：默认 ScanLines + 64KB
		for scanner.Scan() {
		}
		scannerErr <- scanner.Err()
	}()

	alive := firstLine(stdout, 5*time.Second)
	if alive == "ALIVE" {
		killChild(cmd)
		t.Skip("旧读法在当前平台未复现停摆（管道容量/bufio 上限与假设不符），本用例在此环境无判定力")
	}
	select {
	case err := <-scannerErr:
		if err == nil {
			t.Log("旧 scanner 正常结束但仍无 ALIVE，说明 stderr 被读尽——检查 crFloodBytes 是否够大")
		} else {
			t.Logf("旧 scanner 报错 = %v（生产里这个错误被静默丢弃，正是故障隐身 50 分钟的原因）", err)
		}
	case <-time.After(5 * time.Second):
		t.Log("旧 scanner 仍阻塞在读上——子进程已停摆（stdout 无 ALIVE）")
	}
	killChild(cmd)
}

// TestDrainEngineStreamKeepsCRChildAlive 生产实际读法：同一份输入必须让子进程活着写完。
func TestDrainEngineStreamKeepsCRChildAlive(t *testing.T) {
	cmd, stdout, stderr := startCRChild(t)
	var mu sync.Mutex
	got := 0
	go drainEngineStream(stderr, func(l string) {
		if strings.HasPrefix(l, "frame=") {
			mu.Lock()
			got++
			mu.Unlock()
		}
	})
	alive := firstLine(stdout, 15*time.Second)
	if alive != "ALIVE" {
		killChild(cmd)
		t.Fatalf("drainEngineStream 没能保持子进程存活：stdout=%q（期望 ALIVE，说明 stderr 管道又被堵死）", alive)
	}
	time.Sleep(300 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	// 256KB / (114B+\r) ≈ 2300 段：\r 必须被当成行终止符
	if got < 1500 {
		t.Fatalf("CR 未被当行终止符：只切出 %d 段（期望 >1500）", got)
	}
	killChild(cmd)
}

func TestDrainEngineStreamSplitsAndChunks(t *testing.T) {
	var got []string
	drainEngineStream(strings.NewReader("a\rb\nc\r\nddd"), func(l string) { got = append(got, l) })
	want := []string{"a", "b", "c", "ddd"}
	if len(got) != len(want) {
		t.Fatalf("段数不符：got=%v want=%v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("第 %d 段不符：got=%q want=%q", i, got[i], want[i])
		}
	}

	// 无终止符的超长流：按 maxEngineLine 切段继续排空，绝不中断
	chunks := 0
	drainEngineStream(strings.NewReader(strings.Repeat("x", maxEngineLine*2+10)), func(string) { chunks++ })
	if chunks != 3 {
		t.Fatalf("超长无换行流应切 3 段继续排空，实得 %d", chunks)
	}

	// NUL（进度流里的二进制噪音）丢弃但不切断排空
	nul := 0
	drainEngineStream(strings.NewReader("aa\x00bb\ncc"), func(string) { nul++ })
	if nul != 2 {
		t.Fatalf("NUL 应被丢弃且不断流，实得 %d 段", nul)
	}

	// nil 入参不 panic
	drainEngineStream(nil, func(string) {})
	drainEngineStream(strings.NewReader("x"), nil)
}

func TestIsFFmpegStats(t *testing.T) {
	cases := []struct {
		line string
		want bool
	}{
		{"frame= 1234 fps= 53 q=24.0 time=00:01:02.00 speed=1.8x", true},
		{"frame= 12345 fps= 53 size=9kB time=00:21:15.03 bitrate=2900.0kbits/s dup=5 drop=0 speed=1.85x", true},
		{"Traceback (most recent call last):", false},
		{"[libx264 @ 0x55] consecutive B-frames: 1.2% 0.0%", false},
		{"frame=0", false},
	}
	for _, c := range cases {
		if got := isFFmpegStats(c.line); got != c.want {
			t.Errorf("isFFmpegStats(%q)=%v want %v", c.line, got, c.want)
		}
	}
}
