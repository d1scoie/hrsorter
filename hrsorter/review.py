"""„გადასამოწმებელი“: თითო დოკუმენტს ერთი მთავარი პრობლემა და მისი გამოსწორების გზები.

დოკუმენტს ხშირად რამდენიმე მიზეზი აქვს ერთად (მაგ. ტექსტი ვერ წაიკითხა → ტიპიც უცნობია და საზღვარიც). ოპერატორს მხოლოდ
ის სჭირდება, საიდანაც დანარჩენი მოდის: `diagnose` ირჩევს ერთს, მკაცრი რიგით. აქ მხოლოდ წესებია, HTML — `ui/app.py`-ში.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .cli import reprocess
from .config import Config
from .db import REVIEW_CLOSED_MHR, Repository
from .models import InputMode

# პრობლემები იმ რიგით, რა რიგითაც გვერდზე ჩანს: ჯერ ის, რაც ერთი დაჭერით სწორდება
KINDS = ("working", "duplicate", "mixed", "type", "unread", "not_in_mhr", "company", "boundary", "gone", "other")
BAD_QUALITY = 0.5         # ამაზე ცუდად წაკითხულ გვერდს ამოკითხულ სახელსა და ნომერს ვერ ვენდობით
SUGGEST_CONFIDENCE = 0.4  # ტიპის ვარაუდი: მხოლოდ მაშინ, თუ სხვა ტიპის არცერთი ნიშანი არ ჩანს


@dataclass
class Problem:
    kind: str
    quality: float | None = None      # საუკეთესო გვერდის წაკითხვის ხარისხი; None — გვერდების ჩანაწერი აღარ არის
    twin: Any = None                  # მსგავსი დოკუმენტი (documents + mhr_status, mhr_uploaded_at)
    suggested_type: str | None = None
    can_split: bool = False
    can_reread: bool = False

    @property
    def nothing_read(self) -> bool:
        return self.quality is not None and self.quality <= 0


def items(repo: Repository, limit: int = 300) -> list[Any]:
    """გადასაწყვეტი დოკუმენტები. უკვე ატვირთული ან ატვირთვის რიგში მყოფი აქ აღარ არის."""
    return repo.q("SELECT d.*, s.first_path, j.mode AS job_mode, m.status AS mhr_status FROM documents d"
                  " JOIN sources s ON s.id=d.source_id LEFT JOIN jobs j ON j.id=d.job_id"
                  f" LEFT JOIN mhr_items m ON m.document_id=d.id WHERE {repo.REVIEW_OPEN} ORDER BY d.created_at DESC LIMIT ?", (limit,))


def _best_quality(repo: Repository, d: Any) -> float | None:
    row = repo.one("SELECT COUNT(*) n, MAX(COALESCE(json_extract(data,'$.ocr_quality'), 0)) q FROM page_texts"
                   " WHERE job_id=? AND page_index BETWEEN ? AND ?", (d["job_id"], d["page_start"], d["page_end"]))
    return float(row["q"]) if row["n"] else None


def _twin(repo: Repository, d: Any, meta: dict) -> Any:
    """მსგავსი დოკუმენტი, რომელიც ისევ არსებობს. წაშლილი ან ჩანაცვლებული დუბლიკატი პრობლემა აღარ არის."""
    for match in (meta.get("duplicate") or {}).get("matches") or []:
        row = repo.one("SELECT d.*, m.status AS mhr_status, m.uploaded_at AS mhr_uploaded_at FROM documents d"
                       " LEFT JOIN mhr_items m ON m.document_id=d.id WHERE d.id=? AND d.active=1 AND d.id<>?",
                       (match.get("document_id"), d["id"]))
        if row is not None:
            return row
    return None


def suggested_type(cfg: Config, meta: dict) -> str | None:
    c = meta.get("classification") or {}
    scores = [s for s in c.get("scores") or [] if isinstance(s, dict)]
    if not scores or float(c.get("confidence") or 0) < SUGGEST_CONFIDENCE:
        return None
    if any(float(s.get("score") or 0) > 0 for s in scores[1:]):
        return None
    t = cfg.doc_type(scores[0].get("type_id") or "")
    return t.id if t and t.active and t.id != "unknown" else None


def redo_refusal(repo: Repository, source_id: str) -> str | None:
    """თავიდან წაკითხვა/დაყოფა მთელ სკანს ეხება. თუ მისი რომელიმე ნაწილი უკვე აიტვირთა, ის მეორედ აიტვირთებოდა."""
    if repo.one("SELECT 1 FROM jobs WHERE source_id=? AND status IN ('queued','running')", (source_id,)):
        return "already_active"
    marks = ",".join("?" for _ in REVIEW_CLOSED_MHR)
    if repo.one("SELECT 1 FROM documents d JOIN mhr_items m ON m.document_id=d.id WHERE d.source_id=? AND d.active=1"
                f" AND m.status IN ({marks})", (source_id, *REVIEW_CLOSED_MHR)):
        return "part_uploaded"
    return None


def diagnose(repo: Repository, cfg: Config, d: Any, has_file: bool = True) -> Problem:
    meta = json.loads(d["metadata"] or "{}")
    reasons = set(json.loads(d["review_reasons"] or "[]"))
    refusal = redo_refusal(repo, d["source_id"])
    p = Problem("other", quality=_best_quality(repo, d), suggested_type=suggested_type(cfg, meta), can_reread=refusal is None)
    if refusal == "already_active":
        p.kind = "working"
    elif not has_file:
        p.kind = "gone"
    elif "possible_duplicate" in reasons and (twin := _twin(repo, d, meta)) is not None:
        p.kind, p.twin = "duplicate", twin
    elif reasons & {"multiple_employees", "mode_mismatch"}:
        p.kind = "mixed"
        p.can_split = (refusal is None and d["page_end"] > d["page_start"] and d["job_mode"] == InputMode.SINGLE_DOCUMENT_PDF.value)
    elif "ocr_unreadable" in reasons or (p.quality is not None and p.quality < BAD_QUALITY):
        p.kind = "unread"
    elif "pages_not_in_mhr" in reasons:
        p.kind = "not_in_mhr"
    elif reasons & {"company_unrecognized", "company_conflict"}:
        p.kind = "company"
    elif reasons & {"unknown_type", "low_type_confidence"}:
        p.kind = "type"
    elif "uncertain_boundary" in reasons:
        p.kind = "boundary"
    return p


def split(repo: Repository, cfg: Config, d: Any) -> str | None:
    """ერთ ფაილში მოსული რამდენიმე დოკუმენტი ცალ-ცალკე. უკვე წაკითხული გვერდები მეორედ არ იკითხება."""
    return _redo(repo, cfg, d, mode=InputMode.BATCH_PDF.value)


def reread(repo: Repository, cfg: Config, d: Any) -> str | None:
    """გვერდების თავიდან წაკითხვა."""
    return _redo(repo, cfg, d)


def _redo(repo: Repository, cfg: Config, d: Any, mode: str | None = None) -> str | None:
    if d is None or not d["active"] or d["status"] != "needs_review":
        return "state_changed"
    why = redo_refusal(repo, d["source_id"])
    if why:
        return why
    if reprocess(repo, cfg, d["job_id"], mode=mode, reuse_pages=mode is not None) is None:
        return "already_active"
    return None
