#!/usr/bin/env python3
"""Assemble reel-captions.json, embedding ass-generator.js verbatim.

The Code node's body is the same file the test suite exercises, so what runs in
n8n is exactly what was tested. Re-run this after editing the generator:

    python3 workflow/build-workflow.py
"""

import json
from pathlib import Path

HERE = Path(__file__).parent
GENERATOR = (HERE / "ass-generator.js").read_text(encoding="utf-8")

# You must create this one — see README. It carries CAPTIONS_TOKEN as the
# X-Captions-Token header. The id below is what create-credential.sh assigns.
CAPTIONS_CRED = {"httpHeaderAuth": {"id": "captionsTok0001A", "name": "captions-api token"}}

# An OpenAI credential that already exists on the instance. Put its id here and
# the imported workflow binds to it without anyone opening the node. Find it with
#   docker exec n8n-postgres psql -U n8n -d n8n -At \
#     -c "SELECT id, name FROM credentials_entity WHERE type = 'openAiApi'"
OPENAI_CRED = {"openAiApi": {"id": "openAiCred00001", "name": "OpenAI account"}}

# Every sidecar URL is built from this constant plus a job id, never from the
# webhook body. The webhook is publicly reachable, so a caller-supplied URL
# would be an SSRF primitive — and would hand the captions token to whatever
# host the caller named. The sidecar independently rejects any job id that is
# not 16 hex characters, so the path cannot be escaped either.
API = "http://captions-api:8080"

nodes = [
    {
        "parameters": {
            "httpMethod": "POST",
            "path": "reel-captions",
            "responseMode": "onReceived",
            "authentication": "headerAuth",
            "options": {},
        },
        "id": "11111111-1111-4111-8111-111111111111",
        "name": "Webhook",
        "type": "n8n-nodes-base.webhook",
        "typeVersion": 2,
        "position": [-580, 300],
        "webhookId": "9c1f7a52-6e4b-4a3e-9f2d-8b7c6d5e4f30",
        "credentials": CAPTIONS_CRED,
        "notes": "captions-api POSTs here the moment a clip finishes uploading.\n"
                 "Responds immediately — the render takes far longer than the\n"
                 "sidecar's 20s webhook timeout.\n\n"
                 "Header auth is not optional: this path is public on the\n"
                 "internet, and everything downstream acts on what it receives.",
    },
    {
        "parameters": {
            "conditions": {
                "options": {"caseSensitive": True, "leftValue": "",
                            "typeValidation": "strict", "version": 3},
                "conditions": [
                    {
                        "id": "7f3a1c60-2d4b-4e88-9a15-0c6be2d71f42",
                        # A length, not the array itself: `typeValidation:
                        # strict` compares what it is given, and a number
                        # against a number is the one comparison that cannot
                        # surprise us here.
                        "leftValue": "={{ ($json.body.words ?? []).length }}",
                        "rightValue": 0,
                        "operator": {"type": "number", "operation": "gt"},
                    }
                ],
                "combinator": "and",
            },
            "options": {},
        },
        "id": "77777777-7777-4777-8777-777777777777",
        "name": "Re-render?",
        "type": "n8n-nodes-base.if",
        "typeVersion": 2.3,
        "position": [-380, 300],
        "notes": "The caption editor sends the corrected words in the webhook\n"
                 "body. When they are there, transcription is skipped entirely —\n"
                 "no audio is fetched and no OpenAI call is made, so fixing a\n"
                 "misheard word is free and takes only the render.\n\n"
                 "true  → Build Captions (words supplied)\n"
                 "false → Fetch Audio (a clip that has never been captioned)",
    },
    {
        "parameters": {
            "url": f"={API}/api/jobs/{{{{ $json.body.job_id }}}}/audio",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "options": {
                "response": {
                    "response": {"responseFormat": "file", "outputPropertyName": "data"}
                },
                "timeout": 60000,
            },
        },
        "id": "22222222-2222-4222-8222-222222222222",
        "name": "Fetch Audio",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [-160, 300],
        "credentials": CAPTIONS_CRED,
        "onError": "continueErrorOutput",
        "notes": "16 kHz mono mp3 already extracted by the sidecar — about 80 KB\n"
                 "for a 10s clip. The video itself never enters n8n.",
    },
    {
        "parameters": {
            "method": "POST",
            "url": "https://api.openai.com/v1/audio/transcriptions",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "openAiApi",
            "sendBody": True,
            "contentType": "multipart-form-data",
            "bodyParameters": {
                "parameters": [
                    {
                        "parameterType": "formBinaryData",
                        "name": "file",
                        "inputDataFieldName": "data",
                    },
                    {"parameterType": "formData", "name": "model", "value": "whisper-1"},
                    {"parameterType": "formData", "name": "response_format", "value": "verbose_json"},
                    {"parameterType": "formData", "name": "timestamp_granularities[]", "value": "word"},
                ]
            },
            "options": {"timeout": 120000},
        },
        "id": "33333333-3333-4333-8333-333333333333",
        "name": "Transcribe",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [60, 300],
        "credentials": OPENAI_CRED,
        "onError": "continueErrorOutput",
        # A 300-clip batch is a burst of Whisper calls, and OpenAI rate-limits
        # per minute. Without retries a 429 would fail the clip outright.
        "retryOnFail": True,
        "maxTries": 4,
        "waitBetweenTries": 4000,
        "notes": "whisper-1 is the model that returns a per-word array with\n"
                 "start/end times — gpt-4o-transcribe does not, and without word\n"
                 "timings there is no karaoke highlight.\n"
                 "Language is auto-detected. ~$0.001 per 10s clip.",
    },
    {
        "parameters": {"jsCode": GENERATOR},
        "id": "44444444-4444-4444-8444-444444444444",
        "name": "Build Captions",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [280, 300],
        "onError": "continueErrorOutput",
        "notes": "All styling lives here: the caption styles (PRESETS), each\n"
                 "with its font, size, colours and rhythm. The app sends the\n"
                 "clip's style as `style`; unknown or none renders classic.\n"
                 "A new font must also be installed in the captions-api image.",
    },
    {
        "parameters": {
            "method": "POST",
            "url": f"={API}/api/jobs/{{{{ $json.job_id }}}}/burn",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "sendBody": True,
            "specifyBody": "json",
            # `words` is what makes the captions editable afterwards: the sidecar
            # keeps the array this render was built from, so a misheard word can
            # be corrected and re-sent without paying Whisper again.
            "jsonBody": "={{ JSON.stringify({ ass: $json.ass, "
                        "caption_count: $json.caption_count, "
                        "language: $json.language, words: $json.words }) }}",
            "options": {"timeout": 30000},
        },
        "id": "55555555-5555-4555-8555-555555555555",
        "name": "Burn Subtitles",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [500, 300],
        "credentials": CAPTIONS_CRED,
        "onError": "continueErrorOutput",
        "retryOnFail": True,
        "maxTries": 3,
        "waitBetweenTries": 2000,
        "notes": "Hands the subtitles over and returns immediately — the sidecar\n"
                 "queues the render and does it in its own time, one at a time.\n\n"
                 "This is what makes 300-clip batches possible. If this node\n"
                 "waited for ffmpeg, the 300th execution would sit on an open\n"
                 "connection for ~40 minutes and time out.",
    },
    {
        "parameters": {
            "method": "POST",
            "url": f"={API}/api/jobs/{{{{ $('Webhook').first().json.body.job_id }}}}/fail",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": "={{ JSON.stringify({ error: String("
                        "$json.error?.message "
                        "?? $json.error?.description "
                        "?? $json.error "
                        "?? 'the captions workflow failed'"
                        ").slice(0, 900) }) }}",
            "options": {"timeout": 30000},
        },
        "id": "66666666-6666-4666-8666-666666666666",
        "name": "Report Failure",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [280, 540],
        "credentials": CAPTIONS_CRED,
        "onError": "continueRegularOutput",
        "notes": "Pushes the reason back to the sidecar so it shows up on the\n"
                 "upload page instead of the clip sitting on 'rendering' forever.",
    },
]

connections = {
    "Webhook": {"main": [[{"node": "Re-render?", "type": "main", "index": 0}]]},
    # Output 0 is true, output 1 is false. A re-render already has its words and
    # jumps the queue straight to Build Captions; everything else goes the long
    # way round through Whisper.
    "Re-render?": {
        "main": [
            [{"node": "Build Captions", "type": "main", "index": 0}],
            [{"node": "Fetch Audio", "type": "main", "index": 0}],
        ]
    },
    "Fetch Audio": {
        "main": [
            [{"node": "Transcribe", "type": "main", "index": 0}],
            [{"node": "Report Failure", "type": "main", "index": 0}],
        ]
    },
    "Transcribe": {
        "main": [
            [{"node": "Build Captions", "type": "main", "index": 0}],
            [{"node": "Report Failure", "type": "main", "index": 0}],
        ]
    },
    "Build Captions": {
        "main": [
            [{"node": "Burn Subtitles", "type": "main", "index": 0}],
            [{"node": "Report Failure", "type": "main", "index": 0}],
        ]
    },
    "Burn Subtitles": {
        "main": [
            [],
            [{"node": "Report Failure", "type": "main", "index": 0}],
        ]
    },
}

workflow = {
    # Fixed id so `n8n import:workflow` updates this workflow in place instead
    # of erroring or creating duplicates every time you re-import.
    "id": "ReelCaptions001A",
    "name": "Reel Captions",
    "nodes": nodes,
    "connections": connections,
    "settings": {"executionOrder": "v1", "saveManualExecutions": True},
    "pinData": {},
    "meta": {"instanceId": "captions-pipeline"},
    "tags": [],
}

out = HERE / "reel-captions.json"
out.write_text(json.dumps(workflow, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"wrote {out} — {len(nodes)} nodes, generator is {len(GENERATOR)} chars")
