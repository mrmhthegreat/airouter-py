"""ElevenLabs: client, voice resolution, tenant privacy, cloning, speak/transcribe routing."""
from __future__ import annotations


import pytest

from airouter import elevenlabs as el
from airouter.types import (
    BadRequestError, CloneVoiceRequest, ErrConsentRequired, ErrVoiceCloneNotAllowed, ErrVoiceNotFound,
    SpeakRequest, Tenant, TranscribeRequest, VoiceSample, VoiceSettings,
)
from conftest import add_provider

RACHEL = "21m00Tcm4TlvDq8ikWAM"   # 20 chars: looks like a voice id
CLONE = "cLoNeVoIcE0123456789"


def eleven(mock):
    """An ElevenLabs-looking provider that points at the mock (detection is by 'elevenlabs.io')."""
    return mock.url + "/elevenlabs.io"


def make_server(mock, voices=None, *, clone_id=CLONE, clone_name="Me"):
    voices = voices if voices is not None else [
        {"voice_id": RACHEL, "name": "Rachel", "category": "premade", "labels": {"accent": "american"}},
        {"voice_id": "AAAAAAAAAAAAAAAAAAAA", "name": "Rachel - Calm", "category": "premade"},
        {"voice_id": "BBBBBBBBBBBBBBBBBBBB", "name": "Adam", "category": "premade"},
    ]
    state = {"voices": list(voices), "deleted": []}

    def h(path, body):
        if path.startswith("/elevenlabs.io"):
            path = path[len("/elevenlabs.io"):]
        if path.startswith("/v2/voices"):
            return 200, {"voices": state["voices"], "has_more": False}
        if path.startswith("/v1/text-to-speech/"):
            return 200, b"\x00\x01" * 200  # raw pcm
        if path == "/v1/voices/add":
            state["voices"].append({"voice_id": clone_id, "name": clone_name, "category": "cloned"})
            return 200, {"voice_id": clone_id, "requires_verification": False}
        if path.startswith("/v1/voices/"):
            state["deleted"].append(path.rsplit("/", 1)[1])
            return 200, {}
        if path == "/v1/speech-to-text":
            return 200, {"text": "hello transcribed", "language_code": "en"}
        return 404, {"detail": "nope"}
    mock.handler = h
    return state


def test_client_speak_voices_pagination_and_errors(mock):
    pages = [{"voices": [{"voice_id": "a", "name": "A"}], "has_more": True, "next_page_token": "T2"},
             {"voices": [{"voice_id": "b", "name": "B"}], "has_more": False}]
    mock.handler = lambda path, body: (200, pages.pop(0))
    c = el.Client("KEY", mock.url)
    assert [v.voice_id for v in c.voices("x")] == ["a", "b"]
    assert "next_page_token=T2" in mock.paths[1] and "search=x" in mock.paths[0]
    assert mock.headers[0]["xi-api-key"] == "KEY"

    mock.handler = lambda path, body: (404, {"detail": {"message": "A voice with this id does not exist"}})
    with pytest.raises(el.APIError) as ei:
        c.speak(el.SpeakOptions(voice_id="zzz", text="hi"))
    assert ei.value.is_voice_not_found()
    with pytest.raises(ValueError):
        c.speak(el.SpeakOptions(voice_id="", text="hi"))


def test_speak_by_id_name_and_default_voice(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts", model="eleven_flash_v2_5")
    by_id = r.speak(SpeakRequest(text="hi", voice=RACHEL, format="wav"))
    assert by_id.provider == "el" and by_id.format == "wav" and by_id.audio[:4] == b"RIFF" and by_id.voice == RACHEL
    assert mock.paths[-1].startswith("/elevenlabs.io/v1/text-to-speech/" + RACHEL)
    assert "output_format=pcm_24000" in mock.paths[-1]
    assert mock.requests[-1]["model_id"] == "eleven_flash_v2_5"

    by_name = r.speak(SpeakRequest(text="hi", voice="adam", format="mp3"))   # case-insensitive
    assert by_name.voice == "Adam" and "BBBBBBBBBBBBBBBBBBBB" in mock.paths[-1] and "output_format=mp3_44100_128" in mock.paths[-1]
    assert by_name.format == "mp3" and by_name.content_type == "audio/mpeg"

    default = r.speak(SpeakRequest(text="hi"))  # first premade voice
    assert default.voice == "Rachel"


def test_name_resolution_exact_beats_substring_and_ambiguity_fails(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    assert r.speak(SpeakRequest(text="x", voice="Rachel")).voice == "Rachel"            # exact match wins
    with pytest.raises(ErrVoiceNotFound):
        r.speak(SpeakRequest(text="x", voice="rach"))                                    # ambiguous substring
    assert r.speak(SpeakRequest(text="x", voice="calm")).voice == "Rachel - Calm"        # unique substring


def test_voice_settings_model_and_language_are_sent(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    r.speak(SpeakRequest(text="hi", voice=RACHEL, model="eleven_v3", language="de",
                         voice_settings=VoiceSettings(stability=0.3, speed=1.1)))
    b = mock.requests[-1]
    assert b["model_id"] == "eleven_v3" and b["language_code"] == "de"
    assert b["voice_settings"] == {"stability": 0.3, "speed": 1.1}


def test_unknown_voice_does_not_pause_provider(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    for _ in range(4):
        with pytest.raises(ErrVoiceNotFound):
            r.speak(SpeakRequest(text="x", voice="Nobody"))
    assert r.speak(SpeakRequest(text="x", voice="Adam")).provider == "el"   # still healthy


def test_elevenlabs_voice_is_never_sent_to_other_tts_providers(make_router, mock, mock2):
    make_server(mock)
    mock2.handler = lambda p, b: (400, {"error": {"message": "unknown voice"}})
    r = make_router()
    add_provider(r, mock2, "groq-like", category="tts", priority=1)       # better priority, cannot speak it
    add_provider(r, eleven(mock), "el", category="tts", priority=50)
    assert r.speak(SpeakRequest(text="x", voice=RACHEL)).provider == "el"
    assert r.speak(SpeakRequest(text="x", voice="Adam")).provider == "el"
    assert not mock2.requests                                              # never asked: nothing to pause


def test_clone_requires_consent_and_validates(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    s = [VoiceSample("a.mp3", b"AUDIO")]
    with pytest.raises(ErrConsentRequired):
        r.clone_voice(CloneVoiceRequest(name="Me", samples=s))
    for kw, msg in ((dict(name=""), "name is required"), (dict(name="Me", samples=[]), "1 to 25"),
                    (dict(name="Me", samples=[VoiceSample("e.mp3", b"")]), "empty")):
        base = dict(name="Me", samples=s, consent_confirmed=True); base.update(kw)
        with pytest.raises(BadRequestError, match=msg):
            r.clone_voice(CloneVoiceRequest(**base))
    assert not [p for p in mock.paths if p.endswith("/voices/add")]


def test_clone_speak_list_delete_default_tenant(make_router, mock):
    st = make_server(mock, clone_name="Me")
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    v = r.clone_voice(CloneVoiceRequest(name="Me", samples=[VoiceSample("a.mp3", b"AUDIO")], consent_confirmed=True,
                                        description="my voice"))
    assert (v.id, v.cloned, v.category, v.provider) == (CLONE, True, "cloned", "el")
    listed = {x.id: x for x in r.list_voices()}
    assert listed[CLONE].cloned and not listed[RACHEL].cloned
    assert r.speak(SpeakRequest(text="hi", voice="Me")).voice == "Me"  # by the name the tenant gave it
    r.delete_voice("default", CLONE)
    assert st["deleted"] == [CLONE] and r.store.voice_by_id(CLONE) is None


def test_tenants_never_see_or_speak_each_others_clones(make_router, mock, mock2):
    make_server(mock, clone_name="Alice")
    r = make_router()
    add_provider(r, eleven(mock), "pool-el", category="tts")
    r.tpolicy.allow_shared_voice_clone = True
    for t in ("a", "b"):
        r.create_tenant(Tenant(id=t, name=t))
    r.clone_voice(CloneVoiceRequest(name="Alice", samples=[VoiceSample("a.mp3", b"X")], consent_confirmed=True, tenant_id="a"))
    assert CLONE in {v.id for v in r.list_voices("a")}
    assert CLONE not in {v.id for v in r.list_voices("b")}
    assert CLONE not in {v.id for v in r.list_voices("default")}
    with pytest.raises(ErrVoiceNotFound):
        r.speak(SpeakRequest(text="x", voice=CLONE, tenant_id="b"))
    with pytest.raises(ErrVoiceNotFound):
        r.delete_voice("b", CLONE)
    assert r.speak(SpeakRequest(text="x", voice=CLONE, tenant_id="a")).provider == "pool-el"


def test_tenant_clone_needs_own_key_unless_policy_allows(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "pool-el", category="tts")
    r.create_tenant(Tenant(id="t", name="t"))
    req = CloneVoiceRequest(name="T", samples=[VoiceSample("a.mp3", b"X")], consent_confirmed=True, tenant_id="t")
    with pytest.raises(ErrVoiceCloneNotAllowed):
        r.clone_voice(req)
    add_provider(r, eleven(mock), "own-el", category="tts", tenant_id="t")
    v = r.clone_voice(req)
    assert v.provider == "own-el" and v.own


def test_max_cloned_voices_per_tenant(make_router, mock):
    make_server(mock)
    r = make_router()
    r.tpolicy.max_cloned_voices = 1
    add_provider(r, eleven(mock), "el", category="tts")
    req = lambda n: CloneVoiceRequest(name=n, samples=[VoiceSample("a.mp3", b"X")], consent_confirmed=True)
    r.clone_voice(req("one"))
    with pytest.raises(BadRequestError, match="at most 1 cloned voices"):
        r.clone_voice(req("two"))


def test_share_voice_lets_all_tenants_use_operator_clone(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    r.create_tenant(Tenant(id="t", name="t"))
    r.clone_voice(CloneVoiceRequest(name="House", samples=[VoiceSample("a.mp3", b"X")], consent_confirmed=True))
    r.share_voice("default", CLONE, True)
    assert CLONE in {v.id for v in r.list_voices("t")}
    assert r.speak(SpeakRequest(text="x", voice=CLONE, tenant_id="t")).provider == "el"
    r.share_voice("default", CLONE, False)
    with pytest.raises(ErrVoiceNotFound):
        r.speak(SpeakRequest(text="x", voice=CLONE, tenant_id="t"))
    with pytest.raises(BadRequestError, match="only the operator"):
        r.store.save_voice(__import__("airouter").types.VoiceRecord(voice_id="V" * 20, tenant_id="t", provider_id=1, name="n"))
        r.share_voice("t", "V" * 20, True)


def test_transcribe_via_elevenlabs(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="stt", model="scribe_v1")
    out = r.transcribe(TranscribeRequest(audio=b"RIFFxxxxWAVE", filename="a.wav"))
    assert (out.text, out.language, out.provider) == ("hello transcribed", "en", "el")
    assert mock.paths[-1] == "/elevenlabs.io/v1/speech-to-text"


def test_empty_text_is_a_bad_request_not_a_crash(make_router, mock):
    r = make_router()
    add_provider(r, mock, category="tts")
    with pytest.raises(BadRequestError, match="text is required"):
        r.speak(SpeakRequest(text="  "))
