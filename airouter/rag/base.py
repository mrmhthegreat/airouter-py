"""Data shapes, limits and errors of the knowledge bases."""
from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..types import AirouterError, _iso_ns

# Limits. They keep one tenant from filling the machine.
MAX_FILE_BYTES = 20 << 20      # one uploaded file
MAX_CHUNKS_PER_DOC = 5_000
MAX_CHUNKS_PER_KB = 100_000
DEFAULT_CHUNK_TOKENS = 400     # about 1,600 characters; fits every common embedding model
MIN_CHUNK_TOKENS = 80
MAX_CHUNK_TOKENS = 1_000
MAX_QUERY_CHARS = 8_000
DEFAULT_TOP_K = 6
MAX_TOP_K = 30
DEFAULT_CONTEXT_TOKENS = 3_000
MAX_META_KEYS = 20
MAX_META_VALUE = 200
_META_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")


class RagError(AirouterError):
    """Base class of the knowledge-base errors. ``status`` is the HTTP code the server answers with."""

    status = 400


class ExistsError(RagError):
    status = 409


class NotFoundError(RagError):
    status = 404

    def __init__(self, message: str = "no such knowledge base or document") -> None:
        super().__init__(message)


class BadInputError(RagError):
    status = 400


class UnsupportedFileError(RagError):
    status = 415


class TooBigError(RagError):
    status = 413


class ModelChangedError(RagError):
    """The embedding model that answered is not the one this knowledge base was built with, so its vectors
    cannot be compared."""

    status = 409


class DisabledError(RagError):
    """The operator switched the feature off (adding pages by address)."""

    status = 403


def clean_meta(m: Optional[dict[str, str]]) -> dict[str, str]:
    """Check labels: at most 20 pairs, keys of letters, digits, _ and -, values up to 200 characters."""
    if not m:
        return {}
    if not isinstance(m, dict):
        raise BadInputError('labels must be a JSON object of text values, like {"department":"hr"}')
    if len(m) > MAX_META_KEYS:
        raise BadInputError(f"at most {MAX_META_KEYS} metadata fields")
    out: dict[str, str] = {}
    for k, v in m.items():
        if not _META_KEY_RE.fullmatch(str(k)):
            raise BadInputError(f"metadata field {k!r} must be 1-40 characters: letters, digits, - or _")
        if not isinstance(v, str):
            raise BadInputError(f"metadata value of {k!r} must be text")
        v = v.strip()
        if len(v) > MAX_META_VALUE:
            raise BadInputError(f"metadata value of {k!r} is longer than {MAX_META_VALUE} characters")
        out[k] = v
    return out


def matches(meta: dict[str, str], want: dict[str, str]) -> bool:
    """Whether ``meta`` has every key=value of ``want``."""
    return all(meta.get(k) == v for k, v in want.items())


def _drop_empty(d: dict[str, Any], keep: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k in keep or v not in ("", 0, 0.0, None, False, [], {})}


@dataclass
class KB:
    """A knowledge base: a set of documents whose chunks share one embedding model."""

    id: str = ""
    tenant_id: str = ""
    name: str = ""
    provider: str = ""   # pinned once the first document is embedded
    model: str = ""
    dims: int = 0
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS
    rev: int = 0         # changes whenever the chunks change
    docs: int = 0
    chunks: int = 0
    created_ns: int = field(default_factory=time.time_ns)
    backend: str = ""    # the external vector database that holds the vectors ("qdrant"), "" = stored locally

    @property
    def keyword_only(self) -> bool:
        """It has documents but no vectors: they were added while no embedding provider was set up."""
        return self.chunks > 0 and not self.model

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({
            "id": self.id, "name": self.name, "embed_provider": self.provider, "embed_model": self.model,
            "dimensions": self.dims, "chunk_tokens": self.chunk_tokens, "documents": self.docs,
            "chunks": self.chunks, "created_at": _iso_ns(self.created_ns), "vector_backend": self.backend,
            "keyword_only": self.keyword_only,
        }, ("id", "name", "chunk_tokens", "documents", "chunks"))


@dataclass
class Doc:
    """One ingested file."""

    id: str = ""
    kb_id: str = ""
    tenant_id: str = ""
    name: str = ""
    kind: str = ""  # pdf | docx | html | markdown | text
    bytes: int = 0
    hash: str = ""
    chunks: int = 0
    created_ns: int = field(default_factory=time.time_ns)
    meta: dict[str, str] = field(default_factory=dict)  # your own labels (department, year ...), to filter searches
    source: str = ""  # the address it was fetched from, when it was added by URL

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({
            "id": self.id, "kb": self.kb_id, "name": self.name, "kind": self.kind, "bytes": self.bytes,
            "hash": self.hash, "chunks": self.chunks, "created_at": _iso_ns(self.created_ns),
            "meta": self.meta, "source": self.source,
        }, ("id", "kb", "name", "kind", "bytes", "hash", "chunks"))


@dataclass
class Chunk:
    """One searchable piece of a document. ``vec`` is little-endian float32 bytes (b"" = no vector)."""

    id: int = 0
    doc_id: str = ""
    doc_name: str = ""
    ord: int = 0
    text: str = ""
    page: int = 0
    section: str = ""
    tokens: int = 0
    vec: bytes = b""
    meta: dict[str, str] = field(default_factory=dict)


@dataclass
class Hit:
    """One search result."""

    chunk: Chunk
    score: float = 0.0      # fused rank score; higher is better
    cosine: float = 0.0     # similarity to the question, -1..1 (0 when not found by vector search)
    keyword: float = 0.0
    relevance: float = 0.0  # the 0-10 score a model gave the passage when reranking was on

    def to_dict(self) -> dict[str, Any]:
        c = self.chunk
        return _drop_empty({
            "id": c.id, "doc_id": c.doc_id, "file": c.doc_name, "ord": c.ord, "text": c.text, "page": c.page,
            "section": c.section, "tokens": c.tokens, "meta": c.meta, "score": self.score, "cosine": self.cosine,
            "keyword": self.keyword, "relevance": self.relevance,
        }, ("id", "doc_id", "file", "ord", "text", "tokens", "score"))


@dataclass
class IngestOptions:
    """The optional settings of one file."""

    meta: dict[str, str] = field(default_factory=dict)  # labels; searches can filter on them
    source: str = ""        # the address it came from; adding the same source again replaces the earlier copy
    # Scanned PDF pages: "" (local tesseract when installed), "off", "tesseract", or "vision" (a vision
    # model through the router; the page pictures are sent to that provider).
    ocr: str = ""
    ocr_language: str = ""  # tesseract language (default eng)
    ocr_provider: str = ""  # pin the provider for ocr="vision"


@dataclass
class IngestResult:
    """What happened to one file."""

    doc: Optional[Doc] = None
    chunks: int = 0
    tokens: int = 0  # estimated embedding tokens used
    skipped: bool = False
    replaced: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({
            "document": self.doc.to_dict() if self.doc else None, "chunks": self.chunks, "tokens": self.tokens,
            "skipped": self.skipped, "replaced": self.replaced, "note": self.note}, ("chunks", "tokens"))


@dataclass
class SearchRequest:
    """A search in one knowledge base."""

    kb: str = ""
    query: str = ""
    k: int = 0               # results (default 6, at most 30)
    mode: str = ""           # hybrid (default) | vector | keyword
    min_score: float = 0.0   # drop vector matches below this cosine similarity (0 = keep all)
    filter: dict[str, str] = field(default_factory=dict)  # only files whose labels have every one of these values
    rerank: bool = False     # a chat model re-scores the best candidates (one more model call)
    rerank_provider: str = ""


@dataclass
class SearchResult:
    hits: list[Hit] = field(default_factory=list)
    mode: str = ""         # the mode that was used
    degraded: str = ""     # why keyword search alone was used, when it was
    chunks: int = 0
    model: str = ""
    reranked: bool = False
    rerank_note: str = ""  # why reranking was skipped, when it was

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({
            "hits": [h.to_dict() for h in self.hits], "mode": self.mode, "degraded": self.degraded,
            "chunks_searched": self.chunks, "embed_model": self.model, "reranked": self.reranked,
            "rerank_note": self.rerank_note}, ("hits", "mode", "chunks_searched"))


@dataclass
class AskRequest:
    """A question to answer from a knowledge base."""

    kb: str = ""
    question: str = ""
    k: int = 0
    mode: str = ""
    min_score: float = 0.0
    filter: dict[str, str] = field(default_factory=dict)
    rerank: bool = False
    rerank_provider: str = ""
    # Make a follow-up question stand alone before searching ("and for part-timers?" becomes a full
    # question), using the earlier turns of the conversation. None: on whenever there are turns.
    rewrite: Optional[bool] = None
    max_context_tokens: int = 0  # how much retrieved text goes to the model (default 3000)
    instructions: str = ""       # added to the built-in grounded prompt (tone, language, format)
    # Chat model settings and history, as in a normal request.
    provider: str = ""
    max_tokens: int = 0
    temperature: Optional[float] = None
    conversation_id: str = ""
    history_turns: int = 0
    no_history: bool = False
    # Check the finished answer with code (see verify_answer): it must cite its sources, and every number in
    # it must appear in the sources it cites. An answer that fails is replaced by verify_fallback and the
    # model's text is kept in AskResult.rejected_answer. With streaming the tokens have already been sent
    # when the check runs: read AskResult.verified and take the text back if it failed.
    verify: bool = False
    verify_fallback: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AskRequest":
        return _from_dict(cls, d)


def _from_dict(cls, d: dict[str, Any]):
    """Build a request dataclass from JSON, refusing values of the wrong type."""
    if not isinstance(d, dict):
        raise BadInputError("invalid JSON body: expected an object")
    kw: dict[str, Any] = {}
    for name, f in cls.__dataclass_fields__.items():
        v = d.get(name)
        if v is None:
            continue
        kind = f.type
        ok = (isinstance(v, bool) if "bool" in kind
              else isinstance(v, (int, float)) and not isinstance(v, bool) if "float" in kind
              else isinstance(v, int) and not isinstance(v, bool) if kind == "int"
              else isinstance(v, dict) if kind.startswith("dict") else isinstance(v, str))
        if not ok:
            raise BadInputError(f"{name} has the wrong type")
        kw[name] = v
    return cls(**kw)


@dataclass
class Citation:
    """The chunk that a numbered source [n] in the answer refers to."""

    n: int = 0
    file: str = ""
    doc_id: str = ""
    page: int = 0
    section: str = ""
    text: str = ""
    score: float = 0.0
    cosine: float = 0.0
    cited: bool = False  # the answer actually refers to it as [n]

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(dict(self.__dict__), ("n", "file", "doc_id", "text", "score", "cited"))


@dataclass
class Verification:
    """The result of checking an answer against the passages it cites."""

    passed: bool = False
    reason: str = ""
    unsupported_numbers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(dict(self.__dict__), ("passed",))


@dataclass
class AskSources:
    """What the answer will be based on, known before the answer text."""

    citations: list[Citation] = field(default_factory=list)
    mode: str = ""
    degraded: str = ""
    rewritten_query: str = ""
    reranked: bool = False
    rerank_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({**self.__dict__, "citations": [c.to_dict() for c in self.citations]}, ("citations", "mode"))


@dataclass
class AskResult:
    """The answer with its sources."""

    answer: str = ""
    citations: list[Citation] = field(default_factory=list)
    grounded: bool = False  # False when nothing was retrieved and no model was asked
    verified: Optional[Verification] = None
    rejected_answer: str = ""  # what the model wrote when verification failed
    mode: str = ""
    degraded: str = ""
    rewritten_query: str = ""  # what was searched when the question was rewritten
    reranked: bool = False
    rerank_note: str = ""
    provider: str = ""
    model: str = ""
    tokens: int = 0
    latency_ms: int = 0
    id: str = ""  # history entry id

    def to_dict(self) -> dict[str, Any]:
        d = {**self.__dict__, "citations": [c.to_dict() for c in self.citations],
             "verified": self.verified.to_dict() if self.verified else None}
        return _drop_empty(d, ("answer", "citations", "grounded", "mode"))


@dataclass
class VoiceRequest:
    """A spoken question. ``ask`` holds the settings of the answer (its question is what was heard)."""

    audio: bytes = b""
    filename: str = ""
    language: str = ""
    voice: str = ""   # text-to-speech voice
    format: str = ""  # wav (default), mp3
    ask: AskRequest = field(default_factory=AskRequest)


@dataclass
class VoiceResult:
    question: str = ""  # what was heard
    result: AskResult = field(default_factory=AskResult)
    audio: bytes = b""
    content_type: str = ""
    speech_error: str = ""  # the answer is still returned as text


@dataclass
class VectorPoint:
    """One chunk's vector going to an external vector database."""

    id: int
    doc_id: str
    meta: dict[str, str]
    vec: list[float]


@dataclass
class VectorHit:
    id: int
    score: float  # cosine similarity


class VectorBackend(ABC):
    """Keeps vectors outside the SQL database, for knowledge bases too big to scan in memory. The text, labels
    and keyword index stay where they are; only the vectors move. Must be safe for concurrent use."""

    name = ""  # stored on the knowledge base, e.g. "qdrant"

    @abstractmethod
    def upsert(self, tenant: str, kb: str, dims: int, points: list[VectorPoint]) -> None:
        """Insert or replace vectors."""
    @abstractmethod
    def search(self, tenant: str, kb: str, dims: int, vec: list[float], n: int,
               filter: dict[str, str]) -> list[VectorHit]:
        """The ``n`` nearest vectors among the documents that have every label in ``filter``."""
    @abstractmethod
    def delete_doc(self, tenant: str, kb: str, dims: int, doc: str) -> None:
        """Remove a document and everything stored with it."""
    @abstractmethod
    def delete_kb(self, tenant: str, kb: str, dims: int) -> None:
        """Remove a knowledge base and everything in it."""


class Store(ABC):
    """Keeps knowledge bases, documents, chunks and vectors. Every method is scoped to one tenant, so one tenant
    can never read another's chunks. Raises NotFoundError / ExistsError for a missing / duplicate id."""

    @abstractmethod
    def create_kb(self, kb: KB) -> None:
        """Add a knowledge base."""
    @abstractmethod
    def get_kb(self, tenant: str, id: str) -> KB:
        """One knowledge base with its counts."""
    @abstractmethod
    def list_kbs(self, tenant: str) -> list[KB]:
        """The knowledge bases of a tenant."""
    @abstractmethod
    def delete_kb(self, tenant: str, id: str) -> None:
        """Remove a knowledge base and everything in it."""
    @abstractmethod
    def add_doc(self, tenant: str, kb: str, d: Doc, chunks: list[Chunk], replace_id: str = "",
                pin: Optional[tuple[str, str, int]] = None) -> None:
        """Store a document with its chunks and set the id of every chunk. ``replace_id`` is deleted in the same
        step; ``pin`` records (provider, model, dims) of the knowledge base, also in the same step."""
    @abstractmethod
    def list_docs(self, tenant: str, kb: str) -> list[Doc]:
        """The documents of a knowledge base."""
    @abstractmethod
    def delete_doc(self, tenant: str, kb: str, doc: str) -> None:
        """Remove a document and everything stored with it."""
    @abstractmethod
    def load(self, tenant: str, kb: str) -> tuple[list[Chunk], int]:
        """Every chunk (with vectors, file names and labels) and the current revision."""
    @abstractmethod
    def rev(self, tenant: str, kb: str) -> int:
        """The current revision; it changes with every write."""
    @abstractmethod
    def replace_vectors(self, tenant: str, kb: str, provider: str, model: str, dims: int,
                        vecs: dict[int, bytes]) -> None:
        """Swap the vectors of the given chunks and pin the new model (reindex)."""
