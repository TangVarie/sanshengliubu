"""背景卡测试用的假 Supabase(PostgREST 链式查询的最小子集)与假模型。全部是合成数据。

假 Supabase 的语义要点:
  · 每次 execute() 在一把锁下完成「过滤 + 更新」—— 和 PostgREST 一条 UPDATE 语句一样原子,
    所以 CAS 认领只会有一个赢家;
  · 时间戳比较按时间而不是按字符串;
  · 每次写都记 (schema, table, op), 测试据此断言「只写 autowriter, 从不写 public」;
  · unique_open=True 时照写作台迁移 024 的两条部分唯一索引(一个项目最多一行 pending、最多一行 building)
    拒绝违反的 UPDATE / INSERT, 抛的异常文字和 PostgREST 的 23505 一样。
"""

from __future__ import annotations

import copy
import threading
from datetime import datetime, timezone
from typing import Any

from context_card.llm import LLMError


def _ts(v: Any):
    if not isinstance(v, str) or len(v) < 10 or v[4] != "-":
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _cmp(a: Any, b: Any) -> int:
    ta, tb = _ts(a), _ts(b)
    if ta is not None and tb is not None:
        a, b = ta, tb
    return (a > b) - (a < b)


class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    def __init__(self, db: "FakeDB", schema: str, table: str):
        self.db, self.schema, self.table = db, schema, table
        self.filters: list = []
        self.op = "select"
        self.payload: Any = None
        self.cols = "*"
        self._limit: int | None = None
        self._order: str | None = None
        self._desc = False
        self._range: tuple[int, int] | None = None
        self._count = None

    def select(self, cols="*", count=None):
        self.op, self.cols, self._count = "select", cols, count
        return self

    def update(self, payload):
        self.op, self.payload = "update", dict(payload)
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: _cmp(r.get(k), v) == 0 if r.get(k) is not None else v is None)
        return self

    def lt(self, k, v):
        self.filters.append(lambda r: r.get(k) is not None and _cmp(r.get(k), v) < 0)
        return self

    def gt(self, k, v):
        self.filters.append(lambda r: r.get(k) is not None and _cmp(r.get(k), v) > 0)
        return self

    def gte(self, k, v):
        self.filters.append(lambda r: r.get(k) is not None and _cmp(r.get(k), v) >= 0)
        return self

    def lte(self, k, v):
        self.filters.append(lambda r: r.get(k) is not None and _cmp(r.get(k), v) <= 0)
        return self

    def is_(self, k, v):
        assert v == "null"
        self.filters.append(lambda r: r.get(k) is None)
        return self

    def in_(self, k, vals):
        vals = list(vals)
        self.filters.append(lambda r: r.get(k) in vals)
        return self

    def order(self, k, desc=False):
        self._order = k
        self._desc = bool(desc)
        return self

    def range(self, start, end):
        self._range = (int(start), int(end))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        return self.db._execute(self)


class FakeClient:
    def __init__(self, db: "FakeDB", schema: str):
        self.db, self.schema = db, schema

    def table(self, name):
        return _Query(self.db, self.schema, name)


class FakeDB:
    def __init__(self):
        self.tables: dict[tuple[str, str], list[dict]] = {}
        self.writes: list[tuple[str, str, str]] = []
        self.missing: set[tuple[str, str]] = set()
        self.missing_cols: set[str] = set()
        self.lock = threading.Lock()
        self.on_update = None   # 可选回调: (query, rows_matched) → None
        self.unique_open = False

    def client(self, schema: str) -> FakeClient:
        return FakeClient(self, schema)

    def rows(self, schema: str, table: str) -> list[dict]:
        return self.tables.setdefault((schema, table), [])

    def _execute(self, q: _Query):
        key = (q.schema, q.table)
        if key in self.missing:
            raise RuntimeError("relation does not exist")
        if q.op == "select" and q.cols != "*":
            for c in q.cols.split(","):
                if c.strip() in self.missing_cols:
                    raise RuntimeError("column does not exist")
        with self.lock:
            rows = self.tables.setdefault(key, [])
            if q.op == "insert":
                self.writes.append((q.schema, q.table, "insert"))
                items = q.payload if isinstance(q.payload, list) else [q.payload]
                rows.extend(copy.deepcopy(items))
                return _Resp(copy.deepcopy(items))
            hit = [r for r in rows if all(f(r) for f in q.filters)]
            if self.unique_open and q.table == "project_context":
                self._check_unique(q, rows, hit)
            if q._order:
                hit.sort(key=lambda r: str(r.get(q._order) or ""), reverse=q._desc)
            if q.op == "update":
                self.writes.append((q.schema, q.table, "update"))
                if q._limit is not None:
                    hit = hit[:q._limit]
                for r in hit:
                    r.update(copy.deepcopy(q.payload))
                out = copy.deepcopy(hit)
            else:
                total = len(hit)
                if q._range is not None:
                    hit = hit[q._range[0]:q._range[1] + 1]
                if q._limit is not None:
                    hit = hit[:q._limit]
                if q.cols == "*":
                    out = copy.deepcopy(hit)
                else:
                    cols = [c.strip() for c in q.cols.split(",")]
                    out = [{c: copy.deepcopy(r.get(c)) for c in cols} for r in hit]
                return _Resp(out, total if q._count else None)
        if self.on_update:
            self.on_update(q, out)
        return _Resp(out)


    @staticmethod
    def _check_unique(q: "_Query", rows: list[dict], hit: list[dict]) -> None:
        if q.op == "update":
            status = (q.payload or {}).get("status")
            if status not in ("pending", "building"):
                return
            for h in hit[:q._limit] if q._limit is not None else hit:
                if any(o is not h and o.get("project_id") == h.get("project_id") and o.get("status") == status
                       for o in rows):
                    raise RuntimeError("{'code': '23505', 'message': 'duplicate key value violates unique "
                                       f"constraint \"project_context_one_{status}\"'}}")


class FakeLLM:
    """按岗位排队的假模型。每个回应是 dict(JSON 对象, 会被序列化成正文)、str(原样正文)、
    LLMError / Exception(抛出), 或 callable(stage, model, user) → 上述之一。
    dict 里可以带 __usage__=(输入, 输出)、__stop__="max_tokens"(截断)、__thought__=True(有思考块)、
    __text__="原样正文"(带了它就不序列化 dict, 用它当正文)。"""

    def __init__(self, script: dict[str, list] | None = None, *, usage=(1200, 800)):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls: list[dict] = []
        self.usage = usage
        self.lock = threading.Lock()

    def complete(self, *, stage, model, system, user, max_tokens):
        import json

        with self.lock:
            self.calls.append({"stage": stage, "model": model, "user": user, "max_tokens": max_tokens})
            queue = self.script.get(stage) or []
            item = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else {})
        if callable(item) and not isinstance(item, (dict, str)):
            item = item(stage, model, user)
        if isinstance(item, BaseException):
            raise item
        usage, stop, thought = self.usage, "end_turn", False
        if isinstance(item, dict) and any(k in item for k in ("__usage__", "__stop__", "__thought__", "__text__")):
            item = dict(item)
            usage = item.pop("__usage__", usage)
            stop = item.pop("__stop__", stop)
            thought = bool(item.pop("__thought__", False))
            if "__text__" in item:
                item = item.pop("__text__")
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        out = {"text": text, "input_tokens": usage[0], "output_tokens": usage[1], "stop_reason": stop}
        if thought:
            out["thought"] = True
        return out

    def stages(self) -> list[str]:
        return [c["stage"] for c in self.calls]


def content_filter():
    return LLMError("content_filter", status=400, exc_type="BadRequestError")
