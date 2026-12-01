"""本機 1-bit Bonsai 27B 草稿解析連接器（永遠只填草稿，離線時自動優雅降級）。"""
from __future__ import annotations

import base64
import json
import os
import re
from typing import Any

import httpx

from . import clock, guardrails, parsers

DEFAULT_BONSAI_URL = "http://127.0.0.1:8088"
BONSAI_MODEL_LABEL = "1-bit Bonsai 27B (本機)"

_SYSTEM_PROMPT = (
    "你是台灣物流內勤草稿擷取助手。請將提供的文字或貨單圖片整理成單一 JSON 物件，不要輸出其他說明。"
    "JSON 欄位：customer(字串), origin(字串), destination(字串), ship_date(YYYY-MM-DD或null), "
    "return_date(YYYY-MM-DD或null), date_text(原文日期字串), fleet_type(大車/小車/跨隊支援/未指定), "
    "stated_weight(數字公斤或null), stated_pieces(數字或null), pallet_text(板箱描述字串), note(字串), "
    "items(陣列，每筆含 name, quantity, unit, weight_kg, pallet_text, note)。"
    "若原文重量加總有矛盾，請照實保留原文 stated_weight 與各筆 items.weight_kg，絕不可自行猜測或偷改數字。"
)


def bonsai_base_url() -> str:
    return (os.environ.get("BONSAI_API_URL") or DEFAULT_BONSAI_URL).rstrip("/")


def bonsai_health(timeout: float = 1.2) -> dict[str, Any]:
    """快速探測本機 PrismML llama-server 是否在線；永不丟出未處理例外。"""
    url = bonsai_base_url()
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{url}/health")
            if resp.status_code == 200:
                return {
                    "online": True,
                    "url": url,
                    "model": BONSAI_MODEL_LABEL,
                    "detail": "本機 1-bit Bonsai 27B 連線正常（僅作草稿輔助，仍須人工核對）",
                }
            return {
                "online": False,
                "url": url,
                "model": BONSAI_MODEL_LABEL,
                "detail": f"本機 AI 回應 HTTP {resp.status_code}，已切換為離線規則／手動模式",
            }
    except Exception:
        return {
            "online": False,
            "url": url,
            "model": BONSAI_MODEL_LABEL,
            "detail": "本機 AI 未啟動（離線），系統自動切換為規則解析與手動建單，不影響作業",
        }


def _extract_json_obj(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if m := re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S):
        text = m.group(1)
    elif "{" in text and "}" in text:
        text = text[text.find("{") : text.rfind("}") + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("AI 回傳非 JSON 物件")
    return data


def _normalize_ai_draft(data: dict[str, Any], source_text: str, source_tag: str) -> dict[str, Any]:
    items = []
    for raw_item in data.get("items") or []:
        if not isinstance(raw_item, dict):
            continue
        items.append({
            "name": str(raw_item.get("name") or "貨物明細").strip()[:80],
            "quantity": raw_item.get("quantity"),
            "unit": str(raw_item.get("unit") or "").strip(),
            "weight_kg": raw_item.get("weight_kg"),
            "pallet_text": str(raw_item.get("pallet_text") or "").strip(),
            "note": str(raw_item.get("note") or "").strip(),
        })
    draft = {
        "customer": str(data.get("customer") or "").strip(),
        "origin": str(data.get("origin") or "").strip(),
        "destination": str(data.get("destination") or "").strip(),
        "ship_date": data.get("ship_date") or clock.today().isoformat(),
        "return_date": data.get("return_date") or None,
        "date_text": str(data.get("date_text") or "").strip(),
        "fleet_type": str(data.get("fleet_type") or "未指定").strip() or "未指定",
        "stated_weight": data.get("stated_weight"),
        "stated_pieces": data.get("stated_pieces"),
        "pallet_text": str(data.get("pallet_text") or "").strip(),
        "note": str(data.get("note") or "").strip(),
        "source": source_tag,
        "source_text": source_text,
        "items": items,
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = guardrails.computed_weight(items)
    return draft


def parse_text_with_optional_ai(text: str, use_ai: bool = True) -> dict[str, Any]:
    """解析貼上文字：若啟用 AI 且本機 Bonsai 在線就由 AI 填草稿；否則無縫降級為決定性規則解析。"""
    if use_ai:
        health = bonsai_health()
        if health["online"]:
            try:
                body = {
                    "model": "bonsai-27b",
                    "temperature": 0,
                    "max_tokens": 512,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": f"請解析以下叫車訊息：\n{text}"},
                    ],
                }
                with httpx.Client(timeout=25.0) as client:
                    resp = client.post(f"{bonsai_base_url()}/v1/chat/completions", json=body)
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                draft = _normalize_ai_draft(_extract_json_obj(content), text, "bonsai_27b_draft")
                return {
                    "ai_status": "online",
                    "ai_note": "已由本機 1-bit Bonsai 27B 產生草稿，並完成 Python 護欄檢核（請人工核對後送出）",
                    "draft": draft,
                }
            except Exception as exc:
                fallback = parsers.parse_line_text(text)
                return {
                    "ai_status": "fallback",
                    "ai_note": f"本機 AI 解析失敗（{exc.__class__.__name__}），已自動切換為離線規則解析",
                    "draft": fallback,
                }

    fallback = parsers.parse_line_text(text)
    return {
        "ai_status": "offline",
        "ai_note": "本機 AI 未啟動或未勾選，已以決定性規則完成即時草稿解析＋護欄檢核",
        "draft": fallback,
    }


def parse_image_with_optional_ai(
    image_bytes: bytes,
    filename: str,
    mime: str = "image/png",
    use_ai: bool = True,
) -> dict[str, Any]:
    """解析貨單／派車表截圖：若本機 Bonsai 在線則進行視覺讀表，離線則保留附件供手動填單。"""
    if use_ai:
        health = bonsai_health()
        if health["online"]:
            try:
                b64 = base64.b64encode(image_bytes).decode("ascii")
                body = {
                    "model": "bonsai-27b",
                    "temperature": 0,
                    "max_tokens": 512,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "請讀取這張派車表／貨單圖片欄位並輸出 JSON 草稿。"},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ],
                        },
                    ],
                }
                with httpx.Client(timeout=45.0) as client:
                    resp = client.post(f"{bonsai_base_url()}/v1/chat/completions", json=body)
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                draft = _normalize_ai_draft(
                    _extract_json_obj(content), f"[圖片讀表: {filename}]", "bonsai_27b_draft"
                )
                return {
                    "ai_status": "online",
                    "ai_note": "已由本機 1-bit Bonsai 27B 讀取圖片草稿並執行護欄檢核（請人工核對數字）",
                    "draft": draft,
                }
            except Exception as exc:
                return _offline_image_draft(
                    filename, f"本機 AI 讀圖失敗（{exc.__class__.__name__}），已保留附件並切換手動建單"
                )

    return _offline_image_draft(
        filename, "本機 1-bit Bonsai 27B 目前離線，已安全保留貨單圖片，可直接手動填寫關鍵欄位並取號"
    )


def _offline_image_draft(filename: str, note: str) -> dict[str, Any]:
    draft = {
        "customer": "",
        "origin": "",
        "destination": "",
        "ship_date": clock.today().isoformat(),
        "return_date": None,
        "date_text": "",
        "fleet_type": "未指定",
        "stated_weight": None,
        "stated_pieces": None,
        "pallet_text": "",
        "note": f"已附貨單圖片：{filename}",
        "source": "image_manual",
        "source_text": f"[貨單圖片附件: {filename}]",
        "items": [],
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = None
    return {"ai_status": "offline", "ai_note": note, "draft": draft}
