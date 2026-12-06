"""freee 会計 API クライアント（OAuth 2.0 + 指数バックオフ）。"""
from __future__ import annotations

import base64
import hashlib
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
AUTH_TTL = 600  # 認可ページを開いてからコードを交換するまでの猶予（秒）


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


def pkce_challenge(verifier: str) -> str:
    """PKCE (RFC 7636) の S256：BASE64URL(SHA256(verifier))、末尾の = なし。"""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)  # 86文字（43〜128文字の範囲内）
    return verifier, pkce_challenge(verifier)


class Client:
    """トークンはメモリに持ち、リフレッシュトークンだけキーチェーンに保存する。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.access_token: str | None = None
        self.expires_at = 0.0
        # 認可開始時に作った state / PKCE verifier（使い捨て・10分で失効）
        self._pending: dict | None = None
        self._generation = 0
        # requests.Session はスレッド間で共有しない（画面の操作と実行ジョブが同時に通信するため）
        self._local = threading.local()

    @property
    def http(self) -> requests.Session:
        if not hasattr(self._local, "http"):
            self._local.http = requests.Session()
        return self._local.http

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
        verifier, challenge = pkce_pair()
        params = {"response_type": "code", "client_id": self.client_id,
                  "redirect_uri": redirect_uri, "prompt": "select_company",
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        state = None
        if redirect_uri != OOB:
            state = secrets.token_urlsafe(24)
            params["state"] = state
        with self._lock:
            self._pending = {"redirect": redirect_uri, "state": state,
                             "verifier": verifier, "at": time.time()}
        return AUTH_URL + "?" + urllib.parse.urlencode(params)

    def awaiting_callback(self) -> bool:
        with self._lock:
            return bool(self._pending and self._pending["redirect"] != OOB
                        and time.time() - self._pending["at"] <= AUTH_TTL)

    def exchange_code(self, code: str, redirect_uri: str, state: str | None = None) -> None:
        with self._lock:
            p = self._pending
            if not p or p["redirect"] != redirect_uri or time.time() - p["at"] > AUTH_TTL:
                raise FreeeError("連携の手続きが見つからないか、期限（10分）が切れました。"
                                 "「freee と連携する」からやり直してください。")
            # CSRF 対策：自分が発行した state だけ受け付ける（コード貼り付け方式は PKCE で代替）
            if redirect_uri != OOB and not (
                    state and secrets.compare_digest(state.encode(), p["state"].encode())):
                raise FreeeError("認可レスポンスの state が一致しません。最初からやり直してください。")
            self._pending = None  # 使い捨て
        # PKCE：認可ページを開いたこのアプリだけが知る verifier で、横取りされたコードを無効化する
        self._token_request({"grant_type": "authorization_code", "code": (code or "").strip(),
                             "redirect_uri": redirect_uri, "code_verifier": p["verifier"]})

    def logout(self) -> None:
        with self._lock:
            self._pending = None  # 解除前に始めた認可手続きも無効にする
            self._generation += 1  # 解除前に始まったトークン交換の応答は保存しない
            self.access_token = None
            self.expires_at = 0
            store.set_secret("refresh_token", None)

    def forget_all(self) -> None:
        self.logout()
        store.set_secret("client_secret", None)
        store.save_settings(client_id=None, company_id=None, company_name=None)

    def _token_request(self, params: dict) -> None:
        params = dict(params, client_id=self.client_id,
                      client_secret=store.get_secret("client_secret"))
        with self._lock:
            gen = self._generation
        try:
            r = self.http.post(TOKEN_URL, data=params, timeout=30)
        except requests.RequestException as e:
            raise FreeeError(f"freee に接続できませんでした。時間をおいて再度お試しください: {e}")
        if r.status_code == 429 or r.status_code >= 500:
            # 一時障害。トークンはまだ有効かもしれないので「要再連携」扱いにしない
            raise FreeeError(f"freee が一時的に応答できません (HTTP {r.status_code})。時間をおいて再度お試しください。",
                             r.status_code)
        if not r.ok:
            raise AuthRequired(f"トークン取得に失敗しました (HTTP {r.status_code}): {summarize(r.text)}",
                               r.status_code)
        try:
            j = r.json()
            if not isinstance(j, dict) or not isinstance(j.get("access_token"), str):
                raise ValueError
        except ValueError:
            raise FreeeError("トークン応答の形式が不正です。時間をおいて再度お試しください。", r.status_code)
        with self._lock:
            if gen != self._generation:
                raise AuthRequired("連携を解除したため、この連携は取り消しました。")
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
            except AuthRequired as e:
                # freee が「このリフレッシュトークンは無効」と答えたときだけ捨てて再連携へ。
                # 5xx などの一時障害では、有効なトークンを消さずに残す
                if e.status in (400, 401):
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
