// 链路实况读 live 状态约定里的顶层几项，不读平台 runtime 里自己的同名字段。
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { ReactNode } from 'react';

import type { ConfigLiveState } from '../api/supervisorClient';
import { ConnectionCard } from '../console/ConnectionCard';
import { platformConsoleStore, readAdapterProcess, readLinkFacts, type ConsoleState } from '../console/consoleStore';
import { joinNotes, nameBetween, nameWith } from '../console/format';
import { QueueFacts, RecoveryFacts } from '../console/LinkFacts';
import { PlatformProvider } from '../console/platformContext';
import { AccountSummary } from '../console/sectionSummaries';
import { QQ_NAPCAT, type PlatformDescriptor } from '../platforms/registry';
import { appendSentence } from '../utils/sentence';

// 后端新出的平台：前端没登记过，连接卡上的两行名字全从描述里来。
const OTHERCHAT: PlatformDescriptor = {
  id: 'otherchat',
  displayName: 'OtherChat',
  shortName: 'Other',
  idShape: 'string',
  channels: [{ name: 'other_group', kind: 'group', hashed: true }],
  hasConfig: true,
  hooks: [],
  entrypoints: [],
  connectionPeer: 'OtherChat 网关',
  connectionHint: '检查网关地址与接入密钥',
};

// 简称和对端都是中文的平台：接中文时不该多一个空格。
const WECHAT: PlatformDescriptor = {
  id: 'wechat',
  displayName: '微信',
  shortName: '微信',
  idShape: 'string',
  channels: [{ name: 'wechat_group', kind: 'group', hashed: true }],
  hasConfig: true,
  hooks: [],
  entrypoints: [],
  connectionPeer: '微信网关',
  connectionHint: '检查扫码状态',
};

const live = (state: NonNullable<ConfigLiveState['state']>, stale = false): ConfigLiveState => ({
  published: true,
  stale,
  applied: true,
  file: { exists: true, mtime_ns: 1, size: 1 },
  state,
});

const inQq = (child: ReactNode) => render(<PlatformProvider platform={QQ_NAPCAT}>{child}</PlatformProvider>);

const inPlatform = (platform: PlatformDescriptor, child: ReactNode) =>
  render(<PlatformProvider platform={platform}>{child}</PlatformProvider>);

const seed = (value: ConfigLiveState | null) => platformConsoleStore('qq').setState({ live: value });

const seedFor = (platformId: string, value: ConfigLiveState | null) =>
  platformConsoleStore(platformId).setState({ live: value });

beforeEach(() => {
  seed(null);
  seedFor('otherchat', null);
  seedFor('wechat', null);
});
afterEach(cleanup);

// 「NapCat 已连接」要空格，「平台已连接」不要 —— 中英之间空一格，中文之间空就是错字。
describe('名字后面接一句中文', () => {
  it('拉丁字母或数字结尾时隔一个空格', () => {
    expect(nameWith('NapCat', '已连接')).toBe('NapCat 已连接');
    expect(nameWith('QQ', '适配进程')).toBe('QQ 适配进程');
    expect(nameWith('OneBot11', '已连接')).toBe('OneBot11 已连接');
  });

  it('汉字结尾时直接连上', () => {
    expect(nameWith('平台', '已连接')).toBe('平台已连接');
    expect(nameWith('微信', '适配进程')).toBe('微信适配进程');
    expect(nameWith('OtherChat 网关', '未连接')).toBe('OtherChat 网关未连接');
  });

  it('全角标点结尾也算中文那一侧', () => {
    expect(nameWith('主号（备）', '已连接')).toBe('主号（备）已连接');
    expect(nameWith('网关！', '未连接')).toBe('网关！未连接');
    expect(nameWith('网关。', '已连接')).toBe('网关。已连接');
    expect(nameWith('「主号」', '已连接')).toBe('「主号」已连接');
  });

  it('名字是空的就只剩那句话，不留一个先导空格', () => {
    expect(nameWith('', '已连接')).toBe('已连接');
  });

  it('那句话是空的就只剩名字，不留一个尾随空格', () => {
    expect(nameWith('NapCat', '')).toBe('NapCat');
    expect(nameWith('微信', '')).toBe('微信');
    expect(nameWith('', '')).toBe('');
  });

  it('扩展区的汉字占两个 UTF-16 单元，按码点判才认得出来', () => {
    expect(nameWith('\u{20BB7}号', '已连接')).toBe('\u{20BB7}号已连接');
    expect(nameWith('网关\u{20BB7}', '已连接')).toBe('网关\u{20BB7}已连接');
    expect(nameWith('\u{20000}', '未连接')).toBe('\u{20000}未连接');
    expect(nameWith('\u{30EDE}', '已连接')).toBe('\u{30EDE}已连接');
  });

  it('整个名字只有一个代理对字符时，两边都按码点判', () => {
    expect(nameWith('\u{20BB7}', '已连接')).toBe('\u{20BB7}已连接');
    expect(nameWith('\u{1F680}', '已连接')).toBe('\u{1F680} 已连接');
  });

  it('emoji 和别的非中文符号按拉丁那边处理', () => {
    expect(nameWith('网关🚀', '已连接')).toBe('网关🚀 已连接');
    expect(nameWith('gateway-1', '已连接')).toBe('gateway-1 已连接');
    expect(nameWith('Кот', '已连接')).toBe('Кот 已连接');
    // 半角间隔号是拉丁扩展里的，和全角标点不是一回事。
    expect(nameWith('QQ·NapCat·', '已连接')).toBe('QQ·NapCat· 已连接');
  });
});

// 「这个 QQ 号」要空格，「这个微信号」不要：名字夹在两段中文中间，两边各按它挨着的那一头判。
describe('名字夹在两段中文之间', () => {
  it('拉丁名两边各空一个', () => {
    expect(nameBetween('这个', 'QQ', '号')).toBe('这个 QQ 号');
    expect(nameBetween('启动', 'OtherChat', '的适配器进程')).toBe('启动 OtherChat 的适配器进程');
  });

  it('汉字名两边都不空', () => {
    expect(nameBetween('这个', '微信', '号')).toBe('这个微信号');
    expect(nameBetween('启动', '保险库', '的适配器进程')).toBe('启动保险库的适配器进程');
  });

  it('首尾各判各的', () => {
    expect(nameBetween('这个', 'QQ群', '里')).toBe('这个 QQ群里');
    expect(nameBetween('这个', '微信 Work', '号')).toBe('这个微信 Work 号');
  });

  it('前半段是空的就不留先导空格', () => {
    expect(nameBetween('', 'QQ', '号')).toBe('QQ 号');
    expect(nameBetween('', '微信', '号')).toBe('微信号');
  });

  it('后半段是空的就到名字为止', () => {
    expect(nameBetween('这个', 'QQ', '')).toBe('这个 QQ');
    expect(nameBetween('这个', '微信', '')).toBe('这个微信');
  });

  it('名字是空的两段直接接上', () => {
    expect(nameBetween('这个', '', '号')).toBe('这个号');
  });

  it('扩展区的汉字开头也按码点判', () => {
    expect(nameBetween('这个', '\u{20BB7}号', '群')).toBe('这个\u{20BB7}号群');
    expect(nameBetween('这个', '\u{1F680}Chat', '号')).toBe('这个 \u{1F680}Chat 号');
  });
});

// 写回的警告和认账的结论各说各的，拼在一行给人看；哪一句空着都不能留一个孤零零的分号。
describe('几句交代连成一段', () => {
  it('用「；」连起来', () => {
    expect(joinNotes('原文认不出，整份文件重写了', '已保存，正在等在跑的 bot 换上新文件…'))
      .toBe('原文认不出，整份文件重写了；已保存，正在等在跑的 bot 换上新文件…');
    expect(joinNotes('甲', '乙', '丙')).toBe('甲；乙；丙');
  });

  it('空的那几句跳过，不留多余的分号', () => {
    expect(joinNotes('', '已保存。')).toBe('已保存。');
    expect(joinNotes('已保存。', '')).toBe('已保存。');
    expect(joinNotes('甲', '', '丙')).toBe('甲；丙');
  });

  it('全是空的就什么都不剩', () => {
    expect(joinNotes()).toBe('');
    expect(joinNotes('')).toBe('');
    expect(joinNotes('', '')).toBe('');
  });
});

// 写完的那句还在，紧跟着重读失败的原因接在它后面：中间少个句号两句就粘成一句，同一个原因连报两次不能叠。
describe('在已有的一句后面再接一句', () => {
  it('前一句没收尾就先补个句号', () => {
    expect(appendSentence('已保存角色字段：danbooru', '503 拉不到绘图配置'))
      .toBe('已保存角色字段：danbooru。503 拉不到绘图配置');
    expect(appendSentence('工具已重载，序号 7', '加载工具失败')).toBe('工具已重载，序号 7。加载工具失败');
  });

  it('前一句已经收了尾就直接接上', () => {
    expect(appendSentence('API 配置已保存。', '503 拉不到绘图配置')).toBe('API 配置已保存。503 拉不到绘图配置');
    expect(appendSentence('这份配置写不进去！', '503 拉不到绘图配置')).toBe('这份配置写不进去！503 拉不到绘图配置');
    expect(appendSentence('改的是哪一份配置？', '503 拉不到绘图配置')).toBe('改的是哪一份配置？503 拉不到绘图配置');
  });

  it('前一句是空的就只剩后一句，不补先导句号', () => {
    expect(appendSentence('', '503 拉不到绘图配置')).toBe('503 拉不到绘图配置');
  });

  it('后一句是空的就只剩前一句，不补尾随句号', () => {
    expect(appendSentence('已保存角色字段：danbooru', '')).toBe('已保存角色字段：danbooru');
    expect(appendSentence('API 配置已保存。', '')).toBe('API 配置已保存。');
  });

  it('两边都空就什么都不剩', () => {
    expect(appendSentence('', '')).toBe('');
  });

  it('同一个原因连报两次不叠加', () => {
    const once = appendSentence('API 配置已保存。', '503 拉不到绘图配置');
    expect(once).toBe('API 配置已保存。503 拉不到绘图配置');
    expect(appendSentence(once, '503 拉不到绘图配置')).toBe(once);
    expect(appendSentence(appendSentence(once, '503 拉不到绘图配置'), '503 拉不到绘图配置')).toBe(once);
  });

  it('按句去重，不是按后缀', () => {
    // 「失败」是「加载A失败」的后缀却不是同一句，吞掉它就把真正的新原因吃了。
    expect(appendSentence('加载A失败', '失败')).toBe('加载A失败。失败');
    expect(appendSentence('工具已创建，请在右栏编辑 Python 脚本。', '脚本')).toBe(
      '工具已创建，请在右栏编辑 Python 脚本。脚本',
    );
  });

  it('要接的几句全说过了就一句不接', () => {
    expect(appendSentence('读不到清单。连不上 supervisor', '读不到清单。连不上 supervisor')).toBe(
      '读不到清单。连不上 supervisor',
    );
    // 说过的顺序不同也算说过。
    expect(appendSentence('读不到清单。连不上 supervisor', '连不上 supervisor。读不到清单')).toBe(
      '读不到清单。连不上 supervisor',
    );
  });

  it('只要有一句没说过，整段都接上', () => {
    expect(appendSentence('读不到清单', '读不到清单。连不上 supervisor')).toBe(
      '读不到清单。读不到清单。连不上 supervisor',
    );
  });

  it('句末标点是哪一个都算同一句', () => {
    expect(appendSentence('这份配置写不进去！', '这份配置写不进去')).toBe('这份配置写不进去！');
    expect(appendSentence('改的是哪一份配置？', '改的是哪一份配置')).toBe('改的是哪一份配置？');
  });
});

describe('连接卡', () => {
  it('按约定里的 connected 报平台那一段', () => {
    seed(live({ connected: true, runtime: { pid: 42 } }));
    inQq(<ConnectionCard />);

    expect(screen.getByText('已连接')).toBeTruthy();
    expect(screen.getByText('pid 42')).toBeTruthy();
  });

  it('没报 connected 就是没连上', () => {
    seed(live({ runtime: { pid: 42 } }));
    inQq(<ConnectionCard />);

    expect(screen.getByText('未连接')).toBeTruthy();
  });

  it('心跳断了平台那一段无从判断，说的是心跳中断不是没在跑', () => {
    seed(live({ connected: true }, true));
    inQq(<ConnectionCard />);

    expect(screen.getByText('心跳中断')).toBeTruthy();
    expect(screen.getByText('未知')).toBeTruthy();
    expect(screen.getByText('适配进程心跳中断，这一项无从判断')).toBeTruthy();
    expect(screen.queryByText('适配进程没在跑，这一项无从判断')).toBeNull();
  });

  it('连上了就把账号摆出来，没报账号的只说已连接', () => {
    seed(live({ connected: true, account: '10001' }));
    const view = inQq(<ConnectionCard />);
    expect(screen.getByText('账号 10001')).toBeTruthy();

    view.unmount();
    seed(live({ connected: true }));
    inQq(<ConnectionCard />);

    expect(screen.queryByText(/^账号 /)).toBeNull();
  });

  it('两行名字都从平台描述里来，QQ 的还是原来那两个', () => {
    seed(live({ connected: true }));
    inQq(<ConnectionCard />);

    expect(screen.getByText('QQ 适配进程')).toBeTruthy();
    expect(screen.getByText('NapCat')).toBeTruthy();
  });

  it('换个平台就换个叫法，不再写死 QQ 和 NapCat', () => {
    seedFor('otherchat', live({ connected: true }));
    inPlatform(OTHERCHAT, <ConnectionCard />);

    expect(screen.getByText('Other 适配进程')).toBeTruthy();
    expect(screen.getByText('OtherChat 网关')).toBeTruthy();
  });

  it('简称是中文时「适配进程」直接连上，不夹一个空格', () => {
    seedFor('wechat', live({ connected: true }));
    inPlatform(WECHAT, <ConnectionCard />);

    expect(screen.getByText('微信适配进程')).toBeTruthy();
    expect(screen.queryByText('微信 适配进程')).toBeNull();
  });

  it('平台没说连的是谁，那一行就叫「平台」', () => {
    seedFor('otherchat', live({ connected: true }));
    inPlatform({ ...OTHERCHAT, connectionPeer: '' }, <ConnectionCard />);

    expect(screen.getByText('平台')).toBeTruthy();
  });

  it('进程在跑但没连上时，把这个平台该先查什么摆出来', () => {
    seedFor('otherchat', live({ connected: false }));
    inPlatform(OTHERCHAT, <ConnectionCard />);

    expect(screen.getByText('未连接')).toBeTruthy();
    expect(screen.getByText('检查网关地址与接入密钥')).toBeTruthy();
  });

  it('连上了就不再提示查什么，进程没在跑时这一项无从判断', () => {
    seedFor('otherchat', live({ connected: true }));
    const view = inPlatform(OTHERCHAT, <ConnectionCard />);
    expect(screen.queryByText('检查网关地址与接入密钥')).toBeNull();

    view.unmount();
    seedFor('otherchat', null);
    inPlatform(OTHERCHAT, <ConnectionCard />);

    expect(screen.getByText('适配进程没在跑，这一项无从判断')).toBeTruthy();
    expect(screen.queryByText('检查网关地址与接入密钥')).toBeNull();
  });
});

describe('账号分区的摘要', () => {
  it('在线时说 NapCat 连没连上', () => {
    seed(live({ connected: true }));
    inQq(<AccountSummary />);

    expect(screen.getByText('适配进程在线 · NapCat 已连接')).toBeTruthy();
  });

  it('没连上照实说', () => {
    seed(live({ connected: false }));
    inQq(<AccountSummary />);

    expect(screen.getByText('适配进程在线 · NapCat 未连接')).toBeTruthy();
  });

  it('别的平台按它自己的对端说，对端以汉字收尾就不留空格', () => {
    seedFor('otherchat', live({ connected: true }));
    inPlatform(OTHERCHAT, <AccountSummary />);

    expect(screen.getByText('适配进程在线 · OtherChat 网关已连接')).toBeTruthy();
  });

  it('平台没说连的是谁，摘要里也叫「平台」', () => {
    seedFor('otherchat', live({ connected: false }));
    inPlatform({ ...OTHERCHAT, connectionPeer: '' }, <AccountSummary />);

    expect(screen.getByText('适配进程在线 · 平台未连接')).toBeTruthy();
  });

  // 连着 OneBot 不等于 QQ 还登着：被踢下线时链路照样是通的。
  it('链路连着、登录态掉了要说出来', () => {
    seed(live({ connected: true, online: false }));
    inQq(<AccountSummary />);

    expect(screen.getByText('适配进程在线 · NapCat 已连接 · 登录态离线')).toBeTruthy();
  });

  it('没连上时不再另说登录态', () => {
    seed(live({ connected: false, online: false }));
    inQq(<AccountSummary />);

    expect(screen.getByText('适配进程在线 · NapCat 未连接')).toBeTruthy();
  });

  it('心跳断了、没在跑各说各的', () => {
    seed(live({ connected: true }, true));
    const view = inQq(<AccountSummary />);
    expect(screen.getByText('适配进程心跳中断')).toBeTruthy();

    view.unmount();
    seed({ published: false, file: { exists: false, mtime_ns: 0, size: 0 } });
    inQq(<AccountSummary />);
    expect(screen.getByText('适配进程没在跑')).toBeTruthy();
  });
});

describe('适配进程的处境', () => {
  const processOf = (value: ConfigLiveState | null) => readAdapterProcess({ live: value } as unknown as ConsoleState);

  it('一次都没读回来是不知道，不是没在跑', () => {
    expect(processOf(null)).toBe('unknown');
  });

  it('没公布实况是没在跑，公布了但心跳断了是失联，其余是在线', () => {
    expect(processOf({ published: false, file: { exists: false, mtime_ns: 0, size: 0 } })).toBe('down');
    expect(processOf(live({}, true))).toBe('stale');
    expect(processOf(live({}))).toBe('live');
  });
});

describe('队列实况', () => {
  it('积压条数取约定里的 backlog', () => {
    seed(live({
      backlog: 3,
      values: { enable_queue: true, queue_workers: 2 },
      runtime: { queue_workers_running: 2 },
    }));
    inQq(<QueueFacts />);

    expect(screen.getByText(/队列里积压 3 条/)).toBeTruthy();
  });
});

describe('掉线恢复实况', () => {
  it('在线时报预算用量', () => {
    seed(live({
      connected: true, online: true, account: '10001',
      values: { recovery_enabled: true, recovery_daily_limit: 3 },
      recovery: { state: 'idle', note: '', last_action: '', last_action_at: 0, actions_used_24h: 1 },
    }));
    inQq(<RecoveryFacts />);

    expect(screen.getByText(/登录态在线。24 小时内已用 1\/3 次自动登录/)).toBeTruthy();
  });

  it('离线时说出原因、恢复状态和备注', () => {
    seed(live({
      connected: true, online: false, account: '10001', offline_reason: 'session_invalid',
      values: { recovery_enabled: true, recovery_daily_limit: 3 },
      recovery: { state: 'exhausted', note: '24 小时内已自动登录 3 次，到预算上限 3', last_action: 'quick_relogin', last_action_at: 1, actions_used_24h: 3 },
    }));
    inQq(<RecoveryFacts />);

    expect(screen.getByText(/登录态被服务端注销/)).toBeTruthy();
    expect(screen.getByText(/预算用完，等人处理：24 小时内已自动登录 3 次/)).toBeTruthy();
  });

  it('自动恢复关着时不报预算', () => {
    seed(live({
      connected: true, online: true, account: '10001',
      values: { recovery_enabled: false, recovery_daily_limit: 3 },
    }));
    inQq(<RecoveryFacts />);

    expect(screen.getByText(/自动恢复已关闭/)).toBeTruthy();
  });

  it('没连上 NapCat 时只说没连上', () => {
    seed(live({ connected: false }));
    inQq(<RecoveryFacts />);

    expect(screen.getByText('还没连上 NapCat。')).toBeTruthy();
  });
});

describe('readLinkFacts', () => {
  const read = (state: NonNullable<ConfigLiveState['state']>) =>
    readLinkFacts({ live: live(state) } as unknown as ConsoleState);
  const empty = {
    connected: false, online: false, offline_reason: '', last_offline_at: 0,
    recovery: { state: '', note: '', last_action: '', last_action_at: 0, actions_used_24h: 0 },
    account: '', backlog: 0,
  };

  it('读出链路三项，没公布 online 的旧 bot 按 connected 算', () => {
    expect(read({ connected: true, account: '10001', backlog: 4 })).toEqual({
      ...empty, connected: true, online: true, account: '10001', backlog: 4,
    });
  });

  it('连着 OneBot 但登录态不在时 online 为假，并带出原因与恢复处境', () => {
    expect(read({
      connected: true, online: false, offline_reason: 'session_invalid', last_offline_at: 1700000000,
      recovery: { state: 'relogin', note: '正在快速登录 10001', last_action: 'quick_relogin', last_action_at: 1700000005, actions_used_24h: 1 },
      account: '10001', backlog: 0,
    })).toEqual({
      ...empty, connected: true, online: false, offline_reason: 'session_invalid', last_offline_at: 1700000000,
      recovery: { state: 'relogin', note: '正在快速登录 10001', last_action: 'quick_relogin', last_action_at: 1700000005, actions_used_24h: 1 },
      account: '10001',
    });
  });

  it('没连上时 online 一定为假', () => {
    expect(read({ connected: false, online: true }).online).toBe(false);
  });

  it('形状不对的值当没有', () => {
    const odd = {
      connected: 'yes', account: 10001, backlog: -2, online: 'true', offline_reason: 7, last_offline_at: 'now',
      recovery: { state: 1, actions_used_24h: 'two' },
    } as unknown as NonNullable<ConfigLiveState['state']>;
    expect(read(odd)).toEqual(empty);
    const junk = { backlog: 'many', recovery: 'nope' } as unknown as NonNullable<ConfigLiveState['state']>;
    expect(read(junk).backlog).toBe(0);
    expect(read(junk).recovery).toEqual(empty.recovery);
  });

  it('bot 没公布时全是空的', () => {
    expect(readLinkFacts({ live: null } as unknown as ConsoleState)).toEqual(empty);
  });
});
