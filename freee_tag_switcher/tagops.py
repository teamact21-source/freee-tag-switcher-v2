"""タグ付け替えの純粋ロジック（通信なし・テスト対象の中心）。

v1 (Code.gs の applySpec_) の考え方をそのまま引き継ぐ:
  - PUT /api/1/deals/{id} は details を全置換する。含めなかった行は削除されるので、
    全明細行を id 付きで再送する。
  - 取引先は「取引ヘッダ」と「明細行」の2箇所にある。
"""
from __future__ import annotations

import copy
from typing import Any

TARGETS = {
    "partner_both": "取引先（ヘッダ＋明細行）",
    "partner": "取引先（取引ヘッダのみ）",
    "partner_detail": "取引先（明細行のみ）",
    "item": "品目",
    "section": "部門",
    "tag": "メモタグ",
    "segment_1": "セグメント1",
    "segment_2": "セグメント2",
    "segment_3": "セグメント3",
}
TAG_MODES = {"replace": "置換", "add": "追加", "remove": "削除"}

SCALAR_FIELD = {
    "partner_detail": "partner_id",
    "partner_both": "partner_id",
    "item": "item_id",
    "section": "section_id",
    "segment_1": "segment_1_tag_id",
    "segment_2": "segment_2_tag_id",
    "segment_3": "segment_3_tag_id",
}
CARRY_FIELDS = ("item_id", "section_id", "partner_id", "description", "vat",
                "segment_1_tag_id", "segment_2_tag_id", "segment_3_tag_id")


class SpecError(ValueError):
    pass


def norm_id(v: Any) -> int | None:
    if v is None or v == "" or v == 0:
        return None
    if isinstance(v, (bool, float)):  # 1.9 → 1 のような切り捨てを防ぐ
        raise SpecError(f"IDが不正です: {v!r}")
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise SpecError(f"IDが不正です: {v!r}")
    if n <= 0:
        raise SpecError(f"IDが不正です: {v!r}")
    return n


def validate_spec(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise SpecError("付け替えの指定が不正です")
    target = spec.get("target")
    if target not in TARGETS:
        raise SpecError("タグ種別が不正です")
    mode = spec.get("tagMode") or "replace"
    if mode not in TAG_MODES:
        raise SpecError("メモタグのモードが不正です")
    frm, to = norm_id(spec.get("from")), norm_id(spec.get("to"))
    if target == "tag":
        if mode in ("replace", "remove") and frm is None:
            raise SpecError("メモタグの置換・削除には「変更前」が必要です")
        if mode == "add" and to is None:
            raise SpecError("メモタグの追加には「変更後」が必要です")
    if frm == to and not (target == "tag" and mode == "add"):
        raise SpecError("変更前と変更後が同じです")
    return {"target": target, "tagMode": mode, "from": frm, "to": to}


def base_body(deal: dict) -> dict:
    body: dict[str, Any] = {"issue_date": deal["issue_date"], "type": deal["type"], "details": []}
    if norm_id(deal.get("partner_id")) is not None:
        body["partner_id"] = deal["partner_id"]
    for k in ("due_date", "ref_number"):
        if deal.get(k):
            body[k] = deal[k]
    for d in deal.get("details") or []:
        row = {"id": d["id"], "tax_code": d["tax_code"],
               "account_item_id": d["account_item_id"], "amount": d["amount"]}
        for k in CARRY_FIELDS:
            if d.get(k) is not None:
                row[k] = d[k]
        row["tag_ids"] = list(d.get("tag_ids") or [])
        body["details"].append(row)
    return body


def _set(row: dict, field: str, value: int | None) -> None:
    if value is None:
        row.pop(field, None)
    else:
        row[field] = value


def apply_spec(deal: dict, spec: dict) -> tuple[dict, list[dict]]:
    """取引に変更仕様を適用し、(PUT body, 変更リスト) を返す。

    変更リストの各要素は undo に必要な情報をすべて持つ:
      {detailId, field(APIフィールド名 or 'tag_ids'), before, after, label}
    """
    spec = validate_spec(spec)
    target, frm, to = spec["target"], spec["from"], spec["to"]
    body = base_body(deal)
    changes: list[dict] = []

    if target in ("partner", "partner_both") and norm_id(deal.get("partner_id")) == frm:
        _set(body, "partner_id", to)
        changes.append({"detailId": None, "field": "partner_id", "label": "取引先（ヘッダ）",
                        "before": frm, "after": to})

    for d, row in zip(deal.get("details") or [], body["details"]):
        if target == "tag":
            before = list(d.get("tag_ids") or [])
            nxt = list(before)
            hit = frm is None or frm in before
            mode = spec["tagMode"]
            if mode == "replace" and hit:
                nxt = [t for t in nxt if t != frm]
                if to is not None and to not in nxt:
                    nxt.append(to)
            elif mode == "add" and hit and to not in nxt:
                nxt.append(to)
            elif mode == "remove" and hit:
                nxt = [t for t in nxt if t != frm]
            if nxt != before:
                row["tag_ids"] = nxt
                changes.append({"detailId": d["id"], "field": "tag_ids",
                                "label": f"メモタグ（{TAG_MODES[mode]}）", "before": before, "after": nxt})
        elif target in SCALAR_FIELD:
            field = SCALAR_FIELD[target]
            if norm_id(d.get(field)) == frm:
                _set(row, field, to)
                changes.append({"detailId": d["id"], "field": field, "label": TARGETS[target],
                                "before": frm, "after": to})
    return body, changes


def apply_undo(deal: dict, changes: list[dict]) -> tuple[dict, list[dict], list[str]]:
    """実行済みの変更を元に戻す body を作る。

    現在値が「変更後」のままの箇所だけ戻す（他の人がその後に直した値は上書きしない）。
    戻り値: (body, 戻した変更, 戻せなかった理由)
    """
    body = base_body(deal)
    rows = {r["id"]: r for r in body["details"]}
    done, conflicts = [], []
    for c in changes:
        if c["detailId"] is None:
            cur = norm_id(deal.get("partner_id"))
            if cur == c["after"]:
                _set(body, "partner_id", c["before"])
                done.append(c)
            else:
                conflicts.append(f"取引ヘッダの取引先が変更後の値ではありません（現在 {cur}）")
            continue
        row = rows.get(c["detailId"])
        if row is None:
            conflicts.append(f"明細行 {c['detailId']} が見つかりません")
            continue
        if c["field"] == "tag_ids":
            if sorted(row["tag_ids"]) == sorted(c["after"]):
                row["tag_ids"] = list(c["before"])
                done.append(c)
            else:
                conflicts.append(f"明細行 {c['detailId']} のメモタグが実行後から変わっています")
        else:
            cur = norm_id(row.get(c["field"]))
            if cur == c["after"]:
                _set(row, c["field"], c["before"])
                done.append(c)
            else:
                conflicts.append(f"明細行 {c['detailId']} の{c['label']}が変更後の値ではありません")
    return body, done, conflicts


def strip_vat(body: dict) -> dict:
    b = copy.deepcopy(body)
    for d in b["details"]:
        d.pop("vat", None)
    return b


def deal_matches(deal: dict, spec: dict) -> bool:
    """検索結果の絞り込み用：この取引に「変更前」の値が含まれるか。"""
    _, changes = apply_spec(deal, spec)
    return bool(changes)
