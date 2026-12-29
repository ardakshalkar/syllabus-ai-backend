"""A check of a file that has not changed takes the earlier result instead of asking the AI again
(services.checks.reusable_run); an administrator can make the AI run anyway (`force`)."""

import uuid

import sqlalchemy as sa

from app.db import pg
from app.documents import AssessmentResultDoc
from app.enums import Role, RunStatus
from app.library.config import LibraryConfig
from app.models import AssessmentRun, SyllabusVersion
from app.services import checks, drive_catalog, library_recheck, users
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload
from tests.test_drive_catalog import _drive_syllabi, _link, _school_folder, _touch


def _count_ai_calls(monkeypatch) -> list[int]:
    calls: list[int] = []
    evaluate = checks.pipeline.evaluate

    async def counted(*args, **kwargs):
        calls.append(1)
        return await evaluate(*args, **kwargs)

    monkeypatch.setattr(checks.pipeline, "evaluate", counted)
    return calls


async def _root(client_for):
    async with pg.session_scope() as session:
        await users.add_user(session, "root@narxoz.kz", Role.admin, name="Root")
    return client_for(type("U", (), {"email": "root@narxoz.kz"})())


FILE = sample_syllabus("ai", with_issues=True)  # one file: a .docx saved again has new timestamps


async def _uploaded(ref, client_for) -> tuple[dict, dict]:
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    uploaded = await upload(lead, syllabus["id"], FILE)
    return syllabus, uploaded["version"]


async def _results(run_id: str) -> list:
    doc = await AssessmentResultDoc.find_one(AssessmentResultDoc.run_id == uuid.UUID(run_id))
    assert doc is not None
    return [(r.criterion_id, r.status) for r in doc.results]


async def test_checking_an_unchanged_file_again_takes_the_earlier_result(ref, client_for, monkeypatch):
    syllabus, version = await _uploaded(ref, client_for)  # the upload is checked at once
    lead = client_for(ref["users"]["shalkar"])
    first = (await lead.get(f"/versions/{version['id']}/runs")).json()[0]
    calls = _count_ai_calls(monkeypatch)

    again = await lead.post(f"/versions/{version['id']}/runs")

    assert again.status_code == 201, again.text
    run = again.json()
    assert calls == []  # the AI was not asked
    assert run["status"] == RunStatus.completed and run["reused_from_id"] == first["id"]
    assert await _results(run["id"]) == await _results(first["id"])
    detail = (await lead.get(f"/syllabi/{syllabus['id']}")).json()
    assert detail["issues"] > 0  # the counts are the earlier check's


async def _course_program(ref) -> uuid.UUID:
    from app.models import CourseProgram, LinkSource, Program, ProgramOutcome

    async with pg.session_scope() as session:
        program = Program(
            slug="6b06199",
            code="6B06199",
            name="Program 6B06199",
            school_id=ref["schools"]["digital"].id,
            degree_level="Bachelor",
            outcomes=[ProgramOutcome(number=1, text={"en": "Builds models."})],
            disciplines=[],
        )
        session.add(program)
        await session.flush()
        session.add(
            CourseProgram(course_id=ref["courses"]["ai"].id, program_id=program.id, source=LinkSource.manual)
        )
        return program.id


async def test_changed_program_outcomes_send_the_same_file_to_the_ai_again(ref, client_for, monkeypatch):
    from app.models import Program

    program_id = await _course_program(ref)
    _, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    calls = _count_ai_calls(monkeypatch)
    assert (await lead.post(f"/versions/{version['id']}/runs")).json()["reused_from_id"]  # nothing changed

    async with pg.session_scope() as session:  # an outcome corrected on the program page
        program = await session.get(Program, program_id)
        program.outcomes[0].text = {"en": "Builds and evaluates models."}
    fresh = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert fresh["reused_from_id"] is None and calls == [1]
    again = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert again["reused_from_id"] == fresh["id"] and calls == [1]


async def test_a_check_from_before_fingerprints_is_reused_unless_the_outcomes_now_come_from_a_passport(
    ref, client_for, monkeypatch
):
    from app.models import Program

    program_id = await _course_program(ref)
    _, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    async with pg.session_scope() as session:
        await session.execute(sa.update(AssessmentRun).values(program_fingerprint=None))
    calls = _count_ai_calls(monkeypatch)
    assert (await lead.post(f"/versions/{version['id']}/runs")).json()["reused_from_id"]

    async with pg.session_scope() as session:
        await session.execute(sa.update(AssessmentRun).values(program_fingerprint=None))
        (await session.get(Program, program_id)).outcomes_source = "passport"
    assert (await lead.post(f"/versions/{version['id']}/runs")).json()["reused_from_id"] is None
    assert calls == [1]


async def test_a_new_upload_of_the_same_file_takes_the_earlier_result(ref, client_for, monkeypatch):
    syllabus, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    calls = _count_ai_calls(monkeypatch)

    same = await upload(lead, syllabus["id"], FILE)
    changed = await upload(lead, syllabus["id"], sample_syllabus("ai", with_issues=False))

    reused = (await lead.get(f"/versions/{same['version']['id']}/runs")).json()[0]
    first = (await lead.get(f"/versions/{version['id']}/runs")).json()[0]
    assert reused["reused_from_id"] == first["id"]
    assert (await lead.get(f"/versions/{changed['version']['id']}/runs")).json()[0]["reused_from_id"] is None
    assert len(calls) == 1  # only the changed file went to the AI
    review = await lead.get(f"/versions/{same['version']['id']}/runs/latest")
    assert review.status_code == 200 and review.json()["results"]


async def test_a_new_drive_revision_with_the_same_bytes_is_not_sent_to_the_ai(ref, client_for, monkeypatch):
    admin = client_for(ref["users"]["admin.digital"])
    # The test Schools take uploads until switched; this one collects from Drive.
    await admin.put(f"/schools/{ref['schools']['digital'].id}/intake-mode", json={"intake_mode": "drive"})
    root = _school_folder()
    await drive_catalog.sync_folder(await _link(ref, root))
    syllabus, _ = (await _drive_syllabi())[0]
    version = (await admin.get(f"/syllabi/{syllabus.id}/versions")).json()[0]
    assert (await admin.post(f"/versions/{version['id']}/runs")).status_code == 201
    from app.config import get_settings

    path = get_settings().drive_stub_root / root / "Алгоритмизация и программирование" / "Силлабус RU.docx"
    _touch(path, 120)  # saved again in Drive, nothing changed
    calls = _count_ai_calls(monkeypatch)

    # The check follows the file to its newest revision in Drive (drive_catalog.follow_drive), finds the same bytes.
    run = (await admin.post(f"/versions/{version['id']}/runs")).json()

    versions = (await admin.get(f"/syllabi/{syllabus.id}/versions")).json()
    newest = max(versions, key=lambda v: v["version"])
    assert newest["version"] == 2 and run["version_id"] == newest["id"] and calls == []
    assert run["status"] == RunStatus.completed and run["reused_from_id"] is not None
    async with pg.session_scope() as session:
        hashes = set(
            await session.scalars(
                sa.select(SyllabusVersion.sha256).where(SyllabusVersion.syllabus_id == syllabus.id)
            )
        )
    assert len(hashes) == 1 and None not in hashes  # learned when the files were read


async def test_the_administrator_can_make_the_ai_check_an_unchanged_file(ref, client_for, monkeypatch):
    syllabus, version = await _uploaded(ref, client_for)
    root = await _root(client_for)
    calls = _count_ai_calls(monkeypatch)

    forced = await root.post(f"/versions/{version['id']}/runs", params={"force": True})

    assert forced.status_code == 201, forced.text
    assert forced.json()["reused_from_id"] is None and forced.json()["force"] is True
    assert len(calls) == 1
    for name in ("shalkar", "provost", "admin.digital"):
        refused = await client_for(ref["users"][name]).post(
            f"/versions/{version['id']}/runs", params={"force": True}
        )
        assert refused.status_code == 403, name


async def test_a_session_takes_unchanged_results_unless_forced(ref, client_for, monkeypatch):
    await _uploaded(ref, client_for)
    root = await _root(client_for)
    body = {"scope_type": "school", "scope_ref": str(ref["schools"]["digital"].id), "semester": "Fall 2026"}

    estimate = (await root.post("/sessions/estimate", json=body)).json()
    forced_estimate = (await root.post("/sessions/estimate", json={**body, "force": True})).json()
    assert estimate["unchanged"] == 1 and estimate["already_read"] == 0
    assert forced_estimate["unchanged"] == 0 and forced_estimate["already_read"] == 1
    provost = client_for(ref["users"]["provost"])
    assert (await provost.post("/sessions/estimate", json={**body, "force": True})).status_code == 403

    calls = _count_ai_calls(monkeypatch)
    plain = await root.post("/sessions", json={**body, "name": "Again"})
    assert plain.status_code == 201, plain.text
    assert calls == []
    forced = await root.post("/sessions", json={**body, "name": "Forced", "force": True})
    assert forced.status_code == 201 and forced.json()["force"] is True
    assert len(calls) == 1
    async with pg.session_scope() as session:
        runs = (await session.scalars(sa.select(AssessmentRun).order_by(AssessmentRun.created_at))).all()
    assert [r.reused_from_id is not None for r in runs] == [False, True, False]


def _library_answers(monkeypatch, *statuses: str) -> list[int]:
    """The library's answer for one core title per status. Returns the lookups made."""
    lookups: list[int] = []

    async def answer(content):
        lookups.append(1)
        # Lines of the syllabus itself: evidence that is not in it is refused, as for any criterion.
        titles = [line for line in content.raw_text.splitlines() if len(line) > 30]
        return checks.library.LibraryReport(
            provider="megapro_opac",
            references=[
                checks.library.ReferenceResult(
                    text=titles[i], kind="core", status=s, copies=3 if s == "held" else None
                )
                for i, s in enumerate(statuses)
            ],
        )

    monkeypatch.setattr(checks, "literature_in_library", answer)
    monkeypatch.setattr(library_recheck, "get_library_config", lambda: LibraryConfig(provider="megapro_opac"))
    return lookups


async def _library_status(run_id: str) -> str:
    doc = await AssessmentResultDoc.find_one(AssessmentResultDoc.run_id == uuid.UUID(run_id))
    assert doc is not None
    [found] = [r for r in doc.results if r.required_context == checks.library.CONTEXT]
    return found.status


async def test_a_failed_library_lookup_is_retried_without_asking_the_ai(ref, client_for, monkeypatch):
    from app.models import Criterion, CriterionOutcome

    _library_answers(monkeypatch, "error")
    syllabus, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    first = (await lead.get(f"/versions/{version['id']}/runs")).json()[0]
    issues = (await lead.get(f"/syllabi/{syllabus['id']}")).json()["issues"]
    assert await _library_status(first["id"]) == "Cannot verify"

    async def no_ai(*args, **kwargs):
        raise AssertionError("the AI was asked")

    monkeypatch.setattr(checks.pipeline, "evaluate_principle", no_ai)
    monkeypatch.setattr(checks.pipeline, "explain_principle", no_ai)

    still_down = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert still_down["reused_from_id"] == first["id"]
    assert await _results(still_down["id"]) == await _results(first["id"])

    _library_answers(monkeypatch, "not_found")
    back = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert back["status"] == RunStatus.completed and back["reused_from_id"] == still_down["id"]
    assert await _library_status(back["id"]) == "Not compliant"
    assert await _library_status(first["id"]) == "Cannot verify"  # the earlier check is left as it was
    others = [r for r in await _results(first["id"]) if r not in await _results(back["id"])]
    assert len(others) == 1  # only the library criterion changed
    assert (await lead.get(f"/syllabi/{syllabus['id']}")).json()["issues"] == issues + 1
    async with pg.session_scope() as session:
        stored = await session.scalar(
            sa.select(CriterionOutcome.status)
            .join(Criterion, Criterion.id == CriterionOutcome.criterion_id)
            .where(
                CriterionOutcome.run_id == uuid.UUID(back["id"]),
                Criterion.required_context == checks.library.CONTEXT,
            )
        )
    assert stored == "Not compliant"

    lookups = _library_answers(monkeypatch, "held")
    again = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert (
        lookups == [] and await _library_status(again["id"]) == "Not compliant"
    )  # answered: not asked again


async def test_a_partly_finished_lookup_is_replaced_only_by_a_finished_one(ref, client_for, monkeypatch):
    _library_answers(monkeypatch, "held", "error")
    _, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])

    _library_answers(monkeypatch, "not_found", "error")
    worse = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert await _library_status(worse["id"]) == "Compliant"

    _library_answers(monkeypatch, "held", "not_found")
    done = (await lead.post(f"/versions/{version['id']}/runs")).json()
    assert await _library_status(done["id"]) == "Partially compliant"


def _no_ai(monkeypatch) -> None:
    async def asked(*args, **kwargs):
        raise AssertionError("the AI was asked")

    monkeypatch.setattr(checks.pipeline, "evaluate_principle", asked)
    monkeypatch.setattr(checks.pipeline, "explain_principle", asked)
    monkeypatch.setattr(checks.translations, "translate_results", asked)


async def test_recheck_library_replaces_only_the_library_finding(ref, client_for, monkeypatch):
    from app.models import Criterion, CriterionOutcome

    _library_answers(monkeypatch, "held")
    syllabus, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    [run] = (await lead.get(f"/versions/{version['id']}/runs")).json()
    before = await _results(run["id"])
    issues = (await lead.get(f"/syllabi/{syllabus['id']}")).json()["issues"]
    _no_ai(monkeypatch)

    assert (await library_recheck.recheck()).counts == {"unchanged": 1}

    _library_answers(monkeypatch, "not_found")
    assert (await library_recheck.recheck(semester="Spring 1999")).counts == {}
    lines: list[str] = []
    dry = await library_recheck.recheck(dry_run=True, say=lines.append)
    assert dry.counts == {"status changed": 1} and "Compliant -> Not compliant" in lines[0]
    assert await _results(run["id"]) == before

    assert (await library_recheck.recheck()).counts == {"status changed": 1}
    assert len((await lead.get(f"/versions/{version['id']}/runs")).json()) == 1  # no new check
    after = await _results(run["id"])
    assert len([r for r in after if r not in before]) == 1
    assert await _library_status(run["id"]) == "Not compliant"
    doc = await AssessmentResultDoc.find_one(AssessmentResultDoc.run_id == uuid.UUID(run["id"]))
    [found] = [r for r in doc.results if r.required_context == checks.library.CONTEXT]
    assert "Не найдено" in found.translations["ru"].explanation
    assert "Табылмады" in found.translations["kk"].explanation
    assert (await lead.get(f"/syllabi/{syllabus['id']}")).json()["issues"] == issues + 1
    async with pg.session_scope() as session:
        stored = await session.scalar(
            sa.select(CriterionOutcome.status)
            .join(Criterion, Criterion.id == CriterionOutcome.criterion_id)
            .where(
                CriterionOutcome.run_id == uuid.UUID(run["id"]),
                Criterion.required_context == checks.library.CONTEXT,
            )
        )
        assert (await session.get(SyllabusVersion, uuid.UUID(version["id"]))).issue_count == issues + 1
    assert stored == "Not compliant"
    assert (await library_recheck.recheck()).counts == {"unchanged": 1}  # safe to run again


async def test_recheck_library_keeps_the_answer_when_the_library_is_down(ref, client_for, monkeypatch):
    _library_answers(monkeypatch, "held")
    _, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    [run] = (await lead.get(f"/versions/{version['id']}/runs")).json()
    _no_ai(monkeypatch)
    monkeypatch.setattr(library_recheck, "_GIVE_UP_AFTER", 1)

    _library_answers(monkeypatch, "error")
    report = await library_recheck.recheck()
    assert report.stopped and report.counts == {"library did not answer": 1}
    assert await _library_status(run["id"]) == "Compliant"


async def test_recheck_library_leaves_a_syllabus_being_checked_again(ref, client_for, monkeypatch):
    from app.enums import Trigger

    _library_answers(monkeypatch, "held")
    _, version = await _uploaded(ref, client_for)
    lead = client_for(ref["users"]["shalkar"])
    [run] = (await lead.get(f"/versions/{version['id']}/runs")).json()
    async with pg.session_scope() as session:
        row = await session.get(SyllabusVersion, uuid.UUID(version["id"]))
        await checks.create_run(session, row, trigger=Trigger.professor_manual)

    _library_answers(monkeypatch, "not_found")
    assert (await library_recheck.recheck()).counts == {"checked again meanwhile": 1}
    assert await _library_status(run["id"]) == "Compliant"
