"""freee 会計 API クライアント（OAuth 2.0 + 指数バックオフ）。"""
from __future__ import annotations

import secrets
import threading
import time
import urllib.parse
from typing import Any

import requests

from . import store

AUTH_URL = "https://accounts.secure.freee.co.jp/public_api/authorize"
TOKEN_URL = "https://accounts.secure.freee.co.jp/public_api/token"
API_BASE = "https://api.freee.co.jp"
OOB = "urn:ietf:wg:oauth:2.0:oob"

DEAL_PAGE = 100
MASTER_PAGE = 500
MAX_DEALS = 5000
MAX_RETRY = 5
INTERVAL = 0.18


class FreeeError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class AuthRequired(FreeeError):
    pass


def summarize(text: str) -> str:
    try:
        import json
        j = json.loads(text)
        if j.get("errors"):
            return " / ".join(" / ".join(e.get("messages") or []) for e in j["errors"])
        return j.get("message") or j.get("error_description") or text[:300]
    except Exception:
        return str(text)[:300]


class Client:
    """トークンはメモリに持ち、リフレッシュトークンだけキーチェーンに保存する。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.access_token: str | None = None
        self.expires_at = 0.0
        self._state: str | None = None
        self._state_redirect: str | None = None
        self.http = requests.Session()

    # ---------------- 認証 ----------------
    @property
    def client_id(self) -> str | None:
        return store.load_settings().get("client_id")

    def has_credentials(self) -> bool:
        return bool(self.client_id and store.get_secret("client_secret"))

    def is_linked(self) -> bool:
        return bool(self.access_token or store.get_secret("refresh_token"))

    def save_credentials(self, client_id: str, client_secret: str | None) -> None:
        store.save_settings(client_id=client_id.strip())
        if client_secret:
            store.set_secret("client_secret", client_secret.strip())

    def auth_url(self, redirect_uri: str) -> str:
        if not self.has_credentials():
            raise FreeeError("Client ID / Secret を先に保存してください。")
        params = {"response_type": "code", "client_id": self.client_id,
                  "redirect_uri": redirect_uri, "prompt": "select_company"}
        if redirect_uri != OOB:
            self._state = secrets.token_urlsafe(24)
            self._state_redirect = redirect_uri
            params["state"] = self._state
        return AUTH_URL + "?" + urllib.parse.urlencode(params)

    def exchange_code(self, code: str, redirect_uri: str, state: str | None = None) -> None:
        if redirect_uri != OOB:
            # CSRF 対策：自分が発行した state だけ受け付け、使い捨てにする
            if not state or not self._state or not secrets.compare_digest(state, self._state) \
                    or redirect_uri != self._state_redirect:
                raise FreeeError("認可レスポンスの state が一致しません。最初からやり直してください。")
            self._state = None
        self._token_request({"grant_type": "authorization_code", "code": code.strip(),
                             "redirect_uri": redirect_uri})

    def logout(self) -> None:
        with self._lock:
            self.access_token = None
            self.expires_at = 0
            store.set_secret("refresh_token", None)

    def forget_all(self) -> None:
        self.logout()
        store.set_secret("client_secret", None)
        store.save_settings(client_id=None, company_id=None)

    def _token_request(self, params: dict) -> None:
        params = dict(params, client_id=self.client_id,
                      client_secret=store.get_secret("client_secret"))
        r = self.http.post(TOKEN_URL, data=params, timeout=30)
        if not r.ok:
            raise AuthRequired(f"トークン取得に失敗しました (HTTP {r.status_code}): {summarize(r.text)}",
                               r.status_code)
        j = r.json()
        with self._lock:
            self.access_token = j["access_token"]
            self.expires_at = time.time() + j.get("expires_in", 21600) - 300
            # リフレッシュトークンは使うたびに新しい値になる。必ず上書きする（最大の落とし穴）
            if j.get("refresh_token"):
                store.set_secret("refresh_token", j["refresh_token"])

    def _refresh(self) -> None:
        with self._lock:
            rt = store.get_secret("refresh_token")
            if not rt:
                raise AuthRequired("freee と未連携です。連携してください。")
            try:
                self._token_request({"grant_type": "refresh_token", "refresh_token": rt})
            except AuthRequired:
                # 失効したリフレッシュトークンは捨てて再連携へ
                store.set_secret("refresh_token", None)
                self.access_token = None
                raise

    def token(self) -> str:
        with self._lock:
            if not self.access_token or time.time() >= self.expires_at:
                self._refresh()
            return self.access_token  # type: ignore[return-value]

    # ---------------- API ----------------
    def request(self, method: str, path: str, params: dict | None = None,
                body: dict | None = None, probe: bool = False) -> Any:
        # PUT の失敗は「結果不明」。自動再送すると成功済みの更新を上書きしかねない
        max_try = 1 if probe or method == "PUT" else MAX_RETRY
        refreshed = False
        last = ""
        attempt = 0
        while attempt < max_try:
            try:
                r = self.http.request(method, API_BASE + path, params=params, json=body, timeout=60,
                                      headers={"Authorization": f"Bearer {self.token()}",
                                               "X-Api-Version": "2020-06-15",
                                               "Accept": "application/json"})
            except requests.RequestException as e:
                if method == "PUT":
                    raise FreeeError(f"更新応答を確定できません（通信エラー）: {e}")
                last = str(e)
                attempt += 1
                time.sleep(min(30, 2 ** attempt))
                continue
            if r.ok:
                time.sleep(INTERVAL)
                return r.json() if r.text else {}
            if r.status_code == 401 and not probe and method != "PUT" and not refreshed:
                # 401 は権限不足でも返るので、1回だけトークン更新を試す
                refreshed = True
                with self._lock:
                    self.access_token = None
                continue
            if r.status_code in (401, 403):
                raise FreeeError(f"認証・権限エラー (HTTP {r.status_code}): {summarize(r.text)}"
                                 " / freeeアプリの権限設定を確認してください。", r.status_code)
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}: {summarize(r.text)}"
                if method == "PUT":
                    raise FreeeError("更新応答を確定できません。自動再送はしません。" + last, r.status_code)
                attempt += 1
                time.sleep(min(30, 2 ** attempt) + secrets.randbelow(500) / 1000)
                continue
            raise FreeeError(f"HTTP {r.status_code}: {summarize(r.text)}", r.status_code)
        raise FreeeError("リトライ上限に達しました。" + last)

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params)

    # ---------------- 便利関数 ----------------
    def companies(self) -> list[dict]:
        return [{"id": c["id"], "name": c.get("display_name") or c.get("name") or str(c["id"]),
                 "role": c.get("role")}
                for c in self.get("/api/1/companies").get("companies", [])]

    def master(self, path: str, key: str, company_id: int, paging: bool = True) -> list[dict]:
        if not paging:
            return self.get(path, company_id=company_id).get(key, [])
        out: list[dict] = []
        offset = 0
        while True:
            page = self.get(path, company_id=company_id, limit=MASTER_PAGE, offset=offset).get(key, [])
            out += page
            if len(page) < MASTER_PAGE:
                return out
            offset += MASTER_PAGE

    def segment_available(self, company_id: int, n: int) -> bool:
        try:
            self.request("GET", f"/api/1/segments/{n}/tags",
                         params={"company_id": company_id, "limit": 1}, probe=True)
            return True
        except FreeeError:
            return False

    def deals(self, company_id: int, **filters: Any) -> tuple[list[dict], bool]:
        out: list[dict] = []
        offset = 0
        while True:
            page = self.get("/api/1/deals", company_id=company_id, limit=DEAL_PAGE,
                            offset=offset, **filters).get("deals", [])
            out += page
            if len(page) < DEAL_PAGE:
                return out, False
            if len(out) >= MAX_DEALS:
                return out, True
            offset += DEAL_PAGE

    def deal(self, company_id: int, deal_id: int) -> dict:
        return self.get(f"/api/1/deals/{deal_id}", company_id=company_id)["deal"]

    def put_deal(self, company_id: int, deal_id: int, body: dict) -> dict:
        return self.request("PUT", f"/api/1/deals/{deal_id}", body=dict(body, company_id=company_id))
