from django.conf import settings


def test_project_settings():
    """The project uses Nepal time, timezone-aware dates and DRF."""
    assert settings.TIME_ZONE == 'Asia/Kathmandu'
    assert settings.USE_TZ is True
    assert 'rest_framework' in settings.INSTALLED_APPS
