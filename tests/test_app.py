"""本番通信なしのテスト。freee はメモリ上の偽物に差し替える。"""
import copy
import time

import pytest

from freee_tag_switcher import tagops


def deal(did=1, partner=10, details=None, renews=None):
    return {"id": did, "issue_date": "2026-04-01", "type": "expense", "partner_id": partner,
            "renews": renews or [],
            "details": details or [
                {"id": 100, "tax_code": 136, "account_item_id": 5, "amount": 1000, "vat": 90,
                 "partner_id": partner, "item_id": 20, "section_id": 30, "tag_ids": [1, 2],
                 "description": "備考"},
                {"id": 101, "tax_code": 136, "account_item_id": 6, "amount": 500,
                 "item_id": 21, "tag_ids": []},
            ]}


# ---------------- tagops ----------------
def test_all_details_are_resent_with_id():
    body, ch = tagops.apply_spec(deal(), {"target": "item", "from": 20, "to": 22})
    assert [d["id"] for d in body["details"]] == [100, 101]
    assert body["details"][0]["item_id"] == 22 and body["details"][1]["item_id"] == 21
    assert body["details"][0]["vat"] == 90 and body["details"][0]["tag_ids"] == [1, 2]
    assert len(ch) == 1


def test_partner_both_changes_header_and_detail():
    body, ch = tagops.apply_spec(deal(), {"target": "partner_both", "from": 10, "to": 11})
    assert body["partner_id"] == 11 and body["details"][0]["partner_id"] == 11
    assert len(ch) == 2


def test_partner_header_only():
    body, ch = tagops.apply_spec(deal(), {"target": "partner", "from": 10, "to": 11})
    assert body["partner_id"] == 11 and body["details"][0]["partner_id"] == 10


def test_empty_to_clears_field():
    body, _ = tagops.apply_spec(deal(), {"target": "section", "from": 30, "to": None})
    assert "section_id" not in body["details"][0]


def test_fill_empty_field():
    body, ch = tagops.apply_spec(deal(), {"target": "section", "from": None, "to": 31})
    assert body["details"][1]["section_id"] == 31 and len(ch) == 1


@pytest.mark.parametrize("mode,frm,to,expect", [
    ("replace", 1, 3, [2, 3]), ("remove", 2, None, [1]), ("add", 1, 3, [1, 2, 3])])
def test_tag_modes(mode, frm, to, expect):
    body, _ = tagops.apply_spec(deal(), {"target": "tag", "tagMode": mode, "from": frm, "to": to})
    assert body["details"][0]["tag_ids"] == expect


def test_tag_add_all_details():
    body, ch = tagops.apply_spec(deal(), {"target": "tag", "tagMode": "add", "from": None, "to": 9})
    assert [d["tag_ids"] for d in body["details"]] == [[1, 2, 9], [9]] and len(ch) == 2


@pytest.mark.parametrize("spec", [
    {"target": "evil", "from": 1, "to": 2}, {"target": "item", "from": 1, "to": 1},
    {"target": "item", "from": "abc", "to": 2}, {"target": "item", "from": -1, "to": 2},
    {"target": "tag", "tagMode": "replace", "from": None, "to": 2}])
def test_invalid_spec(spec):
    with pytest.raises(tagops.SpecError):
        tagops.apply_spec(deal(), spec)


def test_undo_roundtrip_and_conflict():
    d = deal()
    spec = {"target": "partner_both", "from": 10, "to": 11}
    after_body, ch = tagops.apply_spec(d, spec)
    after = copy.deepcopy(d)
    after["partner_id"] = 11
    after["details"][0]["partner_id"] = 11
    body, done, conflicts = tagops.apply_undo(after, ch)
    assert body["partner_id"] == 10 and body["details"][0]["partner_id"] == 10
    assert len(done) == 2 and not conflicts
    # 誰かがその後で別の値に直していたら上書きしない
    after["details"][0]["partner_id"] = 99
    body, done, conflicts = tagops.apply_undo(after, ch)
    assert body["details"][0]["partner_id"] == 99 and len(conflicts) == 1


# ---------------- API（偽 freee） ----------------
class FakeFreee:
    def __init__(self):
        self.db = {1: deal(1), 2: deal(2, partner=12), 3: deal(3, renews=[{"id": 1}])}
        self.puts = []
        self.vat_reject = False

    def deals(self, cid, **f):
        return [copy.deepcopy(d) for d in self.db.values()], False

    def deal(self, cid, did):
        return copy.deepcopy(self.db[did])

    def put_deal(self, cid, did, body):
        from freee_tag_switcher.freee import FreeeError
        if self.vat_reject and any("vat" in d for d in body["details"]):
            raise FreeeError("HTTP 400: vat が不正です", 400)
        self.puts.append((did, body))
        d = self.db[did]
        d["partner_id"] = body.get("partner_id")
        by = {x["id"]: x for x in body["details"]}
        for x in d["details"]:
            n = by[x["id"]]
            for k in ("partner_id", "item_id", "section_id", "segment_1_tag_id"):
                x[k] = n.get(k)
            x["tag_ids"] = n["tag_ids"]
        return {"deal": d}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FTS_DATA_DIR", str(tmp_path))
    from freee_tag_switcher import app as appmod, store
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    secrets_box = {}
    monkeypatch.setattr(store, "get_secret", lambda n: secrets_box.get(n))
    monkeypatch.setattr(store, "set_secret", lambda n, v: secrets_box.__setitem__(n, v))
    fake = FakeFreee()
    monkeypatch.setattr(appmod, "client", fake)
    store.save_settings(company_id=777)
    appmod.app.config["SERVER_NAME"] = "127.0.0.1:8770"
    c = appmod.app.test_client()
    # 起動時に開くタブと同じく、鍵つき URL で Cookie を受け取ってから使う
    assert c.get(f"/?k={appmod.OPEN_KEY}").status_code == 302
    return c, fake, appmod.LAUNCH_TOKEN


def post(c, tok, path, body):
    if path == "/api/run" or path.endswith("/undo"):
        body = {"companyId": 777, **body} if isinstance(body, dict) else body
    return c.post(path, json=body, headers={"X-FTS-Token": tok})


def csv_get(c, tok, run_id):
    return c.get(f"/api/history/{run_id}/csv", headers={"X-FTS-Token": tok})


def preview(c, tok, spec):
    """検索プレビューで画面に出る差分（本番実行で「確認済み」として送るもの）。"""
    deals = post(c, tok, "/api/search", {"spec": spec}).get_json()["deals"]
    return {str(d["id"]): d["changes"] for d in deals}


def real_run(c, tok, spec, ids):
    return post(c, tok, "/api/run", {"spec": spec, "dealIds": ids, "dryRun": False,
                                     "expected": preview(c, tok, spec)})


def wait(c, tok, job_id):
    for _ in range(200):
        j = c.get(f"/api/jobs/{job_id}", headers={"X-FTS-Token": tok}).get_json()
        if j["finished"]:
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_token_required_and_host_check(env):
    c, _, tok = env
    assert c.post("/api/run", json={}).status_code == 403
    assert c.get("/api/status", headers={"X-FTS-Token": tok, "Host": "evil.com:8770"}).status_code == 403


def test_search_preview_only_matching(env):
    c, _, tok = env
    r = post(c, tok, "/api/search", {"spec": {"target": "partner_both", "from": 10, "to": 11}}).get_json()
    assert [d["id"] for d in r["deals"]] == [1, 3]
    assert r["deals"][1]["locked"] is True


def test_dry_run_does_not_put(env):
    c, fake, tok = env
    spec = {"target": "partner_both", "from": 10, "to": 11}
    j = wait(c, tok, post(c, tok, "/api/run", {"spec": spec, "dealIds": [1, 3], "dryRun": True}).get_json()["jobId"])
    assert j["counts"] == {"DRY": 1, "SKIP": 1} and fake.puts == []


def test_dry_run_required(env):
    c, _, tok = env
    r = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22}, "dealIds": [1]})
    assert r.status_code == 400


def test_run_then_undo(env):
    c, fake, tok = env
    spec = {"target": "partner_both", "from": 10, "to": 11}
    run = real_run(c, tok, spec, [1]).get_json()["jobId"]
    j = wait(c, tok, run)
    assert j["counts"] == {"OK": 1} and fake.db[1]["partner_id"] == 11
    hist = c.get("/api/history", headers={"X-FTS-Token": tok}).get_json()["runs"]
    assert hist[0]["id"] == run
    # 元に戻すも、ドライランで確認してからでないと本番にできない
    assert post(c, tok, f"/api/history/{run}/undo", {"dryRun": False}).status_code == 400
    dry = wait(c, tok, post(c, tok, f"/api/history/{run}/undo", {"dryRun": True}).get_json()["jobId"])
    assert dry["counts"] == {"DRY": 1}
    u = wait(c, tok, post(c, tok, f"/api/history/{run}/undo",
                          {"dryRun": False, "fromRun": dry["id"]}).get_json()["jobId"])
    assert u["counts"] == {"OK": 1}
    assert fake.db[1]["partner_id"] == 10 and fake.db[1]["details"][0]["partner_id"] == 10


def test_vat_retry(env):
    c, fake, tok = env
    fake.vat_reject = True
    j = wait(c, tok, real_run(c, tok, {"target": "item", "from": 20, "to": 22}, [1]).get_json()["jobId"])
    assert j["counts"] == {"OK": 1} and "vat" not in fake.puts[0][1]["details"][0]


def test_csv_formula_injection(env):
    c, fake, tok = env
    fake.db[1]["details"][0]["description"] = "=HYPERLINK()"
    run = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                    "dealIds": [1], "dryRun": True}).get_json()["jobId"]
    wait(c, tok, run)
    assert c.get(f"/api/history/{run}/csv").status_code == 403
    assert c.get(f"/api/history/{run}/csv?t={tok}").status_code == 403  # URL の合言葉は受け付けない
    assert csv_get(c, tok, run).status_code == 200


# ---------------- 脆弱性診断（2026-12-06）での追加 ----------------
def test_page_needs_open_key(env):
    from freee_tag_switcher import app as appmod
    c, _, tok = env
    page = c.get("/")
    assert page.status_code == 200 and tok in page.get_data(as_text=True)
    other = appmod.app.test_client()  # 鍵を知らない、同じ Mac の別プログラム
    r = other.get("/")
    assert r.status_code == 403 and tok not in r.get_data(as_text=True)
    assert other.get("/?k=wrong").status_code == 403
    assert other.get("/?k=ｋｅｙ").status_code == 403  # 非 ASCII でも 500 にならない
    assert other.get("/api/status", headers={"X-FTS-Token": tok}).status_code == 403
    assert c.get("/api/status", headers={"X-FTS-Token": "ｘ"}).status_code == 403


def test_csv_needs_session_and_valid_id(env):
    from freee_tag_switcher import app as appmod
    c, _, tok = env
    run = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                    "dealIds": [1], "dryRun": True}).get_json()["jobId"]
    wait(c, tok, run)
    assert appmod.app.test_client().get(f"/api/history/{run}/csv",
                                        headers={"X-FTS-Token": tok}).status_code == 403
    assert csv_get(c, tok, "x;y=1").status_code == 404
    assert post(c, tok, "/api/history/nothex/undo", {"dryRun": True}).status_code == 400
    assert c.get("/api/history/zzz", headers={"X-FTS-Token": tok}).status_code == 400


def test_csv_tab_and_cr_prefixed(env):
    from freee_tag_switcher import store
    c, _, tok = env
    store.add_run("abcdef012345", 777, "apply", True, {})
    store.add_result("abcdef012345", 1, "2026-04-01", "ERROR", [], "\t=1+1")
    store.add_result("abcdef012345", 2, "2026-04-01", "ERROR", [], "\r=1+1")
    store.add_result("abcdef012345", 3, "2026-04-01", "ERROR", [], "\n=1+1")
    text = csv_get(c, tok, "abcdef012345").get_data(as_text=True)
    assert "'\t=1+1" in text and "'\r=1+1" in text and "'\n=1+1" in text
    assert text.startswith("\ufeff")


def test_malformed_bodies_are_400(env):
    c, _, tok = env
    assert c.post("/api/run", data="[1]", content_type="application/json",
                  headers={"X-FTS-Token": tok}).status_code == 400
    assert post(c, tok, "/api/search", {"spec": "item"}).status_code == 400
    assert post(c, tok, "/api/run", {"spec": [1], "dealIds": [1], "dryRun": True}).status_code == 400
    assert post(c, tok, "/api/company", {}).status_code == 400
    assert post(c, tok, "/api/company", {"id": "abc"}).status_code == 400
    assert post(c, tok, "/api/credentials", {"clientId": ["x"]}).status_code == 400


def test_logout_clears_master_cache(env, monkeypatch):
    from freee_tag_switcher import app as appmod
    c, fake, tok = env
    fake.logout = lambda: None
    appmod._masters_cache[777] = {"partners": [{"id": 1, "name": "前のアカウントの取引先"}]}
    assert post(c, tok, "/api/logout", {}).status_code == 200
    assert appmod._masters_cache == {}


# ---------------- OAuth（PKCE・state） ----------------
@pytest.fixture
def oauth(monkeypatch):
    import base64
    import hashlib
    import urllib.parse
    from freee_tag_switcher import freee, store
    box = {"client_secret": "sec"}
    monkeypatch.setattr(store, "get_secret", lambda n: box.get(n))
    monkeypatch.setattr(store, "set_secret", lambda n, v: box.__setitem__(n, v))
    monkeypatch.setattr(store, "load_settings", lambda: {"client_id": "cid"})
    cl = freee.Client()
    sent = []

    class R:
        ok, status_code, text = True, 200, "{}"

        @staticmethod
        def json():
            return {"access_token": "at", "refresh_token": "rt", "expires_in": 21600}
    cl.http.post = lambda url, data, timeout: (sent.append(data), R)[1]

    def start(redirect):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(cl.auth_url(redirect)).query))
        return q

    def challenge_of(v):
        return base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return cl, sent, start, challenge_of, freee


def test_pkce_sent_on_both_flows(oauth):
    cl, sent, start, challenge_of, freee = oauth
    for redirect in ("http://127.0.0.1:8770/callback", freee.OOB):
        q = start(redirect)
        assert q["code_challenge_method"] == "S256"
        cl.exchange_code("code", redirect, q.get("state"))
        v = sent[-1]["code_verifier"]
        assert 43 <= len(v) <= 128 and challenge_of(v) == q["code_challenge"]
    assert "state" not in q  # コード貼り付け方式は state なし（PKCE で守る）


def test_rfc7636_vector():
    from freee_tag_switcher import freee  # RFC 7636 Appendix B の公式テストベクタ
    assert freee.pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") \
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_oob_code_without_starting_is_rejected(oauth):
    cl, sent, start, _, freee = oauth
    with pytest.raises(freee.FreeeError):
        cl.exchange_code("attacker-code", freee.OOB)
    assert sent == []


def test_auth_is_one_time_and_expires(oauth, monkeypatch):
    cl, sent, start, _, freee = oauth
    cb = "http://127.0.0.1:8770/callback"
    q = start(cb)
    with pytest.raises(freee.FreeeError):
        cl.exchange_code("c", cb, "wrong")
    cl.exchange_code("c", cb, q["state"])  # 間違った state では消費されない
    with pytest.raises(freee.FreeeError):
        cl.exchange_code("c", cb, q["state"])  # 2回目は拒否
    q = start(cb)
    with pytest.raises(freee.FreeeError):
        cl.exchange_code("c", freee.OOB)  # 別の方式に流用できない
    real = time.time
    monkeypatch.setattr(freee.time, "time", lambda: real() + freee.AUTH_TTL + 1)
    with pytest.raises(freee.FreeeError):
        cl.exchange_code("c", cb, q["state"])
    assert len(sent) == 1


# ---------------- Codex / Gemini 診断（2026-12-06）での追加 ----------------
def test_real_run_needs_confirmed_diff(env):
    c, fake, tok = env
    spec = {"target": "item", "from": 20, "to": 22}
    r = post(c, tok, "/api/run", {"spec": spec, "dealIds": [1], "dryRun": False})
    assert r.status_code == 400 and fake.puts == []


def test_real_run_from_dry_run_skips_changed_deals(env):
    c, fake, tok = env
    spec = {"target": "item", "from": 20, "to": 22}
    dry = wait(c, tok, post(c, tok, "/api/run", {"spec": spec, "dealIds": [1, 2], "dryRun": True}).get_json()["jobId"])
    assert dry["counts"] == {"DRY": 2}
    # ドライランの後で、取引2に条件に合う明細が増えた
    fake.db[2]["details"][1]["item_id"] = 20
    j = wait(c, tok, post(c, tok, "/api/run", {"spec": spec, "dealIds": [1, 2], "dryRun": False,
                                               "fromRun": dry["id"]}).get_json()["jobId"])
    assert j["counts"] == {"OK": 1, "STALE": 1}
    assert [d for d, _ in fake.puts] == [1]
    assert fake.db[2]["details"][0]["item_id"] == 20  # 確認していない取引には触れていない


def test_real_run_rejects_other_spec_or_company(env):
    c, _, tok = env
    spec = {"target": "item", "from": 20, "to": 22}
    dry = wait(c, tok, post(c, tok, "/api/run", {"spec": spec, "dealIds": [1], "dryRun": True}).get_json()["jobId"])
    other = {"target": "item", "from": 20, "to": 21}
    assert post(c, tok, "/api/run", {"spec": other, "dealIds": [1], "dryRun": False,
                                     "fromRun": dry["id"]}).status_code == 400
    assert post(c, tok, "/api/run", {"spec": spec, "dealIds": [1], "dryRun": True,
                                     "companyId": 999}).status_code == 400


def test_history_is_scoped_to_company(env):
    from freee_tag_switcher import store
    c, _, tok = env
    store.add_run("aaaaaaaaaaaa", 999, "apply", True, {})
    store.add_result("aaaaaaaaaaaa", 1, "2026-04-01", "DRY", [], "")
    runs = c.get("/api/history", headers={"X-FTS-Token": tok}).get_json()["runs"]
    assert all(r["company_id"] == 777 for r in runs)
    assert c.get("/api/history/aaaaaaaaaaaa", headers={"X-FTS-Token": tok}).status_code == 400
    assert csv_get(c, tok, "aaaaaaaaaaaa").status_code == 404


def test_results_order_by_insertion_even_with_same_time(env, monkeypatch):
    from freee_tag_switcher import store
    monkeypatch.setattr(store.time, "time", lambda: 1000.0)
    store.add_run("bbbbbbbbbbbb", 777, "apply", False, {})
    store.add_result("bbbbbbbbbbbb", 1, "", "PENDING", [])
    store.add_result("bbbbbbbbbbbb", 1, "", "OK", [])
    assert store.run_results("bbbbbbbbbbbb")[0]["status"] == "OK"


def test_job_slot_is_released_when_history_fails(env, monkeypatch):
    from freee_tag_switcher import jobs, store
    c, _, tok = env

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(store, "add_run", boom)
    spec = {"target": "item", "from": 20, "to": 22}
    with pytest.raises(OSError):
        jobs.start(None, "apply", 777, [1], True, spec, lambda d: ({}, [], []))
    assert not jobs.is_running()


def test_settings_changes_blocked_while_running(env, monkeypatch):
    from freee_tag_switcher import jobs
    c, _, tok = env
    monkeypatch.setattr(jobs, "is_running", lambda: True)
    for path in ("/api/logout", "/api/forget", "/api/company"):
        r = post(c, tok, path, {"id": 1})
        assert r.status_code == 400 and "実行中" in r.get_json()["error"]


def test_callback_needs_session(env):
    from freee_tag_switcher import app as appmod
    assert appmod.app.test_client().get("/callback?code=x&state=y").status_code == 403


def test_corrupt_settings_do_not_break_startup(env):
    from freee_tag_switcher import store
    (store.DATA_DIR / "settings.json").write_text("{broken", "utf-8")
    assert store.load_settings() == {}
    assert list(store.DATA_DIR.glob("settings.broken-*.json"))


def test_data_files_are_private(env):
    import stat
    from freee_tag_switcher import store
    store.DATA_DIR.chmod(0o755)
    store.list_runs(777)
    assert stat.S_IMODE(store.DATA_DIR.stat().st_mode) == 0o700
    assert stat.S_IMODE((store.DATA_DIR / "history.sqlite3").stat().st_mode) == 0o600
    assert stat.S_IMODE((store.DATA_DIR / "settings.json").stat().st_mode) == 0o600


def test_float_id_rejected():
    with pytest.raises(tagops.SpecError):
        tagops.norm_id(1.9)


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code, self._p = status, payload
        self.ok = 200 <= status < 300
        self.text = "" if payload is None else "x"

    def json(self):
        if self._p is None:
            raise ValueError
        return self._p


def _token_client(monkeypatch, responses):
    from freee_tag_switcher import freee, store
    box = {"refresh_token": "RT", "client_secret": "S"}
    monkeypatch.setattr(store, "get_secret", lambda n: box.get(n))
    monkeypatch.setattr(store, "set_secret", lambda n, v: box.__setitem__(n, v))
    monkeypatch.setattr(store, "load_settings", lambda: {"client_id": "C"})
    c = freee.Client()

    class Http:
        def post(self, *a, **k):
            return responses.pop(0)
    c._local.http = Http()
    return c, box


def test_refresh_token_kept_on_freee_outage(monkeypatch):
    from freee_tag_switcher.freee import FreeeError
    c, box = _token_client(monkeypatch, [_Resp(503)])
    with pytest.raises(FreeeError):
        c.token()
    assert box["refresh_token"] == "RT"


def test_refresh_token_dropped_when_rejected(monkeypatch):
    from freee_tag_switcher.freee import AuthRequired
    c, box = _token_client(monkeypatch, [_Resp(400, {"error": "invalid_grant"})])
    with pytest.raises(AuthRequired):
        c.token()
    assert box["refresh_token"] is None


def test_broken_token_response_is_clean_error(monkeypatch):
    from freee_tag_switcher.freee import FreeeError
    c, box = _token_client(monkeypatch, [_Resp(200, None)])
    with pytest.raises(FreeeError):
        c.token()
    assert box["refresh_token"] == "RT"


def test_logout_cancels_pending_auth(monkeypatch):
    from freee_tag_switcher.freee import OOB, FreeeError
    c, _ = _token_client(monkeypatch, [])
    c.auth_url(OOB)
    c.logout()
    with pytest.raises(FreeeError):
        c.exchange_code("code", OOB)


def test_csv_shows_names_and_ids(env, monkeypatch):
    from freee_tag_switcher import app as appmod
    c, _, tok = env
    monkeypatch.setitem(appmod._masters_cache, 777, {
        "items": [{"id": 20, "name": "PC周辺機器"}, {"id": 22, "name": "ソフトウェア"}],
        "partners": [], "sections": [], "tags": [], "segments": {}})
    run = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                    "dealIds": [1], "dryRun": True}).get_json()["jobId"]
    wait(c, tok, run)
    rows = csv_get(c, tok, run).get_data(as_text=True).lstrip("\ufeff").splitlines()
    assert rows[0].endswith("変更前ID,変更後ID")
    assert ",ドライラン," in rows[1] and ",PC周辺機器,ソフトウェア,,20,22" in rows[1]


def test_csv_falls_back_to_ids_without_masters(env):
    from freee_tag_switcher import app as appmod
    c, _, tok = env
    appmod._masters_cache.pop(777, None)  # 偽 freee はマスタを返せない
    run = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                    "dealIds": [1], "dryRun": True}).get_json()["jobId"]
    wait(c, tok, run)
    assert ",#20,#22,,20,22" in csv_get(c, tok, run).get_data(as_text=True)


def test_browser_lifetime_during_oauth(oauth, monkeypatch):
    cl, _, start, _, freee = oauth
    assert not cl.awaiting_callback()
    start("http://127.0.0.1:8770/callback")
    assert cl.awaiting_callback()
    expired = freee.time.time() + freee.AUTH_TTL + 1
    monkeypatch.setattr(freee.time, "time", lambda: expired)
    assert not cl.awaiting_callback()
    start(freee.OOB)
    assert not cl.awaiting_callback()
