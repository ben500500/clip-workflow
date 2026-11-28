import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Empty, Input, Modal, Segmented, Space, Spin, Table, Tag, Typography, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined } from '@ant-design/icons';
import {
  assetApi,
  type AssetConcatSegment,
  type AssetConcatResult,
  type AssetItem,
  type AssetOutput,
} from '../../api/assets';
import { variantsApi, type SliceOutputListItem } from '../../api/variants';
import { durationText } from './AssetBits';

const { Text } = Typography;

type SegSource = AssetConcatSegment['source'];

interface Seg {
  /** 列表 key（去重/排序用，≠ 行 id：同一行可以同批加两次吗——按 id 去重，同一行只进一次） */
  key: string;
  source: SegSource;
  id: string;
  label: string;
  duration: number | null;
  resolution: string | null;
  /** 缩略图直链（只有成片段有现成首帧） */
  thumb: string | null;
}

const SOURCE_LABEL: Record<SegSource, string> = {
  output: '成片',
  asset: '素材',
  slice: '切片',
};

const SOURCE_COLOR: Record<SegSource, string> = {
  output: 'geekblue',
  asset: 'purple',
  slice: 'cyan',
};

/**
 * 成片墙「转去拼接」弹窗（2026-11-28，接力包 1128-asset-output-compose §9A）。
 *
 * 一句话：把勾选的成片（1～2 条，顺序＝勾选顺序）作为初始段，弹窗里可以再加一段
 * （切片产物 / 素材库素材 / 另一条成片，总数 2～3），提交 `POST /assets/concat {segments}`。
 * 排在最前的段决定成品画幅；跨素材组装不点亮任何素材的 `stage_compose`（后端口径）。
 * 老入口（素材抽屉里的 `AssetComposeModal`）一行不动，两形态互斥不混用。
 */
const OutputComposeModal: React.FC<{
  open: boolean;
  /** 成片墙勾选的成片（1～2 条，勾选顺序＝初始段顺序）；kind=package/copy 不会出现在墙的勾选里（按钮置灰） */
  initialOutputs: AssetOutput[];
  onClose: () => void;
  /** 拼接成功后回调（父层关弹窗＋刷墙） */
  onDone: () => void;
}> = ({ open, initialOutputs, onClose, onDone }) => {
  const [segs, setSegs] = useState<Seg[]>([]);
  const [tab, setTab] = useState<SegSource>('asset');
  const [kw, setKw] = useState('');
  const [rows, setRows] = useState<(AssetItem | SliceOutputListItem | AssetOutput)[]>([]);
  const [loading, setLoading] = useState(false);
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
        thumb: o.thumb_url ?? null,
      })),
    );
    setTab('asset');
    setKw('');
    setRows([]);
    setPickedId(null);
    setResult(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const fetchRows = useCallback(
    async (source: SegSource, keyword: string) => {
      setLoading(true);
      setPickedId(null);
      try {
        if (source === 'asset') {
          const data = await assetApi.listAssets({
            keyword: keyword || undefined,
            // 没文件的（链接素材还没回源）拼不了，但别藏——一线要先知道是这条、要去解析
            page_size: 50,
          });
          setRows(data.items || []);
        } else if (source === 'slice') {
          const data = await variantsApi.listSliceOutputs({ keyword: keyword || undefined, page_size: 100 });
          const flat = (data.groups || [])
            .flatMap((g) => g.episodes || [])
            .flatMap((ep) => ep.outputs || [])
            .filter((o) => !!o.file_key);
          setRows(flat);
        } else {
          const data = await assetApi.listOutputs({ limit: 300 });
          // 交付包/副本不是视频；已在段里的成片别再出现（同一条加两次没有意义）
          const inSeg = new Set(segs.filter((x) => x.source === 'output').map((x) => x.id));
          setRows((data.items || []).filter((o) => o.kind !== 'package' && o.kind !== 'copy' && !inSeg.has(o.id)));
        }
      } catch (e) {
        message.error((e as Error).message || '列表加载失败');
        setRows([]);
      } finally {
        setLoading(false);
      }
    },
    [segs],
  );

  useEffect(() => {
    if (!open) return;
    void fetchRows(tab, '');
    // 打开/换页签时拉一次；搜索防抖由输入框 onChange 直接调 fetchRows(kw)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tab]);

  const rowId = (r: AssetItem | SliceOutputListItem | AssetOutput): string => r.id;
  const rowLabel = (r: AssetItem | SliceOutputListItem | AssetOutput): string => {
    if ((r as AssetItem).code) return `素材·${(r as AssetItem).code}·${(r as AssetItem).title || (r as AssetItem).file_name || '未命名'}`;
    if ((r as SliceOutputListItem).file_name !== undefined && (r as SliceOutputListItem).task_id !== undefined) {
      return `切片·${(r as SliceOutputListItem).file_name || r.id}`;
    }
    return `成片·${(r as AssetOutput).file_name || r.id.slice(0, 8)}`;
  };
  const rowDuration = (r: AssetItem | SliceOutputListItem | AssetOutput): number | null =>
    (r.duration ?? null) as number | null;
  const rowResolution = (r: AssetItem | SliceOutputListItem | AssetOutput): string | null =>
    (r.resolution ?? null) as string | null;

  const addPicked = () => {
    const r = rows.find((x) => rowId(x) === pickedId);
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
        label: rowLabel(r),
        duration: rowDuration(r),
        resolution: rowResolution(r),
        thumb: (r as AssetOutput).thumb_url ?? null,
      },
    ]);
    setPickedId(null);
    setRows((prev) => prev.filter((x) => rowId(x) !== r.id));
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
      { title: '时长', dataIndex: 'duration', width: 76, render: (v: number | null) => durationText(v) },
      { title: '画幅', dataIndex: 'resolution', width: 92, render: (v: string | null) => v || '-' },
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

  const pickColumns: ColumnsType<AssetItem | SliceOutputListItem | AssetOutput> = [
    {
      title: '内容',
      key: 'label',
      ellipsis: true,
      render: (_: unknown, r) => <Text style={{ fontSize: 12 }}>{rowLabel(r)}</Text>,
    },
    { title: '时长', key: 'duration', width: 76, render: (_: unknown, r) => durationText(rowDuration(r)) },
    { title: '画幅', key: 'resolution', width: 92, render: (_: unknown, r) => rowResolution(r) || '-' },
  ];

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
                <Input.Search
                  allowClear
                  placeholder="搜一下"
                  style={{ width: 220 }}
                  onSearch={(v) => void fetchRows(tab, v.trim())}
                  onChange={(e) => setKw(e.target.value)}
                  value={kw}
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
              </Space>
              <Table
                rowKey="id"
                size="small"
                loading={loading}
                columns={pickColumns}
                dataSource={rows}
                pagination={{ pageSize: 6, size: 'small', showSizeChanger: false }}
                rowSelection={{ type: 'radio', selectedRowKeys: pickedId ? [pickedId] : [], onChange: (k) => setPickedId((k[0] as string) || null) }}
                locale={{ emptyText: <Spin size="small" /> }}
                scroll={{ y: 240 }}
              />
            </Space>
          )}
        </Space>
      )}
    </Modal>
  );
};

export default OutputComposeModal;
