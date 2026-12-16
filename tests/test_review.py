"""„გადასამოწმებელი“: ერთი მთავარი პრობლემა თითო დოკუმენტზე და მისი გამოსწორება იმავე გვერდიდან."""
from __future__ import annotations

import json
import shutil

import pytest
from fastapi.testclient import TestClient

from hrsorter import review, tray
from hrsorter.config import EXAMPLE_TYPES_PATH, load_config
from hrsorter.db import Repository
from hrsorter.ui.app import _safe_back, create_app
from tests.test_ui import LOCAL, _pdf_doc

PN = "01001000001"
H = {"origin": LOCAL}


class World:
    def __init__(self, tmp_path):
        self.tmp, self.n = tmp_path, 0
        self.mock = tmp_path / "mhr"
        self.mock.mkdir()
        (self.mock / "employees.json").write_text(json.dumps(
            [{"id": "E1", "personal_number": PN, "first_name": "ნინო", "last_name": "ბერიძე", "position": "ბუღალტერი"}],
            ensure_ascii=False), encoding="utf-8")
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"paths": {"root": str(tmp_path / "root"), "types_file": "document_types.json"},
                                    "mhr": {"enabled": True, "mode": "mock", "mock_dir": str(self.mock)}}, ensure_ascii=False), encoding="utf-8")
        shutil.copyfile(EXAMPLE_TYPES_PATH, tmp_path / "document_types.json")
        self.cfg = load_config(path)
        self.repo = Repository(self.cfg.paths.db)
        self.ui = TestClient(create_app(str(path)), base_url=LOCAL)

    def scan(self, reasons=(), *, pages=1, quality=0.95, meta=None, mode="single_document_pdf", **fields) -> str:
        self.n += 1
        doc = f"doc_{self.n:032x}"
        sid = self.repo.insert_source(sha256=f"{self.n:064x}", size=1, page_count=pages, archive_path="x.pdf",
                                      first_path=f"in/scan-{self.n}.pdf", profile_id="single")
        job = self.repo.create_job(source_id=sid, profile_id="single", mode=mode, config_version=self.cfg.version,
                                   config_snapshot=self.cfg.snapshot())
        self.repo.finish_job(job, "done")
        for i in range(pages):
            self.repo.save_page_text(job, i, {"page_index": i, "text": "ტექსტი" if quality else "", "ocr_quality": quality, "is_blank": False})
        _pdf_doc(self.repo, self.tmp, doc, sid, job_id=job, page_end=pages - 1,
                 **{"status": "needs_review", "type_id": "unknown", "review_reasons": list(reasons), "metadata": meta or {}, **fields})
        return doc

    def uploaded(self, doc) -> str:
        self.repo.mhr_enqueue(doc, PN)
        assert self.repo.mhr_transition(doc, ("pending",), "uploaded", remote_id="R", uploaded_at="2026-11-12T10:00:00+00:00")
        return doc

    def kind(self, doc) -> str:
        return self.problem(doc).kind

    def problem(self, doc):
        return review.diagnose(self.repo, self.cfg, next(x for x in review.items(self.repo) if x["id"] == doc))

    def card(self, doc) -> str:
        return self.ui.get("/review").text.split(f'id="d-{doc}"')[1].split("</article>")[0]

    def post(self, url, **data):
        r = self.ui.post(url, data=data, headers=H, follow_redirects=False)
        return r if r.status_code != 303 else self.ui.get(r.headers["location"])


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.repo.close()


def test_each_scan_shows_the_one_problem_everything_else_follows_from(world):
    """ადრე ბარათზე რამდენიმე მიზეზი ერთად ეწერა, რჩევა კი მხოლოდ პირველისა იყო."""
    w = world
    assert w.kind(w.scan(["uncertain_boundary", "unknown_type", "ocr_unreadable"], quality=0.2)) == "unread"
    assert w.kind(w.scan(["unknown_type"], quality=0.38)) == "unread"
    assert w.kind(w.scan(["unknown_type"])) == "type"
    assert w.kind(w.scan(["multiple_employees", "mode_mismatch"], pages=3)) == "mixed"
    assert w.kind(w.scan(["unknown_type", "company_unrecognized"])) == "company"
    assert w.kind(w.scan(["pages_not_in_mhr"])) == "not_in_mhr"
    assert w.kind(w.scan(["uncertain_boundary"], type_id="contract")) == "boundary"
    page = w.ui.get("/review").text
    assert "7 დოკუმენტი" in page and page.count('class="why"') == 7
    for card in page.split("<article")[1:]:
        assert card.split("</article>")[0].count('class="btn primary"') <= 1      # მთავარი ღილაკი ერთია


def test_uploaded_scan_is_not_waiting_for_a_decision(world):
    """რეალური შემთხვევა: ხელით ატვირთული სკანი სიაში და მენიუს რიცხვში რჩებოდა."""
    doc = world.scan(["unknown_type"])
    assert world.repo.review_count() == 1 and tray.read_status(world.repo).review == 1
    world.uploaded(doc)
    assert world.repo.review_count() == 0 and tray.read_status(world.repo).review == 0
    assert "გადასამოწმებელი არაფერია" in world.ui.get("/review").text
    assert world.ui.get("/api/status").json()["documents"]["needs_review"] == 0


def test_duplicate_shows_both_scans_and_can_be_deleted_and_brought_back(world):
    old = world.uploaded(world.scan(status="proposed", type_id="contract"))
    new = world.scan(["possible_duplicate", "unknown_type"], meta={"duplicate": {"matches": [{"document_id": old}]}})
    card = world.card(new)
    assert "უკვე ატვირთულია (12.11.2026)" in card and f"/page/{old}/0.png" in card and f"/page/{new}/0.png" in card
    assert "მონიშნე" in world.post(f"/doc/{new}/delete", back="/review").text            # დასტურის გარეშე არაფერი იშლება
    assert world.repo.get_document(new)["active"] == 1
    after = world.post(f"/doc/{new}/delete", back="/review", confirm="1").text
    assert "სკანი წაიშალა" in after and f'action="/doc/{new}/restore"' in after and world.repo.review_count() == 0
    world.post(f"/doc/{new}/restore", back="/review")
    assert world.repo.review_count() == 1 and world.repo.mhr_get(old)["status"] == "uploaded"


def test_duplicate_of_a_deleted_scan_is_no_longer_a_duplicate(world):
    old = world.scan(status="proposed", active=0)
    assert world.kind(world.scan(["possible_duplicate"], type_id="contract", meta={"duplicate": {"matches": [{"document_id": old}]}})) == "other"


def test_type_is_chosen_on_the_card_and_the_name_is_shown_before_upload(world):
    doc = world.scan(["unknown_type"], personal_number=None, meta={"fields": {"first_name": {"value": "გიორგი"}, "last_name": {"value": "კაპანაძე"}}})
    card = world.card(doc)
    assert 'name="type_id"' in card and 'name="pn"' in card
    assert "აირჩიე, რა დოკუმენტია" in world.post(f"/doc/{doc}/upload-check", pn=PN).text
    assert "11 ციფრისგან" in world.post(f"/doc/{doc}/upload-check", pn="123", type_id="contract").text
    assert "ვერ მოიძებნა" in world.post(f"/doc/{doc}/upload-check", pn="01001000009", type_id="contract").text
    check = world.post(f"/doc/{doc}/upload-check", pn="010 010 00001", type_id="contract").text
    assert "ნინო ბერიძე" in check and "სახელი არ ემთხვევა" in check and "გიორგი კაპანაძე" in check
    assert world.repo.mhr_get(doc) is None and world.repo.get_document(doc)["type_id"] == "unknown"   # ჯერ არაფერი შეცვლილა
    assert "ატვირთულია MHR-ზე — ნინო ბერიძე" in world.post(f"/doc/{doc}/manual-upload", pn=PN, type_id="contract", back="/review").text
    assert world.repo.mhr_get(doc)["status"] == "uploaded" and world.repo.get_document(doc)["type_id"] == "contract"
    assert world.repo.review_count() == 0


def test_wrongly_guessed_type_can_be_corrected_but_not_after_upload(world):
    doc = world.scan(["low_type_confidence"], type_id="id_card")
    assert '<option value="id_card" selected>' in world.card(doc)
    assert "err=" in world.ui.post(f"/doc/{doc}/manual-upload", data={"type_id": "no_such", "back": "/review"}, headers=H,
                                   follow_redirects=False).headers["location"]
    world.post(f"/doc/{doc}/manual-upload", type_id="contract", back="/review")
    assert world.repo.get_document(doc)["type_id"] == "contract"
    world.post(f"/doc/{doc}/manual-upload", type_id="vacation", back="/review")
    assert world.repo.get_document(doc)["type_id"] == "contract"


def test_type_is_suggested_only_when_nothing_else_fits(world):
    def meta(*scores, confidence=0.45):
        return {"classification": {"confidence": confidence, "scores": [{"type_id": t, "score": s} for t, s in scores]}}
    assert world.problem(world.scan(["unknown_type"], meta=meta(("contract", 3), ("fine", 0)))).suggested_type == "contract"
    assert world.problem(world.scan(["unknown_type"], meta=meta(("contract", 3), ("fine", 2)))).suggested_type is None
    assert world.problem(world.scan(["unknown_type"], meta=meta(("contract", 3), confidence=0.2))).suggested_type is None


def test_mixed_file_is_split_without_reading_the_pages_again(world):
    doc = world.scan(["multiple_employees"], pages=3, type_id="fine", personal_number=None)
    row = world.repo.get_document(doc)
    assert f'action="/doc/{doc}/redo/split"' in world.card(doc)
    assert "ფაილი იყოფა" in world.post(f"/doc/{doc}/redo/split", back="/review").text
    job = world.repo.one("SELECT * FROM jobs WHERE source_id=? AND status='queued'", (row["source_id"],))
    assert job["mode"] == "batch_pdf" and job["reprocess_of"] == row["job_id"]
    assert sorted(world.repo.load_page_texts(job["id"])) == [0, 1, 2]
    card = world.card(doc)
    assert world.kind(doc) == "working" and "<form" not in card
    assert "უკვე მუშავდება" in world.post(f"/doc/{doc}/redo/split", back="/review").text


def test_unread_scan_is_read_again_from_the_start(world):
    doc = world.scan(["unknown_type", "ocr_unreadable"], quality=0.0, personal_number=None)
    card = world.card(doc)
    assert "ვერც ერთი სიტყვა" in card and card.index("/redo/reread") < card.index("/upload-check")
    world.post(f"/doc/{doc}/redo/reread", back="/review")
    job = world.repo.one("SELECT * FROM jobs WHERE status='queued'")
    assert job["mode"] == "single_document_pdf" and world.repo.load_page_texts(job["id"]) == {}


def test_scan_with_an_uploaded_part_is_never_processed_again(world):
    """თავიდან დამუშავება მთელ სკანს ეხება: უკვე ატვირთული ნაწილი MHR-ზე მეორედ აიტვირთებოდა."""
    doc = world.scan(["mode_mismatch"], pages=2, type_id="contract")
    row = world.repo.get_document(doc)
    part = "doc_" + "e" * 32
    _pdf_doc(world.repo, world.tmp, part, row["source_id"], job_id=row["job_id"])
    world.uploaded(part)
    assert "/redo/" not in world.card(doc)
    for how in ("split", "reread"):
        assert "ნაწილი უკვე აიტვირთა" in world.post(f"/doc/{doc}/redo/{how}", back="/review").text
    assert world.repo.one("SELECT 1 FROM jobs WHERE status='queued'") is None


def test_missing_file_offers_only_removal(world):
    doc = world.scan(["low_type_confidence"], type_id="id_card", output_path=None)
    card = world.card(doc)
    assert "/delete" in card and "/upload-check" not in card and "/redo/" not in card


def test_back_address_stays_inside_the_program():
    assert _safe_back("/review", "/x") == "/review"
    for bad in (None, "", "http://evil.example", "//evil.example", "/\\evil.example"):
        assert _safe_back(bad, "/x") == "/x"
