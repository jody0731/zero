"""Component manifest for usage."""

from core.components import ComponentManifest, SessionBuild
from components.usage.hooks import BudgetLimit
from components.usage.spend import SessionUse, TOKEN_WEIGHTS
from components.usage.service import UsageService


def prepare_session(build: SessionBuild):
    build.state["token_weights"] = TOKEN_WEIGHTS
    budget_limit = BudgetLimit(
        budget_weighted_tokens=build.options.get("budget_weighted_tokens"),
        timeout_seconds=build.options.get("timeout_seconds"),
    )
    build.hooks.append(budget_limit)
    build.tool_context["remaining_timeout_seconds"] = budget_limit._remaining_timeout_seconds
    build.tool_context["active_budget_weighted_tokens"] = budget_limit._budget_weighted_tokens
    build.tool_context["active_timeout_seconds"] = budget_limit._timeout_seconds


def after_session(session, build: SessionBuild):
    # What the session has used, for the usage tool (a server adds its subagents').
    session.tool_context["session_use"] = SessionUse(lambda: session)


MANIFEST = ComponentManifest(
    name="usage",
    order=15,
    prepare_session=prepare_session,
    after_session=after_session,
    service=lambda build: UsageService(),
)
