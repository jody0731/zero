# Tools

## query_tools
Run a read-only SQLite SELECT over deferred tools. The table is tools(name, source, name_at_source, description, argument_names, arguments_json). read_tool_schema returns a full schema and call_tool invokes the tool.

- `sql` (string, required): A read-only SQLite SELECT query against the tools table

## grep_tools
Search deferred tools by case-insensitive regular expression across name, source, description, and argument names. read_tool_schema returns a tool's full schema and call_tool invokes it.

- `pattern` (string, required): A case-insensitive regular expression
- `limit` (integer, optional): Maximum matching tools, from 1 to 50 (20 when omitted)

## read_tool_schema
Read the full description and JSON argument schema for one deferred tool by exact name or unique source tool name.

- `name` (string, required): The tool's full name or unique name at its source

```json
{
  "output": {
    "tools": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "The matched deferred tool name"
    }
  }
}
```

## call_tool
Call a deferred tool by its exact name with its arguments object, as given by read_tool_schema. The call runs as that tool's own: checked, asked about, executed, and logged identically to a tool sent with every request.

- `name` (string, required): The tool's exact name, as read_tool_schema gives it
- `arguments` (object, required): The tool's arguments, as its schema says
