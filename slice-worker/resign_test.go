package main

// F172 回归：重投任务沿用 Redis 消息里 2 小时前烤好的 presigned GET URL，
// 下载第一步就 HTTP 403（生产 1130 两例「下载素材失败: HTTP 403」二次死亡）。
//
// 这里用 httptest 同时扮演 MinIO（403/200/404）和后端重签端点，验证四件事：
//  1. 只有 403 才触发重签 + 重试一次（404/网络错不会白烧一次整片下载）；
//  2. 重签成功后用的是**新**地址，且 task 上的 URL 被原地写回（后续素材共享新签名）；
//  3. 重签没拿到新地址时，报的是原始 403 而不是把错误吞掉；
//  4. applyResignedSourceURLs 按下标对齐覆盖 badges/hooks，绝不重排
//     （hook_assignments 是按钩子下标引用钩子的，重排=成品配错钩子）。
//
// 跑法：go test -run 'TestResign|TestApplyResigned|TestPresignExpired' -v ./...

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// fakeBackend 模拟「后端重签端点 + MinIO 取数」两件事。
type fakeBackend struct {
	srv *httptest.Server

	// resignHandler 决定 /source-urls 怎么答
	resignBody    string
	resignStatus  int
	resignCalls   int
	downloadCalls map[string]int
}

func newFakeBackend(t *testing.T, resignBody string, resignStatus int) *fakeBackend {
	t.Helper()
	fb := &fakeBackend{
		resignBody:    resignBody,
		resignStatus:  resignStatus,
		downloadCalls: map[string]int{},
	}
	mux := http.NewServeMux()
	// 素材地址：路径里带 expired/403 的一律 403，带 gone 的 404，其余回 200 + 内容
	mux.HandleFunc("/obj/", func(w http.ResponseWriter, r *http.Request) {
		key := strings.TrimPrefix(r.URL.Path, "/obj/")
		fb.downloadCalls[key]++
		switch {
		case strings.HasPrefix(key, "expired"):
			w.WriteHeader(http.StatusForbidden)
			fmt.Fprint(w, "<Error><Code>AccessDenied</Code><Message>Request has expired</Message></Error>")
		case strings.HasPrefix(key, "gone"):
			w.WriteHeader(http.StatusNotFound)
		default:
			fmt.Fprintf(w, "CONTENT:%s", key)
		}
	})
	mux.HandleFunc("/api/slice-tasks/", func(w http.ResponseWriter, r *http.Request) {
		fb.resignCalls++
		if fb.resignStatus != 0 && fb.resignStatus != http.StatusOK {
			w.WriteHeader(fb.resignStatus)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, fb.resignBody)
	})
	fb.srv = httptest.NewServer(mux)
	t.Cleanup(fb.srv.Close)
	return fb
}

func (fb *fakeBackend) objURL(key string) string {
	return fb.srv.URL + "/obj/" + key
}

func (fb *fakeBackend) worker(t *testing.T) *Worker {
	t.Helper()
	return &Worker{
		config:   &Config{BackendURL: fb.srv.URL, NodeID: "test-node"},
		transfer: NewFileTransfer(),
	}
}

func mustTask(id string) *SliceTask {
	return &SliceTask{
		TaskID: id,
		Source: TaskSource{URL: "OLD"},
		Output: TaskOutput{CallbackToken: "tok-123"},
	}
}

func TestDownloadMaterial403TriggersResignAndRetry(t *testing.T) {
	fb := newFakeBackend(t, "", 0)
	// 重签后给出**可下载**的新地址
	fb.resignBody = fmt.Sprintf(`{"source":{"url":"%s"},"expires_seconds":7200}`,
		fb.objURL("fresh.mp4"))

	w := fb.worker(t)
	task := mustTask("t-403")
	task.Source.URL = fb.objURL("expired.mp4") // 过期签名

	dest := filepath.Join(t.TempDir(), "source.mp4")
	err := w.downloadMaterial(context.Background(), task, dest, "素材",
		func(tk *SliceTask) string { return tk.Source.URL })
	if err != nil {
		t.Fatalf("重签重试后应成功，实际: %v", err)
	}
	if fb.resignCalls != 1 {
		t.Fatalf("重签端点应被调用 1 次，实际 %d 次", fb.resignCalls)
	}
	if fb.downloadCalls["expired.mp4"] != 1 || fb.downloadCalls["fresh.mp4"] != 1 {
		t.Fatalf("下载次数分布不对: %v", fb.downloadCalls)
	}
	got, _ := os.ReadFile(dest)
	if string(got) != "CONTENT:fresh.mp4" {
		t.Fatalf("落盘内容应为新地址的内容，实际 %q", got)
	}
	if task.Source.URL != fb.objURL("fresh.mp4") {
		t.Fatalf("task.Source.URL 未原地更新: %s", task.Source.URL)
	}
}

func TestDownloadMaterial404DoesNotResign(t *testing.T) {
	fb := newFakeBackend(t, `{"source":{"url":"http://x/obj/whatever"}}`, 0)
	w := fb.worker(t)
	task := mustTask("t-404")
	task.Source.URL = fb.objURL("gone.mp4")

	dest := filepath.Join(t.TempDir(), "source.mp4")
	err := w.downloadMaterial(context.Background(), task, dest, "素材",
		func(tk *SliceTask) string { return tk.Source.URL })
	if err == nil {
		t.Fatal("404 应报错")
	}
	if fb.resignCalls != 0 {
		t.Fatalf("404 不该触发重签（对象不存在，重签也拿不到能用的地址），实际调了 %d 次", fb.resignCalls)
	}
	if !strings.Contains(err.Error(), "HTTP状态: 404") {
		t.Fatalf("错误信息应保留原始 404，实际: %v", err)
	}
}

func TestDownloadMaterialNoResignWhenSucceeds(t *testing.T) {
	fb := newFakeBackend(t, `{"source":{"url":"http://x/obj/never"}}`, 0)
	w := fb.worker(t)
	task := mustTask("t-ok")
	task.Source.URL = fb.objURL("ok.mp4")

	dest := filepath.Join(t.TempDir(), "source.mp4")
	if err := w.downloadMaterial(context.Background(), task, dest, "素材",
		func(tk *SliceTask) string { return tk.Source.URL }); err != nil {
		t.Fatalf("首次即成功不应报错: %v", err)
	}
	if fb.resignCalls != 0 {
		t.Fatalf("成功了还重签 = 白烧后端请求，实际调了 %d 次", fb.resignCalls)
	}
}

// 重签端点挂了 / 没给新地址时：必须把**原始 403** 抛回去，不能吞错误，
// 也不能因为「重签失败」就放弃重试后谎报成功。
func TestDownloadMaterialResignFailureKeepsOriginalError(t *testing.T) {
	cases := []struct {
		name   string
		id     string
		body   string
		status int
	}{
		{"后端500", "t-resign-500", "", http.StatusInternalServerError},
		{"后端给了空URL", "t-resign-empty", `{"source":{"url":""}}`, 0},
		{"后端给回同一个URL", "t-resign-same", "", 0}, // 下面按 case 填
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fb := newFakeBackend(t, tc.body, tc.status)
			w := fb.worker(t)
			task := mustTask(tc.id)
			task.Source.URL = fb.objURL("expired.mp4")
			if tc.name == "后端给回同一个URL" {
				// 重签拿回**同一个**地址（后端没换签名）→ 重试毫无意义，必须只下 1 次
				fb.resignBody = `{"source":{"url":"` + task.Source.URL + `"}}`
			}
			dest := filepath.Join(t.TempDir(), "source.mp4")
			err := w.downloadMaterial(context.Background(), task, dest, "素材",
				func(tk *SliceTask) string { return tk.Source.URL })
			if err == nil {
				t.Fatal("重签没救回来时必须报错")
			}
			if !strings.Contains(err.Error(), "403") {
				t.Fatalf("错误应是原始 403，实际: %v", err)
			}
			if fb.downloadCalls["expired.mp4"] != 1 {
				t.Fatalf("拿不到新地址却反复下载 = 白烧流量，实际下了 %d 次",
					fb.downloadCalls["expired.mp4"])
			}
		})
	}
}

// 空地址（后端压根没配这个素材）不该发起下载请求。
func TestDownloadMaterialEmptyURL(t *testing.T) {
	fb := newFakeBackend(t, `{}`, 0)
	w := fb.worker(t)
	task := mustTask("t-empty")
	task.Source.URL = ""
	err := w.downloadMaterial(context.Background(), task, filepath.Join(t.TempDir(), "x"), "素材",
		func(tk *SliceTask) string { return tk.Source.URL })
	if err == nil || !strings.Contains(err.Error(), "素材地址为空") {
		t.Fatalf("空地址应直接报「素材地址为空」，实际: %v", err)
	}
	if fb.resignCalls != 0 || len(fb.downloadCalls) != 0 {
		t.Fatalf("空地址不该发请求: resign=%d dl=%v", fb.resignCalls, fb.downloadCalls)
	}
}

func TestApplyResignedSourceURLsAlignsByIndex(t *testing.T) {
	var payload SourceURLsPayload
	raw := `{
	  "source":{"url":"N-SRC"},
	  "cover":{"url":"N-COVER"},
	  "outro":{"url":"N-OUTRO"},
	  "badges":[{"url":"N-B0"},{"url":"N-B1"}],
	  "hook":[{"url":"N-H0"},{"url":"N-H1"},{"url":"N-H2"}],
	  "expires_seconds":7200}`
	if err := json.Unmarshal([]byte(raw), &payload); err != nil {
		t.Fatalf("payload 解析失败（字段名与后端响应不一致）: %v", err)
	}

	task := mustTask("t-apply")
	task.Cover = CoverItem{URL: "OLD-COVER", Path: "/tmp/cover.jpg"}
	task.Outro = HookItem{URL: "OLD-OUTRO", Path: "/tmp/outro.mp4"}
	task.Badges = []BadgeItem{{URL: "OLD-B0", Position: "top-left", Path: "/tmp/b0.png"},
		{URL: "OLD-B1", Position: "bottom-right", Path: "/tmp/b1.png"}}
	task.Hooks = []HookItem{{URL: "OLD-H0", Path: "/tmp/h0.mp4"},
		{URL: "OLD-H1", Path: "/tmp/h1.mp4"}}

	n := applyResignedSourceURLs(task, &payload)

	// 源 + 封面 + 片尾 + 2 角标 + 2 钩子（第 3 个钩子本地没有，不计）
	if n != 7 {
		t.Fatalf("更新条数应为 7，实际 %d", n)
	}
	if task.Source.URL != "N-SRC" || task.Cover.URL != "N-COVER" || task.Outro.URL != "N-OUTRO" {
		t.Fatalf("单值 URL 未更新: %+v %+v %+v", task.Source, task.Cover, task.Outro)
	}
	// 下标对齐 + 顺序不变 + 非 URL 字段（Path/Position）不受影响
	if task.Badges[0].URL != "N-B0" || task.Badges[1].URL != "N-B1" {
		t.Fatalf("角标 URL 未按下标更新: %+v", task.Badges)
	}
	if task.Badges[0].Position != "top-left" || task.Badges[0].Path != "/tmp/b0.png" {
		t.Fatalf("角标非 URL 字段被改动: %+v", task.Badges[0])
	}
	if task.Hooks[0].URL != "N-H0" || task.Hooks[1].URL != "N-H1" {
		t.Fatalf("钩子 URL 未按下标更新（顺序即契约）: %+v", task.Hooks)
	}
	if task.Hooks[1].Path != "/tmp/h1.mp4" {
		t.Fatalf("钩子 Path 被改动: %+v", task.Hooks[1])
	}
}

// 后端对不存在的素材回 null/空串 → 保留旧值，绝不能把 URL 清空。
func TestApplyResignedSourceURLsKeepsOldWhenEmpty(t *testing.T) {
	var payload SourceURLsPayload
	if err := json.Unmarshal([]byte(`{"source":{"url":""},"cover":null,"hook":[{"url":""}],"badges":null}`), &payload); err != nil {
		t.Fatalf("解析失败: %v", err)
	}
	task := mustTask("t-empty-keep")
	task.Source.URL = "OLD-SRC"
	task.Cover = CoverItem{URL: "OLD-COVER"}
	task.Hooks = []HookItem{{URL: "OLD-H0"}}

	applyResignedSourceURLs(task, &payload)

	if task.Source.URL != "OLD-SRC" {
		t.Fatalf("空 URL 覆盖了旧值: %s", task.Source.URL)
	}
	if task.Cover.URL != "OLD-COVER" {
		t.Fatalf("cover=null 覆盖了旧值: %s", task.Cover.URL)
	}
	if task.Hooks[0].URL != "OLD-H0" {
		t.Fatalf("hook 空 URL 覆盖了旧值: %s", task.Hooks[0].URL)
	}
}

// 角标/钩子数量比后端少或多时只覆盖重叠部分（防下标越界 panic）。
func TestApplyResignedSourceURLsLengthMismatch(t *testing.T) {
	var payload SourceURLsPayload
	if err := json.Unmarshal([]byte(`{"source":{"url":"N"},"badges":[{"url":"N-B0"}],"hook":[{"url":"N-H0"},{"url":"N-H1"},{"url":"N-H2"}]}`), &payload); err != nil {
		t.Fatalf("解析失败: %v", err)
	}
	task := mustTask("t-mismatch")
	task.Badges = []BadgeItem{{URL: "OLD-B0"}, {URL: "OLD-B1"}, {URL: "OLD-B2"}}
	task.Hooks = []HookItem{{URL: "OLD-H0"}}

	applyResignedSourceURLs(task, &payload)

	if task.Badges[0].URL != "N-B0" || task.Badges[1].URL != "OLD-B1" || task.Badges[2].URL != "OLD-B2" {
		t.Fatalf("角标重叠覆盖不对: %+v", task.Badges)
	}
	if task.Hooks[0].URL != "N-H0" {
		t.Fatalf("钩子覆盖不对: %+v", task.Hooks)
	}
}

func TestPresignExpiredOnlyMatches403(t *testing.T) {
	if !presignExpired(&downloadHTTPError{Status: http.StatusForbidden}) {
		t.Fatal("403 必须判为预签名过期")
	}
	for _, st := range []int{http.StatusNotFound, http.StatusInternalServerError, http.StatusRequestTimeout, http.StatusUnauthorized} {
		if presignExpired(&downloadHTTPError{Status: st}) {
			t.Fatalf("%d 不该触发重签", st)
		}
	}
	if presignExpired(errors.New("下载请求失败: dial tcp")) {
		t.Fatal("普通网络错误不该判为预签名过期")
	}
	// 被 fmt.Errorf("%w") 包过一层也要认（DownloadFile 的调用方都会包）
	if !presignExpired(fmt.Errorf("下载素材失败: %w", &downloadHTTPError{Status: 403})) {
		t.Fatal("wrapped 403 也应识别")
	}
}

// DownloadFile 的错误文案必须与改造前逐字一致（下游 handleTaskError/前端展示按它匹配）。
func TestDownloadFileErrorTextUnchanged(t *testing.T) {
	fb := newFakeBackend(t, `{}`, 0)
	w := fb.worker(t)
	err := w.transfer.DownloadFile(context.Background(), fb.objURL("expired.mp4"),
		filepath.Join(t.TempDir(), "a.mp4"), "t-x")
	if err == nil {
		t.Fatal("403 必须报错")
	}
	if err.Error() != "下载失败，HTTP状态: 403" {
		t.Fatalf("错误文案变了: %q", err.Error())
	}
	var he *downloadHTTPError
	if !errors.As(err, &he) || he.Status != 403 {
		t.Fatalf("错误未携带状态码，presignExpired 会失效: %#v", err)
	}
}
