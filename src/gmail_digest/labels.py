"""Gmail label helpers. Normalization is deterministic and does NOT translate:
'Work' and 'Công việc' only match if one is listed as an alias in config."""
from __future__ import annotations

import re
import unicodedata


def normalize_label(name: str) -> str:
    """Accent-fold, casefold, collapse whitespace; ignore case/diacritics but keep hierarchy '/'."""
    s = unicodedata.normalize("NFKD", name.replace("đ", "d").replace("Đ", "D"))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\s*/\s*", "/", s.casefold())
    return re.sub(r"\s+", " ", s).strip()
