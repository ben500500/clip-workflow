import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Collapse, Empty, Input, Modal, Space, Spin, Table, Tag, Tooltip, Typography, message,
} from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined } from '@ant-design/icons';
import {
  assetApi,
  type AssetConcatResult,
  type AssetConcatSegment,
} from '../../api/assets';
import { durationText } from './AssetBits';

const { Text } = Typography;

type SegSource = AssetConcatSegment['source'];

interface Seg {
  key: string;
  source: SegSource;
  id: string;
  label: string;
  duration: number | null;
  resolution: string | null;
}

const SOURCE_LABEL: Record<SegSource, string> = {
  output: '成片', asset: '素材', slice: '切片', candidate: '选点',
};
const SOURCE_COLOR: Record<SegSource, string> = {
  output: 'geekblue', asset: 'purple', slice: 'cyan', candidate: 'gold',
};

/** 一条可选素材（切片历史/选点历史通用） */
interface PickRow {
  id: string;
  source: SegSource;
  label: string;
  duration: number | null;
  resolution: string | null;
}

/** 剧集小分组：项目 → 选点历史/切片历史 → 剧集 → 条目（2026-11-29 三级分组） */
interface EpisodeGroup {
  episode_id: string;
  title: string;
  rows: PickRow[];
}

interface ProjectNode {
  project_id: string;
  project_name: string;
  candidates: EpisodeGroup[];
  slices: EpisodeGroup[];
}

/**
 * 成片墙「转去拼接」弹窗（2026-11-28 建；11-29 三轮改版：项目大分组 → 选点历史/切片历史
 * → 剧集小分组 → 条目，不再分页签也不一股脑平铺——用户三轮口径）。
 *
 * 「加为一段」直接在条目行上点（免了先勾选再点按钮的两步）。选点候选是源片上的区间，
 * 拼接时后端按区间把源片切出来（compose.cut_segment_file）；切片产物是成品文件直接拼。
 * 顶部已选段可排序/移除，最前一段决定成品画幅；0 元、秒级。
 */
const OutputComposeModal: React.FC<{
  open: boolean;
  /** 成片墙勾选的成片（1～2 条，勾选顺序＝初始段顺序） */
  initialOutputs: {
    id: string;
    file_name: string | null;
    duration: number | null;
    resolution: string | null;
  }[];
  onClose: () => void;
  /** 拼接成功后回调（父层关弹窗＋刷墙） */
  onDone: () => void;
}> = ({ open, initialOutputs, onClose, onDone }) => {
  const [segs, setSegs] = useState<Seg[]>([]);
  const [pickedInTree, setPickedInTree] = useState<string[]>([]);
  const [kw, setKw] = useState('');
  const [loading, setLoading] = useState(false);
  const [projects, setProjects] = useState<ProjectNode[]>([]);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<AssetConcatResult | null>(null);

  const full = segs.length >= 3;

  /** 每次打开重置：初始段＝勾选顺序；清上一次的结果，防止「显示 A 拼的是 B」 */
  useEffect(() => {
    if (!open) return;
    setSegs(
      initialOutputs.slice(0, 2).map((o) => ({
        key: `output:${o.id}`,
        source: 'output' as SegSource,
        id: o.id,
        label: `成片·${o.file_name || o.id.slice(0, 8)}`,
        duration: o.duration,
        resolution: o.resolution,
      })),
    );
    setKw('');
    setProjects([]);
    setResult(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const fetchTree = useCallback(async (keyword: string) => {
    setLoading(true);
    try {
      const data = await assetApi.sliceHistoryPicker(40);
      const k = keyword.trim().toLowerCase();
      const tree: ProjectNode[] = (data.groups || []).map((g) => {
        const mk = (
          ep: { episode_id: string; episode_title: string; source_ok?: boolean; slices?: { id: string; label: string; duration: number | null }[]; candidates?: { id: string; label: string; duration: number | null }[] },
          source: SegSource,
          items: { id: string; label: string; duration: number | null }[],
        ): EpisodeGroup => ({
          episode_id: ep.episode_id,
          title: ep.episode_title,
          rows: items.map((x) => ({
            id: x.id, source,
            // 源片已不在库的剧集：选点候选拼不了，行标灰并写明原因（切片历史成品段不受影响）
            label: `${ep.episode_title}｜${x.label.replace(/^[^｜]+｜/, '')}${source === 'candidate' && ep.source_ok === false ? '｜源片已不在库' : ''}`,
            duration: x.duration, resolution: null,
            disabled: source === 'candidate' && ep.source_ok === false,
          })),
        });
        return {
          project_id: g.project_id || 'none',
          project_name: g.project_name,
          candidates: (g.episodes || [])
            .map((ep) => mk(ep, 'candidate', (ep.candidates || []).map((x) => ({ id: x.id, label: `${x.label}${x.score != null ? `（分 ${x.score}）` : ''}`, duration: x.duration }))))
            .filter((e) => e.rows.length),
          slices: (g.episodes || [])
            .map((ep) => mk(ep, 'slice', (ep.slices || []).map((x) => ({ id: x.id, label: x.label, duration: x.duration }))))
            .filter((e) => e.rows.length),
        };
      });
      // 搜索：行级过滤，空剧集/空段/空项目逐级隐藏
      const out = tree
        .map((p) => ({
          ...p,
          candidates: p.candidates
            .map((e) => ({ ...e, rows: k ? e.rows.filter((r) => String(r.label).toLowerCase().includes(k)) : e.rows }))
            .filter((e) => e.rows.length),
          slices: p.slices
            .map((e) => ({ ...e, rows: k ? e.rows.filter((r) => String(r.label).toLowerCase().includes(k)) : e.rows }))
            .filter((e) => e.rows.length),
        }))
        .filter((p) => p.candidates.length || p.slices.length);
      setProjects(out);
    } catch (e) {
      message.error((e as Error).message || '列表加载失败');
      setProjects([]);
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [segs]);

  useEffect(() => {
    if (!open) return;
    void fetchTree('');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const addSeg = (r: PickRow) => {
    if (segs.length >= 3) {
      message.warning('最多拼 3 段');
      return;
    }
    setSegs((prev) => [
      ...prev,
      {
        key: `${r.source}:${r.id}`,
        source: r.source,
        id: r.id,
        label: `${SOURCE_LABEL[r.source]}·${String(r.label).replace(/^.*?｜/, '')}`,
        duration: r.duration,
        resolution: r.resolution,
      },
    ]);
  };

  /** 整组加入：按该组顺序逐条填满剩余段位（上限 3 段）；加不下的点名剩余数 */
  const addMany = (rows: PickRow[]) => {
    const room = 3 - segs.length;
    if (room <= 0) {
      message.warning('最多拼 3 段');
      return;
    }
    const inSeg = new Set(segs.map((x) => x.key));
    const fresh = rows.filter((r) => !inSeg.has(`${r.source}:${r.id}`));
    const take = fresh.slice(0, room);
    setSegs((prev) => [
      ...prev,
      ...take.map((r) => ({
        key: `${r.source}:${r.id}`,
        source: r.source,
        id: r.id,
        label: `${SOURCE_LABEL[r.source]}·${String(r.label).replace(/^.*?｜/, '')}`,
        duration: r.duration,
        resolution: r.resolution,
      })),
    ]);
    if (fresh.length > room) {
      message.info(`已加满 ${room} 段（上限 3 段），该组还有 ${fresh.length - room} 条没加`);
    }
  };

  const move = (idx: number, delta: number) => {
    setSegs((prev) => {
      const next = [...prev];
      const j = idx + delta;
      if (j < 0 || j >= next.length) return prev;
      [next[idx], next[j]] = [next[j], next[idx]];
      return next;
    });
  };

  const submit = async () => {
    if (segs.length < 2) {
      message.warning('至少要 2 段才能拼');
      return;
    }
    setBusy(true);
    try {
      const res = await assetApi.concat({
        segments: segs.map((s) => ({ source: s.source, id: s.id })),
      });
      setResult(res);
      message.success(res.message || '拼好了');
    } catch (e) {
      message.error((e as Error).message || '拼接没成', 8);
    } finally {
      setBusy(false);
    }
  };

  const segColumns = useMemo(
    () => [
      {
        title: '段',
        key: 'idx',
        width: 56,
        render: (_: unknown, __: Seg, idx: number) => <Text strong>{idx + 1}</Text>,
      },
      {
        title: '内容',
        dataIndex: 'label',
        render: (_: unknown, r: Seg) => (
          <Space size={6}>
            <Tag color={SOURCE_COLOR[r.source]} style={{ marginInlineEnd: 0 }}>
              {SOURCE_LABEL[r.source]}
            </Tag>
            <Text style={{ fontSize: 12 }} ellipsis={{ tooltip: r.label }}>
              {r.label}
            </Text>
          </Space>
        ),
      },
      { title: '时长', dataIndex: 'duration', width: 76, render: (v: number | null | undefined) => durationText(v) },
      { title: '画幅', dataIndex: 'resolution', width: 92, render: (v: string | null | undefined) => v || '-' },
      {
        title: '排序',
        width: 110,
        render: (_: unknown, __: Seg, idx: number) => (
          <Space size={0}>
            <Button size="small" type="text" icon={<ArrowUpOutlined />} disabled={idx === 0} onClick={() => move(idx, -1)} />
            <Button
              size="small" type="text" icon={<ArrowDownOutlined />}
              disabled={idx === segs.length - 1}
              onClick={() => move(idx, 1)}
            />
            <Button
              size="small" type="text" danger icon={<DeleteOutlined />}
              disabled={busy}
              onClick={() => setSegs((prev) => prev.filter((_, i) => i !== idx))}
            />
          </Space>
        ),
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [segs, busy],
  );

  /** 项目面板内容：选点历史/切片历史 两个小节，各自按剧集再分组 */
  const projectPanel = (p: ProjectNode) => {
    const sections: { title: string; kind: SegSource; eps: ProjectNode['candidates'] }[] = [
      { title: '选点历史', kind: 'candidate', eps: p.candidates },
      { title: '切片历史', kind: 'slice', eps: p.slices },
    ];
    return (
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {sections
          .filter((sec) => sec.eps.length)
          .map((sec) => (
            <div key={sec.title}>
              <Space size={6} style={{ marginBottom: 6 }}>
                <Tag color={sec.kind === 'candidate' ? 'gold' : 'cyan'} style={{ marginInlineEnd: 0 }}>
                  {sec.title}
                </Tag>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {sec.eps.length} 个剧集 · 共 {sec.eps.reduce((n, e) => n + e.rows.length, 0)} 条
                  {sec.kind === 'candidate' ? '（拼接时按选点区间把源片切出来）' : ''}
                </Text>
              </Space>
              <Collapse
                size="small"
                // 剧集小分组也默认折叠；组头带「整组加入」按钮（按顺序填满剩余段位）
                items={sec.eps.map((ep) => ({
                  key: ep.episode_id,
                  label: (
                    <Space size={6}>
                      <Text strong style={{ fontSize: 12 }}>
                        {ep.title}
                        <Tag style={{ marginInlineStart: 8, marginInlineEnd: 0 }}>{ep.rows.length} 条</Tag>
                      </Text>
                      <Button
                        size="small"
                        type="link"
                        style={{ padding: 0 }}
                        onClick={(e) => {
                          e.stopPropagation();
                          const sel = ep.rows.filter((r) => pickedInTree.includes(r.id));
                          addMany(sel.length ? sel : ep.rows);
                        }}
                      >
                        加入勾选 ({pickedInTree.filter((k) => ep.rows.some((r) => r.id === k)).length || ep.rows.length})
                      </Button>
                    </Space>
                  ),
                  children: (
                    <Table
                      rowKey="id"
                      size="small"
                      columns={[
                        { title: '文件', key: 'label', ellipsis: true, render: (_: unknown, r: PickRow) => <Text style={{ fontSize: 12 }}>{r.label.replace(/^[^｜]+｜/, '')}</Text> },
                        { title: '时长', key: 'duration', width: 72, render: (_: unknown, r: PickRow) => durationText(r.duration) },
                        { title: '画幅', key: 'resolution', width: 88, render: (_: unknown, r: PickRow) => r.resolution || '-' },
                      ]}
                      dataSource={ep.rows}
                      pagination={false}
                      rowSelection={{
                        type: 'checkbox',
                        selectedRowKeys: pickedInTree,
                        onChange: (keys) => setPickedInTree(keys.map(String)),
                      }}
                    />
                  ),
                }))}
              />
            </div>
          ))}
      </Space>
    );
  };

  const totalPickable = projects.reduce(
    (n, p) => n + p.candidates.reduce((m, e) => m + e.rows.length, 0) + p.slices.reduce((m, e) => m + e.rows.length, 0),
    0,
  );

  return (
    <Modal
      open={open}
      width={860}
      title="转去拼接：把勾选的成片拼成一条投放素材"
      onCancel={onClose}
      destroyOnClose
      footer={
        result ? (
          <Space>
            <Button onClick={() => setResult(null)}>再拼一条</Button>
            <Button type="primary" onClick={onDone}>
              去成片墙看
            </Button>
          </Space>
        ) : (
          <Space>
            <Button onClick={onClose}>取消</Button>
            <Button
              type="primary"
              loading={busy}
              disabled={segs.length < 2}
              onClick={() => void submit()}
            >
              开始拼接（{segs.length} 段，0 元）
            </Button>
          </Space>
        )
      }
    >
      {result ? (
        <Space direction="vertical" size={10} style={{ width: '100%' }}>
          <Alert
            type="success"
            showIcon
            message={`拼好了：${result.file_name || '（产物已落库）'}`}
            description={
              <Space direction="vertical" size={2} style={{ fontSize: 12 }}>
                <span>时长 {durationText(result.duration)}｜画幅 {result.resolution || '-'}｜大小 {result.file_size ? `${(result.file_size / 1024 / 1024).toFixed(1)} MB` : '-'}｜耗时 {result.elapsed_seconds}s</span>
                <span>挂在素材 {(result.asset_id || '').slice(0, 8)}… 名下{result.stage_compose_written ? '，已点亮该素材的「拼接」阶段' : '；跨素材组装，不动任何素材的阶段'}。产物已进成片墙。</span>
                <Text type="secondary">段顺序：{result.segments.join(' → ')}</Text>
              </Space>
            }
          />
        </Space>
      ) : (
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Alert
            type="info"
            showIcon
            message={`已选 ${segs.length} 段（最多 3 段）。顺序可调，排在最前的段决定成品画幅；0 元、秒级。`}
          />
          {segs.length === 0 ? (
            <Empty description="从下面各剧集里点「＋加为一段」" />
          ) : (
            <Table
              rowKey="key"
              size="small"
              columns={segColumns as never}
              dataSource={segs}
              pagination={false}
            />
          )}
          {full ? (
            <Alert type="warning" showIcon message="已经 3 段了，先移除一段再加" />
          ) : (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Space size={8}>
                <Input
                  allowClear
                  placeholder="搜文件名/剧集"
                  style={{ width: 220 }}
                  value={kw}
                  onChange={(e) => {
                    setKw(e.target.value);
                    void fetchTree(e.target.value);
                  }}
                />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {loading ? '加载中…' : `${projects.length} 个项目 · 共 ${totalPickable} 条可选`}
                </Text>
              </Space>
              {loading && !projects.length ? (
                <Spin size="small" style={{ display: 'block', margin: '24px auto' }} />
              ) : !projects.length ? (
                <Empty description="还没有切片历史/选点历史（短剧切片切过、选过点的才有）" />
              ) : (
                <Collapse
                  size="small"
                  // 项目大分组：全部默认折叠（2026-11-29 用户口径「默认所有的分组都是折叠的」）
                  items={projects.map((p) => ({
                    key: p.project_id,
                    label: (
                      <Text strong style={{ fontSize: 13 }}>
                        {p.project_name}
                        <Tag
                          style={{ marginInlineStart: 8, marginInlineEnd: 0 }}
                        >
                          {p.candidates.reduce((n, e) => n + e.rows.length, 0) + p.slices.reduce((n, e) => n + e.rows.length, 0)} 条
                        </Tag>
                      </Text>
                    ),
                    children: projectPanel(p),
                  }))}
                />
              )}
            </Space>
          )}
        </Space>
      )}
    </Modal>
  );
};

export default OutputComposeModal;
