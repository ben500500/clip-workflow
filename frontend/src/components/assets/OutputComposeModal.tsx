import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Empty, Input, Modal, Segmented, Space, Table, Tag, Tooltip, Typography, message,
} from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined } from '@ant-design/icons';
import {
  assetApi,
  type AssetConcatResult,
  type AssetConcatSegment,
  type AssetItem,
  type AssetOutput as AssetOutputRow,
} from '../../api/assets';
import { variantsApi, type SliceOutputListItem } from '../../api/variants';
import { durationText } from './AssetBits';
import GroupedPicker, { type PickerGroup, type PickerRow } from './GroupedPicker';

const { Text } = Typography;

type SegSource = AssetConcatSegment['source'];

interface Seg {
  key: string;
  source: SegSource;
  id: string;
  label: string;
  duration: number | null | undefined;
  resolution: string | null | undefined;
}

const SOURCE_LABEL: Record<SegSource, string> = { output: '成片', asset: '素材', slice: '切片' };
const SOURCE_COLOR: Record<SegSource, string> = { output: 'geekblue', asset: 'purple', slice: 'cyan' };

/**
 * 成片墙「转去拼接」弹窗（2026-11-28；11-29 用户口径加分组：「选择切片的时候，你要分组展示，
 * 按项目，然后在下面放素材之类的，其他的也是一样，不能一股脑地展示」）。
 *
 * 三个「再加一段」页签全部走 GroupedPicker：
 *   素材库素材 → 按**批次**分组（素材库的组织单位就是批次）；切片产物 → 按**项目**分组
 *   （数据原生带 project_name→episodes→outputs，行里带剧集名）；成片 → 按**归属素材**分组。
 * 搜索在已加载范围过滤，组内 0 条的组整组隐藏。旧入口（素材抽屉 AssetComposeModal）同日改分组。
 */
const OutputComposeModal: React.FC<{
  open: boolean;
  /** 成片墙勾选的成片（1～2 条，勾选顺序＝初始段顺序） */
  initialOutputs: AssetOutputRow[];
  onClose: () => void;
  /** 拼接成功后回调（父层关弹窗＋刷墙） */
  onDone: () => void;
}> = ({ open, initialOutputs, onClose, onDone }) => {
  const [segs, setSegs] = useState<Seg[]>([]);
  const [tab, setTab] = useState<SegSource>('asset');
  const [kw, setKw] = useState('');
  const [loading, setLoading] = useState(false);
  const [groups, setGroups] = useState<PickerGroup[]>([]);
  const [pickedId, setPickedId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<AssetConcatResult | null>(null);

  const full = segs.length >= 3;

  /** 每次打开重置：初始段＝勾选顺序；清上一次的结果与页签，防止「显示 A 拼的是 B」 */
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
    setTab('asset');
    setKw('');
    setGroups([]);
    setPickedId(null);
    setResult(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const hit = (keyword: string, ...fields: (string | null | undefined)[]) =>
    !keyword || fields.some((f) => (f || '').toLowerCase().includes(keyword.toLowerCase()));

  const fetchGroups = useCallback(async (source: SegSource, keyword: string) => {
    setLoading(true);
    setPickedId(null);
    try {
      let out: PickerGroup[] = [];
      if (source === 'asset') {
        // 素材按批次分组：批次是素材库的组织单位，「按项目」在这里的对应物
        const [assets, batches] = await Promise.all([
          assetApi.listAssets({ page_size: 200 }),
          assetApi.listBatches({ limit: 200 }),
        ]);
        const batchLabel: Record<string, string> = {};
        (batches.items || []).forEach((b) => { batchLabel[b.id] = `${b.code} · ${b.name || '未命名'}`; });
        const byBatch = new Map<string, PickerRow[]>();
        (assets.items || []).forEach((a: AssetItem) => {
          const key = a.batch_id || 'none';
          if (!byBatch.has(key)) byBatch.set(key, []);
          byBatch.get(key)!.push({
            id: a.id,
            label: `${a.code}·${a.title || a.file_name || '未命名'}`,
            duration: a.duration ?? null,
            resolution: a.resolution ?? null,
            disabled: !a.file_key,
          });
        });
        out = Array.from(byBatch.entries())
          .map(([key, rows]) => ({
            key,
            label: key === 'none' ? '未挂批次' : batchLabel[key] || key.slice(0, 8),
            rows,
          }))
          .sort((a, b) => (a.label > b.label ? 1 : -1));
      } else if (source === 'slice') {
        // 切片数据原生就是项目分组：project_name → episodes → outputs。组＝项目，组内行带剧集名
        const data = await variantsApi.listSliceOutputs({ page_size: 200 });
        out = (data.groups || [])
          .map((g) => {
            const rows: PickerRow[] = [];
            (g.episodes || []).forEach((ep) => {
              (ep.outputs || [])
                .filter((o: SliceOutputListItem) => !!o.file_key)
                .forEach((o: SliceOutputListItem) => {
                  rows.push({
                    id: o.id,
                    label: `${ep.episode_title}｜${o.file_name || o.id.slice(0, 8)}`,
                    duration: o.duration,
                    resolution: o.resolution,
                  });
                });
            });
            return { key: g.project_id || g.project_name, label: g.project_name || '未挂项目', rows };
          })
          .filter((g) => g.rows.length);
      } else {
        // 成片按归属素材分组（成片墙的两级视图同一口径）
        const data = await assetApi.listOutputs({ limit: 300 });
        const inSeg = new Set(segs.filter((x) => x.source === 'output').map((x) => x.id));
        const byAsset = new Map<string, PickerRow[]>();
        (data.items || [])
          .filter((o: AssetOutputRow) => o.kind !== 'package' && o.kind !== 'copy' && !inSeg.has(o.id))
          .forEach((o) => {
            const key = o.asset_code || 'none';
            if (!byAsset.has(key)) byAsset.set(key, []);
            byAsset.get(key)!.push({
              id: o.id,
              label: o.file_name || o.id.slice(0, 8),
              duration: o.duration,
              resolution: o.resolution,
            });
          });
        out = Array.from(byAsset.entries())
          .map(([key, rows]) => ({ key, label: key === 'none' ? '未挂素材' : key, rows }))
          .sort((a, b) => (a.label > b.label ? 1 : -1));
      }
      // 搜索：组内条目过滤，空组整组隐藏（kw 在已加载范围过滤）
      const k = keyword.trim().toLowerCase();
      setGroups(
        k
          ? out
              .map((g) => ({ ...g, rows: g.rows.filter((r) => hit(k, String(r.label))) }))
              .filter((g) => g.rows.length)
          : out,
      );
    } catch (e) {
      message.error((e as Error).message || '列表加载失败');
      setGroups([]);
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [segs]);

  useEffect(() => {
    if (!open) return;
    void fetchGroups(tab, '');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tab]);

  const addPicked = () => {
    const flat = groups.flatMap((g) => g.rows);
    const r = flat.find((x) => x.id === pickedId);
    if (!r) return;
    if (segs.length >= 3) {
      message.warning('最多拼 3 段');
      return;
    }
    setSegs((prev) => [
      ...prev,
      {
        key: `${tab}:${r.id}`,
        source: tab,
        id: r.id,
        label: `${SOURCE_LABEL[tab]}·${String(r.label).replace(/^(素材|切片|成片)·/, '')}`,
        duration: r.duration,
        resolution: r.resolution,
      },
    ]);
    setPickedId(null);
    setGroups((prev) => prev.map((g) => ({ ...g, rows: g.rows.filter((x) => x.id !== r.id) })));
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
            <Empty description="先从下面加一段" />
          ) : (
            <Table
              rowKey="key"
              size="small"
              columns={segColumns as never}
              dataSource={segs}
              pagination={false}
            />
          )}
          <div>
            <Segmented
              value={tab}
              onChange={(v) => setTab(v as SegSource)}
              options={[
                { label: '素材库素材', value: 'asset' },
                { label: '切片产物', value: 'slice' },
                { label: '成片', value: 'output' },
              ]}
              disabled={full}
            />
          </div>
          {full ? (
            <Alert type="warning" showIcon message="已经 3 段了，先移除一段再加" />
          ) : (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Space size={8}>
                <Input
                  allowClear
                  placeholder="在各组里搜"
                  style={{ width: 220 }}
                  value={kw}
                  onChange={(e) => {
                    setKw(e.target.value);
                    void fetchGroups(tab, e.target.value);
                  }}
                />
                <Button
                  size="small"
                  type="primary"
                  ghost
                  disabled={!pickedId || loading}
                  onClick={addPicked}
                >
                  加为一段
                </Button>
                <Tooltip title={tab === 'asset' ? '素材按批次分组' : tab === 'slice' ? '切片按项目分组，行里带剧集' : '成片按归属素材分组'}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {tab === 'asset' ? '按批次分组' : tab === 'slice' ? '按项目分组' : '按素材分组'}
                  </Text>
                </Tooltip>
              </Space>
              <GroupedPicker
                groups={groups}
                loading={loading}
                mode="radio"
                selectedIds={pickedId ? [pickedId] : []}
                onSelectionChange={(ids) => setPickedId(ids[0] || null)}
                height={220}
                emptyText={tab === 'slice' ? '没有切片产物（去重工作台切过的才会出现在这里）' : '没有可选内容'}
              />
            </Space>
          )}
        </Space>
      )}
    </Modal>
  );
};

export default OutputComposeModal;
