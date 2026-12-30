// 飞书页上前端自己画的部分：各分区收起时的摘要，和布局里 custom 节点点名的组件。
// 分区本身、字段和说明都来自后端的 schema，这里只放编不成字段的东西。
import { Audition } from './Audition';
import { Capabilities } from './CapabilityGrants';
import { useAppliedCount, useAppliedValue } from './consoleStore';
import { QueueFacts } from './LinkFacts';
import type { PageParts } from './sectionParts';
import { joinFacts, PermissionsSummary, TriggerSummary } from './sectionSummaries';

const ChannelsSummary = () => {
  const chats = useAppliedCount('allowed_chats');
  const users = useAppliedCount('allowed_private_users');
  return <>{joinFacts([
    chats ? `只在 ${chats} 个群说话` : '所在的群都说话',
    users ? `私聊仅名单 ${users} 人` : '私聊不设名单',
  ])}</>;
};

const InputSummary = () => {
  const image = useAppliedValue<boolean>('enable_image_input', true);
  const images = useAppliedValue<number>('max_images_per_turn', 0);
  const file = useAppliedValue<boolean>('enable_file_input', true);
  const audio = useAppliedValue<boolean>('enable_audio_input', true);
  const video = useAppliedValue<boolean>('enable_video_input', true);
  return <>{joinFacts([
    image ? `图片 ≤ ${images} 张` : '不看图',
    file ? '收文件' : '不收文件',
    audio ? '听语音' : '不听语音',
    video ? '看视频' : '不看视频',
  ])}</>;
};

const OutputSummary = () => {
  const limit = useAppliedValue<number>('message_limit', 0);
  const parts = useAppliedValue<number>('max_reply_parts', 0);
  const reactions = useAppliedValue<boolean>('enable_reactions', true);
  const working = useAppliedValue<boolean>('enable_working_mark', true);
  const streaming = useAppliedValue<boolean>('enable_reply_streaming', false);
  const taskCard = useAppliedValue<boolean>('enable_task_card', true);
  const charts = useAppliedValue<boolean>('enable_reply_charts', true);
  const textWithImages = useAppliedValue<boolean>('enable_text_with_images', true);
  const imageGrid = useAppliedValue<boolean>('enable_image_grid', true);
  return <>{joinFacts([
    `单条 ≤ ${limit} 字`,
    parts > 0 ? `一次最多 ${parts} 条` : '条数不限',
    streaming ? '边写边显示' : '写完再发',
    `任务卡${taskCard ? '开' : '关'}`,
    `图表${charts ? '开' : '关'}`,
    textWithImages ? '图文同条' : '图文分开',
    `拼图${imageGrid ? '开' : '关'}`,
    reactions ? '表态开' : '表态关',
    working ? '处理中提示开' : '处理中提示关',
  ])}</>;
};

const InteractionSummary = () => {
  const echo = useAppliedValue<boolean>('enable_echo', false);
  const preempt = useAppliedValue<boolean>('enable_preempt', false);
  return <>{joinFacts([`复读${echo ? '开' : '关'}`, `抢答${preempt ? '开' : '关'}`])}</>;
};

const StickerSummary = () => {
  const probability = useAppliedValue<number>('sticker_send_probability', 0);
  return <>{probability > 0 ? `每轮 ${Math.round(probability * 100)}% 出现` : '不发图'}</>;
};

const LinkSummary = () => {
  const queue = useAppliedValue<boolean>('enable_queue', false);
  const workers = useAppliedValue<number>('queue_workers', 0);
  const history = useAppliedValue<number>('group_history_max', 0);
  return <>{joinFacts([
    queue ? `队列 ${workers} 个 worker` : '不排队',
    history > 0 ? `每群缓存 ${history} 条` : '不缓存群历史',
  ])}</>;
};

export const FEISHU_PARTS: PageParts = Object.freeze({
  channels: { Summary: ChannelsSummary },
  trigger: { Summary: TriggerSummary, components: { audition: Audition } },
  permissions: { Summary: PermissionsSummary, components: { capabilities: Capabilities } },
  input: { Summary: InputSummary },
  output: { Summary: OutputSummary },
  interaction: { Summary: InteractionSummary },
  sticker: { Summary: StickerSummary },
  link: { Summary: LinkSummary, components: { queueFacts: QueueFacts } },
});
