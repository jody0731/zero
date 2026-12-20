"""Question parking is independent of every permission mode."""

from core.hooks import Hook, Question
from components.questions.tool import NAME


class Questions(Hook):
    def approve(self, call):
        if call.name != NAME:
            return None
        labels = {str(index): text for index, text in
                  enumerate(call.args.get("options", []), 1)}
        text = call.args["question"]
        call.notes["question"] = {
            "text": text, "choice_labels": labels,
        }
        return Question(text, labels)
