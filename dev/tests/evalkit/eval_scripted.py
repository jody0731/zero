"""The evals' server with scripted models, for evals/run.py's server path.

Run as `eval_scripted.py CONFIG [flags]`, evalkit/eval_host.py's flags: CONFIG
is a JSON object with each session's scripted replies keyed by title.
The scripted consent check accepts the word "yes".
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from dev.evalkit import eval_host  # noqa: E402
from server.server import Server  # noqa: E402
from paths import Paths  # noqa: E402
from dev.evalkit.scripted import ScriptedModel  # noqa: E402


class WordConsent:
    def decide(self, asked, reply):
        return {"yes": reply.strip() == "yes", "reason": "scripted"}


def main():
    config = json.loads(Path(sys.argv[1]).read_text())
    args = eval_host.parser().parse_args(sys.argv[2:])
    # One model per session, reused when the harness is rebuilt.
    made = {}

    def client(info):
        title = info["title"]
        if title not in made:
            made[title] = ScriptedModel(config.get(title, []))
        return made[title]

    paths = Paths()
    if args.vm:
        # These task scripts have no compaction reply before their first action.
        (paths.home / "models.toml").write_text(
            "[ollama]\ncontext_window = 65536\n")
    runtime = eval_host.eval_runtime(
        paths, args.hide, args.max_seconds, args.refuse_asks,
        client=client,
        make_consent=lambda model: WordConsent(), throwaway=args.throwaway,
        vm=args.vm,
    )
    Server(runtime, paths).serve()


if __name__ == "__main__":
    main()
