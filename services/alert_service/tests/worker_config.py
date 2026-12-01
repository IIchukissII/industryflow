# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The alert worker's own settings, as a test hands them to its consumer: every setting the worker reads
at its default, the test's overrides on top. A test that listed the settings itself would miss the next
one the consumer reads, and fail on it or, worse, pass without it.

Loaded by its path under its own name, so a test that also imports another service's ``config`` module
gets both.
"""
from __future__ import annotations

import importlib.util
import pathlib

_CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config.py"


def worker_config(**overrides):
    spec = importlib.util.spec_from_file_location("alert_service_config", _CONFIG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = module.AlertServiceConfig()
    for key, value in overrides.items():
        if not hasattr(config, key):
            raise AttributeError(f"the alert worker has no setting {key}")
        setattr(config, key, value)
    return config
