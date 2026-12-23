"""Settings every test module depends on."""

import os
import sys

import pytest

# Python validates cached bytecode on source size and mtime in whole seconds: an
# edit that keeps the size and lands within the same second would be run from the
# stale copy, and the tests would pass against a program that no longer exists.
# No cache can exist under the null device, so every module under test is
# compiled from its source. Set here, before any test module imports one.
sys.dont_write_bytecode = True
sys.pycache_prefix = os.devnull

from drift import github  # noqa: E402


@pytest.fixture(autouse=True)
def _forget_answers():
    """gh() reuses an answer for the life of a run, and each test is its own run."""
    github._ANSWERED.clear()  # noqa: SLF001
