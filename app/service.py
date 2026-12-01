"""台崧內網派車看板核心業務邏輯（樂觀鎖、多車拆分、兩階段換車、16:30 快照、匯出）。"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from . import clock, db, guardrails, line_format
from . import textutil as tu


class VersionConflictError(db.ConflictError):
    """HTTP 409 樂觀鎖版本衝突：附帶資料庫最新完整資料供前端比對保留輸入。"""

    def __init__(self, message: str, latest: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(message, code="VERSION_CONFLICT", **kwargs)
        self.latest = latest


# ---------------------------------------------------------------- 讀取與組裝
def _hydrate_order(conn: sqlite3.Connection, row: dict[str, Any], include_audit: bool = False) -> dict[str, Any]:
    order = dict(row)
    items = db.rows(
        conn, "SELECT * FROM order_items WHERE order_id = ? ORDER BY line_no, id", (order["id"],)
    )
    trips = db.rows(
        conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order["id"],)
    )
    try:
        findings = json.loads(order.get("guardrails_json") or "[]")
    except json.JSONDecodeError:
        findings = []

    order["items"] = items
    order["trips"] = trips
    order["guardrails"] = findings
    order["post_1630"] = bool(order.get("post_1630"))
    order["verified"] = bool(order.get("verified"))
    order["computed_weight"] = guardrails.computed_weight(items)
    order["unresolved_red_count"] = len(guardrails.unresolved_reds(findings))
    order["yellow_count"] = sum(1 for f in findings if f.get("level") == "yellow")
    order["has_return"] = bool(order.get("return_date")) or any(
        t.get("leg_type") == "return" for t in trips
    )
    order["has_pending_handoff"] = any(
        t.get("handoff_status") == "handoff_pending_cancel_ack" for t in trips
    )
    order["all_trips_completed"] = bool(trips) and all(t.get("status") == "completed" for t in trips)
    order["status_label"] = line_format.STATUS_LABELS.get(order["status"], order["status"])
    order["line_text"] = line_format.format_line_message(order)
    if include_audit:
        order["audit_logs"] = db.rows(
            conn,
            "SELECT * FROM audit_logs WHERE order_id = ? ORDER BY id DESC LIMIT 60",
            (order["id"],),
        )
    return order


def get_order_by_id(order_id: int, include_audit: bool = True) -> dict[str, Any]:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        return _hydrate_order(conn, row, include_audit=include_audit)


def list_orders(
    *,
    q: str = "",
    status: str = "",
    fleet_type: str = "",
    post_1630: bool | None = None,
    has_return: bool | None = None,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    with db.reading() as conn:
        rows = db.rows(conn, "SELECT * FROM orders ORDER BY id DESC")
        orders = [_hydrate_order(conn, r, include_audit=False) for r in rows]

    result = []
    q_low = q.strip().lower()
    for o in orders:
        if not include_archived and o["status"] == "archived":
            continue
        if status and o["status"] != status:
            continue
        if fleet_type and fleet_type != "全部":
            trip_fleets = {t.get("fleet_type") for t in o["trips"]}
            if o.get("fleet_type") != fleet_type and fleet_type not in trip_fleets:
                continue
        if post_1630 is True and not o["post_1630"]:
            continue
        if has_return is True and not o["has_return"]:
            continue
        if q_low:
            haystack = " ".join([
                o.get("order_no", ""),
                o.get("customer", ""),
                o.get("origin", ""),
                o.get("destination", ""),
                o.get("note", ""),
                " ".join(t.get("driver", "") for t in o["trips"]),
                " ".join(t.get("standby_driver", "") for t in o["trips"]),
            ]).lower()
            if q_low not in haystack:
                continue
        result.append(o)
    return result


# ---------------------------------------------------------------- 輔助函式
def _has_snapshot_today(conn: sqlite3.Connection, business_date: str) -> bool:
    row = db.one(conn, "SELECT id FROM snapshots WHERE business_date = ? LIMIT 1", (business_date,))
    return row is not None


def _next_order_seq(conn: sqlite3.Connection, business_date: str) -> tuple[int, str]:
    row = db.one(
        conn, "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM orders WHERE business_date = ?", (business_date,)
    )
    seq = int(row["max_seq"]) + 1 if row else 1
    mmdd = business_date[5:7] + business_date[8:10]
    return seq, f"#{mmdd}-{seq:03d}"


def _replace_items(conn: sqlite3.Connection, order_id: int, items: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
    for idx, item in enumerate(items, 1):
        db.insert(conn, "order_items", {
            "order_id": order_id,
            "line_no": idx,
            "name": str(item.get("name") or f"明細 {idx}").strip(),
            "quantity": tu.to_number(item.get("quantity")),
            "unit": str(item.get("unit") or "").strip(),
            "weight_kg": tu.to_number(item.get("weight_kg")),
            "pallet_text": str(item.get("pallet_text") or "").strip(),
            "note": str(item.get("note") or "").strip(),
        })


def _recompute_guardrails(
    conn: sqlite3.Connection,
    order_id: int,
    preserve_resolved: bool = False,
) -> list[dict[str, Any]]:
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    items = db.rows(conn, "SELECT * FROM order_items WHERE order_id = ? ORDER BY line_no, id", (order_id,))
    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    prior_resolved: dict[str, str] = {}
    if preserve_resolved:
        for f in json.loads(row.get("guardrails_json") or "[]"):
            if f.get("resolved"):
                prior_resolved[f["code"]] = f.get("resolution_note", "")

    payload = {**row, "items": items, "trips": trips}
    findings = guardrails.run(payload)
    for f in findings:
        if f["code"] in prior_resolved and f.get("overridable", True):
            f["resolved"] = True
            f["resolution_note"] = prior_resolved[f["code"]]

    db.update(conn, "orders", order_id, {"guardrails_json": json.dumps(findings, ensure_ascii=False)})
    return findings


def _sync_order_status_from_trips(conn: sqlite3.Connection, order_id: int) -> None:
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if not row or row["status"] in ("completed", "archived"):
        return
    findings = json.loads(row.get("guardrails_json") or "[]")
    if guardrails.unresolved_reds(findings):
        db.update(conn, "orders", order_id, {"status": "pending_verify", "verified": 0})
        return

    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    if any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips):
        db.update(conn, "orders", order_id, {"status": "changed_notify"})
        return

    # 若原為異動待通知且仍在等通知，不主動覆蓋掉，除非全部車次重新確認
    if not trips:
        if row["verified"] and row["status"] == "pending_verify":
            db.update(conn, "orders", order_id, {"status": "ready_dispatch"})
        return

    statuses = [t["status"] for t in trips]
    if any(s == "dispatched" for s in statuses):
        new_status = "dispatched_unacked"
    elif any(s == "pending" for s in statuses):
        # 尚有車次未派車（例如 26T 已出車但 17T 待派車）→ 母單維持待派車，絕不提前結案！
        new_status = "ready_dispatch"
    elif any(s in ("acked", "in_transit") for s in statuses):
        new_status = "in_progress"
    else:
        # 全部車次已完成仍保持 in_progress，待內勤點擊結案（或依需求顯式完成）
        new_status = "in_progress"

    if row["status"] != "changed_notify" or new_status == "dispatched_unacked":
        db.update(conn, "orders", order_id, {"status": new_status})


# ---------------------------------------------------------------- 訂單 CRUD
def create_order(data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    bdate = str(data.get("business_date") or clock.today().isoformat())
    with db.transaction() as conn:
        seq, order_no = _next_order_seq(conn, bdate)
        after_snap = _has_snapshot_today(conn, bdate)
        order_id = db.insert(conn, "orders", {
            "order_no": order_no,
            "business_date": bdate,
            "seq": seq,
            "version": 1,
            "status": "pending_verify",
            "customer": str(data.get("customer") or "").strip(),
            "origin": str(data.get("origin") or "").strip(),
            "destination": str(data.get("destination") or "").strip(),
            "ship_date": data.get("ship_date") or bdate,
            "return_date": data.get("return_date") or None,
            "date_text": str(data.get("date_text") or "").strip(),
            "fleet_type": str(data.get("fleet_type") or "未指定").strip() or "未指定",
            "stated_weight": tu.to_number(data.get("stated_weight")),
            "stated_pieces": tu.to_number(data.get("stated_pieces")),
            "pallet_text": str(data.get("pallet_text") or "").strip(),
            "note": str(data.get("note") or "").strip(),
            "internal_note": str(data.get("internal_note") or "").strip(),
            "source": str(data.get("source") or "manual").strip(),
            "source_text": str(data.get("source_text") or ""),
            "attachment_id": data.get("attachment_id"),
            "guardrails_json": "[]",
            "verified": 0,
            "verified_by": "",
            "verified_at": None,
            "post_1630": 1 if after_snap else 0,
            "post_1630_at": now_str if after_snap else None,
            "created_at": now_str,
            "updated_at": now_str,
        })
        if items := data.get("items"):
            _replace_items(conn, order_id, items)

        findings = _recompute_guardrails(conn, order_id)
        if data.get("auto_verify_if_clean") and not guardrails.unresolved_reds(findings):
            db.update(conn, "orders", order_id, {
                "status": "ready_dispatch",
                "verified": 1,
                "verified_by": actor,
                "verified_at": now_str,
            })

        detail = f"建立訂單 {order_no} v1（來源：{data.get('source') or 'manual'}）"
        if after_snap:
            detail += "［16:30 快照後新增］"
        db.audit(conn, "order_created", actor, detail, order_id=order_id)
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert row is not None
        return _hydrate_order(conn, row, include_audit=True)


def update_order(order_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    expected_version = data.get("version")
    if expected_version is None:
        raise db.AppError("更新訂單必須帶入目前版本號 (version)")

    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")

        if int(expected_version) != int(row["version"]):
            latest = _hydrate_order(conn, row, include_audit=True)
            db.audit(
                conn,
                "optimistic_lock_conflict",
                actor,
                f"嘗試以舊版 v{expected_version} 覆寫新版 v{row['version']}，已遭系統攔截",
                order_id=order_id,
            )
            raise VersionConflictError(
                f"版本衝突：其他人已先更新為 v{row['version']}（您編輯的是 v{expected_version}）。系統已保留您的輸入，請先檢視最新版再決定合併。",
                latest=latest,
                order_id=order_id,
                actor=actor,
            )

        editable = (
            "customer", "origin", "destination", "ship_date", "return_date",
            "date_text", "fleet_type", "stated_weight", "stated_pieces",
            "pallet_text", "note", "internal_note",
        )
        updates: dict[str, Any] = {}
        material_changed = False
        for field in editable:
            if field in data:
                val = data[field]
                if field in ("stated_weight", "stated_pieces"):
                    val = tu.to_number(val)
                elif field in ("ship_date", "return_date"):
                    val = str(val).strip() or None if val is not None else None
                else:
                    val = str(val or "").strip()
                if val != row.get(field):
                    updates[field] = val
                    if field != "internal_note":
                        material_changed = True

        if "items" in data and data["items"] is not None:
            _replace_items(conn, order_id, data["items"])
            material_changed = True

        after_snap = _has_snapshot_today(conn, row["business_date"])
        new_version = int(row["version"]) + 1
        updates["version"] = new_version
        updates["updated_at"] = now_str
        if after_snap and material_changed:
            updates["post_1630"] = 1
            updates["post_1630_at"] = now_str

        db.update(conn, "orders", order_id, updates)
        findings = _recompute_guardrails(conn, order_id, preserve_resolved=False)

        if guardrails.unresolved_reds(findings):
            db.update(conn, "orders", order_id, {"status": "pending_verify", "verified": 0})
        elif material_changed and row["status"] in ("dispatched_unacked", "in_progress"):
            db.update(conn, "orders", order_id, {"status": "changed_notify"})

        note_parts = [f"更新為 v{new_version}"]
        if after_snap and material_changed:
            note_parts.append("［16:30 後異動］")
        db.audit(conn, "order_updated", actor, " ".join(note_parts), order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def verify_order(
    order_id: int,
    expected_version: int,
    resolution_note: str = "",
    actor: str = "內勤調度員",
) -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        if int(expected_version) != int(row["version"]):
            raise VersionConflictError(
                f"核對衝突：訂單已被更新為 v{row['version']}，請先重新載入後再核對。",
                latest=_hydrate_order(conn, row, include_audit=True),
                order_id=order_id,
                actor=actor,
            )

        findings = _recompute_guardrails(conn, order_id, preserve_resolved=False)
        reds = guardrails.unresolved_reds(findings)
        non_overridable = [f for f in reds if not f.get("overridable", True)]
        if non_overridable:
            titles = "、".join(f["title"] for f in non_overridable)
            raise db.ConflictError(
                f"尚有不可跳過的必要項目未修正（{titles}），請先編輯訂單補齊再核對。",
                code="NON_OVERRIDABLE_RED",
                order_id=order_id,
                actor=actor,
            )
        if reds and not resolution_note.strip():
            raise db.ConflictError(
                "此單仍有紅燈警示，若確認照現況放行請填寫「人工覆核說明」（例如：已電聯客戶確認以明細 4,029 kg 為準）。",
                code="RESOLUTION_NOTE_REQUIRED",
                order_id=order_id,
                actor=actor,
            )

        for f in findings:
            if f["level"] == "red":
                f["resolved"] = True
                f["resolution_note"] = resolution_note.strip()

        new_version = int(row["version"]) + 1
        db.update(conn, "orders", order_id, {
            "version": new_version,
            "guardrails_json": json.dumps(findings, ensure_ascii=False),
            "verified": 1,
            "verified_by": actor,
            "verified_at": now_str,
            "status": "ready_dispatch",
            "updated_at": now_str,
        })
        _sync_order_status_from_trips(conn, order_id)
        detail = f"完成人工核對（v{new_version}）" + (f"｜覆核說明：{resolution_note.strip()}" if resolution_note.strip() else "")
        db.audit(conn, "order_verified", actor, detail, order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def mark_change_notified(order_id: int, actor: str = "內勤調度員") -> dict[str, Any]:
    """內勤確認已將最新版 LINE 通知客戶／司機，將異動待通知回到對應派車狀態。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ?", (order_id,))
        if any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips):
            raise db.ConflictError(
                "尚有車次在等待原司機確認取消，完成兩階段換車交接後才能解除異動待通知。",
                code="PENDING_HANDOFF",
                order_id=order_id,
                actor=actor,
            )
        db.update(conn, "orders", order_id, {"status": "ready_dispatch", "updated_at": now_str})
        _sync_order_status_from_trips(conn, order_id)
        db.audit(conn, "change_notified", actor, "已確認通知最新版異動資訊", order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def complete_order(order_id: int, expected_version: int, actor: str = "內勤調度員") -> dict[str, Any]:
    """結案母單：嚴格檢查「無未解紅燈」「至少一趟車且全部完成」「無待取消換車」。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        if int(expected_version) != int(row["version"]):
            raise VersionConflictError(
                f"版本衝突：訂單已更新為 v{row['version']}。",
                latest=_hydrate_order(conn, row, include_audit=True),
                order_id=order_id,
                actor=actor,
            )
        findings = json.loads(row.get("guardrails_json") or "[]")
        if guardrails.unresolved_reds(findings):
            raise db.ConflictError("仍有未解除的紅燈警示，不可結案。", code="UNRESOLVED_RED", order_id=order_id)
        trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ?", (order_id,))
        if not trips:
            raise db.ConflictError("尚未安排任何車次，不可結案。", code="NO_TRIPS", order_id=order_id)
        if any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips):
            raise db.ConflictError("尚有換車交接未完成，不可結案。", code="PENDING_HANDOFF", order_id=order_id)
        incomplete = [t for t in trips if t["status"] != "completed"]
        if incomplete:
            raise db.ConflictError(
                f"母單不早關：仍有 {len(incomplete)} 趟車次尚未完成（全數車次皆完成後才可結案）。",
                code="INCOMPLETE_TRIPS",
                order_id=order_id,
                actor=actor,
            )
        new_version = int(row["version"]) + 1
        db.update(conn, "orders", order_id, {
            "version": new_version,
            "status": "completed",
            "updated_at": now_str,
        })
        db.audit(conn, "order_completed", actor, f"全部 {len(trips)} 趟車次完成，母單結案", order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


# ---------------------------------------------------------------- 多車拆分與兩階段換車
def add_trip(order_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        seq_row = db.one(conn, "SELECT COALESCE(MAX(seq), 0) AS m FROM trips WHERE order_id = ?", (order_id,))
        seq = int(seq_row["m"]) + 1 if seq_row else 1

        leg_type = "return" if data.get("leg_type") == "return" else "outbound"
        driver = str(data.get("driver") or "").strip()
        status = str(data.get("status") or ("dispatched" if driver else "pending")).strip()
        trip_date = str(data.get("trip_date") or (row["return_date"] if leg_type == "return" else row["ship_date"]) or "").strip() or None

        trip_id = db.insert(conn, "trips", {
            "order_id": order_id,
            "seq": seq,
            "version": 1,
            "leg_type": leg_type,
            "truck_type": str(data.get("truck_type") or "26T 大車").strip(),
            "fleet_type": str(data.get("fleet_type") or row.get("fleet_type") or "大車").strip(),
            "trip_date": trip_date,
            "origin": str(data.get("origin") or (row["destination"] if leg_type == "return" else row["origin"])).strip(),
            "destination": str(data.get("destination") or (row["origin"] if leg_type == "return" else row["destination"])).strip(),
            "load_note": str(data.get("load_note") or "").strip(),
            "driver": driver,
            "standby_driver": "",
            "previous_driver": "",
            "status": status,
            "dispatched_at": now_str if driver else None,
            "acked_at": now_str if status in ("acked", "in_transit", "completed") else None,
            "handoff_status": "none",
            "handoff_reason": "",
            "handoff_started_at": None,
            "cancel_ack_at": None,
            "cancel_ack_by": "",
            "created_at": now_str,
            "updated_at": now_str,
        })

        after_snap = _has_snapshot_today(conn, row["business_date"])
        order_updates: dict[str, Any] = {
            "version": int(row["version"]) + 1,
            "updated_at": now_str,
        }
        if leg_type == "return" and trip_date and not row.get("return_date"):
            order_updates["return_date"] = trip_date
        if after_snap:
            order_updates["post_1630"] = 1
            order_updates["post_1630_at"] = now_str
        db.update(conn, "orders", order_id, order_updates)

        _recompute_guardrails(conn, order_id, preserve_resolved=True)
        _sync_order_status_from_trips(conn, order_id)
        leg_label = "跨日回程" if leg_type == "return" else "去程拆分"
        db.audit(
            conn,
            "trip_added",
            actor,
            f"新增車次 #{seq}（{leg_label}｜{data.get('truck_type') or '26T 大車'}｜司機：{driver or '待指派'}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def update_trip(trip_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
        if not trip:
            raise db.NotFoundError(f"找不到車次 #{trip_id}")
        order_id = trip["order_id"]
        order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert order is not None

        if trip["handoff_status"] == "handoff_pending_cancel_ack":
            if data.get("driver") or data.get("status") in ("dispatched", "acked", "in_transit", "completed"):
                raise db.ConflictError(
                    "此車次正處於「兩階段換車待確認」：原司機尚未確認取消前，禁止直接改派或放行出車！",
                    code="CANCEL_ACK_REQUIRED",
                    order_id=order_id,
                    trip_id=trip_id,
                    actor=actor,
                )

        if data.get("driver") and order["status"] == "pending_verify":
            findings = json.loads(order.get("guardrails_json") or "[]")
            if guardrails.unresolved_reds(findings):
                raise db.ConflictError(
                    "母單仍有未解除紅燈警示，請先完成人工核對後再指派司機出車。",
                    code="ORDER_NOT_VERIFIED",
                    order_id=order_id,
                    trip_id=trip_id,
                )

        updates: dict[str, Any] = {"version": int(trip["version"]) + 1, "updated_at": now_str}
        for field in ("truck_type", "fleet_type", "trip_date", "origin", "destination", "load_note"):
            if field in data and data[field] is not None:
                updates[field] = str(data[field]).strip()

        if "driver" in data and data["driver"] is not None:
            new_driver = str(data["driver"]).strip()
            updates["driver"] = new_driver
            if new_driver and trip["status"] == "pending":
                updates["status"] = "dispatched"
                updates["dispatched_at"] = now_str
                updates["acked_at"] = None

        if "status" in data and data["status"]:
            new_status = str(data["status"]).strip()
            if new_status not in ("pending", "dispatched", "acked", "in_transit", "completed"):
                raise db.AppError(f"不合法的車次狀態：{new_status}")
            if new_status != "pending" and not (updates.get("driver") or trip["driver"]):
                raise db.ConflictError("請先指派司機才能變更出車狀態。", code="DRIVER_REQUIRED", order_id=order_id)
            updates["status"] = new_status
            if new_status == "dispatched" and not trip["dispatched_at"]:
                updates["dispatched_at"] = now_str
            if new_status in ("acked", "in_transit", "completed") and not trip["acked_at"]:
                updates["acked_at"] = now_str

        db.update(conn, "trips", trip_id, updates)
        db.update(conn, "orders", order_id, {"version": int(order["version"]) + 1, "updated_at": now_str})
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn,
            "trip_updated",
            actor,
            f"更新車次 #{trip['seq']}（司機：{updates.get('driver', trip['driver']) or '未派'}｜狀態：{line_format.TRIP_STATUS_LABELS.get(updates.get('status', trip['status']), '')}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def initiate_handoff(
    trip_id: int,
    standby_driver: str,
    reason: str = "",
    actor: str = "內勤調度員",
) -> dict[str, Any]:
    """兩階段換車階段一：標記原司機 A 待確認取消，鎖住待命新司機 B 禁止出車。"""
    standby = standby_driver.strip()
    if not standby:
        raise db.AppError("請填寫接手待命的新司機姓名")

    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
        if not trip:
            raise db.NotFoundError(f"找不到車次 #{trip_id}")
        order_id = trip["order_id"]
        if not trip["driver"]:
            raise db.ConflictError("此車次尚未指派原司機，直接派車即可，無需走兩階段換車。", code="NO_ORIGINAL_DRIVER", order_id=order_id)
        if trip["driver"] == standby:
            raise db.ConflictError("待命新司機與原司機相同，請輸入不同司機。", code="SAME_DRIVER", order_id=order_id)
        if trip["handoff_status"] == "handoff_pending_cancel_ack":
            raise db.ConflictError("此車次已在等待原司機確認取消中。", code="HANDOFF_ALREADY_PENDING", order_id=order_id)
        if trip["status"] == "completed":
            raise db.ConflictError("已完成車次不可發起換車。", code="TRIP_COMPLETED", order_id=order_id)

        db.update(conn, "trips", trip_id, {
            "standby_driver": standby,
            "handoff_status": "handoff_pending_cancel_ack",
            "handoff_reason": reason.strip() or "調度臨時換車",
            "handoff_started_at": now_str,
            "version": int(trip["version"]) + 1,
            "updated_at": now_str,
        })
        order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert order is not None
        db.update(conn, "orders", order_id, {
            "version": int(order["version"]) + 1,
            "status": "changed_notify",
            "updated_at": now_str,
        })
        db.audit(
            conn,
            "handoff_initiated",
            actor,
            f"車次 #{trip['seq']} 發起兩階段換車：等待原司機「{trip['driver']}」確認取消，新司機「{standby}」先待命鎖定（理由：{reason.strip() or '調度臨時換車'}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def release_standby_driver(trip_id: int, actor: str = "內勤調度員") -> dict[str, Any]:
    """嘗試放行待命新司機：若原司機尚未確認取消，後端強制回傳 HTTP 409 攔截！"""
    with db.transaction() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
        if not trip:
            raise db.NotFoundError(f"找不到車次 #{trip_id}")
        order_id = trip["order_id"]
        if trip["handoff_status"] == "handoff_pending_cancel_ack":
            db.audit(
                conn,
                "handoff_release_blocked",
                actor,
                f"攔截非法放行：原司機「{trip['driver']}」尚未回報確認取消，禁止放行待命司機「{trip['standby_driver']}」出車（防雙車撞單）",
                order_id=order_id,
                trip_id=trip_id,
            )
            raise db.ConflictError(
                f"禁止放行！原司機「{trip['driver']}」尚未確認取消，系統鎖定新司機「{trip['standby_driver']}」待命以避免兩台車同時空跑撞單。請先登錄「原司機已確認取消」。",
                code="CANCEL_ACK_REQUIRED",
                order_id=order_id,
                trip_id=trip_id,
                actor=actor,
            )
        order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert order is not None
        return _hydrate_order(conn, order, include_audit=True)


def confirm_cancel_ack(trip_id: int, actor: str = "內勤調度員", note: str = "") -> dict[str, Any]:
    """兩階段換車階段二：登錄原司機 A 已確認取消，原子解鎖並正式派給新司機 B。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
        if not trip:
            raise db.NotFoundError(f"找不到車次 #{trip_id}")
        order_id = trip["order_id"]
        if trip["handoff_status"] != "handoff_pending_cancel_ack":
            raise db.ConflictError("此車次目前沒有待確認取消的換車交接。", code="NO_PENDING_HANDOFF", order_id=order_id)

        old_driver = trip["driver"]
        new_driver = trip["standby_driver"]
        db.update(conn, "trips", trip_id, {
            "previous_driver": old_driver,
            "driver": new_driver,
            "standby_driver": "",
            "handoff_status": "released",
            "status": "dispatched",
            "dispatched_at": now_str,
            "acked_at": None,
            "cancel_ack_at": now_str,
            "cancel_ack_by": actor,
            "version": int(trip["version"]) + 1,
            "updated_at": now_str,
        })
        order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert order is not None
        db.update(conn, "orders", order_id, {
            "version": int(order["version"]) + 1,
            "updated_at": now_str,
        })
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn,
            "handoff_released",
            actor,
            f"原司機「{old_driver}」已確認取消 ➔ 正式解鎖放行新司機「{new_driver}」（待新司機確認收單）"
            + (f"｜備註：{note.strip()}" if note.strip() else ""),
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


# ---------------------------------------------------------------- 16:30 快照與異動比對
def capture_1630_snapshot(actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    bdate = clock.today().isoformat()
    with db.transaction() as conn:
        rows = db.rows(conn, "SELECT * FROM orders WHERE status != 'archived' ORDER BY id")
        orders = [_hydrate_order(conn, r, include_audit=False) for r in rows]
        trip_count = sum(len(o["trips"]) for o in orders)
        seq_row = db.one(conn, "SELECT COALESCE(MAX(seq), 0) AS m FROM snapshots WHERE business_date = ?", (bdate,))
        seq = int(seq_row["m"]) + 1 if seq_row else 1

        snapshot_items = [
            {
                "id": o["id"],
                "order_no": o["order_no"],
                "version": o["version"],
                "status": o["status"],
                "customer": o["customer"],
                "ship_date": o["ship_date"],
                "trip_count": len(o["trips"]),
            }
            for o in orders
        ]
        snap_id = db.insert(conn, "snapshots", {
            "business_date": bdate,
            "seq": seq,
            "captured_at": now_str,
            "captured_by": actor,
            "order_count": len(orders),
            "trip_count": trip_count,
            "payload_json": json.dumps(snapshot_items, ensure_ascii=False),
        })
        db.audit(
            conn,
            "snapshot_1630_captured",
            actor,
            f"拍攝 {bdate} 第 {seq} 次 16:30 收單快照（封存 {len(orders)} 單 / {trip_count} 車次）",
        )
        return _format_snapshot(conn, db.one(conn, "SELECT * FROM snapshots WHERE id = ?", (snap_id,)))


def _format_snapshot(conn: sqlite3.Connection, snap: dict[str, Any] | None) -> dict[str, Any]:
    assert snap is not None
    base_orders = json.loads(snap["payload_json"])
    base_map = {o["id"]: o for o in base_orders}
    current_rows = db.rows(conn, "SELECT * FROM orders WHERE status != 'archived' ORDER BY id")

    added_after = []
    modified_after = []
    for r in current_rows:
        if r["id"] not in base_map:
            added_after.append({
                "id": r["id"],
                "order_no": r["order_no"],
                "customer": r["customer"],
                "version": r["version"],
                "post_1630_at": r["post_1630_at"],
            })
        elif int(r["version"]) > int(base_map[r["id"]]["version"]):
            modified_after.append({
                "id": r["id"],
                "order_no": r["order_no"],
                "customer": r["customer"],
                "snapshot_version": base_map[r["id"]]["version"],
                "current_version": r["version"],
                "status": r["status"],
                "post_1630_at": r["post_1630_at"],
            })

    return {
        "id": snap["id"],
        "business_date": snap["business_date"],
        "seq": snap["seq"],
        "captured_at": snap["captured_at"],
        "captured_by": snap["captured_by"],
        "order_count": snap["order_count"],
        "trip_count": snap["trip_count"],
        "orders": base_orders,
        "diff": {
            "added_after_1630": added_after,
            "modified_after_1630": modified_after,
            "total_post_1630_changes": len(added_after) + len(modified_after),
        },
    }


def list_snapshots() -> list[dict[str, Any]]:
    with db.reading() as conn:
        snaps = db.rows(conn, "SELECT * FROM snapshots ORDER BY id DESC LIMIT 15")
        return [_format_snapshot(conn, s) for s in snaps]


# ---------------------------------------------------------------- 單向 LINE Push 紀錄
def create_push_reminder(
    order_id: int,
    *,
    custom_note: str = "",
    dry_run: bool = True,
    actor: str = "內勤調度員",
) -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        order = _hydrate_order(conn, row, include_audit=False)
        message = line_format.build_reminder_message(order, custom_note)
        status, detail = line_format.dispatch_one_way_push(message, dry_run=dry_run)
        log_id = db.insert(conn, "push_logs", {
            "order_id": order_id,
            "order_no": order["order_no"],
            "version": order["version"],
            "message": message,
            "dry_run": 1 if dry_run else 0,
            "status": status,
            "detail": detail,
            "actor": actor,
            "created_at": now_str,
        })
        db.audit(
            conn,
            "line_push_logged",
            actor,
            f"單向 LINE 推播（{status}｜{'預覽' if dry_run else '實發'}）：{detail}",
            order_id=order_id,
        )
        return db.one(conn, "SELECT * FROM push_logs WHERE id = ?", (log_id,)) or {}


def list_push_logs(limit: int = 30) -> list[dict[str, Any]]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM push_logs ORDER BY id DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------- 緊急備援匯出 (CSV / XLSX)
def export_csv_bytes() -> bytes:
    orders = list_orders(include_archived=False)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "單號", "版本", "狀態", "16:30後異動", "客戶", "起點", "迄點",
        "出車日", "回程日", "車隊別", "表頭總重(kg)", "明細加總(kg)",
        "板/箱", "紅燈數", "車次與司機摘要", "備註",
    ])
    for o in orders:
        trip_summary = " / ".join(
            f"{'回程' if t['leg_type']=='return' else '去程'}:{t['truck_type']}:{t['driver'] or '待派'}({line_format.TRIP_STATUS_LABELS.get(t['status'], t['status'])})"
            for t in o["trips"]
        )
        writer.writerow([
            o["order_no"],
            f"v{o['version']}",
            o["status_label"],
            "是" if o["post_1630"] else "否",
            o["customer"],
            o["origin"],
            o["destination"],
            o["ship_date"] or "",
            o["return_date"] or "",
            o["fleet_type"],
            o["stated_weight"] if o["stated_weight"] is not None else "",
            o["computed_weight"] if o["computed_weight"] is not None else "",
            o["pallet_text"],
            o["unresolved_red_count"],
            trip_summary,
            o["note"],
        ])
    return buf.getvalue().encode("utf-8-sig")


def export_xlsx_bytes() -> bytes:
    orders = list_orders(include_archived=False)
    wb = Workbook()
    ws = wb.active
    ws.title = "當日派車總表"

    headers = [
        "單號", "版本", "看板狀態", "16:30後異動", "客戶", "起點", "迄點",
        "出車日", "回程日", "車隊別", "表頭總重(kg)", "明細加總(kg)",
        "板/箱", "未解紅燈", "車次摘要", "備註",
    ]
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for idx, h in enumerate(headers, 1):
        c = ws.cell(1, idx, h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

    for r_idx, o in enumerate(orders, 2):
        trip_summary = " / ".join(
            f"{'回程' if t['leg_type']=='return' else '去程'}:{t['truck_type']}:{t['driver'] or '待派'}"
            for t in o["trips"]
        )
        vals = [
            o["order_no"], f"v{o['version']}", o["status_label"],
            "是" if o["post_1630"] else "否",
            o["customer"], o["origin"], o["destination"],
            o["ship_date"] or "", o["return_date"] or "", o["fleet_type"],
            o["stated_weight"], o["computed_weight"],
            o["pallet_text"], o["unresolved_red_count"], trip_summary, o["note"],
        ]
        for c_idx, v in enumerate(vals, 1):
            ws.cell(r_idx, c_idx, v)

    ws2 = wb.create_sheet("車次明細表")
    t_headers = ["單號", "車次序", "去/回程", "車型", "車隊別", "日期", "司機", "待命司機", "車次狀態", "換車交接狀態", "備註"]
    for idx, h in enumerate(t_headers, 1):
        c = ws2.cell(1, idx, h)
        c.fill = header_fill
        c.font = header_font
    r_pos = 2
    for o in orders:
        for t in o["trips"]:
            vals = [
                o["order_no"], t["seq"], "回程" if t["leg_type"] == "return" else "去程",
                t["truck_type"], t["fleet_type"], t["trip_date"] or "",
                t["driver"] or "待指派", t["standby_driver"],
                line_format.TRIP_STATUS_LABELS.get(t["status"], t["status"]),
                t["handoff_status"], t["load_note"],
            ]
            for c_idx, v in enumerate(vals, 1):
                ws2.cell(r_pos, c_idx, v)
            r_pos += 1

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
