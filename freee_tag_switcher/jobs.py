"""付け替え・元に戻すの実行ジョブ（バックグラウンドスレッド）。"""
from __future__ import annotations

import re
import threading
import uuid
from typing import Callable

from . import store, tagops
from .freee import Client, FreeeError


class Job:
    def __init__(self, kind: str, company_id: int, deal_ids: list[int], dry_run: bool):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind            # "apply" | "undo"
        self.company_id = company_id
        self.deal_ids = deal_ids
        self.dry_run = dry_run
        self.done = 0
        self.results: list[dict] = []
        self.finished = False
        self.halted = False
        self.cancel = False

    def view(self) -> dict:
        counts: dict[str, int] = {}
        for r in self.results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return {"id": self.id, "kind": self.kind, "dryRun": self.dry_run, "total": len(self.deal_ids),
                "done": self.done, "finished": self.finished, "halted": self.halted,
                "cancelled": self.cancel, "counts": counts, "results": self.results}


_jobs: dict[str, Job] = {}
_active: Job | None = None
_guard = threading.Lock()


def get(job_id: str) -> Job | None:
    return _jobs.get(job_id)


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
          spec: dict, plan_for: Callable[[dict], tuple[dict, list, list]] ,
          undo_of: str | None = None) -> Job:
    global _active
    with _guard:
        if _active and not _active.finished:
            raise RuntimeError("別の処理が実行中です。終わってから実行してください。")
        job = Job(kind, company_id, deal_ids, dry_run)
        _jobs[job.id] = job
        _active = job
    store.add_run(job.id, company_id, kind, dry_run, spec, undo_of)
    threading.Thread(target=_run, args=(client, job, plan_for), daemon=True).start()
    return job


def _run(client: Client, job: Job, plan_for) -> None:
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
        store.add_result(job.id, deal_id, r["issueDate"], r["status"], r["changes"], r["error"])
        job.results.append(r)
        job.done += 1
        if job.halted:
            break
    job.finished = True
    store.set_summary(job.id, job.view()["counts"] | {"halted": job.halted, "cancelled": job.cancel})
