# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""SQLite call history, so results survive restarts and the status page can show them."""

import json
import os
import sqlite3
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,           -- also the AudioSocket UUID
    created REAL NOT NULL,
    phone TEXT NOT NULL,
    callee TEXT,
    brief TEXT NOT NULL,           -- JSON
    status TEXT NOT NULL,          -- awaiting_approval | scheduled | queued | dialing | connected
                                   -- | finished | not_answered | failed | cancelled
    outcome TEXT,
    answers TEXT,                  -- JSON {question: answer}
    notes TEXT,                    -- JSON list
    transcript TEXT,               -- JSON list of [speaker, text]
    timings TEXT,                  -- JSON list: seconds from start to each transcript line
    recording TEXT,
    started REAL,
    ended REAL,
    error TEXT,
    schedule TEXT,                 -- JSON: run_at, calling-hours zone, approval, retries, attempts
    sources TEXT,                  -- JSON {question: [transcript line numbers]}
    campaign TEXT,                 -- the campaign it was placed for, or was open when it came in
    links TEXT                     -- JSON: callback_of, callbacks, return_of, return_for (campaigns.py)
);
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created REAL NOT NULL,
    closes REAL NOT NULL,
    questions TEXT,                -- JSON {name: question for a caller who fits the purpose}
    may_share TEXT,                -- JSON list: on calls the agent places
    incoming_share TEXT,           -- JSON list: with someone who rings in
    approved REAL,
    closed REAL
);
CREATE TABLE IF NOT EXISTS approved_numbers (
    number TEXT PRIMARY KEY,       -- as dialled (after the dialling rules)
    added REAL NOT NULL,
    call_id TEXT                   -- the call it was approved with
);
"""

JSON_COLUMNS = ("brief", "answers", "notes", "transcript", "timings", "schedule", "sources", "links")
CAMPAIGN_JSON = ("questions", "may_share", "incoming_share")
PENDING = ("awaiting_approval", "scheduled")


class Database:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.conn = sqlite3.connect(os.path.join(data_dir, "phone-agent.db"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(calls)")}
        if "timings" not in columns:  # databases from before 2026.11.1.1
            self.conn.execute("ALTER TABLE calls ADD COLUMN timings TEXT")
        if "schedule" not in columns:  # databases from before 2026.11.2.0
            self.conn.execute("ALTER TABLE calls ADD COLUMN schedule TEXT")
        if "campaign" not in columns:  # databases from before campaigns
            self.conn.execute("ALTER TABLE calls ADD COLUMN campaign TEXT")
            self.conn.execute("ALTER TABLE calls ADD COLUMN links TEXT")
        if "sources" not in columns:  # databases from before answer_sources
            self.conn.execute("ALTER TABLE calls ADD COLUMN sources TEXT")
        self.conn.commit()

    def fail_unfinished_calls(self) -> None:
        """At service start: calls that were live when it stopped can't be resumed.
        Calls still waiting for approval or their time are picked up again, and
        so is one that was waiting for a free line: it is "queued" until the
        moment it dials, so it never rang anyone."""
        self.conn.execute("UPDATE calls SET status = 'scheduled' WHERE status = 'queued'")
        self.conn.execute(
            "UPDATE calls SET status = 'failed', error = 'service restarted' "
            "WHERE status IN ('dialing', 'ringing', 'connected')"
        )
        self.conn.commit()

    def pending_calls(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            f"SELECT * FROM calls WHERE status IN ({', '.join('?' for _ in PENDING)}) ORDER BY created", PENDING
        ).fetchall()
        return [self._decode(r) for r in rows]

    def number_approved(self, number: str) -> bool:
        return self.conn.execute("SELECT 1 FROM approved_numbers WHERE number = ?", (number,)).fetchone() is not None

    def approve_number(self, number: str, call_id: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO approved_numbers VALUES (?, ?, ?)", (number, time.time(), call_id))
        self.conn.commit()

    def approved_numbers(self) -> list[dict[str, Any]]:
        # Who the number belongs to comes from the call it was approved with, if any.
        rows = self.conn.execute(
            "SELECT a.*, c.callee FROM approved_numbers a LEFT JOIN calls c ON c.id = a.call_id "
            "ORDER BY a.added DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def remove_number(self, number: str) -> bool:
        removed = self.conn.execute("DELETE FROM approved_numbers WHERE number = ?", (number,)).rowcount
        self.conn.commit()
        return bool(removed)

    def delete_call(self, call_id: str) -> bool:
        removed = self.conn.execute("DELETE FROM calls WHERE id = ?", (call_id,)).rowcount
        self.conn.commit()
        return bool(removed)

    def save_call(self, call: dict[str, Any]) -> None:
        row = {k: json.dumps(v) if k in JSON_COLUMNS else v for k, v in call.items()}
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self.conn.execute(f"INSERT OR REPLACE INTO calls ({cols}) VALUES ({marks})", tuple(row.values()))
        self.conn.commit()

    def _decode(self, row: sqlite3.Row) -> dict[str, Any]:
        call = dict(row)
        for key in JSON_COLUMNS:
            call[key] = json.loads(call[key]) if call[key] else None
        return call

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        return self._decode(row) if row else None

    def find_calls(self, limit: int, statuses: tuple[str, ...] | None = None, exclude: bool = False,
                   before: float | None = None) -> list[dict[str, Any]]:
        """Newest first. statuses: only these, or with exclude all but these.
        before: only calls created earlier than this."""
        where, args = [], []
        if statuses:
            where.append(f"status {'NOT ' if exclude else ''}IN ({', '.join('?' for _ in statuses)})")
            args += list(statuses)
        if before is not None:
            where.append("created < ?")
            args.append(before)
        sql = "SELECT * FROM calls" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY created DESC LIMIT ?"
        return [self._decode(r) for r in self.conn.execute(sql, (*args, limit)).fetchall()]

    def recent_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM calls ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [self._decode(r) for r in rows]

    def calls_since(self, since: float) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM calls WHERE created > ? ORDER BY created DESC", (since,)).fetchall()
        return [self._decode(r) for r in rows]

    def update_links(self, call_id: str, change) -> bool:
        """change(links) edits the dict in place. For a call that has ended:
        a live call keeps its own copy and would write over this."""
        row = self.conn.execute("SELECT links FROM calls WHERE id = ?", (call_id,)).fetchone()
        if row is None:
            return False
        links = json.loads(row["links"]) if row["links"] else {}
        change(links)
        self.conn.execute("UPDATE calls SET links = ? WHERE id = ?", (json.dumps(links), call_id))
        self.conn.commit()
        return True

    # Campaigns (campaigns.py)

    def save_campaign(self, campaign: dict[str, Any]) -> None:
        row = {k: json.dumps(v) if k in CAMPAIGN_JSON else v for k, v in campaign.items()}
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self.conn.execute(f"INSERT OR REPLACE INTO campaigns ({cols}) VALUES ({marks})", tuple(row.values()))
        self.conn.commit()

    def _campaign(self, row: sqlite3.Row) -> dict[str, Any]:
        campaign = dict(row)
        for key in CAMPAIGN_JSON:
            campaign[key] = json.loads(campaign[key]) if campaign[key] else ({} if key == "questions" else [])
        return campaign

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        return self._campaign(row) if row else None

    def campaigns(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM campaigns ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [self._campaign(r) for r in rows]

    def open_campaigns(self, now: float) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM campaigns WHERE closed IS NULL AND closes > ? ORDER BY created DESC", (now,)).fetchall()
        return [self._campaign(r) for r in rows]

    def campaign_calls(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM calls WHERE campaign = ? ORDER BY created", (campaign_id,)).fetchall()
        return [self._decode(r) for r in rows]
