"""Bidirectional Notion sync for MyTripLog (mytriplog.db <-> Notion 여행 허브 DB)."""

import datetime
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_TRIP_DB_ID = "42e7ac53-fd33-8113-b09c-c6bac8077550"
DEFAULT_EXPENSE_DB_ID = "42e7ac53-fd33-817f-ac79-d39efe5de656"

STATUS_TO_NOTION = {"planned": "예정", "ongoing": "진행중", "completed": "완료"}
STATUS_FROM_NOTION = {"예정": "planned", "진행중": "ongoing", "완료": "completed"}

CAT_TO_NOTION = {
    "flight": "항공",
    "lodging": "숙박",
    "food": "식비",
    "transport": "교통",
    "tour": "관광",
    "shopping": "쇼핑",
    "etc": "기타",
}
CAT_FROM_NOTION = {v: k for k, v in CAT_TO_NOTION.items()}
SEED_SAMPLE_IDS = {"trip-tokyo-2026", "trip-jeju-archive"}


def resolve_notion_token() -> str:
    env_tok = os.environ.get("NOTION_API_TOKEN", "").strip()
    if env_tok and not env_tok.startswith("YOUR_"):
        return env_tok
    davis_cfg = Path(__file__).resolve().parents[2] / "davis_manager" / "config.json"
    if davis_cfg.exists():
        try:
            tok = json.loads(davis_cfg.read_text(encoding="utf-8")).get("notion_api_token", "").strip()
            if tok and not tok.startswith("YOUR_"):
                return tok
        except Exception:
            pass
    return ""


def notion_request(method: str, path: str, token: str, body=None, timeout: int = 20) -> dict:
    url = f"https://api.notion.com/v1{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
        "User-Agent": "MyTripLog/1.0",
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    for attempt in range(5):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(e.headers.get("Retry-After", "1.5")) + 0.2)
            elif e.code >= 500:
                time.sleep(1.0 * (attempt + 1))
            else:
                raise RuntimeError(f"Notion HTTP {e.code}: {e.read().decode('utf-8', errors='ignore')}")
        except Exception:
            if attempt == 4:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Notion request failed: {method} {path}")


def _query_all(db_id: str, token: str, req_fn=notion_request) -> list:
    rows = []
    cursor = None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        res = req_fn("POST", f"/databases/{db_id}/query", token, payload)
        rows.extend(res.get("results", []))
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    return rows


def _prop_text(prop: dict) -> str:
    if not prop:
        return ""
    ptype = prop.get("type")
    if ptype in ("title", "rich_text"):
        return "".join(t.get("plain_text", "") for t in prop.get(ptype, [])).strip()
    if ptype == "select":
        sel = prop.get("select")
        return sel.get("name", "") if sel else ""
    if ptype == "number":
        val = prop.get("number")
        return str(val) if val is not None else ""
    return ""


def _parse_ts(ts: str) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def is_seed_only_db(conn) -> bool:
    rows = conn.execute("SELECT id FROM trips").fetchall()
    if not rows:
        return False
    ids = {r["id"] for r in rows}
    return ids.issubset(SEED_SAMPLE_IDS)


def reconcile_trips_and_expenses(
    conn,
    upsert_trip_fn,
    upsert_expense_fn,
    serialize_trip_fn,
    req_fn=notion_request,
    token: str = "",
    trip_db_id: str = "",
    expense_db_id: str = "",
    allow_seed_push: bool = False,
) -> dict:
    token = token or resolve_notion_token()
    if not token:
        return {"skipped": "missing_token"}

    trip_db_id = trip_db_id or os.environ.get("NOTION_TRIP_DB_ID", DEFAULT_TRIP_DB_ID)
    expense_db_id = expense_db_id or os.environ.get("NOTION_TRIP_EXPENSE_DB_ID", DEFAULT_EXPENSE_DB_ID)

    # Guard against MacBook dev DB pushing initial fake samples to production Notion
    seed_only = is_seed_only_db(conn) and not allow_seed_push

    local_trips = {r["id"]: serialize_trip_fn(r) for r in conn.execute("SELECT * FROM trips").fetchall()}
    local_expenses = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM expenses").fetchall()}

    notion_trip_rows = _query_all(trip_db_id, token, req_fn=req_fn)
    notion_trips_by_sync = {}
    for row in notion_trip_rows:
        props = row.get("properties", {})
        sync_id = _prop_text(props.get("SyncID")) or f"notion-{row['id'].replace('-', '')[:12]}"
        d_prop = props.get("기간", {}).get("date") or {}
        start_d = (d_prop.get("start") or "")[:10]
        end_d = (d_prop.get("end") or start_d)[:10]
        notion_trips_by_sync[sync_id] = {
            "page_id": row["id"],
            "sync_id": sync_id,
            "has_sync_id": bool(_prop_text(props.get("SyncID"))),
            "title": _prop_text(props.get("여행명")),
            "destination": _prop_text(props.get("목적지")),
            "country": _prop_text(props.get("국가")),
            "start_date": start_d,
            "end_date": end_d,
            "status": STATUS_FROM_NOTION.get(_prop_text(props.get("상태")), "planned"),
            "currency": _prop_text(props.get("통화")) or "KRW",
            "total_budget": int(props.get("총 예산_KRW", {}).get("number") or 0),
            "memo": _prop_text(props.get("메모")),
            "last_edited": _parse_ts(row.get("last_edited_time")),
            "last_edited_iso": row.get("last_edited_time") or datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

    stats = {
        "trips_to_notion": 0,
        "trips_to_local": 0,
        "trips_updated": 0,
        "expenses_to_notion": 0,
        "expenses_to_local": 0,
        "expenses_updated": 0,
    }
    trip_page_by_id = {sid: nt["page_id"] for sid, nt in notion_trips_by_sync.items()}

    # 1. Reconcile Trips
    if not seed_only:
        for tid, lt in local_trips.items():
            nt = notion_trips_by_sync.get(tid)
            props = {
                "여행명": {"title": [{"text": {"content": lt["title"]}}]},
                "목적지": {"rich_text": [{"text": {"content": lt.get("destination", "")}}]},
                "국가": {"rich_text": [{"text": {"content": lt.get("country", "")}}]},
                "기간": {"date": {"start": lt["start_date"], "end": lt["end_date"]}},
                "상태": {"select": {"name": STATUS_TO_NOTION.get(lt.get("status", "planned"), "예정")}},
                "통화": {"select": {"name": lt.get("currency", "KRW")}},
                "총 예산_KRW": {"number": int(lt.get("total_budget", 0))},
                "메모": {"rich_text": [{"text": {"content": lt.get("memo", "")[:1900]}}]},
                "SyncID": {"rich_text": [{"text": {"content": tid}}]},
            }
            if not nt:
                created = req_fn(
                    "POST",
                    "/pages",
                    token,
                    {
                        "parent": {"database_id": trip_db_id},
                        "icon": {"type": "external", "external": {"url": "https://api.iconify.design/lucide/plane.svg?color=%23808080"}},
                        "properties": props,
                    },
                )
                trip_page_by_id[tid] = created["id"]
                stats["trips_to_notion"] += 1
            else:
                local_ts = _parse_ts(lt.get("updated_at", ""))
                differs = (
                    lt["title"] != nt["title"]
                    or lt.get("status") != nt["status"]
                    or int(lt.get("total_budget", 0)) != int(nt["total_budget"])
                    or lt["start_date"] != nt["start_date"]
                    or lt["end_date"] != nt["end_date"]
                    or lt.get("memo", "") != nt["memo"]
                )
                if differs:
                    if nt["last_edited"] - local_ts > 10:
                        upsert_trip_fn(
                            conn,
                            {
                                **lt,
                                "title": nt["title"] or lt["title"],
                                "destination": nt["destination"] or lt["destination"],
                                "country": nt["country"] or lt.get("country", ""),
                                "start_date": nt["start_date"] or lt["start_date"],
                                "end_date": nt["end_date"] or lt["end_date"],
                                "status": nt["status"],
                                "currency": nt["currency"],
                                "total_budget": nt["total_budget"],
                                "memo": nt["memo"],
                                "updated_at": nt["last_edited_iso"],
                            },
                        )
                        stats["trips_updated"] += 1
                    elif local_ts - nt["last_edited"] > 10:
                        req_fn("PATCH", f"/pages/{nt['page_id']}", token, {"properties": props})
                        stats["trips_updated"] += 1

    # Notion-only trips -> local SQLite
    for sid, nt in notion_trips_by_sync.items():
        if sid in local_trips or not nt["title"] or not nt["start_date"]:
            continue
        if not nt["has_sync_id"]:
            req_fn("PATCH", f"/pages/{nt['page_id']}", token, {"properties": {"SyncID": {"rich_text": [{"text": {"content": sid}}]}}})
        upsert_trip_fn(
            conn,
            {
                "id": sid,
                "title": nt["title"],
                "destination": nt["destination"] or nt["title"],
                "country": nt["country"],
                "start_date": nt["start_date"],
                "end_date": nt["end_date"] or nt["start_date"],
                "total_budget": nt["total_budget"],
                "currency": nt["currency"],
                "cover_emoji": "✈️",
                "status": nt["status"],
                "memo": nt["memo"],
                "updated_at": nt["last_edited_iso"],
            },
        )
        stats["trips_to_local"] += 1

    # 2. Reconcile Expenses
    notion_exp_rows = _query_all(expense_db_id, token, req_fn=req_fn)
    notion_exps_by_sync = {}
    trip_sync_by_page_id = {pid: sid for sid, pid in trip_page_by_id.items()}
    for row in notion_exp_rows:
        props = row.get("properties", {})
        sync_id = _prop_text(props.get("SyncID")) or f"notion-exp-{row['id'].replace('-', '')[:12]}"
        rel = props.get("여행", {}).get("relation") or []
        rel_page_id = rel[0]["id"] if rel else ""
        trip_id = trip_sync_by_page_id.get(rel_page_id, "")
        d_prop = props.get("지출일", {}).get("date") or {}
        spent_at = (d_prop.get("start") or datetime.date.today().isoformat())[:10]
        notion_exps_by_sync[sync_id] = {
            "page_id": row["id"],
            "sync_id": sync_id,
            "has_sync_id": bool(_prop_text(props.get("SyncID"))),
            "trip_id": trip_id,
            "title": _prop_text(props.get("항목")),
            "day_number": int(props.get("일차", {}).get("number") or 1),
            "category": CAT_FROM_NOTION.get(_prop_text(props.get("카테고리")), "etc"),
            "amount": float(props.get("현지금액", {}).get("number") or 0),
            "currency": _prop_text(props.get("통화")) or "KRW",
            "krw_amount": int(props.get("원화금액_KRW", {}).get("number") or 0),
            "spent_at": spent_at,
            "last_edited": _parse_ts(row.get("last_edited_time")),
            "last_edited_iso": row.get("last_edited_time") or datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

    if not seed_only:
        for eid, le in local_expenses.items():
            ne = notion_exps_by_sync.get(eid)
            trip_page_id = trip_page_by_id.get(le["trip_id"])
            if not trip_page_id:
                continue
            props = {
                "항목": {"title": [{"text": {"content": le["title"]}}]},
                "여행": {"relation": [{"id": trip_page_id}]},
                "일차": {"number": int(le.get("day_number", 1))},
                "카테고리": {"select": {"name": CAT_TO_NOTION.get(le.get("category", "etc"), "기타")}},
                "현지금액": {"number": float(le.get("amount", 0))},
                "통화": {"select": {"name": le.get("currency", "KRW")}},
                "원화금액_KRW": {"number": int(le.get("krw_amount", 0))},
                "지출일": {"date": {"start": str(le.get("spent_at", ""))[:10]}},
                "SyncID": {"rich_text": [{"text": {"content": eid}}]},
            }
            if not ne:
                req_fn(
                    "POST",
                    "/pages",
                    token,
                    {
                        "parent": {"database_id": expense_db_id},
                        "icon": {"type": "external", "external": {"url": "https://api.iconify.design/lucide/credit-card.svg?color=%23808080"}},
                        "properties": props,
                    },
                )
                stats["expenses_to_notion"] += 1
            else:
                local_ts = _parse_ts(le.get("updated_at", ""))
                if int(le.get("krw_amount", 0)) != int(ne["krw_amount"]) or le["title"] != ne["title"]:
                    if ne["last_edited"] - local_ts > 10:
                        upsert_expense_fn(
                            conn,
                            {
                                **le,
                                "title": ne["title"] or le["title"],
                                "day_number": ne["day_number"],
                                "category": ne["category"],
                                "amount": ne["amount"],
                                "currency": ne["currency"],
                                "krw_amount": ne["krw_amount"],
                                "spent_at": ne["spent_at"],
                                "updated_at": ne["last_edited_iso"],
                            },
                        )
                        stats["expenses_updated"] += 1
                    elif local_ts - ne["last_edited"] > 10:
                        req_fn("PATCH", f"/pages/{ne['page_id']}", token, {"properties": props})
                        stats["expenses_updated"] += 1

    # Notion-only expenses -> local SQLite
    for sid, ne in notion_exps_by_sync.items():
        if sid in local_expenses or not ne["title"] or not ne["trip_id"]:
            continue
        if not ne["has_sync_id"]:
            req_fn("PATCH", f"/pages/{ne['page_id']}", token, {"properties": {"SyncID": {"rich_text": [{"text": {"content": sid}}]}}})
        upsert_expense_fn(
            conn,
            {
                "id": sid,
                "trip_id": ne["trip_id"],
                "day_number": ne["day_number"],
                "title": ne["title"],
                "amount": ne["amount"],
                "currency": ne["currency"],
                "krw_amount": ne["krw_amount"],
                "category": ne["category"],
                "spent_at": ne["spent_at"],
                "updated_at": ne["last_edited_iso"],
            },
        )
        stats["expenses_to_local"] += 1

    return stats
