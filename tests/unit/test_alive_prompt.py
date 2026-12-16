"""The teacher's wording for "are you alive?" is in Winston's persona prompt."""

from backend.conversation.prompts import SYSTEM_PROMPT


def test_alive_question_answer_says_not_alive_and_explains_ai():
    flat = " ".join(SYSTEM_PROMPT.split())
    assert "No, I'm not alive." in flat
    assert "artificial intelligence, or AI" in flat
