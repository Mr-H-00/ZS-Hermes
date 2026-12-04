import { apiGet, apiPost, apiPut, buildQuery } from './base'

const BASE = '/api/archives'

export const archivesApi = {
  list: ({ kind = 'all', projectId = '', query = '' } = {}) =>
    apiGet(`${BASE}?${buildQuery({ kind, project_id: projectId, query })}`),
  change: (operation, targets) => apiPost(`${BASE}/actions`, { operation, targets }),
  getRetention: () => apiGet(`${BASE}/retention`),
  saveRetention: (days) => apiPut(`${BASE}/retention`, { days })
}
