from src.retrieval.chunking import MAX_WORDS, chunk_markdown, chunk_plain, title_from_name


def test_sections_become_pieces_with_exact_line_numbers() -> None:
    text = (
        "---\ntopic: welcome flows\ntags: [discounts]\n---\n# Welcome flow\n\nWhat the first emails do.\n\n"
        "## Lead with the code\n- Do: put it in email one\n\n## Then tell the story\n- Do: founder story in email two\n"
    )
    doc = chunk_markdown(text, "fallback")
    lines = text.split("\n")
    assert doc.title == "Welcome flow"
    assert "welcome flows" in doc.context and "discounts" in doc.context
    assert [chunk.heading for chunk in doc.chunks] == ["Welcome flow", "Lead with the code", "Then tell the story"]
    intro, code, story = doc.chunks
    assert intro.body == "What the first emails do."
    assert lines[code.line_start - 1] == "## Lead with the code"
    assert lines[code.line_end - 1] == "- Do: put it in email one"
    assert lines[story.line_start - 1] == "## Then tell the story"


def test_templates_in_comments_and_code_blocks_are_not_entries() -> None:
    text = "# Hooks\n<!-- template\n## <name>\n-->\n```\n## not a heading\n```\n## Real entry\nText\n"
    doc = chunk_markdown(text, "hooks", keep_intro=False)
    assert [chunk.heading for chunk in doc.chunks] == ["Real entry"]
    assert doc.chunks[0].line_start == 8


def test_notes_stay_with_the_post() -> None:
    text = "---\nauthor: me\n---\nEcom bros,\n\nMove to Cellulite.\n\n## Notes\n- This post got you a client.\n"
    doc = chunk_markdown(text, "cellulite supplements")
    assert len(doc.chunks) == 1
    post = doc.chunks[0]
    assert post.heading == "cellulite supplements"
    assert "Move to Cellulite." in post.body and "got you a client" in post.body
    assert (post.line_start, post.line_end) == (4, 9)


def test_long_sections_are_split_into_parts() -> None:
    paragraph = " ".join(["word"] * 120)
    text = "## Big entry\n" + "\n\n".join([paragraph] * 5) + "\n"
    chunks = chunk_markdown(text, "page", keep_intro=False).chunks
    assert len(chunks) > 1
    assert [chunk.heading for chunk in chunks[:2]] == ["Big entry", "Big entry (2)"]
    assert all(len(chunk.body.split()) <= MAX_WORDS for chunk in chunks)
    assert chunks[0].line_start == 1
    assert chunks[1].line_start == chunks[0].line_end + 2  # the next paragraph, after the blank line


def test_plain_text_pieces_know_their_page_and_heading() -> None:
    text = "[page 1]\nIntro words here\n\n[page 2]\n## Welcome flow\nSend it right away\n"
    doc = chunk_plain(text, "guide")
    assert [(chunk.heading, chunk.page) for chunk in doc.chunks] == [("guide, page 1", 1), ("Welcome flow", 2)]
    assert text.split("\n")[doc.chunks[1].line_start - 1] == "## Welcome flow"


def test_titles_come_from_file_names() -> None:
    assert title_from_name("2026-12-10_cellulite-supplements") == "cellulite supplements"
    assert title_from_name("welcome_flow") == "welcome flow"
