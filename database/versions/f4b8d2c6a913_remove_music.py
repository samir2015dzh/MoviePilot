"""
自用版删除音乐功能：清除音乐类型的存量数据与系统配置中的音乐项，删除音乐专用列与艺人名称映射表，并重算订阅身份键。

版本标识： f4b8d2c6a913
前置版本： c3e8b5a1d942
创建时间： 2026-12-05
"""

import hashlib
import importlib
import json
from typing import Any, Optional

import sqlalchemy as sa
from alembic import op

revision = "f4b8d2c6a913"
down_revision = "c3e8b5a1d942"
branch_labels = None
depends_on = None

# 已删除的媒体类型取值，旧数据里以中文枚举值持久化。
_MUSIC_TYPE = "音乐"
# 以 type 列标记媒体类型的业务表。
_TYPED_TABLES = (
    "subscribe",
    "subscribehistory",
    "downloadhistory",
    "downloadfailure",
    "downloadpending",
    "transferhistory",
)
# 媒体服务器条目同步表以 item_type 保存归一后的媒体类型。
_MEDIASERVER_TABLE = "mediaserveritem"
_TRANSFER_PENDING_TABLE = "transferpending"
_TRANSFER_STEP_TABLE = "transferexecutionstep"
_ACTIVITY_TABLE = "subscribeactivity"
_ALIAS_TABLE = "musicartistalias"
# 只服务音乐的列；降级时按原类型补回可空列。
_MUSIC_COLUMNS: dict[str, tuple[tuple[str, Any], ...]] = {
    "subscribe": (
        ("music_type", sa.String()),
        ("total_tracks", sa.Integer()),
        ("downloaded_tracks", sa.JSON()),
        ("audio_quality", sa.String()),
        ("audio_format", sa.String()),
        ("min_bitrate", sa.Integer()),
        ("min_bit_depth", sa.Integer()),
        ("min_sample_rate", sa.Integer()),
        ("current_audio_format", sa.String()),
        ("current_bitrate", sa.Integer()),
        ("current_bit_depth", sa.Integer()),
        ("current_sample_rate", sa.Integer()),
    ),
    "subscribehistory": (
        ("music_type", sa.String()),
        ("total_tracks", sa.Integer()),
        ("audio_quality", sa.String()),
        ("audio_format", sa.String()),
        ("min_bitrate", sa.Integer()),
        ("min_bit_depth", sa.Integer()),
        ("min_sample_rate", sa.Integer()),
        ("current_audio_format", sa.String()),
        ("current_bitrate", sa.Integer()),
        ("current_bit_depth", sa.Integer()),
        ("current_sample_rate", sa.Integer()),
    ),
    "downloadhistory": (
        ("music_type", sa.String()),
    ),
    "transferhistory": (
        ("music_type", sa.String()),
        ("total_tracks", sa.Integer()),
        ("audio_format", sa.String()),
        ("audio_lossless", sa.Boolean()),
        ("bit_depth", sa.Integer()),
        ("sample_rate", sa.Integer()),
        ("bitrate", sa.Integer()),
    ),
}
_SYSTEMCONFIG_TABLE = "systemconfig"
# 只服务音乐、整行删除的系统配置键。
_MUSIC_CONFIG_KEYS = ("DefaultMusicSubscribeConfig",)
# 订阅默认参数中只服务音乐的音频筛选项。
_MUSIC_SUBSCRIBE_PARAMS = ("audio_quality", "audio_format", "min_bitrate", "min_bit_depth", "min_sample_rate")
# 已删除的音乐媒体服务器类型。
_MUSIC_MEDIASERVER_TYPE = "Navidrome"
# 刮削开关中音乐项的键前缀。
_MUSIC_SCRAPING_PREFIX = "music_"
# 分类策略中音乐专用事实字段的前缀。
_MUSIC_FIELD_PREFIX = "music."
# 订阅身份键参与哈希的字段，须与 app/db/models/subscribe.py 的 subscription_identity_key 一致。
_IDENTITY_FIELDS = ("username", "type", "media_source", "media_id", "season", "episode_group")


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


def _column_names(table: str) -> set[str]:
    """
    读取表的现有列名；表不存在时为空集。

    :param table: 表名
    :return: 列名集合
    """
    if table not in _table_names():
        return set()
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _json_value(value: Any) -> Any:
    """
    把数据库驱动返回的 JSON 列值统一解码为 Python 对象。

    :param value: 原始列值
    :return: 解码后的对象；无法解码时为 None
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _is_music_planning_input(value: Any) -> bool:
    """
    判断待整理任务的规划输入是否指向音乐。

    :param value: transferpending.planning_input 列值
    :return: 目标媒体类型或已识别媒体类型为音乐时为 True
    """
    payload = _json_value(value)
    if not isinstance(payload, dict):
        return False
    if payload.get("media_type") == _MUSIC_TYPE:
        return True
    mediainfo = payload.get("mediainfo")
    return isinstance(mediainfo, dict) and mediainfo.get("type") == _MUSIC_TYPE


def _delete_music_rows() -> None:
    """
    删除各业务表中的音乐存量数据，连同被删订阅独占的活动记录与待整理任务的执行步骤。
    """
    bind = op.get_bind()
    tables = _table_names()
    activity_keys: set[str] = set()
    for table in ("subscribe", "subscribehistory"):
        if table in tables and "activity_key" in _column_names(table):
            rows = bind.execute(
                sa.text(f"SELECT activity_key FROM {table} WHERE type = :music"),
                {"music": _MUSIC_TYPE},
            )
            activity_keys.update(str(row[0]) for row in rows if row[0])
    for table in _TYPED_TABLES:
        if table in tables and "type" in _column_names(table):
            bind.execute(sa.text(f"DELETE FROM {table} WHERE type = :music"), {"music": _MUSIC_TYPE})
    if _MEDIASERVER_TABLE in tables and "item_type" in _column_names(_MEDIASERVER_TABLE):
        bind.execute(
            sa.text(f"DELETE FROM {_MEDIASERVER_TABLE} WHERE item_type = :music"),
            {"music": _MUSIC_TYPE},
        )
    if activity_keys and _ACTIVITY_TABLE in tables:
        # 活动记录由当前订阅与完成历史共同持有，两边都已不存在的键才删除。
        surviving: set[str] = set()
        for table in ("subscribe", "subscribehistory"):
            if table in tables and "activity_key" in _column_names(table):
                rows = bind.execute(sa.text(f"SELECT activity_key FROM {table} WHERE activity_key IS NOT NULL"))
                surviving.update(str(row[0]) for row in rows)
        for key in sorted(activity_keys - surviving):
            bind.execute(sa.text(f"DELETE FROM {_ACTIVITY_TABLE} WHERE activity_key = :key"), {"key": key})
    if _TRANSFER_PENDING_TABLE in tables:
        rows = bind.execute(sa.text(f"SELECT task_id, CAST(planning_input AS TEXT) AS planning_input FROM {_TRANSFER_PENDING_TABLE}"))
        task_ids = [row[0] for row in rows if _is_music_planning_input(row[1])]
        for task_id in task_ids:
            # SQLite 默认不启用外键级联，执行步骤需显式删除。
            if _TRANSFER_STEP_TABLE in tables:
                bind.execute(
                    sa.text(f"DELETE FROM {_TRANSFER_STEP_TABLE} WHERE task_id = :task_id"),
                    {"task_id": task_id},
                )
            bind.execute(
                sa.text(f"DELETE FROM {_TRANSFER_PENDING_TABLE} WHERE task_id = :task_id"),
                {"task_id": task_id},
            )


def _references_music_field(node: Any) -> bool:
    """
    判断分类规则条件树是否引用了音乐专用事实字段。

    :param node: 条件叶子、条件组或其中的任意 JSON 片段
    :return: 任一叶子字段以 music. 开头时为 True
    """
    if isinstance(node, dict):
        field = node.get("field")
        if isinstance(field, str) and field.startswith(_MUSIC_FIELD_PREFIX):
            return True
        return any(_references_music_field(value) for value in node.values())
    if isinstance(node, list):
        return any(_references_music_field(item) for item in node)
    return False


def _scrub_classification_policy(policy: dict[str, Any]) -> None:
    """
    就地删除单个分类策略中的音乐分类、音乐规则、音乐兜底与音乐字段别名。

    同时适用于活动策略与历史快照；适用多种媒体类型的规则只去掉音乐类型。

    :param policy: 持久化的分类策略 JSON 对象
    """
    removed_categories: set[str] = set()
    categories = policy.get("categories")
    if isinstance(categories, list):
        kept_categories = []
        for category in categories:
            if isinstance(category, dict) and category.get("media_type") == _MUSIC_TYPE:
                if category.get("id"):
                    removed_categories.add(str(category["id"]))
                continue
            kept_categories.append(category)
        policy["categories"] = kept_categories
    rules = policy.get("rules")
    if isinstance(rules, list):
        kept_rules = []
        for rule in rules:
            if not isinstance(rule, dict):
                kept_rules.append(rule)
                continue
            media_types = rule.get("media_types")
            if isinstance(media_types, list) and _MUSIC_TYPE in media_types:
                remaining = [item for item in media_types if item != _MUSIC_TYPE]
                if not remaining:
                    continue
                rule["media_types"] = remaining
            target = rule.get("target")
            if isinstance(target, dict) and target.get("category_id") in removed_categories:
                continue
            if _references_music_field(rule.get("when")):
                continue
            kept_rules.append(rule)
        policy["rules"] = kept_rules
    fallbacks = policy.get("fallbacks")
    if isinstance(fallbacks, dict):
        fallbacks.pop(_MUSIC_TYPE, None)
    # 旧版来源级兜底在读取时才转换为规则，迁移时一并去掉其中的音乐项。
    source_fallbacks = policy.get("source_fallbacks")
    if isinstance(source_fallbacks, dict):
        for values in source_fallbacks.values():
            if isinstance(values, dict):
                values.pop(_MUSIC_TYPE, None)
    field_aliases = policy.get("field_aliases")
    if isinstance(field_aliases, dict):
        for field in [key for key in field_aliases if str(key).startswith(_MUSIC_FIELD_PREFIX)]:
            field_aliases.pop(field)


def _scrub_config_value(key: str, value: Any) -> Any:
    """
    去掉单个系统配置值里的音乐项；不涉及音乐的配置原样返回。

    :param key: 系统配置键
    :param value: 解码后的配置值
    :return: 清理后的配置值
    """
    if key == "MediaClassificationPolicy" and isinstance(value, dict):
        policies = [value.get("active"), *(value.get("history") or [])]
        for policy in policies:
            if isinstance(policy, dict):
                _scrub_classification_policy(policy)
    elif key == "Directories" and isinstance(value, list):
        value = [item for item in value if not (isinstance(item, dict) and item.get("media_type") == _MUSIC_TYPE)]
    elif key == "MediaServers" and isinstance(value, list):
        value = [
            item for item in value if not (isinstance(item, dict) and item.get("type") == _MUSIC_MEDIASERVER_TYPE)
        ]
    elif key == "ScrapingSwitchs" and isinstance(value, dict):
        value = {name: policy for name, policy in value.items() if not str(name).startswith(_MUSIC_SCRAPING_PREFIX)}
    elif key == "SubscribeDefaultParams" and isinstance(value, dict):
        value = {name: param for name, param in value.items() if name not in _MUSIC_SUBSCRIBE_PARAMS}
    return value


def _scrub_system_config() -> None:
    """
    删除只服务音乐的系统配置行，并去掉分类策略、目录、媒体服务器、刮削开关和订阅默认参数中的音乐项。
    """
    if _SYSTEMCONFIG_TABLE not in _table_names():
        return
    bind = op.get_bind()
    for key in _MUSIC_CONFIG_KEYS:
        bind.execute(sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"), {"key": key})
    keys = ("MediaClassificationPolicy", "Directories", "MediaServers", "ScrapingSwitchs", "SubscribeDefaultParams")
    statement = sa.text(f"SELECT id, key, CAST(value AS TEXT) AS value FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
        sa.bindparam("keys", expanding=True)
    )
    for row in bind.execute(statement, {"keys": list(keys)}).mappings().all():
        original = _json_value(row["value"])
        scrubbed = _scrub_config_value(row["key"], json.loads(json.dumps(original)))
        if scrubbed == original:
            continue
        # 按 JSON 类型绑定，PostgreSQL 的 JSON 列不接受隐式文本转换。
        update = sa.text(f"UPDATE {_SYSTEMCONFIG_TABLE} SET value = :value WHERE id = :id").bindparams(
            sa.bindparam("value", type_=sa.JSON())
        )
        bind.execute(update, {"value": scrubbed, "id": row["id"]})


def _identity_key(values: dict[str, Any], *, legacy: bool = False) -> Optional[str]:
    """
    按删除音乐后的订阅身份规则计算仲裁键。

    :param values: 订阅行的身份字段
    :param legacy: 是否按删除前的规则计算；旧规则在末尾多一个音乐实体类型，非音乐订阅恒为 None
    :return: SHA256 身份摘要；身份不完整或显式跳过 owner 查重时为 None
    """
    if not values.get("media_source") or not values.get("media_id") or not values.get("type"):
        return None
    if values.get("username") == "":
        return None
    identity = [values.get(field) for field in _IDENTITY_FIELDS]
    if legacy:
        identity.append(None)
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _rebuild_subscribe_identity_keys(*, legacy: bool = False) -> None:
    """
    身份元组去掉音乐实体类型后，为剩余订阅重算仲裁键，保持查重与唯一索引一致。

    :param legacy: 是否按删除前的规则重算，供降级使用
    """
    columns = _column_names("subscribe")
    if "identity_key" not in columns or not set(_IDENTITY_FIELDS) <= columns:
        return
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(f"SELECT id, {', '.join(_IDENTITY_FIELDS)}, identity_key FROM subscribe")
    ).mappings().all()
    # 先清空再写入，避免新旧键在唯一索引上短暂冲突。
    bind.execute(sa.text("UPDATE subscribe SET identity_key = NULL"))
    # 上游 c9e2f6a04173 有意保留同一身份的重复订阅，只给其中一行写键、其余为 NULL。
    # 这里沿用原先持有键的那一行（其次按 id 最小），其余重复行保持 NULL，避免撞唯一索引。
    ordered = sorted(rows, key=lambda row: (row["identity_key"] is None, row["id"]))
    assigned: set[str] = set()
    for row in ordered:
        key = _identity_key(dict(row), legacy=legacy)
        if key is not None and key not in assigned:
            assigned.add(key)
            bind.execute(
                sa.text("UPDATE subscribe SET identity_key = :key WHERE id = :id"),
                {"key": key, "id": row["id"]},
            )


def _drop_music_columns() -> None:
    """
    删除只服务音乐的列；列已不存在时跳过，兼容重复执行。
    """
    for table, columns in _MUSIC_COLUMNS.items():
        existing = _column_names(table)
        names = [name for name, _type in columns if name in existing]
        if not names:
            continue
        with op.batch_alter_table(table) as batch:
            for name in names:
                batch.drop_column(name)


def upgrade() -> None:
    """
    删除音乐存量数据、系统配置中的音乐项、音乐专用列与艺人名称映射表，并重算订阅身份键。
    """
    _delete_music_rows()
    _scrub_system_config()
    _drop_music_columns()
    _rebuild_subscribe_identity_keys()
    if _ALIAS_TABLE in _table_names():
        op.drop_table(_ALIAS_TABLE)


def downgrade() -> None:
    """
    补回音乐专用列与空的艺人名称映射表，并按旧规则重算订阅身份键；已删除的音乐数据与音乐配置无法恢复。
    """
    for table, columns in _MUSIC_COLUMNS.items():
        existing = _column_names(table)
        if not existing:
            continue
        missing = [(name, column_type) for name, column_type in columns if name not in existing]
        if not missing:
            continue
        with op.batch_alter_table(table) as batch:
            for name, column_type in missing:
                batch.add_column(sa.Column(name, column_type, nullable=True))
    _rebuild_subscribe_identity_keys(legacy=True)
    alias_migration = importlib.import_module("database.versions.a6d9e4c2b731_music_artist_alias")
    alias_migration.upgrade()
