import { apiDelete, apiGet, apiPost, apiRequest } from './base'

const root = '/api/channels'
const channelUrl = (id) => `${root}/${encodeURIComponent(id)}`
const registrationUrl = (id, requestId) => {
  const url = `${channelUrl(id)}/registration`
  return requestId ? `${url}?request_id=${encodeURIComponent(requestId)}` : url
}

/** 频道配置、连接状态及扫码绑定请求。 */
export const channelApi = {
  list: () => apiGet(root),
  create: (channel) => apiPost(root, channel),
  update: (id, changes) =>
    apiRequest(channelUrl(id), { method: 'PATCH', body: JSON.stringify(changes) }),
  remove: (id) => apiDelete(channelUrl(id)),
  reconnect: (id) => apiPost(`${channelUrl(id)}/reconnect`),
  logs: (id) => apiGet(`${channelUrl(id)}/logs`),
  startRegistration: (id) => apiPost(registrationUrl(id)),
  registrationStatus: (id, requestId) => apiGet(registrationUrl(id, requestId)),
  cancelRegistration: (id, requestId) => apiDelete(registrationUrl(id, requestId))
}
