from django.apps import AppConfig

class AccountsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'accounts'

    def ready(self):
        # Connect the PC-unlock audit annotation. The import is intentionally
        # here (not at module scope) so Django models are fully loaded.
        from . import not_in_session_signals  # noqa: F401
        # Project-wide system checks (Python/Django support, deploy hints).
        import compulab.checks  # noqa: F401
