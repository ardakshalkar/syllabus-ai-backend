"""What the library criterion says, in every language of the app. The findings are put together by a rule, so
they are written here once instead of being translated by a model after each check."""

from app.ai.types import LANGUAGES

_TEXTS: dict[str, dict[str, str]] = {
    "no_list": {
        "en": "Cannot verify this criterion because no literature list could be read from the syllabus.",
        "ru": "Критерий нельзя проверить: в силлабусе не удалось прочитать список литературы.",
        "kk": "Критерийді тексеру мүмкін емес: силлабустан әдебиеттер тізімін оқу мүмкін болмады.",
    },
    "no_list_fix": {
        "en": "Give the literature its own section (Основная литература / Core literature) so each title can be "
        "looked up in the Narxoz Scientific Library.",
        "ru": "Вынесите литературу в отдельный раздел (Основная литература / Core literature), чтобы каждое "
        "издание можно было найти в Научной библиотеке Narxoz.",
        "kk": "Әдебиетті жеке бөлімге шығарыңыз (Негізгі әдебиет / Core literature), сонда әр басылымды Narxoz "
        "ғылыми кітапханасынан іздеуге болады.",
    },
    "unavailable": {
        "en": "Cannot verify this criterion because the library catalogue could not be searched ({why}).",
        "ru": "Критерий нельзя проверить: поиск в каталоге библиотеки не удался ({why}).",
        "kk": "Критерийді тексеру мүмкін емес: кітапхана каталогынан іздеу сәтсіз аяқталды ({why}).",
    },
    "unavailable_fix": {
        "en": "Run this criterion again when the library catalogue is reachable.",
        "ru": "Повторите проверку этого критерия, когда каталог библиотеки будет доступен.",
        "kk": "Кітапхана каталогы қолжетімді болғанда осы критерийді қайта тексеріңіз.",
    },
    "count_core": {
        "en": "{held} of {total} core titles are held by the Narxoz Scientific Library.",
        "ru": "Основная литература, которая есть в Научной библиотеке Narxoz: {held} из {total}.",
        "kk": "Narxoz ғылыми кітапханасында бар негізгі әдебиет: {held} / {total}.",
    },
    "count_all": {
        "en": "{held} of {total} titles are held by the Narxoz Scientific Library.",
        "ru": "Литература, которая есть в Научной библиотеке Narxoz: {held} из {total}.",
        "kk": "Narxoz ғылыми кітапханасында бар әдебиет: {held} / {total}.",
    },
    "held": {
        "en": "- Held ({where}): {title}",
        "ru": "- Есть ({where}): {title}",
        "kk": "- Бар ({where}): {title}",
    },
    "copy": {"en": "{n} copy", "ru": "{n} экз.", "kk": "{n} дана"},
    "copies": {"en": "{n} copies", "ru": "{n} экз.", "kk": "{n} дана"},
    "electronic": {"en": "electronic version", "ru": "электронная версия", "kk": "электрондық нұсқа"},
    "other_edition": {
        "en": "; the library's edition differs: {edition}",
        "ru": "; в библиотеке другое издание: {edition}",
        "kk": "; кітапханада басқа басылым: {edition}",
    },
    "edition": {"en": "edition", "ru": "издание", "kk": "басылым"},
    "no_copies": {
        "en": "- In the catalogue, no copies: {title}",
        "ru": "- Есть в каталоге, но нет экземпляров: {title}",
        "kk": "- Каталогта бар, бірақ данасы жоқ: {title}",
    },
    "not_found": {
        "en": "- Not found: {title}",
        "ru": "- Не найдено: {title}",
        "kk": "- Табылмады: {title}",
    },
    # lookup.unfinished recognises a stored result by the English text.
    "not_checked": {
        "en": "{n} more could not be checked.",
        "ru": "Ещё не удалось проверить: {n}.",
        "kk": "Тағы тексерілмегені: {n}.",
    },
    "no_change": {
        "en": "No change needed.",
        "ru": "Изменения не требуются.",
        "kk": "Өзгеріс қажет емес.",
    },
    "replace": {
        "en": "Replace the titles the library does not hold with ones it does, or ask the library to acquire "
        "them: {titles}",
        "ru": "Замените издания, которых нет в библиотеке, на имеющиеся или попросите библиотеку их приобрести: "
        "{titles}",
        "kk": "Кітапханада жоқ басылымдарды бар басылымдармен ауыстырыңыз немесе кітапханадан оларды сатып алуды "
        "сұраңыз: {titles}",
    },
    "translation_hint": {
        "en": ". The search does not recognise translations: if the library holds a Russian or Kazakh translation "
        "of a title, name that translation in the syllabus.",
        "ru": ". Поиск не распознаёт переводы: если в библиотеке есть русский или казахский перевод издания, "
        "укажите в силлабусе этот перевод.",
        "kk": ". Іздеу аудармаларды танымайды: кітапханада басылымның орысша немесе қазақша аудармасы болса, "
        "силлабуста сол аударманы көрсетіңіз.",
    },
}


def say(key: str, lang: str, **values: object) -> str:
    return _TEXTS[key][lang].format(**values)


assert all(set(t) == set(LANGUAGES) for t in _TEXTS.values())
