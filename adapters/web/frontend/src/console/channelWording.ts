// 一个渠道的账号在界面上怎么叫。多数平台登的是一个「号」，飞书接的是一个应用，说法不一样的在这里登记。
import { FEISHU_ID, QQ_NAPCAT, type PlatformDescriptor } from '../platforms/registry';
import { nameBetween } from './format';

interface ChannelWording {
  /** 建实例表单里那一栏的名字。 */
  field: (platform: PlatformDescriptor) => string;
  /** 那一栏给读屏的全称。 */
  fieldName: (platform: PlatformDescriptor) => string;
  /** 「这个号」怎么说，后面接「已经归实例…管了」。 */
  thisAccount: (platform: PlatformDescriptor) => string;
  placeholder: string;
  /** 建实例时要另外备下的东西，没有是空串。 */
  provisions: string;
  /** 实例建好之后人还得去做的那一步，没有是空串。account 是建的时候填的账号，可能是空串。 */
  nextStep: (account: string) => string;
  /** 装机命令里主实例账号那个参数的占位，用不着给是空串。 */
  mainAccount: (platform: PlatformDescriptor) => string;
  /** 实例列表里这个渠道还没有账号时怎么说。 */
  noAccount: string;
}

const DEFAULT_WORDING: ChannelWording = {
  field: (platform) => nameBetween('要登录的', platform.shortName, '号'),
  fieldName: (platform) => nameBetween('新实例要登录的', platform.shortName, '号'),
  thisAccount: (platform) => nameBetween('这个', platform.shortName, '号'),
  placeholder: '可留空，登录后自动记上',
  provisions: '',
  nextStep: () => '',
  mainAccount: (platform) => `<当前${platform.shortName}号>`,
  noAccount: '还没登录',
};

const WORDING: Readonly<Record<string, ChannelWording>> = {
  [QQ_NAPCAT.id]: {
    ...DEFAULT_WORDING,
    provisions: 'NapCat 容器',
    nextStep: (account) => `去它自己的控制台${account ? `扫码登录 ${account}` : '扫码登录'}`,
  },
  [FEISHU_ID]: {
    field: () => '飞书应用的 App ID',
    fieldName: () => '新实例的飞书应用 App ID',
    thisAccount: () => '这个飞书应用',
    placeholder: 'cli_ 开头，可留空，之后写进它的 .env',
    provisions: '',
    nextStep: (account) => (account
      ? '把飞书应用的 App Secret 写进它工作区的 .env（FEISHU_APP_SECRET）'
      : '把飞书应用的 App ID 和 App Secret 写进它工作区的 .env（FEISHU_APP_ID、FEISHU_APP_SECRET）'),
    mainAccount: () => '',
    noAccount: '还没填 App ID',
  },
};

export const channelWording = (platform: PlatformDescriptor): ChannelWording => WORDING[platform.id] ?? DEFAULT_WORDING;

/** 实例列表里一个渠道还没有账号时的说法。平台清单里没有的渠道按「号」来说。 */
export const noAccountNote = (platform: PlatformDescriptor | null): string => (
  platform ? channelWording(platform) : DEFAULT_WORDING
).noAccount;

/** 启用多开要在服务器上跑的那条命令，主实例的账号按它跑的渠道占位。 */
export function installCommand(platforms: readonly PlatformDescriptor[]): string {
  return [
    'sudo deploy/install_provision.sh',
    '<主实例名>',
    ...platforms.map((platform) => channelWording(platform).mainAccount(platform)).filter(Boolean),
  ].join(' ');
}

/** 实例建好之后人还得去做的事，几个渠道的用分号隔开；都没有是空串。accounts 是各渠道填的账号。 */
export function nextSteps(platforms: readonly PlatformDescriptor[], accounts: Readonly<Record<string, string>> = {}): string {
  return platforms
    .map((platform) => channelWording(platform).nextStep(accounts[platform.id] ?? ''))
    .filter(Boolean)
    .join('；');
}

/** 这几个渠道各自要另外备下的东西，建实例时新建、归档时移除。 */
export function provisions(platforms: readonly PlatformDescriptor[]): string[] {
  return platforms.map((platform) => channelWording(platform).provisions).filter(Boolean);
}

/** 建实例前的确认话：要跑哪几个渠道、会新建什么、建好之后还差哪一步。 */
export function provisionSummary(platforms: readonly PlatformDescriptor[], accounts: Readonly<Record<string, string>>): string {
  const built = [...provisions(platforms), 'systemd 服务和域名路由'].join('、');
  const steps = nextSteps(platforms, accounts);
  return [
    platforms.length > 1 ? nameBetween('同时接', platforms.map((platform) => platform.shortName).join('、'), '这几个渠道。') : '',
    nameBetween('会新建', built, '，约一两分钟。'),
    `${steps ? `建好后要${steps}，` : ''}当前这个实例不受影响。`,
  ].filter(Boolean).join('\n');
}
