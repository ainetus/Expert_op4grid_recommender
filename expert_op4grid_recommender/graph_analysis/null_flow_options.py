# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# If a copy of the MPL was not distributed with this file,
# you can obtain one at http://mozilla.org/MPL/2.0/.
# SPDX-License-Identifier: MPL-2.0
"""Options of the overflow graph's null-flow step (shared by both backends)."""
import inspect
from typing import Any, Dict

from expert_op4grid_recommender import config


def null_flow_kwargs(g_overflow: Any) -> Dict[str, Any]:
    """Keyword arguments for ``g_overflow.add_relevant_null_flow_lines_all_paths``.

    Passes ``single_reconnection_paths`` from
    ``config.NULL_FLOW_SINGLE_RECONNECTION_PATHS`` when the installed
    ExpertOp4Grid accepts it, nothing otherwise (releases without the option).
    """
    try:
        parameters = inspect.signature(
            g_overflow.add_relevant_null_flow_lines_all_paths).parameters
    except (TypeError, ValueError):
        return {}
    accepts = "single_reconnection_paths" in parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    if not accepts:
        return {}
    return {"single_reconnection_paths": config.NULL_FLOW_SINGLE_RECONNECTION_PATHS}
