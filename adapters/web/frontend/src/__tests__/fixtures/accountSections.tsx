// 账号与连接页的分区默认收着：测某一块里的东西之前，先照浏览器记住的样子把它们展开。
import type { ReactNode } from 'react';

import {
  ACCOUNT_SECTIONS_KEY, AccountSections, channelSectionId, IDENTITY_SECTION, INSTANCES_SECTION, SHARE_SECTION,
} from '../../console/accountSections';
import { scopedKey } from '../../store/storageKey';

/** 共享层三块一律展开，渠道层展开点名的这几个平台。 */
export function expandAccountSections(...platformIds: string[]): void {
  const ids = [INSTANCES_SECTION, SHARE_SECTION, IDENTITY_SECTION, ...platformIds.map(channelSectionId)];
  localStorage.setItem(scopedKey(ACCOUNT_SECTIONS_KEY), JSON.stringify(Object.fromEntries(ids.map((id) => [id, true]))));
}

/** 回到头一次打开这一页的样子：什么都没记住，全收着。 */
export function forgetAccountSections(): void {
  localStorage.removeItem(scopedKey(ACCOUNT_SECTIONS_KEY));
}

/** 单挂一块时套在外面：展开状态是整页那一份给的。 */
export const InAccountSections = ({ children }: { children: ReactNode }) => <AccountSections>{children}</AccountSections>;

const header = (id: string): HTMLElement => {
  const button = document.querySelector<HTMLElement>(`#section-${id} > h2 > button`);
  if (!button) throw new Error(`页面上没有分区 ${id}`);
  return button;
};

const referenced = (id: string, attribute: string): HTMLElement => {
  const target = document.getElementById(header(id).getAttribute(attribute) || '');
  if (!target) throw new Error(`分区 ${id} 的 ${attribute} 没指到元素`);
  return target;
};

/** 点了就展开、收起的那一行。 */
export const accountSectionHeader = header;

/** 一个分区展开后的那一块。收着的时候它也在，只是藏着。 */
export const accountSectionBody = (id: string): HTMLElement => referenced(id, 'aria-controls');

/** 一个分区收起时的那一行摘要。 */
export const accountSectionSummary = (id: string): string => referenced(id, 'aria-describedby').textContent || '';

/** 一个容器里的折叠分区，按摆放顺序给 id。 */
export const accountSectionIds = (within: ParentNode = document): string[] => (
  [...within.querySelectorAll('section[id^="section-"]')].map((node) => node.id.slice('section-'.length))
);
