// 跨渠道认人：认到一起的人、手动关联和摘出来。
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import * as api from '../api/supervisorClient';
import { IdentityLinks } from '../console/IdentityLinks';
import { adoptPlatforms, QQ_NAPCAT, resetPlatforms } from '../platforms/registry';
import { FEISHU } from './consoleSchemaFixture';
import { expandAccountSections, InAccountSections } from './fixtures/accountSections';

vi.mock('../api/supervisorClient', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api/supervisorClient')>()),
  getIdentityLinks: vi.fn(), linkIdentities: vi.fn(), unlinkIdentity: vi.fn(),
}));

const candidate = (alias: string, platform: string, display_name: string, linked = false): api.IdentityCandidate => ({
  alias, platform, display_name, last_seen: '2026-11-29T00:00:00+00:00', linked,
});
const A = candidate('UserA', 'qq', '阿甲');
const B = candidate('UserB', 'qq', '');
const K = candidate('UserK', 'feishu', 'Kay');
const unlinked: api.IdentityOverview = { persons: [], candidates: [A, B, K] };
const linked: api.IdentityOverview = {
  persons: [{
    members: [
      { alias: 'UserA', platform: 'qq', display_name: '阿甲' },
      { alias: 'UserK', platform: 'feishu', display_name: 'Kay' },
    ],
    linked_at: '2026-11-29T08:00:00+00:00',
    by: 'admin',
  }],
  candidates: [{ ...A, linked: true }, B, { ...K, linked: true }],
};
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

const mount = async () => { await act(async () => { render(<IdentityLinks token="admin-token" />, { wrapper: InAccountSections }); }); };
const firstPick = () => screen.getByRole('combobox', { name: '要关联的第一个身份' });
const secondPick = () => screen.getByRole('combobox', { name: '要关联的第二个身份' });
const optionsOf = (select: HTMLElement) => within(select).getAllByRole('option').map((node) => node.textContent);
const pick = (first: string, second: string) => {
  fireEvent.change(firstPick(), { target: { value: first } });
  fireEvent.change(secondPick(), { target: { value: second } });
};
const linkButton = () => screen.getByRole('button', { name: '认成同一个人' });

beforeEach(() => {
  expandAccountSections();
  vi.resetAllMocks();
  adoptPlatforms([QQ_NAPCAT, FEISHU], ['qq', 'feishu']);
  vi.mocked(api.getIdentityLinks).mockResolvedValue(unlinked);
});
afterEach(() => { cleanup(); resetPlatforms(); vi.restoreAllMocks(); });

describe('认人记录', () => {
  it('读回来之前说正在读取，不先摆空名单', async () => {
    vi.mocked(api.getIdentityLinks).mockReturnValue(new Promise(() => {}));
    await mount();

    expect(screen.getByText('正在读取认人记录…')).toBeInTheDocument();
    expect(screen.queryByText(/还没有认到一起的身份/)).toBeNull();
    expect(screen.queryByRole('button', { name: '认成同一个人' })).toBeNull();
  });

  it('读不到时说原因，刷新后恢复', async () => {
    vi.mocked(api.getIdentityLinks).mockRejectedValueOnce(new Error('503 认人记录读不懂')).mockResolvedValue(linked);
    await mount();

    expect(screen.getByRole('alert')).toHaveTextContent('503 认人记录读不懂');
    expect(screen.queryByText(/还没有认到一起的身份/)).toBeNull();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '刷新认人记录' })); });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('QQ · 阿甲（UserA）')).toBeInTheDocument();
  });

  it('还没人认过时教本人怎么自己认', async () => {
    await mount();

    expect(screen.getByText(/本人可以自己认：在一个渠道私聊 bot 发「\/绑定身份」拿一次性码/)).toBeInTheDocument();
  });

  it('认到一起的人一个身份一枚，写平台、名字和别名，交代是谁在什么时候认的', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue(linked);
    await mount();

    const person = screen.getByText('QQ · 阿甲（UserA）').closest('li')!;
    expect(within(person).getByText('飞书 · Kay（UserK）')).toBeInTheDocument();
    expect(within(person).getByText(`管理员在控制台关联的 · ${new Date('2026-11-29T08:00:00+00:00').toLocaleString()}`)).toBeInTheDocument();
  });

  it('本人用码认的照实写；没记时间就不写时间', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue({
      ...linked, persons: [{ ...linked.persons[0], by: 'code', linked_at: '' }],
    });
    await mount();

    expect(screen.getByText('本人用一次性码认的')).toBeInTheDocument();
  });

  it('认不出的平台退回平台 id，没有名字的只写别名', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue({
      persons: [{
        members: [
          { alias: 'UserB', platform: 'qq', display_name: '' },
          { alias: 'UserT', platform: 'telegram', display_name: 'Tee' },
        ],
        linked_at: '', by: 'admin',
      }],
      candidates: [],
    });
    await mount();

    expect(screen.getByText('QQ · UserB')).toBeInTheDocument();
    expect(screen.getByText('telegram · Tee（UserT）')).toBeInTheDocument();
  });
});

describe('手动关联', () => {
  it('能关联的身份不到两个时不摆表单，说清谁才会出现', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue({ persons: [], candidates: [A] });
    await mount();

    expect(screen.getByText('能关联的身份不到两个。一个人主动找过 bot、建了档之后才会出现在这里。')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '认成同一个人' })).toBeNull();
  });

  it('候选写清平台、名字和别名，已经认过的标出来', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue(linked);
    await mount();

    expect(optionsOf(firstPick())).toEqual([
      '选一个身份', 'QQ · 阿甲（UserA） · 已和别的身份认到一起', 'QQ · UserB', '飞书 · Kay（UserK） · 已和别的身份认到一起',
    ]);
  });

  it('一边选中的身份不再出现在另一边', async () => {
    await mount();
    fireEvent.change(firstPick(), { target: { value: 'UserA' } });

    expect(optionsOf(secondPick())).toEqual(['选一个身份', 'QQ · UserB', '飞书 · Kay（UserK）']);
    expect(optionsOf(firstPick())).toContain('QQ · 阿甲（UserA）');
  });

  it('没选满两个身份时不能关联', async () => {
    await mount();
    expect(linkButton()).toBeDisabled();
    fireEvent.change(firstPick(), { target: { value: 'UserA' } });
    expect(linkButton()).toBeDisabled();
    fireEvent.change(secondPick(), { target: { value: 'UserK' } });
    expect(linkButton()).toBeEnabled();
  });

  it('确认后按别名关联，换上回执里的全貌并清掉选择', async () => {
    vi.mocked(api.linkIdentities).mockResolvedValue(linked);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    pick('UserA', 'UserK');
    await act(async () => { fireEvent.click(linkButton()); });

    expect(confirm).toHaveBeenCalledWith(
      '把「QQ · 阿甲（UserA）」和「飞书 · Kay（UserK）」认成同一个人？\n\n'
      + '认到一起之后，bot 在这两个身份上记下的长期记忆互通，会话记录仍各归各的渠道。认错了可以再摘出来。',
    );
    expect(api.linkIdentities).toHaveBeenCalledExactlyOnceWith('admin-token', 'UserA', 'UserK');
    expect(screen.getByRole('status')).toHaveTextContent('已把 QQ · 阿甲（UserA） 和 飞书 · Kay（UserK） 认成同一个人。');
    expect(screen.getByRole('button', { name: '把 QQ · 阿甲（UserA） 摘出来' })).toBeInTheDocument();
    expect(firstPick()).toHaveValue('');
    expect(secondPick()).toHaveValue('');
    expect(api.getIdentityLinks).toHaveBeenCalledTimes(1);
  });

  it('确认取消时不发请求，选择留着', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    await mount();
    pick('UserA', 'UserK');
    await act(async () => { fireEvent.click(linkButton()); });

    expect(api.linkIdentities).not.toHaveBeenCalled();
    expect(firstPick()).toHaveValue('UserA');
    expect(secondPick()).toHaveValue('UserK');
  });

  it('请求在飞时锁住表单，重复点击只发一次', async () => {
    const pending = deferred<api.IdentityOverview>();
    vi.mocked(api.linkIdentities).mockReturnValue(pending.promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    pick('UserA', 'UserK');
    fireEvent.click(linkButton()); fireEvent.click(linkButton());

    expect(api.linkIdentities).toHaveBeenCalledTimes(1);
    expect(linkButton()).toBeDisabled();
    expect(firstPick()).toBeDisabled();
    await act(async () => pending.resolve(linked));
    expect(firstPick()).toBeEnabled();
  });

  it('后端不认时说原因，选择留着好改', async () => {
    vi.mocked(api.linkIdentities).mockRejectedValue(new api.ApiError(404, '没有 UserK 这个人，或者认不出这是哪个平台上的身份'));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    pick('UserA', 'UserK');
    await act(async () => { fireEvent.click(linkButton()); });

    expect(screen.getByRole('alert')).toHaveTextContent('404 没有 UserK 这个人，或者认不出这是哪个平台上的身份');
    expect(firstPick()).toHaveValue('UserA');
    expect(screen.queryByRole('status')).toBeNull();
  });

  // 回执读不懂时关联已经落下了：当成失败的话，人会再点一次。
  it('回执读不懂时重读一遍，交代改动已经落下', async () => {
    vi.mocked(api.linkIdentities).mockRejectedValue(new api.ReceiptUnreadable('身份关联已经改好，可回执格式不对：缺 persons'));
    vi.mocked(api.getIdentityLinks).mockResolvedValueOnce(unlinked).mockResolvedValue(linked);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    pick('UserA', 'UserK');
    await act(async () => { fireEvent.click(linkButton()); });

    expect(screen.getByRole('alert')).toHaveTextContent('身份关联已经改好，可回执格式不对：缺 persons。下面是重读回来的样子');
    expect(api.getIdentityLinks).toHaveBeenCalledTimes(2);
    expect(screen.getByText('QQ · 阿甲（UserA）', { selector: 'span' })).toBeInTheDocument();
    expect(firstPick()).toHaveValue('');
  });

  it('候选一多就给筛选，按名字或别名筛，已经选中的不被筛掉', async () => {
    const crowd = Array.from({ length: 9 }, (_, index) => candidate(`User${index}`, 'qq', `路人${index}`));
    vi.mocked(api.getIdentityLinks).mockResolvedValue({ persons: [], candidates: [...crowd, K] });
    await mount();
    fireEvent.change(firstPick(), { target: { value: 'User3' } });
    fireEvent.change(screen.getByRole('textbox', { name: '筛选身份' }), { target: { value: 'kay' } });

    expect(optionsOf(firstPick())).toEqual(['选一个身份', 'QQ · 路人3（User3）', '飞书 · Kay（UserK）']);
    expect(optionsOf(secondPick())).toEqual(['选一个身份', '飞书 · Kay（UserK）']);
    fireEvent.change(screen.getByRole('textbox', { name: '筛选身份' }), { target: { value: 'user7' } });
    expect(optionsOf(secondPick())).toEqual(['选一个身份', 'QQ · 路人7（User7）']);
  });

  it('候选不多时不摆筛选', async () => {
    await mount();
    expect(screen.queryByRole('textbox', { name: '筛选身份' })).toBeNull();
  });
});

describe('摘出来', () => {
  beforeEach(() => { vi.mocked(api.getIdentityLinks).mockResolvedValue(linked); });
  const detach = () => fireEvent.click(screen.getByRole('button', { name: '把 QQ · 阿甲（UserA） 摘出来' }));

  it('两个身份的那一组摘掉一个就散，确认话里说清', async () => {
    vi.mocked(api.unlinkIdentity).mockResolvedValue(unlinked);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    await act(async () => { detach(); });

    expect(confirm).toHaveBeenCalledWith(
      '把「QQ · 阿甲（UserA）」从这个人里摘出来？\n\n摘出来之后它不再和其余身份共用长期记忆。这一组只剩一个身份，会跟着散掉。',
    );
    expect(api.unlinkIdentity).toHaveBeenCalledExactlyOnceWith('admin-token', 'UserA');
    expect(screen.getByRole('status')).toHaveTextContent('已把 QQ · 阿甲（UserA） 摘出来。');
    expect(screen.getByText(/还没有认到一起的身份/)).toBeInTheDocument();
  });

  it('三个身份的那一组摘掉一个，其余仍算同一个人', async () => {
    vi.mocked(api.getIdentityLinks).mockResolvedValue({
      ...linked,
      persons: [{ ...linked.persons[0], members: [...linked.persons[0].members, { alias: 'UserB', platform: 'qq', display_name: '' }] }],
    });
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    await mount();
    await act(async () => { detach(); });

    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('其余身份仍算同一个人。'));
    expect(api.unlinkIdentity).not.toHaveBeenCalled();
  });

  it('后端说它没关联着时说原因，名单不动', async () => {
    vi.mocked(api.unlinkIdentity).mockRejectedValue(new api.ApiError(404, 'UserA 没有和别的身份关联着'));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    await act(async () => { detach(); });

    expect(screen.getByRole('alert')).toHaveTextContent('404 UserA 没有和别的身份关联着');
    expect(screen.getByText('飞书 · Kay（UserK）', { selector: 'span' })).toBeInTheDocument();
  });

  it('手动刷新收掉上一次操作留下的交代', async () => {
    vi.mocked(api.unlinkIdentity).mockResolvedValue(unlinked);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    await mount();
    await act(async () => { detach(); });
    expect(screen.getByRole('status')).toBeInTheDocument();

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '刷新认人记录' })); });
    expect(screen.queryByRole('status')).toBeNull();
  });
});
