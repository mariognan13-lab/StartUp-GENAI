// Send only a known page name. Never send a project ID, URL or search string.
const pages = new Set([
  'login', 'register', 'dashboard', 'projects', 'mentor', 'comparisons', 'admin',
])
const workspace = new Set([
  'idea-analysis', 'idea-validation', 'market-research', 'competitor-analysis',
  'swot-analysis', 'canvas', 'financial-planning', 'business-plan', 'pitch-deck',
  'milestones', 'reports',
])

export function requestPage(pathname) {
  const path = pathname.split('/').filter(Boolean)
  if (!path.length) return 'landing'
  if (path.length === 1 && pages.has(path[0])) return path[0]
  if (path[0] === 'projects') {
    if (path.length === 2) return 'overview'
    if (path.length === 3 && workspace.has(path[2])) return path[2]
  }
  return 'other'
}
