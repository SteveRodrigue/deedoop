"""File names that are not valid UTF-8 (rule SC7: validate at the edge).

Linux file names are bytes. Python hands a name that is not valid UTF-8 (an
old Windows or Mac backup, a tar made with another code page) to us as a
``str`` holding "surrogate escapes", and SQLite, JSON and the web pages cannot
store or show those: one such name used to fail a whole scan with
``UnicodeEncodeError: ... surrogates not allowed``.

* Inside an archive, deedoop only reads, so a member keeps its place under a
  readable name: each byte that is not UTF-8 is written as ``\\xNN``
  (``café`` in Latin-1 becomes ``caf\\xe9``).
* On disk, deedoop may later move or delete the file by its stored name, and a
  readable name no longer leads back to the real one, so such a file or folder
  is skipped with a warning instead (SC2: never act on a guessed path).
"""

from __future__ import annotations


def is_clean(name: str) -> bool:
    """True when ``name`` can be stored and shown as it is."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def readable(name: str) -> str:
    """``name`` with every byte that is not UTF-8 written as ``\\xNN``, and any
    other lone surrogate as ``\\udNNN``. Clean names come back unchanged."""
    if is_clean(name):
        return name
    out = []
    for ch in name:
        if "\udc80" <= ch <= "\udcff":  # a byte Python could not decode
            out.append(f"\\x{ord(ch) - 0xDC00:02x}")
        elif "\ud800" <= ch <= "\udfff":  # a lone surrogate (from a JSON escape, UTF-16 junk)
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)
