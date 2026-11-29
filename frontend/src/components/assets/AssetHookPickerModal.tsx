import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Modal, Segmented, Space, Spin, Tag, Typography, message } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { assetApi, type AssetOutput, type AssetOutputPreviewResult } from '../../api/assets';
import { durationText } from './AssetBits';
import GroupedPicker, { type PickerGroup, type PickerRow } from './GroupedPicker';

const { Text } = Typography;

/**
 * 「从成片墙选」钩子挑选弹窗（2026-11-28，接力包 1128-asset-output-compose §9B）。
 *
 * 一句话：成片墙的豆包成片 → 勾选（1～10 条，多选保序）→ 后端同桶复制进 `hook/`
 * （`assetApi.outputsAsHook`）→ 返回的 key 直接并进切片详情的 `hookVideoKeys`。
 * 加入后就是普通钩子：混搭模式、片头片尾、生成数量全部照旧生效。
 *
 * 两条必须写在界面上的事实（设计 §2.1 读码核实）：
 * - 钩子在切片时按成品档位重转后**整段拼入，不截短**——勾了 >10s 的成片当钩子，
 *   成品就是「10s 预滚 + 正片」，所以给一行橙色提示，不静默；
 * - 同一支成片已在钩子里（按返回 key 的原名对不上，按 output id 对）→ 行置灰，不加第二次。
 */
const AssetHookPickerModal: React.FC<{
  open: boolean;
  /** 已在钩子里的成片 id（防重复加） */
  existingOutputIds: string[];
  /** 加入成功：交回可直接塞进 hookVideoKeys 的 key/名字＋来源 output_id（父层记防重） */
  onAdd: (items: { key: string; name: string; output_id: string }[]) => void;
  onClose: () => void;
}> = ({ open, existingOutputIds, onAdd, onClose }) => {

  const [loading, setLoading] = useState(false);
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  const [groups, setGroups] = useState<PickerGroup[]>([]);
  const rawById = useRef(new Map<string, AssetOutput>());
  // 11-29 用户口径：① 成片要能**预览**（像成片墙一样点开就播）② 能筛「本人的」成片
  const [ownerView, setOwnerView] = useState<'all' | 'me'>('all');
  const [preview, setPreview] = useState<{ output: AssetOutput; url: string } | null>(null);
  const fetchRows = useCallback(async (owner: 'all' | 'me' = 'all') => {
    setLoading(true);
    try {
      const data = await assetApi.listOutputs({ limit: 300, owner });
      // 交付包/文案文件不是视频；没有 file_key 的复制不了
      // 11-29 用户口径：按归属素材分组展示，不平铺（与拼接弹窗同一规矩）
      const usable = (data.items || []).filter((o) => o.kind !== 'package' && o.kind !== 'copy' && !!o.file_key);
      const byAsset = new Map<string, PickerRow[]>();
      usable.forEach((o) => {
        const key = o.asset_code || 'none';
        if (!byAsset.has(key)) byAsset.set(key, []);
        // 2026-11-29 用户口径「没有直接的图片预览」：行首直接放预览图（80x45），
        // 有帧直链就显示，没帧画「无预览图」占位——别让一线只看文件名猜内容
        byAsset.get(key)!.push({
          id: o.id,
          label: (
            <Space size={8}>
              {o.thumb_url ? (
                <img
                  src={o.thumb_url}
                  alt=""
                  style={{ width: 80, height: 45, objectFit: 'cover', borderRadius: 4, display: 'block' }}
                />
              ) : (
                <div style={{ width: 80, height: 45, background: '#f0f0f0', borderRadius: 4, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <Text type="secondary" style={{ fontSize: 10 }}>无预览图</Text>
                </div>
              )}
              <Text style={{ fontSize: 12 }}>{o.file_name || o.id.slice(0, 8)}</Text>
            </Space>
          ),
          duration: o.duration,
          resolution: o.resolution,
          disabled: existingOutputIds.includes(o.id),
        });
      });
      rawById.current = new Map(usable.map((o) => [o.id, o] as const));
      setGroups(
        Array.from(byAsset.entries())
          .map(([key, rows]) => {
            // 2026-11-29 用户口径「不要只是一个编号，把后面的标题也带上」：
            // 组标题＝素材号｜素材标题（截 18 字防长标题撑爆组头）；行仍是成片文件名
            const title = usable.find((o) => (o.asset_code || 'none') === key)?.asset_title ?? null;
            const short = title ? (title.length > 18 ? `${title.slice(0, 18)}…` : title) : null;
            return {
              key,
              label: key === 'none' ? '未挂素材' : `${key}｜${short || '未命名'}`,
              rows,
            };
          })
          .sort((a, b) => (a.label > b.label ? 1 : -1)),
      );
    } catch (e) {
      message.error((e as Error).message || '成片列表读取失败');
      setGroups([]);
    } finally {
      setLoading(false);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(existingOutputIds)]);
  useEffect(() => {
    if (open) {
      setPicked([]);
      void fetchRows(ownerView);
    }
  }, [open, ownerView, fetchRows]);

  const existing = new Set(existingOutputIds);
  const allRows = useMemo(() => groups.flatMap((g) => g.rows), [groups]);
  const rowsById = useMemo(() => new Map(allRows.map((r) => [r.id, rawById.current.get(r.id)] as const)), [allRows]);
  const pickedRows = allRows.filter((r) => picked.includes(r.id));
  const tooLong = pickedRows.some((r) => (r.duration ?? 0) > 10);

  const add = async () => {
    if (!picked.length) return;
    setBusy(true);
    try {
      const res = await assetApi.outputsAsHook(picked);
      onAdd(res.items.map((x) => ({ key: x.file_key, name: x.file_name, output_id: x.output_id })));
      message.success(res.message || '已加入钩子');
    } catch (e) {
      message.error((e as Error).message || '加钩子没成', 8);
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<AssetOutput> = [
    {
      title: '成片',
      dataIndex: 'file_name',
      ellipsis: true,
      render: (v: string | null, r) => (
        <Space size={8}>
          {r.thumb_url ? (
            <img
              src={r.thumb_url}
              alt=""
              style={{ width: 80, height: 45, objectFit: 'cover', borderRadius: 4, display: 'block' }}
            />
          ) : (
            <div style={{ width: 80, height: 45, background: '#f0f0f0', borderRadius: 4, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
              <Text type="secondary" style={{ fontSize: 10 }}>无预览图</Text>
            </div>
          )}
          <Text style={{ fontSize: 12 }}>{v || r.id.slice(0, 8)}</Text>
        </Space>
      ),
    },
    { title: '时长', dataIndex: 'duration', width: 72, render: (v: number | null) => durationText(v) },
    { title: '画幅', dataIndex: 'resolution', width: 88, render: (v: string | null) => v || '-' },
    {
      title: '钩子号',
      dataIndex: 'hook_code',
      width: 84,
      render: (v: string | null) => (v ? <Tag style={{ marginInlineEnd: 0 }}>{v}</Tag> : <Text type="secondary">—</Text>),
    },
  ];

  return (
    <Modal
      open={open}
      width={720}
      title="从成片墙选钩子：勾选豆包成片，复制一份当钩子"
      onCancel={onClose}
      destroyOnClose
      footer={
        <Space>
          <Text type="secondary" style={{ fontSize: 12 }}>
            加入后与手传的钩子混在一起用；复制不移动，原成片不受影响
          </Text>
          <Button onClick={onClose}>取消</Button>
          <Button type="primary" loading={busy} disabled={!picked.length} onClick={() => void add()}>
            加入钩子（{picked.length}）
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {tooLong && (
          <Alert
            type="warning"
            showIcon
            message="勾选里有超过 10 秒的成片——钩子会整段拼在片头，不会自动截短"
            description="要短钩子就去成片墙挑短的，或先确认成品时长变长是可接受的。"
          />
        )}
        <Space size={8} style={{ marginBottom: 8 }}>
          <Segmented
            size="small"
            value={ownerView}
            onChange={(v) => setOwnerView(v as 'all' | 'me')}
            options={[{ label: '全部', value: 'all' }, { label: '本人的', value: 'me' }]}
          />
          <Text type="secondary" style={{ fontSize: 12 }}>点「预览」直接看片再决定加不加</Text>
        </Space>
        <GroupedPicker
          groups={groups}
          loading={loading}
          mode="checkbox"
          selectedIds={picked}
          onSelectionChange={setPicked}
          height={300}
          extraColumn={{
            title: '预览',
            width: 84,
            render: (row) => (
              <Button
                size="small"
                type="link"
                style={{ padding: 0 }}
                onClick={async () => {
                  const out = rowsById.get(row.id);
                  if (!out) return;
                  try {
                    const res = await assetApi.previewOutput(out.id) as AssetOutputPreviewResult;
                    setPreview({ output: out, url: res.url });
                  } catch (e) {
                    message.error((e as Error).message || '预览打不开');
                  }
                }}
              >
                预览
              </Button>
            ),
          }}
          emptyText="成片墙还没有可当钩子的成片"
        />
        <Modal
          open={!!preview}
          title={preview?.output.file_name || '预览'}
          width={720}
          footer={null}
          onCancel={() => setPreview(null)}
          destroyOnClose
        >
          {preview && (
            <video src={preview.url} controls autoPlay style={{ width: '100%', maxHeight: 460, background: '#000' }} />
          )}
        </Modal>
        {!!existingOutputIds.length && (
          <Text type="secondary" style={{ fontSize: 12 }}>
            灰掉的 {existingOutputIds.length} 条已经在钩子里了，不会重复加。
          </Text>
        )}
      </Space>
    </Modal>
  );
};

export default AssetHookPickerModal;
