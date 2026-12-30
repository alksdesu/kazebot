import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AccountWorkspaceSlot } from './accountWorkspaceSlot';
import { PlatformProvider } from '../console/platformContext';
import * as api from '../api/supervisorClient';
import { adoptPlatforms, QQ_NAPCAT, resetPlatforms, type PlatformDescriptor } from '../platforms/registry';
import { useSettingsStore } from '../store/settingsStore';
import { useUnsavedChanges } from '../hooks/useUnsavedChanges';
import { FEISHU } from './consoleSchemaFixture';
import { quietSharedLayer } from './fixtures/accountReplies';
import { accountSectionIds, expandAccountSections } from './fixtures/accountSections';

vi.mock('../api/supervisorClient', async importOriginal => ({
  ...await importOriginal<typeof import('../api/supervisorClient')>(),
  getInstances: vi.fn(), getPlatformAccount: vi.fn(), getPlatformLoginQrcode: vi.fn(),
  createInstance: vi.fn(), deleteInstance: vi.fn(), getInstanceProgress: vi.fn(),
  enterPlatformLoginMode: vi.fn(), switchPlatformAccount: vi.fn(), pinPlatformAccount: vi.fn(), getAccountScope: vi.fn(),
  getShareGroups: vi.fn(), getIdentityLinks: vi.fn(), getPlatformState: vi.fn(), getPlatformRaw: vi.fn(),
}));

const rows: api.ConsoleInstance[] = [
  { id: 'main', label: '主实例', path: '', current: true, idx: 0, accounts: { qq: '1000001' } },
  { id: 'xiaoyu', label: '第二实例', path: '/i/xiaoyu', current: false, idx: 1, accounts: { qq: '1000002' } },
];
const account: api.AccountStatus = { configured: true, reachable: true, is_login: true, online: true, account: '1000001', nick: '当前机器人' };
const plan = (id: string): api.InstancePlan => ({
  id, label: '', idx: 2, prefix: `/i/${id}`, ports: {}, workspace: '/synthetic', accounts: { qq: '' },
});
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

beforeEach(() => {
  expandAccountSections('qq', 'feishu');
  vi.resetAllMocks();
  useSettingsStore.setState({ adminToken: 'current-token', isAuthenticated: true });
  vi.mocked(api.getInstances).mockResolvedValue(rows);
  vi.mocked(api.getPlatformAccount).mockResolvedValue(account);
  vi.mocked(api.getAccountScope).mockResolvedValue({
    current_scope: '1000001', live_scope: '1000001', bot_alive: false, preview: null, ambiguous_sources: [],
  });
  // 同一页上还挂着共享配置那一块，这里只管实例管理，让它报「用不上」收起自己。
  vi.mocked(api.getShareGroups).mockResolvedValue({
    available: false, reason: '这台机器没开共享配置', current: null, groups: [], archives: [],
  });
  quietSharedLayer(api);
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected request')));
  window.history.replaceState(null, '', '/web/?view=settings&tab=qq-account');
});
afterEach(() => { cleanup(); resetPlatforms(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('实例管理入口', () => {
  it.each([
    ['NapCat 未配置', { configured: false }],
    ['NapCat 离线', { configured: true, reachable: false }],
  ])('%s 时仍可进入其他实例，不再显示模板', async (_label, state) => {
    vi.mocked(api.getPlatformAccount).mockResolvedValue(state);
    render(<AccountWorkspaceSlot />);
    expect(await screen.findByRole('heading', { name: '多开实例' })).toBeInTheDocument();
    expect(await screen.findByRole('combobox', { name: '切换实例' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '去它的控制台' })).toHaveAttribute('href', '/i/xiaoyu/web/?view=settings&tab=qq-account');
    expect(screen.queryByText('多实例总览与模板')).not.toBeInTheDocument();
    expect(screen.queryByText('已保存的模板')).not.toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
    expect(api.getInstances).toHaveBeenCalledTimes(1);
  });

  it('实例说明指向下面那块共享配置，那一块就排在多开实例和账号之间', async () => {
    vi.mocked(api.getShareGroups).mockResolvedValue({
      available: true, reason: '', current: null, groups: [], archives: [],
    });
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });

    expect(screen.getByText(/要共用配置见下面的「共享配置」/)).toBeInTheDocument();
    expect(accountSectionIds()).toEqual(['instances', 'share', 'identity', 'channel-qq']);
  });

  it('每行标出实例名和它跑的那个平台加号', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      rows[0], { ...rows[1], accounts: { telegram: '777' } },
    ]);
    render(<AccountWorkspaceSlot />);
    const list = (await screen.findByRole('heading', { name: '多开实例' })).closest('section')!;
    expect(within(list).getByText('main')).toBeInTheDocument();
    expect(within(list).getByText('QQ 1000001')).toBeInTheDocument();
    expect(within(list).getByText('xiaoyu')).toBeInTheDocument();
    // 认不出的平台退回平台 id，不能把账号行整行吞掉。
    expect(within(list).getByText('telegram 777')).toBeInTheDocument();
  });

  it('建了还没扫码登录的实例也要说它跑哪个平台', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([rows[0], { ...rows[1], accounts: { qq: '' } }]);
    render(<AccountWorkspaceSlot />);
    const list = (await screen.findByRole('heading', { name: '多开实例' })).closest('section')!;
    expect(within(list).getByText('QQ · 还没登录')).toBeInTheDocument();
  });

  it('同时跑几个渠道的实例一个渠道写一段，按声明的先后用顿号隔开', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      rows[0], { ...rows[1], accounts: { feishu: 'cli_a1', qq: '1000002' } },
    ]);
    render(<AccountWorkspaceSlot />);
    const list = (await screen.findByRole('heading', { name: '多开实例' })).closest('section')!;
    expect(within(list).getByText('feishu cli_a1、QQ 1000002')).toBeInTheDocument();
  });

  it('几个渠道里还没登的那个照样写出来', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      rows[0], { ...rows[1], accounts: { qq: '1000002', feishu: '' } },
    ]);
    render(<AccountWorkspaceSlot />);
    const list = (await screen.findByRole('heading', { name: '多开实例' })).closest('section')!;
    expect(within(list).getByText('QQ 1000002、feishu · 还没登录')).toBeInTheDocument();
  });

  it('接的是应用而不是号的渠道，没填的时候不说成没登录', async () => {
    adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq']);
    vi.mocked(api.getInstances).mockResolvedValue([
      rows[0], { ...rows[1], accounts: { qq: '1000002', feishu: '' } },
    ]);
    render(<AccountWorkspaceSlot />);
    const list = (await screen.findByRole('heading', { name: '多开实例' })).closest('section')!;
    expect(within(list).getByText(`QQ 1000002、${FEISHU.shortName} · 还没填 App ID`)).toBeInTheDocument();
  });

  it('老后端不给渠道时整行不写 —— 写个牌子说它跑 QQ 可能是错的', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([{ ...rows[1], accounts: {} }]);
    render(<AccountWorkspaceSlot />);
    const row = (await screen.findByText('xiaoyu')).closest('div')!;
    expect(within(row).queryByText(/QQ/)).toBeNull();
    expect(within(row).queryByText(/还没登录/)).toBeNull();
  });

  it('还没建过实例时给出装机命令，也不给建实例的入口', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([]);
    render(<AccountWorkspaceSlot />);
    expect(await screen.findByText('sudo deploy/install_provision.sh <主实例名> <当前QQ号>')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '建实例' })).not.toBeInTheDocument();
  });

  it('账号读取失败不阻塞实例列表，错误保留并可重试', async () => {
    vi.mocked(api.getPlatformAccount).mockRejectedValueOnce(new Error('账号状态读取失败')).mockResolvedValue(account);
    render(<AccountWorkspaceSlot />);
    expect(await screen.findByText('账号状态读取失败')).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: '切换实例' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '刷新账号状态' }));
    expect(await screen.findByText('当前机器人')).toBeInTheDocument();
  });

  it('列表读取失败不冒充未启用多开，重试后恢复', async () => {
    vi.mocked(api.getInstances).mockRejectedValueOnce(new Error('实例读取失败')).mockResolvedValue(rows);
    render(<AccountWorkspaceSlot />);
    expect(await screen.findByText('实例读取失败')).toBeInTheDocument();
    expect(screen.queryByText(/还没启用多开/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '刷新实例列表' }));
    expect(await screen.findByRole('combobox', { name: '切换实例' })).toBeInTheDocument();
    expect(api.getInstances).toHaveBeenCalledTimes(2);
  });

  it('令牌变更时清空旧视图，拒绝旧账号和实例列表的迟到结果', async () => {
    const oldAccount = deferred<api.AccountStatus>();
    const oldRows = deferred<api.ConsoleInstance[]>();
    vi.mocked(api.getPlatformAccount).mockReturnValueOnce(oldAccount.promise).mockResolvedValue({ ...account, nick: '新凭据机器人' });
    vi.mocked(api.getInstances).mockReturnValueOnce(oldRows.promise).mockResolvedValue([{ ...rows[0], label: '新凭据实例' }]);
    render(<AccountWorkspaceSlot />);
    act(() => useSettingsStore.setState({ adminToken: 'new-token' }));
    expect(await screen.findByText('新凭据机器人')).toBeInTheDocument();
    await act(async () => { oldAccount.resolve({ ...account, nick: '旧凭据机器人' }); oldRows.resolve(rows); });
    expect(screen.queryByText('旧凭据机器人')).not.toBeInTheDocument();
    expect(screen.queryByText('第二实例')).not.toBeInTheDocument();
    expect(screen.getByText('新凭据实例')).toBeInTheDocument();
  });

  it('凭据切换 A → B → A 后，第一次 A 的响应仍然失效', async () => {
    const oldAccount = deferred<api.AccountStatus>();
    const oldRows = deferred<api.ConsoleInstance[]>();
    vi.mocked(api.getPlatformAccount).mockReturnValueOnce(oldAccount.promise).mockResolvedValue({ ...account, nick: '最新机器人' });
    vi.mocked(api.getInstances).mockReturnValueOnce(oldRows.promise).mockResolvedValue([{ ...rows[0], label: '最新实例' }]);
    render(<AccountWorkspaceSlot />);
    act(() => useSettingsStore.setState({ adminToken: 'other-token' }));
    await screen.findByText('最新机器人');
    act(() => useSettingsStore.setState({ adminToken: 'current-token' }));
    await screen.findByText('最新实例');
    await act(async () => { oldAccount.resolve({ ...account, nick: '第一轮旧账号' }); oldRows.reject(new Error('第一轮旧错误')); });
    expect(screen.queryByText('第一轮旧账号')).not.toBeInTheDocument();
    expect(screen.queryByText('第一轮旧错误')).not.toBeInTheDocument();
    expect(screen.getByText('最新实例')).toBeInTheDocument();
  });

  it('共享一份实例清单，归属别的实例的 QQ 只能进入其控制台', async () => {
    vi.mocked(api.getPlatformAccount).mockResolvedValue({ ...account, quick_login: [{ account: '1000002', nick: '另一个QQ' }] });
    render(<AccountWorkspaceSlot />);
    const quick = (await screen.findByRole('heading', { name: '快速切换' })).closest('section')!;
    expect(within(quick).getByRole('link', { name: '去它的控制台' })).toHaveAttribute('href', '/i/xiaoyu/web/?view=settings&tab=qq-account');
    expect(within(quick).queryByRole('button', { name: '切到这个号' })).not.toBeInTheDocument();
    expect(api.getInstances).toHaveBeenCalledTimes(1);
  });

  it('快速切换只认账号归属，实例名和号码撞上不算占用', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      rows[0], { id: '1000002', label: '数字名实例', path: '/i/1000002', current: false, idx: 1, accounts: { qq: '2000002' } },
    ]);
    vi.mocked(api.getPlatformAccount).mockResolvedValue({ ...account, quick_login: [{ account: '1000002', nick: '另一个QQ' }] });
    render(<AccountWorkspaceSlot />);
    const quick = (await screen.findByRole('heading', { name: '快速切换' })).closest('section')!;
    expect(within(quick).getByRole('button', { name: '切到这个号' })).toBeEnabled();
    expect(within(quick).queryByRole('link', { name: '去它的控制台' })).not.toBeInTheDocument();
  });

  it('实例清单读取失败时不能绕过账号归属检查进行快速登录', async () => {
    vi.mocked(api.getInstances).mockRejectedValue(new Error('归属未知'));
    vi.mocked(api.getPlatformAccount).mockResolvedValue({ ...account, quick_login: [{ account: '1000002', nick: '另一个QQ' }] });
    render(<AccountWorkspaceSlot />);
    await screen.findByText('归属未知');
    expect(screen.getByRole('button', { name: '切到这个号' })).toBeDisabled();
    expect(screen.getByText(/实例归属尚未确认/)).toBeInTheDocument();
    expect(api.switchPlatformAccount).not.toHaveBeenCalled();
  });

  // 后端读不懂 instances.yaml 时回 503 带原因：当成单实例的话，同一个号就能在两个实例上登。
  it('后端说实例清单读不懂时，实例列表和快速切换都把原因说出来', async () => {
    const reason = '实例清单 /srv/kazebot-data/instances.yaml 读不懂：第 3 行第 31 列：mapping values are not allowed here';
    vi.mocked(api.getInstances).mockRejectedValue(new api.ApiError(503, reason));
    vi.mocked(api.getPlatformAccount).mockResolvedValue({ ...account, quick_login: [{ account: '1000002', nick: '另一个QQ' }] });
    render(<AccountWorkspaceSlot />);

    expect(await screen.findByText(`503 ${reason}`)).toHaveAttribute('role', 'alert');
    expect(screen.queryByText(/还没启用多开/)).toBeNull();
    expect(screen.queryByRole('button', { name: '建实例' })).toBeNull();
    expect(await screen.findByText(
      `实例归属尚未确认：503 ${reason}。查清这些号有没有登在别的实例上之前，不能从这里免扫码切号。`,
    )).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '切到这个号' })).toBeDisabled();
    expect(api.switchPlatformAccount).not.toHaveBeenCalled();
  });

  it('实例整页跳转沿用原生离开保护，未放行时保留实例与草稿', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(<AccountWorkspaceSlot />);
    const select = await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    const link = screen.getByRole('link', { name: '去它的控制台' });
    expect(link).toHaveAttribute('href', '/i/xiaoyu/web/?view=settings&tab=qq-account');
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    expect(confirm).not.toHaveBeenCalled();
    expect(select).toHaveValue('');
    expect(screen.getByRole('textbox', { name: '新实例名' })).toHaveValue('xiaoyu2');
  });

  it.each(['新实例名', '实例备注', '新实例要登录的 QQ 号'])('%s 填了东西就算未保存', async name => {
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name }), { target: { value: '1' } });
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
  });

  it('实例链接保留另开标签能力，不提示丢弃当前页草稿', async () => {
    function Draft() { useUnsavedChanges(true); return null; }
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(<><Draft /><AccountWorkspaceSlot /></>);
    const link = await screen.findByRole('link', { name: '去它的控制台' });
    const click = new MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true, button: 0 });
    let preventedByComponent = true;
    document.addEventListener('click', event => {
      preventedByComponent = event.defaultPrevented;
      event.preventDefault();
    }, { once: true });
    fireEvent(link, click);
    expect(preventedByComponent).toBe(false);
    expect(confirm).not.toHaveBeenCalled();
  });
});

describe('实例创建与归档', () => {
  it('创建只发给当前实例，提交期间冻结输入且不重复发起，失败保留草稿', async () => {
    const pending = deferred<api.InstancePlan>();
    vi.mocked(api.createInstance).mockReturnValue(pending.promise);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    const id = screen.getByRole('textbox', { name: '新实例名' });
    const label = screen.getByRole('textbox', { name: '实例备注' });
    const number = screen.getByRole('textbox', { name: '新实例要登录的 QQ 号' });
    const create = screen.getByRole('button', { name: '建实例' });
    expect(create).toBeDisabled();
    fireEvent.change(id, { target: { value: 'xiaoyu2' } });
    fireEvent.change(label, { target: { value: '新实例备注' } });
    fireEvent.change(number, { target: { value: '1000003' } });
    fireEvent.click(create); fireEvent.click(create);
    expect(id).toBeDisabled(); expect(label).toBeDisabled(); expect(number).toBeDisabled();
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/^建一个新 bot「xiaoyu2」？/));
    expect(api.createInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2', '新实例备注', { qq: '1000003' });
    await act(async () => pending.reject(new Error('创建失败')));
    expect(screen.getByRole('alert')).toHaveTextContent('创建失败');
    expect(id).toHaveValue('xiaoyu2'); expect(label).toHaveValue('新实例备注'); expect(number).toHaveValue('1000003');
    expect(create).toBeEnabled();
  });

  it('留空 QQ 号时不替新实例登记账号，平台照旧要告诉后端', async () => {
    vi.mocked(api.createInstance).mockReturnValue(deferred<api.InstancePlan>().promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    fireEvent.click(screen.getByRole('button', { name: '建实例' }));
    expect(api.createInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2', '', { qq: '' });
  });

  it.each([
    ['Xiaoyu', '', '实例名要以小写字母开头，只用小写字母、数字和下划线，2-32 位'],
    ['bot-2', '', '实例名要以小写字母开头，只用小写字母、数字和下划线，2-32 位'],
    ['stickers', '', '实例名要以小写字母开头，只用小写字母、数字和下划线，2-32 位'],
    ['shared', '', '实例名要以小写字母开头，只用小写字母、数字和下划线，2-32 位'],
    ['xiaoyu', '', '已经有叫这个名字的实例了，换一个。'],
    ['xiaoyu2', '1000002', '这个 QQ 号已经归实例「第二实例」管了，请直接切换到它的控制台。'],
    ['xiaoyu2', '1000001', '这个 QQ 号已经归实例「主实例」管了，请直接切换到它的控制台。'],
  ])('拦住 %s / %s 并说清原因', async (id, number, note) => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: id } });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例要登录的 QQ 号' }), { target: { value: number } });
    fireEvent.click(screen.getByRole('button', { name: '建实例' }));
    expect(api.createInstance).not.toHaveBeenCalled();
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(note);
  });

  it('创建确认取消后没有写请求或清空草稿', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    const id = screen.getByRole('textbox', { name: '新实例名' });
    fireEvent.change(id, { target: { value: 'xiaoyu2' } });
    fireEvent.click(screen.getByRole('button', { name: '建实例' }));
    expect(api.createInstance).not.toHaveBeenCalled();
    expect(id).toHaveValue('xiaoyu2');
  });

  it('按后端定的实例名轮询进度，不用输入框里那个', async () => {
    vi.mocked(api.createInstance).mockResolvedValue(plan('xiaoyu2_1'));
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu2_1', lines: ['建好了'], finished: true, ok: true, detail: '' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: '建实例' })));
    await act(async () => vi.advanceTimersByTimeAsync(2500));
    expect(api.getInstanceProgress).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2_1');
    expect(screen.getByText('实例已建立，请去它自己的控制台扫码登录。')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '新实例名' })).toHaveValue('');
  });

  // 回执读不懂时工作区已经建好、交给 root 侧了：当成没建成的话，人会拿同一个名字再建一次。
  it('建实例的回执读不懂：照填的名字盯进度，说清不用再建', async () => {
    vi.mocked(api.createInstance).mockRejectedValue(new api.ReceiptUnreadable('实例 xiaoyu2 已经开始建，可回执格式不对：缺 ports'));
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu2', lines: ['建好了'], finished: true, ok: true, detail: '' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: '建实例' })));

    expect(screen.getByRole('alert')).toHaveTextContent('实例 xiaoyu2 已经开始建，可回执格式不对：缺 ports。不用再建一次，进度看下面的日志');
    expect(screen.getByRole('textbox', { name: '新实例名' })).toHaveValue('');
    await act(async () => vi.advanceTimersByTimeAsync(2500));
    expect(api.getInstanceProgress).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2');
    expect(screen.getByText('实例已建立，请去它自己的控制台扫码登录。')).toBeInTheDocument();
  });

  it('页面重新打开时从实例清单恢复未完成的创建任务', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      { ...rows[0], provisioning: { id: 'xiaoyu2', lines: ['等 supervisor 应答'], finished: false, ok: false, detail: '', state: 'running', retryable: true, action: 'create' } },
    ]);
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu2', lines: ['已完成'], finished: true, ok: true, detail: '' });
    vi.useFakeTimers();

    render(<AccountWorkspaceSlot />);
    await act(async () => vi.advanceTimersByTimeAsync(2500));

    expect(api.getInstanceProgress).toHaveBeenCalledWith('current-token', 'xiaoyu2');
    expect(screen.getByText('实例已建立，请去它自己的控制台扫码登录。')).toBeInTheDocument();
  });

  it('归档要求准确输入实例名，当前实例和主实例不能被删除', async () => {
    const prompt = vi.spyOn(window, 'prompt').mockReturnValue('xiaoyu9');
    render(<AccountWorkspaceSlot />);
    const remove = await screen.findByRole('button', { name: '停用并归档' });
    expect(screen.getAllByRole('button', { name: '停用并归档' })).toHaveLength(1);
    fireEvent.click(remove);
    expect(prompt).toHaveBeenCalledWith(expect.stringMatching(/^归档实例 第二实例（xiaoyu）？/));
    expect(prompt).toHaveBeenCalledWith(expect.stringContaining('输入这个实例名确认：'));
    expect(api.deleteInstance).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('输入的实例名对不上，没有执行');
    prompt.mockReturnValue(null); fireEvent.click(remove);
    expect(api.deleteInstance).not.toHaveBeenCalled();
  });

  it('归档完成刷新共享实例清单，并显示归档而非新号登录提示', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('xiaoyu');
    vi.mocked(api.deleteInstance).mockResolvedValue();
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu', lines: ['已归档'], finished: true, ok: true, detail: '' });
    render(<AccountWorkspaceSlot />);
    const remove = await screen.findByRole('button', { name: '停用并归档' });
    vi.mocked(api.getInstances).mockResolvedValue([rows[0]]);
    vi.useFakeTimers();
    await act(async () => fireEvent.click(remove));
    await act(async () => vi.advanceTimersByTimeAsync(2500));
    expect(api.deleteInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu');
    expect(api.getInstanceProgress).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu');
    expect(screen.getByText('实例已停用，工作区和聊天记录已归档。')).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: '切换实例' })).not.toBeInTheDocument();
    expect(screen.queryByText('第二实例')).not.toBeInTheDocument();
  });

  it('凭据变更后迟到的创建结果不会启动旧凭据轮询或覆盖新界面', async () => {
    const pending = deferred<api.InstancePlan>();
    vi.mocked(api.createInstance).mockReturnValue(pending.promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    fireEvent.click(screen.getByRole('button', { name: '建实例' }));
    act(() => useSettingsStore.setState({ adminToken: 'new-token' }));
    await waitFor(() => expect(api.getInstances).toHaveBeenCalledWith('new-token'));
    vi.useFakeTimers();
    await act(async () => pending.resolve({ ...plan('xiaoyu2'), label: '旧请求' }));
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(api.getInstanceProgress).not.toHaveBeenCalled();
    expect(screen.queryByText('已提交，等 root 侧接手…')).not.toBeInTheDocument();
  });

  it('归档进度读取失败保留任务并自动重试，不重复提交归档', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('xiaoyu');
    vi.mocked(api.deleteInstance).mockResolvedValue();
    vi.mocked(api.getInstanceProgress).mockRejectedValueOnce(new Error('暂时断线')).mockResolvedValue({ id: 'xiaoyu', lines: ['完成'], finished: true, ok: true, detail: '' });
    render(<AccountWorkspaceSlot />);
    const remove = await screen.findByRole('button', { name: '停用并归档' });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(remove));
    expect(screen.getByRole('status')).toHaveTextContent('部署连接短暂中断，任务仍在后台运行，将自动重试。');
    expect(remove).toBeDisabled();
    await act(async () => vi.advanceTimersByTimeAsync(2500));
    expect(screen.getByText('实例已停用，工作区和聊天记录已归档。')).toBeInTheDocument();
    expect(api.deleteInstance).toHaveBeenCalledTimes(1);
    expect(api.getInstanceProgress).toHaveBeenCalledTimes(2);
  });
});

describe('同时接几个渠道的新实例', () => {
  const mountWithFeishu = async () => {
    adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq']);
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
  };
  const nameIt = (id = 'xiaoyu2') => fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: id } });
  const toggle = (name: string) => fireEvent.click(screen.getByRole('checkbox', { name }));
  const build = () => fireEvent.click(screen.getByRole('button', { name: '建实例' }));

  it('这台机器只装着一个平台时不摆渠道选择', async () => {
    render(<AccountWorkspaceSlot />);
    await screen.findByRole('combobox', { name: '切换实例' });
    expect(screen.queryByRole('group', { name: '新实例接哪几个渠道' })).toBeNull();
  });

  it('装着几个平台时默认照本实例在跑的渠道选，没选的渠道不摆账号栏', async () => {
    await mountWithFeishu();
    const picker = screen.getByRole('group', { name: '新实例接哪几个渠道' });
    expect(within(picker).getByRole('checkbox', { name: 'QQ · NapCat' })).toBeChecked();
    expect(within(picker).getByRole('checkbox', { name: '飞书' })).not.toBeChecked();
    expect(screen.getByRole('textbox', { name: '新实例要登录的 QQ 号' })).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: '新实例的飞书应用 App ID' })).toBeNull();
  });

  it('勾上飞书就多一栏 App ID，各渠道的账号一起交给后端', async () => {
    vi.mocked(api.createInstance).mockReturnValue(deferred<api.InstancePlan>().promise);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('飞书');
    nameIt();
    fireEvent.change(screen.getByRole('textbox', { name: '新实例的飞书应用 App ID' }), { target: { value: ' cli_a1b2 ' } });
    build();

    expect(confirm).toHaveBeenCalledWith(
      '建一个新 bot「xiaoyu2」？\n\n同时接 QQ、飞书这几个渠道。\n会新建 NapCat 容器、systemd 服务和域名路由，约一两分钟。\n'
      + '建好后要去它自己的控制台扫码登录；把飞书应用的 App Secret 写进它工作区的 .env（FEISHU_APP_SECRET），当前这个实例不受影响。',
    );
    expect(api.createInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2', '', { qq: '', feishu: 'cli_a1b2' });
  });

  it('只接飞书的新实例不提 NapCat 容器，也不带 QQ 号', async () => {
    vi.mocked(api.createInstance).mockReturnValue(deferred<api.InstancePlan>().promise);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('QQ · NapCat');
    toggle('飞书');
    nameIt();
    build();

    expect(confirm).toHaveBeenCalledWith(
      '建一个新 bot「xiaoyu2」？\n\n会新建 systemd 服务和域名路由，约一两分钟。\n'
      + '建好后要把飞书应用的 App ID 和 App Secret 写进它工作区的 .env（FEISHU_APP_ID、FEISHU_APP_SECRET），当前这个实例不受影响。',
    );
    expect(api.createInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2', '', { feishu: '' });
  });

  it('一个渠道都不选时不建，说清原因', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('QQ · NapCat');
    nameIt();
    build();

    expect(screen.getByRole('alert')).toHaveTextContent('至少选一个渠道，新实例才有地方说话。');
    expect(confirm).not.toHaveBeenCalled();
    expect(api.createInstance).not.toHaveBeenCalled();
  });

  it('取消勾选的渠道里填过的账号不跟着交上去', async () => {
    vi.mocked(api.createInstance).mockReturnValue(deferred<api.InstancePlan>().promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('飞书');
    fireEvent.change(screen.getByRole('textbox', { name: '新实例的飞书应用 App ID' }), { target: { value: 'cli_a1b2' } });
    toggle('飞书');
    nameIt();
    build();

    expect(api.createInstance).toHaveBeenCalledExactlyOnceWith('current-token', 'xiaoyu2', '', { qq: '' });
  });

  it('飞书应用已经归别的实例时拦下来', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([rows[0], { ...rows[1], accounts: { feishu: 'cli_a1b2' } }]);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('飞书');
    nameIt();
    fireEvent.change(screen.getByRole('textbox', { name: '新实例的飞书应用 App ID' }), { target: { value: 'cli_a1b2' } });
    build();

    expect(screen.getByRole('alert')).toHaveTextContent('这个飞书应用已经归实例「第二实例」管了，请直接切换到它的控制台。');
    expect(confirm).not.toHaveBeenCalled();
    expect(api.createInstance).not.toHaveBeenCalled();
  });

  it('建好的实例接着飞书时交代还差哪一步', async () => {
    vi.mocked(api.createInstance).mockResolvedValue({ ...plan('xiaoyu2'), accounts: { qq: '1000003', feishu: 'cli_a1b2' } });
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu2', lines: ['建好了'], finished: true, ok: true, detail: '' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    toggle('飞书');
    nameIt();
    vi.useFakeTimers();
    await act(async () => build());
    await act(async () => vi.advanceTimersByTimeAsync(2500));

    expect(screen.getByText(
      '实例已建立，请去它自己的控制台扫码登录 1000003；把飞书应用的 App Secret 写进它工作区的 .env（FEISHU_APP_SECRET）。',
    )).toBeInTheDocument();
  });

  it('建好之后清单里登记的渠道比建的时候填的更准', async () => {
    vi.mocked(api.createInstance).mockResolvedValue(plan('xiaoyu2'));
    vi.mocked(api.getInstanceProgress).mockResolvedValue({ id: 'xiaoyu2', lines: ['建好了'], finished: true, ok: true, detail: '' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mountWithFeishu();
    nameIt();
    vi.mocked(api.getInstances).mockResolvedValue([
      ...rows, { id: 'xiaoyu2', label: 'xiaoyu2', path: '/i/xiaoyu2', current: false, idx: 2, accounts: { feishu: '' } },
    ]);
    vi.useFakeTimers();
    await act(async () => build());
    await act(async () => vi.advanceTimersByTimeAsync(2500));

    expect(screen.getByText(
      '实例已建立，请把飞书应用的 App ID 和 App Secret 写进它工作区的 .env（FEISHU_APP_ID、FEISHU_APP_SECRET）。',
    )).toBeInTheDocument();
  });

  it.each([
    ['接着 QQ 的', { qq: '1000002' }, '它的进程会停掉，NapCat 容器会被移除，工作区和聊天记录改名归档'],
    ['只接飞书的', { feishu: 'cli_a1b2' }, '它的进程会停掉，工作区和聊天记录改名归档'],
    // 老后端不登记渠道，只能当它和本实例接的一样。
    ['没登记渠道的', {}, '它的进程会停掉，NapCat 容器会被移除，工作区和聊天记录改名归档'],
  ])('归档%s实例时照它的渠道说要移除什么', async (_label, accounts, sentence) => {
    vi.mocked(api.getInstances).mockResolvedValue([rows[0], { ...rows[1], accounts }]);
    const prompt = vi.spyOn(window, 'prompt').mockReturnValue(null);
    await mountWithFeishu();
    fireEvent.click(screen.getByRole('button', { name: '停用并归档' }));

    expect(prompt).toHaveBeenCalledWith(expect.stringContaining(sentence));
  });

  it('本实例只接飞书时装机命令不带账号参数，新实例默认也接飞书', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([]);
    const view = render(<PlatformProvider platform={FEISHU}><AccountWorkspaceSlot /></PlatformProvider>);
    expect(await screen.findByText('sudo deploy/install_provision.sh <主实例名>')).toBeInTheDocument();

    view.unmount();
    vi.mocked(api.getInstances).mockResolvedValue(rows);
    render(<PlatformProvider platform={FEISHU}><AccountWorkspaceSlot /></PlatformProvider>);
    await screen.findByRole('combobox', { name: '切换实例' });
    expect(screen.getByRole('checkbox', { name: '飞书' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'QQ · NapCat' })).not.toBeChecked();
    expect(screen.getByText('飞书应用的 App ID')).toBeInTheDocument();
  });
});

describe('账号操作请求归属', () => {
  it('旧登录轮询迟到时不能替新凭据固定自动登录账号', async () => {
    const pending = deferred<api.AccountStatus>();
    let oldReads = 0;
    vi.mocked(api.getPlatformAccount).mockImplementation(token => token === 'new-token'
      ? Promise.resolve({ ...account, nick: '新机器人' })
      : oldReads++ ? pending.promise : Promise.resolve({ ...account, is_login: false }));
    vi.useFakeTimers();
    await act(async () => render(<AccountWorkspaceSlot />));
    expect(screen.getByText('未登录')).toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(api.getPlatformAccount).toHaveBeenCalledTimes(2);
    await act(async () => useSettingsStore.setState({ adminToken: 'new-token' }));
    await act(async () => pending.resolve({ ...account, nick: '旧轮询机器人' }));
    expect(api.pinPlatformAccount).not.toHaveBeenCalled();
    expect(screen.getByText('新机器人')).toBeInTheDocument();
    expect(screen.queryByText('旧轮询机器人')).not.toBeInTheDocument();
  });

  it('旧凭据重启请求完成后不应对新账号启动登录轮询', async () => {
    const pending = deferred<void>();
    vi.mocked(api.enterPlatformLoginMode).mockReturnValue(pending.promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<AccountWorkspaceSlot />);
    await screen.findByText('当前机器人');
    fireEvent.click(screen.getByRole('button', { name: '换个号登录' }));
    act(() => useSettingsStore.setState({ adminToken: 'new-token' }));
    await waitFor(() => expect(api.getPlatformAccount).toHaveBeenCalledWith('new-token', 'qq'));
    vi.useFakeTimers();
    await act(async () => pending.resolve());
    await act(async () => vi.advanceTimersByTimeAsync(9000));
    expect(api.getPlatformAccount).toHaveBeenCalledTimes(2);
    expect(api.pinPlatformAccount).not.toHaveBeenCalled();
    expect(screen.queryByRole('heading', { name: '扫码登录' })).not.toBeInTheDocument();
  });
});

// 平台名接中文：「这个 QQ 号」要空格，「这个微信号」不要。
describe('汉字名平台的账号文案', () => {
  const WECHAT: PlatformDescriptor = {
    id: 'wechat',
    displayName: '微信',
    shortName: '微信',
    idShape: 'string',
    channels: [{ name: 'wechat_group', kind: 'group', hashed: true }],
    hasConfig: true,
    hooks: [],
    entrypoints: ['wechat_bot.py'],
    connectionPeer: '微信网关',
    connectionHint: '检查登录状态与出网代理',
  };
  const renderFor = (platform: PlatformDescriptor) => render(
    <PlatformProvider platform={platform}><AccountWorkspaceSlot /></PlatformProvider>,
  );

  it('要登录的号那一栏两处名字都不多空格', async () => {
    renderFor(WECHAT);
    await screen.findByRole('combobox', { name: '切换实例' });

    expect(screen.getByText('要登录的微信号')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '新实例要登录的微信号' })).toBeInTheDocument();
  });

  it('QQ 那两处照旧带空格', async () => {
    renderFor(QQ_NAPCAT);
    await screen.findByRole('combobox', { name: '切换实例' });

    expect(screen.getByText('要登录的 QQ 号')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '新实例要登录的 QQ 号' })).toBeInTheDocument();
  });

  it('账号已经归别的实例时那句也不多空格', async () => {
    vi.mocked(api.getInstances).mockResolvedValue([
      { ...rows[0], accounts: { wechat: '1000001' } }, { ...rows[1], accounts: { wechat: '1000002' } },
    ]);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderFor(WECHAT);
    await screen.findByRole('combobox', { name: '切换实例' });

    fireEvent.change(screen.getByRole('textbox', { name: '新实例名' }), { target: { value: 'xiaoyu2' } });
    fireEvent.change(screen.getByRole('textbox', { name: '新实例要登录的微信号' }), { target: { value: '1000002' } });
    fireEvent.click(screen.getByRole('button', { name: '建实例' }));

    expect(api.createInstance).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('这个微信号已经归实例「第二实例」管了，请直接切换到它的控制台。');
  });
});
