# System

## service
{label} service for this call. The default is the session's current choice.

## service_off
{label} is off in this session's settings.

## current_service
The current choice is {name}.

## available_services
Available services are {names}.

# Tools

## search_web
Search the web for source URLs and any available titles or snippets; `fetch_url` reads those URLs. Uses the host's network and the session's configured search service. Auto prefers the active provider and fills gaps from connected services. The selected service receives the query and result count, and results label service-written summaries.

- `query` (string, required): What to search for, 1 to 128 characters
- `count` (integer, optional): Number of results from 1 to {maximum}, default {default_count}. The service may cap the count.
- `service` (string, optional): {service_choice}

```json
{
  "output": {
    "service": {
      "type": "string",
      "description": "The search service's name"
    },
    "source_urls": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Source URLs returned by the service"
    },
    "citations": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "text": {
            "type": "string"
          },
          "urls": {
            "type": "array",
            "items": {
              "type": "string"
            }
          },
          "start_index": {
            "type": "integer"
          },
          "end_index": {
            "type": "integer"
          }
        },
        "required": [
          "text",
          "urls"
        ]
      },
      "description": "Grounded text spans and their cited source URLs"
    },
    "web_search_queries": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Search queries executed by the provider for grounding"
    },
    "search_suggestions_html": {
      "type": "string",
      "description": "Provider search suggestion HTML for sandboxed display"
    }
  }
}
```

## fetch_url
Fetch a web page or file over http(s) from this machine: HTML comes back as Markdown, text, JSON and XML as they are, whole within its share of the context's room; past it, its start and end come with where the whole is saved. Fetches run through ZERO's server. Public, localhost and LAN URLs are available.

- `url` (string, required): The http or https URL
