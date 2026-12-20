# System

## service
{label} service for this call. The default is the session's current choice.

## service_off
{label} service is off in this session's settings.

## current_service
The current choice is {name}.

## available_services
Available services are {names}.

# Tools

## transcribe_audio
Transcribe audio (`path` or `attachment_id`) directly into a raw transcript using the session's configured speech-to-text service. Auto prefers the active provider and fills gaps from connected services.

- `path` (string, optional): Audio file path (in place)
- `attachment_id` (string, optional): Audio attachment ID
- `language` (string, optional): ISO-639-1 language hint
- `service` (string, optional): {service_choice}

```json
{
  "output": {
    "service": {
      "type": "string",
      "description": "STT service used"
    },
    "model": {
      "type": "string",
      "description": "STT model or binary used"
    },
    "attachment_id": {
      "type": "string",
      "description": "Source attachment ID"
    },
    "path": {
      "type": "string",
      "description": "Source path"
    },
    "media_type": {
      "type": "string",
      "description": "Audio MIME type"
    },
    "language": {
      "type": "string",
      "description": "Language"
    },
    "duration_seconds": {
      "type": "number",
      "description": "Duration in seconds"
    }
  }
}
```

## generate_image
Generate or edit images using the session's configured image service. Auto prefers the active provider and fills gaps from connected services. Outputs surface directly to the user as deliverable cards.

- `prompt` (string, required): Detailed image generation or edit prompt
- `size` (string, optional): Image dimensions (e.g. 1024x1024)
- `quality` (string, optional): Output quality (e.g. low, medium, high)
- `aspect_ratio` (string, optional): Aspect ratio (e.g. 16:9, 1:1)
- `count` (integer, optional): Number of images to generate (1 to 4)
- `source_attachment_ids` (array, optional): Image attachment IDs to edit or reference
- `service` (string, optional): {service_choice}
- `allow_over_limit` (boolean, optional): Allow storing output exceeding soft attachment size limits

```json
{
  "output": {
    "service": {
      "type": "string",
      "description": "Image service used"
    },
    "model": {
      "type": "string",
      "description": "Image model used"
    },
    "count": {
      "type": "integer",
      "description": "Number of generated images"
    },
    "attachment_ids": {
      "type": "array",
      "description": "Stored attachment IDs"
    },
    "revised_prompt": {
      "type": "string",
      "description": "Provider revised prompt if returned"
    }
  }
}
```

## generate_speech
Synthesize spoken audio from text using the session's configured text-to-speech service. Auto prefers the active provider and fills gaps from connected services. Outputs surface directly to the user as deliverable cards.

- `text` (string, required): Text to synthesize into spoken audio
- `voice` (string, optional): Voice name
- `instructions` (string, optional): Delivery or style instructions
- `filename` (string, optional): Display basename for the saved audio file (e.g. summary.mp3)
- `service` (string, optional): {service_choice}
- `allow_over_limit` (boolean, optional): Allow storing output exceeding soft attachment size limits

```json
{
  "output": {
    "service": {
      "type": "string",
      "description": "TTS service used"
    },
    "model": {
      "type": "string",
      "description": "TTS model used"
    },
    "voice": {
      "type": "string",
      "description": "Voice used"
    },
    "attachment_id": {
      "type": "string",
      "description": "Stored attachment ID"
    },
    "media_type": {
      "type": "string",
      "description": "Audio MIME type"
    },
    "size_bytes": {
      "type": "integer",
      "description": "Audio size in bytes"
    }
  }
}
```

## generate_video
Generate a video clip using the session's configured video service. Auto prefers the active provider and fills gaps from connected services. Identical requests reuse a prior completed clip rather than billing twice; outputs surface directly to the user as deliverable cards.

- `prompt` (string, required): Detailed video generation prompt
- `resolution` (string, optional): Target resolution (e.g. 720p, 1080p)
- `duration` (integer, optional): Target clip duration in seconds
- `aspect_ratio` (string, optional): Aspect ratio (e.g. 16:9, 9:16)
- `reference_attachment_ids` (array, optional): Reference image attachment IDs
- `service` (string, optional): {service_choice}
- `idempotency_key` (string, optional): Key identifying one distinct generation request; reuse to recover a completed clip, or change to generate a fresh clip for the same prompt
- `allow_over_limit` (boolean, optional): Allow storing output exceeding soft attachment size limits

```json
{
  "output": {
    "service": {
      "type": "string",
      "description": "Video service used"
    },
    "model": {
      "type": "string",
      "description": "Video model used"
    },
    "attachment_id": {
      "type": "string",
      "description": "Stored attachment ID"
    },
    "media_type": {
      "type": "string",
      "description": "Video MIME type"
    },
    "size_bytes": {
      "type": "integer",
      "description": "Video size in bytes"
    },
    "interaction_id": {
      "type": "string",
      "description": "Upstream video operation ID"
    },
    "uri": {
      "type": "string",
      "description": "Upstream video URI handle if present"
    },
    "outcome": {
      "type": "string",
      "description": "Durable op outcome"
    }
  }
}
```
