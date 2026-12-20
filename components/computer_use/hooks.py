"""Apply session authority and park private sign-in as a user-only question."""

from components.computer_use.controller import LIVE_SIGN_IN_REQUIRED, PAUSED
from components.computer_use.network import NETWORK_OFF
from components.computer_use.tool import browser, desktop
from core.hooks import Deny, Hook, Question

SIGN_IN = "sign_in"
PAUSE_ACTION = "pause_for_sign_in"
SIGN_IN_LABELS = {"done": "Private sign-in completed.", "cancel": "Private sign-in cancelled."}
PRIVATE_SIGN_IN = "Private sign-in must be completed or cancelled through the sign-in prompt."
BROWSER_READ_ACTIONS = {"open", "snapshot", "screenshot", "tabs", PAUSE_ACTION, "close"}


def reconcile_context(context):
    pool = context.get("computer_use")
    if pool is not None:
        sandbox = context.get("sandbox")
        pool.reconcile(
            context["computer_session"], mode=context["mode"], network=context["network"],
            workspace=sandbox.workspace if sandbox is not None else None,
        )


class ComputerUseHook(Hook):
    def turn_start(self, turn):
        reconcile_context(turn.session.tool_context)

    def before_tool(self, call):
        context = call.turn.session.tool_context
        browser_call = call.name == browser.__name__
        reconcile_context(context)
        if call.name not in (browser.__name__, desktop.__name__):
            return None
        pool = context.get("computer_use")
        if pool is None:
            return Deny("Computer use is unavailable in this session.")
        args = call.args
        action = args["action"]
        sid, mode = context["computer_session"], context["mode"]
        if not browser_call and action == PAUSE_ACTION and args.get("surface", "virtual") != "live":
            return Deny(LIVE_SIGN_IN_REQUIRED)
        if action != "close" and pool.is_paused(sid):
            return Deny(PAUSED)
        if call.name == desktop.__name__ and args.get("surface") == "live" and action != PAUSE_ACTION:
            try:
                if pool.is_display_reserved():
                    return Deny(PAUSED)
            except OSError as error:
                return Deny(str(error))
        if action == PAUSE_ACTION and not context.get("on_a_server"):
            return Deny("Private sign-in needs a server session that can receive the user's reply.")
        if browser_call and action != "close":
            return self._browser_refusal(call, mode, context)
        if call.name == desktop.__name__ and action != PAUSE_ACTION:
            return self._desktop_refusal(args, mode, context)
        return None

    def _browser_refusal(self, call, mode, context):
        args = call.args
        action, network = args["action"], context["network"]
        if network == "off":
            return Deny(NETWORK_OFF)
        if mode == "readOnly" and (action not in BROWSER_READ_ACTIONS
                                  or args.get("tab_action", "list") != "list"):
            return Deny("This browser action requires workspace or full mode.")
        return None

    def _desktop_refusal(self, args, mode, context):
        surface, action = args.get("surface", "virtual"), args["action"]
        if surface == "live" and mode == "readOnly":
            return Deny(f"Live desktop control is unavailable in {mode} mode.")
        if surface == "virtual" and action == "launch":
            if mode == "readOnly":
                return Deny("The virtual desktop cannot launch apps in readOnly mode.")
            if (args.get("outside_sandbox") is True and mode != "full"
                    and context.get("outside") is None):
                return Deny("This session does not allow apps to leave its workspace sandbox.")
        return None

    def approve(self, call):
        if (call.name not in (browser.__name__, desktop.__name__)
                or call.args["action"] != PAUSE_ACTION):
            return None
        args = call.args
        context = call.turn.session.tool_context
        surface = "browser" if call.name == browser.__name__ else args.get("surface", "virtual")
        if call.name == desktop.__name__ and surface != "live":
            return Deny(LIVE_SIGN_IN_REQUIRED)
        reason = args.get("reason") or "Private sign-in"
        try:
            url, prompt = context["computer_use"].begin_sign_in_pause(
                context["computer_session"], surface=surface, url=args.get("url"),
                instructions=args.get("instructions"), limits=context["limits"],
                network=context["network"], mode=context["mode"],
            )
        except (OSError, ValueError) as error:
            return Deny(str(error))
        call.notes["requires_user"] = True
        call.notes["question"] = {"choice_labels": SIGN_IN_LABELS}
        call.notes["sign_in_pause"] = {"surface": surface, "url": url, "reason": reason}
        question = Question(prompt, {"done": "Done signing in", "cancel": "Cancel"}, kind=SIGN_IN)
        question.about = reason
        return question

    def after_tool(self, call):
        context = call.turn.session.tool_context
        if call.denied and "sign_in_pause" in call.notes:
            context["computer_use"].discard_pause(context["computer_session"])
