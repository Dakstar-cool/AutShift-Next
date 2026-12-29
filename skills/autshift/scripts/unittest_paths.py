# SPDX-License-Identifier: Apache-2.0
"""The same exact unittest path grammar for the coordinator and isolated worker."""

import re


_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]", re.I)


def parse(spec: str) -> str:
    if not isinstance(spec, str) or len(spec) > 512:
        raise ValueError("invalid check")
    name = spec.removeprefix("unittest:")
    if not re.fullmatch(r"tests/(?:[A-Za-z0-9_-]+/)*test_[A-Za-z0-9_-]+\.py", name):
        raise ValueError("expected tests/.../test_name.py or a named check")
    if any(_DEVICE.fullmatch(part) for part in name.split("/")):
        raise ValueError("invalid device name")
    return name
