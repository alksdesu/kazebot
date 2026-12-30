// 一个渠道现在通不通：适配进程活没活、和平台那头连没连上、登的是哪个号。渠道分区收起时就看这一行。
import { liveUnread } from './accountRows';
import { Pip } from './components';
import { useAdapterProcess, useConsoleStore, useLinkFacts } from './consoleStore';
import { AccountSummary } from './sectionSummaries';

export const ChannelPip = () => {
  const process = useAdapterProcess();
  const link = useLinkFacts();
  const speaking = process === 'live' && link.connected && link.online;
  return <Pip tone={process === 'unknown' ? 'idle' : speaking ? 'live' : 'halt'} />;
};

export const ChannelSummary = () => {
  const process = useAdapterProcess();
  const loadError = useConsoleStore((state) => state.loadError);
  const { account } = useLinkFacts();
  // 读失败了交代原因，别说成没在跑。
  if (process === 'unknown') return <>{liveUnread(loadError)}</>;
  return <><AccountSummary />{account && ` · 账号 ${account}`}</>;
};
