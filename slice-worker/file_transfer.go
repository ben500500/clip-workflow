package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// FileTransfer 文件传输管理
type FileTransfer struct {
	client     *http.Client
	onProgress func(taskID string, fileName string, downloaded, total int64)
}

// NewFileTransfer 创建文件传输管理器
func NewFileTransfer() *FileTransfer {
	return &FileTransfer{
		client: &http.Client{
			Timeout: 30 * time.Minute, // 大文件需要较长超时
		},
	}
}

// SetProgressCallback 设置进度回调
func (ft *FileTransfer) SetProgressCallback(cb func(taskID string, fileName string, downloaded, total int64)) {
	ft.onProgress = cb
}

// DownloadFile 下载文件（带进度回调与取消支持）
func (ft *FileTransfer) DownloadFile(ctx context.Context, url, destPath, taskID string) error {
	// 创建目标目录
	if err := os.MkdirAll(filepath.Dir(destPath), 0755); err != nil {
		return fmt.Errorf("创建目录失败: %w", err)
	}

	// 发起请求（支持 context 取消）
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return fmt.Errorf("创建下载请求失败: %w", err)
	}

	resp, err := ft.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return fmt.Errorf("下载已取消: %w", ctx.Err())
		}
		return fmt.Errorf("下载请求失败: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return &downloadHTTPError{Status: resp.StatusCode}
	}

	// 创建目标文件
	out, err := os.Create(destPath)
	if err != nil {
		return fmt.Errorf("创建文件失败: %w", err)
	}
	defer out.Close()

	// 带进度的拷贝
	total := resp.ContentLength
	var downloaded int64
	buf := make([]byte, 32*1024) // 32KB buffer

	for {
		select {
		case <-ctx.Done():
			return fmt.Errorf("下载已取消: %w", ctx.Err())
		default:
		}

		n, readErr := resp.Body.Read(buf)
		if n > 0 {
			if _, writeErr := out.Write(buf[:n]); writeErr != nil {
				return fmt.Errorf("写入文件失败: %w", writeErr)
			}
			downloaded += int64(n)

			// 进度回调
			if ft.onProgress != nil {
				fileName := filepath.Base(destPath)
				ft.onProgress(taskID, fileName, downloaded, total)
			}
		}
		if readErr != nil {
			if readErr == io.EOF {
				break
			}
			return fmt.Errorf("读取数据失败: %w", readErr)
		}
	}

	return nil
}

// UploadFile 上传文件（PUT方式，用于MinIO Presigned URL）
func (ft *FileTransfer) UploadFile(ctx context.Context, filePath, uploadURL, taskID string) error {
	// 打开文件
	file, err := os.Open(filePath)
	if err != nil {
		return fmt.Errorf("打开文件失败: %w", err)
	}
	defer file.Close()

	// 获取文件大小
	stat, err := file.Stat()
	if err != nil {
		return fmt.Errorf("获取文件信息失败: %w", err)
	}

	// 创建请求
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, uploadURL, file)
	if err != nil {
		return fmt.Errorf("创建请求失败: %w", err)
	}
	req.ContentLength = stat.Size()
	req.Header.Set("Content-Type", "video/mp4")

	// 发起请求
	resp, err := ft.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return fmt.Errorf("上传已取消: %w", ctx.Err())
		}
		return fmt.Errorf("上传请求失败: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		body, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("上传失败，HTTP状态: %d, 响应: %s", resp.StatusCode, string(body))
	}

	return nil
}

// UploadFileWithProgress 带进度回调的上传
func (ft *FileTransfer) UploadFileWithProgress(ctx context.Context, filePath, uploadURL, taskID string) error {
	// 打开文件
	file, err := os.Open(filePath)
	if err != nil {
		return fmt.Errorf("打开文件失败: %w", err)
	}
	defer file.Close()

	stat, err := file.Stat()
	if err != nil {
		return fmt.Errorf("获取文件信息失败: %w", err)
	}

	// 包装Reader带进度
	reader := &progressReader{
		reader:   file,
		total:    stat.Size(),
		taskID:   taskID,
		fileName: filepath.Base(filePath),
		callback: ft.onProgress,
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPut, uploadURL, reader)
	if err != nil {
		return fmt.Errorf("创建请求失败: %w", err)
	}
	req.ContentLength = stat.Size()
	req.Header.Set("Content-Type", "video/mp4")

	resp, err := ft.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return fmt.Errorf("上传已取消: %w", ctx.Err())
		}
		return fmt.Errorf("上传请求失败: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		body, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("上传失败，HTTP状态: %d, 响应: %s", resp.StatusCode, string(body))
	}

	return nil
}

// downloadHTTPError 携带 HTTP 状态码的下载错误。
//
// 为什么要带状态码而不是只拼字符串：F172 需要区分「预签名过期（403）」和
// 「网络断了 / 文件不存在」——只有 403 值得向后端重签一次再重试，其余错误
// 重签也拿不到能用的地址，重试只会白烧一次整片下载。
// Error() 的文案与改造前逐字一致，不改已有日志/错误信息口径。
type downloadHTTPError struct {
	Status int
}

func (e *downloadHTTPError) Error() string {
	return fmt.Sprintf("下载失败，HTTP状态: %d", e.Status)
}

// presignExpired 是否为「presigned URL 过期/签名失效」——MinIO 对这两种情况
// 都回 403（AccessDenied / "Request has expired"），404 是真没有这个对象。
func presignExpired(err error) bool {
	var he *downloadHTTPError
	if errors.As(err, &he) {
		return he.Status == http.StatusForbidden
	}
	return false
}

// SourceURLsPayload 后端 GET /api/slice-tasks/{id}/source-urls 的响应，
// 形状刻意与投递 payload 的素材子结构一致（见后端该端点的 docstring）。
type SourceURLsPayload struct {
	Source struct {
		URL string `json:"url"`
	} `json:"source"`
	Cover *struct {
		URL string `json:"url"`
	} `json:"cover"`
	Hook []struct {
		URL string `json:"url"`
	} `json:"hook"`
	Outro *struct {
		URL string `json:"url"`
	} `json:"outro"`
	Badges []struct {
		URL string `json:"url"`
	} `json:"badges"`
	ExpiresSeconds int `json:"expires_seconds"`
}

// RefreshSourceURLs 向后端按任务行重新签发一组素材 presigned GET URL（F172）。
//
// 背景：投递时烤进 Redis 消息的 URL 有效期只有 2 小时；任务被看门狗判卡死后
// requeueStuckTask 沿用**同一份 task JSON** 重投，节点重新认领时源 URL 已过期，
// 下载第一步就 403 二次死亡（1130 两例，历史 403 全是它）。回调 Token 的 TTL 是
// 86400 秒且非一次性，所以只有 URL 需要重签。
func (ft *FileTransfer) RefreshSourceURLs(ctx context.Context, backendURL, taskID, token string) (*SourceURLsPayload, error) {
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodGet,
		fmt.Sprintf("%s/api/slice-tasks/%s/source-urls", strings.TrimRight(backendURL, "/"), taskID),
		nil,
	)
	if err != nil {
		return nil, fmt.Errorf("创建素材URL重签请求失败: %w", err)
	}
	if token != "" {
		req.Header.Set("X-Worker-Token", token)
	}

	resp, err := ft.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, fmt.Errorf("重签已取消: %w", ctx.Err())
		}
		return nil, fmt.Errorf("重签请求失败: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		return nil, fmt.Errorf("重签素材URL失败，HTTP状态: %d: %s", resp.StatusCode, truncateForLog(body))
	}

	var data SourceURLsPayload
	if err := json.NewDecoder(resp.Body).Decode(&data); err != nil {
		return nil, fmt.Errorf("解析素材URL重签响应失败: %w", err)
	}
	return &data, nil
}

// truncateForLog 响应体只取前 200 字节进日志，避免把整段 HTML 错误页灌进心跳。
func truncateForLog(b []byte) string {
	const max = 200
	if len(b) > max {
		return string(b[:max]) + "…"
	}
	return string(b)
}

// uploadURLResponse 后端申请上传 URL 的响应
type uploadURLResponse struct {
	UploadURL string `json:"upload_url"`
	FileKey   string `json:"file_key"`
}

// GetUploadURL 向后端申请输出文件的上传 URL。
//
// 修复"单 URL 拼文件名导致 MinIO 签名失效"问题：
// 每个输出文件都通过后端生成精确绑定 object key 的 presigned PUT URL。
func (ft *FileTransfer) GetUploadURL(ctx context.Context, backendURL, taskID, fileName, token string) (string, string, error) {
	// file_name 可能是中文剧集名（如 扫地出门三胎宝妈是千金_0818_001.mp4），
	// 直接拼进 query 会因未 URL 编码导致后端 400 Invalid HTTP request，必须转义。
	query := url.Values{"file_name": {filepath.Base(fileName)}}.Encode()
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodGet,
		fmt.Sprintf("%s/api/slice-tasks/%s/upload-url?%s", backendURL, taskID, query),
		nil,
	)
	if err != nil {
		return "", "", fmt.Errorf("创建上传URL请求失败: %w", err)
	}
	if token != "" {
		req.Header.Set("X-Worker-Token", token)
	}

	resp, err := ft.client.Do(req)
	if err != nil {
		return "", "", fmt.Errorf("申请上传URL失败: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		return "", "", fmt.Errorf("申请上传URL失败，HTTP状态: %d: %s", resp.StatusCode, string(body))
	}

	var data uploadURLResponse
	if err := json.NewDecoder(resp.Body).Decode(&data); err != nil {
		return "", "", fmt.Errorf("解析上传URL响应失败: %w", err)
	}
	if data.UploadURL == "" {
		return "", "", fmt.Errorf("上传URL为空")
	}

	return data.UploadURL, data.FileKey, nil
}

// progressReader 带进度的Reader
type progressReader struct {
	reader   io.Reader
	total    int64
	read     int64
	taskID   string
	fileName string
	callback func(taskID string, fileName string, downloaded, total int64)
}

func (pr *progressReader) Read(p []byte) (n int, err error) {
	n, err = pr.reader.Read(p)
	pr.read += int64(n)
	if pr.callback != nil {
		pr.callback(pr.taskID, pr.fileName, pr.read, pr.total)
	}
	return
}
