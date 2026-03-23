# Claude Max Bridge for Sapphire

Route Sapphire chat through the Claude CLI instead of paying for Anthropic API tokens. If you have a Claude Max or Pro subscription, this plugin lets you use that subscription for Sapphire conversations — no API key needed.

## How It Works

This plugin uses a **pre-chat hook** to intercept every message before it reaches Sapphire's default LLM provider (Anthropic SDK or proxy). Instead of making an API call, it:

1. Grabs the current system prompt from your active persona
2. Builds recent conversation history (last 20 messages, capped at 8KB)
3. Pipes everything to the `claude` CLI in print mode (`claude -p`)
4. Returns the CLI response as the assistant message

Your persona, prompt, and conversation context all work normally — the only thing that changes is the transport layer.

## Prerequisites

- **Claude CLI** installed: `npm install -g @anthropic-ai/claude-code`
- **Claude Max or Pro subscription** — the CLI authenticates via OAuth, not API keys
- **Logged in** — run `claude` once in a terminal to complete OAuth login

## Installation

1. In Sapphire, go to **Settings > Plugins**
2. Click **Install from GitHub**
3. Paste: `https://github.com/forty4420/sapphire-claude-max-bridge`

## Settings

Found in **Settings > Plugins > Claude Max Bridge**:

| Setting | Default | Description |
|---------|---------|-------------|
| Enable CLI Provider | On | Toggle routing on/off without uninstalling |
| Model | Sonnet | Choose Haiku, Sonnet, or Opus |
| Max Turns | 1 | Agentic turns (1 = simple chat, no tool use) |
| Timeout | 300s | Max wait time per response |

## What It Does

- Routes all Sapphire chat through your Claude subscription
- Preserves your full persona/prompt/system context
- Includes conversation history for continuity
- Strips venv/conda paths from the subprocess environment so the CLI resolves cleanly
- Caches binary lookup and settings for performance
- Thread-safe with proper locking

## What It Doesn't Do

- Does NOT give Claude CLI access to Sapphire's tools (web search, memory, TTS, etc.)
- Does NOT stream responses — you get the full response when the CLI finishes
- Does NOT work without a Claude Max/Pro subscription and the CLI installed
- Does NOT modify any Sapphire files or settings — it's a hook, not a patch
- Does NOT handle images or multi-modal input (text only)

## Disabling

Toggle off in settings or uninstall from the Plugins page. Sapphire immediately falls back to its default LLM provider (API/proxy).

## License

AGPL-3.0
