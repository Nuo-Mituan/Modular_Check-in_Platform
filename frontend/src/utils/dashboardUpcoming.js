function scheduleTime(value) {
  const time = new Date(value).getTime()
  return Number.isFinite(time) ? time : 0
}

function moduleIcon(module) {
  return {
    id: module.id,
    key: module.key || module.directory_name || '',
    icon: module.icon,
    icon_source: module.icon_source,
    icon_data: module.icon_data,
  }
}

function moduleEntry(module) {
  return {
    ...module,
    entry_key: `module-${module.id}`,
    kind: 'module',
    route: `/modules/${module.id}`,
    iconModule: moduleIcon(module),
  }
}

function groupEntry(group) {
  return {
    ...group,
    entry_key: `group-${group.id}`,
    kind: 'group',
    route: `/groups/${group.id}`,
    current_schedule_at: group.next_scheduled_at,
    schedule_status: 'pending',
    iconModule: group.icon_module || null,
  }
}

function isUpcomingModule(module, groupedModuleIds, now) {
  return (
    module.enabled &&
    !groupedModuleIds.has(module.id) &&
    module.current_schedule_at &&
    ['pending', 'fallback'].includes(module.schedule_status) &&
    scheduleTime(module.current_schedule_at) > now
  )
}

function isUpcomingGroup(group, enabledModuleIds, now) {
  return (
    group.type === 'execution' &&
    group.next_scheduled_at &&
    scheduleTime(group.next_scheduled_at) > now &&
    (group.module_ids || []).some((id) => enabledModuleIds.has(id))
  )
}

export function buildDashboardUpcoming(modules = [], groups = [], now = Date.now()) {
  const executionGroups = groups.filter((group) => group.type === 'execution')
  const groupedModuleIds = new Set(
    executionGroups.flatMap((group) => group.module_ids || []),
  )
  const enabledModuleIds = new Set(
    modules.filter((module) => module.enabled).map((module) => module.id),
  )
  const entries = [
    ...modules
      .filter((module) => isUpcomingModule(module, groupedModuleIds, now))
      .map(moduleEntry),
    ...executionGroups
      .filter((group) => isUpcomingGroup(group, enabledModuleIds, now))
      .map(groupEntry),
  ]
  return entries.sort(
    (a, b) =>
      scheduleTime(a.current_schedule_at) - scheduleTime(b.current_schedule_at) ||
      a.entry_key.localeCompare(b.entry_key),
  )
}
