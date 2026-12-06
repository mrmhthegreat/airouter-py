"""CLI commands added in the Go-parity release: ``history`` and ``voice``, plus shared helpers.

Python port of ``pkg/clicmd/{history,voice}.go`` and the history helpers in ``helpers.go``.
"""
from __future__ import annotations

import argparse
import json as _json
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional

from .router_history import HistoryOptions
from .types import (
    DEFAULT_TENANT_ID,
    Attachment,
    CloneVoiceRequest,
    HistoryDelete,
    HistoryQuery,
    VoiceSample,
)


def history_from_env() -> HistoryOptions:
    """Whether the CLI and the server save request history. ON by default (the whole point of the
    command line tool and server is to keep a record); ``AIROUTER_HISTORY=off`` turns it off and
    ``AIROUTER_HISTORY_RETENTION=90d`` deletes entries older than that."""
    o = HistoryOptions(enabled=True)
    if os.environ.get("AIROUTER_HISTORY", "").strip().lower() in ("off", "0", "false", "no"):
        o.enabled = False
    v = os.environ.get("AIROUTER_HISTORY_RETENTION", "").strip()
    if v:
        try:
            o.retention = parse_age(v)
        except ValueError:
            pass
    return o


def parse_age(s: str) -> float:
    """Read ``90d``, ``2w``, ``36h``, ``30m`` or ``45s`` as seconds."""
    t = s.strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhdw])", t)
    if not m or float(m.group(1)) <= 0:
        raise ValueError(f"{s!r} is not an age: use 90d, 2w, 36h or 30m")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]


def parse_duration(s: str) -> float:
    """Read ``5s``, ``500ms``, ``2m`` (or a bare number of seconds) as seconds."""
    t = s.strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h)?", t)
    if not m:
        raise SystemExit(f"{s!r} is not a duration: use 5s, 500ms or 2m")
    return float(m.group(1)) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 1}[m.group(2)]


def norm_bool_flags(args: list[str], names: list[str]) -> list[str]:
    """Allow Go-style ``-pool-only=false`` / ``-history=true``: rewrite to ``-no-pool-only`` / ``-pool-only``.
    (A bare ``-flag`` never swallows the next argument, like Go's flag package.)"""
    out: list[str] = []
    for a in args:
        done = False
        for n in names:
            for pre in ("-", "--"):
                if a.startswith(f"{pre}{n}="):
                    v = a.split("=", 1)[1].strip().lower()
                    if v in ("true", "1", "yes", "on", "t"):
                        out.append(f"-{n}")
                    elif v in ("false", "0", "no", "off", "f"):
                        out.append(f"-no-{n}")
                    else:
                        raise SystemExit(f"{a}: expected true or false")
                    done = True
        if not done:
            out.append(a)
    return out


def parse_date_ns(v: str) -> int:
    v = (v or "").strip()
    if not v:
        return 0
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            d = datetime.strptime(v.replace("Z", "+0000"), fmt)
        except ValueError:
            continue
        if d.tzinfo is None:
            d = d.astimezone() if False else d.replace(tzinfo=timezone.utc)
        return int(d.timestamp()) * 1_000_000_000
    raise ValueError(f"{v!r} is not a date: use 2026-11-20")


def read_attachments(paths: list[str]) -> list[Attachment]:
    out: list[Attachment] = []
    for p in paths:
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError as e:
            raise SystemExit(f"cannot read {p}: {e.strerror}") from e
        out.append(Attachment(filename=os.path.basename(p), data=data))
    return out


def _when(ns_: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ns_ / 1e9))


def _table(rows: list[list[str]]) -> None:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def cmd_history(args: list[str], open_router, print_error) -> None:
    if not args:
        raise SystemExit("usage: history list|show|rm|purge|conversations [flags]")
    sub, rest = args[0], args[1:]
    p = argparse.ArgumentParser(prog=f"airouter history {sub}", add_help=False)
    p.add_argument("-db", default=os.environ.get("AIROUTER_DB", "") or "airouter.db")
    p.add_argument("-tenant", default=DEFAULT_TENANT_ID)
    for name in ("kind", "provider", "model", "conversation", "status", "q", "since", "until", "before", "older-than"):
        p.add_argument("-" + name, default="")
    p.add_argument("-limit", type=int, default=20)
    p.add_argument("-json", action="store_true")
    p.add_argument("-all", action="store_true")
    ns, pos = p.parse_known_args(rest)
    r = open_router(ns.db)
    pj = lambda v: print(_json.dumps(v, indent=2, ensure_ascii=False))  # noqa: E731
    try:
        if sub == "list":
            q = HistoryQuery(tenant_id=ns.tenant, kind=ns.kind, provider=ns.provider, model=ns.model,
                             conversation_id=ns.conversation, status=ns.status, search=ns.q, limit=ns.limit,
                             since_ns=parse_date_ns(ns.since), until_ns=parse_date_ns(ns.until))
            es, nxt = r.list_history(q)
            if ns.json:
                return pj({"entries": [e.to_dict() for e in es], "next_cursor": nxt})
            rows = [["ID", "TIME", "KIND", "CONVERSATION", "PROVIDER / MODEL", "STATUS", "PROMPT"]]
            for e in es:
                prompt = " ".join(e.prompt.split())
                rows.append([e.id, _when(e.created_ns), e.kind, e.conversation_id, f"{e.provider} / {e.model}", e.status,
                             prompt[:60] + ("…" if len(prompt) > 60 else "")])
            _table(rows)
            if nxt:
                import sys
                print("(more entries: raise -limit, or narrow with -since / -q)", file=sys.stderr)
        elif sub == "show":
            if len(pos) != 1:
                raise SystemExit("usage: history show ID")
            e = r.get_history(ns.tenant, pos[0])
            if ns.json:
                return pj(e.to_dict())
            print(f"{e.id}   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e.created_ns / 1e9))}   {e.kind}   "
                  f"{e.provider} / {e.model}   {e.status}   {e.tokens} tokens, {e.latency_ms}ms")
            if e.conversation_id:
                print("conversation:", e.conversation_id)
            if e.system:
                print(f"\n[system]\n{e.system}")
            for m in e.messages:
                print(f"\n[{m.role}]\n{m.content}")
            for a in e.attachments:
                print(f"  attachment {a.filename} ({a.kind}, {a.size} bytes): {a.handling} {a.note}".rstrip())
            print(f"\n[answer]\n{e.response}" if e.status == "ok" else f"\n[error]\n{e.error}")
            for a in e.attempts:
                print(f"  failed attempt: {a.provider}: {a.error}")
            if e.truncated:
                print("\n(the prompt or answer was cut to the size limit when saved)")
        elif sub in ("rm", "delete"):
            n = r.delete_history(ns.tenant, HistoryDelete(ids=pos, conversation_id=ns.conversation, all=ns.all,
                                                          before_ns=parse_date_ns(ns.before)))
            print(f"deleted {n} entries")
        elif sub == "purge":
            if not getattr(ns, "older_than"):
                raise SystemExit("usage: history purge -older-than 90d   (removes entries of EVERY tenant older than that)")
            n = r.purge_history(parse_age(getattr(ns, "older_than")))
            print(f"purged {n} entries older than {getattr(ns, 'older_than')}")
        elif sub == "conversations":
            cs = r.conversations(ns.tenant, ns.limit)
            if ns.json:
                return pj({"conversations": [c.to_dict() for c in cs]})
            rows = [["CONVERSATION", "ENTRIES", "FIRST", "LAST", "LAST MODEL"]]
            rows += [[c.conversation_id, str(c.entries), _when(c.first_ns), _when(c.last_ns),
                      f"{c.last_provider} / {c.last_model}"] for c in cs]
            _table(rows)
        else:
            raise SystemExit(f"unknown history command {sub!r} (list, show, rm, purge, conversations)")
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print_error(e)
        raise SystemExit(1) from e


def cmd_voice(args: list[str], open_router, print_error) -> None:
    if not args:
        raise SystemExit("usage: voice list | voice clone -name NAME -consent FILE... | voice share|unshare VOICE_ID | voice rm VOICE_ID")
    sub, rest = args[0], args[1:]
    p = argparse.ArgumentParser(prog=f"airouter voice {sub}", add_help=False)
    p.add_argument("-db", default=os.environ.get("AIROUTER_DB", "") or "airouter.db")
    p.add_argument("-tenant", default=DEFAULT_TENANT_ID)
    p.add_argument("-provider", default="")
    p.add_argument("-search", default="")
    p.add_argument("-json", action="store_true")
    p.add_argument("-name", default="")
    p.add_argument("-desc", default="")
    p.add_argument("-consent", action="store_true")
    p.add_argument("-remove-noise", action="store_true")
    p.add_argument("-label", action="append", default=[])
    ns, pos = p.parse_known_args(rest)
    r = open_router(ns.db)
    try:
        if sub == "list":
            vs = r.list_voices(ns.tenant, ns.provider, ns.search)
            if ns.json:
                return print(_json.dumps({"voices": [v.to_dict() for v in vs]}, indent=2, ensure_ascii=False))
            rows = [["VOICE ID", "NAME", "CATEGORY", "PROVIDER", "NOTES"]]
            for v in vs:
                notes = ", ".join(x for x in ("cloned by you" if v.cloned else "", "shared" if v.shared else "",
                                              "own key" if v.own else "") if x)
                rows.append([v.id, v.name, v.category, v.provider, notes])
            _table(rows)
        elif sub == "clone":
            labels = {}
            for kv in ns.label:
                if "=" not in kv:
                    raise SystemExit(f"label {kv!r} must look like gender=female")
                k, v = kv.split("=", 1)
                labels[k] = v
            samples = []
            for path in pos:
                try:
                    with open(path, "rb") as f:
                        samples.append(VoiceSample(os.path.basename(path), f.read()))
                except OSError as e:
                    raise SystemExit(f"cannot read {path}: {e.strerror}") from e
            v = r.clone_voice(CloneVoiceRequest(
                tenant_id=ns.tenant, name=ns.name, description=ns.desc, provider=ns.provider, labels=labels,
                samples=samples, consent_confirmed=ns.consent, remove_background_noise=ns.remove_noise))
            print(f"cloned voice {v.name!r}: {v.id}  (provider {v.provider})")
            if v.requires_verification:
                print("note: ElevenLabs needs a verification step before this voice can be used.")
        elif sub in ("rm", "delete"):
            if len(pos) != 1:
                raise SystemExit("usage: voice rm VOICE_ID")
            r.delete_voice(ns.tenant, pos[0])
            print("deleted")
        elif sub in ("share", "unshare"):
            if len(pos) != 1:
                raise SystemExit(f"usage: voice {sub} VOICE_ID   (operator: let every tenant use a voice you cloned)")
            r.share_voice(ns.tenant, pos[0], sub == "share")
            print(("shared with every tenant: " if sub == "share" else "private again: ") + pos[0])
        else:
            raise SystemExit(f"unknown voice command {sub!r} (list, clone, share, unshare, rm)")
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print_error(e)
        raise SystemExit(1) from e


_: Optional[int] = None
