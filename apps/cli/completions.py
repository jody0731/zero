"""Generate shell-native completions from the same parsers that accept the commands."""

import argparse
import re


SHELLS = ("bash", "zsh", "fish", "powershell")


def declarations(families, plain, own, tui):
    words = {"": {*own, *tui}}

    def visit(parser, prefix):
        choices = words.setdefault(prefix, set())
        for action in parser._actions:
            if action.help == argparse.SUPPRESS:
                continue
            if action.option_strings:
                choices.update(action.option_strings)
            elif isinstance(action, argparse._SubParsersAction):
                for name, sub in action.choices.items():
                    choices.add(name)
                    visit(sub, (prefix + " " + name).strip())
            elif action.choices:
                choices.update(str(item) for item in action.choices)

    visit(families, "")
    visit(plain, "")
    for name, parser in own.items():
        visit(parser, name)
    for key, options in words.items():
        for option in options:
            if not re.fullmatch(r"[-A-Za-z0-9_]+", option):
                raise ValueError(f"Unsupported completion name in {key}")
    return {name: " ".join(sorted(items)) for name, items in sorted(words.items())}


def render(shell, families, plain, own, tui):
    words = declarations(families, plain, own, tui)
    if shell == "powershell":
        rows = "\n".join(f"    '{name}' = '{items}'" for name, items in words.items())
        return """Register-ArgumentCompleter -Native -CommandName zero -ScriptBlock {
  param($wordToComplete, $commandAst, $cursorPosition)
  $commands = @{
""" + rows + """
  }
  $key = ''
  foreach ($token in ($commandAst.CommandElements | Select-Object -Skip 1)) {
    if ($token.Extent.EndOffset -ge $cursorPosition) { break }
    $next = ($key + ' ' + $token.Extent.Text).Trim()
    if ($commands.ContainsKey($next)) { $key = $next }
  }
  foreach ($item in $commands[$key].Split(' ')) {
    if ($item.StartsWith($wordToComplete)) { $item }
  }
}"""
    if shell == "fish":
        rows = "\n".join(f"      case '{name}'\n        set candidates {items}"
                         for name, items in words.items() if name)
        return """function __zero_commands
  set -l args (commandline -opc)
  set -e args[1]
  set -l key ''
  set -l candidates """ + words[""] + """
  for word in $args
    set key (string trim -- "$key $word")
    switch "$key"
""" + rows + """
      case '*'
        break
    end
  end
  printf '%s\\n' $candidates
end
complete -c zero -a '(__zero_commands)'"""
    rows = "\n".join(f"      '{name}') candidates='{items}' ;;" for name, items in words.items() if name)
    fragment = """
  local key='' candidates='""" + words[""] + """' word
  for word in "$@"; do
    key="${key:+$key }$word"
    case "$key" in
""" + rows + """
      *) break ;;
    esac
  done"""
    if shell == "zsh":
        return """#compdef zero
_zero_commands() {
  local -a previous
  if (( CURRENT > 2 )); then previous=("${words[@]:1:$((CURRENT-2))}"); fi
  set -- "${previous[@]}"
""".rstrip() + fragment + """
  compadd -- ${=candidates} || _files
}
compdef _zero_commands zero"""
    return """_zero_commands() {
  set -- "${COMP_WORDS[@]:1:$((COMP_CWORD-1))}"
""".rstrip() + fragment + """
  COMPREPLY=($(compgen -W "$candidates" -- "${COMP_WORDS[COMP_CWORD]}"))
}
complete -o default -F _zero_commands zero"""
