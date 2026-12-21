"""Knowledge bases: a small, local-first retrieval-augmented-generation layer on top of the router.

It parses documents, cuts them into chunks, embeds them with ONE pinned embedding model per knowledge
base, finds the best chunks for a question (vector search + keyword search, fused) and asks a chat model
to answer from them, with citations::

    import airouter
    from airouter import rag

    c = airouter.open(airouter.Options(db="ai.db"))
    kb = rag.new(c)
    kb.create_kb("default", "Office docs")
    kb.ingest("default", "office-docs", "manual.pdf", open("manual.pdf", "rb").read())
    ans = kb.ask("default", rag.AskRequest(kb="office-docs", question="How do I clear a paper jam?"))
    print(ans.answer, [c.file for c in ans.citations if c.cited])

Everything runs in-process. Vectors live in the same SQLite database as the rest of airouter (or in
memory when the router uses the memory store). Without an embedding provider a knowledge base still
works, with keyword search only; ``reindex`` adds the vectors later.
"""
from .base import (
    KB,
    AskRequest,
    AskResult,
    AskSources,
    BadInputError,
    Chunk,
    Citation,
    DisabledError,
    Doc,
    ExistsError,
    Hit,
    IngestOptions,
    IngestResult,
    ModelChangedError,
    NotFoundError,
    RagError,
    SearchRequest,
    SearchResult,
    Store,
    TooBigError,
    UnsupportedFileError,
    VectorBackend,
    VectorHit,
    VectorPoint,
    Verification,
    VoiceRequest,
    VoiceResult,
)
from .fetch import FetchOptions
from .qdrant import Qdrant
from .service import Service, new
from .store import MemoryStore, SQLStore
from .verify import numbers_grounded, unsupported_numbers, verify_answer

__all__ = [
    "KB", "AskRequest", "AskResult", "AskSources", "BadInputError", "Chunk", "Citation", "DisabledError", "Doc",
    "ExistsError", "FetchOptions", "Hit", "IngestOptions", "IngestResult", "MemoryStore", "ModelChangedError",
    "NotFoundError", "Qdrant", "RagError", "SQLStore", "SearchRequest", "SearchResult", "Service", "Store",
    "TooBigError", "UnsupportedFileError", "VectorBackend", "VectorHit", "VectorPoint", "Verification",
    "VoiceRequest", "VoiceResult", "new", "numbers_grounded", "unsupported_numbers", "verify_answer",
]
