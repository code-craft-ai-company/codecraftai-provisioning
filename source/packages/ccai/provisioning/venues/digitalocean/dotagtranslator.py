"""
    .. module:: dotagtranslator
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tag round-trip helpers between neutral tag dicts and the
               DigitalOcean string-list tag shape.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib
import os
import re

from typing import Dict, List, Optional


from ccai.provisioning.venues.digitalocean.doerrors import (
    DoValidationError
)


OWNER_TAG_KEY = "ccai:owned-by"
OWNER_TAG_VALUE = "codecraftai-provisioning"
RUN_ID_TAG_KEY = "ccai:owner"
RESOURCE_NAME_TAG_KEY = "ccai:resource-name"
RESOURCE_KIND_TAG_KEY = "ccai:resource-kind"

# DigitalOcean caps a tag string at 255 characters.
DO_TAG_MAX = 255

# DigitalOcean tag names allow letters, numbers, colons, dashes and
# underscores only (OpenAPI Tags model: ^[a-zA-Z0-9_\-\:]+$).  The
# ``key=value`` codec below (to_do / from_do) is kept for free-text fields
# such as a VPC description; tags sent to DigitalOcean use the wire codec
# (encode_wire / decode_wire, MYT-161, D42).
DO_TAG_PATTERN = re.compile(r"^[a-zA-Z0-9_\-:]+$")

#: Wire tag marking a resource as created by codecraftai-provisioning.
WIRE_MANAGED_TAG = "ccai-managed"
#: Wire tag prefix carrying the (sanitised) run id.
WIRE_OWNER_PREFIX = "ccai-owner-"
#: Wire tag prefix carrying the (sanitised) neutral resource name.
WIRE_NAME_PREFIX = "ccai-name:"
#: Wire tag prefix carrying the neutral resource kind.
WIRE_KIND_PREFIX = "ccai-kind:"

_WIRE_TOKEN_UNSAFE = re.compile(r"[^a-zA-Z0-9_\-]")
_WIRE_USER_KEY = re.compile(r"^[a-zA-Z0-9_\-:]+$")
_WIRE_USER_VALUE = re.compile(r"^[a-zA-Z0-9_\-]*$")
_WIRE_HASH_LENGTH = 8



def _escape(*, value: str) -> str:
    """
        Escape a string so it can be embedded in a single ``k=v`` tag.

        ``\\`` becomes ``\\\\`` and ``=`` becomes ``\\e`` so that the first
        unescaped ``=`` separates key from value unambiguously.

        :param value: Raw string fragment.

        :returns: The escaped fragment.
    """
    escaped = value.replace("\\", "\\\\").replace("=", "\\e")
    rtnval = escaped
    return rtnval


def _unescape(*, value: str) -> str:
    """
        Reverse :func:`_escape`.

        :param value: Escaped string fragment.

        :returns: The original string fragment.
    """
    out_chars: List[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\" and index + 1 < length:
            nextc = value[index + 1]
            if nextc == "\\":
                out_chars.append("\\")
                index = index + 2
                continue
            if nextc == "e":
                out_chars.append("=")
                index = index + 2
                continue
        out_chars.append(char)
        index = index + 1
    rtnval = "".join(out_chars)
    return rtnval


def to_do(*, neutral_tags: Optional[Dict[str, str]]) -> List[str]:
    """
        Convert a neutral flat tag dict to the DigitalOcean tag
        string-list wire shape.

        Each ``{key: value}`` pair becomes a single ``key=value`` string with
        ``\\`` and ``=`` escaped so round-tripping is the identity.

        :param neutral_tags: Flat ``{key: value}`` dict of tag pairs.

        :returns: A sorted list of ``key=value`` tag strings.
        :raises: DoValidationError
    """
    if neutral_tags is None:
        rtnval: List[str] = []
        return rtnval

    encoded: List[str] = []
    for key, value in neutral_tags.items():
        if not isinstance(key, str) or not isinstance(value, str):
            err_msg_lines = ["Tag key and value must be strings."]
            err_msg_lines.append("KEY: {!r}".format(key))
            err_msg_lines.append("VALUE: {!r}".format(value))
            err_msg = os.linesep.join(err_msg_lines)
            raise DoValidationError(err_msg)

        tag_string = "{}={}".format(_escape(value=key),
                                    _escape(value=value))
        if len(tag_string) > DO_TAG_MAX:
            err_msg_lines = ["Encoded tag exceeds DigitalOcean 255 limit."]
            err_msg_lines.append("KEY: {}".format(key))
            err_msg_lines.append("LENGTH: {}".format(len(tag_string)))
            err_msg = os.linesep.join(err_msg_lines)
            raise DoValidationError(err_msg)

        encoded.append(tag_string)

    encoded.sort()
    rtnval = encoded
    return rtnval


def from_do(*, do_tags: Optional[List[str]]) -> Dict[str, str]:
    """
        Convert a DigitalOcean tag string-list back to a neutral flat tag
        dict.

        :param do_tags: List of ``key=value`` tag strings.

        :returns: A neutral flat ``{key: value}`` dict.
    """
    out: Dict[str, str] = {}
    if do_tags is None:
        rtnval = out
        return rtnval

    for tag_string in do_tags:
        # Split on the first unescaped '='.
        split_index = -1
        index = 0
        length = len(tag_string)
        while index < length:
            char = tag_string[index]
            if char == "\\":
                index = index + 2
                continue
            if char == "=":
                split_index = index
                break
            index = index + 1

        if split_index < 0:
            # Not a key=value tag; ignore.
            continue

        raw_key = tag_string[:split_index]
        raw_value = tag_string[split_index + 1:]
        key = _unescape(value=raw_key)
        value = _unescape(value=raw_value)
        out[key] = value

    rtnval = out
    return rtnval


def to_flat(*, do_tags: Optional[List[str]]) -> Dict[str, str]:
    """
        Build a flat ``{key: value}`` dict from a DigitalOcean tag list.

        :param do_tags: DigitalOcean tag string-list or None.

        :returns: A flat dict (empty when input is None).
    """
    rtnval = from_do(do_tags=do_tags)
    return rtnval


def base_resource_tags(*, run_id: str, resource_name: str,
                       resource_kind: str,
                       extra: Optional[Dict[str, str]] = None,
                       defaults: Optional[Dict[str, str]] = None
                       ) -> Dict[str, str]:
    """
        Build the full neutral tag dict for a created DigitalOcean resource.

        :param run_id: The provisioning run identifier.
        :param resource_name: Neutral resource name.
        :param resource_kind: Neutral resource kind string.
        :param extra: Optional user-declared tags.
        :param defaults: Optional venue default tags.

        :returns: Combined neutral flat tag dict.
    """
    combined: Dict[str, str] = {}
    combined[OWNER_TAG_KEY] = OWNER_TAG_VALUE
    combined[RUN_ID_TAG_KEY] = run_id
    combined[RESOURCE_NAME_TAG_KEY] = resource_name
    combined[RESOURCE_KIND_TAG_KEY] = resource_kind

    if defaults is not None:
        for key, value in defaults.items():
            combined[key] = value

    if extra is not None:
        for key, value in extra.items():
            combined[key] = value

    rtnval = combined
    return rtnval


def _wire_token(*, value: str, max_length: int) -> str:
    """
        Sanitise a string into the DigitalOcean tag charset.

        Characters outside ``[a-zA-Z0-9_-]`` become ``-``; when anything
        was replaced or the result is truncated a short hash of the full
        value is appended so distinct values never share a token.

        :param value: The raw value (a run id or resource name).
        :param max_length: The maximum token length.

        :returns: The sanitised token.
    """
    sanitised = _WIRE_TOKEN_UNSAFE.sub("-", value)
    if sanitised == value and len(sanitised) <= max_length \
            and len(sanitised) > 0:
        rtnval = sanitised
        return rtnval
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    digest = digest[:_WIRE_HASH_LENGTH]
    head = sanitised[:max_length - _WIRE_HASH_LENGTH - 1]
    rtnval = "{}-{}".format(head, digest) if len(head) > 0 else digest
    return rtnval


def owner_tag(*, run_id: str) -> str:
    """
        Return the wire ownership tag for a run:
        ``ccai-owner-<sanitised run id>`` (D42, MYT-161).

        :param run_id: The provisioning run identifier.

        :returns: The tag string (legal DigitalOcean charset).
    """
    rtnval = WIRE_OWNER_PREFIX + _wire_token(
        value=run_id, max_length=DO_TAG_MAX - len(WIRE_OWNER_PREFIX))
    return rtnval


def name_tag(*, resource_name: str) -> str:
    """
        Return the wire tag carrying a neutral resource name.

        :param resource_name: The neutral resource name.

        :returns: The tag string (legal DigitalOcean charset).
    """
    rtnval = WIRE_NAME_PREFIX + _wire_token(
        value=resource_name, max_length=DO_TAG_MAX - len(WIRE_NAME_PREFIX))
    return rtnval


def user_tag_error(*, key: str, value: str) -> Optional[str]:
    """
        Explain why a user / default tag cannot be sent to DigitalOcean.

        A user tag is sent as ``key:value``; the key may use letters,
        digits, ``_``, ``-`` and ``:``, the value letters, digits, ``_`` and
        ``-``.  Tags are never rewritten silently (D42, MYT-161).

        :param key: The tag key.
        :param value: The tag value.

        :returns: The problem text, or None when the tag is legal.
    """
    rtnval: Optional[str] = None
    if not isinstance(key, str) or not isinstance(value, str):
        rtnval = "tag key and value must be strings"
    elif _WIRE_USER_KEY.match(key) is None:
        rtnval = ("tag key {!r} uses characters DigitalOcean does not allow "
                  "(letters, digits, '_', '-', ':')").format(key)
    elif _WIRE_USER_VALUE.match(value) is None:
        rtnval = ("tag value {!r} for key {!r} uses characters DigitalOcean "
                  "does not allow (letters, digits, '_', '-')").format(
                      value, key)
    elif len(key) + 1 + len(value) > DO_TAG_MAX:
        rtnval = "tag {!r} exceeds {} characters".format(key, DO_TAG_MAX)
    elif key.startswith("ccai-"):
        rtnval = "tag key {!r} uses the reserved 'ccai-' prefix".format(key)
    return rtnval


def encode_wire(*, neutral_tags: Optional[Dict[str, str]]) -> List[str]:
    """
        Encode a neutral tag dict (as built by :func:`base_resource_tags`)
        into DigitalOcean wire tags that use only legal characters.

        The venue keys become ``ccai-managed``, ``ccai-owner-<run>``,
        ``ccai-name:<name>`` and ``ccai-kind:<kind>``; every other pair
        becomes ``key:value``.

        :param neutral_tags: Flat ``{key: value}`` dict.

        :returns: A sorted list of wire tag strings.

        :raises: DoValidationError for a user tag outside the charset.
    """
    out: List[str] = []
    for key, value in (neutral_tags or {}).items():
        if key == OWNER_TAG_KEY:
            if value == OWNER_TAG_VALUE:
                out.append(WIRE_MANAGED_TAG)
            continue
        if key == RUN_ID_TAG_KEY:
            out.append(owner_tag(run_id=value))
            continue
        if key == RESOURCE_NAME_TAG_KEY:
            out.append(name_tag(resource_name=value))
            continue
        if key == RESOURCE_KIND_TAG_KEY:
            out.append(WIRE_KIND_PREFIX + _wire_token(
                value=value, max_length=DO_TAG_MAX - len(WIRE_KIND_PREFIX)))
            continue
        problem = user_tag_error(key=key, value=value)
        if problem is not None:
            err_msg_lines = ["A tag cannot be sent to DigitalOcean."]
            err_msg_lines.append("PROBLEM: {}".format(problem))
            err_msg = os.linesep.join(err_msg_lines)
            raise DoValidationError(err_msg)
        out.append("{}:{}".format(key, value))
    out.sort()
    rtnval = out
    return rtnval


def decode_wire(*, do_tags: Optional[List[str]]) -> Dict[str, str]:
    """
        Decode DigitalOcean wire tags back into a neutral flat dict.

        Tags written by releases before the wire codec (``key=value``) are
        decoded too (D42 P1).  The run id and name come back as their wire
        tokens (identical to the originals for charset-legal values).

        :param do_tags: The DigitalOcean tag list.

        :returns: A neutral flat ``{key: value}`` dict.
    """
    legacy = [tag for tag in (do_tags or []) if "=" in tag]
    out: Dict[str, str] = from_do(do_tags=legacy)
    for tag in (do_tags or []):
        if "=" in tag:
            continue
        if tag == WIRE_MANAGED_TAG:
            out[OWNER_TAG_KEY] = OWNER_TAG_VALUE
        elif tag.startswith(WIRE_OWNER_PREFIX):
            out[RUN_ID_TAG_KEY] = tag[len(WIRE_OWNER_PREFIX):]
        elif tag.startswith(WIRE_NAME_PREFIX):
            out[RESOURCE_NAME_TAG_KEY] = tag[len(WIRE_NAME_PREFIX):]
        elif tag.startswith(WIRE_KIND_PREFIX):
            out[RESOURCE_KIND_TAG_KEY] = tag[len(WIRE_KIND_PREFIX):]
        elif ":" in tag:
            key, _, value = tag.rpartition(":")
            out[key] = value
    rtnval = out
    return rtnval
