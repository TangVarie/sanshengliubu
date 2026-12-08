"""autowriter.project_context 的读写(认领 / 心跳 / 回收 / 写回), 全部条件更新(CAS)。

客户端: 用 worker 同一套 SUPABASE_URL / SUPABASE_KEY, 但**另建**两个绑定 schema 的
客户端(autowriter 读写、truth_vault 只读), 不碰 worker 主循环那个 SupabaseClient 单例。
原因: requirements 放行的 supabase<3 里有的版本 ``client.schema(x)`` 会改掉父客户端的
Accept-Profile —— 在主线程还在读写 public.pipeline_runs 时, 那等于把流水线的查询也切走。
各自建客户端就没有这个耦合。写只走 autowriter 客户端, 从不写 public.*。

表结构(由写作台仓的迁移 024 建; 本仓只依赖下面这些列):
  id, project_id, version, status(pending|building|ready|failed|retired),
  materials, parts(jsonb), direction, materials_sha, card(jsonb), review(jsonb),
  run(jsonb), attempts, claimed_at, heartbeat_at, error_class, created_at, ready_at
可选列(启动时探测, 有就用, 没有不报错): claimable_at(024 有, NOT NULL: 最后一段进来 + 90 秒; 认领的 CAS
也带上它)、not_before / updated_at(防抖的旧写法)、hints(jsonb 对象, 品类线索 {"tv": TV 品类词, "basis": "brand"},
由写作台 insert_context_part 按品牌表写; 写作台 a13e038 在 024 里加上了。TV 映射那一档本仓自己读 tv_project_map,
比这一列优先; 读到空就跳过品牌表这一档, 见 docs/context-card.md)。

024 的两条部分唯一索引: 一个项目最多一行 pending、最多一行 building。写作台**从不碰** building 行:
整理中又贴来一段, 它开新的一版(version+1, pending, 带上旧版的资料)。所以本仓:
  · 同项目还有 building 行时不认领它的 pending 行(否则撞「一行 building」的索引);
  · 僵尸回收 / 可重试的失败, 只有在**没有更新的一版**时才放回 pending, 有就标 failed(superseded)——
    放回 pending 会撞「一行 pending」的索引, 而且新的一版已经带着这些资料;
  · 每一行的回收 / 认领各自 try, 一行出错不挡别的项目。

认领 = CAS: status 还是 pending、attempts 还是读到的那个、claimable_at 已到(024 文件头写的条件 —— 读完队列到
认领之间写作台又并进一段、把 claimable_at 往后推了 90 秒, 这次认领就落空, 等这一段的防抖)。
认领令牌 = 本次写进去的 claimed_at。心跳与写回都带「status=building 且 claimed_at=令牌」
条件: 行被退掉(retired)、被人手动改了、或被别的 worker 回收再认领, 这一单的写回就落空(superseded)。
心跳顺带写一份这一单到目前为止的 run(花了多少), 进程被强杀时下一次认领也知道这一行已经花掉了多少。
"""

from __future__ import annotations

import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("context_card.store")

TABLE = "project_context"
_BASE_COLS = "id,project_id,version,status,attempts,created_at,run"
_OPTIONAL_COLS = ("claimable_at", "not_before", "updated_at")
_OPEN_OR_DONE = ["pending", "building", "ready"]
_BRANDS_TTL_SECONDS = 600


def key_role(key: str | None) -> str:
    """SUPABASE_KEY 是什么角色。只返回一个词, 从不返回 key 本身。"""
    k = (key or "").strip()
    if not k:
        return "missing"
    if k.startswith("sb_secret_"):
        return "secret"
    if k.startswith("sb_publishable_"):
        return "publishable"
    parts = k.split(".")
    if len(parts) == 3:
        try:
            pad = "=" * (-len(parts[1]) % 4)
            role = json.loads(base64.urlsafe_b64decode(parts[1] + pad)).get("role")
            return str(role) if role in ("service_role", "anon", "authenticated") else "other"
        except Exception:  # noqa: BLE001
            return "unknown"
    return "unknown"


def make_clients() -> tuple[Any, Any, str]:
    """(autowriter 客户端, truth_vault 客户端, key 角色词)。"""
    from supabase import create_client

    try:
        from supabase import ClientOptions
    except ImportError:  # pragma: no cover — 老版本路径
        from supabase.lib.client_options import ClientOptions

    from utils.secrets_compat import get_secret

    url = get_secret("SUPABASE_URL")
    key = get_secret("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("missing SUPABASE_URL / SUPABASE_KEY")
    aw = create_client(url, key, options=ClientOptions(schema="autowriter"))
    tv = create_client(url, key, options=ClientOptions(schema="truth_vault"))
    return aw, tv, key_role(key)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


class ContextStore:
    def __init__(self, aw: Any, tv: Any = None, *, role: str = "unknown"):
        self.aw = aw
        self.tv = tv
        self.role = role
        self.optional_cols: tuple[str, ...] = ()
        self._brands: tuple[float, list[str]] | None = None

    # ── 启动探测 ──
    def probe(self) -> dict:
        """表在不在、可选列有哪些、truth_vault 读不读得到。只回状态词与计数。"""
        out: dict[str, Any] = {"key_role": self.role}
        try:
            resp = self.aw.table(TABLE).select("id", count="exact").limit(1).execute()
            out["table"] = "ok"
            out["rows"] = getattr(resp, "count", None)
        except Exception as exc:  # noqa: BLE001
            out["table"] = f"missing:{type(exc).__name__}"
            return out
        cols = []
        for c in _OPTIONAL_COLS + ("hints",):
            try:
                self.aw.table(TABLE).select(c).limit(1).execute()
                cols.append(c)
            except Exception:  # noqa: BLE001
                pass
        self.optional_cols = tuple(c for c in cols if c in _OPTIONAL_COLS)
        out["optional_cols"] = cols
        if self.tv is None:
            out["tv_read"] = "off"
        else:
            try:
                self.tv.table("projects").select("project_id").limit(1).execute()
                out["tv_read"] = "ok"
            except Exception as exc:  # noqa: BLE001
                out["tv_read"] = f"no:{type(exc).__name__}"
        return out

    # ── 队列 ──
    def list_pending(self, now_iso: str | None = None, limit: int = 200) -> list[dict]:
        """攒着的行。有 claimable_at 列(024)时只读已经到点的、按它排(024 在这一列上有部分索引) —— 原来按 created_at
        取前 20 条再在 runner 里筛, 前 20 条都还没到点(资料还在一段段进来)时, 后面已经能整理的项目一条也轮不到(Codex 12-08)。
        每个项目最多一条 pending(024 的唯一索引), 行数是项目数的量级; 取满 limit 记一条 warning, 不悄悄截断。"""
        cols = ",".join((_BASE_COLS,) + self.optional_cols)
        q = self.aw.table(TABLE).select(cols).eq("status", "pending")
        if now_iso and "claimable_at" in self.optional_cols:
            q = q.lte("claimable_at", now_iso).order("claimable_at")
        else:
            q = q.order("created_at")
        rows = list(q.limit(limit).execute().data or [])
        if len(rows) >= limit:
            logger.warning("[context] 攒着的行取满 %d 条, 再往后的这一轮看不到", limit)
        return rows

    def try_claim(self, row_id: str, attempts_seen: int, token: str, now_iso: str | None = None) -> bool:
        """pending → building。条件: 还是 pending、attempts 还是读到的、claimable_at 已到(有这一列时)。"""
        q = (self.aw.table(TABLE)
             .update({"status": "building", "claimed_at": token, "heartbeat_at": token,
                      "attempts": int(attempts_seen) + 1, "error_class": None})
             .eq("id", row_id).eq("status", "pending").eq("attempts", int(attempts_seen)))
        if "claimable_at" in self.optional_cols:
            q = q.lte("claimable_at", now_iso or token)
        return bool(q.execute().data)

    def building_projects(self) -> set[str]:
        """有 building 行的项目(这些项目的 pending 行先不认领)。"""
        rows = (self.aw.table(TABLE).select("project_id").eq("status", "building")
                .limit(200).execute()).data or []
        return {str(r.get("project_id")) for r in rows if r.get("project_id")}

    def newer_version_exists(self, project_id: Any, version: Any) -> bool:
        """同项目有没有比 version 更新的一版(攒着的 / 整理中的 / 整理好的)。有就说明这一版的资料已经带进新版了。"""
        try:
            v = int(version)
        except (TypeError, ValueError):
            return False
        rows = (self.aw.table(TABLE).select("id").eq("project_id", project_id).gt("version", v)
                .in_("status", _OPEN_OR_DONE).limit(1).execute()).data or []
        return bool(rows)

    def refund(self, row_id: str, token: str, attempts_seen: int, run: dict) -> bool:
        """认领被收回、行又回到 pending(令牌还是这一单的)时退还这一次认领: run.refunded + 1。"""
        resp = (self.aw.table(TABLE).update({"run": run})
                .eq("id", row_id).eq("status", "pending").eq("claimed_at", token)
                .eq("attempts", int(attempts_seen)).execute())
        return bool(resp.data)

    def fail_pending(self, row_id: str, attempts_seen: int, error_class: str) -> bool:
        resp = (self.aw.table(TABLE).update({"status": "failed", "error_class": error_class})
                .eq("id", row_id).eq("status", "pending").eq("attempts", int(attempts_seen))
                .execute())
        return bool(resp.data)

    def fetch_row(self, row_id: str) -> dict | None:
        resp = self.aw.table(TABLE).select("*").eq("id", row_id).limit(1).execute()
        return (resp.data or [None])[0]

    def heartbeat(self, row_id: str, token: str, run: dict | None = None) -> bool:
        """心跳(带令牌)。给了 run 就一起写: 这一单到目前为止的花费(累计值), 进程被强杀也不丢账。"""
        fields: dict[str, Any] = {"heartbeat_at": _iso(datetime.now(timezone.utc))}
        if run is not None:
            fields["run"] = run
        resp = (self.aw.table(TABLE).update(fields)
                .eq("id", row_id).eq("status", "building").eq("claimed_at", token).execute())
        return bool(resp.data)

    def finish(self, row_id: str, token: str, fields: dict) -> bool:
        resp = (self.aw.table(TABLE).update(fields)
                .eq("id", row_id).eq("status", "building").eq("claimed_at", token).execute())
        return bool(resp.data)

    # ── 僵尸 ──
    def list_stale(self, cutoff_iso: str, limit: int = 20) -> list[dict]:
        cols = "id,project_id,version,attempts,heartbeat_at,claimed_at,run"
        rows = list((self.aw.table(TABLE).select(cols).eq("status", "building")
                     .lt("heartbeat_at", cutoff_iso).limit(limit).execute()).data or [])
        rows += list((self.aw.table(TABLE).select(cols).eq("status", "building")
                      .is_("heartbeat_at", "null").lt("claimed_at", cutoff_iso)
                      .limit(limit).execute()).data or [])
        return rows

    def reclaim(self, row: dict, cutoff_iso: str, *, to_status: str, error_class: str) -> bool:
        q = (self.aw.table(TABLE).update({"status": to_status, "error_class": error_class})
             .eq("id", row["id"]).eq("status", "building"))
        if row.get("heartbeat_at"):
            q = q.lt("heartbeat_at", cutoff_iso)
        else:
            q = q.is_("heartbeat_at", "null").lt("claimed_at", cutoff_iso)
        return bool(q.execute().data)

    # ── 月度用量 ──
    def month_attempts(self, since_iso: str) -> int:
        rows = (self.aw.table(TABLE).select("id,attempts").gte("claimed_at", since_iso)
                .limit(2000).execute()).data or []
        return sum(max(1, int(r.get("attempts") or 0)) for r in rows)

    # ── 项目信息(只读)──
    def project_info(self, project_id: str) -> dict:
        try:
            rows = (self.aw.table("projects").select("name,brand").eq("id", project_id)
                    .limit(1).execute()).data or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 读项目信息失败(%s)", type(exc).__name__)
            return {}
        return rows[0] if rows else {}

    def tv_links(self, project_id: str) -> tuple[list[str], list[str]]:
        """(映射到的 TV 项目品类, 这些 TV 项目的品牌 —— 算本项目自己的)。读不到回空。"""
        if self.tv is None:
            return [], []
        try:
            ids = [r["tv_project_id"] for r in (self.aw.table("tv_project_map").select("tv_project_id")
                                                 .eq("project_id", project_id).execute()).data or []
                   if r.get("tv_project_id")]
            if not ids:
                return [], []
            rows = (self.tv.table("projects").select("project_id,brand,category")
                    .in_("project_id", sorted(set(ids))).execute()).data or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 读 TV 映射失败(%s), 品类改走其它来源", type(exc).__name__)
            return [], []
        cats = sorted({str(r.get("category")) for r in rows if r.get("category")})
        brands = [str(r.get("brand")) for r in rows if r.get("brand")]
        return cats, brands

    def all_brands(self) -> list[str] | None:
        """登记过的全部品牌(TV 项目 + 写作台项目)。10 分钟缓存; 都读不到回 None。"""
        now = time.monotonic()
        if self._brands and now - self._brands[0] < _BRANDS_TTL_SECONDS:
            return list(self._brands[1])
        out: list[str] = []
        ok = False
        for client in (self.tv, self.aw):
            if client is None:
                continue
            try:
                rows = client.table("projects").select("brand").limit(5000).execute().data or []
                out.extend(str(r.get("brand")) for r in rows if r.get("brand"))
                ok = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("[context] 读品牌表失败(%s)", type(exc).__name__)
        if not ok:
            return None
        self._brands = (now, out)
        return list(out)


def month_start_iso(now: datetime) -> str:
    """北京时间自然月的起点(UTC ISO)。"""
    bj = now.astimezone(timezone(timedelta(hours=8)))
    start = bj.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return _iso(start)
