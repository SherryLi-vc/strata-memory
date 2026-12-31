"""Explicit offline o200k_base reference meter. No cache lookup or downloader."""

import base64
import hashlib
import os
import stat

_TABLE = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def local_meter(path):
    # Do not let a missing vocabulary trigger an implicit network fetch.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != 3613922:
            raise ValueError("VOCAB_UNAVAILABLE")
        raw = f.read(info.st_size + 1)
    if hashlib.sha256(raw).hexdigest() != _TABLE:
        raise ValueError("VOCAB_UNAVAILABLE")
    from tiktoken import Encoding

    ranks = {
        base64.b64decode(piece, validate=True): int(rank) for piece, rank in (line.split() for line in raw.splitlines())
    }
    # Match o200k ordinary text: separate case transitions, short number
    # groups and newline runs. Special-looking text stays ordinary input.
    neutral = r"\p{Lt}\p{Lm}\p{Lo}\p{M}"
    upper = r"[\p{Lu}" + neutral + "]"
    lower = r"[\p{Ll}" + neutral + "]"
    prefix = r"[^\r\n\p{L}\p{N}]?"
    suffix = r"(?i:'s|'t|'re|'ve|'m|'ll|'d)?"
    pattern = "|".join(
        (
            prefix + upper + "*" + lower + "+" + suffix,
            prefix + upper + "+" + lower + "*" + suffix,
            r"\p{N}{1,3}",
            r" ?[^\s\p{L}\p{N}]+[\r\n/]*",
            r"\s*[\r\n]+",
            r"\s+(?!\S)",
            r"\s+",
        )
    )
    encoding = Encoding(name="strata_o200k_ordinary", pat_str=pattern, mergeable_ranks=ranks, special_tokens={})
    return lambda buf: len(encoding.encode_ordinary(buf.decode("utf-8")))
