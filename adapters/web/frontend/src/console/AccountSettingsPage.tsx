import { useMemo } from 'react';

import type { PlatformDescriptor, PlatformRegistryState } from '../platforms/registry';
import { usePlatformRegistryState } from '../platforms/usePlatformRegistry';
import { useSettingsStore } from '../store/settingsStore';
import { AccountWorkspace } from './AccountWorkspace';
import { Empty, ErrorText } from './components';

interface RunningChannels {
  channels: readonly PlatformDescriptor[];
  /** 后端说在跑、平台清单里却没有的渠道 id。 */
  unknown: readonly string[];
}

// 不认 registry.running：后端报的渠道一个都不认得时它会退回全表，照它发就成了替没在跑的平台操作账号。
function runningChannels({ platforms, runningIds }: PlatformRegistryState): RunningChannels {
  // 后端没说本实例跑哪几个渠道时，只有唯一的平台才能确定账号请求的归属。
  if (!runningIds) return { channels: platforms.length === 1 ? platforms : [], unknown: [] };
  const known = (id: string) => platforms.find((platform) => platform.id === id);
  return {
    channels: runningIds.map(known).filter((platform): platform is PlatformDescriptor => platform !== undefined),
    unknown: runningIds.filter((id) => !known(id)),
  };
}

export const AccountSettingsPage = () => {
  const { adminToken, isAuthenticated } = useSettingsStore();
  const registry = usePlatformRegistryState();
  const { channels, unknown } = useMemo(() => runningChannels(registry), [registry]);
  if (!adminToken || !isAuthenticated) return <Empty>需要管理员令牌。</Empty>;
  if (!registry.settled) return <Empty>正在读取当前实例的平台…</Empty>;
  if (!channels.length) return <Empty>无法确定当前实例的平台，请刷新页面后重试。</Empty>;

  return <>
    {/* 清单没读到时本实例跑哪个平台是猜的：内置只有这一个，账号请求就照它发。 */}
    {registry.error && (
      <ErrorText className="mb-4" role="alert">
        平台清单没读到：{registry.error}。先当本实例跑的是内置的 {channels.map((platform) => platform.displayName).join('、')}。
      </ErrorText>
    )}
    {unknown.length > 0 && (
      <ErrorText className="mb-4" role="alert">
        后端说本实例还在跑 {unknown.join('、')}，可平台清单里没有，这一页管不了它。
      </ErrorText>
    )}
    <AccountWorkspace channels={channels} key={adminToken} token={adminToken} />
  </>;
};
