"""Admin commands: `python -m app.cli import-rubric rubric/2026.1.yaml`, `python -m app.cli seed`,
`python -m app.cli create-db`, `python -m app.cli drive-check`, `python -m app.cli drive-setup <shared folder id>`,
`python -m app.cli setup-schools`, `python -m app.cli add-test-users [--password]`,
`python -m app.cli set-password EMAIL`, `python -m app.cli bootstrap` (Schools, rubric and test users at once),
`python -m app.cli import-users users.csv`, `python -m app.cli import-programs [--dry-run] [--code 6B04103]`,
`python -m app.cli import-study-plans var/study_plans.json [--dry-run]`,
`python -m app.cli import-passports var/passports.json [--dry-run]`.
Re-find courses' programs in the active study plans: `python -m app.cli link-plans`.
Look literature up in the library again: `python -m app.cli recheck-library [--dry-run]`."""

import argparse
import asyncio
import getpass
import logging
import re
import sys
from pathlib import Path

import sqlalchemy as sa

from app.db import pg
from app.db.mongo import close_mongo, init_mongo
from app.enums import Role

RUBRIC = Path(__file__).resolve().parents[1] / "rubric" / "2026.1.yaml"
PROMPT = "\0prompt"  # `--password` given without a value


async def _import_rubric(path: Path, activate: bool) -> None:
    from app.services.rubric import import_rubric

    async with pg.session_scope() as session:
        rubric = await import_rubric(session, path, activate=activate)
        print(f"imported rubric {rubric.code} (active={rubric.is_active})")


async def _set_critical(path: Path) -> None:
    from app.services.checks import recount_severity
    from app.services.rubric import set_critical

    async with pg.session_scope() as session:
        flagged = await set_critical(session, path)
        recounted = await recount_severity(session)
        print(f"critical criteria: {', '.join(flagged) or 'none'}; recounted {recounted} syllabi")


async def _set_texts(path: Path) -> None:
    from app.services.rubric import set_texts

    async with pg.session_scope() as session:
        count = await set_texts(session, path)
        print(f"finding texts set for {count} criteria")


async def _translate_results(include_all: bool) -> None:
    from app.services.translations import translate_stored_results

    translated = await translate_stored_results(latest_only=not include_all)
    print(f"translated the results of {translated} check run(s)")


async def _seed() -> None:
    from seed.demo import run

    await run()


async def _drive_check(folder_ids: list[str], write: bool) -> bool:
    """Print the Google Drive check (same as the Schools & Drive screen); True when everything works."""
    from app.services.drive_admin import check

    r = await check(folder_ids or None, write)
    a = r["account"]
    print(f"drive         {r['provider']} (settings from {'the app' if r['source'] == 'app' else '.env'})")
    if not a["ok"]:
        print(f"FAIL credentials: {a['error']}")
        return False
    if r["provider"] == "google":
        print(f"credentials   {a['type']}")
        if a["email"]:
            print(f"account       {a['email']}  <- share the Drive folders with this email")
            print(f"project       {a['project_id']}")
    print(f"acting as     {a['acting_as']}")
    print(f"access        {'read-only' if r['read_only'] else 'read and write'}")
    if not r["folders"]:
        print("\nNo folder to check: pass --folder <id>, or set the shared folder on Schools & Drive")
    for f in r["folders"]:
        print(f"\nfolder {f['id']}")
        if f["error"]:
            print(f"  FAIL {f['error']}")
            continue
        print(f"  name        {f['name']}")
        print(f"  location    {f['location']}")
        print(f"  can upload  {'yes' if f['can_upload'] else 'no'}")
        sample = ": " + ", ".join(f["sample"]) if f["sample"] else ""
        print(f"  contents    {f['items']} items{sample}")
        for warning in f["warnings"]:
            print(f"  WARN {warning}")
        if f["write_test"]:
            ok = f["write_test"] == "ok"
            print(f"  write test  {'OK (a test file was uploaded and deleted)' if ok else f['write_test']}")
    return bool(r["ok"])


async def _setup_schools() -> None:

    from app.models import RubricVersion
    from app.services.demo_users import setup_schools
    from app.services.rubric import import_rubric

    async with pg.session_scope() as session:
        for name, created in await setup_schools(session):
            print(f"{'created ' if created else 'exists  '} {name}")
        active_rubric = await session.scalar(
            sa.select(RubricVersion.id).where(RubricVersion.is_active.is_(True)).limit(1)
        )
        if not active_rubric:
            first_rubric = await session.scalar(
                sa.select(RubricVersion)
                .where(RubricVersion.is_draft.is_(False))
                .order_by(RubricVersion.imported_at.desc())
                .limit(1)
            )
            if first_rubric:
                first_rubric.is_active = True
                print(f"activated rubric {first_rubric.code}")
            else:
                rubric = await import_rubric(session, RUBRIC)
                print(f"imported rubric {rubric.code}")


def _read_password(value: str | None) -> str | None:
    """--password VALUE, or --password alone: asked for (not echoed, not in the shell history)."""
    if value != PROMPT:
        return value
    first = getpass.getpass("password: ")
    if getpass.getpass("again: ") != first:
        raise SystemExit("error: the passwords differ")
    return first


async def _add_test_users(instructor: bool, password: str | None, allow_prod: bool) -> None:
    from app.services.demo_users import add_demo_users

    try:
        async with pg.session_scope() as session:
            report = await add_demo_users(
                session, instructor=instructor, password=password, allow_prod=allow_prod
            )
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(f"error: {exc}") from exc
    for email, roles in report.roles.items():
        new = " (new)" if email in report.created else ""
        how = "password set" if password else f"token stub:{email}"
        print(f"{email}{new}\n  {how}\n  " + "\n  ".join(roles or ["no scope found"]))
    if instructor:
        print(f"\nkarimova@ now co-teaches {report.courses_taught} more course(s)")
    if password:
        print("\nSign in with these emails and the password on the sign-in page.")
    else:
        print("\nPick these users in the frontend's user switcher (sidebar).")


async def _bootstrap(args: argparse.Namespace) -> None:
    """setup-schools + add-test-users in one go, for a new server. With --if-enabled (the migrate service runs it
    at every start) only when SEED_TEST_USERS=true; then TEST_USERS_PASSWORD is the password, and SEED_TEST_USERS
    itself is the deliberate choice --allow-prod stands for."""
    from app.config import get_settings

    s = get_settings()
    if args.if_enabled and not s.seed_test_users:
        print("bootstrap: SEED_TEST_USERS is not true, nothing to do")
        return
    password = _read_password(args.password) if args.password else (s.test_users_password or None)
    await _setup_schools()
    await _add_test_users(args.instructor, password, args.allow_prod or args.if_enabled)


async def _requeue_runs(include_sessions: bool) -> None:
    """Send Queued runs to the broker again, e.g. after Redis lost its queue (it keeps no data on restart).
    A run that is already queued or done ignores the extra message (checks.execute_run is idempotent)."""

    from app.enums import RunStatus
    from app.models import AssessmentRun
    from app.workers import dispatch

    async with pg.session_scope() as session:
        query = sa.select(AssessmentRun.id).where(AssessmentRun.status == RunStatus.queued)
        if not include_sessions:
            query = query.where(AssessmentRun.session_id.is_(None))
        run_ids = list(await session.scalars(query.order_by(AssessmentRun.created_at)))
    await dispatch.check_runs(run_ids)
    print(f"sent {len(run_ids)} queued check(s) to the workers again")


async def _drive_setup(args: argparse.Namespace) -> None:
    from app.services.drive_setup import setup_shared_folder
    from app.storage import drive_config

    config = await drive_config.refresh()
    if config.provider == "google" and not await _drive_check([args.root], False):
        raise SystemExit(1)
    report = await setup_shared_folder(
        args.root, args.semester, create=not args.no_create, dry_run=args.dry_run
    )
    print(f"\nSchool folders in {args.root} for {args.semester}:")
    for link in report.links:
        print(
            f"  {link.action:<13} {link.school}"
            + (f"  ->  {link.drive_folder_id}" if link.drive_folder_id else "")
        )
    if args.dry_run:
        print("\nDry run: nothing was created or saved.")
        return
    print(
        f"\nSchools & Drive: {report.folders_updated_in_db} folder(s) updated, "
        f"{report.folders_created_in_db} created."
    )
    if any(link.action == "missing" for link in report.links):
        why = "Drive is read-only" if config.read_only else "--no-create"
        print(
            f"Missing School folders were not created ({why}): create them in Drive or run again without it."
        )
    if config.default_folder_id != args.root:
        print(
            f"\nFor Schools without a folder: set {args.root} as the shared folder on Schools & Drive,"
            f" or DRIVE_DEFAULT_FOLDER_ID={args.root} in .env"
        )


async def _users(args: argparse.Namespace) -> None:
    from app.services import users

    async with pg.session_scope() as session:
        try:
            if args.command == "add-user":
                user, created = await users.add_user(
                    session,
                    args.email,
                    Role(args.role),
                    name=args.name or args.name_arg,
                    title=args.title,
                    school=args.school,
                    program=args.program,
                    password=_read_password(args.password),
                )
                print(f"{'created' if created else 'updated'} {user.email}")
            elif args.command == "set-password":
                password = None if args.remove else _read_password(args.password or PROMPT)
                user = await users.set_password(session, args.email, password)
                print(f"{'removed the password of' if args.remove else 'password set for'} {user.email}")
            elif args.command == "disable-user":
                user = await users.disable_user(session, args.email)
                print(f"disabled {user.email}: their sign-ins are refused from now on")
        except users.UserError as exc:
            raise SystemExit(f"error: {exc}") from exc
        for user, roles in await users.list_users(session):
            if args.command == "list-users" or user.email == args.email.strip().lower():
                state = "" if user.is_active else "  [disabled]"
                print(f"{user.email}{state}\n  " + ("\n  ".join(roles) or "no roles"))


async def _import_users(text: str) -> None:
    """CSV from a file, or `-` for stdin (scripts/import_users.sh pipes its list in). The shared password,
    if any, comes in IMPORT_USERS_PASSWORD: stdin carries the CSV, so it cannot be asked for here."""
    import os

    from app.services import users

    password = os.environ.get("IMPORT_USERS_PASSWORD") or None
    async with pg.session_scope() as session:
        try:
            report = await users.import_users(session, text, password)
        except ValueError as exc:  # a password shorter than passwords.MIN_LENGTH
            raise SystemExit(f"error: {exc}") from exc
        if report.errors:
            await session.rollback()
            raise SystemExit("nothing was imported, fix these lines first:\n  " + "\n  ".join(report.errors))
    for email in report.created:
        print(f"created  {email}")
    for email in report.updated:
        print(f"updated  {email}")
    how = "with the password" if password else "with Google (no password)"
    print(f"\n{len(report.created)} created, {len(report.updated)} updated; they sign in {how}.")


async def _create_db() -> None:
    """Create the database named in DATABASE_URL if it does not exist yet (the separate one for real data)."""
    import asyncpg
    from sqlalchemy.engine import make_url

    from app.config import get_settings

    url = make_url(get_settings().database_url)
    name = url.database or ""
    if not re.fullmatch(r"\w+", name):
        raise SystemExit(f"unexpected database name {name!r}")
    conn = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port or 5432, database="postgres"
    )
    try:
        if await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            print(f"database {name} exists")
        else:
            await conn.execute(f'CREATE DATABASE "{name}"')
            print(f"created database {name}")
    finally:
        await conn.close()


async def _import_passports(path: str, dry_run: bool) -> None:
    """Program passports from the bundle scripts/passports/read.py writes; importing again replaces them. The
    current edition's outcomes and goal go onto the program unless they were edited there by hand."""
    import json
    from pathlib import Path

    from app.services.passport_import import import_bundle

    data = json.loads(await asyncio.to_thread(Path(path).read_text, encoding="utf-8"))
    async with pg.session_scope() as session:
        report = await import_bundle(session, data)
        if dry_run:
            await session.rollback()
    for r in report:
        site = f"site disciplines matched {r['matched']}/{r['rows']}" if r["program"] else "not on the site"
        warn = "" if r["highest_marked"] <= r["outcomes"] else f"  <-- marks up to РО {r['highest_marked']}"
        print(
            f"{'new' if r['created'] else 'replaced'} {r['code']} {r['year']}: {r['outcomes']} outcomes, "
            f"{r['rows']} matrix rows, {site}{warn}"
            + (f"; program outcomes {r['program_outcomes']}" if r.get("program_outcomes") else "")
        )
    print(f"{'dry run, nothing saved: ' if dry_run else ''}{len(report)} passports")


async def _import_study_plans(path: str, dry_run: bool) -> None:
    """Learning plans from the PlatonusAIAdvisor export (scripts/export_study_plans.py); idempotent."""
    import json
    from pathlib import Path

    from app.services import study_plans as sp

    data = json.loads(await asyncio.to_thread(Path(path).read_text, encoding="utf-8"))
    async with pg.session_scope() as session:
        report = await sp.import_export(session, data, dry_run=dry_run)
        if dry_run:
            await session.rollback()
        else:
            listed = await sp.relink_courses(session)
            print(f"courses some study plan lists: {listed}")
    head = "dry run, nothing saved: would create" if dry_run else "created"
    print(
        f"{head} {report['created']}, {'would update' if dry_run else 'updated'} {report['updated']}, "
        f"unchanged {report['unchanged']}, copies combined into one plan {report['combined']}"
    )
    for label in report["archived_copies"]:
        print(f"  {'would archive' if dry_run else 'archived'} a copy: {label}")
    for label in report["skipped_edited"]:
        print(f"  left alone (edited by hand): {label}")


async def _import_programs(codes: list[str], dry_run: bool) -> None:
    """Educational programs with their learning outcomes and disciplines, from narxoz.edu.kz (idempotent)."""
    import httpx

    from app.services import program_import as pi

    wanted = {pi.normalize_code(c) for c in codes} or None
    headers = {"User-Agent": "syllabus-checker program import", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=30, headers=headers, follow_redirects=True) as client:
        site, failed = await pi.fetch_site_programs(client, wanted)
    print(f"read {len(site)} programs from narxoz.edu.kz")
    for slug, error in failed:
        print(f"  could not read {pi.page_url(slug)}: {error}")
    async with pg.session_scope() as session:
        report = await pi.import_programs(session, site)
        if dry_run:
            await session.rollback()
        else:
            from app.services import program_links

            matched = await program_links.link_by_name(session)
            print(f"courses matched to programs by name: {matched}")
    head = "dry run, nothing saved: would create" if dry_run else "created"
    print(
        f"{head} {len(report.created)}, update {len(report.updated)}"
        if dry_run
        else f"{head} {len(report.created)}, updated {len(report.updated)}"
    )
    print(f"  {report.outcomes} learning outcomes, {report.disciplines} disciplines")
    if report.outcomes_kept:
        print(f"  outcomes edited by hand, left as they are: {', '.join(report.outcomes_kept)}")
    if report.outcomes_from_passport:
        print(
            f"  outcomes and goal from the passport, left as they are: {len(report.outcomes_from_passport)}"
        )
    for code, school in report.school_inferred:
        print(f"  {code}: the site gives no School; filed under {school} (same field of study)")
    for code, reason in report.skipped:
        print(f"  skipped {code}: {reason}")
    if failed:
        raise SystemExit(1)


async def _link_authors(dry_run: bool) -> None:
    """Match every Drive syllabus to its professor's account from the lecturer row of its stored text."""
    from app.services import syllabus_authors

    counts = await syllabus_authors.link_all(dry_run)
    print(("dry run, nothing saved: " if dry_run else "") + f"{sum(counts.values())} Drive syllabi")
    for status, n in counts.most_common():
        print(f"  {status}: {n}")


async def _recheck_library(semester: str | None, limit: int | None, dry_run: bool) -> None:
    """Look the literature of the checked syllabi up in the library again; no AI is asked."""
    from app.services import library_recheck

    report = await library_recheck.recheck(
        semester=semester, limit=limit, dry_run=dry_run, say=lambda s: print(s, flush=True)
    )
    print(("dry run, nothing saved: " if dry_run else "") + f"{sum(report.counts.values())} syllabi")
    for outcome, n in report.counts.most_common():
        print(f"  {outcome}: {n}")
    if report.stopped:
        print("stopped: the library does not answer. Run this again later.")
        raise SystemExit(1)


async def _main(args: argparse.Namespace) -> None:
    await init_mongo()
    try:
        if args.command == "import-rubric":
            await _import_rubric(Path(args.path), not args.no_activate)
        elif args.command == "set-critical":
            await _set_critical(Path(args.path))
        elif args.command == "set-texts":
            await _set_texts(Path(args.path))
        elif args.command == "translate-results":
            await _translate_results(args.all)
        elif args.command == "seed":
            await _seed()
        elif args.command == "drive-setup":
            await _drive_setup(args)
        elif args.command == "requeue-runs":
            await _requeue_runs(args.all)
        elif args.command in ("add-user", "list-users", "disable-user", "set-password"):
            await _users(args)
        elif args.command == "setup-schools":
            await _setup_schools()
        elif args.command == "import-users":
            await _import_users(args.text)
        elif args.command == "bootstrap":
            await _bootstrap(args)
        elif args.command == "add-test-users":
            await _add_test_users(args.instructor, _read_password(args.password), args.allow_prod)
        elif args.command == "import-programs":
            await _import_programs(args.code, args.dry_run)
        elif args.command == "import-study-plans":
            await _import_study_plans(args.file, args.dry_run)
        elif args.command == "import-passports":
            await _import_passports(args.file, args.dry_run)
        elif args.command == "link-plans":
            from app.services import study_plans as sp

            async with pg.session_scope() as session:
                print(f"courses some study plan lists: {await sp.relink_courses(session)}")
        elif args.command == "link-authors":
            await _link_authors(args.dry_run)
        elif args.command == "recheck-library":
            await _recheck_library(args.semester, args.limit, args.dry_run)
        elif args.command == "drive-check":
            if not await _drive_check(args.folder, args.write):
                raise SystemExit(1)
    finally:
        await close_mongo()
        await pg.get_engine().dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    rubric = sub.add_parser("import-rubric", help="import a rubric YAML as a new version")
    rubric.add_argument("path")
    rubric.add_argument(
        "--no-activate", action="store_true", help="import without making it the active rubric"
    )
    critical = sub.add_parser(
        "set-critical",
        help="copy a rubric YAML's `critical` flags onto its imported version and recount syllabi's findings",
    )
    critical.add_argument("path")
    texts = sub.add_parser(
        "set-texts",
        help="copy a finding texts file (rubric/<code>.texts.yaml) onto its imported rubric version",
    )
    texts.add_argument("path")
    translate = sub.add_parser(
        "translate-results",
        help="translate stored check results that have no translations yet into the app's other languages",
    )
    translate.add_argument(
        "--all", action="store_true", help="every completed run, not only each syllabus version's latest"
    )
    sub.add_parser("seed", help="load the prototype demo data and run its checks")
    sub.add_parser("create-db", help="create the PostgreSQL database in DATABASE_URL if it is missing")
    setup = sub.add_parser(
        "drive-setup",
        help="use a shared Drive folder: link (and create) one subfolder per School as its upload folder",
    )
    setup.add_argument(
        "root", help="id of the shared folder (with DRIVE_PROVIDER=stub: its path under DRIVE_STUB_ROOT)"
    )
    setup.add_argument("--semester", required=True, help='upload folders of this semester, e.g. "Fall 2026"')
    setup.add_argument("--no-create", action="store_true", help="only link School folders that already exist")
    setup.add_argument("--dry-run", action="store_true", help="only show what would be linked or created")
    requeue = sub.add_parser(
        "requeue-runs",
        help="send Queued checks to the workers again (after Redis lost its queue); single checks only by default",
    )
    requeue.add_argument("--all", action="store_true", help="also the checks of sessions")
    sub.add_parser(
        "setup-schools",
        help="create the University's four Schools, and the rubric in a new database (idempotent)",
    )
    add_user = sub.add_parser(
        "add-user", help="give a person a role (creates the user); they sign in with their Google account"
    )
    add_user.add_argument("email")
    # Also accepted positionally (`add-user EMAIL "Full Name" --role …`), the form PR #1 introduced.
    add_user.add_argument("name_arg", nargs="?", metavar="name", help="display name (same as --name)")
    add_user.add_argument("--role", required=True, choices=[r.value for r in Role])
    add_user.add_argument(
        "--school", help="school_admin / program_head: economics, humanities, law, digital (or slug / name)"
    )
    add_user.add_argument("--name", help="display name (default: the email, replaced by the Google name)")
    add_user.add_argument("--title", help="job title, e.g. Associate Professor")
    add_user.add_argument(
        "--program", help="program_head: the program's slug (default: the School's program)"
    )
    add_user.add_argument(
        "--password",
        nargs="?",
        const=PROMPT,
        help="also allow email + password sign-in; without a value it is asked for",
    )
    set_password = sub.add_parser(
        "set-password", help="set a user's password for email + password sign-in (asked for if not given)"
    )
    set_password.add_argument("email")
    set_password.add_argument("--password", help="the password (default: asked for, not echoed)")
    set_password.add_argument("--remove", action="store_true", help="remove the password instead")
    sub.add_parser("list-users", help="every user with their roles")
    disable = sub.add_parser("disable-user", help="refuse this person's sign-ins from now on")
    disable.add_argument("email")
    users = sub.add_parser(
        "add-test-users",
        help="add KOK, School admin, Program head and professor users to this database (not in prod)",
    )
    users.add_argument(
        "--instructor",
        action="store_true",
        help="also make the professor a co-instructor of every course (to try the non-lead view)",
    )
    users.add_argument(
        "--password",
        nargs="?",
        const=PROMPT,
        help="give every test user this password (email + password sign-in); without a value it is asked for",
    )
    users.add_argument(
        "--allow-prod",
        action="store_true",
        help="create them even with ENV=prod (needs --password)",
    )
    imp = sub.add_parser(
        "import-users",
        help="add many users from a CSV file: email,role,school,program,name,title (all or nothing, idempotent)",
    )
    imp.add_argument("path", help="the CSV file, or - for stdin; password for all: IMPORT_USERS_PASSWORD")
    boot = sub.add_parser(
        "bootstrap",
        help="new server: the Schools, the rubric and the test users of every role at once (idempotent)",
    )
    boot.add_argument(
        "--if-enabled",
        action="store_true",
        help="only when SEED_TEST_USERS=true (password: TEST_USERS_PASSWORD); used by docker compose at start-up",
    )
    boot.add_argument(
        "--password", nargs="?", const=PROMPT, help="the test users' password (default: TEST_USERS_PASSWORD)"
    )
    boot.add_argument("--instructor", action="store_true", help="as add-test-users --instructor")
    boot.add_argument("--allow-prod", action="store_true", help="as add-test-users --allow-prod")
    programs = sub.add_parser(
        "import-programs",
        help="read the educational programs, their learning outcomes and disciplines from narxoz.edu.kz",
    )
    programs.add_argument(
        "--code", action="append", default=[], metavar="CODE", help="only this program, e.g. 6B04103 (repeat)"
    )
    programs.add_argument("--dry-run", action="store_true", help="read and report, change nothing")
    passports = sub.add_parser(
        "import-passports",
        help="load program passports (outcomes, achievability matrix) read by scripts/passports",
    )
    passports.add_argument("file", help="the bundle, e.g. var/passports.json")
    passports.add_argument(
        "--dry-run", action="store_true", help="report what would be imported, save nothing"
    )
    plans = sub.add_parser(
        "import-study-plans",
        help="load learning plans from the PlatonusAIAdvisor export file (scripts/export_study_plans.py)",
    )
    plans.add_argument("file", help="the export file, e.g. var/study_plans.json")
    plans.add_argument("--dry-run", action="store_true", help="count what would change, save nothing")
    sub.add_parser(
        "link-plans",
        help="re-find each course's programs in the active study plans from its syllabus already read",
    )
    authors = sub.add_parser(
        "link-authors",
        help="match each Drive syllabus to its professor's account from the lecturer row of its stored text",
    )
    authors.add_argument("--dry-run", action="store_true", help="count each outcome, change nothing")
    literature = sub.add_parser(
        "recheck-library",
        help="look the literature of checked syllabi up in the library again, without the AI (free)",
    )
    literature.add_argument("--semester", help='only this semester, e.g. "Fall 2026"')
    literature.add_argument("--limit", type=int, metavar="N", help="only the first N syllabi, to try it out")
    literature.add_argument("--dry-run", action="store_true", help="search and report, change nothing")
    check = sub.add_parser(
        "drive-check", help="check the Google Drive credentials and folders (GOOGLE_DRIVE_SETUP.md)"
    )
    check.add_argument(
        "--folder",
        action="append",
        default=[],
        metavar="ID",
        help="folder id to check (repeat for more); default: DRIVE_DEFAULT_FOLDER_ID and the Schools & Drive folders",
    )
    check.add_argument(
        "--write", action="store_true", help="also upload a small test file to each folder and delete it"
    )
    args = parser.parse_args()
    if args.command == "import-users":  # read before the event loop: file and stdin reads block
        args.text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    if args.command == "create-db":
        asyncio.run(_create_db())
        return
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
