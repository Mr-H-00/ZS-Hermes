export const channelPlatforms = [
  {
    key: 'feishu',
    label: '飞书',
    icon: '/icons/feishu.png',
    description: '连接飞书或 Lark 应用机器人。在飞书开放平台启用机器人能力与长连接事件订阅。',
    registration: true,
    mentionOnly: true,
    fields: [
      { key: 'app_id', label: 'App ID' },
      { key: 'app_secret', label: 'App Secret', secret: true },
      { key: 'encrypt_key', label: 'Encrypt Key（可选）', secret: true },
      { key: 'verification_token', label: 'Verification Token（可选）', secret: true }
    ]
  },
  {
    key: 'qq',
    label: 'QQ',
    icon: '/icons/channel-qq.png',
    description: '使用 QQ 开放平台的机器人应用，在获准的私聊或群聊中与智能体对话。',
    mentionOnly: true,
    fields: [
      { key: 'app_id', label: 'App ID' },
      { key: 'client_secret', label: 'Client Secret', secret: true }
    ]
  },
  {
    key: 'wechat',
    label: '微信',
    icon: '/icons/channel-wechat.png',
    description: '使用微信扫码绑定账号，在授权的会话中收发消息。',
    registration: true,
    fields: []
  },
  {
    key: 'dingtalk',
    label: '钉钉',
    icon: '/icons/channel-dingtalk.png',
    description: '连接钉钉 Stream 机器人。可扫码绑定，或填写钉钉开放平台的应用凭证。',
    registration: true,
    fields: [
      { key: 'client_id', label: 'Client ID' },
      { key: 'client_secret', label: 'Client Secret', secret: true },
      { key: 'robot_code', label: '机器人编码' },
      { key: 'card_template_id', label: '互动卡片模板 ID（可选）' }
    ]
  },
  {
    key: 'wecom',
    label: '企业微信',
    icon: '/icons/channel-wecom.png',
    description: '连接企业微信智能机器人。可扫码绑定，或使用长连接模式的 Bot ID 和 Secret。',
    registration: true,
    fields: [
      { key: 'bot_id', label: 'Bot ID' },
      { key: 'secret', label: 'Secret', secret: true }
    ]
  }
]

export const channelStatuses = {
  disabled: { label: '已停用', color: 'default' },
  connecting: { label: '连接中', color: 'processing' },
  connected: { label: '已连接', color: 'success' },
  error: { label: '连接异常', color: 'error' }
}

export const registrationStatuses = {
  pending: '请使用对应平台的客户端扫码确认。',
  scanned: '已扫码，请在客户端确认绑定。',
  confirmed: '扫码绑定成功',
  expired: '二维码已过期，请重新扫码。',
  cancelled: '扫码绑定已取消。',
  error: '扫码绑定失败，请重试。'
}
