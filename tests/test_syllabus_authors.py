"""Which account a Drive syllabus's lecturer row names (services/syllabus_authors.decide), without a database."""

import uuid

from app.ai.authors import Authors
from app.services.syllabus_authors import AMBIGUOUS, EMAIL, NAME, UNMATCHED, Person, decide


def person(email: str, name: str) -> Person:
    return Person(uuid.uuid4(), email, name)


ARDAK = person("ardak.shalkarbay-uly@narxoz.kz", "Ardak Shalkarbayuly")
MAXAT = person("maxat.amreyev@narxoz.kz", "Amreyev Maxat")
PEOPLE = [ARDAK, MAXAT, person("bauyrzhan.berlikozha@narxoz.kz", "Berlikozha Bauyrzhan Assetuly")]


def test_a_file_that_names_nobody_has_nothing_to_match():
    assert decide(Authors(label_found=True), PEOPLE).status is None


def test_the_address_decides_even_when_the_name_is_spelled_differently():
    found = Authors(names=["Амреев Максат"], emails=["maxat.amreyev@narxoz.kz"])
    got = decide(found, PEOPLE)
    assert (got.status, got.user_id) == (EMAIL, MAXAT.id)


def test_the_address_is_compared_without_regard_to_case():
    found = Authors(emails=["ardak.shalkarbay-uly@narxoz.kz"])
    assert decide(found, [person("Ardak.Shalkarbay-Uly@narxoz.kz", "Ardak S")]).status == EMAIL


def test_two_lecturers_with_accounts_is_ambiguous_and_links_nobody():
    found = Authors(emails=[ARDAK.email, MAXAT.email])
    got = decide(found, PEOPLE)
    assert got.status == AMBIGUOUS and got.user_id is None
    assert set(got.candidates) == {ARDAK.id, MAXAT.id}


def test_a_current_link_is_kept_while_it_is_still_a_candidate():
    found = Authors(emails=[ARDAK.email, MAXAT.email])  # a co-lecturer got an account later
    got = decide(found, PEOPLE, current=ARDAK.id)
    assert got.status == AMBIGUOUS and got.user_id == ARDAK.id
    assert decide(found, PEOPLE, current=uuid.uuid4()).user_id is None


def test_a_narxoz_address_without_an_account_is_unmatched_and_never_falls_back_to_the_name():
    found = Authors(names=["Maxat Amreyev"], emails=["someone.else@narxoz.kz"])
    assert decide(found, PEOPLE).status == UNMATCHED


def test_a_name_is_used_only_when_the_file_gives_no_narxoz_address():
    found = Authors(names=["Berlikozha Bauyrzhan Assetuly"])
    got = decide(found, PEOPLE)
    assert (got.status, got.user_id) == (NAME, PEOPLE[2].id)
    assert decide(Authors(names=["Berlikozha Bauyrzhan"], emails=["me@gmail.com"]), PEOPLE).status == NAME


def test_initials_that_fit_two_accounts_are_ambiguous():
    people = [person("a.ivanov@narxoz.kz", "Ivanov Anton"), person("a.ivanova@narxoz.kz", "Ivanov Alexey")]
    got = decide(Authors(names=["Ivanov A."]), people)
    assert got.status == AMBIGUOUS and got.user_id is None and len(got.candidates) == 2


def test_a_name_nobody_has_is_unmatched():
    assert decide(Authors(names=["Nobody Atall"]), PEOPLE).status == UNMATCHED
