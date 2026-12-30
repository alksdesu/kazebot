// 平台描述的前端副本，字段对着 platforms/descriptor.py 的 public_dict()。
// 随包内置一份，界面在拿到 /v1/platforms 之前也能判会话种类；拿到之后再覆盖。
export type ChannelKind = 'group' | 'private' | 'bridge' | 'other';

/** 真人对话的两种会话。bridge 是转发桥这类系统会话，other 是认不出种类时的兜底前缀。 */
const CONVERSATION_KINDS: ReadonlySet<ChannelKind> = new Set<ChannelKind>(['group', 'private']);

export interface ChannelDescriptor {
  /** 会话通道名，同时是会话键前缀。 */
  name: string;
  kind: ChannelKind;
  /** 会话键是否为「前缀:摘要」。 */
  hashed: boolean;
}

/** 账号的写法：一串数字号码，还是平台发的不透明 ID。 */
export type IdShape = 'numeric' | 'string';

/** 平台声明了这个钩子，控制台才能替它登录、切号、取二维码。 */
export const ACCOUNT_OPS_HOOK = 'account_ops';

export interface PlatformDescriptor {
  id: string;
  displayName: string;
  /** 称呼这个平台的用户时用的前缀，比如提醒署名「QQ 12345」。 */
  shortName: string;
  idShape: IdShape;
  channels: ChannelDescriptor[];
  hasConfig: boolean;
  /** 平台声明的钩子名。 */
  hooks: string[];
  /** 平台进程的入口脚本（相对工作区），提示人去服务器上找哪个进程时用。 */
  entrypoints: string[];
  /** 适配进程要连上的那一端，连接卡片上这么称呼它；空串时叫「平台」。 */
  connectionPeer: string;
  /** 连不上时让人先查什么；空串就不提示。 */
  connectionHint: string;
}

export const QQ_NAPCAT: PlatformDescriptor = {
  id: 'qq',
  displayName: 'QQ · NapCat',
  shortName: 'QQ',
  idShape: 'numeric',
  channels: [
    { name: 'qq_group', kind: 'group', hashed: true },
    { name: 'qq_private', kind: 'private', hashed: true },
    { name: 'qq_forward', kind: 'bridge', hashed: false },
    { name: 'qq_unknown', kind: 'other', hashed: true },
  ],
  hasConfig: true,
  hooks: [
    ACCOUNT_OPS_HOOK, 'console_schema', 'instance_env', 'known_accounts', 'maintenance', 'process_env', 'trigger_policy',
  ],
  entrypoints: ['bot.py'],
  connectionPeer: 'NapCat',
  connectionHint: '检查 NapCat 登录与反向 WebSocket 地址',
};

/** 后端平台清单里飞书的 id。描述本身跟着清单来，不随包内置。 */
export const FEISHU_ID = 'feishu';

const BUILTIN_PLATFORMS: readonly PlatformDescriptor[] = [QQ_NAPCAT];

export interface PlatformRegistryState {
  /** 认得的全部平台。认会话键前缀用全表：迁移过来的历史会话可能出自别的平台。 */
  platforms: readonly PlatformDescriptor[];
  /** 本实例在跑的渠道的平台 id，按声明的先后。清单还没到、或者后端没给时是 null。 */
  runningIds: readonly string[] | null;
  /** 侧栏平台组要列的平台：知道本实例跑哪几个就只列它们，不知道就照旧全列。 */
  running: readonly PlatformDescriptor[];
  /** 后端的清单到了，或者确定拿不到了。到之前认不出的平台页，可能只是清单还在路上。 */
  settled: boolean;
  /** 清单没读成、手上还是内置那份的原因；读成过、还在读时是空串。 */
  error: string;
}

function runningOf(platforms: readonly PlatformDescriptor[], runningIds: readonly string[] | null): readonly PlatformDescriptor[] {
  if (!runningIds) return platforms;
  const found = runningIds
    .map((id) => platforms.find((platform) => platform.id === id))
    .filter((platform): platform is PlatformDescriptor => platform !== undefined);
  // 后端说的平台一个都不在它自己给的清单里，是后端的毛病；宁可多列，也不能让平台组一页都不剩。
  return found.length ? found : platforms;
}

function makeState(platforms: readonly PlatformDescriptor[], runningIds: readonly string[] | null, settled: boolean): PlatformRegistryState {
  return { platforms, runningIds, running: runningOf(platforms, runningIds), settled, error: '' };
}

let state: PlatformRegistryState = makeState(BUILTIN_PLATFORMS, null, false);
let channelIndex = buildIndex(state.platforms);
const listeners = new Set<() => void>();

// 每次整份换掉：订阅方按引用比，引用没变就是没变。
function publish(next: PlatformRegistryState): void {
  state = next;
  channelIndex = buildIndex(next.platforms);
  for (const listener of listeners) listener();
}

function buildIndex(rows: readonly PlatformDescriptor[]): Map<string, { platform: PlatformDescriptor; channel: ChannelDescriptor }> {
  const index = new Map<string, { platform: PlatformDescriptor; channel: ChannelDescriptor }>();
  for (const platform of rows) {
    for (const channel of platform.channels) index.set(channel.name, { platform, channel });
  }
  return index;
}

export function allPlatforms(): readonly PlatformDescriptor[] {
  return state.platforms;
}

export function getPlatform(id: string): PlatformDescriptor | null {
  return state.platforms.find((platform) => platform.id === id) || null;
}

export function platformRegistryState(): PlatformRegistryState {
  return state;
}

export function subscribePlatforms(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** 换上后端公布的清单。空清单一律忽略：认不出通道会让整张会话列表退化成「会话」。 */
export function adoptPlatforms(rows: readonly PlatformDescriptor[], runningIds: readonly string[] | null = null): void {
  if (!rows.length) {
    settlePlatforms('后端给的平台清单是空的');
    return;
  }
  publish(makeState(rows, runningIds, true));
}

/** 清单拿不到：接着用手上那份，不用再等了。error 是没读成的原因，页面拿它交代退回了内置的平台。 */
export function settlePlatforms(error = ''): void {
  // 读成过的清单接着用，这一次没读到不算退回内置。
  const reason = state.platforms === BUILTIN_PLATFORMS ? error : '';
  if (state.settled && state.error === reason) return;
  publish({ ...state, settled: true, error: reason });
}

export function resetPlatforms(): void {
  publish(makeState(BUILTIN_PLATFORMS, null, false));
}

export function hasAccountOps(platform: PlatformDescriptor): boolean {
  return platform.hooks.includes(ACCOUNT_OPS_HOOK);
}

/** 接在「适配器进程」后面的入口脚本，写成「（bot.py）」；平台没声明时是空串。 */
export function entrypointNote(platform: PlatformDescriptor): string {
  return platform.entrypoints.length ? `（${platform.entrypoints.join('、')}）` : '';
}

export function connectionPeerName(platform: PlatformDescriptor): string {
  return platform.connectionPeer || '平台';
}

// 和后端 split_conversation_key 一个读法：整串和身份去掉首尾空白，前缀再转小写。读法不同，后端认的作用域前端就当成认不出的键
function splitScope(scope: string): { prefix: string; identity: string } {
  const text = scope.trim();
  const separator = text.indexOf(':');
  if (separator < 0) return { prefix: '', identity: '' };
  return { prefix: text.slice(0, separator).trim().toLowerCase(), identity: text.slice(separator + 1).trim() };
}

/** 会话键前缀 → 平台与通道。认不出返回 null，调用方据此退到 owner 上报的种类。
 *
 * 光秃秃一个前缀不算会话键：策略作用域校验靠它挡住 `qq_group:` 这种空目标。 */
export function channelForScope(scope: string): { platform: PlatformDescriptor; channel: ChannelDescriptor } | null {
  const { prefix, identity } = splitScope(scope);
  return prefix && identity ? channelIndex.get(prefix) || null : null;
}

export function platformForScope(scope: string): PlatformDescriptor | null {
  return channelForScope(scope)?.platform || null;
}

export type ConversationKind = 'group' | 'private';

/** 这个会话键是群还是私聊。转发桥、兜底通道和非平台会话都返回 null。 */
export function conversationKindForScope(scope: string): ConversationKind | null {
  const kind = channelForScope(scope)?.channel.kind;
  return kind && CONVERSATION_KINDS.has(kind) ? (kind as ConversationKind) : null;
}

/** 是不是一条真人对话的会话键。策略作用域、群操作目标都只认这种。 */
export function isConversationScope(scope: string): boolean {
  return conversationKindForScope(scope) !== null;
}

/** 这串文本本身就是个会话键前缀开头的技术标识，不是人看的名字。 */
export function looksLikeScopeKey(value: string): boolean {
  const { prefix } = splitScope(value);
  return Boolean(prefix) && channelIndex.has(prefix);
}
