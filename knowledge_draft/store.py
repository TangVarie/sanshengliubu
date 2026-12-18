"""autowriter.knowledge_draft_jobs 的读写(认领 / 心跳 / 回收 / 写回), 全部条件更新(CAS)。

表由写作台仓的迁移 030 建; 本仓只依赖这些列: id, pack, status(pending|running|done|failed), scope, seeds(jsonb 数组),
want, material(jsonb 对象), material_notes, requested_by, attempts, claimed_at, heartbeat_at, finished_at,
result(jsonb 对象), error_class, created_at。030 的部分唯一索引: 一个包最多一行在排队或在起草 —— 本仓只改已有的行,
从不新建, 放回 pending 是同一行, 撞不上。

客户端: 背景卡同一个 make_clients()(绑定 autowriter schema 的那个); 知识条目(knowledge_packs / knowledge_entries /
knowledge_revisions)也用它, 经写作台自己的 knowledge.add_drafts 写, 只新增待核条目。

认领 = CAS: status 还是 pending、attempts 还是读到的那个。认领令牌 = 写进去的 claimed_at; 心跳与写回都带
「status=running 且 claimed_at=令牌」, 行被人动过或被回收再认领, 这一单的写回就落空。心跳顺带写到目前为止的 result
(花了多少、起草了几条), 进程被强杀也不丢账。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("knowledge_draft.store")

TABLE = "knowledge_draft_jobs"
_QUEUE_COLS = "id,pack,status,attempts,result,created_at"
_STALE_COLS = "id,pack,attempts,heartbeat_at,claimed_at,result"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class DraftStore:
    def __init__(self, aw: Any, *, role: str = "unknown"):
        self.aw = aw
        self.role = role

    # ── 启动探测 ──
    def probe(self) -> dict:
        """单子表、知识包表在不在。只回状态词与计数。"""
        out: dict[str, Any] = {"key_role": self.role}
        try:
            resp = self.aw.table(TABLE).select("id", count="exact").limit(1).execute()
            out["table"] = "ok"
            out["rows"] = getattr(resp, "count", None)
        except Exception as exc:  # noqa: BLE001
            out["table"] = f"missing:{type(exc).__name__}"
            return out
        try:
            self.aw.table("knowledge_packs").select("pack").limit(1).execute()
            out["packs"] = "ok"
        except Exception as exc:  # noqa: BLE001
            out["packs"] = f"missing:{type(exc).__name__}"
        return out

    # ── 队列 ──
    def list_pending(self, limit: int = 20) -> list[dict]:
        rows = (self.aw.table(TABLE).select(_QUEUE_COLS).eq("status", "pending").order("created_at")
                .limit(limit).execute()).data or []
        return list(rows)

    def try_claim(self, row_id: str, attempts_seen: int, token: str) -> bool:
        resp = (self.aw.table(TABLE)
                .update({"status": "running", "claimed_at": token, "heartbeat_at": token,
                         "attempts": int(attempts_seen) + 1, "error_class": None})
                .eq("id", row_id).eq("status", "pending").eq("attempts", int(attempts_seen)).execute())
        return bool(resp.data)

    def fail_pending(self, row_id: str, attempts_seen: int, error_class: str, now_iso: str) -> bool:
        resp = (self.aw.table(TABLE).update({"status": "failed", "error_class": error_class, "finished_at": now_iso})
                .eq("id", row_id).eq("status", "pending").eq("attempts", int(attempts_seen)).execute())
        return bool(resp.data)

    def fetch_row(self, row_id: str) -> dict | None:
        resp = self.aw.table(TABLE).select("*").eq("id", row_id).limit(1).execute()
        return (resp.data or [None])[0]

    def heartbeat(self, row_id: str, token: str, result: dict | None = None) -> bool:
        fields: dict[str, Any] = {"heartbeat_at": _iso(datetime.now(timezone.utc))}
        if result is not None:
            fields["result"] = result
        resp = (self.aw.table(TABLE).update(fields)
                .eq("id", row_id).eq("status", "running").eq("claimed_at", token).execute())
        return bool(resp.data)

    def finish(self, row_id: str, token: str, fields: dict) -> bool:
        resp = (self.aw.table(TABLE).update(fields)
                .eq("id", row_id).eq("status", "running").eq("claimed_at", token).execute())
        return bool(resp.data)

    # ── 僵尸 ──
    def list_stale(self, cutoff_iso: str, limit: int = 20) -> list[dict]:
        rows = list((self.aw.table(TABLE).select(_STALE_COLS).eq("status", "running")
                     .lt("heartbeat_at", cutoff_iso).limit(limit).execute()).data or [])
        rows += list((self.aw.table(TABLE).select(_STALE_COLS).eq("status", "running")
                      .is_("heartbeat_at", "null").lt("claimed_at", cutoff_iso).limit(limit).execute()).data or [])
        return rows

    def reclaim(self, row: dict, cutoff_iso: str, fields: dict) -> bool:
        q = self.aw.table(TABLE).update(fields).eq("id", row["id"]).eq("status", "running")
        if row.get("heartbeat_at"):
            q = q.lt("heartbeat_at", cutoff_iso)
        else:
            q = q.is_("heartbeat_at", "null").lt("claimed_at", cutoff_iso)
        return bool(q.execute().data)

    # ── 月度花费 ──
    def month_spend(self, since_iso: str) -> float:
        """本月(北京时间)认领过的单子一共花了多少美元(result.cost_usd 相加, 心跳里写的是累计值)。"""
        rows = (self.aw.table(TABLE).select("id,result").gte("claimed_at", since_iso)
                .limit(2000).execute()).data or []
        total = 0.0
        for r in rows:
            res = r.get("result") if isinstance(r.get("result"), dict) else {}
            try:
                total += max(0.0, float(res.get("cost_usd") or 0.0))
            except (TypeError, ValueError):
                continue
        return total
