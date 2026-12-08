"""Example policy rules. Load one from a scope file:

    policy:
      plugins:
        - watchstander.contrib.rules:business_hours_only_for_wide_actions
        - watchstander.contrib.rules:protect_label_factory

A rule gets a `Request` and returns None (no opinion) or ("deny" | "needs-approval", reason).
It can only restrict: see `watchstander.rules`.
"""

from __future__ import annotations

from ..rules import Opinion, Request, Rule, rule
from ..scope import Scope


@rule("business-hours-for-wide-actions")
def business_hours_only_for_wide_actions(req: Request) -> Opinion:
    """Tier-2 actions (scale, config) only Monday to Friday, 09:00-18:00 UTC, when people are
    around to watch them. Outside those hours they are denied; the agent escalates instead."""
    if req.tier < 2:
        return None
    if req.now.weekday() < 5 and 9 <= req.now.hour < 18:
        return None
    return "deny", "wide (tier-2) actions run only during business hours, Mon-Fri 09-18 UTC"


def protect_label_factory(scope: Scope) -> list[Rule]:
    """A factory: rules built from the scope. Here, every target whose name ends in "-db-proxy"
    always needs a person, whatever the mode."""
    protected = {t.name for t in scope.targets if t.name.endswith("-db-proxy")}

    @rule("db-proxies-need-a-person")
    def check(req: Request) -> Opinion:
        if req.target in protected:
            return "needs-approval", f"{req.target} fronts a database"
        return None

    return [check]
