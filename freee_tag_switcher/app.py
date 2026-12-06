"""ローカル Web サーバー（127.0.0.1 のみ）。ブラウザで操作する。"""
from __future__ import annotations

import csv
import io
import secrets
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, request

from . import jobs, store, tagops
from .freee import OOB, AuthRequired, Client, FreeeError

HOST = "127.0.0.1"
PORT = 8770
REDIRECT_URI = f"http://{HOST}:{PORT}/callback"
STATIC = Path(__file__).resolve().parent.parent / "static"

app = Flask(__name__, static_folder=str(STATIC), static_url_path="/static")
client = Client()
# 起動ごとの合言葉。ページに埋め込み、API はこれが無いと受け付けない。
# 他のサイトからローカルの API を叩かれる（CSRF）のを防ぐ。
LAUNCH_TOKEN = secrets.token_urlsafe(32)
_masters_cache: dict[int, dict] = {}


@app.before_request
def only_local():
    # DNS リバインディング対策：Host ヘッダが自分自身でなければ拒否
    if request.host not in (f"{HOST}:{PORT}", f"localhost:{PORT}"):
        abort(403)


def api(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not secrets.compare_digest(request.headers.get("X-FTS-Token", ""), LAUNCH_TOKEN):
            return jsonify(error="不正なリクエストです。画面を再読み込みしてください。"), 403
        try:
            return jsonify(fn(*a, **kw))
        except AuthRequired as e:
            return jsonify(error=str(e), auth=True), 401
        except (FreeeError, tagops.SpecError, RuntimeError, ValueError) as e:
            return jsonify(error=str(e)), 400
    return wrapper


def body() -> dict:
    return request.get_json(silent=True) or {}


def company_id() -> int:
    cid = store.load_settings().get("company_id")
    if not cid:
        raise ValueError("事業所を選択してください。")
    return int(cid)


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------- 画面 ----------------
@app.get("/")
def index():
    html = (STATIC / "index.html").read_text("utf-8")
    return html.replace("{{LAUNCH_TOKEN}}", LAUNCH_TOKEN)


@app.get("/callback")
def callback():
    if request.args.get("error"):
        return redirect("/?auth_error=" + "denied")
    try:
        client.exchange_code(request.args.get("code", ""), REDIRECT_URI, request.args.get("state"))
    except FreeeError:
        return redirect("/?auth_error=state")
    return redirect("/?linked=1")


# ---------------- 認証 ----------------
@app.get("/api/status")
@api
def status():
    s = store.load_settings()
    return {"clientId": s.get("client_id"), "hasCredentials": client.has_credentials(),
            "linked": client.is_linked(), "companyId": s.get("company_id"),
            "companyName": s.get("company_name"), "redirectUri": REDIRECT_URI,
            "presets": s.get("presets", [])}


@app.post("/api/credentials")
@api
def credentials():
    b = body()
    if not (b.get("clientId") or "").strip():
        raise ValueError("Client ID を入力してください。")
    if not b.get("clientSecret") and not store.get_secret("client_secret"):
        raise ValueError("Client Secret を入力してください。")
    client.save_credentials(b["clientId"], b.get("clientSecret"))
    return {"ok": True}


@app.post("/api/auth/start")
@api
def auth_start():
    return {"url": client.auth_url(OOB if body().get("mode") == "oob" else REDIRECT_URI)}


@app.post("/api/auth/code")
@api
def auth_code():
    client.exchange_code(body().get("code", ""), OOB)
    return {"ok": True}


@app.post("/api/logout")
@api
def logout():
    client.logout()
    return {"ok": True}


@app.post("/api/forget")
@api
def forget():
    client.forget_all()
    _masters_cache.clear()
    return {"ok": True}


# ---------------- 事業所・マスタ ----------------
@app.get("/api/companies")
@api
def companies():
    return {"companies": client.companies()}


@app.post("/api/company")
@api
def select_company():
    b = body()
    store.save_settings(company_id=int(b["id"]), company_name=b.get("name", ""))
    return {"ok": True}


@app.get("/api/masters")
@api
def masters():
    cid = company_id()
    if request.args.get("reload") or cid not in _masters_cache:
        def pick(rows):
            return sorted(({"id": r["id"], "name": r.get("name") or r.get("long_name") or str(r["id"]),
                            "shortcut": r.get("shortcut1") or r.get("shortcut") or ""}
                           for r in rows), key=lambda x: x["name"])
        segs = {}
        for n in (1, 2, 3):
            segs[n] = pick(client.master(f"/api/1/segments/{n}/tags", "segment_tags", cid)) \
                if client.segment_available(cid, n) else None
        _masters_cache[cid] = {
            "partners": pick(client.master("/api/1/partners", "partners", cid)),
            "items": pick(client.master("/api/1/items", "items", cid)),
            "sections": pick(client.master("/api/1/sections", "sections", cid, paging=False)),
            "tags": pick(client.master("/api/1/tags", "tags", cid)),
            "accountItems": pick(client.get("/api/1/account_items", company_id=cid).get("account_items", [])),
            "segments": segs,
        }
    return _masters_cache[cid]


# ---------------- 検索・プレビュー ----------------
def slim(d: dict, changes: list) -> dict:
    return {"id": d["id"], "issueDate": d.get("issue_date"), "type": d.get("type"),
            "amount": d.get("amount"), "status": d.get("status"), "partnerId": d.get("partner_id"),
            "refNumber": d.get("ref_number"), "locked": bool(d.get("renews")),
            "details": [{"id": x["id"], "accountItemId": x.get("account_item_id"), "amount": x.get("amount"),
                         "description": x.get("description"), "partnerId": x.get("partner_id"),
                         "itemId": x.get("item_id"), "sectionId": x.get("section_id"),
                         "tagIds": x.get("tag_ids") or [],
                         "seg": [x.get(f"segment_{n}_tag_id") for n in (1, 2, 3)]}
                        for x in d.get("details") or []],
            "changes": changes}


@app.post("/api/search")
@api
def search():
    b = body()
    cid = company_id()
    spec = tagops.validate_spec(b["spec"]) if b.get("spec") else None
    filters = {k: v for k, v in {
        "start_issue_date": b.get("startDate"), "end_issue_date": b.get("endDate"),
        "type": b.get("type"), "partner_id": b.get("partnerId"),
        "account_item_id": b.get("accountItemId"), "status": b.get("status"),
    }.items() if v}
    deals, truncated = client.deals(cid, **filters)
    keyword = (b.get("keyword") or "").strip()
    out = []
    for d in deals:
        if keyword and not any(keyword in (x.get("description") or "") for x in d.get("details") or []) \
                and keyword not in (d.get("ref_number") or ""):
            continue
        changes = tagops.apply_spec(d, spec)[1] if spec else []
        if spec and b.get("onlyMatching", True) and not changes:
            continue
        out.append(slim(d, changes))
    return {"deals": out, "truncated": truncated, "fetched": len(deals)}


# ---------------- 実行 ----------------
def _ids(raw) -> list[int]:
    ids = []
    for v in raw or []:
        n = tagops.norm_id(v)
        if n is None or n in ids:
            raise ValueError("取引IDが不正です。")
        ids.append(n)
    if not ids:
        raise ValueError("取引を選択してください。")
    return ids


@app.post("/api/run")
@api
def run():
    b = body()
    if not isinstance(b.get("dryRun"), bool):
        raise ValueError("dryRun の指定が必要です。")
    spec = tagops.validate_spec(b.get("spec") or {})
    job = jobs.start(client, "apply", company_id(), _ids(b.get("dealIds")), b["dryRun"], spec,
                     lambda deal: (*tagops.apply_spec(deal, spec), []))
    return {"jobId": job.id}


@app.get("/api/jobs/<job_id>")
@api
def job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        raise ValueError("ジョブが見つかりません。")
    return job.view()


@app.post("/api/jobs/<job_id>/cancel")
@api
def job_cancel(job_id):
    job = jobs.get(job_id)
    if job:
        job.cancel = True
    return {"ok": True}


# ---------------- 履歴・元に戻す ----------------
@app.get("/api/history")
@api
def history():
    return {"runs": store.list_runs(store.load_settings().get("company_id"))}


@app.get("/api/history/<run_id>")
@api
def history_detail(run_id):
    return {"run": store.get_run(run_id), "results": store.run_results(run_id)}


@app.post("/api/history/<run_id>/undo")
@api
def undo(run_id):
    b = body()
    if not isinstance(b.get("dryRun"), bool):
        raise ValueError("dryRun の指定が必要です。")
    src = store.get_run(run_id)
    if not src or src["dry_run"] or src["kind"] != "apply":
        raise ValueError("元に戻せるのは本番実行した付け替えだけです。")
    if src["company_id"] != company_id():
        raise ValueError("実行した事業所に切り替えてから元に戻してください。")
    # UNKNOWN も対象に含める（現在値が変更後なら戻す・違えば触らない）
    targets = {r["deal_id"]: r["changes"] for r in store.run_results(run_id)
               if r["status"] in ("OK", "UNKNOWN", "PENDING") and r["changes"]}
    if not targets:
        raise ValueError("元に戻す対象がありません。")

    def plan(deal):
        return tagops.apply_undo(deal, targets[int(deal["id"])])
    job = jobs.start(client, "undo", src["company_id"], list(targets), b["dryRun"],
                     src["spec"], plan, undo_of=run_id)
    return {"jobId": job.id}


@app.get("/api/history/<run_id>/csv")
def history_csv(run_id):
    if not secrets.compare_digest(request.args.get("t", ""), LAUNCH_TOKEN):
        abort(403)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["取引ID", "発生日", "結果", "明細行ID", "項目", "変更前", "変更後", "エラー"])

    def safe(v):  # Excel の数式インジェクション対策
        s = "" if v is None else (",".join(map(str, v)) if isinstance(v, list) else str(v))
        return "'" + s if s[:1] in ("=", "+", "-", "@") else s
    for r in store.run_results(run_id):
        for c in r["changes"] or [{}]:
            w.writerow([r["deal_id"], r["issue_date"], r["status"], c.get("detailId") or "(ヘッダ)",
                        c.get("label", ""), safe(c.get("before")), safe(c.get("after")), safe(r["error"])])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=freee_tag_{run_id}.csv"})


# ---------------- よく使う付け替え（プリセット） ----------------
@app.post("/api/presets")
@api
def presets():
    b = body()
    cid = company_id()
    name = (b.get("name") or "").strip()
    items = [p for p in store.load_settings().get("presets", [])
             if not (p.get("name") == name and p.get("companyId") == cid)]
    if not b.get("delete"):
        if not name:
            raise ValueError("プリセット名を入力してください。")
        items.append({"name": name, "companyId": cid,
                      "spec": tagops.validate_spec(b.get("spec") or {})})
    store.save_settings(presets=items)
    return {"presets": items}
