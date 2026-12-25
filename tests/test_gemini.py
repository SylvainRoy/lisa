from types import SimpleNamespace

import pytest

from lisa.common.config import Config
from lisa.common.gemini import Gemini, GeminiError


def answer(text, finish="STOP"):
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(finish_reason=finish)])


class Models:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.batches = []

    def generate_content(self, **kwargs):
        return self.answers.pop(0)

    def embed_content(self, *, model, contents, config):
        self.batches.append(len(contents))
        return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0]) for _ in contents])


def gemini(models):
    return Gemini(Config(), client=SimpleNamespace(models=models))


def test_ocr_continues_truncated_answers_and_strips_the_fence():
    models = Models(answer("```markdown\n# Title and ", "MAX_TOKENS"), answer("the rest\n```"))
    assert gemini(models).ocr(b"%PDF", ".PDF") == "# Title and the rest\n"


def test_ocr_retries_with_another_prompt_then_fails():
    assert gemini(Models(answer(""), answer("enough text here"))).ocr(b"x", ".png")
    with pytest.raises(GeminiError):
        gemini(Models(answer("", "RECITATION"), answer(""))).ocr(b"x", ".png")


def test_embeddings_are_batched():
    models = Models()
    assert len(gemini(models).embed(["t"] * 250, dim=1)) == 250
    assert models.batches == [100, 100, 50]


def test_missing_api_key():
    with pytest.raises(GeminiError, match="gemini_api_key"):
        _ = Gemini(Config()).client
