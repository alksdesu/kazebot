// 跨渠道认人：同一个人在几个渠道上的身份认到一起，长期记忆跟着互通，会话记录仍各归各的渠道。
import { useCallback, useEffect, useRef, useState } from 'react';

import {
  getIdentityLinks,
  linkIdentities,
  receipted,
  unlinkIdentity,
  type IdentityCandidate,
  type IdentityMember,
  type IdentityOverview,
  type IdentityPerson,
} from '../api/supervisorClient';
import { errorMessage } from '../api/request';
import { useRequestGuard } from '../hooks/useRequestGuard';
import { getPlatform } from '../platforms/registry';
import { appendSentence } from '../utils/sentence';
import { DESC } from './accountRows';
import { AccountSection, IDENTITY_SECTION } from './accountSections';
import { Button, Chip, Chips, ErrorText, Facts, Input, Item, ItemTitle, List, Panel, Select } from './components';

const FIELD = 'flex min-w-0 flex-col gap-1 text-sm';
const BY_CODE = 'code';
// 候选不多时一眼扫得完，用不着筛。
const FILTER_FROM = 8;

/** 「QQ · 阿甲（UserA）」；没有名字的只写别名。 */
const identityName = (member: IdentityMember): string => {
  const platform = getPlatform(member.platform)?.shortName ?? member.platform;
  return `${platform} · ${member.display_name ? `${member.display_name}（${member.alias}）` : member.alias}`;
};

const sourceLine = (person: IdentityPerson): string => {
  const source = person.by === BY_CODE ? '本人用一次性码认的' : '管理员在控制台关联的';
  const when = person.linked_at ? new Date(person.linked_at).toLocaleString() : '';
  return when ? `${source} · ${when}` : source;
};

const matches = (candidate: IdentityCandidate, needle: string): boolean => (
  !needle || `${candidate.display_name} ${candidate.alias}`.toLowerCase().includes(needle)
);

export const IdentityLinks = ({ token }: { token: string }) => {
  const [overview, setOverview] = useState<IdentityOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [first, setFirst] = useState('');
  const [second, setSecond] = useState('');
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [problem, setProblem] = useState('');
  const mutation = useRef(false);
  const requests = useRequestGuard();

  const load = useCallback(async () => {
    const request = requests.begin('links');
    setLoading(true);
    try {
      const next = await getIdentityLinks(token);
      if (!request.isCurrent()) return;
      setOverview(next); setError('');
    } catch (failure) {
      if (request.isCurrent()) setError(errorMessage(failure));
    } finally {
      if (request.isCurrent()) setLoading(false);
    }
  }, [requests, token]);
  useEffect(() => { void load(); }, [load]);

  // 手动刷新才清掉上一次操作留下的交代。
  const refresh = () => { setNote(''); setProblem(''); void load(); };

  /** 改一次关联，返回改动落没落下。回执读不懂时已经落下了，重读一遍拿真实的样子。 */
  const change = async (request: Promise<IdentityOverview>, done: string): Promise<boolean> => {
    mutation.current = true; setBusy(true); setNote(''); setProblem('');
    try {
      const { result, receiptProblem } = await receipted(request);
      if (!requests.isCurrent()) return false;
      if (result) {
        setOverview(result); setNote(done);
      } else {
        setProblem(appendSentence(receiptProblem, '下面是重读回来的样子'));
        await load();
      }
      return true;
    } catch (failure) {
      if (requests.isCurrent()) setProblem(errorMessage(failure));
      return false;
    } finally {
      mutation.current = false;
      if (requests.isCurrent()) setBusy(false);
    }
  };

  const link = async () => {
    if (!requests.isCurrent() || mutation.current || !overview) return;
    const [one, other] = [first, second].map((alias) => overview.candidates.find((candidate) => candidate.alias === alias));
    if (!one || !other) return;
    if (!window.confirm(
      `把「${identityName(one)}」和「${identityName(other)}」认成同一个人？\n\n`
      + '认到一起之后，bot 在这两个身份上记下的长期记忆互通，会话记录仍各归各的渠道。认错了可以再摘出来。',
    )) return;
    if (!requests.isCurrent()) return;
    const done = `已把 ${identityName(one)} 和 ${identityName(other)} 认成同一个人。`;
    if (await change(linkIdentities(token, one.alias, other.alias), done)) { setFirst(''); setSecond(''); }
  };

  const detach = async (person: IdentityPerson, member: IdentityMember) => {
    if (!requests.isCurrent() || mutation.current) return;
    const rest = person.members.length > 2 ? '其余身份仍算同一个人。' : '这一组只剩一个身份，会跟着散掉。';
    if (!window.confirm(
      `把「${identityName(member)}」从这个人里摘出来？\n\n摘出来之后它不再和其余身份共用长期记忆。${rest}`,
    )) return;
    if (!requests.isCurrent()) return;
    await change(unlinkIdentity(token, member.alias), `已把 ${identityName(member)} 摘出来。`);
  };

  const needle = filter.trim().toLowerCase();
  // 自己选中的那个始终留在选项里，筛选词滤掉它的话下拉框就对不上值了；另一边选中的不能再选。
  const optionsFor = (candidates: IdentityCandidate[], own: string, taken: string) => candidates.filter(
    (candidate) => candidate.alias === own || (candidate.alias !== taken && matches(candidate, needle)),
  );
  const option = (candidate: IdentityCandidate) => (
    <option key={candidate.alias} value={candidate.alias}>
      {identityName(candidate)}{candidate.linked ? ' · 已和别的身份认到一起' : ''}
    </option>
  );

  const summary = !overview ? (error ? '认人记录没读到' : '正在读取…')
    : overview.persons.length ? `${overview.persons.length} 个人认到了一起` : '还没有人认到一起';

  return (
    <AccountSection
      id={IDENTITY_SECTION}
      note="同一个人在几个渠道上的身份认到一起，长期记忆互通；会话记录仍各归各的渠道。"
      summary={summary}
      title="跨渠道认人"
    >
      <div className="mb-3">
        <Button disabled={loading || busy} onClick={refresh} tone="quiet">刷新认人记录</Button>
      </div>
      {loading && !overview && <Facts>正在读取认人记录…</Facts>}
      {error && <ErrorText role="alert">{error}</ErrorText>}
      {overview && (
        <>
          {overview.persons.length ? (
            <List>
              {overview.persons.map((person) => (
                <Item key={person.members.map((member) => member.alias).join('|')}>
                  <Chips>
                    {person.members.map((member) => (
                      <Chip
                        key={member.alias}
                        onRemove={() => void detach(person, member)}
                        removeLabel={`把 ${identityName(member)} 摘出来`}
                      >
                        {identityName(member)}
                      </Chip>
                    ))}
                  </Chips>
                  <p className={DESC}>{sourceLine(person)}</p>
                </Item>
              ))}
            </List>
          ) : (
            <Facts>
              还没有认到一起的身份。本人可以自己认：在一个渠道私聊 bot 发「/绑定身份」拿一次性码，再到另一个渠道私聊它发「/绑定身份 码」。
            </Facts>
          )}
          <Panel className="mt-3">
            <ItemTitle>手动关联两个身份</ItemTitle>
            {overview.candidates.length < 2 ? (
              <Facts>能关联的身份不到两个。一个人主动找过 bot、建了档之后才会出现在这里。</Facts>
            ) : (
              <div className="mt-3 space-y-3">
                {overview.candidates.length > FILTER_FROM && (
                  <label className={FIELD}>
                    筛选
                    <Input
                      aria-label="筛选身份"
                      onChange={(event) => setFilter(event.target.value)}
                      placeholder="按名字或别名"
                      value={filter}
                      width="wide"
                    />
                  </label>
                )}
                <label className={FIELD}>
                  这个身份
                  <Select
                    aria-label="要关联的第一个身份"
                    disabled={busy}
                    onChange={(event) => setFirst(event.target.value)}
                    value={first}
                    width="wide"
                  >
                    <option value="">选一个身份</option>
                    {optionsFor(overview.candidates, first, second).map(option)}
                  </Select>
                </label>
                <label className={FIELD}>
                  和这个身份是同一个人
                  <Select
                    aria-label="要关联的第二个身份"
                    disabled={busy}
                    onChange={(event) => setSecond(event.target.value)}
                    value={second}
                    width="wide"
                  >
                    <option value="">选一个身份</option>
                    {optionsFor(overview.candidates, second, first).map(option)}
                  </Select>
                </label>
                <Button disabled={busy || !first || !second} onClick={() => void link()} tone="quiet">认成同一个人</Button>
              </div>
            )}
          </Panel>
        </>
      )}
      {problem && <ErrorText role="alert">{problem}</ErrorText>}
      {note && <Facts role="status">{note}</Facts>}
    </AccountSection>
  );
};
