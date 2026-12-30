// 飞书渠道接的是一个自建应用，没有号可扫：这里看接的是哪个应用、长连接通不通，凭证该写在哪。
import { entrypointNote, type PlatformDescriptor } from '../platforms/registry';
import { BODY, DESC, LABEL, liveUnread, ROW } from './accountRows';
import { Block, Facts, Panel } from './components';
import {
  useAdapterProcess, useConsoleStore, useLinkFacts, useRuntime, type AdapterProcess, type LinkFacts,
} from './consoleStore';
import { usePlatform } from './platformContext';

const CODE = 'text-mini';

const UNIDENTIFIED = '长连接已连上，还没问到机器人是谁';

function linkStatus(
  platform: PlatformDescriptor, process: AdapterProcess, link: LinkFacts, blocker: string, loadError: string,
): string {
  switch (process) {
    case 'unknown':
      return liveUnread(loadError);
    case 'down':
      return `适配进程${entrypointNote(platform)}没在跑`;
    case 'stale':
      return '适配进程心跳中断';
    default:
      if (!link.connected) return platform.connectionHint ? `长连接没连上 — ${platform.connectionHint}` : '长连接没连上';
      // 连上之后还要问一次开放平台机器人是谁，问到了才分得清 @ 的是不是它。
      if (link.online) return '长连接在线';
      return blocker ? `${UNIDENTIFIED} — ${blocker}` : UNIDENTIFIED;
  }
}

export const FeishuChannel = () => {
  const platform = usePlatform();
  const process = useAdapterProcess();
  const loadError = useConsoleStore((state) => state.loadError);
  const link = useLinkFacts();
  const runtime = useRuntime();
  // 进程不在跑时那份状态是旧的，照着它说哪项没开会误导。
  const missing = process === 'live' ? Object.entries(runtime.missing_scopes ?? {}) : [];
  const restart = `改完要重启飞书适配进程${entrypointNote(platform)}才生效。`;

  return (
    <>
      <Block hint="这一个实例接的是哪个自建应用" title="飞书应用">
        <Panel>
          <div className={ROW}>
            <span className={LABEL}>应用</span>
            <div className={BODY}>
              {link.account
                ? <code className="text-xs">{link.account}</code>
                : <span className={DESC}>适配进程跑起来之后才读得到 App ID</span>}
              {runtime.bot_name && <span className={DESC}>{runtime.bot_name}</span>}
            </div>
          </div>
          <div className={ROW}>
            <span className={LABEL}>状态</span>
            <div className={BODY}>
              <span aria-live="polite" className={DESC}>
                {linkStatus(platform, process, link, runtime.identity_blocker ?? '', loadError)}
              </span>
            </div>
          </div>
          {missing.length > 0 && (
            <div className={ROW}>
              <span className={LABEL}>权限</span>
              <div className={BODY}>
                <span className={DESC}>
                  应用有 {missing.length} 项权限没开，各自少了什么写在后面。要开就去开放平台的「权限管理」开通并发布版本，这里最多十分钟自己更新。
                </span>
                <ul className="flex w-full flex-col gap-1">
                  {missing.map(([scope, lacking]) => (
                    <li className={DESC} key={scope}><code className={CODE}>{scope}</code> — {lacking}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}
        </Panel>
      </Block>

      <Block hint="控制台不读也不显示 App Secret" title="应用凭证">
        <Panel>
          <Facts>
            App ID 写在这个实例工作区 <code className={CODE}>.env</code> 的 <code className={CODE}>FEISHU_APP_ID</code>。
            App Secret 写在 <code className={CODE}>data/platform_secrets.yaml</code> 的 <code className={CODE}>feishu.app_secret</code>，
            或 <code className={CODE}>.env</code> 的 <code className={CODE}>FEISHU_APP_SECRET</code>，两处都写时前一处优先。
            接国际版 Lark 另加一行 <code className={CODE}>FEISHU_DOMAIN=lark</code>。
          </Facts>
          <Facts>{restart}</Facts>
        </Panel>
      </Block>
    </>
  );
};
