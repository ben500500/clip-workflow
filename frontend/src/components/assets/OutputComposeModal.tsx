import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Collapse, Empty, Input, Modal, Radio, Space, Spin, Tag, Typography, message,
} from 'antd';
import { assetApi } from '../../api/assets';
import { projectApi } from '../../api/projects';
import type { Episode, Project } from '../../types';

const { Text } = Typography;

/** 项目 → 剧集 树节点（切片系统，主线前端同源） */
interface ProjectNode extends Project {
  eps: Episode[];
}

/**
 * 成片墙「转去拼接」（2026-11-29 用户口径改版）：
 *
 * 勾选豆包成片 → 点「转去拼接」→ outputsAsHook 把成片**复制**进 hook/ 前缀（服务端同桶复制）
 * → 并进 localStorage.hook_video_<剧集id>（EpisodeDetail 挂载即恢复，与那边「从成片墙选」同一套键）
 * → window.location.assign('/episodes/<id>') 跳到切片详情页（同源，主线前端接管），
 *   拼接方式（混搭/片头片尾/生成数量）让用户在那边自己选。
 *
 * 素材库这边**不自建拼接弹窗**——拼接逻辑全在切片线，这里只做「转交」。
 */
const OutputComposeModal: React.FC<{
  open: boolean;
  /** 成片墙勾选的成片 id（1~10 条，后端 outputs_as_hook 上限一致） */
  outputIds: string[];
  onClose: () => void;
  /** 跳转前回调（父层关弹窗/清勾选） */
  onDone: () => void;
}> = ({ open, outputIds, onClose, onDone }) => {
  const [projects, setProjects] = useState<ProjectNode[]>([]);
  const [loading, setLoading] = useState(false);
  const [kw, setKw] = useState('');
  const [pickedEp, setPickedEp] = useState<{ id: string; title: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setPickedEp(null);
    setKw('');
    setLoading(true);
    // 项目→剧集两段拉（项目量少，全量展开成树；剧集不筛状态——没切过的集也能当拼接目标）
    projectApi.getList({ page_size: 200 })
      .then(async (list) => {
        const nodes = await Promise.all(list.items.map(async (p) => {
          try {
            const eps = await projectApi.getEpisodes(p.id);
            return { ...p, eps: eps.items };
          } catch {
            return { ...p, eps: [] };
          }
        }));
        setProjects(nodes.filter((p) => p.eps.length));
      })
      .catch(() => setProjects([]))
      .finally(() => setLoading(false));
  }, [open]);

  const filtered = useMemo(() => {
    const k = kw.trim().toLowerCase();
    if (!k) return projects;
    return projects
      .map((p) => ({
        ...p,
        eps: p.eps.filter((e) => (e.title || '').toLowerCase().includes(k)),
      }))
      .filter((p) => p.eps.length || p.name.toLowerCase().includes(k));
  }, [projects, kw]);

  const jump = async () => {
    if (!pickedEp) return;
    setBusy(true);
    try {
      const res = await assetApi.outputsAsHook(outputIds);
      // 与 EpisodeDetail 的钩子持久化同一套键：挂载时恢复，钩子直接出现在钩子区
      const epKey = `hook_video_${pickedEp.id}`;
      const prev = JSON.parse(localStorage.getItem(epKey) || '{"keys":[],"names":[]}');
      const keys: string[] = [...(prev.keys || []), ...res.items.map((x: { file_key: string }) => x.file_key)];
      const names: string[] = [...(prev.names || []), ...res.items.map((x: { file_name: string }) => x.file_name)];
      localStorage.setItem(epKey, JSON.stringify({ keys, names }));
      onDone();
      // 同源跨前端跳转：主线前端（location /）接管 /episodes/:id
      window.location.assign(`/episodes/${pickedEp.id}`);
    } catch (e) {
      message.error((e as Error).message || '转去拼接失败', 8);
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      width={640}
      title="转去拼接：选要拼到的剧集"
      onCancel={onClose}
      destroyOnHidden
      footer={
        <Space>
          <Button onClick={onClose}>取消</Button>
          <Button type="primary" loading={busy} disabled={!pickedEp} onClick={() => void jump()}>
            去切片详情拼接
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message={`已选 ${outputIds.length} 条成片，跳过去就是钩子`}
          description="成片复制为该剧集的钩子素材，拼接方式在切片详情页自己选。"
        />
        <Input allowClear placeholder="搜项目/剧集" value={kw} onChange={(e) => setKw(e.target.value)} />
        {loading ? (
          <Spin size="small" style={{ display: 'block', margin: '20px auto' }} />
        ) : !filtered.length ? (
          <Empty description="切片线还没有项目/剧集" />
        ) : (
          <Collapse
            size="small"
            // 全部默认折叠（用户口径）
            items={filtered.map((p) => ({
              key: p.id,
              label: (
                <Text strong style={{ fontSize: 12 }}>
                  {p.name}
                  <Tag style={{ marginInlineStart: 8, marginInlineEnd: 0 }}>{p.eps.length} 集</Tag>
                </Text>
              ),
              children: (
                <Radio.Group
                  value={pickedEp?.id}
                  onChange={(e) => {
                    const ep = p.eps.find((x) => x.id === e.target.value);
                    setPickedEp(ep ? { id: ep.id, title: ep.title || `剧集 ${ep.id.slice(0, 8)}` } : null);
                  }}
                >
                  <Space direction="vertical" size={4} style={{ width: '100%' }}>
                    {[...p.eps]
                      .sort((a, b) => (a.episode_no ?? 0) - (b.episode_no ?? 0))
                      .map((e) => (
                        <Radio key={e.id} value={e.id} style={{ fontSize: 12 }}>
                          {e.title || `剧集 ${e.id.slice(0, 8)}`}
                        </Radio>
                      ))}
                  </Space>
                </Radio.Group>
              ),
            }))}
          />
        )}
      </Space>
    </Modal>
  );
};

export default OutputComposeModal;
