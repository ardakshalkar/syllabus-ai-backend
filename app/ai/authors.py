"""Who wrote a syllabus: the lecturer names and addresses in its "Lecturer(s) | …" row, found without a model.

Narxoz syllabi carry the lecturer in a labelled row of the course-information table, in English, Russian and
Kazakh ("Lecturer(s)", "Преподаватель(и)", "Оқытушы(лар)"). Only that row counts. The same words also appear
in prose ("respect for the teacher") and in template placeholders ("[ФИО автора(ов)] | Подписи авторов"); a
label has to be the whole first cell to match, and a name must be made of name words, not titles.

Names are returned as written. A trilingual file repeats the lecturer in each language and every variant is
kept: a Latin and a Cyrillic spelling both help when the name is later matched to an account. Which part of a
name is the surname is not decided here, because the order varies ("Berlikozha Bauyrzhan Assetuly" is surname
first, "Maxat Amreyev" last). `fold` / `same_person` compare names without regard to order or script.
"""

import re
from dataclasses import dataclass, field

# The whole label cell, lower-case, after "(s)", "(лар)", "(и)" and punctuation are removed.
_LABELS = {
    "lecturer",
    "lecturers",
    "lecturer name",
    "teacher",
    "teachers",
    "instructor",
    "instructors",
    "professor",
    "course lecturer",
    "name of lecturer",
    "name of teacher",
    "name of instructor",
    "автор",
    "оқытушы",
    "оқытушылар",
    "окытушы",
    "пән оқытушысы",
    "оқытушының аты жөні",
    "преподаватель",
    "преподаватели",
    "преподаватель дисциплины",
    "лектор",
    "лекторы",
    "фио преподавателя",
    "фио преподавателей",
    "ф и о преподавателя",
}

# Labels that carry more words after the role, as in the Law School's template:
# "Автор (преподаватель) (Ф.И.О., должность, ученая степень, контактные данные)".
_LABEL_PREFIXES = (
    "автор преподаватель",
    "автор оқытушы",
    "автор окытушы",
    "автор лектор",
    "author teacher",
    "author lecturer",
    "author instructor",
)

# Words that name a degree, a post or a unit, never a person. Compared lower-case with dots removed.
_TITLES = {
    "phd", "dba", "ma", "msc", "ms", "mba", "mph", "bsc", "dr", "prof", "professor", "assoc", "associate",
    "assist", "assistant", "senior", "junior", "lecturer", "teacher", "instructor", "docent", "candidate",
    "doctor", "head", "chair", "department", "school", "faculty", "in", "of", "and", "the", "science",
    "sciences", "technologies", "technology", "kazakh", "narxoz", "university", "master", "magister",
    "lectur", "lecture", "lecturers",
    "international", "relations", "regional", "studies", "electrical", "engineering", "law", "public",
    "administration", "management", "economics", "business", "finance", "computer", "information", "systems",
    "digital", "analytics", "education", "program", "programme", "bachelor", "state", "government",
    "кэн", "дэн", "кфн", "дфн", "кпн", "ктн", "дтн", "кюн", "дюн", "доцент", "профессор", "старший",
    "ст", "преподаватель", "магистр", "доктор", "кандидат", "наук", "ассистент", "заведующий", "школа",
    "кафедра", "факультет", "асс", "проф",
    "қауымдастырылған", "аға", "оқытушы", "ғылым", "кандидаты", "докторы", "мектебі", "кафедрасы",
}  # fmt: skip

_BRACKETS = re.compile(r"\[[^\]]*\]")  # a template placeholder: [ФИО автора(ов)]
_PAREN_SUFFIX = re.compile(r"\((?:s|es|лар|лер|дар|дер|и|ы|ов|а)\)", re.IGNORECASE)
_SPLIT_ENTRIES = re.compile(r"\s*(?:;|<br\s*/?>|\n)\s*", re.IGNORECASE)
_WORD = re.compile(r"^[^\W\d_](?:[^\W\d_]|[-'’.])*$")  # letters, with hyphen, apostrophe and dot inside
_INITIAL = re.compile(r"^[^\W\d_]\.?$|^(?:[^\W\d_]\.){2,}$")  # "А." or "А.Б."
_RULE = re.compile(r"^[\s|:\-]+$")  # a Markdown table's header rule
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MAIL_LABEL = re.compile(
    r"(?:e-?mail|электрондық\s+пошта|электронная\s+почта|эл\.?\s*почта|почта)\s*:?", re.IGNORECASE
)
_DASH = re.compile(r"\s+[–—-]\s+")  # "Name – senior lecturer"
_HTML = re.compile(
    r"</?(?!br\b)[a-z][^>]*>", re.IGNORECASE
)  # <u> and the like, kept out of names and addresses
_NUMBER = re.compile(r"^\s*\d+[.)]\s*")  # "1. Senior Lecturer …"
# Cyrillic letters that look like Latin ones: OCR and typing put them into addresses ("meirmanоva@narxoz.kz").
_LOOKALIKES = str.maketrans("аеорсхіАЕОРСХ", "aeopcxiAEOPCX")
_SIGNATURE = {"signature", "подпись", "қолы", "қолтаңба"}  # the middle cell of a signature table
# "Lecturer(s) Rabbany Kazi Golam": the label and the name in one cell, no separator.
_ONE_WORD_LABELS = sorted((re.escape(x) for x in _LABELS if " " not in x), key=len, reverse=True)
_INLINE = re.compile(
    r"^\s*(?:" + "|".join(_ONE_WORD_LABELS) + r")(?:\([^)]*\))?\s+(?P<rest>\S.*)$", re.IGNORECASE
)


@dataclass
class Authors:
    """`label_found`: a lecturer row exists, even if it holds no name (a template left unfilled)."""

    label_found: bool = False
    names: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)  # the lecturers' addresses, lower case


def _label(cell: str) -> str:
    text = re.sub(r"[*_`#>]", "", cell)
    text = _PAREN_SUFFIX.sub("", text)
    text = re.sub(r"[.:()\s]+", " ", text, flags=re.UNICODE).strip().lower()
    return text


def _is_title(word: str) -> bool:
    return word.lower().replace(".", "") in _TITLES


def _person(part: str) -> str | None:
    """A person's name written in `part`, or None when it holds a title, a unit, a placeholder or prose."""
    part = _BRACKETS.sub(" ", part)
    kept = []
    for word in part.replace("\xa0", " ").split():
        # "Sabidolda-Senior" is a name stuck to a post; "Аға-оқытушы" is all post; "Assadilkyzy-" has a stray dash.
        pieces = [x for x in word.strip(",").split("-") if x and not _is_title(x)]
        if pieces:
            kept.append("-".join(pieces))
    if not kept or len(kept) > 4 or any(_INITIAL.match(w) is None and _WORD.match(w) is None for w in kept):
        return None
    if any(w[0].islower() for w in kept):  # a name word is capitalised; lower case is prose
        return None
    if all(w.isupper() and len(w) > 2 for w in kept):  # a heading in capitals, not a name
        return None
    initials = [w for w in kept if _INITIAL.match(w)]
    full = [w for w in kept if w not in initials]
    if len(full) >= 2 or (len(full) == 1 and initials):
        return " ".join(kept)
    return None


# Only a person's name has one: "Амангельдовна", "Муратович", "Асанұлы", "Assetuly".
_PATRONYMIC = re.compile(
    r"(?:ович|евич|овна|евна|ична|[ұу]лы|[қк]ызы|ovich|evich|ovna|evna|uly|[kq]yzy)$", re.IGNORECASE
)


def folder_person(name: str) -> tuple[str | None, bool]:
    """A folder's name read as a person's: the name (None: it cannot be one), and whether a patronymic proves it.
    Without one, two capitalised words may as well be a course ("Academic Writing")."""
    text = name.replace("_", " ").strip()
    person = _person(text.title() if text.isupper() else text)
    if person is None:
        return None, False
    certain = any(len(w) > 5 and _PATRONYMIC.search(w) for w in person.split())
    # In capitals only a patronymic tells a name from a heading.
    return (person if certain or not text.isupper() else None), certain


def _people(value: str) -> list[str]:
    """The names in one cell: entries split by ';' or line breaks, each a name then its degrees and posts
    ("Name, PhD", "Name – senior lecturer", "PhD, Name"). Contact details are not part of a name."""
    value = _MAIL_LABEL.sub(" ", _EMAIL.sub(" ", _BRACKETS.sub(" ", value)))
    people: list[str] = []
    for entry in _SPLIT_ENTRIES.split(value):
        found_one, last_was_name = False, True
        for part in _NUMBER.sub("", entry).split(","):
            name = _person(_DASH.split(part)[0])
            # After a name, only another name straight after it is a person ("Ivanov I., Petrov P."); a unit or
            # a programme that follows a degree or a post ("Name, PhD, Law Public Administration") is not.
            if name is not None and (not found_one or last_was_name):
                people.append(name)
                found_one = True
            last_was_name = name is not None
    return people


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


# A lecturer cell can run over several lines (a name, then "e-mail: …", then the next lecturer); the lines
# that follow the label are read while they hold a name or an address, and no further than this.
_FOLLOWING = 8


def find_authors(text: str) -> Authors:
    """Every lecturer name and address written in a labelled row of `text` (Markdown or an extraction's lines)."""
    found = Authors()
    lines = [line for line in _HTML.sub("", text).splitlines() if line.strip() and not _RULE.match(line)]
    for i, line in enumerate(lines):
        cells = _cells(line)
        label, value = cells[0], cells[1] if len(cells) > 1 else ""
        if len(cells) == 1 and ":" in label:  # "Lecturer: Maxat Amreyev"
            label, _, value = label.partition(":")
        elif len(cells) == 1 and (inline := _INLINE.match(label)):
            label, value = label[: inline.start("rest")], inline["rest"]
        name_of_label = _label(label)
        if len(label) > 200 or not (name_of_label in _LABELS or name_of_label.startswith(_LABEL_PREFIXES)):
            continue
        found.label_found = True
        if len(cells) > 2 and value.strip(" *:").lower() in _SIGNATURE:  # "Instructor | Signature | Name"
            value = cells[2]
        region = [value]
        for nxt in lines[i + 1 : i + 1 + _FOLLOWING]:
            if "|" in nxt:
                row = _cells(nxt)
                if len(row) > 1 and not _MAIL_LABEL.sub("", row[0]).strip(" :"):
                    region.append(row[1])  # an "e-mail: | address" row under the lecturer's
                    continue
                break
            if len(nxt) > 160 or not (_people(nxt) or _EMAIL.search(nxt)):
                break
            region.append(nxt)
        for chunk in region:
            for name in _people(chunk):
                if name not in found.names:
                    found.names.append(name)
            for email in _EMAIL.findall(chunk):
                address = email.lower().translate(_LOOKALIKES)
                if address not in found.emails:
                    found.emails.append(address)
    return found


# --- comparing names -----------------------------------------------------------------------------------------

_CYRILLIC = {
    "а": "a", "ә": "a", "б": "b", "в": "v", "г": "g", "ғ": "g", "д": "d", "е": "e", "ё": "e", "ж": "z",
    "з": "z", "и": "i", "і": "i", "й": "i", "к": "k", "қ": "k", "л": "l", "м": "m", "н": "n", "ң": "n",
    "о": "o", "ө": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ұ": "u", "ү": "u", "ф": "f",
    "х": "kh", "һ": "h", "ц": "c", "ч": "c", "ш": "s", "щ": "s", "ъ": "", "ы": "i", "ь": "", "э": "e",
    "ю": "u", "я": "a",
}  # fmt: skip
# Spellings of one sound that differ between Latin transliterations (y/i, q/k, kh/h, zh/z, …) fold together.
_LATIN = {"y": "i", "j": "i", "q": "k", "w": "v", "x": "ks", "c": "k", "h": ""}


def fold(name: str) -> list[str]:
    """The words of a name in a script- and spelling-neutral form, in the order written."""
    words = []
    for raw in re.split(r"[\s.]+", name.lower().replace("ё", "е")):
        word = "".join(_CYRILLIC.get(ch, ch) for ch in raw)
        word = "".join(_LATIN.get(ch, ch) for ch in word if ch.isalpha())
        word = re.sub(r"(?<=[aeou])i(?=[aeou])", "", word)  # the glide of "Nauruzbayeva" for "Наурузбаева"
        word = re.sub(r"(.)\1+", r"\1", word)
        if word:
            words.append(word)
    return words


def same_person(a: str, b: str) -> bool:
    """Two spellings of one person: the same words in any order, or one spelling a subset of the other when
    that is at least two words (a patronymic is often left out). An initial matches a word that begins with it."""
    wa, wb = fold(a), fold(b)

    def inside(short: list[str], long: list[str]) -> bool:
        # Each word of `short` is a different word of `long`: the same word, or an initial and a word that
        # begins with it. At least one pair must be a whole word, so "Kim D.K." is not "KOK Commission".
        if len(short) < 2:
            return False
        if not any(len(w) > 1 and w in long for w in short):
            return False
        free = list(long)
        for word in sorted(short, key=lambda w: w not in long):  # whole words first, then the initials
            if word in free:
                free.remove(word)
                continue
            pick = next(
                (
                    v
                    for v in free
                    if (len(word) == 1 or len(v) == 1) and (v.startswith(word) or word.startswith(v))
                ),
                None,
            )
            if pick is None:
                return False
            free.remove(pick)
        return True

    return inside(wa, wb) or inside(wb, wa)


def distinct_people(names: list[str]) -> list[list[str]]:
    """`names` grouped by person (all spellings of one person together)."""
    groups: list[list[str]] = []
    for name in names:
        for group in groups:
            if any(same_person(name, other) for other in group):
                group.append(name)
                break
        else:
            groups.append([name])
    return groups
