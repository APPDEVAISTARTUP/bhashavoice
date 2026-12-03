from backend import billing

from test_api import WAV


def test_interpreter_translates_each_side_into_the_other_language(make_user, sarvam):
    c = make_user()
    r = c.post("/api/interpret", json={"audio": WAV, "mime": "audio/wav", "lang_a": "hi-IN", "lang_b": "ta-IN"}).json()
    assert r["side"] == "a" and r["target_language_code"] == "ta-IN" and r["translated_text"] == "translated नमस्ते"
    assert r["audio"] and r["credits_used"] == billing.price("interpret_second", 4.0) + len(r["translated_text"])

    sarvam.stt_lang = "ta-IN"
    r = c.post("/api/interpret", json={"audio": WAV, "mime": "audio/wav", "lang_a": "hi-IN", "lang_b": "ta-IN"}).json()
    assert r["side"] == "b" and r["target_language_code"] == "hi-IN"


def test_interpreter_needs_two_different_languages(make_user, sarvam):
    c = make_user()
    r = c.post("/api/interpret", json={"audio": WAV, "lang_a": "hi-IN", "lang_b": "hi-IN"})
    assert r.status_code == 400


def test_tap_to_talk_side_sets_the_direction(make_user, sarvam):
    c = make_user()
    sarvam.stt_lang = "hi-IN"  # even if detection says Hindi, the button says person 2 (Tamil) spoke
    r = c.post("/api/interpret", json={"audio": WAV, "lang_a": "hi-IN", "lang_b": "ta-IN", "side": "b"}).json()
    assert r["side"] == "b" and r["target_language_code"] == "hi-IN"
