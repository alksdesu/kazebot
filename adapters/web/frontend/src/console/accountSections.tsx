// 账号与连接页的折叠分区：展开状态整页记一份。各块攥着进行到一半的事（扫码、搬迁、建实例），收起只藏不卸。
import { createContext, useContext, type ReactNode } from 'react';

import { scopedKey } from '../store/storageKey';
import { Section, SectionNote } from './Section';
import { useSectionOpenState, type SectionOpenState } from './sectionOpen';

export const ACCOUNT_SECTIONS_KEY = 'console_sections_account';

export const INSTANCES_SECTION = 'instances';
export const SHARE_SECTION = 'share';
export const IDENTITY_SECTION = 'identity';

/** 带前缀：平台 id 是后端给的，不能和共享层那几块撞名。 */
export const channelSectionId = (platformId: string): string => `channel-${platformId}`;

const OpenState = createContext<SectionOpenState | null>(null);

export const AccountSections = ({ children }: { children: ReactNode }) => {
  const state = useSectionOpenState(scopedKey(ACCOUNT_SECTIONS_KEY));
  return <OpenState.Provider value={state}>{children}</OpenState.Provider>;
};

interface AccountSectionProps {
  children: ReactNode;
  id: string;
  lead?: ReactNode;
  /** 展开后第一段：这一块管什么。 */
  note: string;
  /** 收起时那一行，说的是眼下的实况。 */
  summary: ReactNode;
  title: string;
}

export const AccountSection = ({ children, id, lead, note, summary, title }: AccountSectionProps) => {
  const sections = useContext(OpenState);
  if (!sections) throw new Error('AccountSection 要放在 AccountSections 里面');
  const open = sections.isOpen(id);
  return (
    <Section
      deepLinked={sections.requested === id}
      id={id}
      keepMounted
      lead={lead}
      onToggle={() => sections.toggle(id)}
      open={open}
      summary={summary}
      title={title}
    >
      <SectionNote>{note}</SectionNote>
      {children}
    </Section>
  );
};
