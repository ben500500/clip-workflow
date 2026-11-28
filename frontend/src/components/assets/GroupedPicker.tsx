import React from 'react';
import { Collapse, Empty, Spin, Table, Tag, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { durationText } from './AssetBits';

const { Text } = Typography;

/**
 * 分组选择列表（2026-11-29 用户口径：「选择切片的时候，你要分组展示，按项目，然后在下面放素材
 * 之类的，其他的也是一样，你不能直接把所有的素材一股脑地展示出来」）。
 *
 * 所有「挑一段/挑几条」的弹窗统一用这个组件：一层可折叠分组（项目／批次／素材号），
 * 组内才是具体条目。radio＝单选（拼接加一段）；checkbox＝多选（钩子一次加几条），
 * 多选时 onChange 回的是**全量**选中 id（组件内部按组并集，父层不用做合并运算）。
 */

export interface PickerRow {
  id: string;
  label: React.ReactNode;
  duration?: number | null;
  resolution?: string | null;
  disabled?: boolean;
}

export interface PickerGroup {
  key: string;
  label: React.ReactNode;
  rows: PickerRow[];
}

interface Props {
  groups: PickerGroup[];
  loading?: boolean;
  mode: 'radio' | 'checkbox';
  selectedIds: string[];
  onSelectionChange: (ids: string[]) => void;
  /** 额外列（剧集/钩子号/归属之类），随行渲染 */
  extraColumn?: { title: string; width?: number; render: (row: PickerRow) => React.ReactNode };
  height?: number;
  emptyText?: string;
}

const GroupedPicker: React.FC<Props> = ({
  groups, loading, mode, selectedIds, onSelectionChange, extraColumn, height = 260, emptyText,
}) => {
  if (loading) return <Spin size="small" style={{ display: 'block', margin: '24px auto' }} />;
  if (!groups.length) return <Empty description={emptyText || '没有可选内容'} />;

  const columns: ColumnsType<PickerRow> = [
    { title: '内容', key: 'label', ellipsis: true, render: (_: unknown, r) => <Text style={{ fontSize: 12 }}>{r.label}</Text> },
    { title: '时长', key: 'duration', width: 76, render: (_: unknown, r) => durationText(r.duration ?? null) },
    { title: '画幅', key: 'resolution', width: 88, render: (_: unknown, r) => r.resolution || '-' },
    ...(extraColumn ? [{ title: extraColumn.title, key: 'extra', width: extraColumn.width ?? 120, render: (_: unknown, r: PickerRow) => extraColumn.render(r) } as ColumnsType<PickerRow>[number]] : []),
  ];

  return (
    <Collapse
      size="small"
      // 默认展开第一组：一线最常选的就是最新项目/最新批次
      defaultActiveKey={groups.slice(0, 1).map((g) => g.key)}
      items={groups.map((g) => {
        const tableIds = new Set(g.rows.map((r) => r.id));
        return {
          key: g.key,
          label: (
            <Text strong style={{ fontSize: 12 }}>
              {g.label}
              <Tag style={{ marginInlineStart: 8, marginInlineEnd: 0 }}>{g.rows.length} 条</Tag>
            </Text>
          ),
          children: (
            <Table
              rowKey="id"
              size="small"
              columns={columns}
              dataSource={g.rows}
              pagination={false}
              scroll={{ y: height }}
              rowSelection={{
                type: mode,
                selectedRowKeys: selectedIds.filter((id) => tableIds.has(id)),
                getCheckboxProps: (r: PickerRow) => ({ disabled: !!r.disabled }),
                onChange: (keys) => {
                  if (mode === 'radio') {
                    onSelectionChange(keys.map(String));
                  } else {
                    // 多选：本组变化后的全量＝（别的组保持原样）∪（本组的新选中）
                    const kept = selectedIds.filter((id) => !tableIds.has(id));
                    onSelectionChange([...kept, ...keys.map(String)]);
                  }
                },
              }}
              locale={{ emptyText: '本组没有条目' }}
            />
          ),
        };
      })}
    />
  );
};

export default GroupedPicker;
