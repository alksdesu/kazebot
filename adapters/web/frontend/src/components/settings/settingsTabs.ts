// [2026-06-01] Settings tab registry for the full settings view.
// Why: adding settings pages should be a registration change, not another App.tsx
// conditional. How: each tab provides a label, order, main Page, and optional right
// panel component. Purpose: the settings sidebar, host, and right panel all resolve
// pages from the same data source.
import { type ComponentType } from 'react';
import { extensions, useExtensionRevision } from '../../plugins/registry';
import { browserPluginState, useBrowserPlugins } from '../../plugins/status';
import { CommunityPage } from '../../features/community/CommunityPage';
import { ConversationSettings } from '../../features/community/ConversationSettings';
import { RemindersPage } from '../../features/execution/RemindersPage';

import { platformScope, type ConfigScope } from '../../console/configScope';
import {
  BOT_PAGES,
  MODEL_PAGES,
  isPlatformPageId,
  platformPageComponent,
  platformPages,
  wrapConsolePage,
} from '../../console/pages';
import type { SectionPick } from '../../console/sectionPick';
import type { SearchableSection } from '../../console/schemaSearch';
import {
  platformRegistryState,
  type PlatformDescriptor,
  type PlatformRegistryState,
} from '../../platforms/registry';
import { usePlatformRegistryState } from '../../platforms/usePlatformRegistry';
import { resolveSettingsTabId } from './settingsTabAliases';
import { ClientSettingsPage } from './pages/ClientSettingsPage';
import { GeneralSettingsPage } from './pages/GeneralSettingsPage';
import { NodeFilesSettingsPage } from './pages/NodeFilesSettingsPage';
import { AdvancedSettingsPage } from './pages/AdvancedSettingsPage';
import { AgentsSettingsPage } from './pages/AgentsSettingsPage';
import { ApprovalsSettingsPage } from './pages/ApprovalsSettingsPage';
import { AutomationSettingsPage } from './pages/AutomationSettingsPage';
import { McpSettingsPage } from './pages/McpSettingsPage';
import { SkillsSettingsPage } from './pages/SkillsSettingsPage';
import { SystemSettingsPage } from './pages/SystemSettingsPage';
import { ToolsSettingsPage } from './pages/ToolsSettingsPage';
import { DrawtoolsSettingsPage } from './pages/DrawtoolsSettingsPage';
import { RuntimeSettingsPage } from './pages/RuntimeSettingsPage';
import { PluginsSettingsPage } from './pages/PluginsSettingsPage';
import {
  AdvancedSettingsRightPanel,
  AgentsSettingsRightPanel,
  ApprovalsSettingsRightPanel,
  AutomationSettingsRightPanel,
  McpSettingsRightPanel,
  SkillsSettingsRightPanel,
  SystemSettingsRightPanel,
  ToolsSettingsRightPanel,
} from './panels/SettingsContextPanels';

// 侧栏分段。合并控制台之后这里有二十多项，一长条平铺没法找。
// 机器人是「它是谁、记得什么」，平台是「它在哪、怎么收发」，引擎是「它怎么跑」。
export type SettingsGroup = 'basics' | 'bot' | 'models' | 'engine' | 'platform';

export const SETTINGS_GROUP_LABELS: Record<SettingsGroup, string> = {
  basics: '',
  bot: '机器人',
  models: '模型与渠道',
  engine: '引擎',
  platform: '平台',
};

export const SETTINGS_GROUP_ORDER: SettingsGroup[] = ['basics', 'bot', 'models', 'engine', 'platform'];

export interface SettingsTabDefinition {
  id: string;
  label: string;
  /** 这页摆的配置区块来自哪份控制台 schema。侧栏搜索按它索引分区名和字段标签，否则折叠之后「冷却」就找不着了。 */
  configScope?: ConfigScope;
  /** 这页摆那份 schema 里的哪几块。一份 schema 分摆在几页上时，搜索结果只挂在真正摆着它的那页下面。 */
  sections?: SectionPick;
  searchSections?: readonly SearchableSection[];
  group?: SettingsGroup;
  // [2026-06-01] Why: settings icon values used to be literal Unicode glyphs.
  // How: keep the field as a string but store Material Symbol names instead.
  // Purpose: renderers can pass the value directly to the shared Icon component.
  icon?: string;
  order: number;
  Page: ComponentType;
  RightPanel?: ComponentType;
}

// 机器人组先排 BOT_PAGES，这几页接在后面。写死数字的话 BOT_PAGES 一加页就撞号，同号时谁在前全看数组顺序。
const BOT_TAIL = 20 + BOT_PAGES.length;

const CORE_TABS = [
  { id: 'general', label: '通用', icon: 'tune', group: 'basics', order: 0, Page: GeneralSettingsPage },
  // [2026-06-01] Register browser-only preferences as a first-class settings tab.
  // Why: auto-approval and render defaults are local frontend choices, not backend
  // policy. How: point the new Client tab to ClientSettingsPage. Purpose: future
  // client preferences can be added without editing App.tsx or settings hosts.
  { id: 'client', label: '客户端', icon: 'display_settings', group: 'basics', order: 1, Page: ClientSettingsPage },
  { id: 'plugins', label: '插件', icon: 'extension', group: 'basics', order: 2, Page: PluginsSettingsPage },
  // [2026-06-02] Register the full P0/P1 settings surface requested by operators.
  // Why: system, approvals, agents, tools, skills, MCP, automation, and advanced raw
  // config are independent settings domains. How: add each page with a Material
  // Symbol icon, explicit order, and contextual right panel. Purpose: future settings
  // navigation remains data-driven through this one registry.
  { id: 'system', label: '系统', icon: 'settings_power', group: 'engine', order: 4, Page: SystemSettingsPage, RightPanel: SystemSettingsRightPanel },
  { id: 'approvals', label: '审批', icon: 'approval', group: 'engine', order: 5, Page: ApprovalsSettingsPage, RightPanel: ApprovalsSettingsRightPanel },
  { id: 'agents', label: '节点', icon: 'smart_toy', group: 'engine', order: 6, Page: AgentsSettingsPage, RightPanel: AgentsSettingsRightPanel },
  { id: 'node-files', label: '节点文件', icon: 'folder_managed', group: 'engine', order: 7, Page: NodeFilesSettingsPage },
  { id: 'tools', label: '工具与权限', icon: 'build', group: 'engine', order: 8, Page: ToolsSettingsPage, RightPanel: ToolsSettingsRightPanel },
  { id: 'drawtools', label: '绘图', icon: 'palette', group: 'engine', order: 9, Page: DrawtoolsSettingsPage },
  { id: 'skills', label: '技能', icon: 'menu_book', group: 'engine', order: 10, Page: SkillsSettingsPage, RightPanel: SkillsSettingsRightPanel },
  { id: 'mcp', label: 'MCP', icon: 'cable', group: 'engine', order: 11, Page: McpSettingsPage, RightPanel: McpSettingsRightPanel },
  { id: 'automation', label: '自动化', icon: 'schedule', group: 'engine', order: 12, Page: AutomationSettingsPage, RightPanel: AutomationSettingsRightPanel },
  { id: 'advanced', label: '高级', icon: 'code', group: 'engine', order: 13, Page: AdvancedSettingsPage, RightPanel: AdvancedSettingsRightPanel },
  // 出过一次事：engine 崩了三个半小时没人发现，因为界面上没有任何地方看得到它。
  { id: 'runtime', label: '运行', icon: 'monitor_heart', group: 'engine', order: 3, Page: RuntimeSettingsPage },
  // 提醒是人在聊天里建的，和 cron 定时任务两回事，不该藏在自动化里。
  { id: 'reminders', label: '提醒', icon: 'notifications_active', group: 'bot', order: BOT_TAIL + 2, Page: RemindersPage },
  { id: 'community', label: '群协作', icon: 'groups', group: 'bot', order: BOT_TAIL, Page: CommunityPage },
  { id: 'conversation', label: '会话与接话', icon: 'forum', group: 'bot', order: BOT_TAIL + 1, Page: ConversationSettings },
] satisfies SettingsTabDefinition[];

// 页组件只包一次：页签表跟着平台清单重建，组件换了身份整页就会重新挂载。
const BOT_PAGE_COMPONENTS = BOT_PAGES.map((page) => wrapConsolePage(SETTINGS_GROUP_LABELS.bot, page));

function botTabs(platforms: readonly PlatformDescriptor[]): SettingsTabDefinition[] {
  return BOT_PAGES.map((page, index) => ({
    id: page.id,
    label: page.label,
    icon: page.icon,
    group: 'bot',
    order: 20 + index,
    configScope: page.configScope,
    sections: page.sections,
    searchSections: page.searchSections?.(platforms),
    Page: BOT_PAGE_COMPONENTS[index],
  }));
}

const MODEL_TABS: SettingsTabDefinition[] = MODEL_PAGES.map((page, index) => ({
  id: page.id,
  label: page.label,
  icon: page.icon,
  group: 'models',
  order: 30 + index,
  configScope: page.configScope,
  sections: page.sections,
  Page: wrapConsolePage(SETTINGS_GROUP_LABELS.models, page),
}));

function platformTabs(platforms: readonly PlatformDescriptor[]): SettingsTabDefinition[] {
  return platformPages(platforms).map((page, index) => ({
    id: page.id,
    label: page.label,
    icon: page.icon,
    group: 'platform',
    order: 40 + index,
    configScope: platformScope(page.platformId),
    sections: page.platformId === 'qq' ? { except: ['account'] } : undefined,
    Page: platformPageComponent(page.platformId),
  }));
}

/** 不跟平台清单走的那几页。机器人页的搜索分区要看在跑的渠道，这里先按一个都没有登记。 */
const FIXED_TABS: SettingsTabDefinition[] = [...CORE_TABS, ...botTabs([]), ...MODEL_TABS];
for (const tab of FIXED_TABS) extensions.builtin('settings', tab.id, tab);
extensions.provideBuiltins('settings', () => Object.fromEntries(platformTabs(platformRegistryState().running).map((tab) => [tab.id, tab])));

export function builtinSettingsTab(id: string): SettingsTabDefinition | undefined {
  return FIXED_TABS.find((tab) => tab.id === id) || platformTabs(platformRegistryState().running).find((tab) => tab.id === id);
}

let built: { platforms: readonly PlatformDescriptor[]; revision: number; tabs: SettingsTabDefinition[] } | null = null;

/** 侧栏、页面宿主、右侧面板共用的页签表。平台组跟着给的平台生成，给的没换就还是同一个数组。
 *
 * 传进来的是要列页的平台，按注册表取时是 running：实例没在跑的平台，页列出来也没有 bot 在读。 */
export function settingsTabsFor(platforms: readonly PlatformDescriptor[]): SettingsTabDefinition[] {
  const revision = extensions.snapshot();
  if (built?.platforms !== platforms || built.revision !== revision) {
    const bases = [...CORE_TABS, ...botTabs(platforms), ...MODEL_TABS, ...platformTabs(platforms)];
    const ids = [...new Set([...bases.map((tab) => tab.id), ...extensions.ids('settings').filter((id) => extensions.hasContribution('settings', id))])];
    built = { platforms, revision, tabs: ids.map((id) => extensions.resolve<SettingsTabDefinition>('settings', id, bases.find((tab) => tab.id === id))!).sort((a, b) => a.order - b.order) };
  }
  return built.tabs;
}

/** 组件外按眼下的平台清单取。组件里用 useSettingsTabs，清单换了才跟着重画。 */
export function currentSettingsTabs(): SettingsTabDefinition[] {
  return settingsTabsFor(platformRegistryState().running);
}

export function useSettingsTabs(): SettingsTabDefinition[] {
  useExtensionRevision();
  return settingsTabsFor(usePlatformRegistryState().running);
}

export function getSettingsTab(
  tabId: string,
  tabs: readonly SettingsTabDefinition[] = currentSettingsTabs(),
): SettingsTabDefinition {
  // [2026-06-01] Unknown tab ids fall back to the first registered settings page.
  // Why: stale links or future removed tabs should not blank the settings view. How:
  // resolve through the registry and return the first tab as a safe default.
  // Purpose: the host and right panel share identical fallback behavior.
  const resolved = resolveSettingsTabId(tabId);
  return tabs.find(tab => tab.id === resolved) || tabs[0];
}

export interface ResolvedSettingsTab {
  tab: SettingsTabDefinition;
  /** 要的是个平台页而平台清单还没到：认不出不代表没有，先别退回第一页。 */
  pending: boolean;
}

/** 组件外按眼下的平台清单解析；组件里用 useResolvedSettingsTab，两边同一个判法。 */
export function resolveSettingsTab(
  tabId: string,
  registry: PlatformRegistryState = platformRegistryState(),
): ResolvedSettingsTab {
  const tab = getSettingsTab(tabId, settingsTabsFor(registry.running));
  const resolved = resolveSettingsTabId(tabId);
  return { tab, pending: tab.id !== resolved && (!browserPluginState().settled || (!registry.settled && isPlatformPageId(resolved))) };
}

export function useResolvedSettingsTab(tabId: string): ResolvedSettingsTab {
  useExtensionRevision();
  useBrowserPlugins();
  return resolveSettingsTab(tabId, usePlatformRegistryState());
}
