// Pages this build does not open. The kernel refuses the same features.
export const HIDDEN_PAGES = new Set([
  'account',
  'local-agents',
  'deepseek-services',
  'schedules',
  'im',
  'phone',
  'computer',
  'browser',
  'web-search',
  'feedback',
  // Telemetry settings only steer the closed telemetry-* endpoints, and the page
  // reports the refusal on every settings page it shares a scroll with.
  'privacy',
])

export const isHiddenPage = id => HIDDEN_PAGES.has(id)

export function visibleNav(groups) {
  return groups
    .map((group) => ({
      ...group,
      pages: group.pages.filter(([id]) => !HIDDEN_PAGES.has(id)),
    }))
    .filter((group) => group.pages.length > 0)
}
