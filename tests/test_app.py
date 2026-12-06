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
    return c, fake, appmod.LAUNCH_TOKEN


def post(c, tok, path, body):
    return c.post(path, json=body, headers={"X-FTS-Token": tok})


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
    run = post(c, tok, "/api/run", {"spec": spec, "dealIds": [1], "dryRun": False}).get_json()["jobId"]
    j = wait(c, tok, run)
    assert j["counts"] == {"OK": 1} and fake.db[1]["partner_id"] == 11
    hist = c.get("/api/history", headers={"X-FTS-Token": tok}).get_json()["runs"]
    assert hist[0]["id"] == run
    u = wait(c, tok, post(c, tok, f"/api/history/{run}/undo", {"dryRun": False}).get_json()["jobId"])
    assert u["counts"] == {"OK": 1}
    assert fake.db[1]["partner_id"] == 10 and fake.db[1]["details"][0]["partner_id"] == 10


def test_vat_retry(env):
    c, fake, tok = env
    fake.vat_reject = True
    j = wait(c, tok, post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                               "dealIds": [1], "dryRun": False}).get_json()["jobId"])
    assert j["counts"] == {"OK": 1} and "vat" not in fake.puts[0][1]["details"][0]


def test_csv_formula_injection(env):
    c, fake, tok = env
    fake.db[1]["details"][0]["description"] = "=HYPERLINK()"
    run = post(c, tok, "/api/run", {"spec": {"target": "item", "from": 20, "to": 22},
                                    "dealIds": [1], "dryRun": True}).get_json()["jobId"]
    wait(c, tok, run)
    assert c.get(f"/api/history/{run}/csv").status_code == 403
    assert c.get(f"/api/history/{run}/csv?t={tok}").status_code == 200
