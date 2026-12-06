"""
    .. module:: test_mythos_partA_state
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A state fixes (MYT-224,
        MYT-401, MYT-667, MYT-767).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase  # noqa: F401  (testbase collects this module)


import base64
import os
import stat
import sys
import tempfile

from pathlib import Path

from ccai.provisioning.state.atomicwrite import write_tmp_then_rename
from ccai.provisioning.state.crossplatformlock import cross_platform_lock
from ccai.provisioning.state.redactforpersistence import (
    REDACTED_PLACEHOLDER, redact_for_persistence
)


def test_base64_user_data_is_redacted() -> None:
    """
        MYT-224: user_data / custom_data values never reach the state files.
    """
    cloud_config = ("#cloud-config\nwrite_files:\n- path: /etc/ts\n"
                    "  content: tskey-auth-SECRET\n")
    b64 = base64.b64encode(cloud_config.encode("utf-8")).decode("ascii")
    redacted = redact_for_persistence(value={"attributes": {
        "user_data": b64, "custom_data": b64, "user_data_present": True}})
    assert redacted["attributes"]["user_data"] == REDACTED_PLACEHOLDER
    assert redacted["attributes"]["custom_data"] == REDACTED_PLACEHOLDER
    assert redacted["attributes"]["user_data_present"] is True
    return


def test_lock_file_left_by_a_dead_process_is_taken_over() -> None:
    """
        MYT-401: an OS lock is released on process death; a leftover lock
        file never blocks.
    """
    with tempfile.TemporaryDirectory() as tmp:
        lock = Path(tmp) / "index.yaml.lock"
        lock.write_text("999999999\n/usr/bin/python3\n")
        with cross_platform_lock(path=lock, timeout_seconds=1.0):
            pass
        with cross_platform_lock(path=lock, timeout_seconds=1.0):
            pass
    return


def test_state_files_are_private() -> None:
    """
        MYT-667: state files are written owner-only whatever the umask.
    """
    if sys.platform.startswith("win"):
        return
    with tempfile.TemporaryDirectory() as tmp:
        old = os.umask(0o022)
        try:
            target = Path(tmp) / "result.yaml"
            write_tmp_then_rename(path=target, content="a: 1\n")
        finally:
            os.umask(old)
        assert stat.S_IMODE(target.stat().st_mode) & 0o077 == 0
        assert target.read_text() == "a: 1\n"
        leftovers = [p.name for p in Path(tmp).iterdir()
                     if p.name != "result.yaml"]
        assert leftovers == []
    return


def test_redaction_handles_non_string_keys_and_word_boundaries() -> None:
    """
        MYT-767: integer keys do not crash; ``tokens_per_minute`` is not a
        secret, ``auth_token`` is.
    """
    assert redact_for_persistence(value={"ports": {22: "ssh"}}) == \
        {"ports": {22: "ssh"}}
    redacted = redact_for_persistence(value={"tokens_per_minute": 5,
                                             "auth_token": "x"})
    assert redacted["tokens_per_minute"] == 5
    assert redacted["auth_token"] == REDACTED_PLACEHOLDER
    return
