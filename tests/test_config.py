from app.config import Settings, settings


def test_gemini_requires_key_and_model():
    assert not Settings(gemini_api_key="", gemini_model="").gemini_enabled
    assert not Settings(gemini_api_key="key", gemini_model="").gemini_enabled
    assert not Settings(gemini_api_key="", gemini_model="model").gemini_enabled
    assert Settings(gemini_api_key="key", gemini_model="model").gemini_enabled


def test_test_run_has_integrations_disabled():
    assert not settings.gemini_enabled
    assert not settings.smtp_enabled
    assert not settings.razorpay_enabled
    assert not settings.google_enabled
