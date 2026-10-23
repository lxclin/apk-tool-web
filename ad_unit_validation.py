"""Normalize ID text without treating masked diagnostic strings as ad units."""
import re

ADMOB_UNIT = re.compile(r'ca-app-pub-\d{16}/\d{10}', re.I)
MAX_UNIT = re.compile(r'[a-fA-F0-9]{16}')


def normalize_ad_unit_id(value):
    text = str(value or '').strip().replace(r'\/', '/')
    if (not text or any(marker in text for marker in ('*', '…', '...', '\\'))
            or re.search(r'\[(?:redacted|masked)\]', text, re.I)):
        return ''
    # Other platforms have different formats. Only apply AdMob's published
    # shape to its own prefix; do not rewrite arbitrary LevelPlay placements.
    if text.casefold().startswith('ca-app-pub-') and not ADMOB_UNIT.fullmatch(text):
        return ''
    return text
