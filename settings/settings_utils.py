import discord
import json
import os
import sqlite3
from contextlib import closing
import time
import re

from ryker_keywords import BAD_WORDS, REGEX_PATTERNS, NICKNAME_EXCLUDED_WORDS

DB_GUILD_SETTINGS = 'guild_settings.db'
DB_SERVER_AUTHS = 'server_authorizations.db'

DEFAULT_GUILD_SETTINGS = {
    "monitor_threshold": 10,
    "bad_users_enabled": True,
    "target_users_enabled": True,
    "bad_words_enabled": True,
    "image_spam_enabled": True,
    "header_spam_enabled": True,
    "eew_pause_enabled": True,
    "global_monitor": False,
    "sync_ban": False,
    "excluded_roles": [],
    "trap_roles": [],
    "delete_messages": True,
    "log_channel_id": None,
    "automod_quarantine_enabled": True,
    "join_risk_enabled": True,
    "strict_new_user_enabled": True,
    "risk_alert_role_id": None
}

# 後續新增的設定欄位：{鍵: (SQL 型別定義, 預設值)}
# 舊資料表啟動時自動以 ALTER TABLE 補上；儲存時未帶該鍵則保留既有值。
EXTRA_COLUMNS = {
    "automod_quarantine_enabled": ("INTEGER DEFAULT 1", True),
    "join_risk_enabled": ("INTEGER DEFAULT 1", True),
    "strict_new_user_enabled": ("INTEGER DEFAULT 1", True),
    "risk_alert_role_id": ("TEXT DEFAULT NULL", None),
}

def _encode_extra(key: str, value):
    if EXTRA_COLUMNS[key][0].startswith("INTEGER"):
        return 1 if value else 0
    return str(value) if value else None

def _decode_extra(key: str, raw):
    if EXTRA_COLUMNS[key][0].startswith("INTEGER"):
        return bool(raw)
    return raw

def load_json_file(filepath: str, default=None):
    if default is None:
        default = {}
    if not os.path.exists(filepath):
        return default
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data
    except Exception:
        return default

def save_json_file(filepath: str, data):
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"⚠️ 儲存檔案 {filepath} 失敗: {e}")

def load_config() -> dict:
    return load_json_file('config.json', {})

def _init_all_settings_dbs():
    """初始化 guild_settings.db 與 server_authorizations.db 並遷移舊版 JSON 資料"""
    try:
        # 1. 初始化 guild_settings.db
        with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            # 將種子資料與完成標記放在同一交易，避免中斷或同時初始化造成重複匯入。
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id TEXT PRIMARY KEY,
                    monitor_threshold INTEGER DEFAULT 10,
                    bad_users_enabled INTEGER DEFAULT 1,
                    target_users_enabled INTEGER DEFAULT 1,
                    bad_words_enabled INTEGER DEFAULT 1,
                    image_spam_enabled INTEGER DEFAULT 1,
                    header_spam_enabled INTEGER DEFAULT 1,
                    eew_pause_enabled INTEGER DEFAULT 1,
                    global_monitor INTEGER DEFAULT 0,
                    sync_ban INTEGER DEFAULT 0,
                    excluded_roles TEXT DEFAULT '[]',
                    trap_roles TEXT DEFAULT '[]',
                    delete_messages INTEGER DEFAULT 1,
                    log_channel_id TEXT DEFAULT NULL
                )
            """)
            # 補上後續新增的設定欄位 (新舊資料表皆適用)
            existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(guild_settings)")}
            for col_name, (col_def, _) in EXTRA_COLUMNS.items():
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE guild_settings ADD COLUMN {col_name} {col_def}")
            # 動態自訂敏感詞庫表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_bad_words (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    word     TEXT NOT NULL,
                    added_by TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    UNIQUE(guild_id, word)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings_migrations (
                    name TEXT PRIMARY KEY
                )
            """)
            cursor.execute(
                "INSERT INTO settings_migrations (name) VALUES (?) ON CONFLICT(name) DO NOTHING",
                ("default_global_bad_words",)
            )
            if cursor.rowcount:
                # 即使之後全域詞庫被清空，也不可再次補回預設詞。
                added_at = time.time()
                cursor.executemany(
                    """INSERT INTO custom_bad_words (guild_id, word, added_by, added_at)
                       VALUES ('GLOBAL', ?, ?, ?)
                       ON CONFLICT(guild_id, word) DO NOTHING""",
                    [(word, "系統預設", added_at) for word in BAD_WORDS]
                )
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_regex_patterns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    added_by TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    UNIQUE(guild_id, pattern)
                )
            """)
            cursor.execute(
                "INSERT INTO settings_migrations (name) VALUES (?) ON CONFLICT(name) DO NOTHING",
                ("default_global_regex_patterns",)
            )
            if cursor.rowcount:
                added_at = time.time()
                for pattern in REGEX_PATTERNS:
                    re.compile(pattern)
                    cursor.execute(
                        """INSERT INTO custom_regex_patterns (guild_id, pattern, added_by, added_at)
                           VALUES ('GLOBAL', ?, ?, ?) ON CONFLICT(guild_id, pattern) DO NOTHING""",
                        (pattern, "系統預設", added_at)
                    )
            # 名稱比對排除詞表：新成員名稱比對時不算命中的通用短詞
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS name_excluded_words (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    word TEXT NOT NULL,
                    added_by TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    UNIQUE(guild_id, word)
                )
            """)
            cursor.execute(
                "INSERT INTO settings_migrations (name) VALUES (?) ON CONFLICT(name) DO NOTHING",
                ("default_global_name_excluded_words",)
            )
            if cursor.rowcount:
                # 僅首次匯入；之後即使全域排除詞被清空，也不再從程式碼補回。
                added_at = time.time()
                cursor.executemany(
                    """INSERT INTO name_excluded_words (guild_id, word, added_by, added_at)
                       VALUES ('GLOBAL', ?, ?, ?)
                       ON CONFLICT(guild_id, word) DO NOTHING""",
                    [(word, "系統預設", added_at) for word in sorted(NICKNAME_EXCLUDED_WORDS)]
                )
            cursor.execute(
                "INSERT INTO settings_migrations (name) VALUES (?) ON CONFLICT(name) DO NOTHING",
                ("remove_numeric_bad_words",)
            )
            if cursor.rowcount:
                # 一次性清理所有範圍；不在每次啟動覆寫管理員後續的設定。
                for row_id, word in cursor.execute("SELECT id, word FROM custom_bad_words").fetchall():
                    if word.strip().isdecimal():
                        cursor.execute("DELETE FROM custom_bad_words WHERE id = ?", (row_id,))
                for row_id, pattern in cursor.execute("SELECT id, pattern FROM custom_regex_patterns").fetchall():
                    if pattern.strip().isdecimal():
                        cursor.execute("DELETE FROM custom_regex_patterns WHERE id = ?", (row_id,))
                    elif pattern == r'78(毛)?|拎(北|爸)':
                        # 僅修正仍存在的舊規則，不補回已刪除的規則。
                        cursor.execute(
                            "UPDATE OR IGNORE custom_regex_patterns SET pattern = ? WHERE id = ?",
                            (r'78毛|拎(北|爸)', row_id)
                        )
                        cursor.execute(
                            "DELETE FROM custom_regex_patterns WHERE id = ? AND pattern = ?",
                            (row_id, pattern)
                        )
            conn.commit()

        # 2. 初始化 server_authorizations.db
        with closing(sqlite3.connect(DB_SERVER_AUTHS)) as conn, conn:
            conn.cursor().execute("PRAGMA journal_mode=WAL;")
            conn.cursor().execute("""
                CREATE TABLE IF NOT EXISTS server_authorizations (
                    guild_id TEXT PRIMARY KEY,
                    authorized INTEGER DEFAULT 0,
                    updated_at TEXT,
                    updated_by TEXT,
                    authorized_at TEXT,
                    authorized_by TEXT
                )
            """)
            conn.commit()

        _migrate_legacy_json_files()
    except Exception as e:
        print(f"⚠️ [DB] 初始化設定資料庫失敗: {e}")

def _migrate_legacy_json_files():
    """若存在舊版 JSON 檔 (ryker_settings.json, honeypot_settings.json, server_authorizations.json)，將數據遷移至 SQLite (僅於尚未寫入 DB 時遷移，不覆蓋既有設定)"""
    # 1. 遷移 ryker_settings.json & honeypot_settings.json -> guild_settings.db
    ryker_json = load_json_file('ryker_settings.json', {})
    hp_json = load_json_file('honeypot_settings.json', {})

    if ryker_json or hp_json:
        all_guild_ids = set(ryker_json.keys()) | set(hp_json.keys())
        with sqlite3.connect(DB_GUILD_SETTINGS) as conn:
            cursor = conn.cursor()
            for gid in all_guild_ids:
                rdata = ryker_json.get(gid, {})
                hdata = hp_json.get(gid, {})

                if isinstance(hdata, list):
                    hdata = {"excluded_roles": hdata}

                threshold = rdata.get("monitor_threshold", 10)
                bad_users = 1 if rdata.get("bad_users_enabled", True) else 0
                target_users = 1 if rdata.get("target_users_enabled", True) else 0
                bad_words = 1 if rdata.get("bad_words_enabled", True) else 0
                img_spam = 1 if rdata.get("image_spam_enabled", True) else 0
                header_spam = 1 if rdata.get("header_spam_enabled", True) else 0
                eew_pause = 1 if rdata.get("eew_pause_enabled", True) else 0
                global_mon = 1 if rdata.get("global_monitor", False) else 0
                sync_ban = 1 if rdata.get("sync_ban", False) else 0

                excluded_roles = json.dumps(hdata.get("excluded_roles", []))
                trap_roles = json.dumps(hdata.get("trap_roles", []))
                del_msg = 1 if hdata.get("delete_messages", True) else 0
                log_ch = str(hdata.get("log_channel_id")) if hdata.get("log_channel_id") else None

                cursor.execute("""
                    INSERT INTO guild_settings (
                        guild_id, monitor_threshold, bad_users_enabled, target_users_enabled,
                        bad_words_enabled, image_spam_enabled, header_spam_enabled,
                        eew_pause_enabled, global_monitor, sync_ban,
                        excluded_roles, trap_roles, delete_messages, log_channel_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO NOTHING
                """, (
                    gid, threshold, bad_users, target_users, bad_words, img_spam,
                    header_spam, eew_pause, global_mon, sync_ban,
                    excluded_roles, trap_roles, del_msg, log_ch
                ))
            conn.commit()

    # 2. 遷移 server_authorizations.json -> server_authorizations.db
    auths_json = load_json_file('server_authorizations.json', {})
    if auths_json:
        with sqlite3.connect(DB_SERVER_AUTHS) as conn:
            cursor = conn.cursor()
            for gid, adata in auths_json.items():
                if not isinstance(adata, dict):
                    continue
                auth_val = 1 if adata.get("authorized", False) else 0
                updated_at = adata.get("updated_at")
                updated_by = adata.get("updated_by")
                authorized_at = adata.get("authorized_at")
                authorized_by = adata.get("authorized_by")

                cursor.execute("""
                    INSERT INTO server_authorizations (
                        guild_id, authorized, updated_at, updated_by, authorized_at, authorized_by
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO NOTHING
                """, (gid, auth_val, updated_at, updated_by, authorized_at, authorized_by))
            conn.commit()

_BASE_COLUMNS = """monitor_threshold, bad_users_enabled, target_users_enabled,
                       bad_words_enabled, image_spam_enabled, header_spam_enabled,
                       eew_pause_enabled, global_monitor, sync_ban,
                       excluded_roles, trap_roles, delete_messages, log_channel_id"""

def _select_columns() -> str:
    return ", ".join([_BASE_COLUMNS] + list(EXTRA_COLUMNS))

def _row_to_settings(row) -> dict:
    """將 guild_settings 查詢列 (不含 guild_id) 轉成設定 dict"""
    res = {
        "monitor_threshold": row[0],
        "bad_users_enabled": bool(row[1]),
        "target_users_enabled": bool(row[2]),
        "bad_words_enabled": bool(row[3]),
        "image_spam_enabled": bool(row[4]),
        "header_spam_enabled": bool(row[5]),
        "eew_pause_enabled": bool(row[6]),
        "global_monitor": bool(row[7]),
        "sync_ban": bool(row[8]),
        "excluded_roles": json.loads(row[9] or '[]'),
        "trap_roles": json.loads(row[10] or '[]'),
        "delete_messages": bool(row[11]),
        "log_channel_id": row[12],
    }
    for offset, key in enumerate(EXTRA_COLUMNS, start=13):
        res[key] = _decode_extra(key, row[offset])
    return res

def load_guild_settings(guild_id: int) -> dict:
    """讀取特定伺服器的設定檔"""
    gid_str = str(guild_id)
    _init_all_settings_dbs()
    try:
        with sqlite3.connect(DB_GUILD_SETTINGS) as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT {_select_columns()} FROM guild_settings WHERE guild_id = ?", (gid_str,))
            row = cursor.fetchone()
            if row:
                return _row_to_settings(row)
    except Exception as e:
        print(f"⚠️ [DB] 讀取 guild_settings 失敗 (Guild: {guild_id}): {e}")
    return DEFAULT_GUILD_SETTINGS.copy()

def load_all_guild_settings() -> dict:
    """讀取全伺服器的設定檔集合 (以 string guild_id 為 key)"""
    _init_all_settings_dbs()
    all_res = {}
    try:
        with sqlite3.connect(DB_GUILD_SETTINGS) as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT guild_id, {_select_columns()} FROM guild_settings")
            for row in cursor.fetchall():
                all_res[row[0]] = _row_to_settings(row[1:])
    except Exception as e:
        print(f"⚠️ [DB] 讀取全域 guild_settings 失敗: {e}")
    return all_res

def save_guild_settings(guild_id: int, settings: dict):
    """儲存單一伺服器的設定至 guild_settings.db"""
    gid_str = str(guild_id)
    _init_all_settings_dbs()

    # 後續新增欄位：未帶該鍵的部分設定 (例如舊版 JSON 或空 dict) 不覆寫既有值
    extra_names = list(EXTRA_COLUMNS)
    extra_insert_values = []
    extra_update_params = []
    for key in extra_names:
        present = key in settings
        value = _encode_extra(key, settings[key]) if present else _encode_extra(key, EXTRA_COLUMNS[key][1])
        extra_insert_values.append(value)
        extra_update_params.extend([1 if present else 0, value])
    extra_update_sql = "".join(
        f",\n                    {key}=CASE WHEN ? THEN ? ELSE guild_settings.{key} END"
        for key in extra_names
    )
    placeholders = ", ".join(["?"] * (14 + len(extra_names)))

    try:
        with sqlite3.connect(DB_GUILD_SETTINGS) as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                INSERT INTO guild_settings (
                    guild_id, {_select_columns()}
                ) VALUES ({placeholders})
                ON CONFLICT(guild_id) DO UPDATE SET
                    monitor_threshold=excluded.monitor_threshold,
                    bad_users_enabled=excluded.bad_users_enabled,
                    target_users_enabled=excluded.target_users_enabled,
                    bad_words_enabled=excluded.bad_words_enabled,
                    image_spam_enabled=excluded.image_spam_enabled,
                    header_spam_enabled=excluded.header_spam_enabled,
                    eew_pause_enabled=excluded.eew_pause_enabled,
                    global_monitor=excluded.global_monitor,
                    sync_ban=excluded.sync_ban,
                    excluded_roles=excluded.excluded_roles,
                    trap_roles=excluded.trap_roles,
                    delete_messages=excluded.delete_messages,
                    log_channel_id=excluded.log_channel_id{extra_update_sql}
            """, (
                gid_str,
                settings.get("monitor_threshold", 10),
                1 if settings.get("bad_users_enabled", True) else 0,
                1 if settings.get("target_users_enabled", True) else 0,
                1 if settings.get("bad_words_enabled", True) else 0,
                1 if settings.get("image_spam_enabled", True) else 0,
                1 if settings.get("header_spam_enabled", True) else 0,
                1 if settings.get("eew_pause_enabled", True) else 0,
                1 if settings.get("global_monitor", False) else 0,
                1 if settings.get("sync_ban", False) else 0,
                json.dumps(settings.get("excluded_roles", [])),
                json.dumps(settings.get("trap_roles", [])),
                1 if settings.get("delete_messages", True) else 0,
                str(settings.get("log_channel_id")) if settings.get("log_channel_id") else None,
                *extra_insert_values,
                *extra_update_params
            ))
            conn.commit()
    except Exception as e:
        print(f"⚠️ [DB] 儲存 guild_settings 失敗 (Guild: {guild_id}): {e}")

# 相容舊 API
load_honeypot_settings = load_all_guild_settings
load_ryker_settings = load_all_guild_settings
def save_honeypot_settings(data: dict):
    for k, v in data.items():
        save_guild_settings(int(k), v)
def save_ryker_settings(data: dict):
    for k, v in data.items():
        save_guild_settings(int(k), v)

def load_server_authorizations() -> dict:
    """讀取全伺服器授權狀態資料庫"""
    _init_all_settings_dbs()
    res = {}
    try:
        with sqlite3.connect(DB_SERVER_AUTHS) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT guild_id, authorized, updated_at, updated_by, authorized_at, authorized_by FROM server_authorizations")
            for row in cursor.fetchall():
                res[row[0]] = {
                    "authorized": bool(row[1]),
                    "updated_at": row[2],
                    "updated_by": row[3],
                    "authorized_at": row[4],
                    "authorized_by": row[5]
                }
    except Exception as e:
        print(f"⚠️ [DB] 讀取 server_authorizations 失敗: {e}")
    return res

def save_server_authorizations(data: dict):
    """將全伺服器授權狀態寫入 server_authorizations.db"""
    _init_all_settings_dbs()
    try:
        with sqlite3.connect(DB_SERVER_AUTHS) as conn:
            cursor = conn.cursor()
            for gid, adata in data.items():
                if not isinstance(adata, dict):
                    continue
                cursor.execute("""
                    INSERT INTO server_authorizations (
                        guild_id, authorized, updated_at, updated_by, authorized_at, authorized_by
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        authorized=excluded.authorized,
                        updated_at=excluded.updated_at,
                        updated_by=excluded.updated_by,
                        authorized_at=excluded.authorized_at,
                        authorized_by=excluded.authorized_by
                """, (
                    str(gid),
                    1 if adata.get("authorized", False) else 0,
                    adata.get("updated_at"),
                    adata.get("updated_by"),
                    adata.get("authorized_at"),
                    adata.get("authorized_by")
                ))
            conn.commit()
    except Exception as e:
        print(f"⚠️ [DB] 儲存 server_authorizations 失敗: {e}")

def is_server_authorized(guild_id: int) -> bool:
    """查詢單一伺服器是否擁有機器人授權權限"""
    config = load_config()
    twerg_id = config.get("TWERG_SERVER_ID") or config.get("SERVER_ID", 518699949500661760)
    if twerg_id and int(guild_id) == int(twerg_id):
        return True

    _init_all_settings_dbs()
    try:
        with sqlite3.connect(DB_SERVER_AUTHS) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT authorized FROM server_authorizations WHERE guild_id = ?", (str(guild_id),))
            row = cursor.fetchone()
            if row:
                return bool(row[0])
    except Exception as e:
        print(f"⚠️ [DB] 查詢伺服器授權失敗 (Guild: {guild_id}): {e}")
    return False

async def send_server_log(guild: discord.Guild, embed: discord.Embed, view: discord.ui.View = None,
                          content: str = None, allowed_mentions: discord.AllowedMentions = None):
    """將伺服器專屬防護紀錄發送至該伺服器自訂的 log_channel_id"""
    if not guild:
        return
    try:
        settings = load_guild_settings(guild.id)
        log_ch_id = settings.get("log_channel_id")
        if log_ch_id:
            ch = guild.get_channel(int(log_ch_id))
            if ch:
                kwargs = {"embed": embed}
                if view:
                    kwargs["view"] = view
                if content:
                    kwargs["content"] = content
                if allowed_mentions:
                    kwargs["allowed_mentions"] = allowed_mentions
                await ch.send(**kwargs)
    except Exception as e:
        print(f"⚠️ [ServerLog] 發送伺服器日誌失敗 (Guild: {guild.name}): {e}")

# -------------------------------------------------------
# 動態自訂敏感詞庫 CRUD (custom_bad_words)
# -------------------------------------------------------

def add_custom_bad_word(guild_id: str, word: str, added_by: str) -> bool:
    """
    新增一個自訂敏感詞至資料庫。
    guild_id 可為專屬伺服器 ID 字串，或 "GLOBAL" 代表全域有效。
    回傳 True 表示新增成功，False 表示詞彙已存在。
    """
    _init_all_settings_dbs()
    try:
        with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
            conn.cursor().execute(
                "INSERT INTO custom_bad_words (guild_id, word, added_by, added_at) VALUES (?, ?, ?, ?)",
                (str(guild_id), word.strip(), added_by, time.time())
            )
            conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False  # 詞彙已存在
    except Exception as e:
        print(f"⚠️ [custom_bad_words] 新增失敗: {e}")
        return False

def remove_custom_bad_word(guild_id: str, word: str) -> bool:
    """
    從資料庫移除一個自訂敏感詞。
    回傳 True 表示移除成功，False 表示詞彙不存在。
    """
    _init_all_settings_dbs()
    try:
        with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM custom_bad_words WHERE guild_id = ? AND word = ?",
                (str(guild_id), word.strip())
            )
            conn.commit()
            return cursor.rowcount > 0
    except Exception as e:
        print(f"⚠️ [custom_bad_words] 移除失敗: {e}")
        return False

def get_custom_bad_words(guild_id: str) -> list[str]:
    """
    讀取屬於指定伺服器的自訂敏感詞列表。
    包含兩層：「全域層 GLOBAL」 + 「各伺服器層 guild_id」的合集。
    """
    _init_all_settings_dbs()
    try:
        with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT word FROM custom_bad_words WHERE guild_id IN ('GLOBAL', ?) ORDER BY added_at",
                (str(guild_id),)
            )
            return [row[0] for row in cursor.fetchall()]
    except Exception as e:
        print(f"⚠️ [custom_bad_words] 讀取失敗: {e}")
        return []

def list_custom_bad_words_detail(guild_id: str) -> list[dict]:
    """
    讀取屬於指定伺服器的詳細列表（含新增者與時間），供指令列表顯示用。
    僅列出該伺服器層（guild_id）和全域層（GLOBAL）的詞彙。
    """
    _init_all_settings_dbs()
    try:
        with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT word, guild_id, added_by, added_at
                FROM custom_bad_words
                WHERE guild_id IN ('GLOBAL', ?)
                ORDER BY guild_id DESC, added_at ASC
                """,
                (str(guild_id),)
            )
            return [
                {"word": row[0], "scope": "全域" if row[1] == "GLOBAL" else "本伺服器",
                 "added_by": row[2], "added_at": row[3]}
                for row in cursor.fetchall()
            ]
    except Exception as e:
        print(f"⚠️ [custom_bad_words] 讀取詳細列表失敗: {e}")
        return []

def add_custom_regex_pattern(guild_id: str, pattern: str, added_by: str) -> bool:
    """驗證後新增正則；保留原始空白與反斜線，重複時回傳 False。"""
    if not pattern or len(pattern) > 1000:
        raise ValueError("正則規則長度必須為 1–1000 字元。")
    re.compile(pattern)
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
        cursor = conn.execute(
            """INSERT INTO custom_regex_patterns (guild_id, pattern, added_by, added_at)
               VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, pattern) DO NOTHING""",
            (str(guild_id), pattern, added_by, time.time())
        )
        return cursor.rowcount > 0


def remove_custom_regex_pattern(guild_id: str, pattern: str) -> bool:
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
        cursor = conn.execute(
            "DELETE FROM custom_regex_patterns WHERE guild_id = ? AND pattern = ?",
            (str(guild_id), pattern)
        )
        return cursor.rowcount > 0


def list_custom_regex_patterns_detail(guild_id: str) -> list[dict]:
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn:
        rows = conn.execute(
            """SELECT pattern, guild_id, added_by, added_at FROM custom_regex_patterns
               WHERE guild_id IN ('GLOBAL', ?) ORDER BY guild_id, id""",
            (str(guild_id),)
        ).fetchall()
    return [
        {"pattern": row[0], "scope": "全域" if row[1] == "GLOBAL" else "本伺服器",
         "added_by": row[2], "added_at": row[3]}
        for row in rows
    ]


def get_custom_regex_patterns(guild_id: str) -> list[str]:
    """執行時僅讀取 DB，不以 Python 預設清單作為備援。"""
    return [entry["pattern"] for entry in list_custom_regex_patterns_detail(guild_id)]


# -------------------------------------------------------
# 名稱比對排除詞 CRUD (name_excluded_words)
# -------------------------------------------------------

def add_name_excluded_word(guild_id: str, word: str, added_by: str) -> bool:
    """新增名稱排除詞；guild_id 可為伺服器 ID 或 "GLOBAL"。重複時回傳 False。"""
    word = word.strip()
    if not word or len(word) > 100:
        raise ValueError("排除詞長度必須為 1–100 字元。")
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
        cursor = conn.execute(
            """INSERT INTO name_excluded_words (guild_id, word, added_by, added_at)
               VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, word) DO NOTHING""",
            (str(guild_id), word, added_by, time.time())
        )
        return cursor.rowcount > 0


def remove_name_excluded_word(guild_id: str, word: str) -> bool:
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn, conn:
        cursor = conn.execute(
            "DELETE FROM name_excluded_words WHERE guild_id = ? AND word = ?",
            (str(guild_id), word.strip())
        )
        return cursor.rowcount > 0


def list_name_excluded_words_detail(guild_id: str) -> list[dict]:
    _init_all_settings_dbs()
    with closing(sqlite3.connect(DB_GUILD_SETTINGS)) as conn:
        rows = conn.execute(
            """SELECT word, guild_id, added_by, added_at FROM name_excluded_words
               WHERE guild_id IN ('GLOBAL', ?) ORDER BY guild_id, id""",
            (str(guild_id),)
        ).fetchall()
    return [
        {"word": row[0], "scope": "全域" if row[1] == "GLOBAL" else "本伺服器",
         "added_by": row[2], "added_at": row[3]}
        for row in rows
    ]


def get_name_excluded_words(guild_id: str) -> set[str]:
    """回傳全域 + 本伺服器的名稱排除詞 (小寫)；執行時僅讀取 DB。"""
    try:
        return {entry["word"].lower() for entry in list_name_excluded_words_detail(guild_id)}
    except sqlite3.Error as e:
        print(f"⚠️ [name_excluded_words] 讀取失敗: {e}")
        return set()


async def setup(bot):
    pass
