"""Read-only JSON-lines sidecar for the dsh-wx host plugin.

Wraps the mature ``wxreader`` layer that ships with ``dsh-wechat-todo``
(SQLCipher key store, shard discovery, message rendering, 91 tests) so the
model gets four real tools instead of remembering subprocess incantations.

Protocol: one JSON object per line on stdin, one JSON object per line on
stdout.  Request ``{"id": 7, "cmd": "search", "args": {...}}``; reply either
``{"id": 7, "ok": true, "data": ...}`` or
``{"id": 7, "ok": false, "error": {"code": "...", "message": "..."}}``.

Everything here is read-only against WeChat: no message is ever sent, nothing
is written back, and the key store is only read.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))


def _dsh_home() -> str:
    """Resolve the DSH home directory the same way the host does."""
    return os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")


def _load_reader_root(explicit: str) -> str:
    """Locate the ``wxreader`` python package (the dsh-wechat-todo bridge).

    Resolution order: the configured ``readerRoot``, then the two places
    ``dsh-wechat-todo`` actually lands - a linked source checkout under
    ``<dsh-home>/dsh-plugins`` and an installed copy under the profile's
    ``node_modules``. Nothing is hard-coded to one machine.
    """
    home = _dsh_home()
    profile = os.environ.get("DSH_PROFILE") or "desktop"
    candidates = [
        explicit,
        os.path.join(home, "dsh-plugins", "dsh-wechat-todo", "bridge"),
        os.path.join(home, "profiles", profile, "node_modules",
                     "dsh-wechat-todo", "bridge"),
    ]
    for cand in candidates:
        if cand and os.path.isdir(os.path.join(cand, "wxreader")):
            return cand
    raise RuntimeError(
        "wxreader not found; set readerRoot in the plugin config to the "
        "dsh-wechat-todo bridge directory (looked in: "
        + ", ".join(c for c in candidates if c) + ")"
    )


READER_ROOT = _load_reader_root(os.environ.get("WX_READER_ROOT", ""))
if READER_ROOT not in sys.path:
    sys.path.insert(0, READER_ROOT)

import wxreader  # noqa: E402
from wxreader import config as wxconfig  # noqa: E402
from wxreader import store as wxstore  # noqa: E402


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


class Sidecar:
    def __init__(self, config_path: str, keys_path: str | None):
        self.config_path = config_path
        self.keys_path = keys_path
        self.reader: Any = None
        self._opened_at = 0.0

    def _ensure_reader(self) -> Any:
        if self.reader is None:
            self.reader = wxreader.WeChatReader.from_files(
                self.config_path, self.keys_path
            )
            self._opened_at = time.time()
        return self.reader

    # -- rendering helpers ---------------------------------------------
    def _sender_name(self, shard: str, sender_id: Any) -> str:
        try:
            names = self.reader.pool.name2id(shard)
            username = names.get(int(sender_id or 0)) or ""
        except Exception:
            return ""
        if not username:
            return ""
        if username == self.reader.self_username:
            return self.reader.self_nickname() or "我"
        return self.reader._contact_name(username) or username

    def _render(self, content: Any, local_type: Any) -> tuple[str, str]:
        kind = wxstore.kind_of(int(local_type or 1))
        try:
            text = wxstore.decode_text(content)
        except Exception:
            text = str(content) if isinstance(content, str) else ""
        try:
            rendered = wxstore._render_text(text, kind)
        except Exception:
            rendered = text
        return kind, (rendered or "").strip()

    # -- commands -------------------------------------------------------
    def cmd_health(self, _args: dict) -> dict:
        reader = self._ensure_reader()
        health = _jsonable(reader.health())
        health["readerRoot"] = READER_ROOT
        health["openedAgoSec"] = round(time.time() - self._opened_at, 1)
        return {
            "health": health,
            "selfUsername": reader.self_username,
            "selfNickname": reader.self_nickname(),
            "configPath": self.config_path,
        }

    def cmd_chats(self, args: dict) -> dict:
        """Direct chats and groups with message counts, newest activity first."""
        reader = self._ensure_reader()
        keyword = str(args.get("keyword") or "").strip().lower()
        limit = int(args.get("limit") or 60)
        include_chats = bool(args.get("includeChatsUnit", True))
        stats = reader.chat_stats()
        rows = []
        for chat in reader.list_chats(limit=2000):
            stat = stats.get(chat.username) or {}
            count = int(stat.get("count") or 0)
            if count <= 0:
                continue
            label = chat.label or chat.username
            if keyword and keyword not in label.lower() and keyword not in chat.username.lower():
                continue
            rows.append(
                {
                    "username": chat.username,
                    "label": label,
                    "isGroup": chat.is_group,
                    "messageCount": count,
                    "lastTime": int(stat.get("last") or 0) * 1000,
                }
            )
        if include_chats:
            for chat in reader.list_groups():
                if any(r["username"] == chat.username for r in rows):
                    continue
                stat = stats.get(chat.username) or {}
                count = int(stat.get("count") or 0)
                if count <= 0:
                    continue
                label = chat.label or chat.username
                if keyword and keyword not in label.lower() and keyword not in chat.username.lower():
                    continue
                rows.append(
                    {
                        "username": chat.username,
                        "label": label,
                        "isGroup": True,
                        "messageCount": count,
                        "lastTime": int(stat.get("last") or 0) * 1000,
                    }
                )
        rows.sort(key=lambda r: -r["lastTime"])
        return {"total": len(rows), "chats": rows[:limit]}

    def cmd_messages(self, args: dict) -> dict:
        reader = self._ensure_reader()
        chat = str(args.get("chat") or "").strip()
        if not chat:
            raise ValueError("chat is required")
        page = reader.history(
            chat,
            limit=int(args.get("limit") or 40),
            offset=int(args.get("offset") or 0),
            since=args.get("since") or "",
            before=args.get("before") or "",
            ascending=bool(args.get("ascending")),
        )
        out = []
        for m in page.messages:
            out.append(
                {
                    "id": str(m.key),
                    "time": m.create_time * 1000,
                    "kind": m.kind,
                    "text": (m.text or "").strip(),
                    "sender": m.sender_username,
                    "senderName": m.sender_display or m.sender_username,
                    "fromMe": m.from_me,
                }
            )
        return {
            "chat": chat,
            "messages": out,
            "hasMore": page.has_more,
            "nextOffset": page.next_offset,
            "scanned": page.scanned,
        }

    def cmd_search(self, args: dict) -> dict:
        """Keyword scan across every shard, including the WeCom interop db."""
        reader = self._ensure_reader()
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            raise ValueError("keyword is required")
        limit = max(1, min(int(args.get("limit") or 50), 500))
        chat_only = str(args.get("chat") or "").strip()
        since = str(args.get("since") or "").strip()
        since_epoch = wxstore.local_date_to_epoch(since) if since else 0
        like = "%" + keyword + "%"
        hits = []
        scanned = 0
        started = time.time()
        for shard, path in reader.pool.shard_paths().items():
            try:
                conn = reader.pool.open(path)
                tables = [
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table' AND name LIKE 'Msg_%'"
                    ).fetchall()
                ]
            except Exception:
                continue
            for table in tables:
                owner = reader.pool.username_for_table(shard, str(table)) or ""
                if chat_only and owner and owner != chat_only:
                    continue
                try:
                    rows = conn.execute(
                        'SELECT local_id, create_time, local_type, real_sender_id, '
                        'message_content FROM "%s" WHERE message_content LIKE ? '
                        "ORDER BY create_time DESC LIMIT ?" % str(table),
                        (like, limit),
                    ).fetchall()
                except Exception:
                    continue
                for local_id, create_time, local_type, sender_id, content in rows:
                    scanned += 1
                    if since_epoch and int(create_time or 0) < since_epoch:
                        continue
                    kind, text = self._render(content, local_type)
                    if not text:
                        continue
                    hits.append(
                        {
                            "chat": owner or shard,
                            "chatLabel": reader._contact_name(owner) or owner,
                            "shard": shard,
                            "localId": local_id,
                            "time": int(create_time or 0) * 1000,
                            "kind": kind,
                            "senderName": self._sender_name(shard, sender_id),
                            "text": text[:600],
                        }
                    )
        hits.sort(key=lambda h: -h["time"])
        return {
            "keyword": keyword,
            "total": len(hits),
            "truncated": len(hits) >= limit,
            "scanSec": round(time.time() - started, 2),
            "hits": hits[:limit],
        }

    # -- 跨会话时间窗扫描（wx_scan）--------------------------------------
    #
    # 与 cmd_search 的区别：search 按关键词在全库找命中，scan 按时间窗把「所有会话」
    # 里这段时间的新消息按时间序吐出来，给上层做意图抽取用。
    #
    # 五条硬约束（每条对应一次实测踩坑，别改）：
    #  1. cursor 必须带 shard。local_id 只在单个 shard 内唯一，跨 shard 会重号
    #     （store.py 文件头已记：一个会话可以横跨多片）。所以 cursor 是
    #     {shard: [create_time, local_id]}，不是一对全局整数。
    #  2. 时间窗一律用库内 create_time 比较，不要把本地时间/字符串日期塞进 SQL。
    #  3. 先跨会话合并成一条时间线，再做 bigram Dice 0.85 去重；顺序反了会把
    #     「同一件事在两个群各说一遍」当成两条。
    #  4. 本工具不写任何状态：cursor 由调用方持有并回传。别去碰 flow 的
    #     meta.json / queued 那套命名空间。
    #  5. 本轮没有新数据就明确回 exhausted=True，让调用方立刻退出，别空转。
    _TABLE_META_TTL = 120.0

    def _table_meta(self) -> list:
        """每张 Msg_ 表的 (shard, table, owner, label, maxCt)，缓存 120s。

        没有这一层的话，每轮扫描都要对 884 张表全表比对时间窗；实测单表
        create_time 条件查询 2–21ms（表本身没有 create_time 索引），不发算。
        缓存后「没有新消息的会话」在 O(1) 里被跳过。
        """
        reader = self._ensure_reader()
        now = time.time()
        cached = getattr(self, "_meta_cache", None)
        if cached and now - self._meta_at < self._TABLE_META_TTL:
            return cached
        meta = []
        for shard, path in reader.pool.shard_paths().items():
            try:
                conn = self.reader.pool.open(path)
                tables = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table' AND name LIKE 'Msg_%'"
                    ).fetchall()
                ]
            except Exception:
                continue
            for table in tables:
                owner = self.reader.pool.username_for_table(shard, table) or ""
                try:
                    max_ct = conn.execute(
                        'SELECT MAX(create_time) FROM "%s"' % table
                    ).fetchone()[0]
                except Exception:
                    continue
                if not max_ct:
                    continue
                meta.append(
                    {
                        "shard": shard,
                        "table": table,
                        "owner": owner,
                        "label": (self.reader._contact_name(owner) or owner) if owner else shard,
                        "maxCt": int(max_ct),
                    }
                )
        self._meta_cache = meta
        self._meta_at = now
        return meta

    def _group_muted(self) -> dict:
        """群 username -> 是否免打扰。chat_room_notify==0 是本机的「免打扰开」。

        实测（contact.db，89+89 个群）：notify=0 共 89 群、179003 条、单群最多 49180；
        notify=1 共 89 群、20076 条、单群最多 4263。吵的那批全在 notify=0，
        所以 groupMode=unmuted 保留 notify==1。
        """
        cached = getattr(self, "_muted_cache", None)
        if cached is not None:
            return cached
        mapping = {}
        try:
            conn = self.reader.pool.open(self.reader.config.contact_db)
            for username, flag in conn.execute(
                "SELECT username, chat_room_notify FROM contact "
                "WHERE username LIKE '%@chatroom'"
            ).fetchall():
                mapping[str(username)] = int(flag or 0) == 0
        except Exception:
            mapping = {}
        self._muted_cache = mapping
        return mapping

    @staticmethod
    def _norm_text(value: Any) -> str:
        return re.sub(r"[\s，。、,.;；:：（）()\[\]【】「」“”\"'‘’·—…~!！？\-]+", "", str(value or ""))

    @staticmethod
    def _similar(a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        if len(a) < 2 or len(b) < 2:
            return 0.0

        def grams(s: str) -> dict:
            m: dict = {}
            for i in range(len(s) - 1):
                g = s[i : i + 2]
                m[g] = m.get(g, 0) + 1
            return m

        ga, gb = grams(a), grams(b)
        total = sum(ga.values()) + sum(gb.values())
        inter = sum(min(n, gb.get(g, 0)) for g, n in ga.items())
        return (2.0 * inter / total) if total else 0.0

    def cmd_scan(self, args: dict) -> Any:
        reader = self._ensure_reader()
        since = str(args.get("since") or "").strip()
        before = str(args.get("before") or "").strip()
        since_epoch = wxstore._bound(since, False) if since else 0
        before_epoch = wxstore._bound(before, True) if before else 0
        limit = max(1, min(int(args.get("limit") or 200), 2000))
        group_mode = str(args.get("groupMode") or "unmuted").strip().lower()
        noise = bool(args.get("noise", True))
        skip_self = bool(args.get("skipSelf", True))
        min_chars = max(0, int(args.get("minChars") if args.get("minChars") is not None else 4))
        dedupe_at = float(args.get("dedupe") if args.get("dedupe") is not None else 0.85)
        chat_only = str(args.get("chat") or "").strip()

        raw_cursor = args.get("cursor") or {}
        shard_cursor: dict = {}
        if isinstance(raw_cursor, dict):
            src = raw_cursor.get("shards") if isinstance(raw_cursor.get("shards"), dict) else raw_cursor
            for shard, pos in (src or {}).items():
                if isinstance(pos, (list, tuple)) and len(pos) >= 2:
                    try:
                        shard_cursor[str(shard)] = (int(pos[0]), int(pos[1]))
                    except Exception:
                        continue
                elif isinstance(pos, dict):
                    try:
                        shard_cursor[str(shard)] = (
                            int(pos.get("createTime") or 0),
                            int(pos.get("localId") or 0),
                        )
                    except Exception:
                        continue
            if not isinstance(raw_cursor.get("shards"), dict):
                # 只认同 {shards: {...}} 这一种形状，其余当空游标处理。
                shard_cursor = {}

        muted = self._group_muted() if group_mode != "all" else {}
        skipped = {"免打扰群": 0, "噪声": 0, "自己发的": 0, "太短": 0, "空正文": 0, "系统号": 0}
        noise_re = re.compile(
            r"^(\[图片\]|\[视频\]|\[语音\]|\[表情\]|\[动画表情\]|\[文件\]|\[位置\]|\[链接\]|"
            r"\[视频号\]|\[小程序\]|\[转账\]|\[红包\]|\[名片\]|\[拍一拍\]|\[语音通话\]|"
            r"嗯|哦|啊|好|好的|行|ok|OK|哈哈哈+|收到|在吗|\d+)$"
        )
        url_re = re.compile(r"^(https?://\S+\s*)+$")
        pat_re = re.compile(r"^.*拍了拍.*$")
        system_re = re.compile(r"(微信团队|文件传输助手|QQ邮箱提醒|ClawBot|小助手|服务通知|订阅号|公众号|助手)")

        candidates: list = []
        newest_seen = {s: 0 for s in reader.pool.shard_paths().keys()}
        exhausted = True
        for entry in self._table_meta():
            shard, table, owner = entry["shard"], entry["table"], entry["owner"]
            if chat_only and owner and owner != chat_only:
                continue
            is_group = owner.endswith("@chatroom") if owner else False
            if group_mode == "none" and is_group:
                skipped["免打扰群"] += 1
                continue
            if group_mode == "unmuted" and is_group and muted.get(owner, False):
                skipped["免打扰群"] += 1
                continue
            if system_re.search(entry["label"]):
                skipped["系统号"] += 1
                continue
            cur_ct, cur_lid = shard_cursor.get(shard, (0, 0))
            low = max(since_epoch, cur_ct)
            if entry["maxCt"] < low:
                continue
            if before_epoch and low > before_epoch:
                continue
            try:
                conn = reader.pool.open(reader.pool.shard_paths()[shard])
                rows = conn.execute(
                    'SELECT local_id, create_time, local_type, real_sender_id, message_content '
                    'FROM "%s" WHERE create_time >= ? '
                    'AND (create_time > ? OR local_id > ?) '
                    'AND (? = 0 OR create_time <= ?) '
                    "ORDER BY create_time ASC, local_id ASC LIMIT ?" % table,
                    (low, cur_ct, cur_lid, before_epoch, before_epoch or low, limit),
                ).fetchall()
            except Exception:
                continue
            if rows:
                exhausted = False
            for local_id, create_time, local_type, sender_id, content in rows:
                ct = int(create_time or 0)
                newest_seen[shard] = max(newest_seen[shard], ct)
                kind, text = self._render(content, local_type)
                if not text:
                    skipped["空正文"] += 1
                    continue
                if since_epoch and ct < since_epoch:
                    continue
                if before_epoch and ct > before_epoch:
                    continue
                sender_name = self._sender_name(shard, sender_id)
                is_self = bool(
                    sender_name
                    and reader.self_nickname()
                    and sender_name == reader.self_nickname()
                )
                if skip_self and is_self:
                    skipped["自己发的"] += 1
                    continue
                if noise and noise_re.match(text):
                    skipped["噪声"] += 1
                    continue
                if noise and url_re.match(text):
                    skipped["噪声"] += 1
                    continue
                if pat_re.match(text):
                    skipped["噪声"] += 1
                    continue
                if len(text) < min_chars:
                    skipped["太短"] += 1
                    continue
                candidates.append(
                    {
                        "shard": shard,
                        "table": table,
                        "chat": owner or shard,
                        "chatLabel": entry["label"],
                        "isGroup": is_group,
                        "localId": int(local_id),
                        "createTime": ct,
                        "kind": kind,
                        "senderName": sender_name,
                        "text": text[:600],
                        "_norm": self._norm_text(text),
                    }
                )

        # 约束 3：先跨会话合并成一条时间线，再判重。
        candidates.sort(key=lambda m: (m["createTime"], m["localId"]))
        kept: list = []
        kept_norms: list = []
        dropped_dup = 0
        for msg in candidates:
            nt = msg["_norm"]
            if dedupe_at > 0 and len(nt) >= 8 and any(
                self._similar(nt, k) >= dedupe_at for k in kept_norms
            ):
                dropped_dup += 1
                continue
            kept.append(msg)
            kept_norms.append(nt)
            if len(kept) >= limit:
                break

        next_cursor: dict = {}
        for msg in kept:
            shard = msg["shard"]
            prev = next_cursor.get(shard, (0, 0))
            pos = (msg["createTime"], msg["localId"])
            next_cursor[shard] = pos if pos > prev else prev
        for shard, pos in shard_cursor.items():
            if shard not in next_cursor:
                next_cursor[shard] = pos

        has_more = len(kept) < len(candidates)
        return {
            "messages": [
                {
                    "chat": m["chat"],
                    "chatLabel": m["chatLabel"],
                    "isGroup": m["isGroup"],
                    "shard": m["shard"],
                    "localId": m["localId"],
                    "time": m["createTime"] * 1000,
                    "kind": m["kind"],
                    "senderName": m["senderName"],
                    "text": m["text"],
                }
                for m in kept
            ],
            "count": len(kept),
            "candidates": len(candidates),
            "duplicates": dropped_dup,
            "hasMore": has_more,
            "exhausted": exhausted and not has_more,
            "skipped": skipped,
            "groupMode": group_mode,
            "window": {"since": since_epoch, "before": before_epoch},
            "cursor": {"shards": {k: [v[0], v[1]] for k, v in next_cursor.items()}},
        }

    def dispatch(self, request: dict) -> dict:
        cmd = str(request.get("cmd") or "")
        handler = getattr(self, "cmd_%s" % cmd, None)
        if handler is None:
            raise ValueError("unknown command: %s" % cmd)
        return handler(request.get("args") or {})


def main() -> int:
    defaults = wxconfig.ReaderConfig.default_paths()
    config_path = os.environ.get("WX_CONFIG") or defaults["config"]
    keys_path = os.environ.get("WX_KEYS") or None
    sidecar = Sidecar(config_path, keys_path)

    if "--selftest" in sys.argv:
        print(json.dumps(_jsonable(sidecar.cmd_health({})), ensure_ascii=False))
        return 0

    try:
        out = sys.stdout
        out.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[attr-defined]
    except Exception:
        out = sys.stdout
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.get("id")
            data = sidecar.dispatch(request)
            reply = {"id": request_id, "ok": True, "data": _jsonable(data)}
        except Exception as exc:
            reply = {
                "id": request_id,
                "ok": False,
                "error": {
                    "code": getattr(exc, "code", type(exc).__name__),
                    "message": str(exc),
                    "trace": traceback.format_exc(limit=3),
                },
            }
        out.write(json.dumps(reply, ensure_ascii=False) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())