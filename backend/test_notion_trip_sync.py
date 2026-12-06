import os
import sqlite3
import sys
import unittest
from pathlib import Path

os.environ["MYTRIPLOG_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))

import notion_trip_sync
import server


class FakeTripNotionClient:
    def __init__(self):
        self.pages = {
            notion_trip_sync.DEFAULT_TRIP_DB_ID: [],
            notion_trip_sync.DEFAULT_EXPENSE_DB_ID: [],
        }
        self._seq = 1

    def __call__(self, method, path, token, body=None, timeout=20):
        if method == "POST" and path.endswith("/query"):
            did = path.split("/databases/")[1].split("/query")[0]
            return {"results": list(self.pages.get(did, [])), "has_more": False}
        if method == "POST" and path == "/pages":
            did = body["parent"]["database_id"]
            self._seq += 1
            pid = f"page-{self._seq}"
            row = {"id": pid, "last_edited_time": "2026-12-06T12:00:00+00:00", "properties": body["properties"]}
            self.pages.setdefault(did, []).append(row)
            return row
        if method == "PATCH" and path.startswith("/pages/"):
            pid = path.split("/pages/")[1]
            for rows in self.pages.values():
                for r in rows:
                    if r["id"] == pid:
                        r["properties"].update(body.get("properties", {}))
                        return r
        raise AssertionError(f"Unexpected {method} {path}")


class MyTripLogNotionSyncTests(unittest.TestCase):
    def _make_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE trips (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, destination TEXT NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL, total_budget INTEGER NOT NULL,
                currency TEXT NOT NULL, cover_emoji TEXT NOT NULL, status TEXT NOT NULL,
                memo TEXT NOT NULL, photos_json TEXT NOT NULL, extra_json TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE expenses (
                id TEXT PRIMARY KEY, trip_id TEXT NOT NULL, day_number INTEGER NOT NULL,
                title TEXT NOT NULL, amount REAL NOT NULL, currency TEXT NOT NULL,
                krw_amount INTEGER NOT NULL, category TEXT NOT NULL, spent_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """
        )
        return conn

    def test_seed_only_guard_prevents_fake_push(self):
        conn = self._make_conn()
        for tid in ("trip-tokyo-2026", "trip-jeju-archive"):
            server.apply_upsert_trip(
                conn,
                {
                    "id": tid,
                    "title": tid,
                    "destination": "도쿄",
                    "start_date": "2026-10-24",
                    "end_date": "2026-10-27",
                },
            )
        fake = FakeTripNotionClient()
        res = notion_trip_sync.reconcile_trips_and_expenses(
            conn,
            server.apply_upsert_trip,
            server.apply_upsert_expense,
            server.serialize_trip,
            req_fn=fake,
            token="secret_test",
        )
        self.assertEqual(res["trips_to_notion"], 0)
        self.assertEqual(len(fake.pages[notion_trip_sync.DEFAULT_TRIP_DB_ID]), 0)

    def test_bidirectional_trip_and_expense_reconcile(self):
        conn = self._make_conn()
        server.apply_upsert_trip(
            conn,
            {
                "id": "trip-real-danang",
                "title": "다낭&호이안 3박 4일",
                "destination": "다낭&호이안, 베트남",
                "country": "베트남",
                "start_date": "2027-03-25",
                "end_date": "2027-03-28",
                "total_budget": 1000000,
                "currency": "VND",
                "status": "planned",
                "updated_at": "2026-12-06T10:00:00+00:00",
            },
        )
        fake = FakeTripNotionClient()
        # Add a Notion-only past trip
        fake.pages[notion_trip_sync.DEFAULT_TRIP_DB_ID].append(
            {
                "id": "notion-trip-osaka",
                "last_edited_time": "2026-12-06T11:00:00+00:00",
                "properties": {
                    "여행명": {"type": "title", "title": [{"plain_text": "오사카 여행"}]},
                    "목적지": {"type": "rich_text", "rich_text": [{"plain_text": "오사카, 일본"}]},
                    "국가": {"type": "rich_text", "rich_text": [{"plain_text": "일본"}]},
                    "기간": {"type": "date", "date": {"start": "2023-08-10", "end": "2023-08-14"}},
                    "상태": {"type": "select", "select": {"name": "완료"}},
                    "통화": {"type": "select", "select": {"name": "JPY"}},
                    "총 예산_KRW": {"type": "number", "number": 1000000},
                    "메모": {"type": "rich_text", "rich_text": []},
                    "SyncID": {"type": "rich_text", "rich_text": []},
                },
            }
        )
        res = notion_trip_sync.reconcile_trips_and_expenses(
            conn,
            server.apply_upsert_trip,
            server.apply_upsert_expense,
            server.serialize_trip,
            req_fn=fake,
            token="secret_test",
        )
        self.assertEqual(res["trips_to_notion"], 1)
        self.assertEqual(res["trips_to_local"], 1)
        all_local = conn.execute("SELECT id, title FROM trips").fetchall()
        self.assertEqual(len(all_local), 2)


if __name__ == "__main__":
    unittest.main()
