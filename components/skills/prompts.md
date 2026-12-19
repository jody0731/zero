# System

## available
Skills: {count} available across {folders} (via glob_skills, grep_skills, and read_skill).

## available_and_user_only
Skills: {count} available across {folders} (via glob_skills, grep_skills, and read_skill, plus {user_only} user-invoked via /name).

## user_only
Skills: none available for model lookup across {folders} ({count} user-invoked via /name).

## none_installed
Skills: none installed in {folders}.

# Tools

## glob_skills
List model-invocable skills whose names match a case-insensitive glob pattern (default "*"), returning name, folder kind, and author description in nearest-folder precedence (project, zero, user).

- `pattern` (string, optional): Case-insensitive skill name glob (default "*")
- `limit` (integer, optional): Maximum number of skills returned, from 1 to 100 (default 20)

```json
{
  "output": {
    "skills": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Names of the skills returned"
    },
    "total": {
      "type": "integer",
      "description": "Number of matching skills before the limit"
    }
  }
}
```

## grep_skills
Search model-invocable skills by case-insensitive regular expression across skill names, descriptions, and SKILL.md instructions, returning matching skills and attributed author snippets.

- `pattern` (string, required): Case-insensitive regular expression, up to 256 characters
- `limit` (integer, optional): Maximum number of skills returned, from 1 to 50 (default 10)

```json
{
  "output": {
    "skills": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Names of the skills returned"
    },
    "total": {
      "type": "integer",
      "description": "Number of matching skills before the limit"
    }
  }
}
```

## read_skill
Read a model-invocable skill's full SKILL.md instructions, compatibility note, folder path (paths in the skill are relative to it), and file list by exact name.

- `name` (string, required): The skill's exact name

```json
{
  "output": {
    "name": {
      "type": "string",
      "description": "The skill's name"
    },
    "folder": {
      "type": "string",
      "description": "The skill's folder"
    },
    "found_in": {
      "type": "string",
      "description": "The kind of skills folder"
    }
  }
}
```

## write_skill
Write SKILL.md from description and instructions in {folder}. Sibling files are updated by name. A null file value deletes that file. Existing skills in this folder are replaced. Names already used in another folder are refused. Changes are available immediately through skill lookup and /name.

- `name` (string, required): The skill's name and its folder's: lowercase letters, digits and single hyphens, 64 at most
- `description` (string, required): What the skill does and when it fits, 1,024 characters at most
- `instructions` (string, required): The skill's instructions, its SKILL.md's body
- `files` (object, optional): Files beside SKILL.md: a path inside the skill's folder for each, its text the value; null removes one
- `compatibility` (string, optional): What the skill needs (a program, a network), as the standard's compatibility field says it
- `reason` (string, optional): Why the skill

```json
{
  "parameters": {
    "files": {
      "additionalProperties": {
        "type": [
          "string",
          "null"
        ]
      }
    }
  },
  "output": {
    "name": {
      "type": "string",
      "description": "The skill's name"
    },
    "folder": {
      "type": "string",
      "description": "The skill's folder"
    }
  }
}
```
