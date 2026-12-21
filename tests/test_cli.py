"""The command line: version, ask with attachments, history, tenant caps, provider caps, voices."""
from __future__ import annotations

import json

import pytest

from airouter import cli
from airouter.cli_ext import parse_age, parse_date_ns
from conftest import add_provider  # noqa: F401  (fixtures)
from test_attachments import PNG


@pytest.fixture
def env(tmp_path, monkeypatch, mock):
    monkeypatch.setenv("AIROUTER_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("AIROUTER_SECRET", "test-secret")
    monkeypatch.delenv("AIROUTER_HISTORY", raising=False)
    run(["provider", "add", "-name", "chat", "-kind", "openai", "-base-url", mock.url, "-key", "k",
         "-model", "gpt-4o-mini", "-caps", "vision"], quiet=True)
    return mock


def run(argv, quiet=False):
    rc = cli.main(argv)
    assert rc in (0, None), f"{argv} exited {rc}"


def out(capsys, argv):
    capsys.readouterr()
    run(argv)
    return capsys.readouterr().out


def test_version(capsys):
    assert out(capsys, ["version"]).startswith("airouter 0.")
    assert out(capsys, ["--version"]).startswith("airouter ")


def test_ask_with_file_and_history_roundtrip(env, capsys, tmp_path):
    img = tmp_path / "cat.png"
    img.write_bytes(PNG)
    txt = tmp_path / "n.txt"
    txt.write_text("some notes")
    env.reply = "a cat"
    assert "a cat" in out(capsys, ["ask", "-f", str(img), "-f", str(txt), "-conversation", "c1", "what is this"])
    parts = env.requests[-1]["messages"][0]["content"]
    assert any(p["type"] == "image_url" for p in parts) and "some notes" in parts[0]["text"]

    listing = out(capsys, ["history", "list"])
    assert "c1" in listing and "what is this" in listing and "chat / gpt-4o-mini" in listing
    data = json.loads(out(capsys, ["history", "list", "-json"]))
    hid = data["entries"][0]["id"]
    shown = out(capsys, ["history", "show", hid])
    assert "[answer]\na cat" in shown and "attachment cat.png (image" in shown
    assert "c1" in out(capsys, ["history", "conversations"])

    env.reply = "ok"
    out(capsys, ["ask", "-conversation", "c1", "-history", "3", "and now?"])
    sent = [m["content"] for m in env.requests[-1]["messages"]]
    assert sent[0].startswith("what is this") and sent[1] == "a cat" and sent[-1] == "and now?"

    assert out(capsys, ["history", "rm", "-conversation", "c1"]).startswith("deleted 2")


def test_no_history_flag_and_env(env, capsys, monkeypatch):
    out(capsys, ["ask", "-no-history", "secret"])
    assert json.loads(out(capsys, ["history", "list", "-json"]))["entries"] == []
    monkeypatch.setenv("AIROUTER_HISTORY", "off")
    out(capsys, ["ask", "hello"])
    monkeypatch.delenv("AIROUTER_HISTORY")
    assert json.loads(out(capsys, ["history", "list", "-json"]))["entries"] == []


def test_history_rm_requires_a_filter(env, capsys):
    out(capsys, ["ask", "x"])
    with pytest.raises(SystemExit):
        cli.main(["history", "rm"])


def test_tenant_add_cap_list(env, capsys):
    assert "API key (shown once): air_" in out(capsys, ["tenant", "add", "acme", "-limit", "5", "-pool-only"])
    assert "acme\tUTC\t5\tpool only\ton" in out(capsys, ["tenant", "list"])
    assert out(capsys, ["tenant", "cap", "acme", "-limit", "9", "-no-pool-only", "-no-history"]).strip() == 'tenant "acme": 9/day'
    row = [l for l in out(capsys, ["tenant", "list"]).splitlines() if l.startswith("acme")][0]
    assert row.split("\t")[2:5] == ["9", "all", "off"]
    assert "DISABLED" in out(capsys, ["tenant", "cap", "acme", "-disable"])
    assert "DISABLED" not in out(capsys, ["tenant", "cap", "acme", "-enable"])
    with pytest.raises(SystemExit):
        cli.main(["tenant", "cap", "ghost", "-limit", "1"])


def test_provider_caps_command(env, capsys):
    assert "caps=['vision']" in out(capsys, ["provider", "caps", "1"])
    assert "text only" in out(capsys, ["provider", "caps", "1", "none"])
    assert "caps=[]" in out(capsys, ["provider", "caps", "1"])
    assert "automatic" in out(capsys, ["provider", "caps", "1", "auto"])
    assert "vision (guessed)" in out(capsys, ["provider", "list"])  # gpt-4o-mini is recognised by name


def test_serve_history_flags_parse(env, monkeypatch):
    captured = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(app=app, **kw))
    run(["serve", "-addr", ":9999", "-no-history", "-history-retention", "30d"])
    r = captured["app"].state.router
    assert r._hist.opts.enabled is False and r._hist.opts.retention == 30 * 86400 and captured["port"] == 9999


@pytest.mark.parametrize("s,sec", [("90d", 90 * 86400), ("2w", 14 * 86400), ("36h", 36 * 3600), ("30m", 1800)])
def test_parse_age(s, sec):
    assert parse_age(s) == sec


@pytest.mark.parametrize("bad", ["", "abc", "0d", "-3d", "5"])
def test_parse_age_rejects(bad):
    with pytest.raises(ValueError, match="not an age"):
        parse_age(bad)


def test_parse_date():
    assert parse_date_ns("2026-11-20") == 1795132800 * 10**9
    with pytest.raises(ValueError):
        parse_date_ns("yesterday")


def test_voice_commands_need_elevenlabs(env, capsys):
    with pytest.raises(SystemExit):
        cli.main(["voice", "list"])
    assert "no ElevenLabs provider configured" in capsys.readouterr().err


@pytest.mark.parametrize("addr,expect", [(":8080", ("0.0.0.0", 8080)), ("8080", ("0.0.0.0", 8080)),
                                         ("127.0.0.1:9000", ("127.0.0.1", 9000)), ("[::1]:7000", ("::1", 7000))])
def test_split_addr(addr, expect):
    assert cli.split_addr(addr) == expect


def test_split_addr_rejects_garbage():
    with pytest.raises(SystemExit):
        cli.split_addr("localhost")


def test_me_command_against_live_server(make_router, mock, capsys):
    """`airouter me ...` talks to a real running server with the tenant's own key."""
    import socket
    import threading
    import time as _t
    import uvicorn
    from airouter import server as srv
    from airouter.types import Tenant
    from conftest import add_provider as _add
    r = make_router(history=True)
    _add(r, mock, "pool")
    _, key = r.create_tenant(Tenant(id="me1", name="Me"))
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(srv.new_handler(r, "adm"), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True); th.start()
    while not server.started:
        _t.sleep(0.05)
    try:
        base = ["me", "-url", f"http://127.0.0.1:{port}", "-key", key]
        r.generate(__import__("airouter").Request(prompt="my question", tenant_id="me1", conversation_id="mc"))
        assert "my question" in out(capsys, base + ["history", "-q", "question"])
        assert '"mc"' in out(capsys, base + ["conversations"])
        assert '"no_history": true' in out(capsys, base + ["update", "-history", "off"])
        assert "no_history" not in out(capsys, base + ["update", "-history", "on"])
        with pytest.raises(SystemExit):
            cli.main(base + ["update", "-history", "maybe"])
    finally:
        server.should_exit = True
        th.join(5)


def test_go_style_bool_flags_and_speak_tuning(env, capsys, mock, tmp_path):
    out(capsys, ["tenant", "add", "t1", "-limit", "3", "-pool-only"])
    out(capsys, ["tenant", "cap", "t1", "-pool-only=false", "-history=false"])
    row = [l for l in out(capsys, ["tenant", "list"]).splitlines() if l.startswith("t1")][0].split("\t")
    assert row[3:5] == ["all", "off"]
    out(capsys, ["tenant", "cap", "t1", "-pool-only=true", "-history=true"])
    row = [l for l in out(capsys, ["tenant", "list"]).splitlines() if l.startswith("t1")][0].split("\t")
    assert row[3:5] == ["pool only", "on"]
    with pytest.raises(SystemExit):
        cli.main(["tenant", "cap", "t1", "-pool-only=maybe"])


def test_voice_share_unshare_commands(env, capsys, mock):
    from test_voices import make_server, eleven, CLONE
    make_server(mock, clone_name="House")
    run(["provider", "add", "-name", "el", "-kind", "openai", "-base-url", eleven(mock), "-key", "k",
         "-model", "eleven_multilingual_v2", "-category", "tts"], quiet=True)
    assert "cloned voice 'House'" in out(capsys, ["voice", "clone", "-name", "House", "-consent", str(__file__)])
    assert out(capsys, ["voice", "share", CLONE]).startswith("shared with every tenant")
    assert "shared" in out(capsys, ["voice", "list"])
    assert out(capsys, ["voice", "unshare", CLONE]).startswith("private again")
    assert out(capsys, ["voice", "rm", CLONE]).strip() == "deleted"


def test_speak_voice_settings_and_max_wait_are_sent(env, capsys, mock, tmp_path):
    from test_voices import make_server, eleven, RACHEL
    make_server(mock)
    run(["provider", "add", "-name", "el", "-kind", "openai", "-base-url", eleven(mock), "-key", "k",
         "-model", "eleven_multilingual_v2", "-category", "tts"], quiet=True)
    f = tmp_path / "o.wav"
    run(["speak", "-o", str(f), "-voice", RACHEL, "-stability", "0.4", "-speed", "1.05", "-max-wait", "3s", "hello"])
    assert mock.requests[-1]["voice_settings"] == {"stability": 0.4, "speed": 1.05}
    assert f.read_bytes()[:4] == b"RIFF"


# ---- knowledge, limits, import -----------------------------------------------------


def _cli(*args):
    from airouter import cli
    try:
        return cli.main(list(args)) or 0
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code)
            return 1
        return e.code or 0


def test_knowledge_command_keeps_its_data_between_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIROUTER_DB", str(tmp_path / "k.db"))
    (tmp_path / "hr.md").write_text("# Leave\n\nTwenty days of paid leave.\n")
    assert _cli("knowledge", "create", "Office", "docs") == 0
    assert _cli("knowledge", "add", "office-docs", "hr.md", "missing.md", "-meta", "dep=hr") == 1
    out = capsys.readouterr()
    assert "hr.md: added, 1 chunks" in out.out and "no embedding provider" in out.out and "missing.md: No such file" in out.err
    assert _cli("knowledge", "list") == 0 and "none: keyword search only" in capsys.readouterr().out
    assert _cli("knowledge", "docs", "office-docs") == 0 and "dep=hr" in capsys.readouterr().out
    assert _cli("knowledge", "search", "office-docs", "paid leave", "-filter", "dep=hr", "-k", "1") == 0
    assert "[1] hr.md · Leave" in capsys.readouterr().out
    assert _cli("knowledge", "rm", "office-docs") == 0 and _cli("knowledge", "rm", "office-docs") == 1
    assert _cli("knowledge", "bogus") == 1 and _cli("knowledge") == 1


def test_provider_import_twice_and_shared_limits(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIROUTER_DB", str(tmp_path / "p.db"))
    f = tmp_path / "p.json"
    f.write_text('[{"preset":"groq","model":"m1","api_key":"k1"}]')
    assert _cli("provider", "import", str(f)) == 0
    f.write_text('{"providers":[{"preset":"groq","model":"m1","rpm":9}]}')  # no name, no key: the stored key stays
    assert _cli("provider", "import", str(f)) == 0
    assert _cli("provider", "limits", "1", "-rpd", "50") == 0
    from airouter import cli
    p, = cli._open_router(str(tmp_path / "p.db")).store.list_providers()
    assert (p.name, p.api_key, p.rpm, p.rpd) == ("groq-m1", "k1", 9, 50)
    f.write_text("{}")
    assert _cli("provider", "import", str(f)) == 1 and _cli("provider", "limits", "77", "-rpd", "1") == 1


def test_env_file_in_the_current_folder_is_loaded(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIROUTER_DB", "x")
    monkeypatch.delenv("AIROUTER_DB")
    (tmp_path / ".env").write_text(f"AIROUTER_DB={tmp_path / 'from-env.db'}\n")
    assert _cli("usage") == 0
    assert (tmp_path / "from-env.db").exists()
