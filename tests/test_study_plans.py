"""Learning plans: reading a syllabus header, matching a plan course, importing, editing and who may do what."""

import uuid

import sqlalchemy as sa

from app.db import pg
from app.documents import ExtractedDocument
from app.models import PlanStatus, Program, StudyPlan
from app.services import study_plans as sp
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload

HEADER = """Syllabus

| Educational programme | Course code and full title | Semester / Year | Credits | Contact hours |
| :--- | :--- | :--- | :--- | :--- |
| 6B04203 Jurisprudence | PredP 3231-Business law | Fall / 2026 | 5 | 45 |
"""


def _course(code, title, credits=5, year=3, term=1, **extra):
    return {
        "code": code,
        "title": title,
        "names": {"en": title, **extra.pop("names", {})},
        "credits": credits,
        "year": year,
        "term": term,
        **extra,
    }


def _export(program_code="6B06106", **plan):
    return {
        "plans": [
            {
                "program_code": program_code,
                "program_name": "Test program",
                "intake_year": 2024,
                "variant": None,
                "total_credits": 240,
                "platonus_curriculum_id": 1001,
                "source_file": "plan.json",
                "courses": [
                    _course(
                        "PredP 3231",
                        "Business law",
                        names={"ru": "Предпринимательское право"},
                        platonus_codes=["PP 3231"],
                    ),
                    _course("AdmP 2214", "Administrative law", year=2),
                ],
                **plan,
            }
        ]
    }


def test_header_gives_code_title_credits_and_programme():
    header = sp.syllabus_header(HEADER)
    assert (header.code, header.title, header.credits) == ("PredP3231", "Business law", 5.0)
    assert header.program_codes == ["6B04203"]
    assert sp.syllabus_header("No table here") is None


def test_header_in_russian_with_a_language_tag():
    text = (
        "| Образовательная программа | Шифр и название дисциплины | Семестр | Кредиты |\n"
        "| --- | --- | --- | --- |\n"
        "| «6В04203» Юриспруденция | **KAZ-1 (2)** AdmP2214 Административное право | осень | 5 |\n"
    )
    header = sp.syllabus_header(text)
    assert header.title == "Административное право" and header.code == "AdmP2214"
    assert header.program_codes == ["6B04203"]  # the Cyrillic В is read as Latin B


async def _load(session, data):
    report = await sp.import_export(session, data)
    await session.flush()
    return report


async def test_match_by_code_then_title_then_close_title(ref):
    async with pg.session_scope() as session:
        await _load(session, _export())
    async with pg.session_scope() as session:
        index = await sp.PlanIndex.load(session)
    by_code = index.match(code="pred p-3231", title="something else", credits=5)
    assert [m.how for m in by_code] == ["code"] and by_code[0].credits_agree is True
    assert index.match(code="PP 3231")[0].how == "code"  # a Platonus code counts too
    assert index.match(title="Предпринимательское право")[0].how == "title"
    assert index.match(title="Administrativ law")[0].how == "close title"
    assert index.match(title="Business law", credits=4)[0].credits_agree is False
    assert index.match(title="Philosophy") == []


async def test_import_is_idempotent_and_keeps_manual_edits(ref, client_for):
    data = _export()
    async with pg.session_scope() as session:
        assert (await _load(session, data))["created"] == 1
    async with pg.session_scope() as session:
        again = await _load(session, data)
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 1)

    data["plans"][0]["courses"].append(_course("ER 3233", "Energy law"))
    async with pg.session_scope() as session:
        assert (await _load(session, data))["updated"] == 1

    provost = client_for(ref["users"]["provost"])
    plan = (await provost.get("/study-plans")).json()[0]
    assert plan["course_count"] == 3 and plan["version"] == 2 and plan["status"] == "active"
    patched = await provost.patch(f"/study-plans/{plan['id']}", json={"note": "checked by the School"})
    assert patched.status_code == 200 and patched.json()["edited"] is True

    data["plans"][0]["courses"].append(_course("X 1", "Another"))
    async with pg.session_scope() as session:
        report = await _load(session, data)
    assert report["skipped_edited"] == ["6B06106 2024"] and report["updated"] == 0
    events = (await provost.get(f"/study-plans/{plan['id']}/events")).json()
    assert [e["action"] for e in events][:2] == ["edit", "import"]


async def test_import_endpoint_needs_the_provost_office_and_can_dry_run(ref, client_for):
    body = _export()
    school_admin = client_for(ref["users"]["admin.digital"])
    assert (await school_admin.post("/study-plans/import", json=body)).status_code == 403
    provost = client_for(ref["users"]["provost"])
    dry = await provost.post("/study-plans/import?dry_run=true", json=body)
    assert dry.json()["created"] == 1 and dry.json()["dry_run"] is True
    assert (await provost.get("/study-plans")).json() == []
    assert (await provost.post("/study-plans/import", json=body)).json()["created"] == 1
    assert (await provost.post("/study-plans/import", json={"nope": 1})).status_code == 422


async def _program(ref, code, school):
    async with pg.session_scope() as session:
        session.add(
            Program(
                slug=code.lower(),
                code=code,
                name=f"Program {code}",
                school_id=ref["schools"][school].id,
                degree_level="Bachelor",
                titles={"en": f"Program {code}"},
            )
        )


async def test_drafts_wait_for_a_school_administrator_and_schools_stay_apart(ref, client_for):
    await _program(ref, "6B06106", "digital")
    await _program(ref, "6B04103", "economics")
    admin = client_for(ref["users"]["admin.digital"])
    body = {
        "program_code": "6В06106",
        "intake_year": 2025,
        "courses": [{"code": "AI 2201", "title": "Machine learning", "credits": 5, "year": 2, "term": 1}],
    }

    created = await admin.post("/study-plans", json=body)  # the Cyrillic В is accepted
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["status"] == "draft" and plan["program_code"] == "6B06106" and plan["can_edit"] is True

    async with pg.session_scope() as session:
        assert not (await sp.PlanIndex.load(session)).match(
            title="Machine learning"
        )  # a draft is not matched
    assert (await admin.post(f"/study-plans/{plan['id']}/activate")).json()["status"] == "active"
    async with pg.session_scope() as session:
        assert (await sp.PlanIndex.load(session)).match(title="Machine learning")
    assert (
        await admin.delete(f"/study-plans/{plan['id']}")
    ).status_code == 409  # archive an active plan instead

    other = await admin.post("/study-plans", json={**body, "program_code": "6B04103"})
    assert other.status_code == 403  # another School's program
    professor = client_for(ref["users"]["shalkar"])
    assert (await professor.get(f"/study-plans/{plan['id']}")).json()["can_edit"] is False
    assert (await professor.patch(f"/study-plans/{plan['id']}", json={"note": "x"})).status_code == 403
    assert (await professor.post("/study-plans", json=body)).status_code == 403
    advisor_only = await admin.post("/study-plans", json={**body, "source": "advisor"})
    assert advisor_only.status_code == 422


async def test_kok_reads_plans_but_cannot_change_them(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    new = {"program_code": "6B06106", "intake_year": 2025, "courses": [_course("A 1", "Algebra")]}
    active = (await provost.post("/study-plans", json=new)).json()
    draft = (await provost.post("/study-plans", json={**new, "status": "draft"})).json()
    assert active["can_edit"] is True

    kok = client_for(ref["users"]["kok"])
    assert [p["can_edit"] for p in (await kok.get("/study-plans")).json()] == [False, False]
    url = f"/study-plans/{active['id']}"
    assert (await kok.get(url)).json()["can_edit"] is False
    assert (await kok.get(f"{url}/events")).status_code == 200
    refused = [
        await kok.post("/study-plans", json=new),
        await kok.post("/study-plans/import", json=_export()),
        await kok.post("/study-plans/import?dry_run=true", json=_export()),
        await kok.patch(url, json={"note": "x"}),
        await kok.put(f"{url}/courses", json=[]),
        await kok.post(f"{url}/archive"),
        await kok.post(f"/study-plans/{draft['id']}/activate"),
        await kok.delete(f"/study-plans/{draft['id']}"),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert (await provost.get(url)).json() == active  # nothing changed
    assert len((await provost.get("/study-plans")).json()) == 2


async def test_a_missing_program_name_comes_from_the_other_plans_or_the_catalog(ref, client_for):
    await _program(ref, "6B05201", "economics")
    plans = []
    for n, (code, name) in enumerate(
        [
            ("6B04203", "Jurisprudence"),
            ("6B04203", "6B04203"),
            ("6B04203", None),
            ("6B05201", None),
            ("6B09999", None),
        ]
    ):
        plans += _export(code, program_name=name, platonus_curriculum_id=2000 + n, intake_year=2020 + n)[
            "plans"
        ]
    provost = client_for(ref["users"]["provost"])
    await provost.post("/study-plans/import", json={"plans": plans})
    listed = (await provost.get("/study-plans")).json()
    assert sorted((p["program_code"], p["program_name"]) for p in listed if p["program_name"]) == [
        ("6B04203", "Jurisprudence"),
        ("6B04203", "Jurisprudence"),
        ("6B04203", "Jurisprudence"),
        ("6B05201", "Program 6B05201"),
    ]
    assert len((await provost.get("/study-plans?q=jurisprudence")).json()) == 3


def _copies():
    """One curriculum kept twice in Platonus, each copy knowing something the other does not."""
    first = _export(program_name="6B06106", platonus_curriculum_id=1)["plans"][0]
    second = _export(platonus_curriculum_id=2)["plans"][0]
    second["courses"].reverse()
    law = next(c for c in second["courses"] if c["title"] == "Business law")
    law["platonus_codes"], law["names"] = (
        ["BL 9"],
        {
            "en": "Business law",
            "kk": "Кәсіпкерлік құқық",
            "ru": "Бизнес-право",
        },
    )
    return first, second


async def test_copies_in_the_file_are_loaded_as_one_plan(ref):
    first, second = _copies()
    different = _export(platonus_curriculum_id=3)["plans"][0]  # the same program and year, other courses
    different["courses"][0]["title"] = "Tax law"
    data = {"plans": [first, second, different]}
    async with pg.session_scope() as session:
        report = await _load(session, data)
    assert (report["created"], report["combined"], report["archived_copies"]) == (2, 1, [])
    async with pg.session_scope() as session:
        again = await _load(session, data)
        plans = list((await session.scalars(sa.select(StudyPlan))).unique())
        index = await sp.PlanIndex.load(session)
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 2)
    assert sorted(p.external_key for p in plans) == ["platonus:1", "platonus:3"]
    kept = next(p for p in plans if p.external_key == "platonus:1")
    assert kept.program_name == "Test program" and len(kept.courses) == 2
    # The codes and names of both copies find the course.
    assert {m.plan.id for code in ("PP 3231", "BL 9") for m in index.match(code=code)} >= {kept.id}
    assert [m.plan.id for m in index.match(code="BL 9")] == [kept.id]
    for name in ("Кәсіпкерлік құқық", "Бизнес-право", "Предпринимательское право"):
        assert kept.id in {m.plan.id for m in index.match(title=name)}
    law = next(c for c in kept.courses if c.title == "Business law")
    assert law.names["ru"] == "Предпринимательское право" and law.names["ru-2"] == "Бизнес-право"


async def _load_apart(first, second):
    """As imports before copies were combined left them: two active plans."""
    async with pg.session_scope() as session:
        await _load(session, {"plans": [first]})
    async with pg.session_scope() as session:
        await _load(session, {"plans": [second]})


async def _statuses():
    async with pg.session_scope() as session:
        rows = await session.execute(sa.select(StudyPlan.external_key, StudyPlan.status))
        return {k: s.value for k, s in rows.tuples()}


async def test_copies_loaded_earlier_are_archived_and_come_back_when_they_differ(ref, client_for):
    first, second = _copies()
    await _load_apart(first, second)
    provost = client_for(ref["users"]["provost"])
    data = {"plans": [first, second]}
    dry = (await provost.post("/study-plans/import?dry_run=true", json=data)).json()
    assert dry["archived_copies"] == ["6B06106 2024"] and dry["created"] == 0
    assert await _statuses() == {"platonus:1": "active", "platonus:2": "active"}
    done = (await provost.post("/study-plans/import", json=data)).json()
    assert done["archived_copies"] == ["6B06106 2024"] and done["updated"] == 1  # it took the copy's codes
    assert await _statuses() == {"platonus:1": "active", "platonus:2": "archived"}
    again = (await provost.post("/study-plans/import", json=data)).json()
    assert (again["archived_copies"], again["updated"], again["unchanged"]) == ([], 0, 1)

    second["courses"].append(_course("ER 3233", "Energy law"))
    assert (await provost.post("/study-plans/import", json=data)).json()["updated"] >= 1
    assert await _statuses() == {"platonus:1": "active", "platonus:2": "active"}


async def test_the_copy_a_person_corrected_is_the_one_kept(ref, client_for):
    first, second = _copies()
    await _load_apart(first, second)
    provost = client_for(ref["users"]["provost"])
    async with pg.session_scope() as session:
        corrected = await session.scalar(
            sa.select(StudyPlan.id).where(StudyPlan.external_key == "platonus:2")
        )
    await provost.patch(f"/study-plans/{corrected}", json={"note": "checked"})
    report = (await provost.post("/study-plans/import", json={"plans": [first, second]})).json()
    assert report["archived_copies"] == ["6B06106 2024"] and report["skipped_edited"] == ["6B06106 2024"]
    assert await _statuses() == {"platonus:1": "archived", "platonus:2": "active"}


async def test_a_second_active_plan_of_a_year_needs_a_variant(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    body = {
        "program_code": "6B06106",
        "intake_year": 2025,
        "status": "active",
        "courses": [_course("A 1", "A")],
    }

    async def add(**extra):
        return await provost.post("/study-plans", json={**body, **extra})

    first = (await add()).json()
    assert (await add()).status_code == 409
    assert (await add(intake_year=2026)).status_code == 201
    exchange = await add(variant="Exchange")
    assert exchange.status_code == 201
    assert (await add(variant=" exchange ")).status_code == 409
    url = f"/study-plans/{exchange.json()['id']}"
    assert (await provost.patch(url, json={"variant": None})).status_code == 409
    assert (await provost.get(url)).json()["variant"] == "Exchange"
    assert (await provost.patch(url, json={"variant": "Exchange", "note": "x"})).status_code == 200

    draft = await add(status="draft")  # a proposal may stand beside the plan it is to replace
    assert draft.status_code == 201
    activate = f"/study-plans/{draft.json()['id']}/activate"
    assert (await provost.post(activate)).status_code == 409
    assert (await provost.post(f"/study-plans/{first['id']}/archive")).status_code == 200
    assert (await provost.post(activate)).status_code == 409  # "Exchange" is still there
    assert (await provost.post(f"{url}/archive")).status_code == 200
    assert (await provost.post(activate)).status_code == 200


async def test_search_puts_programs_first_and_names_the_course_that_matched(ref, client_for):
    finance = _export("6B04103", program_name="Finance", platonus_curriculum_id=1)["plans"]
    finance[0]["courses"].append(
        _course("Mar 2201", "Principles of Marketing", names={"ru": "Основы маркетинга"})
    )
    marketing = _export("6B04199", program_name="Marketing", platonus_curriculum_id=2)["plans"]
    provost = client_for(ref["users"]["provost"])
    await provost.post("/study-plans/import", json={"plans": finance + marketing})
    found = (await provost.get("/study-plans?q=marketing")).json()
    assert [(p["program_name"], p["matched_courses"]) for p in found] == [
        ("Marketing", []),
        ("Finance", ["Principles of Marketing"]),
    ]
    assert [p["program_name"] for p in (await provost.get("/study-plans?q=маркетинг")).json()] == ["Finance"]


async def test_editing_courses_and_filtering(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    await provost.post("/study-plans/import", json=_export())
    plan = (await provost.get("/study-plans")).json()[0]
    saved = await provost.put(
        f"/study-plans/{plan['id']}/courses",
        json=[{"code": "NEW 1101", "title": "Legal writing", "credits": 3, "year": 1, "term": 2}],
    )
    assert [c["title"] for c in saved.json()["courses"]] == ["Legal writing"]
    many = [
        f"ENL {n}" for n in range(1000, 1119)
    ]  # a language elective slot maps to about 120 Platonus subjects
    wide = await provost.put(
        f"/study-plans/{plan['id']}/courses",
        json=[{"code": "IYa 1101", "title": "Foreign language", "platonus_codes": many}],
    )
    assert (
        wide.status_code == 200
        and len((await provost.get(f"/study-plans/{plan['id']}")).json()["courses"][0]["platonus_codes"])
        == 119
    )
    await provost.put(
        f"/study-plans/{plan['id']}/courses",
        json=[{"code": "NEW 1101", "title": "Legal writing", "credits": 3}],
    )
    assert (await provost.get("/study-plans?q=legal writing")).json()[0]["id"] == plan["id"]
    assert (await provost.get("/study-plans?q=no such course")).json() == []
    assert (await provost.get("/study-plans?intake_year=1999")).json() == []
    await provost.post(f"/study-plans/{plan['id']}/archive")
    assert (await provost.get("/study-plans?status=archived")).json()[0]["id"] == plan["id"]
    missing = await provost.get(f"/study-plans/{uuid.uuid4()}")
    assert missing.status_code == 404


async def test_a_course_is_matched_from_its_syllabus_header(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    await provost.post("/study-plans/import", json=_export())
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    uploaded = await upload(
        lead, syllabus["id"], sample_syllabus("Artificial Intelligence", with_issues=False)
    )
    version_id = uuid.UUID(uploaded["version"]["id"])
    doc = await ExtractedDocument.find_one(ExtractedDocument.version_id == version_id)
    doc.content.raw_text = HEADER
    await doc.save()

    result = (await provost.get(f"/courses/{ref['courses']['ai'].id}/plan-matches")).json()
    assert result["header_found"] and result["title"] == "Business law"
    assert result["declared_program_codes"] == ["6B04203"]
    [match] = result["matches"]
    assert match["program_code"] == "6B06106" and match["how"] == "code" and match["credits_agree"] is True

    assert (await lead.get(f"/courses/{ref['courses']['ai'].id}/plan-matches")).status_code == 403
    free = (await provost.post("/study-plans/match", json={"title": "Administrative law"})).json()
    assert free["matches"][0]["plan_course"]["code"] == "AdmP 2214"
    assert isinstance(PlanStatus.active.value, str) and StudyPlan.__tablename__ == "study_plans"
