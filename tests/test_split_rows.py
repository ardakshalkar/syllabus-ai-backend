"""Table rows cut by a page break are put back together (app.ai.markdown.rejoin_split_rows), and passages of
different cells stay apart in blocks (app.ai.blocks.pieces). Both came from the Provost review of 27 Nov 2026."""

from app.ai import blocks
from app.ai.markdown import rejoin_split_rows

# markitdown's output for a real syllabus (Law School, autumn 2026), shortened: the title row runs past the
# page, the goal stops at "способность", РО 4 at "на", and the rest follows as loose lines.
CUT_ROW = """| Форма обучения | Цель курса | Результаты обучения по курсу: | Форма итогового контроля |
| :--- | :--- | :--- | :--- |
| Очная форма / очное обучение | Цель курса — сформировать у студентов практико-ориентированное понимание публичной дипломатии, — а также развить у них способность | РО 1: Понимать ключевые понятия публичной дипломатии.<br>РО 4: Анализировать влияние международного вещания и цифровых технологий на | Экзамен (защита проекта) |

критически
оценивать кампании
публичной
дипломатии и межкультурной
коммуникации.
общественное мнение, применяя
методы PESTEL-анализа и фрейм-
анализа.
РО 5: Подготавливать и защищать
аналитический отчёт.

| | |
| :--- | :--- |
| Эл. почта: | lecturer@example.kz |"""


def _title_row(markdown: str) -> list[str]:
    row = next(line for line in markdown.splitlines() if line.startswith("| Очная"))
    return [c.strip() for c in row.strip()[1:-1].split("|")]


def test_a_cut_row_gets_its_loose_lines_back_cell_by_cell():
    fixed = rejoin_split_rows(CUT_ROW)
    form, goal, outcomes, control = _title_row(fixed)
    assert form == "Очная форма / очное обучение" and control == "Экзамен (защита проекта)"
    assert goal.endswith(
        "развить у них способность критически оценивать кампании публичной дипломатии и межкультурной коммуникации."
    )
    assert (
        "цифровых технологий на общественное мнение, применяя методы PESTEL-анализа и фрейм-анализа."
        in outcomes
    )
    assert outcomes.endswith("<br>РО 5: Подготавливать и защищать аналитический отчёт.")
    assert "\nкритически\n" not in fixed and "| Эл. почта: | lecturer@example.kz |" in fixed


def test_a_finished_row_is_left_alone():
    markdown = (
        "| Цель | Сформировать понимание публичной дипломатии как области стратегической коммуникации. |\n\n"
        "критически важная строка после таблицы"
    )
    assert rejoin_split_rows(markdown) == markdown


def test_short_label_cells_are_not_taken_for_cut_ones():
    markdown = "| Очная форма / очное обучение | Экзамен |\n\nобычный абзац после таблицы"
    assert rejoin_split_rows(markdown) == markdown


# The OCR model transcribes page by page: the next page opens a new table whose first row has an empty label
# cell and the rest of each cut cell, in fewer columns (shape seen in three Law syllabi, Dec 2026).
OCR_PAGES = """| Вид обучения | Цель дисциплины | Результаты обучения | Форма итогового контроля |
| :--- | :--- | :--- | :--- |
| Дневное/офлайн В случае форс-мажорных ситуаций возможно проведение занятий в режиме онлайн Google Meet | Сформировать способность выявлять внешнеполитические проблемы и уметь работать с документами при | РО 1 Способен анализировать информацию.<br>РО 2 Способен интерпретировать проблемы глобализации, геополитики, проблем | Письменный экзамен |

| | подготовке работ, эссе и аналитических справок. | безопасности и мировой экономики. |
| :--- | :--- | :--- |
| Эл. почта: | lecturer@example.kz |"""


def test_an_ocr_page_that_continues_the_row_in_a_new_table_is_merged():
    lines = rejoin_split_rows(OCR_PAGES).splitlines()
    cells = [c.strip() for c in lines[2].strip()[1:-1].split("|")]
    assert cells[0].endswith("Google Meet")  # long, unfinished-looking, but it is not the cell that ran on
    assert cells[1].endswith("работать с документами при подготовке работ, эссе и аналитических справок.")
    assert cells[2].endswith("геополитики, проблем безопасности и мировой экономики.")
    assert cells[3] == "Письменный экзамен"
    # The new table keeps its own rows under an empty header, not under the title table's.
    assert lines[3:] == ["", "|  |  |", "| --- | --- |", "| Эл. почта: | lecturer@example.kz |"]


def test_an_ocr_continuation_after_an_empty_header_is_merged():
    markdown = OCR_PAGES.replace(
        "\n\n| | подготовке", "\n\n| | | |\n| :--- | :--- | :--- |\n| | подготовке"
    ).replace("| :--- | :--- | :--- |\n| Эл.", "| Эл.", 1)
    cells = [c.strip() for c in rejoin_split_rows(markdown).splitlines()[2].strip()[1:-1].split("|")]
    assert cells[1].endswith("аналитических справок.") and cells[2].endswith("мировой экономики.")


def test_a_new_table_that_starts_a_sentence_is_not_merged():
    markdown = OCR_PAGES.replace("| | подготовке работ", "| | Подготовка работ")
    assert rejoin_split_rows(markdown) == markdown


def test_passages_of_different_cells_are_not_glued_into_one_sentence():
    outcome = (
        "РО 2 Способен интерпретировать современные проблемы международных отношений на основе знаний " * 3
    )
    markdown = f"| Результаты обучения | {outcome.strip()} проблем | Письменный экзамен |"
    texts = [text for text, _ in blocks.pieces(markdown)]
    assert not any("проблем Письменный экзамен" in t for t in texts)
    # A short last cell that fits into the same block is set off with the cell border.
    short = (
        "| Результаты обучения | "
        + "Способен анализировать проблемы. " * 5
        + "РО 2 проблем | Письменный экзамен |"
    )
    texts = [text for text, _ in blocks.pieces(short)]
    assert any(t.endswith("РО 2 проблем | Письменный экзамен") for t in texts)
