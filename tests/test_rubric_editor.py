"""The rubric editor (/admin/rubric): only administrators; drafts stay hidden until activated for everyone."""

from app.db import pg
from app.enums import Role
from app.services import users
from app.services.rubric import load_rubric
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload

ROOT = "root@narxoz.kz"
TEXTS = {
    "problem": {"en": "No goal.", "ru": "Нет цели.", "kk": "Мақсат жоқ."},
    "fix": {"en": "Add one.", "ru": "Добавьте.", "kk": "Қосыңыз."},
}


async def _admin(client_for):
    async with pg.session_scope() as session:
        await users.add_user(session, ROOT, Role.admin, name="Root")
    return client_for(type("U", (), {"email": ROOT})())


def _edit(detail: dict) -> dict:
    """The draft as the editor sends it back."""
    return {
        "code": detail["code"],
        "title": detail["title"],
        "principles": [
            {
                "name": p["name"],
                "criteria": [
                    {
                        k: c[k]
                        for k in ("name", "kind", "rule", "required_context", "guidance", "critical", "texts")
                    }
                    for c in p["criteria"]
                ],
            }
            for p in detail["principles"]
        ],
    }


async def test_only_administrators_reach_the_editor(ref, client_for):
    root = await _admin(client_for)
    active = (await root.get("/rubric")).json()
    for name in ("provost", "kok", "admin.digital", "head.cs", "shalkar"):
        client = client_for(ref["users"][name])
        assert (await client.get("/admin/rubric/versions")).status_code == 403, name
        assert (await client.post("/admin/rubric/drafts", json={"code": "x"})).status_code == 403, name
        criterion = active["principles"][0]["criteria"][0]["id"]
        assert (
            await client.patch(f"/admin/rubric/criteria/{criterion}", json={"critical": True})
        ).status_code == 403
    assert (await root.get("/admin/rubric/versions")).status_code == 200


async def test_draft_edit_and_activate(ref, client_for):
    root = await _admin(client_for)
    lead = client_for(ref["users"]["shalkar"])
    active = (await root.get("/rubric")).json()
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    first = await upload(lead, syllabus["id"], sample_syllabus("Artificial Intelligence", with_issues=True))
    before = (await lead.get(f"/versions/{first['version']['id']}/runs/latest")).json()
    assert before["rubric_version"] == active["code"]

    assert (await root.post("/admin/rubric/drafts", json={"code": active["code"]})).status_code == 409
    created = await root.post("/admin/rubric/drafts", json={"code": "2099.1"})
    assert created.status_code == 201, created.text
    draft = created.json()
    assert draft["is_draft"] and not draft["is_active"] and draft["runs"] == 0
    assert draft["criteria"] == sum(len(p["criteria"]) for p in active["principles"])

    # Nobody but the editor sees a draft: not the rubric page, not the checks.
    assert (await lead.get("/rubric", params={"code": "2099.1"})).status_code == 404
    async with pg.session_scope() as session:
        assert (await load_rubric(session)).version.code == active["code"]

    # Remove the first criterion of principle 1 and add one at the end: criteria are numbered again, and the
    # texts move with their criterion.
    body = _edit(draft)
    removed = body["principles"][0]["criteria"].pop(0)
    second_name = body["principles"][0]["criteria"][0]["name"]
    body["principles"][0]["criteria"].append(
        {"name": "Has a goal", "kind": "ai", "guidance": "Look for it.", "critical": True, "texts": TEXTS}
    )
    saved = await root.put(f"/admin/rubric/versions/{draft['id']}", json=body)
    assert saved.status_code == 200, saved.text
    p1 = saved.json()["principles"][0]["criteria"]
    assert p1[0]["code"] == "1.1" and p1[0]["name"] == second_name
    assert p1[-1]["code"] == f"1.{len(p1)}" and p1[-1]["critical"] and p1[-1]["texts"] == TEXTS
    assert all(c["name"] != removed["name"] for c in p1)

    # What the YAML import refuses, the editor refuses too.
    bad = _edit(saved.json())
    bad["principles"][0]["criteria"][0].update(kind="deterministic", rule="no_such_rule")
    assert (await root.put(f"/admin/rubric/versions/{draft['id']}", json=bad)).status_code == 422
    bad = _edit(saved.json())
    bad["principles"][0]["criteria"][0].update(kind="external", required_context="Somewhere")
    assert (await root.put(f"/admin/rubric/versions/{draft['id']}", json=bad)).status_code == 422
    bad = _edit(saved.json())
    bad["principles"][0]["criteria"][0]["texts"] = {"problem": {"en": "Only English."}, "fix": {}}
    assert (await root.put(f"/admin/rubric/versions/{draft['id']}", json=bad)).status_code == 422

    activated = await root.post(f"/admin/rubric/versions/{draft['id']}/activate")
    assert activated.status_code == 200, activated.text
    assert activated.json()["is_active"] and not activated.json()["is_draft"]
    assert (await lead.get("/rubric")).json()["code"] == "2099.1"

    # New checks use it; the old check keeps the version it was made with.
    second = await upload(lead, syllabus["id"], sample_syllabus("Artificial Intelligence", with_issues=False))
    after = (await lead.get(f"/versions/{second['version']['id']}/runs/latest")).json()
    assert after["rubric_version"] == "2099.1"
    again = (await lead.get(f"/versions/{first['version']['id']}/runs/latest")).json()
    assert again["rubric_version"] == active["code"]

    # A version once used keeps its criteria; only the critical flag and texts change in place.
    used = _edit(activated.json())
    assert (await root.put(f"/admin/rubric/versions/{draft['id']}", json=used)).status_code == 409
    assert (await root.delete(f"/admin/rubric/versions/{draft['id']}")).status_code == 409
    criterion = activated.json()["principles"][0]["criteria"][0]
    patched = await root.patch(
        f"/admin/rubric/criteria/{criterion['id']}", json={"critical": True, "texts": TEXTS}
    )
    assert patched.status_code == 200, patched.text
    flagged = patched.json()["principles"][0]["criteria"][0]
    assert flagged["critical"] and flagged["texts"] == TEXTS

    # The earlier version can be activated again.
    back = await root.post(f"/admin/rubric/versions/{active['id']}/activate")
    assert back.status_code == 200 and (await lead.get("/rubric")).json()["code"] == active["code"]
    listed = {v["code"]: v for v in (await root.get("/admin/rubric/versions")).json()}
    assert listed["2099.1"]["runs"] >= 1 and not listed["2099.1"]["is_active"]


async def test_a_draft_can_be_thrown_away(ref, client_for):
    root = await _admin(client_for)
    draft = (await root.post("/admin/rubric/drafts", json={"code": "2099.2"})).json()
    assert (await root.delete(f"/admin/rubric/versions/{draft['id']}")).status_code == 204
    assert "2099.2" not in {v["code"] for v in (await root.get("/admin/rubric/versions")).json()}
