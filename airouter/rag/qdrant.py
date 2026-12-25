"""Keeping vectors in a Qdrant server, over its REST API."""
from __future__ import annotations

import threading
from typing import Any, Optional

import requests

from .base import RagError, VectorBackend, VectorHit, VectorPoint


class QdrantError(RagError):
    status = 502

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__("qdrant: " + message)
        self.code = code


class Qdrant(VectorBackend):
    """One collection per vector size (``<prefix>_d<dims>``) holds every tenant and knowledge base; each point
    carries the tenant/knowledge-base key, the document id and the labels as its payload, and every query filters
    on that key. Give each airouter database its own prefix when several share one Qdrant."""

    name = "qdrant"
    BATCH = 200

    def __init__(self, url: str, api_key: str = "", prefix: str = "", session: Optional[requests.Session] = None) -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.prefix = prefix or "airouter_rag"
        self.session = session or requests.Session()
        self._mu = threading.Lock()
        self._ready: set[str] = set()

    def _coll(self, dims: int) -> str:
        return f"{self.prefix}_d{dims}"

    def _do(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        try:
            resp = self.session.request(method, self.url + path, json=body, timeout=45,
                                        headers={"api-key": self.api_key} if self.api_key else {})
        except requests.RequestException as e:
            raise QdrantError(f"not reachable ({type(e).__name__})") from e
        if resp.status_code // 100 != 2:
            raise QdrantError(f"{method} {path}: status {resp.status_code}: {resp.text.strip()[:300]}", resp.status_code)
        try:
            return resp.json()
        except ValueError as e:
            raise QdrantError("bad answer") from e

    def _ensure(self, dims: int) -> None:
        """Create the collection and its payload indexes once."""
        c = self._coll(dims)
        with self._mu:
            if c in self._ready:
                return
        try:
            self._do("PUT", f"/collections/{c}", {"vectors": {"size": dims, "distance": "Cosine"}})
        except QdrantError as e:
            if e.code != 409:  # 409: it exists already
                raise
        for f in ("kb_key", "doc_id"):
            self._do("PUT", f"/collections/{c}/index?wait=true", {"field_name": f, "field_schema": "keyword"})
        with self._mu:
            self._ready.add(c)

    @staticmethod
    def _filter(tenant: str, kb: str, extra: Optional[dict[str, str]] = None) -> dict[str, Any]:
        must = [{"key": "kb_key", "match": {"value": f"{tenant}/{kb}"}}]
        must += [{"key": "meta." + k, "match": {"value": v}} for k, v in (extra or {}).items()]
        return {"must": must}

    def upsert(self, tenant: str, kb: str, dims: int, points: list[VectorPoint]) -> None:
        if not points:
            return
        self._ensure(dims)
        for i in range(0, len(points), self.BATCH):
            self._do("PUT", f"/collections/{self._coll(dims)}/points?wait=true", {"points": [
                {"id": p.id, "vector": p.vec, "payload": {
                    "kb_key": f"{tenant}/{kb}", "doc_id": p.doc_id, **({"meta": p.meta} if p.meta else {})}}
                for p in points[i:i + self.BATCH]]})

    def search(self, tenant: str, kb: str, dims: int, vec: list[float], n: int,
               filter: dict[str, str]) -> list[VectorHit]:
        try:
            res = self._do("POST", f"/collections/{self._coll(dims)}/points/search", {
                "vector": vec, "limit": n, "filter": self._filter(tenant, kb, filter),
                "with_payload": False, "with_vector": False})
        except QdrantError as e:
            if e.code == 404:  # no collection of this size yet: nothing was ever stored
                return []
            raise
        return [VectorHit(int(h["id"]), float(h["score"])) for h in res.get("result") or []
                if isinstance(h.get("id"), int)]

    def _delete(self, dims: int, flt: dict[str, Any]) -> None:
        try:
            self._do("POST", f"/collections/{self._coll(dims)}/points/delete?wait=true", {"filter": flt})
        except QdrantError as e:
            if e.code != 404:
                raise

    def delete_doc(self, tenant: str, kb: str, dims: int, doc: str) -> None:
        f = self._filter(tenant, kb)
        f["must"].append({"key": "doc_id", "match": {"value": doc}})
        self._delete(dims, f)

    def delete_kb(self, tenant: str, kb: str, dims: int) -> None:
        self._delete(dims, self._filter(tenant, kb))
