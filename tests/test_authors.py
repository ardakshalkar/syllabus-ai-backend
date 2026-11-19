"""Lecturer names read from a syllabus's labelled row (app.ai.authors), on lines taken from real Narxoz files."""

from app.ai.authors import distinct_people, find_authors, same_person


def test_english_row_with_degree_post_and_school():
    text = "Lecturer(s) | Berlikozha Bauyrzhan Assetuly, PhD, Assist Prof in Computer Science, Senior Lecturer, School of Digital Technologies."
    found = find_authors(text)
    assert found.label_found
    assert found.names == ["Berlikozha Bauyrzhan Assetuly"]


def test_name_then_degree():
    assert find_authors("Lecturer(s) | Nauruzbayeva Farikha, MA").names == ["Nauruzbayeva Farikha"]
    assert find_authors("Оқытушы(лар) | Наурузбаева Фариха, MA").names == ["Наурузбаева Фариха"]
    assert find_authors("Преподаватель(и) | Наурузбаева Фариха, MA").names == ["Наурузбаева Фариха"]


def test_post_only_is_label_without_name():
    for row in ("Lecturer(s) | Senior Lecturer", "Lecturer(s) | PhD, assistant professor"):
        found = find_authors(row)
        assert found.label_found and found.names == []


def test_name_then_post_on_next_line():
    found = find_authors("Teacher(s) | Maxat Amreyev\nAssociate Professor")
    assert found.names == ["Maxat Amreyev"]


def test_name_on_the_line_below_an_empty_label():
    assert find_authors("Lecturer(s) |\nMaxat Amreyev, PhD").names == ["Maxat Amreyev"]


def test_template_placeholder_and_signature_rows_are_not_names():
    assert find_authors("[ФИО автора(ов)] | Подписи авторов").names == []
    assert find_authors("[Автор(лар)дың аты-жөні] | Авторлардың қолы").names == []
    assert find_authors("ФИО преподавателя | [ФИО]").names == []


def test_prose_mentioning_a_teacher_is_not_a_label():
    prose = (
        "Ability to contact the teacher with questions and requests for help.\n"
        "Attendance policy | The lecturer may consider being late as an absence.\n"
        "Planned learning activities | Lecturers can deliver lessons, focusing on dialogue."
    )
    found = find_authors(prose)
    assert not found.label_found and found.names == []


def test_markdown_table_row_and_bold_label():
    text = "| --- | --- |\n| **Lecturer(s)** | Berlikozha Bauyrzhan, PhD |"
    assert find_authors(text).names == ["Berlikozha Bauyrzhan"]


def test_several_lecturers_in_one_cell():
    found = find_authors("Lecturer(s) | Ivanov Ivan, PhD; Petrov Petr, MA<br>Sidorova A.")
    assert found.names == ["Ivanov Ivan", "Petrov Petr", "Sidorova A."]
    assert find_authors("Lecturer(s) | Ivanov I., Petrov P.").names == ["Ivanov I.", "Petrov P."]


def test_colon_form():
    assert find_authors("Lecturer: Maxat Amreyev, Associate Professor").names == ["Maxat Amreyev"]


def test_every_language_variant_is_kept():
    text = (
        "Lecturer(s) | Nauruzbayeva Farikha, MA\n"
        "Оқытушы(лар) | Наурузбаева Фариха, MA\n"
        "Преподаватель(и) | Наурузбаева Фариха, MA\n"
    )
    found = find_authors(text)
    assert found.names == ["Nauruzbayeva Farikha", "Наурузбаева Фариха"]
    assert len(distinct_people(found.names)) == 1


def test_same_person_ignores_order_script_and_patronymic():
    assert same_person("Berlikozha Bauyrzhan Assetuly", "Bauyrzhan Berlikozha")
    assert same_person("Берликожа Бауыржан Асетұлы", "Berlikozha Bauyrzhan Assetuly")
    assert same_person("Maxat Amreyev", "Амреев М.")
    assert same_person("Ivanov A.", "Ivanov Anton")
    assert not same_person("Ivanov Anton", "Ivanov Boris")
    assert not same_person("Amreyev", "Amreyev Maxat")  # one word is too little to call it the same person


def test_label_alone_then_an_address_and_no_name():
    text = "Lecturer(s)\ne-mail: shakhmar.sarsenbay@narxoz.kz\nAt the end of the course students should be able to:"
    found = find_authors(text)
    assert found.label_found and found.names == []
    assert found.emails == ["shakhmar.sarsenbay@narxoz.kz"]


def test_address_written_in_the_label_cell_line():
    found = find_authors(
        "Лектор(ы)\nЭлектронная почта: Nazim.Ibragimov@narxoz.kz\nПо окончании курса студенты должны уметь:"
    )
    assert found.names == [] and found.emails == ["nazim.ibragimov@narxoz.kz"]


def test_cell_over_several_lines_with_posts_after_a_dash():
    text = (
        "Оқытушылар | Сахимбеков Біржан Шалабайұлы – аға оқытушы, т.ғ. магистрі. e-mail: birzhan.sahimbekov@narxoz.kz\n"
        "Мұхамеджанова Гульнар Сайлаубаевна – аға оқытушы, АЖ магистрі.\n"
        "e-mail: gulnar.mukhamedzhanova@narxoz.kz\n"
        "Курс аяқталғаннан кейін білім алушылар:\n"
    )
    found = find_authors(text)
    assert found.names == ["Сахимбеков Біржан Шалабайұлы", "Мұхамеджанова Гульнар Сайлаубаевна"]
    assert found.emails == ["birzhan.sahimbekov@narxoz.kz", "gulnar.mukhamedzhanova@narxoz.kz"]


def test_degree_before_the_name_and_post_before_the_name():
    text = "Оқытушы(лар) | PhD, Мухаметжанова Жадыра Сайлаубековна\ne-mail: zhadyra@narxoz.kz\nаға оқытушы Меирманова Улжан Бахытжановна"
    assert find_authors(text).names == ["Мухаметжанова Жадыра Сайлаубековна", "Меирманова Улжан Бахытжановна"]


def test_text_after_the_cell_is_not_read_as_a_name():
    text = "Lecturer(s)\nUpon completion of the course, students:\nWeek 1 Introduction"
    assert find_authors(text).names == []


def test_law_school_template_label_and_mail_row():
    text = (
        "| Автор (оқытушы) (аты-жөні, лауазымы, ғылыми дәрежесі, байланыс деректері) | Айдарбаев Сағынғали Жоламанұлы, заң ғылымдарының докторы Офис-сағаттар: сәрсенбі, 17:00-18:00 | |\n"
        "| Электрондық пошта: | sagyngaliy.aidarbayev@narxoz.kz | |\n"
        "| Телефон: | +7 701 277 6002 | |\n"
    )
    found = find_authors(text)
    assert found.names == ["Айдарбаев Сағынғали Жоламанұлы"]
    assert found.emails == ["sagyngaliy.aidarbayev@narxoz.kz"]


def test_law_school_russian_and_english_labels():
    ru = "| Автор (преподаватель) (Ф.И.О., должность, ученая степень, контактные данные) | Кантарбаева Шырын Мырзахановна, д.э.н., доцент |\n| eMail: | shyryn.kantarbayeva@narxoz.kz |"
    found = find_authors(ru)
    assert found.names == ["Кантарбаева Шырын Мырзахановна"] and found.emails == [
        "shyryn.kantarbayeva@narxoz.kz"
    ]
    en = "Author (teacher) (full name, position, academic degree, contact details) | Maxat Amreyev, PhD"
    assert find_authors(en).names == ["Maxat Amreyev"]


def test_an_unrelated_row_after_the_lecturer_ends_the_cell():
    text = "Lecturer(s) | Maxat Amreyev\n| Office hours | Friday 17:00 |\n| e-mail | someone.else@narxoz.kz |"
    assert find_authors(text).emails == []


def test_a_programme_after_a_post_is_not_a_second_person():
    text = "| Author (teacher) (full name, position, academic degree, contact details): | Yesbol Omirzhanov – candidate of Jurisprudence, associate professor, Law Public Administration |"
    assert find_authors(text).names == ["Yesbol Omirzhanov"]
    text = "Lecturer(s) | Amreyev Maxat, Senior Lecturer, Master of Technical Sciences e-mail: maxat.amreyev@narxoz.kz"
    assert find_authors(text).names == ["Amreyev Maxat"]


def test_posts_stuck_to_names_with_a_dash():
    text = "Lecturer(s) | Sagyntay Orynkul Assadilkyzy- Senior lecturer, Master of Technical Sciences\nSholpan Sabidolda-Senior Lecturer, e-mail: s@gmail.com"
    assert find_authors(text).names == ["Sagyntay Orynkul Assadilkyzy", "Sholpan Sabidolda"]
    assert find_authors("Оқытушы(лар) | Аға-оқытушы Сағынтай Орынкүл Асаділқызы").names == [
        "Сағынтай Орынкүл Асаділқызы"
    ]


def test_label_and_name_in_one_cell_and_numbered_entries():
    assert find_authors(
        "Lecturer(s) Rabbany Kazi Golam\nSenior Lecturer\nEmail: kazi_golam.rabbany@narxoz.kz"
    ).names == ["Rabbany Kazi Golam"]
    text = "| Lecturer(s) | 1. Senior Lecturer   Mazhit Moldir Nurzatkyzy  E-mail: moldir.mazhit<u>@narxoz.kz</u> |"
    found = find_authors(text)
    assert found.names == ["Mazhit Moldir Nurzatkyzy"] and found.emails == ["moldir.mazhit@narxoz.kz"]


def test_label_variants_name_of_lecturer_and_plain_author():
    found = find_authors("Name of lecturer | Associate Professor\nyershat.sapazhanov@narxoz.kz")
    assert found.label_found and found.names == [] and found.emails == ["yershat.sapazhanov@narxoz.kz"]
    assert find_authors("| Автор | Алдабергенов Нурлан Шадибекович, к.э.н., профессор |").names == [
        "Алдабергенов Нурлан Шадибекович"
    ]
    assert find_authors("| Автор | Название | Год |").names == []  # a literature table's header


def test_prose_starting_with_a_label_word_is_not_a_name():
    prose = "Lecturers can deliver lessons, focusing on dialogue.\nInstructor demonstration.\nTeacher is available on Fridays."
    assert find_authors(prose).names == []


def test_signature_table_row_names_the_instructor_in_the_third_cell():
    text = "| Instructor | Signature | Zhampetova A.O. |\n| Head of the Educational Program “6B03104 - International Relations” | Signature | Zhumatay G.B. |"
    assert find_authors(text).names == ["Zhampetova A.O."]


def test_lookalike_cyrillic_letters_in_an_address_become_latin():
    found = find_authors(
        "Оқытушы(лар) | Меирманова Улжан\ne-mail: ulzhan.meirmanоva@narxoz.kz"
    )  # the last "о" is Cyrillic
    assert found.emails == ["ulzhan.meirmanova@narxoz.kz"] and found.emails[0].isascii()


def test_a_heading_in_capitals_after_the_cell_is_not_a_name():
    text = (
        "Lecturer(s) | Aigerim Nurlanova\ne-mail: a.nurlanova@narxoz.kz\nCOURSE DESCRIPTION\nОПИСАНИЕ КУРСА"
    )
    assert find_authors(text).names == ["Aigerim Nurlanova"]


def test_an_initial_is_used_once_and_a_whole_word_must_match():
    assert not same_person("Kim D.K.", "KOK Commission")  # both words of the account begin with K
    assert not same_person("A. B.", "Anton Boris")  # initials alone name nobody
    assert same_person("Ivanov A.B.", "Ivanov Anton Boris")
    assert not same_person("Ivanov A.", "Petrov Anton")
