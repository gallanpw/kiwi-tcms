import importlib.util

import pytest


@pytest.fixture(scope="session")
def kiwi_wsgi(tmp_path_factory):
    if not all(importlib.util.find_spec(module) for module in ("django", "tcms")):
        pytest.skip("Kiwi sources and Django dependencies are required on PYTHONPATH")

    from django.conf import settings
    from django.core.management import call_command
    from tcms.settings import common

    root = tmp_path_factory.mktemp("kiwi-wsgi")
    database = root / "kiwi.sqlite3"
    media = root / "uploads"
    overrides = {name: getattr(common, name) for name in vars(common) if name.isupper()}
    overrides.update(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(database)}},
        TEMP_DIR=root, MEDIA_ROOT=str(media), ALLOWED_HOSTS=["kiwi.invalid"], ANONYMOUS_ANALYTICS=False,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
        PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    )
    settings.configure(**overrides)
    from tcms.wsgi import application

    call_command("migrate", verbosity=0, interactive=False)
    assert database.is_file()
    return application, media
