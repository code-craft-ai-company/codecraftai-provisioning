"""
    .. module:: pvetagtranslator
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: PveTagTranslator — converts neutral tag dicts to and from
               the Proxmox semicolon-delimited tag string list.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Dict, List


# Characters a tag may carry unescaped; '_' introduces an escape and '+'
# separates the key from the value.
_PLAIN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")

# Separator between the encoded key and value.
_KEY_VALUE_SEPARATOR = "+"


def _encode_part(*, text: str, leading: bool) -> str:
    """
        Escape a tag key or value into the Proxmox tag character set.

        Every byte outside ``[a-z0-9-.]`` (upper-case letters included, as
        Proxmox compares tags case-insensitively) becomes ``_<hex>``.

        :param text: The key or value.
        :param leading: ``True`` for the key, whose first character must be
            ``[a-z0-9_]``.

        :returns: The escaped text.
    """
    out: List[str] = []
    for index, char in enumerate(text):
        plain = char in _PLAIN_CHARS
        if leading and index == 0 and char in "-.":
            plain = False
        if plain:
            out.append(char)
            continue
        for byte in char.encode("utf-8"):
            out.append("_{:02x}".format(byte))
    rtnval = "".join(out)
    return rtnval


def _decode_part(*, text: str) -> str:
    """
        Reverse :func:`_encode_part`.

        :param text: The escaped text.

        :returns: The original key or value.
    """
    raw = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        escape = text[index + 1:index + 3]
        is_escape = (char == "_" and len(escape) == 2
                     and all(c in "0123456789abcdef" for c in escape))
        if is_escape:
            raw.append(int(text[index + 1:index + 3], 16))
            index = index + 3
            continue
        raw.extend(char.encode("utf-8"))
        index = index + 1
    rtnval = raw.decode("utf-8", errors="replace")
    return rtnval


class PveTagTranslator:
    """
        Translates between the neutral tag representation — a flat
        ``{key: value}`` dict — and Proxmox tags.

        Proxmox tags must match ``[a-z0-9_][a-z0-9_+.-]*``, so each
        neutral pair is encoded as ``<key>+<value>`` with every other
        character escaped as ``_<hex>``.  Round-tripping
        ``from_pve(to_pve(tags))`` recovers the neutral tags; the
        ``key=value`` tags of earlier releases are still decoded.
    """

    @staticmethod
    def to_pve(*, neutral_tags: Dict[str, str]) -> List[str]:
        """
            Encode a neutral tag dict into legal Proxmox tags.

            :param neutral_tags: A flat ``{key: value}`` dict of tag pairs.

            :returns: A list of ``<key>+<value>`` tags, one per neutral tag.
        """
        rtnval: List[str] = []
        if neutral_tags is None:
            return rtnval
        for key, value in neutral_tags.items():
            rtnval.append("{}{}{}".format(
                _encode_part(text=str(key), leading=True),
                _KEY_VALUE_SEPARATOR,
                _encode_part(text=str(value), leading=False)))
        return rtnval

    @staticmethod
    def from_pve(*, pve_tags: List[str]) -> Dict[str, str]:
        """
            Decode Proxmox tags back into a neutral tag dict.

            Tags that are neither ``<key>+<value>`` nor the legacy
            ``key=value`` form (the venue's ownership tags, operator tags)
            are skipped.

            :param pve_tags: A list of Proxmox tags.

            :returns: A flat ``{key: value}`` dict of tag pairs.
        """
        rtnval: Dict[str, str] = {}
        if pve_tags is None:
            return rtnval
        for token in pve_tags:
            if token is None or len(token) == 0:
                continue
            if _KEY_VALUE_SEPARATOR in token:
                key, _, value = token.partition(_KEY_VALUE_SEPARATOR)
                rtnval[_decode_part(text=key)] = _decode_part(text=value)
            elif "=" in token:
                key, _, value = token.partition("=")
                rtnval[key] = value
        return rtnval
