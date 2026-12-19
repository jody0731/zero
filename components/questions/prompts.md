# Tools

## ask_user
Ask a question and pause this turn for the answer. A helper’s question goes to its parent. The recipient can select a choice or reply in their own words.

- `question` (string, required): The question to answer
- `options` (array, optional): Choices in display order

```json
{
  "parameters": {
    "options": {
      "items": {
        "type": "string"
      },
      "maxItems": 9
    }
  }
}
```
