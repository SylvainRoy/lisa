"""All Gemini calls: OCR, embeddings and structured extraction."""

import io
import re
import time
from typing import Any

from google import genai
from google.genai import types

from lisa.common.config import Config
from lisa.common.retry import with_retry

INLINE_LIMIT_BYTES = 19 * 1024 * 1024
REQUEST_TIMEOUT = 900
MAX_CONTINUATIONS = 30
EMBED_BATCH = 100
MIN_CONTENT_CHARS = 10

OCR_SYSTEM_PROMPT = """\
You are an expert document transcription engine. Convert the attached document
to clean, faithful GitHub-Flavored Markdown.

Rules:
- Transcribe ALL text in reading order. Do not summarize, omit, or invent content.
- The document may be a poor-quality scan. When a character is truly illegible
  write `[illegible]`.
- Preserve structure: headings, paragraphs, lists, emphasis, footnotes, quotes.
- Tables: output GFM pipe tables. A table spanning several pages is ONE table.
  Keep every row and cell; use `<br>` for line breaks inside a cell.
- Reproduce mathematical notation in LaTeX.
- Describe figures/charts briefly in an italic line like *[Figure: ...]*.
- Ignore repeated page headers/footers and page numbers.
- Output ONLY the Markdown. No preamble, no code fence around the whole document.
"""
OCR_PROMPT = "Convert this document to Markdown."
OCR_ALT_PROMPT = (
    "This is the user's own document, being archived as searchable Markdown. "
    "Transcribe its full text faithfully, page by page, following the system rules."
)
CONTINUE_PROMPT = (
    "Your previous answer was cut off. Continue exactly from where you stopped, "
    "without repeating anything and without any preamble."
)
IMAGE_PROMPT = """\
This image was embedded in a document. Start with one italic line of the form
*[Image: <one-sentence description>]*, then transcribe all the text it contains
as GitHub-Flavored Markdown. Do not invent content. Output ONLY the Markdown.
"""

MIME_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

_FENCE_RE = re.compile(r"\A\s*```(?:markdown|md)?\s*\n(.*)\n```\s*\Z", re.DOTALL)


class GeminiError(RuntimeError):
    pass


class Gemini:
    def __init__(self, config: Config, client: Any = None) -> None:
        self.models = config.models
        self._api_key = config.google.gemini_api_key
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            if not self._api_key:
                raise GeminiError("No Gemini API key: set [google] gemini_api_key in config.toml.")
            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT * 1000),
            )
        return self._client

    def _generate(self, model: str, contents: list[Any], **options: Any) -> Any:
        config = types.GenerateContentConfig(**options)
        client = self.client
        return with_retry(
            lambda: client.models.generate_content(model=model, contents=contents, config=config)
        )

    def _complete(self, model: str, parts: list[Any], **options: Any) -> str:
        """Generate the full text answer, continuing when the output limit is hit."""
        history = [types.Content(role="user", parts=parts)]
        chunks: list[str] = []
        for _ in range(MAX_CONTINUATIONS + 1):
            response = self._generate(model, history, **options)
            if not response.candidates:
                raise GeminiError(f"Prompt blocked: {response.prompt_feedback}")
            reason = response.candidates[0].finish_reason
            finish = getattr(reason, "name", reason)
            text = response.text or ""
            chunks.append(text)
            if finish == "MAX_TOKENS":
                history.append(types.Content(role="model", parts=[types.Part(text=text)]))
                history.append(types.Content(role="user", parts=[types.Part(text=CONTINUE_PROMPT)]))
                continue
            if finish not in (None, "STOP", "FINISH_REASON_UNSPECIFIED"):
                raise GeminiError(f"Gemini stopped with finish_reason={finish}")
            return "".join(chunks)
        raise GeminiError("Gemini output still truncated after the maximum number of continuations")

    def _upload(self, data: bytes, mime: str) -> Any:
        client = self.client
        uploaded = with_retry(
            lambda: client.files.upload(file=io.BytesIO(data), config={"mime_type": mime})
        )
        deadline = time.monotonic() + REQUEST_TIMEOUT
        while getattr(uploaded.state, "name", uploaded.state) == "PROCESSING":
            if time.monotonic() > deadline:
                raise GeminiError(f"Gemini file {uploaded.name} stayed in PROCESSING")
            time.sleep(2)
            uploaded = client.files.get(name=uploaded.name)
        return uploaded

    def ocr(self, data: bytes, suffix: str) -> str:
        """Convert a PDF or image to Markdown, rejecting (near-)empty results."""
        mime = MIME_TYPES[suffix.lower()]
        uploaded = None
        try:
            if len(data) <= INLINE_LIMIT_BYTES:
                part = types.Part.from_bytes(data=data, mime_type=mime)
            else:
                uploaded = self._upload(data, mime)
                part = types.Part.from_uri(file_uri=uploaded.uri, mime_type=mime)
            error: GeminiError | None = None
            for prompt in (OCR_PROMPT, OCR_ALT_PROMPT):
                try:
                    text = self._complete(
                        self.models.ocr_model,
                        [part, types.Part(text=prompt)],
                        system_instruction=OCR_SYSTEM_PROMPT,
                    )
                    match = _FENCE_RE.match(text)
                    text = (match.group(1) if match else text).strip() + "\n"
                    if len("".join(text.split())) < MIN_CONTENT_CHARS:
                        raise GeminiError("Gemini produced (almost) no text")
                    return text
                except GeminiError as exc:
                    error = exc
            raise error
        finally:
            if uploaded is not None:
                self.client.files.delete(name=uploaded.name)

    def describe_image(self, data: bytes, mime: str) -> str:
        parts = [types.Part.from_bytes(data=data, mime_type=mime), types.Part(text=IMAGE_PROMPT)]
        return self._complete(self.models.ocr_model, parts).strip()

    def generate_json(self, system: str, prompt: str) -> str:
        return self._complete(
            self.models.extraction_model,
            [types.Part(text=prompt)],
            system_instruction=system,
            response_mime_type="application/json",
            temperature=0.0,
        )

    def embed(
        self, texts: list[str], *, dim: int, task_type: str = "RETRIEVAL_DOCUMENT"
    ) -> list[list[float]]:
        client = self.client
        config = types.EmbedContentConfig(output_dimensionality=dim, task_type=task_type)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            response = with_retry(
                lambda batch=batch: client.models.embed_content(
                    model=self.models.embedding_model, contents=batch, config=config
                )
            )
            vectors.extend(embedding.values for embedding in response.embeddings)
        if len(vectors) != len(texts):
            raise GeminiError(f"Expected {len(texts)} embeddings, got {len(vectors)}")
        return vectors
