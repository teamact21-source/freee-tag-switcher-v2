"""ローカル Web サーバー（127.0.0.1 のみ）。ブラウザで操作する。"""
from __future__ import annotations

import csv
import io
import re
import secrets
import time
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, request

from . import jobs, store, tagops
from .lifetime import BrowserLifetime
from .freee import OOB, AuthRequired, Client, FreeeError

HOST = "127.0.0.1"
PORT = 8770
REDIRECT_URI = f"http://{HOST}:{PORT}/callback"
STATIC = Path(__file__).resolve().parent.parent / "static"

app = Flask(__name__, static_folder=str(STATIC), static_url_path="/static")
client = Client()
lifetime = BrowserLifetime()
# 起動ごとの合言葉。ページに埋め込み、API はこれが無いと受け付けない。
# 他のサイトからローカルの API を叩かれる（CSRF）のを防ぐ。
LAUNCH_TOKEN = secrets.token_urlsafe(32)
# 画面を開くための鍵。起動時に開くブラウザの URL にだけ載せ、Cookie と引き換える。
# 同じ Mac の他のプログラムが http://127.0.0.1:8770/ を読んで合言葉を盗むのを防ぐ。
OPEN_KEY = secrets.token_urlsafe(32)
SESSION = secrets.token_urlsafe(32)
COOKIE = "fts_session"
OPEN_URL = f"http://{HOST}:{PORT}/?k={OPEN_KEY}"
RUN_ID = re.compile(r"[0-9a-f]{12}")
_masters_cache: dict[int, dict] = {}


def same(given: str | None, expected: str) -> bool:
    """定数時間比較（非 ASCII が来ても例外にしない）。"""
    return secrets.compare_digest((given or "").encode("utf-8"), expected.encode("utf-8"))


def has_session() -> bool:
    return same(request.cookies.get(COOKIE), SESSION)


def run_id_of(raw: str) -> str:
    if not RUN_ID.fullmatch(raw):
        raise ValueError("履歴IDが不正です。")
    return raw


@app.before_request
def only_local():
    # DNS リバインディング対策：Host ヘッダが自分自身でなければ拒否
    if request.host not in (f"{HOST}:{PORT}", f"localhost:{PORT}"):
        abort(403)


def api(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not (has_session() and same(request.headers.get("X-FTS-Token"), LAUNCH_TOKEN)):
            return jsonify(error="不正なリクエストです。画面を再読み込みしてください。"), 403
        try:
            with lifetime.connected():
                return jsonify(fn(*a, **kw))
        except AuthRequired as e:
            return jsonify(error=str(e), auth=True), 401
        except (FreeeError, tagops.SpecError, RuntimeError, ValueError) as e:
            return jsonify(error=str(e)), 400
    return wrapper


def body() -> dict:
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def company_id() -> int:
    cid = store.load_settings().get("company_id")
    if not cid:
        raise ValueError("事業所を選択してください。")
    return int(cid)


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; "
        "base-uri 'none'; object-src 'none'; form-action 'self'")
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------- 画面 ----------------
LOCKED_PAGE = """<!DOCTYPE html><html lang="ja"><meta charset="utf-8"><title>freee Tag Switcher v2</title>
<body style="font-family:sans-serif;max-width:40em;margin:4em auto;line-height:1.8">
<h2>🔒 起動時に開いたタブからご利用ください</h2>
<p>安全のため、この画面はアプリが起動時に自動で開いたタブでしか表示できません。</p>
<p>タブを閉じてしまった場合は、ターミナルに表示されている URL を開くか、
<code>start.command</code> で起動し直してください。</p></body></html>"""


@app.get("/")
def index():
    if request.args.get("k") is not None:
        if not same(request.args.get("k"), OPEN_KEY):
            return LOCKED_PAGE, 403
        # 鍵を Cookie に引き換え、アドレスバーからは消す。
        # SameSite=Lax：freee からの戻り（/callback → /）でも送られる必要があるため Strict にはしない
        resp = redirect("/")
        resp.set_cookie(COOKIE, SESSION, httponly=True, samesite="Lax", path="/")
        return resp
    if not has_session():
        return LOCKED_PAGE, 403
    html = (STATIC / "index.html").read_text("utf-8")
    return html.replace("{{LAUNCH_TOKEN}}", LAUNCH_TOKEN)


@app.get("/api/browser-connection")
def browser_connection():
    if not (has_session() and same(request.headers.get("X-FTS-Token"), LAUNCH_TOKEN)):
        abort(403)

    def stream():
        with lifetime.connected():
            while True:
                yield b": open\n\n"
                time.sleep(1)

    return Response(stream(), mimetype="text/event-stream")


@app.get("/callback")
def callback():
    if not has_session():  # 起動時に開いたブラウザ以外からの戻りは受け付けない
        return LOCKED_PAGE, 403
    with lifetime.connected():
        if request.args.get("error"):
            return redirect("/?auth_error=" + "denied")
        try:
            client.exchange_code(request.args.get("code", ""), REDIRECT_URI, request.args.get("state"))
        except Exception:  # noqa: BLE001 - 通信エラー等も含め、画面にはエラーとして返す
            return redirect("/?auth_error=state")
        _masters_cache.clear()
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
    jobs.ensure_idle()
    b = body()
    if not isinstance(b.get("clientId"), str) or not isinstance(b.get("clientSecret") or "", str):
        raise ValueError("入力内容が不正です。")
    if not b["clientId"].strip():
        raise ValueError("Client ID を入力してください。")
    if not b.get("clientSecret") and not store.get_secret("client_secret"):
        raise ValueError("Client Secret を入力してください。")
    client.save_credentials(b["clientId"], b.get("clientSecret"))
    return {"ok": True}


@app.post("/api/auth/start")
@api
def auth_start():
    jobs.ensure_idle()
    return {"url": client.auth_url(OOB if body().get("mode") == "oob" else REDIRECT_URI)}


@app.post("/api/auth/code")
@api
def auth_code():
    jobs.ensure_idle()
    code = body().get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("認可コードを入力してください。")
    client.exchange_code(code, OOB)
    _masters_cache.clear()
    return {"ok": True}


@app.post("/api/logout")
@api
def logout():
    jobs.ensure_idle()
    client.logout()
    _masters_cache.clear()
    return {"ok": True}


@app.post("/api/forget")
@api
def forget():
    jobs.ensure_idle()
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
    jobs.ensure_idle()
    b = body()
    cid = tagops.norm_id(b.get("id"))
    if cid is None:
        raise ValueError("事業所を選択してください。")
    store.save_settings(company_id=cid, company_name=str(b.get("name") or ""))
    return {"ok": True}


@app.get("/api/masters")
@api
def masters():
    return master_data(company_id(), bool(request.args.get("reload")))


def master_data(cid: int, reload: bool = False) -> dict:
    if reload or cid not in _masters_cache:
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


def checked_company(b: dict) -> int:
    """画面が想定している事業所と、いま選ばれている事業所が同じことを確かめる（別タブでの切替対策）。"""
    cid = company_id()
    if tagops.norm_id(b.get("companyId")) != cid:
        raise ValueError("事業所が切り替わっています。画面を再読み込みして、検索からやり直してください。")
    return cid


def dry_run_changes(run_id: object, kind: str, cid: int, undo_of: str | None = None) -> dict[int, list]:
    """ドライランで確認した取引ごとの差分。本番はこれと一致した取引だけを更新する。"""
    src = store.get_run(run_id_of(str(run_id or "")))
    if not src or not src["dry_run"] or src["kind"] != kind or src["company_id"] != cid \
            or (undo_of is not None and src["undo_of"] != undo_of):
        raise ValueError("確認に使ったドライランが見つかりません。もう一度ドライランしてください。")
    return {r["deal_id"]: r["changes"] for r in store.run_results(src["id"]) if r["status"] == "DRY"}


def client_changes(raw: object, ids: list[int]) -> dict[int, list]:
    """画面のプレビューで確認した差分（検索結果から直接本番実行するとき）。"""
    if not isinstance(raw, dict):
        raise ValueError("本番実行には、確認した差分が必要です。")
    out: dict[int, list] = {}
    for k, v in raw.items():
        n = tagops.norm_id(k)
        if not isinstance(v, list) or not all(isinstance(c, dict) for c in v):
            raise ValueError("確認した差分の形式が不正です。")
        if n in ids:  # 選んでいない取引の差分は使わない
            out[n] = v
    return out


@app.post("/api/run")
@api
def run():
    b = body()
    if not isinstance(b.get("dryRun"), bool):
        raise ValueError("dryRun の指定が必要です。")
    cid = checked_company(b)
    spec = tagops.validate_spec(b.get("spec") or {})
    ids = _ids(b.get("dealIds"))
    expected = None
    if not b["dryRun"]:
        if b.get("fromRun"):
            src = store.get_run(run_id_of(str(b["fromRun"])))
            if not src or src["spec"] != spec:
                raise ValueError("ドライランと付け替え内容が違います。もう一度ドライランしてください。")
            expected = dry_run_changes(b["fromRun"], "apply", cid)
        else:
            expected = client_changes(b.get("expected"), ids)
        if not set(ids) <= set(expected):
            raise ValueError("確認していない取引が含まれています。")
    job = jobs.start(client, "apply", cid, ids, b["dryRun"], spec,
                     lambda deal: (*tagops.apply_spec(deal, spec), []), expected=expected)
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
    return {"runs": store.list_runs(company_id())}


def own_run(run_id: str) -> dict:
    """選択中の事業所の履歴だけを扱う。"""
    run = store.get_run(run_id_of(run_id))
    if not run or run["company_id"] != company_id():
        raise ValueError("この事業所の履歴ではありません。")
    return run


@app.get("/api/history/<run_id>")
@api
def history_detail(run_id):
    run = own_run(run_id)
    return {"run": run, "results": store.run_results(run["id"])}


@app.post("/api/history/<run_id>/undo")
@api
def undo(run_id):
    b = body()
    if not isinstance(b.get("dryRun"), bool):
        raise ValueError("dryRun の指定が必要です。")
    src = store.get_run(run_id_of(run_id))
    if not src or src["dry_run"] or src["kind"] != "apply":
        raise ValueError("元に戻せるのは本番実行した付け替えだけです。")
    if src["company_id"] != checked_company(b):
        raise ValueError("実行した事業所に切り替えてから元に戻してください。")
    # UNKNOWN も対象に含める（現在値が変更後なら戻す・違えば触らない）
    targets = {r["deal_id"]: r["changes"] for r in store.run_results(run_id)
               if r["status"] in ("OK", "UNKNOWN", "PENDING") and r["changes"]}
    if not targets:
        raise ValueError("元に戻す対象がありません。")

    def plan(deal):
        return tagops.apply_undo(deal, targets[int(deal["id"])])
    expected = None
    if not b["dryRun"]:
        expected = dry_run_changes(b.get("fromRun"), "undo", src["company_id"], undo_of=src["id"])
        targets = {k: v for k, v in targets.items() if k in expected}
        if not targets:
            raise ValueError("ドライランで元に戻せる取引がありませんでした。")
    job = jobs.start(client, "undo", src["company_id"], list(targets), b["dryRun"],
                     src["spec"], plan, undo_of=src["id"], expected=expected)
    return {"jobId": job.id}


STATUS_JA = {"OK": "成功", "DRY": "ドライラン", "SKIP": "対象外", "ERROR": "エラー",
             "UNKNOWN": "結果不明", "PENDING": "処理中", "STALE": "要再確認"}
FIELD_MASTER = {"partner_id": "partners", "item_id": "items", "section_id": "sections", "tag_ids": "tags"}


def csv_namer(cid: int):
    """CSV 用に ID を名前へ変換する。マスタが取れなければ ID のまま出す。"""
    try:
        m = master_data(cid)
    except Exception:  # noqa: BLE001 - 名前が出せなくても CSV 自体は出す
        m = {}

    def lookup(key, n):
        if key and key.startswith("segment_"):
            rows = (m.get("segments") or {}).get(int(key[8])) or []
        else:
            rows = m.get(FIELD_MASTER.get(key, ""), []) or []
        return next((x["name"] for x in rows if x["id"] == n), f"#{n}")

    def name_of(field, v):
        if isinstance(v, list):
            return "、".join(lookup(field, t) for t in v) if v else "（なし）"
        if v is None:
            return "（空欄）"
        return lookup(field, v)
    return name_of


@app.get("/api/history/<run_id>/csv")
def history_csv(run_id):
    # 合言葉は URL ではなくヘッダで受け取る（閲覧履歴・ダウンロード履歴に残さない）
    if not (has_session() and same(request.headers.get("X-FTS-Token"), LAUNCH_TOKEN)):
        abort(403)
    try:
        run_id = own_run(run_id)["id"]
    except ValueError:
        abort(404)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["取引ID", "発生日", "結果", "明細行ID", "項目", "変更前", "変更後", "エラー", "変更前ID", "変更後ID"])
    name_of = csv_namer(store.get_run(run_id)["company_id"])

    def safe(v):  # Excel の数式インジェクション対策
        s = "" if v is None else (",".join(map(str, v)) if isinstance(v, list) else str(v))
        return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") else s
    for r in store.run_results(run_id):
        for c in r["changes"] or [{}]:
            field = c.get("field")
            w.writerow([r["deal_id"], safe(r["issue_date"]), STATUS_JA.get(r["status"], safe(r["status"])),
                        c.get("detailId") or "(ヘッダ)", safe(c.get("label", "")),
                        safe(name_of(field, c.get("before"))) if c else "", safe(name_of(field, c.get("after"))) if c else "",
                        safe(r["error"]), safe(c.get("before")), safe(c.get("after"))])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=freee_tag_{run_id}.csv"})


# ---------------- よく使う付け替え（プリセット） ----------------
@app.post("/api/presets")
@api
def presets():
    b = body()
    cid = company_id()
    name = str(b.get("name") or "").strip()[:100]
    items = [p for p in store.load_settings().get("presets", [])
             if not (p.get("name") == name and p.get("companyId") == cid)]
    if not b.get("delete"):
        if not name:
            raise ValueError("プリセット名を入力してください。")
        items.append({"name": name, "companyId": cid,
                      "spec": tagops.validate_spec(b.get("spec") or {})})
    store.save_settings(presets=items)
    return {"presets": items}
