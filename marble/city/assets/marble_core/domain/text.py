"""Pure text helpers shared by the pass steps and the libraries they use.

Zero I/O: enforced by test_hex_boundaries.py.
"""


def clip(text, limit, tail=False):
    """text on one line, cut at a word boundary to at most limit characters. The cut
    side gets "...": the start with tail=True (the end of an error is its news)."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    if tail:
        return "... " + text[len(text) - limit:].partition(" ")[2]
    return text[:limit].rpartition(" ")[0] + " ..."
