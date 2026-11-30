"""Evidence files are private and never served by MEDIA_URL/static routes."""
from pathlib import Path
from django.conf import settings
from django.core.files.storage import FileSystemStorage

class PrivateIssueEvidenceStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(location=Path(settings.BASE_DIR) / "private_issue_evidence")
