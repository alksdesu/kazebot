// 测试里挂账号与连接页的正文：外面套着哪个平台，就当本实例只跑这一个渠道。
import { useMemo } from 'react';

import { AccountWorkspace } from '../console/AccountWorkspace';
import { Empty } from '../console/components';
import { usePlatform } from '../console/platformContext';
import { useSettingsStore } from '../store/settingsStore';

export const AccountWorkspaceSlot = () => {
  const token = useSettingsStore((state) => state.adminToken);
  const platform = usePlatform();
  const channels = useMemo(() => [platform], [platform]);
  return token ? <AccountWorkspace channels={channels} key={token} token={token} /> : <Empty>需要管理员令牌。</Empty>;
};
