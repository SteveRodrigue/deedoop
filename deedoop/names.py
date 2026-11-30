"""File names that are not valid UTF-8 (rule SC7: validate at the edge).

Linux file names are bytes. Python hands a name that is not valid UTF-8 (an
old Windows or Mac backup, a tar made with another code page) to us as a
``str`` holding "surrogate escapes", and SQLite, JSON and the web pages cannot
store or show those: one such name used to fail a whole scan with
``UnicodeEncodeError: ... surrogates not allowed``.

* Inside an archive, deedoop only reads, so a member keeps its place under a
  readable name: its bytes are read as Windows-1252, the code page of most old
  Windows backups, or Latin-1 where a byte has no Windows-1252 meaning (every
  byte is Latin-1). See ``readable``.
* On disk, deedoop may later move or delete the file by its stored name, and a
  readable name no longer leads back to the real one, so such a file or folder
  is skipped with a warning instead (SC2: never act on a guessed path). The
  warning shows the odd bytes as ``\\xNN``. See ``escaped``.
"""

from __future__ import annotations


def is_clean(name: str) -> bool:
    """True when ``name`` can be stored and shown as it is."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _lone(ch: str) -> str:
    return f"\\u{ord(ch):04x}"


def readable(name: str) -> str:
    """``name`` as storable text: a run of bytes that were not UTF-8 is read as
    Windows-1252, else Latin-1 (``caf\\udce9`` becomes ``café``); any other lone
    surrogate (a JSON ``\\ud800`` escape, UTF-16 junk) is written as ``\\udNNN``.
    Clean names come back unchanged."""
    if is_clean(name):
        return name

    def text(b: bytearray) -> str:
        try:
            return b.decode("cp1252")
        except UnicodeDecodeError:  # 0x81, 0x8d, 0x8f, 0x90, 0x9d
            return b.decode("latin-1")

    out, raw = [], bytearray()
    for ch in name:
        if "\udc80" <= ch <= "\udcff":  # a byte Python could not decode
            raw.append(ord(ch) - 0xDC00)
            continue
        if raw:
            out.append(text(raw))
            raw.clear()
        out.append(_lone(ch) if "\ud800" <= ch <= "\udfff" else ch)
    if raw:
        out.append(text(raw))
    return "".join(out)


def escaped(name: str) -> str:
    """``name`` for a log line, with each byte that was not UTF-8 as ``\\xNN``
    so the person can find the exact file (``caf\\xe9``)."""
    if is_clean(name):
        return name
    return "".join(f"\\x{ord(ch) - 0xDC00:02x}" if "\udc80" <= ch <= "\udcff"
                   else _lone(ch) if "\ud800" <= ch <= "\udfff" else ch for ch in name)
