export function groupNextExecutionValue(group = {}, formatDateTime) {
  if (group.next_scheduled_at) {
    return formatDateTime(group.next_scheduled_at)
  }
  return group.executed_today ? '已执行' : '未安排'
}
