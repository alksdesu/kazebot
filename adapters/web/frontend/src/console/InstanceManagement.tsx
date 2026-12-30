// 多开：这台机器上同时跑着几个 bot，各有各的进程与数据；一个实例可以同时接几个渠道。
import { useEffect, useMemo, useRef, useState } from 'react';

import {
  createInstance,
  deleteInstance,
  getInstanceProgress,
  instanceOwning,
  isTransientApiError,
  isValidInstanceId,
  receipted,
  type ConsoleInstance,
  type InstanceProgress,
} from '../api/supervisorClient';
import { errorMessage } from '../api/request';
import { useRequestGuard } from '../hooks/useRequestGuard';
import { useUnsavedChanges } from '../hooks/useUnsavedChanges';
import { getPlatform, type PlatformDescriptor } from '../platforms/registry';
import { usePlatformRegistryState } from '../platforms/usePlatformRegistry';
import { startPolling } from '../utils/polling';
import { appendSentence } from '../utils/sentence';
import { BODY, DESC, ROW } from './accountRows';
import { AccountSection, INSTANCES_SECTION } from './accountSections';
import { channelWording, installCommand, nextSteps, noAccountNote, provisions, provisionSummary } from './channelWording';
import { Button, Check, Facts, Input, Panel, Pre } from './components';
import { InstanceLink, InstanceSwitch } from './InstanceSwitch';
import { joinFacts } from './sectionSummaries';

const FIELD = 'flex min-w-0 flex-col gap-1 text-sm';

// 一个渠道一段：写成「QQ 12345」，还没有账号的写成「QQ · 还没登录」，几个渠道用顿号隔开。老后端不给渠道时整行不写。
const accountLine = (row: ConsoleInstance): string => Object.entries(row.accounts)
  .map(([platformId, account]) => {
    const platform = getPlatform(platformId);
    const name = platform?.shortName ?? platformId;
    return account ? `${name} ${account}` : `${name} · ${noAccountNote(platform)}`;
  })
  .join('、');

interface InstanceManagementProps {
  token: string;
  /** 本实例在跑的渠道：新实例默认照着接，装机命令照它们写。 */
  channels: readonly PlatformDescriptor[];
  instances: ConsoleInstance[];
  loading: boolean;
  error: string;
  refresh: () => Promise<void>;
}

export const InstanceManagement = ({ token, channels, instances, loading, error, refresh }: InstanceManagementProps) => {
  const registry = usePlatformRegistryState();
  // 新实例能接的渠道：本实例在跑的排前面，再是这台机器上装着的其余平台。
  const offered = useMemo(() => {
    const byId = new Map<string, PlatformDescriptor>();
    for (const platform of [...channels, ...registry.platforms]) {
      if (!byId.has(platform.id)) byId.set(platform.id, platform);
    }
    return [...byId.values()];
  }, [channels, registry.platforms]);
  const [newId, setNewId] = useState('');
  const [newLabel, setNewLabel] = useState('');
  const [picked, setPicked] = useState<readonly string[]>(() => channels.map((platform) => platform.id));
  const [accounts, setAccounts] = useState<Readonly<Record<string, string>>>({});
  const [job, setJob] = useState<InstanceProgress | null>(null);
  const [jobAction, setJobAction] = useState<'create' | 'remove'>('create');
  // 这次建的实例各渠道填的账号。页面重开后接上的任务没有这份记录。
  const [jobAccounts, setJobAccounts] = useState<Readonly<Record<string, string>> | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [progressError, setProgressError] = useState('');
  const [progressTransient, setProgressTransient] = useState(false);
  const mutation = useRef(false);
  const requests = useRequestGuard();
  const running = job !== null && !job.finished;
  const locked = busy || running || loading || Boolean(error);
  const chosen = offered.filter((platform) => picked.includes(platform.id));
  useUnsavedChanges(
    Boolean(newId || newLabel || chosen.some((platform) => accounts[platform.id])),
    '新实例还没建立，切换或离开会丢失填好的信息，确定继续吗？',
  );

  useEffect(() => {
    const restored = instances.find(row => row.provisioning && !row.provisioning.finished)?.provisioning;
    if (!restored || job?.id === restored.id) return;
    setJob(restored);
    setJobAction(restored.action || 'create');
  }, [instances, job?.id]);

  const jobId = job?.id;
  // 只随任务换代：依赖整个 job 的话，每读回一次进度就重开轮询并立刻再读一次，间隔形同虚设。
  useEffect(() => {
    if (!jobId || !running) return undefined;
    const poll = () => {
      const request = requests.begin('progress');
      return getInstanceProgress(token, jobId).then(async next => {
        if (!request.isCurrent()) return;
        setJob(next); setProgressError(''); setProgressTransient(false);
        if (next.finished) await refresh();
      }).catch(failure => {
        if (!request.isCurrent()) return;
        const transient = isTransientApiError(failure);
        setProgressTransient(transient);
        setProgressError(transient ? '部署连接短暂中断，任务仍在后台运行，将自动重试。' : `读取进度失败，将自动重试：${errorMessage(failure)}`);
      });
    };
    const stop = startPolling(poll, 2500, { first: poll });
    return () => { requests.drop('progress'); stop(); };
  }, [requests, token, jobId, running, refresh]);

  const pick = (platformId: string, on: boolean) => setPicked(
    (current) => (on ? [...current, platformId] : current.filter((id) => id !== platformId)),
  );
  const fill = (platformId: string, account: string) => setAccounts((current) => ({ ...current, [platformId]: account }));

  /** 一个实例各渠道登记的账号。清单里没登记时用 fallback：老后端不登记渠道，只能当它和本实例接的一样。 */
  const accountsOf = (
    row: ConsoleInstance | undefined,
    fallback: Readonly<Record<string, string>> = Object.fromEntries(channels.map((platform) => [platform.id, ''])),
  ): Readonly<Record<string, string>> => (row && Object.keys(row.accounts).length ? row.accounts : fallback);

  const channelsIn = (registered: Readonly<Record<string, string>>): PlatformDescriptor[] => Object.keys(registered)
    .map((id) => offered.find((platform) => platform.id === id))
    .filter((platform): platform is PlatformDescriptor => platform !== undefined);

  const addInstance = async () => {
    if (!requests.isCurrent() || mutation.current || locked) return;
    const id = newId.trim();
    if (!isValidInstanceId(id)) { setNote('实例名要以小写字母开头，只用小写字母、数字和下划线，2-32 位'); return; }
    if (instances.some(row => row.id === id)) { setNote('已经有叫这个名字的实例了，换一个。'); return; }
    if (!chosen.length) { setNote('至少选一个渠道，新实例才有地方说话。'); return; }
    const filled = Object.fromEntries(chosen.map((platform) => [platform.id, (accounts[platform.id] ?? '').trim()]));
    for (const platform of chosen) {
      const owner = instanceOwning(platform.id, filled[platform.id], instances);
      if (owner) {
        setNote(`${channelWording(platform).thisAccount(platform)}已经归实例「${owner.label}」管了，请直接切换到它的控制台。`);
        return;
      }
    }
    if (!window.confirm(`建一个新 bot「${id}」？\n\n${provisionSummary(chosen, filled)}`)) return;
    if (!requests.isCurrent()) return;
    mutation.current = true; setBusy(true); setNote(''); setProgressError(''); setProgressTransient(false);
    try {
      const { result: plan, receiptProblem } = await receipted(createInstance(token, id, newLabel.trim(), filled));
      if (!requests.isCurrent()) return;
      setNewId(''); setNewLabel(''); setAccounts({}); setJobAction('create');
      setJobAccounts(plan && Object.keys(plan.accounts).length ? plan.accounts : filled);
      // 回执读不懂时工作区也已经建好、交给 root 侧了：照填的实例名盯进度。
      setJob({ id: plan?.id ?? id, lines: ['已请求建实例，等 root 侧接手…'], finished: false, ok: false, detail: '' });
      if (receiptProblem) setNote(appendSentence(receiptProblem, '不用再建一次，进度看下面的日志'));
      void refresh();
    } catch (failure) { if (requests.isCurrent()) setNote(errorMessage(failure)); }
    finally { mutation.current = false; if (requests.isCurrent()) setBusy(false); }
  };

  const dropInstance = async (row: ConsoleInstance) => {
    if (!requests.isCurrent() || mutation.current || locked || row.current || row.idx === 0) return;
    const removed = provisions(channelsIn(accountsOf(row))).map((item) => `${item}会被移除，`).join('');
    const typed = window.prompt(`归档实例 ${row.label}（${row.id}）？\n\n它的进程会停掉，${removed}工作区和聊天记录改名归档，不会直接删除。\n确认无误后可自行在服务器上清理。\n\n输入这个实例名确认：`);
    if (typed === null) return;
    if (typed.trim() !== row.id) { setNote('输入的实例名对不上，没有执行'); return; }
    if (!requests.isCurrent()) return;
    mutation.current = true; setBusy(true); setNote(''); setProgressError(''); setProgressTransient(false);
    try {
      await deleteInstance(token, row.id);
      if (!requests.isCurrent()) return;
      setJobAction('remove');
      setJob({ id: row.id, lines: ['已请求停服与归档…'], finished: false, ok: false, detail: '' });
    } catch (failure) { if (requests.isCurrent()) setNote(errorMessage(failure)); }
    finally { mutation.current = false; if (requests.isCurrent()) setBusy(false); }
  };

  // 清单里登记的最准；还没登记上就按建的时候填的。
  const createdNotice = (built: InstanceProgress): string => {
    const registered = accountsOf(instances.find(row => row.id === built.id), jobAccounts ?? undefined);
    const steps = nextSteps(channelsIn(registered), registered);
    return `实例已建立${steps ? `，请${steps}` : ''}。`;
  };

  const summary = loading ? '正在读取…'
    : error ? '实例列表没读到'
      : !instances.length ? '还没启用多开'
        : joinFacts([`${instances.length} 个实例`, running && (jobAction === 'create' ? '正在建实例' : '正在停用归档')]);

  return <AccountSection
    id={INSTANCES_SECTION}
    note="会话、记忆、渠道、人格默认按实例独立，要共用配置见下面的「共享配置」；切换后自动读取该实例的内容。"
    summary={summary}
    title="多开实例"
  >
    <div className="mb-3 flex flex-wrap items-center gap-3">
      <InstanceSwitch rows={instances} />
      <Button disabled={loading || busy} onClick={() => void refresh()} tone="quiet">刷新实例列表</Button>
    </div>
    {loading && <p role="status" className={DESC}>正在读取实例列表…</p>}
    {error && <p role="alert" className="mb-3 text-sm text-[var(--duties-danger)]">{error}</p>}
    <Panel>
      {!loading && !error && !instances.length && <Facts>
        还没启用多开。在服务器上执行一次 <code>{installCommand(channels)}</code>，之后这里就能直接建实例。
      </Facts>}
      {instances.map(row => <div className={ROW} key={row.id}>
        <span className="flex min-w-0 flex-col">
          <strong className="break-all text-sm font-medium">{row.label}</strong>
          <code className={DESC}>{row.id}</code>
          {accountLine(row) && <span className={DESC}>{accountLine(row)}</span>}
        </span>
        <div className={BODY}>
          {row.current ? <span className={DESC}>当前实例</span> : <>
            <InstanceLink className="flex-none" path={row.path} tone="quiet">去它的控制台</InstanceLink>
            {row.idx !== 0 && <Button disabled={locked} onClick={() => void dropInstance(row)} tone="danger">停用并归档</Button>}
          </>}
        </div>
      </div>)}
      {instances.length > 0 && <div className="mt-4 space-y-3 border-t border-[var(--duties-border)] pt-4">
        <label className={FIELD}>
          新实例名
          <Input aria-label="新实例名" disabled={locked} onChange={event => setNewId(event.target.value)} placeholder="小写字母开头，比如 xiaoyu" value={newId} width="wide" />
        </label>
        <label className={FIELD}>
          实例备注
          <Input aria-label="实例备注" disabled={locked} onChange={event => setNewLabel(event.target.value)} placeholder="备注，可留空" value={newLabel} width="wide" />
        </label>
        {offered.length > 1 && <fieldset className="m-0 min-w-0 border-0 p-0 text-sm">
          <legend className="p-0">新实例接哪几个渠道</legend>
          <div className="flex flex-wrap gap-x-5">
            {offered.map((platform) => (
              <Check
                checked={picked.includes(platform.id)}
                disabled={locked}
                key={platform.id}
                onChange={(on) => pick(platform.id, on)}
              >
                {platform.displayName}
              </Check>
            ))}
          </div>
        </fieldset>}
        {chosen.map((platform) => {
          const wording = channelWording(platform);
          return <label className={FIELD} key={platform.id}>
            {wording.field(platform)}
            <Input
              aria-label={wording.fieldName(platform)}
              disabled={locked}
              inputMode={platform.idShape === 'numeric' ? 'numeric' : undefined}
              onChange={event => fill(platform.id, event.target.value)}
              placeholder={wording.placeholder}
              value={accounts[platform.id] ?? ''}
              width="wide"
            />
          </label>;
        })}
        <Button disabled={locked || !newId.trim()} onClick={() => void addInstance()} tone="quiet">建实例</Button>
      </div>}
      {note && <p role="alert" className="mt-3 text-sm text-[var(--duties-danger)]">{note}</p>}
      {job && <>
        <Pre className="mt-3 max-h-60">{job.lines.join('\n')}</Pre>
        {progressError && <p role={progressTransient ? 'status' : 'alert'} className={`mt-3 text-sm ${progressTransient ? DESC : 'text-[var(--duties-danger)]'}`}>{progressError}</p>}
        {job.finished && <Facts>{job.ok
          ? jobAction === 'create' ? createdNotice(job) : '实例已停用，工作区和聊天记录已归档。'
          : `没成功：${job.detail || '看上面的日志'}`}</Facts>}
      </>}
    </Panel>
  </AccountSection>;
};
