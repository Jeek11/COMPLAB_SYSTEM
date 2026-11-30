"""Embed the DTC logo in the email header, not as a downloaded attachment.

This avoids fetching private LAN IP addresses from Gmail.  The image uses
a CID referenced by the common email HTML header and is marked inline
without a filename, so Gmail has less reason to show it at the bottom.
"""
from pathlib import Path
from email.mime.image import MIMEImage

from django.conf import settings

LOGO_CID = 'compulab-dtc-logo'


def attach_email_logo(email_message):
    """Attach the circular school seal as an inline MIME related resource."""
    path = Path(settings.BASE_DIR) / 'static' / 'img' / 'compulab-email-logo.png'
    if not path.is_file():
        raise FileNotFoundError('CompuLab email header logo not found: ' + str(path))

    # Django EmailMultiAlternatives creates a multipart/related wrapper
    # when mixed_subtype is 'related'.  HTML and CID image stay together.
    email_message.mixed_subtype = 'related'
    part = MIMEImage(path.read_bytes(), _subtype='png')
    part.add_header('Content-ID', '<' + LOGO_CID + '>')
    # IMPORTANT: no filename parameter (not an attachment to download).
    part.add_header('Content-Disposition', 'inline')
    part.add_header('X-Attachment-Id', LOGO_CID)
    email_message.attach(part)
    return email_message
