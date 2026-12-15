"""Strict source decoding shared by the readonly Runtime and SVN history executor."""

import re

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError


_BINARY_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")


def decode_source(data: bytes) -> tuple[str, str]:
    encodings = (
        ("utf-16",)
        if data.startswith((b"\xff\xfe", b"\xfe\xff"))
        else (("utf-8-sig",) if data.startswith(b"\xef\xbb\xbf") else ("utf-8", "gb18030"))
    )
    for encoding in encodings:
        try:
            text = data.decode(encoding)
            if _BINARY_CONTROL.search(text):
                raise CodeKnowledgeError("CODE_SOURCE_BINARY")
            return text, encoding
        except UnicodeError:
            continue
    raise CodeKnowledgeError("CODE_SOURCE_ENCODING_UNSUPPORTED")
