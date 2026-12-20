# Tools

## search_tools
Search deferred tools across names, sources, descriptions and argument names. An exact name or up to five matches returns full argument schemas.

- `pattern` (string, optional): Case-insensitive keyword or regular expression.
- `name` (string, optional): Exact full name or unique name at its source.
- `limit` (integer, optional): Maximum results, 1 to 50 (default 20).

```json
{"output":{"tools":{"type":"array","items":{"type":"string"}}}}
```

## call_tool
Call a deferred tool by its exact name with its arguments object, as given by search_tools. The call runs as that tool's own: checked, asked about, executed, and logged identically to a tool sent with every request.

- `name` (string, required): The tool's exact name, as search_tools gives it
- `arguments` (object, required): The tool's arguments, as its schema says
