// 账号与连接页各块共用的行排版，和出错、进展并排摆的那一小段。
import { ErrorText, Facts } from './components';

export const ROW = 'mt-1.5 flex min-w-0 flex-wrap items-center gap-2.5';
export const LABEL = 'w-9 flex-none text-xs text-[var(--duties-secondary)]';
export const BODY = 'flex min-w-0 flex-1 flex-wrap items-center gap-2';
export const DESC = 'text-xs text-[var(--duties-secondary)]';

/** 渠道的实况一次都还没读回来时怎么说：读失败了交代原因，别说成没在跑。 */
export const liveUnread = (loadError: string): string => (loadError ? `实况没读到：${loadError}` : '实况还没读回来');

// 出错的原因单占一行念出来，进展照常摆着；没出错也没进展时才拿占位话垫着。
export const AccountFeedback = ({ error, notice, placeholder = '' }: { error: string; notice: string; placeholder?: string }) => (
  <>
    {error && <ErrorText role="alert">{error}</ErrorText>}
    {(notice || (!error && placeholder)) && <Facts>{notice || placeholder}</Facts>}
  </>
);
