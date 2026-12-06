"""付け替え・元に戻すの実行ジョブ（バックグラウンドスレッド）。"""
from __future__ import annotations

import json
import re
import threading
import uuid
from typing import Callable

from . import store, tagops
from .freee import Client, FreeeError

STALE_MSG = "確認したときから取引の内容が変わったため、更新していません。もう一度検索・確認してください。"


def change_key(changes: list[dict]) -> str:
    """差分の比較用の正規形（順序・表示名の違いは無視する）。"""
    rows = [{"detailId": c.get("detailId"), "field": c.get("field"),
             "before": c.get("before"), "after": c.get("after")} for c in changes or []]
    rows.sort(key=lambda c: (c["detailId"] or 0, str(c["field"])))
    return json.dumps(rows, sort_keys=True)


class Job:
    def __init__(self, kind: str, company_id: int, deal_ids: list[int], dry_run: bool,
                 expected: dict[int, list] | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind            # "apply" | "undo"
        self.company_id = company_id
        self.deal_ids = deal_ids
        self.dry_run = dry_run
        # 画面で確認した取引ごとの差分。本番では、作り直した差分がこれと一致したときだけ更新する
        self.expected = {k: change_key(v) for k, v in (expected or {}).items()}
        self.done = 0
        self.results: list[dict] = []
        self.finished = False
        self.halted = False
        self.cancel = False
        self.warning = ""
        self._lock = threading.Lock()

    def add(self, r: dict) -> None:
        with self._lock:
            self.results.append(r)
            self.done += 1

    def view(self) -> dict:
        with self._lock:
            results = list(self.results)
            done, finished = self.done, self.finished
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return {"id": self.id, "kind": self.kind, "dryRun": self.dry_run, "total": len(self.deal_ids),
                "done": done, "finished": finished, "halted": self.halted,
                "cancelled": self.cancel, "counts": counts, "results": results,
                "warning": self.warning}


_jobs: dict[str, Job] = {}
_active: Job | None = None
_guard = threading.Lock()


def get(job_id: str) -> Job | None:
    return _jobs.get(job_id)


def is_running() -> bool:
    with _guard:
        return bool(_active and not _active.finished)


def ensure_idle() -> None:
    if is_running():
        raise RuntimeError("付け替えの実行中です。終わってから操作してください。")


def _is_vat_error(e: FreeeError) -> bool:
    return e.status in (400, 422) and bool(re.search(r"vat|消費税", str(e)))


def _put(client: Client, cid: int, deal_id: int, body: dict) -> None:
    try:
        client.put_deal(cid, deal_id, body)
    except FreeeError as e:
        if not _is_vat_error(e):
            raise
        # 税区分によって vat を受け付けない。vat を外して1度だけ再試行（v1 と同じ）
        client.put_deal(cid, deal_id, tagops.strip_vat(body))


def start(client: Client, kind: str, company_id: int, deal_ids: list[int], dry_run: bool,
          spec: dict, plan_for: Callable[[dict], tuple[dict, list, list]],
          undo_of: str | None = None, expected: dict[int, list] | None = None) -> Job:
    global _active
    if not dry_run and expected is None:
        raise ValueError("本番実行には、確認済みの差分が必要です。")
    with _guard:
        if _active and not _active.finished:
            raise RuntimeError("別の処理が実行中です。終わってから実行してください。")
        job = Job(kind, company_id, deal_ids, dry_run, expected)
        _jobs[job.id] = job
        _active = job
    try:
        store.add_run(job.id, company_id, kind, dry_run, spec, undo_of)
        threading.Thread(target=_run, args=(client, job, plan_for), daemon=True).start()
    except Exception:
        # 開始できなければ実行枠を返す（再起動まで何も実行できなくなるのを防ぐ）
        with _guard:
            job.finished = True
            _active = None
        raise
    return job


def _run(client: Client, job: Job, plan_for) -> None:
    try:
        _loop(client, job, plan_for)
    finally:
        try:
            store.set_summary(job.id, job.view()["counts"] | {"halted": job.halted, "cancelled": job.cancel})
        except Exception:  # noqa: BLE001
            job.warning = "履歴の保存に失敗しました。"
        finally:
            with job._lock:
                job.finished = True


def _loop(client: Client, job: Job, plan_for) -> None:
    cid = job.company_id
    for deal_id in job.deal_ids:
        if job.cancel:
            break
        r = {"dealId": deal_id, "issueDate": "", "status": "", "changes": [], "error": ""}
        put_started = False
        try:
            deal = client.deal(cid, deal_id)
            r["issueDate"] = deal.get("issue_date", "")
            if deal.get("renews"):
                r["status"], r["error"] = "SKIP", "+更新行を含む取引はAPIで更新できません"
            else:
                body, changes, notes = plan_for(deal)
                r["changes"] = changes
                if notes:
                    r["error"] = " / ".join(notes)
                if not changes:
                    r["status"] = "SKIP"
                    r["error"] = r["error"] or "変更対象がありません"
                elif not job.dry_run and job.expected.get(deal_id) != change_key(changes):
                    r["status"], r["error"] = "STALE", STALE_MSG
                elif job.dry_run:
                    r["status"] = "DRY"
                else:
                    # PUT の前に予定を保存。書けなければ更新しない
                    store.add_result(job.id, deal_id, r["issueDate"], "PENDING", changes)
                    put_started = True
                    _put(client, cid, deal_id, body)
                    r["status"] = "OK"
        except Exception as e:  # noqa: BLE001 - 取引単位で結果にまとめる
            r["status"] = "UNKNOWN" if put_started else "ERROR"
            r["error"] = (("更新結果不明。freeeで確認してから再実行してください。 " if put_started else "")
                          + str(e))
            if put_started or not isinstance(e, FreeeError) or (e.status or 0) in (401, 403):
                job.halted = True
        try:
            store.add_result(job.id, deal_id, r["issueDate"], r["status"], r["changes"], r["error"])
        except Exception as e:  # noqa: BLE001
            # 結果を記録できないまま続けると照合できなくなる。止める
            r["error"] = (r["error"] + " / " if r["error"] else "") + f"履歴を保存できませんでした: {e}"
            job.halted = True
        job.add(r)
        if job.halted:
            break
