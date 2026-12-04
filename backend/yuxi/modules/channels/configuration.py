"""平台字段、加密配置与连接状态投影。"""

import base64
import json
from datetime import timedelta
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from yuxi.modules.channels.models import Channel
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError

Platform = Literal["feishu", "qq", "wechat", "dingtalk", "wecom"]
ApprovalMode = Literal["default", "always_trust"]
TEXT_FIELDS = {
    "feishu": {"app_id", "domain"},
    "qq": {"app_id"},
    "wechat": set(),
    "dingtalk": {"client_id", "robot_code", "card_template_id"},
    "wecom": {"bot_id"},
}
SECRET_FIELDS = {
    "feishu": {"app_secret", "encrypt_key", "verification_token"},
    "qq": {"client_secret"},
    "wechat": {"bot_token"},
    "dingtalk": {"client_secret"},
    "wecom": {"secret"},
}
REQUIRED_FIELDS = {
    "feishu": {"app_id", "app_secret"},
    "qq": {"app_id", "client_secret"},
    "wechat": {"bot_token"},
    "dingtalk": {"client_id", "client_secret", "robot_code"},
    "wecom": {"bot_id", "secret"},
}
ALLOWLIST_FIELDS = ("allowed_chat_ids", "allowed_user_ids")
CONNECTION_TTL = timedelta(seconds=30)


class ChannelPatch(BaseModel):
    """频道的部分更新，未提供的凭据继续使用原值。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=120)
    agent_id: str | None = Field(default=None, max_length=128)
    project_id: str | None = Field(default=None, max_length=36)
    approval_mode: ApprovalMode | None = None
    enabled: bool | None = None
    settings: dict = Field(default_factory=dict, max_length=12)
    secrets: dict[str, SecretStr | None] = Field(default_factory=dict, max_length=5)


class ChannelCreate(ChannelPatch):
    """创建指定平台的机器人配置。"""

    platform: Platform
    name: str = Field(min_length=1, max_length=120)


# value 是只在选定频道内使用的配置或扫码数据，返回持久化密文。
def seal(channel_id: str, value: dict) -> str:
    """按频道隔离密钥并加密配置。"""
    cipher = Fernet(base64.urlsafe_b64encode(AuthUtils.derive_encryption_key(f"messaging-channel:{channel_id}")))
    return cipher.encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()


# encrypted 为当前频道的密文，无配置时返回空字典。
def unseal(channel_id: str, encrypted: str | None) -> dict:
    """解密当前频道持有的私有字段。"""
    if not encrypted:
        return {}
    cipher = Fernet(base64.urlsafe_b64encode(AuthUtils.derive_encryption_key(f"messaging-channel:{channel_id}")))
    return json.loads(cipher.decrypt(encrypted.encode()))


def normalize_settings(platform: str, updates: dict) -> dict:
    """校验平台公开字段、类型和白名单标识。"""
    result = {}
    for key, value in updates.items():
        if key in ALLOWLIST_FIELDS and isinstance(value, list) and len(value) <= 200:
            if all(isinstance(item, str) and 0 < len(item.strip()) <= 256 for item in value):
                result[key] = list(dict.fromkeys(item.strip() for item in value))
                continue
        if key in TEXT_FIELDS[platform] and isinstance(value, str) and len(value) <= 256:
            result[key] = value.strip()
            continue
        if key == "mention_only" and platform in {"feishu", "qq"} and isinstance(value, bool):
            result[key] = value
            continue
        raise InvalidInputError("频道设置包含未知字段或不支持的值")
    if "domain" in result and result["domain"] not in {"feishu", "lark"}:
        raise InvalidInputError("飞书平台仅支持飞书或 Lark 域名")
    return result


def reset_connection(row: Channel, message: str) -> None:
    """更新配置代数，让 Worker 重新装配连接。"""
    row.revision += 1
    row.status = "connecting" if row.enabled else "disabled"
    row.last_error = None
    row.observed_at = None
    row.updated_at = utc_now()
    append_log(row, "info", message)


def append_log(row: Channel, level: str, message: str) -> None:
    """写入有界的诊断日志，调用方只提供固定诊断或异常类型。"""
    row.logs = [*row.logs[-99:], {"at": utc_now().isoformat(), "level": level, "message": message}]


def channel_view(row: Channel) -> dict:
    """返回可公开的设置、凭据存在性和最后观测状态。"""
    status = row.status
    error = row.last_error
    if status == "connected" and (row.observed_at is None or utc_now() - row.observed_at >= CONNECTION_TTL):
        status = "error"
        error = "连接状态已超时，等待服务重连"
    return {
        "id": row.id,
        "platform": row.platform,
        "name": row.name,
        "agent_id": row.agent_id,
        "project_id": row.project_id,
        "approval_mode": row.approval_mode,
        "enabled": row.enabled,
        "settings": row.settings,
        "configured_secrets": sorted(SECRET_FIELDS[row.platform] & unseal(row.id, row.credentials).keys()),
        "status": status,
        "last_error": error,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
