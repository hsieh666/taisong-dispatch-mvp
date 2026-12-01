"""台崧內網派車看板 MVP 完整自動化測試套件。"""
from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main as app_main


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_taisong.db"
    monkeypatch.setenv("TAISONG_DB_PATH", str(db_file))
    # 指向不可能啟動的本機連接埠，確保測試中驗證 AI 離線優雅降級
    monkeypatch.setenv("BONSAI_API_URL", "http://127.0.0.1:19999")
    with TestClient(app_main.app) as c:
        yield c


def test_health_and_seeded_five_scenarios(client: TestClient):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["bonsai"]["online"] is False
    assert body["stats"]["total_active"] == 5
    assert body["stats"]["red_alert_orders"] == 2  # #1201-001 與 #1201-005
    assert body["stats"]["pending_handoff_count"] == 1  # #1201-003
    assert body["stats"]["post_1630_count"] == 1  # #1201-004

    orders = client.get("/api/orders").json()["orders"]
    order_nos = {o["order_no"] for o in orders}
    assert order_nos == {"#1201-001", "#1201-002", "#1201-003", "#1201-004", "#1201-005"}


def test_static_index_serves_cleanly(client: TestClient):
    r = client.get("/")
    assert r.status_code == 200
    assert "桃園台崧物流" in r.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_guardrail_weight_mismatch_and_human_verify(client: TestClient):
    orders = client.get("/api/orders?q=1201-001").json()["orders"]
    o1 = orders[0]
    codes = {g["code"] for g in o1["guardrails"]}
    assert "WEIGHT_SUM_MISMATCH" in codes
    assert o1["status"] == "pending_verify"

    # 不填覆核說明直接放行應被 HTTP 409 攔截
    bad = client.post(f"/api/orders/{o1['id']}/verify", json={"version": o1["version"], "resolution_note": ""})
    assert bad.status_code == 409
    assert bad.json()["code"] == "RESOLUTION_NOTE_REQUIRED"

    # 填寫覆核說明後順利進入 ready_dispatch
    ok = client.post(
        f"/api/orders/{o1['id']}/verify",
        json={"version": o1["version"], "resolution_note": "已電聯客戶確認以明細 4,029 kg 為準", "actor": "小美"},
    )
    assert ok.status_code == 200
    verified = ok.json()
    assert verified["status"] == "ready_dispatch"
    assert verified["unresolved_red_count"] == 0


def test_guardrail_qty_contradiction_and_date_weekday(client: TestClient):
    o5 = client.get("/api/orders?q=1201-005").json()["orders"][0]
    codes = {g["code"] for g in o5["guardrails"]}
    assert "QTY_TEXT_CONTRADICTION" in codes
    assert "DATE_WEEKDAY_MISMATCH" in codes
    assert o5["unresolved_red_count"] >= 2


def test_multi_truck_split_cannot_close_early(client: TestClient):
    o2 = client.get("/api/orders?q=1201-002").json()["orders"][0]
    assert len(o2["trips"]) == 2
    t1, t2 = o2["trips"]

    # 完成第一趟車但第二趟仍 pending -> 母單不可結案
    r1 = client.patch(f"/api/trips/{t1['id']}", json={"status": "completed", "actor": "小美"})
    assert r1.status_code == 200
    updated = r1.json()
    assert updated["status"] != "completed"

    early = client.post(f"/api/orders/{o2['id']}/complete", json={"version": updated["version"]})
    assert early.status_code == 409
    assert early.json()["code"] == "INCOMPLETE_TRIPS"

    # 第二趟派車並完成後，母單才能正式結案
    r2 = client.patch(f"/api/trips/{t2['id']}", json={"driver": "劉建宏", "status": "completed"})
    assert r2.status_code == 200
    done = client.post(f"/api/orders/{o2['id']}/complete", json={"version": r2.json()["version"]})
    assert done.status_code == 200
    assert done.json()["status"] == "completed"


def test_two_phase_handoff_blocks_early_release_then_unlocks_on_cancel_ack(client: TestClient):
    o3 = client.get("/api/orders?q=1201-003").json()["orders"][0]
    trip = o3["trips"][0]
    assert trip["handoff_status"] == "handoff_pending_cancel_ack"
    assert trip["driver"] == "王大勇"
    assert trip["standby_driver"] == "林志強"

    # 未收到原司機取消確認就嘗試放行 -> HTTP 409 CANCEL_ACK_REQUIRED
    blocked = client.post(f"/api/trips/{trip['id']}/handoff/release", json={"actor": "阿傑"})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "CANCEL_ACK_REQUIRED"

    # 嘗試直接 PATCH 強行改派司機 -> 一樣 HTTP 409
    blocked_patch = client.patch(f"/api/trips/{trip['id']}", json={"driver": "林志強"})
    assert blocked_patch.status_code == 409

    # 登錄原司機確認取消 -> 原子切換成林志強並進入待新司機確認
    released = client.post(
        f"/api/trips/{trip['id']}/handoff/confirm-cancel-ack",
        json={"note": "王大勇已確認取消", "actor": "阿傑"},
    )
    assert released.status_code == 200
    after = released.json()
    t_after = after["trips"][0]
    assert t_after["previous_driver"] == "王大勇"
    assert t_after["driver"] == "林志強"
    assert t_after["standby_driver"] == ""
    assert t_after["handoff_status"] == "released"
    assert after["status"] == "dispatched_unacked"


def test_optimistic_locking_returns_409_with_latest(client: TestClient):
    o1 = client.get("/api/orders?q=1201-001").json()["orders"][0]
    v1 = o1["version"]

    # 第一位內勤成功修改成 v2
    ok = client.patch(f"/api/orders/{o1['id']}", json={"version": v1, "note": "內勤A先改", "actor": "內勤A"})
    assert ok.status_code == 200
    assert ok.json()["version"] == v1 + 1

    # 第二位內勤仍帶 v1 送出 -> 409 並附帶 latest 完整物件
    conflict = client.patch(f"/api/orders/{o1['id']}", json={"version": v1, "note": "內勤B衝突寫入", "actor": "內勤B"})
    assert conflict.status_code == 409
    body = conflict.json()
    assert body["code"] == "VERSION_CONFLICT"
    assert body["latest"]["version"] == v1 + 1
    assert body["latest"]["note"] == "內勤A先改"


def test_1630_snapshot_and_post_1630_tracking(client: TestClient):
    snaps = client.get("/api/snapshots").json()["snapshots"]
    assert len(snaps) >= 1
    assert snaps[0]["diff"]["total_post_1630_changes"] >= 1

    # 在當日拍下快照後再新建一單 -> 應自動打上 post_1630=True
    snap_now = client.post("/api/snapshots/1630", json={"actor": "蕭老闆"})
    assert snap_now.status_code == 201

    created = client.post(
        "/api/orders",
        json={
            "customer": "觀音新客戶 Z",
            "origin": "觀音倉",
            "destination": "桃園轉運站",
            "ship_date": "2026-12-02",
            "stated_weight": 1200,
            "pallet_text": "3板",
            "actor": "小美",
        },
    )
    assert created.status_code == 201
    o_new = created.json()
    assert o_new["post_1630"] is True
    assert o_new["order_no"].startswith("#")
    assert o_new["order_no"] in o_new["line_text"]


def test_intake_text_excel_image_offline_fallback(client: TestClient):
    # 1. 文字離線解析 + 護欄檢查
    r_txt = client.post(
        "/api/intake/parse-text",
        json={
            "text": "客戶：測試電子廠\n龜山倉 → 台北港 12/04 (週三)\n1. A貨 3板 1,500kg\n2. B貨 2板 1,200kg\n總重：2,000kg",
            "use_ai": True,
        },
    )
    assert r_txt.status_code == 200
    d_txt = r_txt.json()
    assert d_txt["ai_status"] == "offline"
    codes = {g["code"] for g in d_txt["draft"]["guardrails"]}
    assert "WEIGHT_SUM_MISMATCH" in codes
    assert "DATE_WEEKDAY_MISMATCH" in codes

    # 2. 下載內建虛構範例 Excel 並直接回傳給 parse-excel
    sample = client.get("/api/demo/sample-xlsx")
    assert sample.status_code == 200
    r_xls = client.post(
        "/api/intake/parse-excel",
        files={"file": ("sample.xlsx", io.BytesIO(sample.content), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_xls.status_code == 200
    d_xls = r_xls.json()["draft"]
    assert d_xls["computed_weight"] == 4029.0
    assert d_xls["stated_weight"] == 3119.0
    assert any(g["code"] == "WEIGHT_SUM_MISMATCH" for g in d_xls["guardrails"])

    # 3. 上傳圖片在 AI 離線時優雅降級且保留附件
    r_img = client.post(
        "/api/intake/parse-image",
        files={"file": ("cargo.png", io.BytesIO(b"\x89PNG\r\n\x1a\nfake"), "image/png")},
        data={"use_ai": "true"},
    )
    assert r_img.status_code == 200
    assert r_img.json()["ai_status"] == "offline"
    assert r_img.json()["draft"]["attachment_id"] is not None


def test_one_way_push_preview_exports_and_demo_reset(client: TestClient):
    o4 = client.get("/api/orders?q=1201-004").json()["orders"][0]
    p = client.post("/api/push/remind", json={"order_id": o4["id"], "dry_run": True, "actor": "小美"})
    assert p.status_code == 201
    assert p.json()["status"] == "preview"
    assert len(client.get("/api/push/logs").json()["logs"]) >= 1

    csv_r = client.get("/api/export/csv")
    assert csv_r.status_code == 200
    assert csv_r.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    assert "#1201-001" in csv_r.content.decode("utf-8-sig")

    xlsx_r = client.get("/api/export/xlsx")
    assert xlsx_r.status_code == 200
    assert len(xlsx_r.content) > 2000

    rst = client.post("/api/demo/reset")
    assert rst.status_code == 200
    assert rst.json()["order_count"] == 5
