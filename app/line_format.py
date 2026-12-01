"""標準化 LINE 群組訊息格式化與單向 LINE Push 推播模組（免公開網址／免 Webhook）。"""
from __future__ import annotations

import os
from typing import Any

import httpx

from . import textutil as tu

STATUS_LABELS = {
    "pending_verify": "待核對",
    "ready_dispatch": "待派車",
    "dispatched_unacked": "已派未確認",
    "changed_notify": "異動待通知",
    "in_progress": "出車中",
    "completed": "已完成",
    "archived": "已封存",
}

TRIP_STATUS_LABELS = {
    "pending": "待派車",
    "dispatched": "已派未確認",
    "acked": "司機已確認",
    "in_transit": "運送中",
    "completed": "已完成",
}


def _weight_text(order: dict[str, Any]) -> str:
    """只有每筆明細都有重量時，明細加總才能當總重；否則用客戶總重，或標明是部分小計。"""
    items = order.get("items") or []
    complete = bool(items) and all(tu.to_number(i.get("weight_kg")) is not None for i in items)
    computed = order.get("computed_weight")
    stated = order.get("stated_weight")
    if computed and complete:
        return f"{tu.fmt_number(computed)} kg"
    if stated is not None:
        return f"{tu.fmt_number(stated)} kg"
    if computed:
        return f"明細部分小計 {tu.fmt_number(computed)} kg（尚有明細未填重量）"
    return ""


def format_line_message(order: dict[str, Any]) -> str:
    """產生一鍵複製回 LINE 群組的標準化派車訊息（含唯一單號與版本號）。"""
    tags = []
    if order.get("post_1630"):
        tags.append("16:30後異動")
    if order.get("status") == "changed_notify":
        tags.append("請留意最新版")
    tag_str = f" [{'｜'.join(tags)}]" if tags else ""

    header = f"{order['order_no']} v{order['version']}{tag_str}"
    lines = [
        f"【台崧派單】{header}",
        f"客戶：{order.get('customer') or '（未填）'}",
        f"路線：{order.get('origin') or '（未填）'} → {order.get('destination') or '（未填）'}",
        f"出車日：{tu.fmt_date(order.get('ship_date')) or '（未填）'}",
    ]
    if order.get("return_date"):
        lines.append(f"回程日：{tu.fmt_date(order['return_date'])}")

    qty_parts = []
    if order.get("pallet_text"):
        qty_parts.append(order["pallet_text"])
    if order.get("stated_pieces") is not None:
        qty_parts.append(f"{tu.fmt_number(order['stated_pieces'])}件")
    if weight_text := _weight_text(order):
        qty_parts.append(weight_text)
    if qty_parts:
        lines.append(f"貨量：{' ／ '.join(qty_parts)}")

    trips = order.get("trips") or []
    if trips:
        lines.append("車次安排：")
        for idx, t in enumerate(trips, 1):
            leg = "回程" if t.get("leg_type") == "return" else "去程"
            truck = t.get("truck_type") or t.get("fleet_type") or "未定車型"
            drv = t.get("driver") or "尚未指派司機"
            st = TRIP_STATUS_LABELS.get(t.get("status", ""), t.get("status", ""))
            extra = ""
            if t.get("handoff_status") == "handoff_pending_cancel_ack":
                extra = f"（換車待原司機確認取消，待命：{t.get('standby_driver')}）"
            lines.append(
                f"  {idx}. [{leg}] {truck}｜{tu.fmt_date(t.get('trip_date'))}｜司機：{drv}（{st}）{extra}"
            )

    if order.get("note"):
        lines.append(f"備註：{order['note']}")

    lines.append("※ 請司機收到後回覆「+1 / 收到」以利內勤登錄確認。")
    return "\n".join(lines)


def build_reminder_message(order: dict[str, Any], custom_note: str = "") -> str:
    """產生單向 LINE 提醒推播文字。"""
    prefix = "【台崧異動通知】" if order.get("status") == "changed_notify" else "【台崧派車提醒】"
    base = format_line_message(order).replace("【台崧派單】", prefix, 1)
    if custom_note.strip():
        return f"{base}\n補充提醒：{custom_note.strip()}"
    return base


def dispatch_one_way_push(message: str, dry_run: bool = True) -> tuple[str, str]:
    """單向 LINE Push（只送出、不接收 Webhook）；預設 dry_run=True 安全預覽。"""
    if dry_run:
        return "preview", "預覽模式（Dry-Run）：已產生標準提醒並留存紀錄，未對外發送 LINE API"

    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    target = os.environ.get("LINE_DEFAULT_TO", "").strip()
    if not token or not target:
        return (
            "not_configured",
            "尚未設定 LINE_CHANNEL_ACCESS_TOKEN / LINE_DEFAULT_TO，已留存推播紀錄（可複製文字手動貼回群組）",
        )

    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"to": target, "messages": [{"type": "text", "text": message[:4900]}]},
            )
            if resp.status_code == 200:
                return "sent", "已透過單向 LINE Push API 送出（無需公開 Webhook）"
            return "failed", f"LINE API 回應 HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as exc:
        return "failed", f"連線 LINE API 失敗：{exc}"
