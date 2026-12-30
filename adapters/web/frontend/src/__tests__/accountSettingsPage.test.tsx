import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import * as api from '../api/supervisorClient';
import { GeneralSettingsPage } from '../components/settings/pages/GeneralSettingsPage';
import { getSettingsTab } from '../components/settings/settingsTabs';
import { platformConsoleStore } from '../console/consoleStore';
import { adoptPlatforms, QQ_NAPCAT, resetPlatforms, settlePlatforms, type PlatformDescriptor } from '../platforms/registry';
import { useSettingsStore } from '../store/settingsStore';
import { useViewStore } from '../store/viewStore';
import { FEISHU } from './consoleSchemaFixture';
import { ADAPTER_DOWN, NO_IDENTITY_LINKS } from './fixtures/accountReplies';
import {
  accountSectionBody, accountSectionHeader, accountSectionIds, accountSectionSummary, expandAccountSections, forgetAccountSections,
} from './fixtures/accountSections';

vi.mock('../api/supervisorClient', async importOriginal => ({
  ...await importOriginal<typeof import('../api/supervisorClient')>(),
  checkHealth: vi.fn(), getProviders: vi.fn(),
  getPlatformState: vi.fn(), getPlatformRaw: vi.fn(),
  getInstances: vi.fn(), getPlatformAccount: vi.fn(), getAccountScope: vi.fn(), getShareGroups: vi.fn(),
  getIdentityLinks: vi.fn(),
}));

const account: api.AccountStatus = {
  configured: true, reachable: true, is_login: true, online: true, account: '1000001', nick: '当前机器人',
};
const OTHER: PlatformDescriptor = {
  ...QQ_NAPCAT, id: 'other', displayName: '其他平台', shortName: '其他平台', channels: [], hooks: [],
};
const AccountPage = () => {
  const Page = getSettingsTab('account').Page;
  return <Page />;
};
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
};

beforeEach(() => {
  vi.resetAllMocks();
  localStorage.clear();
  expandAccountSections('qq', 'feishu', 'other');
  window.history.replaceState(null, '', '/web/?view=settings&tab=account');
  useViewStore.setState({ viewMode: 'settings', activeSettingsTab: 'account', activeSettingsSection: '' });
  useSettingsStore.setState({ adminToken: 'current-token', isAuthenticated: true, isConnected: true });
  resetPlatforms();
  adoptPlatforms([QQ_NAPCAT], ['qq']);
  for (const id of ['qq', 'feishu', 'other']) {
    platformConsoleStore(id).setState({ live: null, draft: {}, raw: '', loading: false, loadError: '' });
  }
  vi.mocked(api.checkHealth).mockResolvedValue({ status: 'ok' });
  vi.mocked(api.getProviders).mockResolvedValue({
    active_provider: '', providers: {}, fallbacks: [], node_fallbacks: {}, registered: [], reserved_names: [],
  });
  vi.mocked(api.getPlatformState).mockResolvedValue(ADAPTER_DOWN);
  vi.mocked(api.getPlatformRaw).mockResolvedValue({ content: '', hash: '', exists: false });
  vi.mocked(api.getInstances).mockResolvedValue([
    { id: 'main', label: '主实例', path: '', current: true, idx: 0, accounts: { qq: '1000001' } },
  ]);
  vi.mocked(api.getPlatformAccount).mockResolvedValue(account);
  vi.mocked(api.getAccountScope).mockResolvedValue({
    current_scope: '1000001', live_scope: '', bot_alive: false, preview: null, ambiguous_sources: [],
  });
  vi.mocked(api.getShareGroups).mockResolvedValue({ available: true, reason: '', current: null, groups: [], archives: [] });
  vi.mocked(api.getIdentityLinks).mockResolvedValue(NO_IDENTITY_LINKS);
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  resetPlatforms();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('机器人分组中的账号与连接', () => {
  it('独立页直接显示管理内容，bot 未上报时仍可管理实例、共享配置与账号', async () => {
    render(<AccountPage />);
    expect(await screen.findByText('当前机器人')).toBeVisible();
    expect(screen.getByRole('heading', { name: '账号与连接', level: 1 })).toBeVisible();
    expect(screen.queryByRole('button', { name: '账号与连接' })).not.toBeInTheDocument();
    for (const name of ['多开实例', '共享配置', '跨渠道认人', 'QQ · NapCat']) {
      expect(screen.getByRole('button', { name, expanded: true })).toBeVisible();
    }
    for (const name of ['机器人账号', '快速切换', '记忆归属']) {
      expect(screen.getByRole('heading', { name })).toBeVisible();
    }
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
    expect(api.getAccountScope).toHaveBeenCalledWith('current-token', 'qq', '', undefined);
    expect(api.getInstances).toHaveBeenCalledTimes(1);
    expect(api.getShareGroups).toHaveBeenCalledTimes(1);
  });

  it('尚未确认的平台不会使用默认 QQ 发账号请求，清单到达后显示管理内容', async () => {
    resetPlatforms();
    render(<AccountPage />);
    expect(await screen.findByText('正在读取当前实例的平台…')).toBeVisible();
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    await act(async () => { adoptPlatforms([QQ_NAPCAT], ['qq']); });
    expect(await screen.findByText('当前机器人')).toBeVisible();
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
  });

  it('后端没说跑哪几个、清单里又只有一个平台时仍可管理当前实例', async () => {
    adoptPlatforms([QQ_NAPCAT]);
    render(<AccountPage />);
    expect(await screen.findByText('当前机器人')).toBeVisible();
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
    expect(screen.queryByText(/平台清单没读到/)).toBeNull();
  });

  // 退回内置的那一个平台照旧能管账号，可本实例跑的是不是它是猜的，得说一声。
  it('平台清单没读到时照内置的平台管账号，并交代清单没读到的原因', async () => {
    resetPlatforms();
    settlePlatforms('500 注册表挂了');
    render(<AccountPage />);
    expect(await screen.findByText('当前机器人')).toBeVisible();
    expect(screen.getByText('平台清单没读到：500 注册表挂了。先当本实例跑的是内置的 QQ · NapCat。')).toHaveAttribute('role', 'alert');
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
  });

  it('平台清单有多项但没说本实例跑哪几个时不猜测账号归属', async () => {
    adoptPlatforms([QQ_NAPCAT, OTHER]);
    render(<AccountPage />);
    expect(await screen.findByText('无法确定当前实例的平台，请刷新页面后重试。')).toBeVisible();
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getInstances).not.toHaveBeenCalled();
  });

  it('本实例只跑没有账号运维的平台时照样管共享层，不会误操作 QQ 账号', async () => {
    adoptPlatforms([QQ_NAPCAT, OTHER], ['other']);
    render(<AccountPage />);
    expect(await screen.findByRole('heading', { name: '多开实例' })).toBeVisible();
    expect(screen.getByRole('button', { name: '其他平台', expanded: true })).toBeVisible();
    expect(screen.queryByRole('heading', { name: '机器人账号' })).toBeNull();
    expect(api.getInstances).toHaveBeenCalledTimes(1);
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getAccountScope).not.toHaveBeenCalled();
  });

  // 清单不认得后端说的那个平台时，侧栏宁可全列；账号页不能跟着把 QQ 当成在跑的。
  it('后端说的平台清单里一个都不认得时不会误操作 QQ 账号', async () => {
    adoptPlatforms([QQ_NAPCAT, OTHER], ['missing']);
    render(<AccountPage />);
    expect(await screen.findByText(/无法确定当前实例的平台|尚未提供账号管理界面/)).toBeVisible();
    expect(api.getInstances).not.toHaveBeenCalled();
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getAccountScope).not.toHaveBeenCalled();
  });

  it('QQ 和别的平台一起跑时照样管 QQ 的账号', async () => {
    adoptPlatforms([QQ_NAPCAT, OTHER], ['other', 'qq']);
    render(<AccountPage />);
    expect(await screen.findByText('当前机器人')).toBeVisible();
    expect(screen.getByRole('heading', { name: '机器人账号' })).toBeVisible();
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
    expect(api.getPlatformAccount).not.toHaveBeenCalledWith('current-token', 'other');
  });

  it('令牌尚未通过认证时不挂载管理区或发出账号请求', async () => {
    useSettingsStore.setState({ isAuthenticated: false });
    render(<AccountPage />);
    await act(async () => {});
    expect(screen.queryByRole('heading', { name: '多开实例' })).not.toBeInTheDocument();
    expect(api.getInstances).not.toHaveBeenCalled();
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getShareGroups).not.toHaveBeenCalled();
  });

  it('退出后重新登录，旧令牌迟到的账号响应不能回填到新页面', async () => {
    const old = deferred<api.AccountStatus>();
    vi.mocked(api.getPlatformAccount).mockReturnValueOnce(old.promise);
    render(<AccountPage />);
    await act(async () => {});
    await act(async () => { useSettingsStore.setState({ adminToken: null, isAuthenticated: false }); });
    expect(screen.queryByRole('heading', { name: '多开实例' })).not.toBeInTheDocument();
    await act(async () => { useSettingsStore.setState({ adminToken: 'next-token', isAuthenticated: true }); });
    expect(await screen.findByText('当前机器人')).toBeVisible();
    await act(async () => { old.resolve({ ...account, nick: '旧身份账号' }); });
    expect(screen.queryByText('旧身份账号')).not.toBeInTheDocument();
    expect(api.getPlatformAccount).toHaveBeenLastCalledWith('next-token', 'qq');
  });

  it('离开账号设置后停止账号状态轮询', async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPlatformAccount).mockResolvedValue({ configured: true, reachable: false });
    const page = render(<AccountPage />);
    await act(async () => {});
    expect(api.getPlatformAccount).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(3000); });
    expect(api.getPlatformAccount).toHaveBeenCalledTimes(2);
    page.unmount();
    await act(async () => { vi.advanceTimersByTime(30000); });
    expect(api.getPlatformAccount).toHaveBeenCalledTimes(2);
  });

  it('通用设置不再包含账号管理或发出账号请求', async () => {
    render(<GeneralSettingsPage />);
    await act(async () => {});
    expect(screen.queryByText('账号与连接')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '多开实例' })).not.toBeInTheDocument();
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getInstances).not.toHaveBeenCalled();
  });
});

describe('共享层和渠道层', () => {
  const liveState = (state: NonNullable<api.ConfigLiveState['state']>, stale = false): api.ConfigLiveState => ({
    published: true, stale, applied: true, file: { exists: true, mtime_ns: 1, size: 1 }, state,
  });
  const QQ_ONLINE = liveState({ connected: true, online: true, account: '1000001' });
  const FEISHU_ONLINE = liveState({ connected: true, online: true, account: 'cli_a1b2', runtime: { bot_name: '小助手' } });
  const publish = (states: Record<string, api.ConfigLiveState>) => {
    vi.mocked(api.getPlatformState).mockImplementation(async (_token, platformId) => states[platformId] ?? ADAPTER_DOWN);
  };
  const mount = async (running: string[] = ['qq', 'feishu']) => {
    adoptPlatforms([QQ_NAPCAT, FEISHU, OTHER], running);
    render(<AccountPage />);
    await screen.findByRole('region', { name: '渠道层' });
    await act(async () => {});
  };
  const sectionsIn = (layer: string) => accountSectionIds(screen.getByRole('region', { name: layer }));
  const channel = (platformId: string) => within(accountSectionBody(`channel-${platformId}`));
  const blocks = (platformId: string) => channel(platformId).getAllByRole('heading', { level: 2 }).map((node) => node.textContent);
  const channelLines = () => sectionsIn('渠道层').map(accountSectionSummary);

  it('共享的几块归共享层，每个在跑的渠道在渠道层各占一块', async () => {
    await mount();

    expect(screen.getAllByRole('region').map((node) => node.getAttribute('aria-label'))).toEqual(['共享层', '渠道层']);
    expect(sectionsIn('共享层')).toEqual(['instances', 'share', 'identity']);
    expect(sectionsIn('渠道层')).toEqual(['channel-qq', 'channel-feishu']);
    expect(blocks('qq')).toEqual(['机器人账号', '快速切换', '记忆归属']);
    expect(blocks('feishu')).toEqual(['飞书应用', '应用凭证']);
  });

  it('实例清单和共享配置只读一次，账号接口只发给有账号运维的渠道', async () => {
    await mount();

    expect(api.getInstances).toHaveBeenCalledTimes(1);
    expect(api.getShareGroups).toHaveBeenCalledTimes(1);
    expect(api.getIdentityLinks).toHaveBeenCalledTimes(1);
    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
    expect(api.getPlatformAccount).not.toHaveBeenCalledWith('current-token', 'feishu');
    expect(api.getAccountScope).not.toHaveBeenCalledWith('current-token', 'feishu', expect.anything(), undefined);
  });

  it('每个渠道那一行说它自己的实况，各读各的', async () => {
    publish({ qq: QQ_ONLINE });
    await mount();

    expect(channelLines()).toEqual(['适配进程在线 · NapCat 已连接 · 账号 1000001', '适配进程没在跑']);
    expect(api.getPlatformState).toHaveBeenCalledWith('current-token', 'qq');
    expect(api.getPlatformState).toHaveBeenCalledWith('current-token', 'feishu');
  });

  it('链路连着、登录态掉了的渠道在它那一行说出来', async () => {
    publish({ qq: liveState({ connected: true, online: false, account: '1000001' }), feishu: FEISHU_ONLINE });
    await mount();

    expect(channelLines()).toEqual([
      '适配进程在线 · NapCat 已连接 · 登录态离线 · 账号 1000001',
      '适配进程在线 · 飞书开放平台已连接 · 账号 cli_a1b2',
    ]);
  });

  it('实况读不到时说没读到和原因，不说成适配进程没在跑', async () => {
    vi.mocked(api.getPlatformState).mockImplementation(async (_token, platformId) => {
      if (platformId === 'feishu') throw new Error('502 上游没应答');
      return QQ_ONLINE;
    });
    await mount();

    expect(channelLines()[1]).toBe('实况没读到：502 上游没应答');
    expect(channel('feishu').getByText('实况没读到：502 上游没应答')).toBeVisible();
  });

  it('飞书那一层摆出接的是哪个应用、机器人叫什么、长连接通不通', async () => {
    publish({ feishu: FEISHU_ONLINE });
    await mount();

    const feishu = channel('feishu');
    expect(feishu.getByText('cli_a1b2')).toBeVisible();
    expect(feishu.getByText('小助手')).toBeVisible();
    expect(feishu.getByText('长连接在线')).toBeVisible();
  });

  it.each([
    ['长连接没连上', { connected: false, account: 'cli_a1b2' },
      '长连接没连上 — 检查 App ID 与 App Secret、事件订阅是否选了长连接、应用是否已发布'],
    ['连上了还没认出机器人', { connected: true, online: false, account: 'cli_a1b2' }, '长连接已连上，还没问到机器人是谁'],
    ['认不出机器人且知道原因',
      { connected: true, online: false, account: 'cli_a1b2', runtime: { identity_blocker: '应用还没发布版本' } },
      '长连接已连上，还没问到机器人是谁 — 应用还没发布版本'],
  ])('飞书%s时照实说', async (_label, state, sentence) => {
    publish({ feishu: liveState(state) });
    await mount();

    expect(channel('feishu').getByText(sentence)).toBeVisible();
  });

  it('飞书应用有权限没开时列出是哪几项、各自少了会怎样', async () => {
    const missing_scopes = { 'cardkit:card:write': '审批卡片发不出去', 'im:resource': '发不了图片和文件' };
    publish({ feishu: liveState({ connected: true, online: true, account: 'cli_a1b2', runtime: { missing_scopes } }) });
    await mount();

    const feishu = channel('feishu');
    expect(feishu.getByText(/应用有 2 项权限没开/)).toBeVisible();
    expect(feishu.getByText('cardkit:card:write')).toBeVisible();
    expect(feishu.getByText(/审批卡片发不出去/)).toBeVisible();
    expect(feishu.getByText(/发不了图片和文件/)).toBeVisible();
  });

  it('飞书应用的权限齐了就不占一行', async () => {
    publish({ feishu: liveState({ connected: true, online: true, account: 'cli_a1b2', runtime: { missing_scopes: {} } }) });
    await mount();

    expect(channel('feishu').queryByText(/权限没开/)).toBeNull();
  });

  it('飞书适配进程心跳断了就不照着旧状态说哪项权限没开', async () => {
    const missing_scopes = { 'im:resource': '发不了图片和文件' };
    publish({ feishu: liveState({ connected: true, online: true, account: 'cli_a1b2', runtime: { missing_scopes } }, true) });
    await mount();

    expect(channel('feishu').queryByText(/权限没开/)).toBeNull();
  });

  it('飞书适配进程没在跑时说去找哪个进程，读不到的 App ID 不说成没配', async () => {
    await mount();

    const feishu = channel('feishu');
    expect(feishu.getByText('适配进程（feishu_bot.py）没在跑')).toBeVisible();
    expect(feishu.getByText('适配进程跑起来之后才读得到 App ID')).toBeVisible();
  });

  it('飞书适配进程心跳断了照样留着它最后报的应用', async () => {
    publish({ feishu: { ...FEISHU_ONLINE, stale: true } });
    await mount();

    const feishu = channel('feishu');
    expect(feishu.getByText('适配进程心跳中断')).toBeVisible();
    expect(feishu.getByText('cli_a1b2')).toBeVisible();
  });

  it('应用凭证只说写在哪，页面上没有填密钥的地方', async () => {
    publish({ feishu: FEISHU_ONLINE });
    await mount();

    const credentials = within(screen.getByRole('heading', { name: '应用凭证' }).closest('section')!);
    for (const name of ['FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'feishu.app_secret', 'FEISHU_DOMAIN=lark']) {
      expect(credentials.getByText(name)).toBeVisible();
    }
    expect(credentials.getByText('改完要重启飞书适配进程（feishu_bot.py）才生效。')).toBeVisible();
    expect(credentials.queryByRole('textbox')).toBeNull();
  });

  it('只跑飞书的实例没有扫码、切号和记忆归属', async () => {
    await mount(['feishu']);

    expect(sectionsIn('渠道层')).toEqual(['channel-feishu']);
    for (const name of ['机器人账号', '快速切换', '记忆归属']) {
      expect(screen.queryByRole('heading', { name })).toBeNull();
    }
    expect(api.getPlatformAccount).not.toHaveBeenCalled();
    expect(api.getAccountScope).not.toHaveBeenCalled();
  });

  it('没有自己一套看法的渠道只摆连接实况', async () => {
    await mount(['other']);

    expect(blocks('other')).toEqual(['连接']);
    expect(channel('other').getByText('这个渠道的账号不在控制台里管，这里只看它连没连上。')).toBeVisible();
  });

  it('后端说在跑、平台清单里却没有的渠道要交代管不了', async () => {
    adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq', 'ghost']);
    render(<AccountPage />);

    expect(await screen.findByText('后端说本实例还在跑 ghost，可平台清单里没有，这一页管不了它。')).toHaveAttribute('role', 'alert');
    expect(accountSectionIds(screen.getByRole('region', { name: '渠道层' }))).toEqual(['channel-qq']);
  });

  it('离开页面后不再读各渠道的实况', async () => {
    vi.useFakeTimers();
    adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq', 'feishu']);
    const page = render(<AccountPage />);
    await act(async () => {});
    const reads = vi.mocked(api.getPlatformState).mock.calls.length;
    expect(reads).toBe(2);

    page.unmount();
    await act(async () => { vi.advanceTimersByTime(60_000); });
    expect(api.getPlatformState).toHaveBeenCalledTimes(reads);
  });
});

describe('每一块都能收成一行', () => {
  const QQ_ONLINE: api.ConfigLiveState = {
    published: true, stale: false, applied: true, file: { exists: true, mtime_ns: 1, size: 1 },
    state: { connected: true, online: true, account: '1000001' },
  };
  const GROUP = { name: 'main_persona', members: [], created_at: '', created_by: '' };
  const ALL = ['instances', 'share', 'identity', 'channel-qq', 'channel-feishu'];
  const mount = async () => {
    adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq', 'feishu']);
    const page = render(<AccountPage />);
    await screen.findByRole('region', { name: '渠道层' });
    await act(async () => {});
    return page;
  };
  const expanded = () => ALL.filter((id) => accountSectionHeader(id).getAttribute('aria-expanded') === 'true');
  const toggle = (id: string) => fireEvent.click(accountSectionHeader(id));

  it('头一次打开全收着，一块一行，各说各的实况', async () => {
    forgetAccountSections();
    vi.mocked(api.getPlatformState).mockImplementation(async (_token, platformId) => (platformId === 'qq' ? QQ_ONLINE : ADAPTER_DOWN));
    vi.mocked(api.getInstances).mockResolvedValue([
      { id: 'main', label: '主实例', path: '', current: true, idx: 0, accounts: { qq: '1000001' } },
      { id: 'xiaoyu', label: '第二实例', path: '/i/xiaoyu', current: false, idx: 1, accounts: { qq: '' } },
    ]);
    await mount();

    expect(accountSectionIds()).toEqual(ALL);
    expect(expanded()).toEqual([]);
    expect(ALL.map(accountSectionSummary)).toEqual([
      '2 个实例',
      '没有和别的实例共享',
      '还没有人认到一起',
      '适配进程在线 · NapCat 已连接 · 账号 1000001',
      '适配进程没在跑',
    ]);
    for (const id of ALL) expect(accountSectionBody(id)).not.toBeVisible();
    expect(screen.queryByRole('heading', { name: '机器人账号' })).toBeNull();
  });

  // 分隔线靠「不是容器里的末项」画出来：每块外面再套一层的话，个个都成了末项。
  it('同一层的几块是并排的兄弟节点', async () => {
    await mount();

    for (const layer of ['共享层', '渠道层']) {
      const sections = [...screen.getByRole('region', { name: layer }).querySelectorAll('section[id^="section-"]')];
      expect(new Set(sections.map((node) => node.parentElement)).size).toBe(1);
    }
  });

  it('收着的那几块照样在读实况、在盯账号', async () => {
    forgetAccountSections();
    await mount();

    expect(api.getPlatformAccount).toHaveBeenCalledWith('current-token', 'qq');
    expect(api.getAccountScope).toHaveBeenCalledWith('current-token', 'qq', '', undefined);
    expect(api.getShareGroups).toHaveBeenCalledTimes(1);
    expect(api.getIdentityLinks).toHaveBeenCalledTimes(1);
    expect(api.getPlatformState).toHaveBeenCalledWith('current-token', 'feishu');
  });

  it('点一下展开、再点收起，只动被点的那一块', async () => {
    forgetAccountSections();
    await mount();

    toggle('channel-qq');
    expect(expanded()).toEqual(['channel-qq']);
    expect(screen.getByRole('heading', { name: '机器人账号' })).toBeVisible();
    expect(accountSectionBody('channel-feishu')).not.toBeVisible();

    toggle('channel-qq');
    expect(expanded()).toEqual([]);
    expect(accountSectionBody('channel-qq')).not.toBeVisible();
  });

  it('展开过哪几块这台浏览器记着，离开再回来还是那样', async () => {
    forgetAccountSections();
    const page = await mount();
    toggle('share');
    toggle('channel-feishu');
    page.unmount();

    await mount();
    expect(expanded()).toEqual(['share', 'channel-feishu']);
  });

  it('收起不丢填到一半的东西', async () => {
    await mount();
    const name = () => within(accountSectionBody('instances')).getByRole('textbox', { name: '新实例名', hidden: true });
    fireEvent.change(name(), { target: { value: 'xiaoyu' } });

    toggle('instances');
    expect(accountSectionBody('instances')).not.toBeVisible();
    toggle('instances');

    expect(name()).toHaveValue('xiaoyu');
    expect(name()).toBeVisible();
  });

  it('深链指名的那一块无条件展开，别的照旧收着', async () => {
    forgetAccountSections();
    useViewStore.setState({ activeSettingsSection: 'channel-feishu' });
    await mount();

    expect(expanded()).toEqual(['channel-feishu']);
    expect(screen.getByRole('heading', { name: '应用凭证' })).toBeVisible();
  });

  it.each([
    ['在共享组里', { current: 'main_persona', groups: [GROUP] }, '在共享组「main_persona」里'],
    ['有组但没加入', { groups: [GROUP] }, '没加入共享组，有 1 个可加入'],
    ['这台机器用不了', { available: false, reason: '数据根不支持' }, '这台机器上用不了'],
  ])('共享配置%s时那一行照实说', async (_label, overview, line) => {
    vi.mocked(api.getShareGroups).mockResolvedValue({ available: true, reason: '', current: null, groups: [], archives: [], ...overview });
    await mount();

    expect(accountSectionSummary('share')).toBe(line);
  });

  it('读不到的那几块在自己那一行说没读到', async () => {
    vi.mocked(api.getInstances).mockRejectedValue(new Error('502'));
    vi.mocked(api.getShareGroups).mockRejectedValue(new Error('502'));
    vi.mocked(api.getIdentityLinks).mockRejectedValue(new Error('502'));
    await mount();

    expect(['instances', 'share', 'identity'].map(accountSectionSummary))
      .toEqual(['实例列表没读到', '共享配置没读到', '认人记录没读到']);
  });

  it('认到一起的人数写在跨渠道认人那一行', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue({
      persons: [{
        members: [{ alias: 'UserA', platform: 'qq', display_name: '阿甲' }, { alias: 'UserB', platform: 'feishu', display_name: '阿甲' }],
        linked_at: '', by: 'admin',
      }],
      candidates: [],
    });
    await mount();

    expect(accountSectionSummary('identity')).toBe('1 个人认到了一起');
  });
});
