import React, { useCallback, useEffect, useRef, useState } from 'react';
import { OutputGuide } from './PanelGuides';
import type { OwnerView } from '../../hooks/useOwnerView';
import { downloadFilesSequentially } from '../../utils/batchDownload';
import {
  Button,
  Checkbox,
  Empty,
  Modal,
  Pagination,
  Popconfirm,
  Segmented,
  Select,
  Space,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import {
  CloseCircleOutlined,
  DownOutlined,
  DownloadOutlined,
  LoadingOutlined,
  PlayCircleOutlined,
  QuestionCircleOutlined,
  ReloadOutlined,
  RightOutlined,
  ScissorOutlined,
  SyncOutlined,
} from '@ant-design/icons';
import {
  assetApi,
  type AssetBatch,
  type AssetInflightResult,
  type AssetOutput,
  type AssetOutputGroup,
  type AssetOutputsAwaiting,
} from '../../api/assets';
import OutputComposeModal from './OutputComposeModal';
import { boardStatusText } from './AssetBits';
import { formatDateTime, parseServerTime } from '../../utils/format';

const { Text } = Typography;

const PAGE_SIZE = 60;

const KIND_OPTIONS = [
  { value: 'doubao_raw', label: '豆包成片' },
  { value: 'composed', label: '拼接成片' },
  { value: 'package', label: '交付包' },
  { value: 'copy', label: '文案文件' },
];

const QC_LABELS: Record<string, { color: string; text: string }> = {
  passed: { color: 'green', text: '验收过' },
  warn: { color: 'orange', text: '有提醒' },
  failed: { color: 'red', text: '不合格' },
};

function fmtSize(n: number | null): string {
  if (!n) return '';
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)}M`;
  return `${Math.round(n / 1024)}K`;
}

function fmtDuration(n: number | null): string {
  if (n == null) return '';
  return `${n.toFixed(1)}s`;
}

const qcOf = (s: string | null) => (s ? QC_LABELS[s] : undefined);

/**
 * 组内成片墙（两级视图第二级）：一个素材/批次的片子，勾选下载、预览、翻页都在这一层。
 * 勾选集是组件自己的：收起即卸载、勾选清空（列表层不做跨组汇总，挑片子就在一组里挑）。
 */
const OutputGrid: React.FC<{
  assetId?: string;
  batchId?: string;
  kind?: string;
  qc?: string;
  owner?: 'me' | 'all';
  /** 批 AA：按投产人点名筛（与组层/在途同一口径） */
  ownerId?: string;
  active?: boolean;
  reloadToken?: number;
  /** P1：勾选上报到跨组篮子（output_id, checked) */
  onBasketChange?: (outputId: string, checked: boolean) => void;
}> = ({ assetId, batchId, kind, qc, owner, ownerId, active = true, reloadToken, onBasketChange }) => {
  const [items, setItems] = useState<AssetOutput[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [downloading, setDownloading] = useState(false);
  const [downProgress, setDownProgress] = useState('');
  const [preview, setPreview] = useState<{ output: AssetOutput; url: string } | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);

  const fetchList = useCallback(
    async (p: number = 1) => {
      setLoading(true);
      try {
        const res = await assetApi.listOutputs({
          asset_id: assetId,
          batch_id: batchId,
          kind,
          qc_status: qc || undefined,
          owner,
          owner_id: ownerId || undefined,
          limit: PAGE_SIZE,
          offset: (p - 1) * PAGE_SIZE,
        });
        setItems(res.items || []);
        setTotal(res.total || 0);
        setPage(p);
      } catch (e) {
        message.error((e as Error).message || '加载成片失败');
      } finally {
        setLoading(false);
      }
    },
    [assetId, batchId, kind, qc, owner, ownerId],
  );

  // A′ UX：页签切回来自动刷新（网格跟着组层一起）
  const wasActiveG = React.useRef(active);
  useEffect(() => {
    if (active && !wasActiveG.current) fetchList(page);
    wasActiveG.current = active;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  useEffect(() => {
    fetchList(1);
  }, [fetchList]);

  useEffect(() => {
    if (reloadToken) fetchList(page);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadToken]);

  const [composeOpen, setComposeOpen] = useState(false);
  const pickedItems = items.filter((i) => picked.has(i.id));
  // 墙口「转去拼接」（主前端口径 2026-11-28/29）：勾 1~2 条成片 → 拼接弹窗里再加一段
  // → POST /assets/concat {segments}。素材栈另有「复制为钩子跳详情页」改版（11-29 20:08
  // efd8cdf），两套墙口待 Issue #103 裁决，此处先保主站已在跑的弹窗拼接（配 479 行
  // OutputComposeModal 的 initialOutputs 入参）。

  const openPreview = async (o: AssetOutput) => {
    setPreviewLoading(true);
    try {
      const res = await assetApi.previewOutput(o.id);
      setPreview({ output: o, url: res.url });
    } catch (e) {
      message.error((e as Error).message || '拿播放地址失败');
    } finally {
      setPreviewLoading(false);
    }
  };

  /** 多选下载：fetch+blob 受控单飞（2026-11-24）：连发直链会被浏览器下载管理器
   * 并发上限吞掉（慢速时后面的进不了下载列表），改逐个 fetch 带进度与重试；
   * 每条仍走 /download 口落账。 */
  const downloadPicked = async () => {
    if (!pickedItems.length || downloading) return;
    setDownloading(true);
    const failed: string[] = [];
    try {
      const files: { url: string; file_name: string }[] = [];
      for (let i = 0; i < pickedItems.length; i++) {
        const o = pickedItems[i];
        setDownProgress(`(${i + 1}/${pickedItems.length}) 取直链 ${o.file_name || o.id.slice(0, 8)}`);
        try {
          const res = await assetApi.downloadOutput(o.id);
          files.push({ url: res.url, file_name: res.file_name || '' });
        } catch (e) {
          failed.push(o.file_name || o.id.slice(0, 8));
          message.warning(`${o.file_name || o.id.slice(0, 8)}：${(e as Error).message || '获取下载链接失败'}`);
        }
      }
      const { ok, failed: dlFailed } = await downloadFilesSequentially(files, {
        onProgress: (p) => setDownProgress(`(${p.done}/${p.total}，${p.pct}%) ${p.name}`),
      });
      failed.push(...dlFailed.map((f) => f.name));
      if (ok.length) message.success(`已下载 ${ok.length} 条，浏览器右上角下载列表里看进度`);
      if (failed.length) message.warning(`${failed.length} 条没下成：${failed.slice(0, 3).join('、')}`);
      fetchList(page);
    } finally {
      setDownloading(false);
      setDownProgress('');
    }
  };

  return (
    <div style={{ padding: '4px 0 8px 8px' }}>
      <Space size={8} wrap style={{ marginBottom: 8 }}>
        <Button
          type="primary"
          size="small"
          icon={<DownloadOutlined />}
          disabled={!pickedItems.length}
          loading={downloading}
          onClick={downloadPicked}
        >
          {downloading ? `下载中${downProgress}` : `下载勾选的 ${pickedItems.length} 条`}
        </Button>
        {/* 墙口「转去拼接」（主前端 2026-11-28）：勾 1~2 条成片（顺序＝勾选顺序）→ 弹窗里可再加一段（总 2~3）。
            交付包/文案文件不是视频，勾了就置灰说人话；拼是 0 元本机 ffmpeg，不占号池不进预算。 */}
        <Tooltip title={(() => {
          if (!pickedItems.length) return '先勾选要拼的成片（1~2 条，先勾的排前面）';
          if (pickedItems.some((o) => o.kind === 'package' || o.kind === 'copy')) return '勾选里有交付包/文案文件，它们不是视频，拼不了';
          if (pickedItems.length > 2) return '这里最多带 2 条进弹窗（弹窗里总共可拼 3 段），先去掉几条';
          return '把勾选的成片作为前几段去拼接';
        })()}>
          <Button
            size="small"
            icon={<ScissorOutlined />}
            disabled={
              !pickedItems.length
              || pickedItems.length > 2
              || pickedItems.some((o) => o.kind === 'package' || o.kind === 'copy')
            }
            onClick={() => setComposeOpen(true)}
          >
            转去拼接 ({pickedItems.length})
          </Button>
        </Tooltip>
        <Button size="small" disabled={!items.length} onClick={() => setPicked(new Set(items.map((i) => i.id)))}>
          本页全选
        </Button>
        <Button size="small" disabled={!picked.size} onClick={() => setPicked(new Set())}>
          清空
        </Button>
        {/* 批 Y（11-25「成片墙没有删除功能」）：勾选即能连台账带桶里的文件一起删。
            不设引用拦截（后端同口径）：这里删的是片子本身，生产单的账不受影响。 */}
        <Popconfirm
          title={`删掉勾选的 ${pickedItems.length} 条成片？`}
          description="台账行和桶里的视频文件一起删，删了找不回（误删只能靠数据库备份）。"
          okText="彻底删除"
          okButtonProps={{ danger: true }}
          cancelText="先不删"
          onConfirm={async () => {
            const ids = pickedItems.map((o) => o.id);
            if (!ids.length) return;
            try {
              const res = await assetApi.deleteOutputs(ids, '成片墙清理');
              ids.forEach((id) => onBasketChange?.(id, false));
              setPicked(new Set());
              if (res.files_failed.length) {
                message.warning(`已删 ${res.deleted} 条，其中 ${res.files_failed.length} 条桶文件没删净（台账已清，不拦）`);
              } else {
                message.success(`已删 ${res.deleted} 条，文件连台账一起清掉`);
              }
              fetchList(page);
            } catch (e) {
              message.error((e as Error).message || '删除失败');
            }
          }}
        >
          <Button size="small" danger disabled={!pickedItems.length}>
            删除勾选的 {pickedItems.length} 条
          </Button>
        </Popconfirm>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {loading ? '加载中…' : `共 ${total} 条`}
        </Text>
      </Space>

      {!loading && !items.length ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={qc ? '这个验收条件下没有成片，清掉验收筛选试试。' : '这一组还没有成片。'}
        />
      ) : (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fill, minmax(168px, 1fr))',
            gap: 12,
          }}
        >
          {items.map((o) => {
            const q = qcOf(o.qc_status);
            return (
              <div
                key={o.id}
                style={{ border: '1px solid #f0f0f0', borderRadius: 8, overflow: 'hidden', background: '#fff' }}
              >
                <div style={{ position: 'relative', paddingTop: '133%', background: '#fafafa' }} onClick={() => openPreview(o)} role="button">
                  {o.thumb_url ? (
                    <img
                      src={o.thumb_url}
                      alt={o.file_name || ''}
                      style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover', cursor: 'pointer' }}
                      onError={(e) => {
                        (e.target as HTMLImageElement).style.display = 'none';
                      }}
                    />
                  ) : (
                    <div
                      style={{
                        position: 'absolute',
                        inset: 0,
                        display: 'flex',
                        flexDirection: 'column',
                        alignItems: 'center',
                        justifyContent: 'center',
                        color: '#bbb',
                        fontSize: 12,
                        gap: 4,
                      }}
                    >
                      <PlayCircleOutlined style={{ fontSize: 22 }} />
                      没有预览图
                    </div>
                  )}
                  <div
                    style={{
                      position: 'absolute',
                      right: 6,
                      bottom: 6,
                      background: 'rgba(0,0,0,0.55)',
                      color: '#fff',
                      fontSize: 12,
                      borderRadius: 4,
                      padding: '1px 6px',
                    }}
                  >
                    {fmtDuration(o.duration) || '—'}
                  </div>
                  <Checkbox
                    checked={picked.has(o.id)}
                    onClick={(e) => e.stopPropagation()}
                    onChange={(e) => {
                      setPicked((prev) => {
                        const next = new Set(prev);
                        if (e.target.checked) next.add(o.id);
                        else next.delete(o.id);
                        return next;
                      });
                      // P1：勾选同步到跨组篮子（收起不清——跨组挑片）
                      onBasketChange?.(o.id, e.target.checked);
                    }}
                    style={{ position: 'absolute', left: 6, top: 6 }}
                  />
                </div>
                <div style={{ padding: '6px 8px 8px' }}>
                  <div style={{ marginBottom: 2 }}>
                    <Text strong style={{ fontSize: 12 }} ellipsis>
                      {o.asset_code || o.asset_id.slice(0, 8)}
                      {o.hook_code ? `｜${o.hook_code}` : ''}
                      {o.owner_name ? `｜投：${o.owner_name}` : o.production_id ? '' : '｜公共'}
                    </Text>
                  </div>
                  <Space size={4} wrap>
                    {q ? (
                      <Tooltip title={o.qc_note || undefined}>
                        <Tag color={q.color} style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>
                          {q.text}
                        </Tag>
                      </Tooltip>
                    ) : (
                      <Tag style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>未验</Tag>
                    )}
                    {o.downloaded_at && (
                      <Tooltip title={`素材库内下载于 ${formatDateTime(o.downloaded_at)}`}>
                        <Tag color="blue" style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>
                          已下载
                        </Tag>
                      </Tooltip>
                    )}
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      {[fmtSize(o.file_size), o.resolution].filter(Boolean).join(' · ')}
                    </Text>
                  </Space>
                  {/* 需求三 S4 读侧：组合导出拼出来的那条，卡片上要答得出「哪支钩子×哪条正片、叠了什么」。
                      `compose` 只有矩阵产物才写（手工拼接／回收自动拼是 null），所以 null 时这行整行不出现——
                      摆一个「叠了个空」会被当成 bug 报。0 元是口径要求，别在这里出现花费字样。 */}
                  {o.compose && (
                    <Tooltip
                      title={(
                        <span style={{ fontSize: 12 }}>
                          {o.compose.hook_code ? `钩子 ${o.compose.hook_code} × ` : '钩子 × '}
                          {o.compose.material || '正片（已不在库）'}
                          {o.compose.tail ? ` ＋ 片尾 ${o.compose.tail}` : ''}
                          {'｜'}
                          {o.compose.order === 'material_first' ? '正片在前' : '钩子在前'}
                          {'｜'}
                          叠了：{o.compose.overlay_summary}
                          {o.compose.preset_name ? `（预设「${o.compose.preset_name}」）` : ''}
                          {'｜纯本机拼接 0 元'}
                        </span>
                      )}
                    >
                      <div
                        style={{
                          marginTop: 2, fontSize: 11, color: '#8c8c8c', cursor: 'help',
                          whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
                        }}
                      >
                        组合出片·{o.compose.overlay_summary}
                      </div>
                    </Tooltip>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {total > PAGE_SIZE && (
        <Pagination
          current={page}
          pageSize={PAGE_SIZE}
          total={total}
          showSizeChanger={false}
          onChange={(p) => fetchList(p)}
          style={{ marginTop: 12 }}
        />
      )}

      <Modal
        open={!!preview}
        title={
          preview
            ? `${preview.output.file_name || preview.output.id.slice(0, 8)}${preview.output.hook_code ? `（${preview.output.hook_code}）` : ''}`
            : ''
        }
        width={560}
        footer={
          preview && (
            <Space>
              <Button
                type="primary"
                icon={<DownloadOutlined />}
                onClick={async () => {
                  try {
                    const res = await assetApi.downloadOutput(preview.output.id);
                    const a = document.createElement('a');
                    a.href = res.url;
                    a.download = res.file_name || '';
                    document.body.appendChild(a);
                    a.click();
                    a.remove();
                    message.success('已发起下载');
                  } catch (e) {
                    message.error((e as Error).message || '下载失败');
                  }
                }}
              >
                下载这条
              </Button>
              <Popconfirm
                title="删掉这条成片？"
                description="台账行和桶里的视频文件一起删，删了找不回。"
                okText="彻底删除"
                okButtonProps={{ danger: true }}
                cancelText="先不删"
                onConfirm={async () => {
                  const id = preview.output.id;
                  try {
                    const res = await assetApi.deleteOutputs([id], '成片墙单条清理');
                    onBasketChange?.(id, false);
                    setPreview(null);
                    message.success(res.files_failed.length ? '台账已删，桶文件没删净（不拦）' : '已删，文件连台账一起清掉');
                    fetchList(page);
                  } catch (e) {
                    message.error((e as Error).message || '删除失败');
                  }
                }}
              >
                <Button danger>删除这条</Button>
              </Popconfirm>
              <Button onClick={() => setPreview(null)}>关闭</Button>
            </Space>
          )
        }
        onCancel={() => setPreview(null)}
        destroyOnHidden
      >
        {preview && (
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            {preview.output.qc_status === 'failed' && (
              <Tag color="red">验收不合格：{preview.output.qc_note || '见验收记录'}——下载口会拦，先看清为什么废</Tag>
            )}
            <video src={preview.url} controls autoPlay style={{ width: '100%', maxHeight: 480, background: '#000' }} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {[fmtDuration(preview.output.duration), fmtSize(preview.output.file_size), preview.output.resolution]
                .filter(Boolean)
                .join(' · ')}
            </Text>
          </Space>
        )}
      </Modal>

      {/* 墙口拼接弹窗（主前端 2026-11-28）：勾选状态在本组件——初始段＝勾选的成片
          （顺序＝勾选顺序）；拼完关窗刷本组列表并清空勾选。 */}
      <OutputComposeModal
        open={composeOpen}
        initialOutputs={pickedItems}
        onClose={() => setComposeOpen(false)}
        onDone={() => {
          setComposeOpen(false);
          setPicked(new Set());
          fetchList(page);
        }}
      />
    </div>
  );
};

/**
 * 投出去、豆包还没回片的占位条（批 V 需求②，2026-11-25 用户口径）：
 * 「投了豆包之后，在豆包返回之前，看成片的地方最好也能把这个任务先显示出来，
 *  并标注一个状态（比如"豆包正在生成中"），要不然不知道目前是什么情况。」
 *
 * 为什么摆在**组清单上方**而不是塞进某组的网格里：
 * - 占位不是产物，没有 `asset_outputs` 行。混进 `OutputGrid` 会把 `total`/翻页
 *   的口径搞脏（分页是按产物数算的），也会让「勾选下载」点到一条不存在的片子。
 * - 一线问的是「我今天投的到底在不在跑」，这是一个跨组的全局问题，天然属于墙顶。
 * - 数据走 `/assets/outputs/inflight`（只查本库生产单行，不 presign、不打企微后台），
 *   所以敢 20 秒自刷一轮；在途清零就停轮，不会空转。
 *
 * 三个刻意不与墙同步的地方：`kind`／`qc` 两个筛选**不作用于**占位（它们说的是
 * 「成片怎么摆」，与「有没有在跑」无关，掺进来只会让人更看不懂）；`owner`／批次
 * 则**必须**跟墙同一口径，否则「只看这批」会串批。
 */
const InflightStrip: React.FC<{
  owner?: 'me' | 'all';
  /** 批 AA：墙选了「上传人」点名时在途卡同口径收窄，不串人 */
  ownerId?: string;
  batchId?: string;
  active?: boolean;
  reloadToken?: number;
  canCancel?: boolean;
  canCancelOthers?: boolean;
  currentUserId?: string | null;
  includeCreating?: boolean;
  onGoToProduction?: () => void;
}> = ({
  owner,
  ownerId,
  batchId,
  active = true,
  reloadToken,
  canCancel = false,
  canCancelOthers = true,
  currentUserId,
  includeCreating = false,
  onGoToProduction,
}) => {
  const [data, setData] = useState<AssetInflightResult | null>(null);
  const [stale, setStale] = useState(false);
  const [showOlderFailed, setShowOlderFailed] = useState(false);
  // 删单成功后就地移除；ref 同时挡住删单前发出的旧 GET 回写，避免刷新失败或竞态把卡复活。
  const removedRef = useRef<Set<string>>(new Set());
  const requestRef = useRef(0);

  const fetchInflight = useCallback(async () => {
    const requestId = ++requestRef.current;
    try {
      const res = await assetApi.listInflightOutputs({
        owner,
        owner_id: ownerId || undefined,
        batch_id: batchId,
        include_creating: includeCreating || undefined,
        include_older_failed: showOlderFailed || undefined,
      });
      if (requestId !== requestRef.current) return;
      const hidden = res.items.filter((i) => removedRef.current.has(i.production_id));
      const hiddenFailed = hidden.filter((i) => i.bucket === 'failed').length;
      const hiddenGenerating = hidden.length - hiddenFailed;
      setData({
        ...res,
        items: res.items.filter((i) => !removedRef.current.has(i.production_id)),
        inflight_total: Math.max(0, res.inflight_total - hiddenGenerating),
        failed_total: Math.max(0, res.failed_total - hiddenFailed),
      });
      setStale(false);
    } catch {
      // 占位条拿不到**不算错**：墙上的成片是真读到了。只把这条标成「没查到」，
      // 别 toast——它在 20 秒轮里，失败刷屏比不显示更糟。
      if (requestId === requestRef.current) setStale(true);
    }
  }, [owner, ownerId, batchId, includeCreating, showOlderFailed]);

  const removeCard = useCallback((productionId: string) => {
    removedRef.current.add(productionId);
    setData((prev) => {
      if (!prev) return prev;
      const removed = prev.items.find((i) => i.production_id === productionId);
      const failedDelta = removed?.bucket === 'failed' ? 1 : 0;
      return {
        ...prev,
        items: prev.items.filter((i) => i.production_id !== productionId),
        inflight_total: Math.max(0, prev.inflight_total - (removed && !failedDelta ? 1 : 0)),
        failed_total: Math.max(0, prev.failed_total - failedDelta),
      };
    });
    void fetchInflight();
  }, [fetchInflight]);

  useEffect(() => {
    if (active) fetchInflight();
  }, [active, fetchInflight]);

  // 投板任务落定后外层会 bump reloadToken（跟网格同一把钥匙），占位条跟着立刻重查——
  // 不然「刚投完那一下」要等到 8 秒横幅或下次切页签才看得见。
  useEffect(() => {
    if (reloadToken) fetchInflight();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadToken]);

  // 自刷：投板刚受理时空窗先用 2 秒补查一分钟，避免异步任务尚未 queued 时永久停在空列表；
  // 之后有在途单继续 20 秒轮询，全终态且无新投板则停止。只查本地生产单，不打企微后台。
  const shown = data?.items.length ?? 0;
  const recentDispatchAt = useRef(reloadToken ? Date.now() : 0);
  const lastReloadToken = useRef(reloadToken);
  useEffect(() => {
    if (reloadToken !== lastReloadToken.current) {
      lastReloadToken.current = reloadToken;
      recentDispatchAt.current = Date.now();
    }
  }, [reloadToken]);
  useEffect(() => {
    if (!active) return undefined;
    if (!shown && Date.now() - recentDispatchAt.current >= 60000) return undefined;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (!shown && Date.now() - recentDispatchAt.current >= 60000) return;
      if (!document.hidden) await fetchInflight();
      if (stopped) return;
      const delay = Date.now() - recentDispatchAt.current < 60000 ? 2000 : 20000;
      timer = setTimeout(poll, delay);
    };
    timer = setTimeout(poll, Date.now() - recentDispatchAt.current < 60000 ? 1000 : 20000);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [active, shown, fetchInflight, reloadToken]);

  // 页签隐藏时连同 Popconfirm portal 一起卸载，避免未确认弹窗跨页签残留。
  if (!active) return null;

  if (!shown) {
    const failedOlder = data?.failed_older ?? 0;
    if (!failedOlder) {
      // 读失败时墙上可能少摆几条在途——宁可说一句「没查到」，也别静默消失让人以为没投。
      return stale ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          在途投放的进度这一次没查到（不影响下面已回收的成片；已删单不会复活）。
        </Text>
      ) : null;
    }
  }

  const slowAfter = data?.slow_after_minutes ?? 45;
  const generating = (data?.items || []).filter((i) => i.bucket !== 'failed');
  const creating = generating.filter((i) => i.status === 'order_ready');
  const onBoard = generating.filter((i) => i.status !== 'order_ready');
  const failed = (data?.items || []).filter((i) => i.bucket === 'failed');
  const failedOlder = data?.failed_older ?? 0;
  const gridStyle: React.CSSProperties = {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fill, minmax(168px, 1fr))',
    gap: 12,
  };

  return (
    <div
      data-inflight="1"
      style={{ border: '1px dashed #d9d9d9', borderRadius: 8, padding: '8px 10px', background: '#fafafa' }}
    >
      {/* ── 在途：豆包还在出片 ── */}
      {generating.length > 0 && (
        <>
          <Space size={8} wrap style={{ marginBottom: 8 }}>
            {creating.length > 0 && (
              <Text strong style={{ fontSize: 13 }}>
                <LoadingOutlined spin style={{ marginRight: 4, color: '#1677ff' }} />
                正在创建豆包任务（{creating.length} 张）
              </Text>
            )}
            {onBoard.length > 0 && (
              <Text strong style={{ fontSize: 13 }}>
                <SyncOutlined spin style={{ marginRight: 4, color: '#1677ff' }} />
                豆包正在生成中（{onBoard.length} 张）
              </Text>
            )}
            <Tooltip title="这些单子已经投上企微后台的任务板、正在豆包那边出片。片子和三视图都还在豆包手里，所以这里只有占位、没有画面——回收回来会自动变成下面的成片卡。进度取自己库里的投板台账，不另外调用后台、不花钱。">
              <Text type="secondary" style={{ fontSize: 12, cursor: 'help' }}>
                约 25 分钟回片，回来自动摆到下面的墙上
              </Text>
            </Tooltip>
            {stale && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                （最近一次刷新没成功，下面可能是几分钟前的进度）
              </Text>
            )}
            {onGoToProduction && (
              <Button size="small" type="link" style={{ padding: 0 }} onClick={onGoToProduction}>
                去看生产单
              </Button>
            )}
          </Space>
          <div style={gridStyle}>
            {generating.map((p) => {
              const mins = p.minutes_since_dispatch;
              const overdue = mins != null && mins >= slowAfter;
              const making = p.status === 'order_ready';
              const canDelete = canCancel && (canCancelOthers || (!!currentUserId && p.owner_id === currentUserId));
              const statusText = making
                ? '正在创建豆包任务'
                : boardStatusText(p.board_last_status) || (p.status === 'running' ? '出片中' : '已投板，排队中');
              return (
                <div
                  key={p.production_id}
                  style={{ border: '1px solid #f0f0f0', borderRadius: 8, overflow: 'hidden', background: '#fff' }}
                >
                  <div
                    style={{
                      position: 'relative',
                      paddingTop: '133%',
                      background: overdue ? '#fff7e6' : '#f5f5f5',
                    }}
                  >
                    <div
                      style={{
                        position: 'absolute',
                        inset: 0,
                        display: 'flex',
                        flexDirection: 'column',
                        alignItems: 'center',
                        justifyContent: 'center',
                        gap: 6,
                        color: overdue ? '#d46b08' : '#999',
                        fontSize: 12,
                        padding: '0 8px',
                        textAlign: 'center',
                      }}
                    >
                      {making ? <LoadingOutlined spin style={{ fontSize: 20 }} /> : <SyncOutlined spin style={{ fontSize: 20 }} />}
                      <Text style={{ fontSize: 12, color: overdue ? '#d46b08' : '#8c8c8c' }}>
                        {making ? '正在创建豆包任务' : overdue ? '比平时久，还没回片' : statusText}
                      </Text>
                      {p.board_name && (
                        <Text type="secondary" style={{ fontSize: 11 }} ellipsis>
                          {p.board_name}
                        </Text>
                      )}
                    </div>
                    <div
                      style={{
                        position: 'absolute',
                        right: 6,
                        bottom: 6,
                        background: 'rgba(0,0,0,0.55)',
                        color: '#fff',
                        fontSize: 11,
                        borderRadius: 4,
                        padding: '1px 6px',
                      }}
                    >
                      {making ? '刚提交' : mins == null ? '—' : mins < 60 ? `投出 ${mins} 分` : `投出 ${(mins / 60).toFixed(1)} 时`}
                    </div>
                  </div>
                  <div style={{ padding: '6px 8px 8px' }}>
                    <div style={{ marginBottom: 2 }}>
                      <Text strong style={{ fontSize: 12 }} ellipsis>
                        {p.asset_code || p.asset_id.slice(0, 8)}
                        {p.hook_code ? `｜${p.hook_code}` : ''}
                        {p.owner_name ? `｜投：${p.owner_name}` : ''}
                      </Text>
                    </div>
                    <Space size={4} wrap>
                      <Tag
                        color={overdue ? 'orange' : 'processing'}
                        style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}
                      >
                        {statusText}
                      </Tag>
                      {(p.board_total || 1) > 1 && (
                        <Tooltip title={`这条提示词在板上要了 ${p.board_total} 版，回来就是 ${p.board_total} 条片子`}>
                          <Tag style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>×{p.board_total} 版</Tag>
                        </Tooltip>
                      )}
                      {(p.attempts || 0) > 1 && (
                        <Tooltip title={`板面判过失败，已自动重启 ${p.attempts - 1} 次（同一条 payload 再上一遍板）`}>
                          <Tag color="orange" style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>
                            重试 {p.attempts - 1} 次
                          </Tag>
                        </Tooltip>
                      )}
                      {p.batch_code && (
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {p.batch_code}
                        </Text>
                      )}
                    </Space>
                    <div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {making
                          ? '生产单已收下，正在后台创建豆包任务；创建好会自动切换成“出片中”'
                          : overdue
                            ? `投出 ${mins ?? '?'} 分，已过常规出片窗口——去生产单看板面卡在哪`
                            : p.board_last_check_at
                              ? `板面查于 ${formatDateTime(p.board_last_check_at)}`
                              : '投板后台还没跑第一轮回读'}
                      </Text>
                    </div>
                    {/* 批 Y（11-25「超时生成的豆包素材删不掉」）：超时死单的人工删单口。
                        只把在途占位置 cancelled，不动桶里文件——片子还在豆包手里。
                        后端只收 queued/running，改判待重写的单在这删会 409，按钮就不摆。 */}
                    {canDelete && (p.status === 'order_ready' || p.status === 'queued' || p.status === 'running') && (
                      <div>
                        <Popconfirm
                          title="删掉这张在途单？"
                          description={
                            <div style={{ maxWidth: 260 }}>
                              就算豆包之后真回片，也不会再挂到这张单——回收时会把它报丢。适合投错提示词、或确认这单已死的场景。
                            </div>
                          }
                          okText="删掉这单"
                          okButtonProps={{ danger: true }}
                          cancelText="再等等"
                          onConfirm={async () => {
                            try {
                              await assetApi.cancelProduction(p.production_id);
                              removeCard(p.production_id);
                              message.success('已删单：这张占位卡从墙上消失');
                            } catch (e) {
                              message.error((e as Error).message || '删单失败');
                            }
                          }}
                        >
                          <Button size="small" type="link" danger style={{ padding: 0, fontSize: 11 }}>
                            删掉这单
                          </Button>
                        </Popconfirm>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}

      {/* ── 失败：板面判了／人工改判了（用户 11-25 点的正是「失败/超时也要标出来」）──
          这里可删单（failed→cancelled）但不能重投；删单保留原失败成因和审计，
          重投仍回生产单面板做，避免在墙上重复发起生产。 */}
      {failed.length > 0 && (
        <div style={{ marginTop: generating.length ? 12 : 0 }}>
          <Space size={8} wrap style={{ marginBottom: 8 }}>
            <Text strong style={{ fontSize: 13 }}>
              <CloseCircleOutlined style={{ marginRight: 4, color: '#cf1322' }} />
              板面失败待处理（{failed.length} 张
              {(data?.failed_total ?? 0) > failed.length ? `，共 ${data?.failed_total} 张` : ''}）
            </Text>
            <Tooltip
              title={`默认只摆最近 ${data?.failed_window_hours ?? 24} 小时判失败的单子；更早的失败可以展开查看和删除，台账仍保留。`}
            >
              <Text type="secondary" style={{ fontSize: 12, cursor: 'help' }}>
                成因写在卡上；重投要回生产单点名
              </Text>
            </Tooltip>
            {stale && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                （最近一次刷新没成功；已删掉的失败单不会重新出现）
              </Text>
            )}
          </Space>
          <div style={gridStyle}>
            {failed.map((p) => {
              const canDelete = canCancel && (canCancelOthers || (!!currentUserId && p.owner_id === currentUserId));
              return (
              <div
                key={p.production_id}
                style={{ border: '1px solid #ffccc7', borderRadius: 8, overflow: 'hidden', background: '#fff' }}
              >
                <div style={{ position: 'relative', paddingTop: '133%', background: '#fff2f0' }}>
                  <div
                    style={{
                      position: 'absolute',
                      inset: 0,
                      display: 'flex',
                      flexDirection: 'column',
                      alignItems: 'center',
                      justifyContent: 'center',
                      gap: 6,
                      color: '#cf1322',
                      fontSize: 12,
                      padding: '0 8px',
                      textAlign: 'center',
                    }}
                  >
                    <CloseCircleOutlined style={{ fontSize: 20 }} />
                    <Text style={{ fontSize: 12, color: '#cf1322' }}>没出片（失败）</Text>
                    {p.error && (
                      <Tooltip title={p.error}>
                        <Text type="danger" style={{ fontSize: 11, display: 'block' }} ellipsis>
                          {p.error}
                        </Text>
                      </Tooltip>
                    )}
                  </div>
                  <div
                    style={{
                      position: 'absolute',
                      right: 6,
                      bottom: 6,
                      background: 'rgba(0,0,0,0.55)',
                      color: '#fff',
                      fontSize: 11,
                      borderRadius: 4,
                      padding: '1px 6px',
                    }}
                  >
                    {p.minutes_since_failed == null
                      ? '—'
                      : p.minutes_since_failed < 60
                        ? `失败 ${p.minutes_since_failed} 分`
                        : `失败 ${(p.minutes_since_failed / 60).toFixed(1)} 时`}
                  </div>
                </div>
                <div style={{ padding: '6px 8px 8px' }}>
                  <div style={{ marginBottom: 2 }}>
                    <Text strong style={{ fontSize: 12 }} ellipsis>
                      {p.asset_code || p.asset_id.slice(0, 8)}
                      {p.hook_code ? `｜${p.hook_code}` : ''}
                      {p.owner_name ? `｜投：${p.owner_name}` : ''}
                    </Text>
                  </div>
                  <Space size={4} wrap>
                    <Tag color="error" style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>
                      {boardStatusText(p.board_last_status) || '投板失败'}
                    </Tag>
                    {(p.attempts || 0) > 1 && (
                      <Tooltip title={`已经自动重启过 ${p.attempts - 1} 次仍失败：再重投要先看成因，避免重复生成`}>
                        <Tag color="orange" style={{ fontSize: 11, lineHeight: '18px', marginInlineEnd: 0 }}>
                          重试 {p.attempts - 1} 次仍失败
                        </Tag>
                      </Tooltip>
                    )}
                    {p.batch_code && (
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {p.batch_code}
                      </Text>
                    )}
                  </Space>
                  <div>
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      {p.error ? '成因见卡上；重投前先确认是否真的需要重投' : '没写成因，去生产单补一句为什么废'}
                    </Text>
                  </div>
                  {/* 11-26 用户口径「失败的豆包投产任务还是没法删除」：红卡也给删单口。
                      与灰卡同一后端动作（failed→cancelled），卡片消失但失败成因和审计记录保留。 */}
                  {canDelete && (
                    <div>
                      <Popconfirm
                        title="删掉这张失败单？"
                        description={
                          <div style={{ maxWidth: 280 }}>
                            只把这张失败卡从墙上移除；台账会改为已作废，原失败成因、操作人和审计记录仍保留，可查审计。
                          </div>
                        }
                        okText="删掉失败单"
                        okButtonProps={{ danger: true }}
                        cancelText="保留失败"
                        onConfirm={async () => {
                          try {
                            await assetApi.cancelProduction(p.production_id);
                            removeCard(p.production_id);
                            message.success('已删单：失败卡从墙上消失，台账仍可审计');
                          } catch (e) {
                            message.error((e as Error).message || '删单失败');
                          }
                        }}
                      >
                        <Button size="small" type="link" danger style={{ padding: 0, fontSize: 11 }}>
                          删掉失败单
                        </Button>
                      </Popconfirm>
                    </div>
                  )}
                </div>
              </div>
              );
            })}
          </div>
        </div>
      )}

      {(failedOlder > 0 || showOlderFailed) && (
        <div style={{ marginTop: failed.length ? 8 : 0 }}>
          <Button
            size="small"
            onClick={() => setShowOlderFailed((v) => !v)}
          >
            {showOlderFailed ? '收起更早的失败单' : `展开更早的失败单（${failedOlder} 张）`}
          </Button>
        </div>
      )}
    </div>
  );
};

/**
 * 成片素材墙（批 K 建，2026-11-07 改两级）：
 *
 * 第一级＝按素材（钩子）/按批次的组清单（每组：最新缩略图＋成片数＋最近回收时间），
 * 点一行展开第二级＝这组的墙（缩略图点开预览、勾选串行下载、翻页）。
 * 聚合走 `/assets/outputs/groups`（batch_id 走素材侧收敛，拼接产物也归组）；
 * 类型/验收筛选在两级都生效。首帧是后台抽的，刚回收完要等一两分钟才有图，
 * 没图的画占位；直链 1 小时过期，「刷新」重拉。
 */
const AssetOutputWall: React.FC<{
  batchId?: string;
  reloadToken?: number;
  /** A′ 默认视图矩阵：operator=me、admin/material=all（页面层按角色传） */
  ownerDefault?: 'me' | 'all';
  /** 是否给「我的｜全部」开关（可审角色才有归属概念） */
  ownerSwitchable?: boolean;
  /** A′ UX：页签切回来自动刷新 */
  active?: boolean;
  /** 是否有删单入口；operator/admin 可删全部，material 只能删自己的。 */
  canCancel?: boolean;
  /** 是否能删他人生产单（operator/admin）。 */
  canCancelOthers?: boolean;
  currentUserId?: string | null;
  /** 极简模式：提交后先显示「正在创建豆包任务」占位卡。 */
  includeCreating?: boolean;
  /** 11-10：空态里「去看生产单」的一跳（切到 ④ 页签），由页面层传 */
  onGoToProduction?: () => void;
}> = ({
  batchId,
  reloadToken,
  ownerDefault = 'all',
  ownerSwitchable = false,
  active = true,
  canCancel = false,
  canCancelOthers = true,
  currentUserId,
  includeCreating = false,
  onGoToProduction,
}) => {
  // 11-13 用户口径：五板块内嵌动画——本面板＝挑片/交付链路
  const [howOpen, setHowOpen] = useState(false);
  const [viewMode, setViewMode] = useState<'asset' | 'batch'>('asset');
  const [ownerView, setOwnerView] = useState<OwnerView>(ownerDefault);
  /**
   * 批 T（11-24）：`ownerDefault` 现在由页面层的全局「仅看自己」开关算出来
   * （开＝me，关＝all；旧的按角色矩阵已被那句「默认是要能看到全部的」顶掉）。
   * 面板是挂载着的，光改 prop 不会重跑 useState 初始值，所以这里跟着 prop 同步一次——
   * 用户翻开关后回到本屏，看到的就该是收成后的墙，而不是"上次我手动切的那档"。
   */
  useEffect(() => {
    setOwnerView(ownerDefault);
  }, [ownerDefault]);
  /**
   * 批 AA（11-25 用户口径「可以选择按上传人筛选」）：点名筛某个人投的片——
   * 组清单、组内网格、在途占位三层同一个 owner_id，计数才对得上。/auth/users 只有
   * admin 可读，候选就从 outputs 最新 300 条抽样收（拼接公共产物没有投产人，不进候选）。
   */
  const [ownerFilter, setOwnerFilter] = useState<string | undefined>(undefined);
  const [ownerChoices, setOwnerChoices] = useState<{ value: string; label: string }[]>([]);
  useEffect(() => {
    assetApi
      .listOutputs({ owner: 'all', limit: 300 })
      .then((res) => {
        const m = new Map<string, string>();
        (res.items || []).forEach((o) => {
          if (o.owner_id && !m.has(o.owner_id)) m.set(o.owner_id, o.owner_name || `用户 ${o.owner_id.slice(0, 8)}`);
        });
        setOwnerChoices(Array.from(m, ([id, name]) => ({ value: id, label: name })));
      })
      .catch(() => {
        /* 候选收不到只是下拉空着，不拦墙主流程 */
      });
  }, []);
  const [packaging, setPackaging] = useState(false);
  // P1（评审定稿⑧）：跨组投放篮子——勾选跨组/跨页/刷新持久（sessionStorage）
  const [basket, setBasket] = useState<Set<string>>(() => {
    try {
      return new Set(JSON.parse(sessionStorage.getItem('asset-output-basket') ?? '[]'));
    } catch {
      return new Set();
    }
  });
  const persistBasket = (b: Set<string>) => {
    setBasket(b);
    sessionStorage.setItem('asset-output-basket', JSON.stringify([...b]));
  };
  // 11-10 用户口径「我投去了，生产出来了就给我看，不要搞这么复杂」：
  // 墙**不再默认锁当前批次**。以前从 ② 素材页带着批次进来，墙只显示这一批的成片——
  // 今天回收的片子挂在昨天那批素材上，于是"投出去了、也出片了、墙却空着"，
  // 一线只会以为系统坏了。默认改成全部批次（最新在上），要看这一批就点那颗 chip。
  const [batchFilter, setBatchFilter] = useState<string | undefined>(undefined);
  const [kindFilter, setKindFilter] = useState<string | undefined>('doubao_raw');
  const [qcFilter, setQcFilter] = useState<string | undefined>();
  const [groups, setGroups] = useState<AssetOutputGroup[]>([]);
  // 空态要说真话用的三个数（后端算：投板在途／只建单没投／最近回收时间）
  const [awaiting, setAwaiting] = useState<AssetOutputsAwaiting | undefined>();
  const [groupsLoading, setGroupsLoading] = useState(false);
  /** 当前展开的组（单开：点另一行切换，再点收起） */
  const [expandedKey, setExpandedKey] = useState<string | null>(null);

  // 批次下拉（按素材模式筛组用）
  const [batches, setBatches] = useState<AssetBatch[]>([]);
  useEffect(() => {
    assetApi
      .listBatches({ limit: 100 })
      .then((res) => setBatches(res.items || []))
      .catch(() => {
        /* 批次下拉拿不到不影响墙 */
      });
  }, []);

  const fetchGroups = useCallback(async () => {
    setGroupsLoading(true);
    try {
      const res = await assetApi.listOutputGroups({
        group_by: viewMode,
        batch_id: viewMode === 'asset' ? batchFilter : undefined,
        kind: kindFilter,
        qc_status: qcFilter || undefined,
        owner: ownerView,
        owner_id: ownerFilter || undefined,
      });
      setGroups(res.groups || []);
      setAwaiting(res.awaiting);
      setExpandedKey(null);
    } catch (e) {
      message.error((e as Error).message || '加载成片分组失败');
    } finally {
      setGroupsLoading(false);
    }
  }, [viewMode, batchFilter, kindFilter, qcFilter, ownerView, ownerFilter]);

  useEffect(() => {
    fetchGroups();
  }, [fetchGroups]);

  // A′ UX：切走再切回页签时自动刷新（展开中的组内网格也带同一 active）
  const wasActive = React.useRef(active);
  useEffect(() => {
    if (active && !wasActive.current) fetchGroups();
    wasActive.current = active;
  }, [active, fetchGroups]);

  useEffect(() => {
    if (reloadToken) fetchGroups();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadToken]);

  // P1（评审定稿⑧）：跨组篮子打包下载——后端 zip＋manifest（发布侧"下载即落位"）
  const downloadBasket = async () => {
    if (!basket.size || packaging) return;
    setPackaging(true);
    try {
      const blob = await assetApi.packageOutputs([...basket]);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'delivery-package.zip';
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      message.success(`已发起 ${basket.size} 条打包下载，浏览器右上角看进度`);
      persistBasket(new Set());
    } catch (e) {
      const msg = (e as Error).message || '打包失败';
      if (msg.includes('验收')) message.error(msg, 8);
      else message.error(msg.slice(0, 200), 8);
    } finally {
      setPackaging(false);
    }
  };

  // P1：跨组篮子的勾选回调（grid 勾选时调用）
  const handleBasketChange = (outputId: string, checked: boolean) => {
    const next = new Set(basket);
    if (checked) next.add(outputId);
    else next.delete(outputId);
    persistBasket(next);
  };

  const batchOptions = batches.map((b) => ({
    value: b.id,
    label: `${b.code} · ${b.name || '未命名'}（${b.item_count ?? 0} 条）`,
  }));

  // 空态要说真话（11-10 用户口径「我投去了，生产出来了就给我看，不要搞这么复杂」）。
  // 三种"空"以前糊成一句「还没有成片」：① 只建了单没投板、② 投出去了还在豆包那边跑、
  // ③ 有片子但被筛选藏了。现在按后端给的三个数分开说，并给一跳直达 ④ 生产单。
  const renderEmptyNote = () => {
    const waiting = awaiting?.waiting_on_board ?? 0;
    const unsent = awaiting?.order_ready_not_dispatched ?? 0;
    const lastAt = awaiting?.last_output_at || '';
    const parts: string[] = [];
    if (unsent) parts.push(`有 ${unsent} 张单只建好还没投板——建单不新建板任务也不出片，要在「生产单与投板」点「投去出片」才算投出去`);
    if (waiting) parts.push(`${waiting} 张已经投板、正在豆包那边出片，回收回来会自动摆在这里`);
    if (!parts.length && lastAt) {
      parts.push(`这个口径下最近一次回收到成片是 ${formatDateTime(lastAt)}`);
    }
    if (!parts.length && !lastAt) {
      parts.push('还没有回收过成片：先去「生产单与投板」开单投板，片子回来就摆在这里');
    }
    const filtered = !!kindFilter || !!qcFilter || !!batchFilter;
    return (
      <Space direction="vertical" size={4}>
        <Text style={{ fontSize: 13 }}>这一屏现在没有可摆的成片。</Text>
        {parts.map((p, i) => (
          <Text key={i} type="secondary" style={{ fontSize: 12 }}>
            {`${i + 1}) ${p}`}
          </Text>
        ))}
        {filtered && (
          <Text type="secondary" style={{ fontSize: 12 }}>
            当前还带着筛选（成片类型／验收／批次），清掉再看一眼可能就出来了。
          </Text>
        )}
        {onGoToProduction && (waiting > 0 || unsent > 0) && (
          <Button size="small" type="link" style={{ padding: 0 }} onClick={onGoToProduction}>
            去看生产单（{unsent > 0 ? `${unsent} 张待投板` : `${waiting} 张出片中`}）
          </Button>
        )}
      </Space>
    );
  };

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      {/* ── 筛选行：视图切换＋两级共用的筛选 ── */}
      <Space size={8} wrap>
        <span
          onClick={() => setHowOpen(true)}
          style={{ cursor: 'pointer', fontSize: 12, color: '#722ed1', whiteSpace: 'nowrap' }}
        >
          ❓ 挑片交付怎么用
        </span>
        <OutputGuide open={howOpen} onClose={() => setHowOpen(false)} />
        {ownerSwitchable && (
          <Segmented
            size="small"
            value={ownerView}
            onChange={(v) => setOwnerView(v as 'me' | 'all')}
            options={[
              { label: '我的', value: 'me' },
              { label: '全部', value: 'all' },
            ]}
          />
        )}
        <Tooltip title="点名看某一个人投产的成片（组／片／在途三层一起收窄）；公共拼接产物没有投产人，点名时不出。清掉即回到「我的／全部」。">
          <Select
            style={{ width: 140 }}
            placeholder="上传人（可选）"
            allowClear
            showSearch
            optionFilterProp="label"
            value={ownerFilter}
            onChange={(v) => setOwnerFilter(v || undefined)}
            options={ownerChoices}
          />
        </Tooltip>
        <Segmented
          value={viewMode}
          onChange={(v) => setViewMode(v as 'asset' | 'batch')}
          options={[
            { label: '按素材（钩子）', value: 'asset' },
            { label: '按批次', value: 'batch' },
          ]}
        />
        {viewMode === 'asset' && (
          <>
            <Select
              style={{ width: 240 }}
              placeholder="批次（默认全部）"
              allowClear
              showSearch
              optionFilterProp="label"
              value={batchFilter}
              onChange={setBatchFilter}
              options={batchOptions}
            />
            {/* 11-10：默认全部批次，但人从某个批次进来时给一颗「只看这批」——
                收起不等于丢掉，只是不再拿它当默认（默认锁批次正是"墙空着"的成因） */}
            {!!batchId && batchFilter !== batchId && (
              <Tooltip title="墙上默认摆**全部批次**回收到的成片（最新在上）。只想看现在这个批次就点它。">
                <Button size="small" onClick={() => setBatchFilter(batchId)}>
                  只看这批
                </Button>
              </Tooltip>
            )}
          </>
        )}
        <Select
          style={{ width: 140 }}
          value={kindFilter}
          onChange={setKindFilter}
          options={KIND_OPTIONS.map((k) => ({ value: k.value, label: k.label }))}
        />
        <Tooltip title="验收结论：passed=过、warn=有提醒、failed=不合格（不合格的仍可预览，下载口会拦）。">
          <span>
            <Select
              style={{ width: 130 }}
              placeholder="验收（可选）"
              allowClear
              value={qcFilter}
              onChange={setQcFilter}
              options={[
                { value: 'passed', label: '验收过' },
                { value: 'warn', label: '有提醒' },
                { value: 'failed', label: '不合格' },
              ]}
            />
            <QuestionCircleOutlined style={{ marginLeft: 2, color: '#999' }} />
          </span>
        </Tooltip>
        <Button icon={<ReloadOutlined />} loading={groupsLoading} onClick={() => fetchGroups()}>
          刷新
        </Button>
        {basket.size > 0 && (
          <Button
            type="primary"
            size="small"
            icon={<DownloadOutlined />}
            loading={packaging}
            onClick={downloadBasket}
          >
            打包下载（{basket.size} 条）
          </Button>
        )}
        {basket.size > 0 && (
          <Button size="small" onClick={() => persistBasket(new Set())}>
            清空篮子
          </Button>
        )}
        <Tooltip title="首帧是后台抽的：刚回收完要等一两分钟才有图；直链 1 小时过期，过期了点刷新续。">
          <Text type="secondary" style={{ fontSize: 12 }}>
            共 {groups.length} 组
          </Text>
        </Tooltip>
      </Space>

      {/* ── 批 V：已投板、豆包还没回片的占位（跟组清单同一套 owner／批次口径） ── */}
      <InflightStrip
        owner={ownerView}
        ownerId={ownerFilter}
        batchId={viewMode === 'asset' ? batchFilter : undefined}
        active={active}
        reloadToken={reloadToken}
        canCancel={canCancel}
        canCancelOthers={canCancelOthers}
        currentUserId={currentUserId}
        includeCreating={includeCreating}
        onGoToProduction={onGoToProduction}
      />

      {/* ── 第一级：组清单 ── */}
      {!groupsLoading && !groups.length ? (
        <Empty description={renderEmptyNote()} />
      ) : (
        <div style={{ border: '1px solid #f0f0f0', borderRadius: 8, overflow: 'hidden' }}>
          {groups.map((g) => {
            const open = expandedKey === g.key;
            return (
              <div key={g.key} style={{ borderBottom: '1px solid #f0f0f0' }}>
                <div
                  role="button"
                  onClick={() => setExpandedKey(open ? null : g.key)}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 10,
                    padding: '8px 12px',
                    cursor: 'pointer',
                    background: open ? '#fafafa' : '#fff',
                  }}
                >
                  {g.thumb_url ? (
                    <img
                      src={g.thumb_url}
                      alt=""
                      style={{ width: 32, height: 44, objectFit: 'cover', borderRadius: 4, flexShrink: 0 }}
                      onError={(e) => {
                        (e.target as HTMLImageElement).style.display = 'none';
                      }}
                    />
                  ) : (
                    <div
                      style={{
                        width: 32,
                        height: 44,
                        borderRadius: 4,
                        background: '#f5f5f5',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        color: '#ccc',
                        flexShrink: 0,
                      }}
                    >
                      <PlayCircleOutlined />
                    </div>
                  )}
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <Text strong style={{ fontSize: 13 }} ellipsis>
                      {g.label}
                    </Text>
                    {g.sub && (
                      <div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {g.sub}
                        </Text>
                      </div>
                    )}
                  </div>
                  <Tag color="blue">{g.count} 条</Tag>
                  {g.latest_at && (
                    <Text type="secondary" style={{ fontSize: 12, flexShrink: 0 }}>
                      最近 {parseServerTime(g.latest_at)?.format('MM-DD HH:mm') || '-'}
                    </Text>
                  )}
                  {open ? <DownOutlined style={{ color: '#999' }} /> : <RightOutlined style={{ color: '#999' }} />}
                </div>
                {/* 第二级：该组的墙。单开即卸载，勾选随收起清空（挑片子就在一组里挑） */}
                {open && (
                  <OutputGrid
                    assetId={viewMode === 'asset' ? g.key : undefined}
                    batchId={viewMode === 'batch' ? (g.key === 'none' ? undefined : g.key) : undefined}
                    kind={kindFilter}
                    qc={qcFilter}
                    owner={ownerView}
                    ownerId={ownerFilter}
                    active={active}
                    reloadToken={reloadToken}
                    onBasketChange={handleBasketChange}
                  />
                )}
              </div>
            );
          })}
        </div>
      )}
    </Space>
  );
};

export default AssetOutputWall;
