"""Terminal palette and layout. State also has a word or a distinct mark."""

from rich.cells import cell_len
from rich.text import Text
from textual.content import Content
from textual.theme import Theme

from client import session_list


THEMES = {
    "dark": Theme(
        name="zero-dark", primary="#e1e3e6", secondary="#a1a7b0",
        accent="#96b9f6", warning="#f0b567", error="#fa857c", success="#72d7a1",
        foreground="#e8e8e9", background="#151618", surface="#1d1e21", panel="#303238",
        dark=True,
    ),
    "light": Theme(
        name="zero-light", primary="#23282e", secondary="#595e69",
        accent="#365f9b", warning="#955909", error="#c23f38", success="#167650",
        foreground="#25282e", background="#ffffff", surface="#f6f6f4", panel="#e5e6e8",
        dark=False,
    ),
}


CSS = """
Screen { background: $background; color: $foreground; }
* { scrollbar-size: 1 1; scrollbar-background: transparent;
    scrollbar-color: $foreground 24%; scrollbar-color-hover: $foreground 50%;
    scrollbar-color-active: $foreground 70%; }
SessionView { layout: horizontal; }
#rail { display: none; width: 30; background: $surface; height: 1fr; padding: 1 2;
        border-right: solid $foreground 9%; }
#rail-mark { height: 5; margin: 0 0 1 0; text-align: center; }
#rail-shortcuts { dock: bottom; height: 6; }
#rail-sessions { height: 1fr; }
RailLinks { text-wrap: nowrap; text-overflow: ellipsis; }
#conversation { width: 1fr; height: 1fr; align-horizontal: center; }
#headline { height: 3; padding: 1 2 0 2; border-bottom: solid $foreground 14%; }
#headline > Static, #foot > Static { text-wrap: nowrap; text-overflow: ellipsis; height: 1; }
#title { width: 1fr; text-style: bold; }
#brand { width: auto; margin-right: 2; }
#state { width: auto; max-width: 35%; margin-left: 1; }
#transcript { width: 100%; max-width: 108; padding: 0 2 1 2; height: 1fr; }
#welcome { width: 100%; height: 1fr; content-align: center middle; text-align: center; }
.message { margin: 1 0 0 0; height: auto; }
.message .mark { width: 2; }
.message .body { height: auto; width: 1fr; }
.you { background: $surface; padding: 0 1; border-left: solid $foreground 35%; }
.you .mark { color: $text-muted; }
.you .words { color: $foreground; }
.external { border-left: solid $accent; padding: 0 1; }
.external .mark { color: $accent; }
.zero .mark { color: $foreground; }
.zero Markdown { margin: 0; padding: 0; }
.zero Markdown > MarkdownBlock, Markdown.reasoning > MarkdownBlock {
    &:last-child { margin-bottom: 0; }
}
.tool { padding: 0 1; margin: 0 0 0 2; color: $text-muted; border-left: solid $foreground 28%; }
.tool:hover, .tool.expanded { background: $surface; color: $foreground; }
.tool.failed { border-left: solid $error; }
Markdown.reasoning { display: none; color: $text-muted; padding: 0 1; margin: 1 0 0 2; }
Markdown.reasoning MarkdownHeader {
    content-align: left middle; margin: 0; background: transparent;
    color: $text; text-style: bold; }
.show-activity .reasoning { display: block; }
ModelRetry { background: transparent; border: none; padding: 0; margin: 0 0 0 2; color: $text-muted; }
ModelRetry.past-retry { display: none; }
.show-activity ModelRetry.past-retry { display: block; }
.tool.waiting { border-left: solid $warning; }
.note { color: $text-muted; margin: 1 0 0 2; }
.note.failed { color: $error; }
.run-event { margin: 1 0 0 1; padding-left: 2; border-left: solid $foreground 25%; }
#more, #attention, #progress, #message, #reply, #foot, #askbox, #decision, #attachments, #command-menu {
    width: 1fr; max-width: 108; margin: 0 1; }
#more, #attention, #progress { height: 1; padding: 0 1; display: none;
                              text-wrap: nowrap; text-overflow: ellipsis; }
#more { color: $accent; }
#attention { color: $text-muted; }
#progress { color: $success; }
#command-menu { height: auto; max-height: 40vh; display: none; background: $surface;
                padding: 0 1; }
#commands { height: auto; display: none; color: $text-muted;
            text-wrap: nowrap; text-overflow: ellipsis; }
#attachments { height: auto; max-height: 3; padding: 0 1; display: none; color: $text-muted; }
#askbox { height: auto; max-height: 50vh; padding: 0 1; display: none;
          border-left: thick $warning; background: $surface; }
#decision { display: none; height: 1; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; }
#askbox .head { height: auto; }
MessageBox { height: auto; max-height: 28vh; }
MessageBox, Input { background: $surface; border: round $foreground 28%; padding: 0 1; }
MessageBox:focus, Input:focus { background: $surface; border: round $foreground 65%; }
#reply, #reply:focus { border: round $warning; display: none; max-height: 20vh; }
#foot { height: 2; padding: 0 1; color: $text-muted; }
#status { width: 1fr; }
#hints { width: auto; }
SessionView.compact #headline { height: 1; border: none; padding: 0 1; background: $surface; }
SessionView.compact #transcript { padding: 0 1; }
SessionView.compact #foot { height: 1; }
SessionView.compact #reply { max-height: 3; }
SessionView.compact #askbox { max-height: 44vh; }
.view-title { dock: top; height: 3; padding: 1 2 0 2; text-style: bold;
              border-bottom: solid $foreground 14%; text-wrap: nowrap; text-overflow: ellipsis; }
.view-keys { dock: bottom; height: auto; min-height: 1; max-height: 3;
             padding: 0 1; background: $surface; color: $text-muted; }
OptionList:focus { background-tint: transparent; }
OptionList > .option-list--option-highlighted,
OptionList:focus > .option-list--option-highlighted {
    color: $foreground; background: $panel; text-style: bold; }
OptionList > .option-list--option-hover { background: $foreground 9%; }
Panel.compact .view-title { height: 1; border: none; padding: 0 1; background: $surface; }
#status-controls { height: 1; padding: 0 2; margin-top: 1; }
StatusView.compact #status-controls { margin-top: 0; padding: 0 1; }
#status-scope { width: 1fr; height: 1; color: $secondary; text-wrap: nowrap; text-overflow: ellipsis; }
#status-verify { height: 1; width: auto; min-width: 11; }
#status-list { height: 1fr; padding: 1 2; }
StatusView.compact #status-list { padding: 0 1; }
#status-rows { width: 1fr; height: auto; max-width: 100; text-wrap: nowrap; }
#picker { height: 1fr; width: 1fr; }
#options { width: 1fr; padding: 1 2; }
#rows { width: 1fr; height: auto; text-wrap: nowrap; text-overflow: ellipsis; }
#detail { background: $surface; padding: 1 2; border-left: solid $foreground 14%; }
#selection { height: auto; margin-bottom: 1; }
#preview { height: auto; color: $text-muted; }
#session-usage, #accounts-store-status, #first { padding: 0 2; color: $text-muted; height: auto;
                                               max-height: 3; }
Picker.stacked #picker { layout: vertical; }
Picker.stacked #selection { display: none; }
Picker.stacked #detail { border: none; border-top: solid $foreground 20%;
                          height: auto; max-height: 26vh; padding: 0 2; }
Picker.stacked #options { height: 1fr; }
Picker.narrow #detail { padding: 0 1; }
Picker.compact #options, Picker.narrow #options { padding: 0 2; }
#sections { height: 2; padding: 1 2 0 2; text-wrap: nowrap; }
Picker.compact #sections, Picker.narrow #sections { height: 1; padding: 0 1; }
#filter { margin: 0 1; }
ModelsView { align-horizontal: center; }
#manage-models { width: 100%; max-width: 96; padding: 0 2; height: 1fr; }
#model-summary { height: 1; margin-top: 1; }
#enabled-count { width: 1fr; height: 1; color: $secondary; }
#reset-models { width: 19; min-width: 16; height: 1; background: $surface; color: $foreground; }
#reset-models:hover, #reset-models:focus { background: $panel; }
#manage-models #sections { padding: 1 0 0 0; }
#model-query { margin: 1 0; }
#model-notice { color: $warning; height: auto; max-height: 3; overflow-y: auto; }
#model-list, #model-list:focus { height: 1fr; padding: 0; background: $background; border: none; }
ModelsView.narrow #reset-models { width: 10; min-width: 10; }
ModelsView.compact #manage-models { padding: 0 1; }
ModelsView.compact #manage-models #sections { height: 1; padding: 0; }
ModelsView.compact #model-summary, ModelsView.compact #model-query { margin: 0; }
#sign-in { padding: 1 2; align-horizontal: center; }
#sign-in > Static, #sign-in > Button { max-width: 74; width: 100%; }
#sign-in-link { color: $accent; margin: 1 0; }
#user-code { background: $panel; padding: 1; text-style: bold; content-align: center middle; }
#sign-in > Button { background: $surface; color: $foreground; text-style: none; margin-top: 1; }
#sign-in > Button:focus, #sign-in > Button:hover { background: $panel; text-style: bold; }
#update-controls { height: auto; padding: 0 1; margin-top: 1; }
#update-controls Button { width: auto; min-width: 10; margin-right: 1; height: 1; }
UpdatesView.compact #update-controls { margin: 0; }
#update-summary { padding: 1 2; height: auto; width: 100%; max-width: 102; }
#doctor-controls { height: 1; padding: 0 1; margin-top: 1; }
#doctor-controls Button { height: 1; min-width: 12; width: auto; margin-right: 1; }
#help { padding: 1 2; width: 100%; max-width: 102; }
TextView VerticalScroll, HelpView VerticalScroll { align-horizontal: center; }
PromptView, ChoiceView, KeyCaptureView { align: center middle; background: $background 78%; }
.dialog { width: 92%; max-width: 76; height: auto; padding: 1 2;
          background: $surface; border: round $foreground 33%; }
.dialog-heading { text-style: bold; }
.dialog-keys { color: $text-muted; height: auto; margin-top: 1; }
#prompt-instructions { height: auto; max-height: 38vh; }
#choice-instructions { height: auto; max-height: 18vh; }
#answer, #answer:focus { margin-top: 1; background: $background; border: round $foreground 54%; }
#submit { width: auto; min-width: 14; background: $panel; color: $foreground; }
#submit:focus { background: $accent; color: $background; }
#model-search { height: 3; margin-top: 1; align-vertical: middle; }
#find-model { width: 1fr; background: $background; }
#model-scope { width: 13; min-width: 12; margin-top: 1; background: $panel; color: $foreground; }
#model-scope:hover, #model-scope:focus { background: $accent; color: $background; }
Dialog.compact #model-search { margin-top: 0; }
ChoiceView OptionList, ChoiceView OptionList:focus {
    height: auto; max-height: 48vh; margin: 1 0 0 0; border: none;
    background: $surface; padding: 0; }
#model-dialog { height: 92vh; max-height: 20; }
#model-dialog OptionList, #model-dialog OptionList:focus {
    height: 1fr; max-height: 100%; margin-top: 1; }
Dialog.compact .dialog { padding: 0 1; }
Dialog.compact #model-dialog { height: 100%; }
Dialog.compact .dialog-keys, Dialog.compact #answer { margin-top: 0; }
KeyCaptureView Static { width: 86%; max-width: 66; height: auto; border: round $accent;
    padding: 1 2; background: $surface; }
"""


def fit(value, width, *, pad=False):
    """Fit one line, including CJK and wide glyphs, to a number of terminal cells."""
    text = Text(" ".join(str(value).splitlines()).expandtabs())
    text.truncate(max(0, width), overflow="ellipsis", pad=pad)
    return text.plain


ORCHESTRATION = "⑂"


def signal(row):
    status = (row.get("workscheme") or {}).get("status") or row.get("state", "idle")
    if row.get("state") == "stopping" or status == "stopping":
        return "stopping"
    if session_list.is_waiting(row):
        return "waiting"
    if status in ("idle", "completed") and row.get("unseen"):
        return "news"
    return status


def ink(state):
    if state in ("working", "running"):
        return "$success"
    if state in ("queued", "waiting", "waiting for you", "stopping"):
        return "$warning"
    if state == "failed":
        return "$error"
    if state == "news":
        return "$accent"
    return "$secondary"


def badge(row):
    state = signal(row)
    if row.get("workscheme"):
        return ORCHESTRATION, ink(state)
    mark = {"running": "●", "news": "●", "waiting": "?", "failed": "✗"}.get(state, "○")
    return mark, ink(state)


def hints(width, *pairs):
    """Keep each key with its action. Show the most useful shortcuts first."""
    parts = []
    for key, action in pairs:
        cells = cell_len(key + " " + action) + (3 if parts else 0)
        if cells > width:
            break
        if parts:
            parts.append("   ")
        parts.extend([(key, "bold $foreground"), " " + action])
        width -= cells
    return Content.assemble(*parts)


def wordmark():
    """The same dotted letters as the workbench at terminal cell resolution."""
    letters = (
        ("11111", "00010", "00100", "01000", "11111"),
        ("11111", "10000", "11110", "10000", "11111"),
        ("11110", "10001", "11110", "10010", "10001"),
        ("01110", "10001", "10001", "10001", "01110"),
    )
    parts = []
    for y in range(5):
        if y:
            parts.append("\n")
        for x, letter in enumerate(letters):
            if x:
                parts.append(" ")
            line = letter[y].replace("0", " ").replace("1", "●")
            parts.append((line, "$foreground" if x < 3 else "$error"))
    return Content.assemble(*parts)
