// 账号与连接页的正文，分两层：共享层是这个实例所有渠道共用的，渠道层每个在跑的渠道一块。每块都能收成一行。
import { useCallback, useEffect, useState, type ComponentType, type ReactNode } from 'react';

import { getInstances, type ConsoleInstance } from '../api/supervisorClient';
import { errorMessage } from '../api/request';
import { useRequestGuard } from '../hooks/useRequestGuard';
import { FEISHU_ID, hasAccountOps, type PlatformDescriptor } from '../platforms/registry';
import { AccountOpsChannel } from './AccountOpsChannel';
import {
  AccountSection, AccountSections, channelSectionId, IDENTITY_SECTION, INSTANCES_SECTION, SHARE_SECTION,
} from './accountSections';
import { ChannelPip, ChannelSummary } from './ChannelStatus';
import { ConfigShareGroups } from './ConfigShareGroups';
import { ConnectionCard } from './ConnectionCard';
import { useConsoleStore } from './consoleStore';
import { FeishuChannel } from './FeishuChannel';
import { IdentityLinks } from './IdentityLinks';
import { InstanceManagement } from './InstanceManagement';
import { useLiveRefresh } from './liveRefresh';
import { PlatformProvider, usePlatform } from './platformContext';
import type { SearchableSection } from './schemaSearch';

const Layer = ({ children, name, note }: { children: ReactNode; name: string; note: string }) => (
  <section aria-label={name}>
    <div className="mb-2.5 flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
      <span className="flex-none border border-[var(--duties-text)] bg-[var(--duties-text)] px-2 py-0.5 text-xs font-medium text-[var(--duties-bg)]">
        {name}
      </span>
      <span className="text-xs text-[var(--duties-secondary)]">{note}</span>
    </div>
    <div className="border-y border-[var(--duties-border)]">{children}</div>
  </section>
);

interface ChannelPanel {
  note: string;
  /** 这一块里摆着的东西，侧栏搜索靠它找到这个渠道。 */
  keywords: string;
  Panel: ComponentType;
}

// 没有账号运维的渠道里，有自己一套看法的登记在这里；没登记的只摆连接实况。
const CHANNEL_PANELS: Readonly<Record<string, ChannelPanel>> = {
  [FEISHU_ID]: {
    note: '接的是一个自建应用，没有号可扫：看应用凭证和长连接。',
    keywords: '飞书应用 应用凭证 App ID App Secret 长连接 权限',
    Panel: FeishuChannel,
  },
};

const LINK_ONLY: ChannelPanel = {
  note: '这个渠道的账号不在控制台里管，这里只看它连没连上。',
  keywords: '连接 适配进程',
  Panel: ConnectionCard,
};

const ACCOUNT_OPS = {
  note: '这个渠道登的号：扫码登录、免扫码切号，和换号之后的记忆归属。',
  keywords: '机器人账号 扫码登录 换号 快速切换 记忆归属',
};

const channelPanel = (platform: PlatformDescriptor): ChannelPanel => CHANNEL_PANELS[platform.id] ?? LINK_ONLY;

/** 这一页的折叠分区，给侧栏搜索：命中哪一块就展开哪一块。 */
export function accountSearchSections(channels: readonly PlatformDescriptor[]): SearchableSection[] {
  const sections = [
    { id: INSTANCES_SECTION, label: '多开实例', keywords: '新实例 建实例 停用并归档 instances' },
    { id: SHARE_SECTION, label: '共享配置', keywords: '共享组 共享配置组 share' },
    { id: IDENTITY_SECTION, label: '跨渠道认人', keywords: '绑定身份 关联身份 认成同一个人 identity' },
    ...channels.map((platform) => ({
      id: channelSectionId(platform.id),
      label: platform.displayName,
      keywords: `${platform.id} ${hasAccountOps(platform) ? ACCOUNT_OPS.keywords : channelPanel(platform).keywords}`,
    })),
  ];
  return sections.map(({ id, label, keywords }) => ({ id, label, text: `${label} ${keywords}`.toLocaleLowerCase() }));
}

interface Roster {
  instances: ConsoleInstance[];
  /** 实例清单读成了：一个号是不是登在别的实例上查得清。 */
  ready: boolean;
  error: string;
}

const ChannelSection = ({ token, roster }: { token: string; roster: Roster }) => {
  const platform = usePlatform();
  const refresh = useConsoleStore((state) => state.refresh);
  // 收起时也照读：那一行的状态灯和摘要说的就是这份实况。
  useLiveRefresh(refresh, token);
  const section = { id: channelSectionId(platform.id), lead: <ChannelPip />, summary: <ChannelSummary />, title: platform.displayName };
  if (hasAccountOps(platform)) {
    return (
      <AccountSection {...section} note={ACCOUNT_OPS.note}>
        <AccountOpsChannel
          instances={roster.instances}
          ownershipError={roster.error}
          ownershipReady={roster.ready}
          token={token}
        />
      </AccountSection>
    );
  }
  const { note, Panel } = channelPanel(platform);
  return <AccountSection {...section} note={note}><Panel /></AccountSection>;
};

interface AccountWorkspaceProps {
  token: string;
  /** 本实例在跑的渠道，按声明的先后。 */
  channels: readonly PlatformDescriptor[];
}

export const AccountWorkspace = ({ token, channels }: AccountWorkspaceProps) => {
  const [instances, setInstances] = useState<ConsoleInstance[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const requests = useRequestGuard();
  const refresh = useCallback(async () => {
    const request = requests.begin('instances');
    setLoading(true);
    try {
      const next = await getInstances(token);
      if (!request.isCurrent()) return;
      setInstances(next); setError('');
    } catch (failure) {
      if (request.isCurrent()) setError(errorMessage(failure));
    } finally {
      if (request.isCurrent()) setLoading(false);
    }
  }, [requests, token]);
  useEffect(() => { void refresh(); }, [refresh]);
  const roster: Roster = { instances, ready: !loading && !error, error };

  return (
    <AccountSections>
      <Layer name="共享层" note="这个实例的所有渠道共用：多开、共享配置和跨渠道认人。">
        <InstanceManagement
          channels={channels}
          error={error}
          instances={instances}
          loading={loading}
          refresh={refresh}
          token={token}
        />
        <ConfigShareGroups token={token} />
        <IdentityLinks token={token} />
      </Layer>
      <Layer name="渠道层" note="每个在跑的渠道一块：通不通，和这个渠道自己的账号。">
        {channels.map((platform) => (
          <PlatformProvider key={platform.id} platform={platform}>
            <ChannelSection roster={roster} token={token} />
          </PlatformProvider>
        ))}
      </Layer>
    </AccountSections>
  );
};
