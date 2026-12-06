"""
    .. module:: redactforpersistence
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Recursive redactor for sensitive fields prior to persistence.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re

from typing import Any, List


REDACTED_PLACEHOLDER: str = "<redacted>"

# Field names whose values must never reach disk.  A key is split into
# lower-case words (snake_case, kebab-case, dotted and camelCase) and is
# sensitive when its last word, or its last two words, match (MYT-767): so
# ``auth_token`` and ``adminPassword`` are redacted while
# ``tokens_per_minute`` and ``user_data_present`` are not.  ``user_data`` / ``custom_data`` carry whole
# bootstrap documents (base64 cloud-init with auth keys inside) and are
# never persisted either (MYT-224).
_SENSITIVE_KEY_WORDS: frozenset = frozenset({
    "authkey", "secret", "password", "passwd", "token", "tskey",
    "userdata", "customdata",
})

_SENSITIVE_KEY_WORD_PAIRS: frozenset = frozenset({
    ("auth", "key"), ("private", "key"), ("api", "key"), ("access", "key"),
    ("user", "data"), ("custom", "data"),
})

# Words that mark a secret wherever they appear in the key
# (``secret_access_key``, ``password_hash``).
_SENSITIVE_ANYWHERE_WORDS: frozenset = frozenset({
    "secret", "password", "passwd",
})

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")


# Path fragments that mark a cloud-init ``write_files`` entry as carrying a
# secret in its (innocuously-named) ``content`` field. The auth key or
# connector token is written to one of these files on the target host.
_SENSITIVE_PATH_FRAGMENTS: tuple = (
    "authkey", "auth_key", "tailscale/authkey",
    "twingate/connector", "connector.conf",
)


def _key_words(*, key: Any) -> List[str]:
    """
        Split a dict key into lower-case words.

        :param key: A dict key (any type; non-strings are stringified).

        :returns: The list of words.
    """
    text = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", str(key)).lower()
    rtnval = [word for word in _WORD_SPLIT_RE.split(text) if len(word) > 0]
    return rtnval


def _is_sensitive_key(*, key: Any) -> bool:
    """
        Return True when ``key`` names a sensitive value.

        :param key: A dict key (any type).

        :returns: True when the key is considered sensitive.
    """
    words = _key_words(key=key)
    if len(words) == 0:
        rtnval = False
        return rtnval
    if words[-1] in _SENSITIVE_KEY_WORDS:
        rtnval = True
        return rtnval
    if any(word in _SENSITIVE_ANYWHERE_WORDS for word in words):
        rtnval = True
        return rtnval
    if len(words) >= 2 and (words[-2], words[-1]) in _SENSITIVE_KEY_WORD_PAIRS:
        rtnval = True
        return rtnval
    rtnval = False
    return rtnval


def _is_sensitive_path(*, path_value: Any) -> bool:
    """
        Return True when a ``write_files`` entry path names a secret file.

        :param path_value: The ``path`` value of a write_files-style dict.

        :returns: True when the path is a known secret-bearing file.
    """
    if not isinstance(path_value, str):
        rtnval = False
        return rtnval
    lowered = path_value.lower()
    for fragment in _SENSITIVE_PATH_FRAGMENTS:
        if fragment in lowered:
            rtnval = True
            return rtnval
    rtnval = False
    return rtnval


def redact_for_persistence(*, value: Any) -> Any:
    """
        Walk a JSON-shaped structure and replace sensitive values.

        Dicts: any key whose name contains a sensitive fragment has its
        value replaced with ``REDACTED_PLACEHOLDER``.

        Value-context: a cloud-init ``write_files`` entry carries the secret
        under an innocuously-named ``content`` key.  When a dict declares a
        ``path`` naming a known secret-bearing file (an auth-key or Twingate
        connector file), its ``content`` value is redacted even though the
        key name ``content`` is not itself sensitive.

        Lists/tuples: each element is recursively redacted.

        :param value: A dict / list / scalar.

        :returns: A new structure with sensitive values redacted.
    """
    if isinstance(value, dict):
        content_is_sensitive = False
        if "content" in value and "path" in value:
            content_is_sensitive = _is_sensitive_path(
                path_value=value.get("path"))
        rebuilt: dict = {}
        for k, v in value.items():
            if _is_sensitive_key(key=k):
                rebuilt[k] = REDACTED_PLACEHOLDER
            elif k == "content" and content_is_sensitive is True:
                rebuilt[k] = REDACTED_PLACEHOLDER
            else:
                rebuilt[k] = redact_for_persistence(value=v)
        rtnval = rebuilt
        return rtnval
    if isinstance(value, list):
        rtnval = [redact_for_persistence(value=item) for item in value]
        return rtnval
    if isinstance(value, tuple):
        rtnval = tuple(
            redact_for_persistence(value=item) for item in value
        )
        return rtnval
    rtnval = value
    return rtnval
