// 有账号运维的渠道：这一个实例用哪个号在说话，扫码换号、免扫码切号，和换号之后的记忆归属。
// NapCat 只监听本机、且带自己的 token，所有账号动作都由 supervisor 代转。
import { useCallback, useEffect, useRef, useState } from 'react';
import QRCode from 'qrcode';

import {
  enterPlatformLoginMode,
  getPlatformAccount,
  getPlatformLoginQrcode,
  ownedByAnotherInstance,
  pinPlatformAccount,
  receipted,
  switchPlatformAccount,
  type AccountStatus,
  type ConsoleInstance,
  type QuickLoginTarget,
} from '../api/supervisorClient';
import { AccountFeedback, BODY, DESC, LABEL, ROW } from './accountRows';
import { AccountScope } from './AccountScope';
import { Block, Button, Empty, ErrorText, Facts, Panel } from './components';
import { InstanceLink } from './InstanceSwitch';
import { usePlatform } from './platformContext';
import { usePageNotice } from '../hooks/usePageNotice';
import { useRequestGuard } from '../hooks/useRequestGuard';
import { appendSentence } from '../utils/sentence';
import { errorMessage } from '../api/request';
import type { RequestTicket } from '../api/requestGuard';

type Stage = 'idle' | 'restarting' | 'scanning';

const POLL_MS = 3000;
// 容器重启到 WebUI 能应答通常十几秒，给足余量再放弃。
const RESTART_TIMEOUT_MS = 180000;

// 换号、钉号的回执读不懂时号已经换上了，只是不知道记没记进实例清单。
const unknownRoster = (receiptProblem: string): string => appendSentence(
  receiptProblem, '记没记进实例清单不知道，刷新实例列表看本实例那一行登记的号',
);

/** 扫码登录、快速切换、记忆归属都得盯着 NapCat 的 WebUI 一路轮询，编不成 schema 字段。 */
export const AccountOpsChannel = (props: AccountConnectionProps) => (
  <>
    <AccountConnection {...props} />
    <AccountScope />
  </>
);

interface AccountConnectionProps {
  token: string;
  instances: ConsoleInstance[];
  ownershipReady: boolean;
  /** 实例清单没读成的原因：查不了一个号是不是登在别的实例上，不能当成没人占着。 */
  ownershipError: string;
}

const AccountConnection = ({ token, instances, ownershipReady, ownershipError }: AccountConnectionProps) => {
  const platformId = usePlatform().id;
  const requests = useRequestGuard(platformId);
  const mutation = useRef(false);
  // 还没回来的那次读取，null 表示没有在读。
  const pendingLoad = useRef<RequestTicket | null>(null);
  const [status, setStatus] = useState<AccountStatus | null>(null);
  const [stage, setStage] = useState<Stage>('idle');
  const [qrImage, setQrImage] = useState('');
  const { notice, error, setMessage, setError, setLoadError, clearNotice } = usePageNotice();
  // 号换上了却没记进实例清单：别的实例拦不住同一个号重复登录。下一次换号或钉号记上了才收掉。
  const [rosterError, setRosterError] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  // 点过「停止等待」或等重启超时之后就不再自己盯着，等手动刷新、换号或快速切换再接着看。
  const [paused, setPaused] = useState(false);
  const stageStartedAt = useRef(0);

  // quiet：后台轮询的读取不锁按钮。NapCat 慢的时候一轮要读十几秒，锁着的话按钮几乎一直是灰的。
  const load = useCallback(async (quiet = false): Promise<AccountStatus | null> => {
    if (!requests.isCurrent()) return null;
    const request = requests.begin('account');
    pendingLoad.current = request;
    if (!quiet) setLoading(true);
    try {
      const next = await getPlatformAccount(token, platformId);
      if (!request.isCurrent()) return null;
      setStatus(next);
      setLoadError('');
      return next;
    } catch (caught) {
      // 只有网络层或鉴权失败才到这里。NapCat 没起来是正常响应，由 reachable 表达。
      if (request.isCurrent()) setLoadError(errorMessage(caught));
      return null;
    } finally {
      if (pendingLoad.current === request) pendingLoad.current = null;
      if (!quiet && request.isCurrent()) setLoading(false);
    }
  }, [requests, token, platformId, setLoadError]);

  // 只有手动刷新清提示：换号失败后那次重读、扫码阶段的轮询都不能冲掉刚写下的原因和进展。
  const refresh = async () => {
    setPaused(false);
    clearNotice();
    await load();
  };

  useEffect(() => { void load(); }, [load]);

  // 没登录上就一直盯着：等容器应答、等二维码、等扫码结果。首次部署进页面就是
  // 这个状态，早先只在换号时才轮询，于是第一次进来只能靠人反复手点。
  const watching = status?.configured === true && (status.reachable === false || !status.is_login);

  useEffect(() => {
    if (!token || paused || (stage === 'idle' && !watching)) return undefined;
    // 这一轮盯梢的有效期：阶段一变，上一轮还没走完的步骤就停在原地。
    const watch = requests.begin('watch');
    let polling = false;
    const timer = window.setInterval(() => {
      void (async () => {
        if (!watch.isCurrent() || mutation.current) return;
        // 只给重启计时：到了扫码这一步 NapCat 已经起来了，扫多久都不算超时。
        if (stage === 'restarting' && Date.now() - stageStartedAt.current > RESTART_TIMEOUT_MS) {
          // 上一轮的读取可能挂着不回来：丢掉它，放开被它锁住的按钮。
          requests.drop('account');
          setLoading(false);
          setStage('idle');
          setPaused(true);
          setError('等待超时。NapCat 可能没起来，去服务器上看看容器状态，好了再点「刷新账号状态」。');
          return;
        }
        if (polling) return;
        // 手动刷新那次还没回来就先不发：后发的会把它作废，按钮得跟着多锁一轮。被换号、超时丢掉的那次不算。
        if (pendingLoad.current?.isCurrent()) return;
        polling = true;
        try {
          const next = await load(true);
          if (!watch.isCurrent() || !next) return;

          if (next.reachable === false) {
            setMessage('NapCat 还没应答，等它起来…');
            return;
          }

          if (next.is_login && next.account) {
            setQrImage('');
            setStage('idle');
            try {
              const { result, receiptProblem } = await receipted(pinPlatformAccount(token, platformId));
              if (!requests.isCurrent()) return;
              setRosterError(result ? result.rosterError : unknownRoster(receiptProblem));
              setMessage(`已登录 ${next.nick || next.account}，并设为重启后自动登录。`);
            } catch (caught) {
              if (requests.isCurrent()) setMessage(`已登录 ${next.nick || next.account}。`, `没能设为重启后自动登录：${errorMessage(caught)}`);
            }
            return;
          }

          if (stage === 'restarting' || !qrImage) {
            try {
              // CheckLoginStatus 在等扫码时就带着二维码，能省一次请求。
              const raw = next.qrcode || (await getPlatformLoginQrcode(token, platformId)).qrcode;
              if (!raw || !watch.isCurrent()) return;
              const image = await QRCode.toDataURL(raw, { width: 240, margin: 1 });
              if (!watch.isCurrent()) return;
              setQrImage(image);
              setStage('scanning');
              setMessage('用要登录的那个 QQ 扫码。二维码会过期，过期就点一下「刷新二维码」。');
            } catch (caught) {
              if (watch.isCurrent()) setError(errorMessage(caught));
            }
          }
        } finally { polling = false; }
      })();
    }, POLL_MS);
    return () => { requests.drop('watch'); window.clearInterval(timer); };
  }, [requests, stage, token, platformId, qrImage, load, watching, paused]);

  const startRelogin = async () => {
    if (!requests.isCurrent() || mutation.current || stage !== 'idle' || !status?.configured) return;
    const current = status?.nick || status?.account || '当前账号';
    if (!window.confirm(
      `确定要换号吗？\n\n${current} 会立刻下线，NapCat 容器重启后停在等扫码状态，`
      + '期间 bot 完全不可用。新号如果不在原来的群里，群名单和管理员名单都要重配。\n\n'
      + '新号的会话和长期记忆从零开始，各号各记各的。想把这个号的数据带过去，'
      + '用本页的「记忆归属」搬迁；换回来时旧数据会自动回来。\n\n'
      + '如果只是想让两个号同时在线，要的是多开而不是换号——见本页「多开实例」。',
    )) return;
    if (!requests.isCurrent()) return;
    mutation.current = true; requests.drop('account'); setLoading(false); setBusy(true);
    setQrImage('');
    setPaused(false);
    setMessage('正在重启 NapCat…');
    try {
      await enterPlatformLoginMode(token, platformId);
      if (!requests.isCurrent()) return;
      stageStartedAt.current = Date.now();
      setStage('restarting');
    } catch (caught) {
      if (requests.isCurrent()) setError(errorMessage(caught));
    } finally {
      mutation.current = false;
      if (requests.isCurrent()) setBusy(false);
    }
  };

  const switchTo = async (target: QuickLoginTarget) => {
    if (!requests.isCurrent() || mutation.current || !ownershipReady || stage !== 'idle' || target.available === false || target.account === status?.account || ownedByAnotherInstance(platformId, target.account, instances)) return;
    const who = target.nick ? `${target.nick}（${target.account}）` : target.account;
    if (!window.confirm(`切换到 ${who}？当前账号会下线，会话和长期记忆各号各算。`)) return;
    if (!requests.isCurrent()) return;
    mutation.current = true; requests.drop('account'); setLoading(false); setBusy(true);
    setPaused(false);
    try {
      const { result, receiptProblem } = await receipted(switchPlatformAccount(token, platformId, target.account));
      if (!requests.isCurrent()) return;
      setRosterError(result ? result.rosterError : unknownRoster(receiptProblem));
      stageStartedAt.current = Date.now();
      setStage('restarting');
      setMessage('已请求切换，等它上线…');
    } catch (caught) {
      if (!requests.isCurrent()) return;
      setError(errorMessage(caught));
      // 切失败会把这个号记成死号，刷一次列表让它立刻置灰。
      void load(true);
    } finally {
      mutation.current = false;
      if (requests.isCurrent()) setBusy(false);
    }
  };

  const refreshQrcode = async () => {
    if (!requests.isCurrent() || mutation.current) return;
    mutation.current = true; setBusy(true);
    try {
      const { qrcode, reachable } = await getPlatformLoginQrcode(token, platformId);
      if (!requests.isCurrent()) return;
      const image = qrcode ? await QRCode.toDataURL(qrcode, { width: 240, margin: 1 }) : '';
      if (!requests.isCurrent()) return;
      setQrImage(image);
      if (qrcode) setMessage('');
      else setMessage(reachable ? '拿不到二维码，可能已经登录上了。' : 'NapCat 还没应答，等它起来…');
    } catch (caught) {
      if (requests.isCurrent()) setError(errorMessage(caught));
    } finally {
      mutation.current = false;
      if (requests.isCurrent()) setBusy(false);
    }
  };

  if (!token) return <Empty>需要管理员令牌。</Empty>;

  if (status && !status.configured) {
    return (
      <Block hint="supervisor 拿不到 NapCat 的 WebUI token" title="机器人账号">
        <Panel>
          <Facts>
            请把 NapCat 容器里 <code className="text-mini">/app/napcat/config/webui.json</code> 的 token 写进工作区
            <code className="text-mini">.env</code> 的 <code className="text-mini">NAPCAT_WEBUI_TOKEN</code>，或让模型用 manage_secret 设置。
          </Facts>
          <Button disabled={loading} onClick={() => void refresh()} tone="quiet">刷新账号状态</Button>
        </Panel>
      </Block>
    );
  }

  // 等 NapCat 起来那段，扫码块里已经念着这句了，底下不再重复一遍。
  const noticeInWaitBlock = stage !== 'idle' && !qrImage;

  return (
    <>
      <Block hint="这一个实例现在用哪个号在说话" title="机器人账号">
        <Panel>
          {status ? (
            <>
              <div className={ROW}>
                <span className={LABEL}>账号</span>
                <div className={BODY}>
                  <code className="text-xs">{status.account || '未登录'}</code>
                  {status.nick && <span className={DESC}>{status.nick}</span>}
                </div>
              </div>
              <div className={ROW}>
                <span className={LABEL}>状态</span>
                <div className={BODY}>
                  <span className={DESC}>
                    {status.reachable === false
                      ? 'NapCat 没应答，容器可能正在重启'
                      : status.is_login
                        ? (status.online ? '在线' : '已登录，但不在线')
                        : '未登录'}
                    {status.login_error ? ` — ${status.login_error}` : ''}
                  </span>
                </div>
              </div>
            </>
          ) : (
            <AccountFeedback error={error} notice={notice} placeholder="正在读取…" />
          )}
          <div className={ROW}>
            <span className={LABEL} />
            <div className={BODY}>
              <Button
                className="flex-none"
                disabled={busy || stage !== 'idle' || !status}
                onClick={() => void startRelogin()}
                tone="quiet"
              >
                换个号登录
              </Button>
              <Button disabled={busy || loading} onClick={() => void refresh()} tone="quiet">刷新账号状态</Button>
              <span className={DESC}>会重启 NapCat，bot 期间不可用</span>
            </div>
          </div>
          {rosterError && <ErrorText role="alert">{rosterError}</ErrorText>}
        </Panel>
      </Block>

      {(stage !== 'idle' || qrImage) && (
        <Block hint="用要登录的那个 QQ 扫" title="扫码登录">
          <Panel>
            {qrImage ? (
              <>
                <img alt="QQ 登录二维码" height={240} src={qrImage} width={240} />
                <Facts>扫完不用管，这一页会自己确认登录结果。</Facts>
              </>
            ) : (
              <AccountFeedback error={error} notice={notice} placeholder="等 NapCat 起来…" />
            )}
            <div className={ROW}>
              <span className={LABEL} />
              <div className={BODY}>
                <Button className="flex-none" disabled={busy} onClick={() => void refreshQrcode()} tone="quiet">
                  刷新二维码
                </Button>
                <Button
                  className="flex-none"
                  disabled={busy}
                  onClick={() => { setPaused(true); setStage('idle'); setQrImage(''); setMessage('已停止等待。要接着扫码，点「刷新账号状态」。'); }}
                  tone="halt"
                >
                  停止等待
                </Button>
              </div>
            </div>
          </Panel>
        </Block>
      )}

      <Block hint="换这一个实例登录的号，免扫码。数据不跟着走" title="快速切换">
        <Panel>
          {status?.quick_login?.length ? (
            status.quick_login.map((target) => {
              const current = target.account === status.account;
              const usable = target.available !== false;
              const elsewhere = ownedByAnotherInstance(platformId, target.account, instances);
              return (
                <div className={ROW} key={target.account}>
                  <span className="flex min-w-0 flex-none items-center gap-2">
                    {target.avatar && (
                      <img
                        alt=""
                        className="h-7 w-7 flex-none rounded-full bg-[var(--duties-muted)] object-cover"
                        referrerPolicy="no-referrer"
                        src={target.avatar}
                      />
                    )}
                    <span className="flex min-w-0 flex-col">
                      {target.nick && (
                        <strong className="overflow-hidden text-ellipsis whitespace-nowrap text-xs font-medium">
                          {target.nick}
                        </strong>
                      )}
                      <code className={DESC}>{target.account}</code>
                    </span>
                  </span>
                  <div className={BODY}>
                    {elsewhere ? (
                      <>
                        <InstanceLink className="flex-none" path={elsewhere.path} tone="quiet">
                          去它的控制台
                        </InstanceLink>
                        <span className={DESC}>这个号有自己的实例，不能从这里登</span>
                      </>
                    ) : (
                      <>
                        <Button
                          className="flex-none"
                          disabled={busy || stage !== 'idle' || current || !usable || !ownershipReady}
                          onClick={() => void switchTo(target)}
                          tone="quiet"
                        >
                          {current ? '当前账号' : '切到这个号'}
                        </Button>
                        {!current && !usable && (
                          <span className={DESC} title={target.dead_reason || ''}>
                            登录态已失效，只能扫码
                          </span>
                        )}
                      </>
                    )}
                  </div>
                </div>
              );
            })
          ) : status ? (
            <Facts>
              没有可免扫码切换的号。一个号在这台机器上登录过之后才会出现在这里。
            </Facts>
          ) : (
            // 状态没读回来就不知道有哪些号，不能说成一个都没有。
            <Facts>
              {loading
                ? '正在读取可免扫码切换的号…'
                : '账号状态没读到，不知道有哪些号能免扫码切换。点上面的「刷新账号状态」重读。'}
            </Facts>
          )}
        </Panel>
      </Block>

      {!ownershipReady && status?.quick_login?.length ? (
        <Facts>
          {ownershipError
            ? `实例归属尚未确认：${ownershipError}。查清这些号有没有登在别的实例上之前，不能从这里免扫码切号。`
            : '实例归属尚未确认，请先刷新实例列表后再快速登录。'}
        </Facts>
      ) : null}

      {status && !noticeInWaitBlock && <AccountFeedback error={error} notice={notice} />}
    </>
  );
};
