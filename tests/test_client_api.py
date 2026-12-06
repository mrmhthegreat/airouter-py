"""The public ``airouter.open()`` facade exposes everything the Go package does."""
from __future__ import annotations

import airouter


def test_client_exposes_new_api_and_end_to_end(tmp_path, mock):
    c = airouter.open(airouter.Options(db=str(tmp_path / "x.db"), history=airouter.HistoryOptions(enabled=True)))
    p = airouter.ProviderConfig(name="p", kind="openai", base_url=mock.url, model="gpt-4o-mini", api_key="k")
    p.validate(); c.save_provider(p); c.refresh_providers()
    for name in ("embed", "list_history", "get_history", "delete_history", "conversations", "purge_history",
                 "list_voices", "clone_voice", "set_provider_caps", "discover_caps", "tenant_overview",
                 "update_tenant_cap", "set_tenant_history", "share_voice"):
        assert callable(getattr(c, name)), name
    r = c.ask(airouter.Request(prompt="hi", attachments=[airouter.Attachment("n.txt", "", b"note")], conversation_id="k"))
    assert r.text == "hello from mock" and r.id
    assert c.get_history("default", r.id).attachments[0].handling == "text"
    assert c.tenant_overview().cap.used == 1
    c.set_provider_caps(p.id, ["vision"])
    assert c.status()[0].caps == ["vision"]
    c.close()


def test_sqlite_store_persists_history_across_reopen(tmp_path, mock):
    path = str(tmp_path / "persist.db")
    opts = lambda: airouter.Options(db=path, history=airouter.HistoryOptions(enabled=True))  # noqa: E731
    c = airouter.open(opts())
    p = airouter.ProviderConfig(name="p", kind="openai", base_url=mock.url, model="m", api_key="k")
    p.validate(); c.save_provider(p); c.refresh_providers()
    rid = c.ask(airouter.Request(prompt="remember me")).id
    c.close()
    c2 = airouter.open(opts())
    assert c2.get_history("default", rid).prompt == "remember me"
    c2.close()
