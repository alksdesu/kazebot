// 飞书页。名单里填的是 ou_、oc_ 开头的 ID 而不是数字号码：
// 界面收下了格式不对的，保存后会被 bot 丢掉，看起来像界面把输入吞了。
import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';

import type { ConfigInputRule, PlatformCapability } from '../api/supervisorClient';
import { platformConsoleStore } from '../console/consoleStore';
import { FEISHU_PARTS } from '../console/feishuParts';
import { PlatformProvider } from '../console/platformContext';
import { walkNodes } from '../console/schemaNodes';
import { FEISHU, FEISHU_SCHEMA, FeishuSectionBody } from './consoleSchemaFixture';

// bot 公布的名单规则，逐字照抄 adapters/feishu/live_config.py。
const OPEN_ID_RULE: ConfigInputRule = { kind: 'word', trim: true, pattern: '^ou_[0-9A-Za-z]+$' };
const CHAT_ID_RULE: ConfigInputRule = { kind: 'word', trim: true, pattern: '^oc_[0-9A-Za-z]+$' };

const store = () => platformConsoleStore(FEISHU.id);

const seed = (
  values: Record<string, unknown>,
  inputRules: Record<string, ConfigInputRule> | null = {
    admin_users: OPEN_ID_RULE,
    allowed_chats: CHAT_ID_RULE,
    allowed_private_users: OPEN_ID_RULE,
  },
  capabilities?: PlatformCapability[],
) => {
  store().setState({
    live: {
      published: true,
      applied: true,
      file: { exists: true, mtime_ns: 1, size: 1 },
      state: {
        values,
        paths: Object.fromEntries(Object.entries(FEISHU_SCHEMA.fields).map(([name, field]) => [name, field.path])),
        input_rules: inputRules ?? undefined,
        capabilities,
      },
    },
    draft: {},
  });
};

const type = (placeholder: RegExp, text: string) => {
  const input = screen.getByPlaceholderText(placeholder);
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: 'Enter' });
  return input as HTMLInputElement;
};

const Summary = ({ section }: { section: string }) => {
  const Part = FEISHU_PARTS[section]?.Summary;
  if (!Part) throw new Error(`飞书页没有 ${section} 分区的摘要`);
  return <PlatformProvider platform={FEISHU}><Part /></PlatformProvider>;
};

beforeEach(() => {
  store().setState({ live: null, draft: {} });
});

describe('the admin list takes open_ids', () => {
  it('stages an id in the shape the bot accepts', () => {
    seed({ admin_users: [] });
    render(<FeishuSectionBody id="permissions" />);

    const input = type(/open_id/, ' ou_a1B2 ');

    expect(store().getState().draft.admin_users).toEqual(['ou_a1B2']);
    expect(input.value).toBe('');
  });

  it('keeps a malformed entry in the box and says why it was not added', () => {
    seed({ admin_users: [] });
    render(<FeishuSectionBody id="permissions" />);

    const input = type(/open_id/, '10001');

    expect(store().getState().draft.admin_users).toBeUndefined();
    expect(input.value).toBe('10001');
    expect(screen.getByText('格式不对，没有加进去')).toBeInTheDocument();
  });

  it('drops the complaint as soon as the entry is edited', () => {
    seed({ admin_users: [] });
    render(<FeishuSectionBody id="permissions" />);
    const input = type(/open_id/, '10001');

    fireEvent.change(input, { target: { value: 'ou_' } });

    expect(screen.queryByText('格式不对，没有加进去')).not.toBeInTheDocument();
  });

  it('stays locked until the bot publishes the rule', () => {
    // 旧 bot 不公布规则：放行的话收什么全凭前端猜。
    seed({ admin_users: [] }, null);
    render(<FeishuSectionBody id="permissions" />);

    expect(screen.getByPlaceholderText(/没公布词表规则/)).toBeDisabled();
  });
});

describe('the group list takes chat_ids', () => {
  it('refuses an open_id where a chat_id belongs', () => {
    seed({ allowed_chats: [], allowed_private_users: [] });
    render(<FeishuSectionBody id="channels" />);

    type(/chat_id/, 'ou_a1B2');

    expect(store().getState().draft.allowed_chats).toBeUndefined();
  });
});

describe('the collapsed sections say what is in effect', () => {
  it('reads an empty list as no limit rather than nobody', () => {
    seed({ allowed_chats: [], allowed_private_users: [] });
    render(<Summary section="channels" />);

    expect(screen.getByText('所在的群都说话 · 私聊不设名单')).toBeInTheDocument();
  });

  it('counts the lists once they narrow things down', () => {
    seed({ allowed_chats: ['oc_a', 'oc_b'], allowed_private_users: ['ou_a'] });
    render(<Summary section="channels" />);

    expect(screen.getByText('只在 2 个群说话 · 私聊仅名单 1 人')).toBeInTheDocument();
  });

  it('warns when nobody can approve anything', () => {
    seed({ admin_users: [] });
    render(<Summary section="permissions" />);

    expect(screen.getByText('没有管理员')).toBeInTheDocument();
  });

  it('sums up what the bot sends', () => {
    seed({
      message_limit: 4000, max_reply_parts: 8, enable_reactions: false, enable_working_mark: true,
      enable_task_card: false, enable_reply_charts: true, enable_text_with_images: false,
      enable_image_grid: false,
    });
    render(<Summary section="output" />);

    expect(screen.getByText(
      '单条 ≤ 4000 字 · 一次最多 8 条 · 写完再发 · 任务卡关 · 图表开 · 图文分开 · 拼图关 · 表态关 · 处理中提示开',
    )).toBeInTheDocument();
  });

  it('says so when replies show up while they are written', () => {
    seed({
      message_limit: 4000, max_reply_parts: 0, enable_reply_streaming: true, enable_reactions: true,
      enable_working_mark: false,
    });
    render(<Summary section="output" />);

    expect(screen.getByText(
      '单条 ≤ 4000 字 · 条数不限 · 边写边显示 · 任务卡开 · 图表开 · 图文同条 · 拼图开 · 表态开 · 处理中提示关',
    )).toBeInTheDocument();
  });

  it('says which of the group extras are on', () => {
    seed({ enable_echo: true, enable_preempt: false });
    render(<Summary section="interaction" />);

    expect(screen.getByText('复读开 · 抢答关')).toBeInTheDocument();
  });

  it('says whether messages queue and how much of a group is kept', () => {
    seed({ enable_queue: true, queue_workers: 2, group_history_max: 30 });
    render(<Summary section="link" />);

    expect(screen.getByText('队列 2 个 worker · 每群缓存 30 条')).toBeInTheDocument();
  });

  it('reads no queue and no history as exactly that', () => {
    seed({ enable_queue: false, queue_workers: 2, group_history_max: 0 });
    render(<Summary section="link" />);

    expect(screen.getByText('不排队 · 不缓存群历史')).toBeInTheDocument();
  });
});

// 逐字照抄 adapters/_shared/capability.py 公布出来的形状。
const CLEAR_MEMORY: PlatformCapability = {
  key: 'clear_memory',
  name: '清空群记忆',
  desc: '清掉某个群的对话记忆。给到群主时只能清他自己那个群。',
  default: 'admin',
  group_scoped: true,
  grants: ['off', 'admin', 'owner', 'group_admin'],
};

describe('who may do what is drawn from what the bot publishes', () => {
  it('stages the grant that was picked', () => {
    seed({ admin_users: [], grant_clear_memory: 'admin' }, undefined, [CLEAR_MEMORY]);
    render(<FeishuSectionBody id="permissions" />);

    fireEvent.click(screen.getByRole('button', { name: '加群主' }));

    expect(store().getState().draft.grant_clear_memory).toBe('owner');
  });

  it('says the list has not arrived instead of showing an empty block', () => {
    // 旧 bot 不公布能力清单：空着的话像是这个平台没有能力可调。
    seed({ admin_users: [] });
    render(<FeishuSectionBody id="permissions" />);

    expect(screen.getByText(/还没公布能力清单/)).toBeInTheDocument();
  });
});

describe('every custom block the backend layout names is drawn', () => {
  it('has a component for each one', () => {
    // 布局点了名、前端没登记的块会在页面上无声缺席。
    const named = FEISHU_SCHEMA.sections.flatMap((section) =>
      [...walkNodes(section.nodes)].filter((node) => node.kind === 'custom').map((node) => [section.id, node.name] as const));

    expect(named.length).toBeGreaterThan(0);
    for (const [section, name] of named) {
      expect(FEISHU_PARTS[section]?.components?.[name as string], `${section}.${name}`).toBeTypeOf('function');
    }
  });
});
