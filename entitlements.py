"""Which features this copy of Onward may use.

Some features are meant for paid members once Onward is public. Each such
feature names the plan it belongs to; FREE_FOR_ALL keeps every one of them
open while there is no paid plan, so turning the paywall on is this one
constant (and, later, where the user's plan comes from).
"""

from __future__ import annotations

FEATURES = {
    # Onward opens prepared applications, answers what the extension can't,
    # and submits them when every check passes (autoapply.py).
    "auto_apply": "pro",
}

FREE_FOR_ALL = True


def plan() -> str:
    """The user's plan. There are no accounts yet, so everyone is on free."""
    return "free"


def allowed(feature: str) -> bool:
    need = FEATURES.get(feature)
    if need is None:
        return True             # not a paid feature
    return FREE_FOR_ALL or plan() == need


def payload() -> dict:
    """For the dashboard: each paid feature, whether it may be used, and the plan it belongs to."""
    return {f: {"allowed": allowed(f), "plan": need, "free_for_now": FREE_FOR_ALL} for f, need in FEATURES.items()}
