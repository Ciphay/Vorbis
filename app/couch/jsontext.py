"""JSON text that can always be written as UTF-8.

File system names in a broken encoding (old archives, Latin-1 on NTFS) come out of
os.listdir/os.fsdecode with lone surrogates (\\udc80…\\udcff). json.dumps(ensure_ascii=False)
leaves them in place, and writing as UTF-8 (file, pipe, WebKit) then fails with
UnicodeEncodeError. In that case the whole text comes out as \\u escapes: json.loads returns
the same name, and os.fsencode turns it back into the original bytes (2026-10-18/21).
"""
from __future__ import annotations

import json
from typing import Any


def dumps(obj: Any, **kwargs: Any) -> str:
    """Like json.dumps(obj, ensure_ascii=False, **kwargs), only without surrogates in the result."""
    kwargs.pop("ensure_ascii", None)
    text = json.dumps(obj, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(obj, ensure_ascii=True, **kwargs)
    return text
