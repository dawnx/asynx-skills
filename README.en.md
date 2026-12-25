# Asynx Agent Skills

[简体中文](README.md) · [LLMAPI](https://llmapi.io) · [Pricing](https://llmapi.io/pricing) · [Documentation](https://docs.llmapi.io/en/guide/agent-skill-asynx) · [Game workflows](https://docs.llmapi.io/en/guide/asynx-game-development) · [Releases](https://github.com/dawnx/asynx-skills/releases)

**Create game assets with your AI agent.**

Create and edit images, SVGs, GIFs, video, speech, sound effects and 3D models from natural-language requests in Codex, Claude Code and other agents with Skills and local tools. Use reference assets, run batches, track progress and resume interrupted tasks. Resize, crop, slice and convert static images locally.

The Skill and local tools are MIT-licensed. Online generation uses the Asynx service and is billed at your account's quoted rates, sharing the LLMAPI account balance.

## Game production workflows

| Task | Workflow | Guide |
| --- | --- | --- |
| Item and skill icons | Existing game reference → approved sample → batch from an item list | [Game art](https://docs.llmapi.io/en/guide/asynx-prompts-game-art) |
| Expressions and environment variants | Original reference → separate edits → comparison and review | [Image editing](https://docs.llmapi.io/en/guide/asynx-prompts-editing) |
| 3D props and animated characters | Text, image or multiple views → model → textures, rigging and preset animations | [3D and animation](https://docs.llmapi.io/en/guide/asynx-prompts-3d) |
| Dialogue and skill sounds | Voice selection or sound description → generation → download and listen | [Audio](https://docs.llmapi.io/en/guide/asynx-workflows#audio) |
| Project integration | Check specifications → prepare delivery copies → integrate with permission → inspect in game | [Project workflow](https://docs.llmapi.io/en/guide/asynx-prompts-projects#game-integration) |

Project integration and runtime checks rely on the agent's project tools. Verify model capabilities, generated results and engine import requirements separately. The Skill also supports product design and general media creation.

## Install

The runtime requires Python 3.10+. Keep existing API keys or browser authorization when installing or upgrading. Local image processing does not require service credentials.

### Claude Code plugin

In Claude Code:

```text
/plugin marketplace add dawnx/asynx-skills
/plugin install asynx@asynx-skills
```

Invoke `/asynx:asynx` after installation. Reopen the session if the Skill is not yet available.

### Codex and other agents

The [Skills CLI](https://github.com/vercel-labs/skills) requires Node.js 22.20+:

```bash
npx skills add dawnx/asynx-skills -g
```

Select your agent when prompted, or add `-a codex`. Omit `-g` for installation in the current project. For manual installation, copy the complete `skills/asynx` directory into your agent's Skill directory, including its runtime and references.

### Connect

Ask the agent to “Set up Asynx.” It prepares dependencies and checks existing configuration. If needed, sign in through the browser. If you only have an API key, configure it in your own terminal as instructed; do not paste it into chat. Manual MCP configuration is not required. [Connection guide](https://docs.llmapi.io/en/guide/agent-skill-asynx)

## Create your first game asset

Provide an inventory screenshot, then ask:

```text
Use Asynx to create a healing potion icon for my game.
Use my inventory screenshot to confirm the style, viewpoint, actual display size and transparency requirements.
Quote one sample and wait for my approval before generation.
Show the image and saved file path when complete. Do not replace project assets yet.
```

Continue with “Create icons for the rest of this item list,” “Make a 3D model from this character design,” or “Generate a two-second skill activation sound.” For local edits, provide a file path or attach your reference asset.

## Batches, recovery and billing

Ask for a quote before submitting a single task or batch. Quotes do not create generation tasks. Submitted tasks can continue remotely after you leave the session; remaining batch items resume when the agent continues the batch. Interrupted waits or downloads reuse the existing task rather than generating again.

Quotes and task bills use fractional credits and share the LLMAPI account balance. Different generation and 3D processing steps may have separate charges. Use the account quote and final task bill to track cost. [Billing](https://docs.llmapi.io/en/api/usage-billing)

## Update

Use the same channel that installed the Skill:

| Installation | Update |
| --- | --- |
| Claude Code plugin | `/plugin marketplace update asynx-skills`, then update the plugin in `/plugin` |
| Skills CLI | `npx skills update asynx -g` |
| Manual | Replace the complete Skill directory |

Keep credentials, task records and generated files. Reopen the agent session after updating. If migrating from `asynx-image`, follow the [migration guide](https://docs.llmapi.io/en/guide/agent-skill-asynx#migrate-the-old-entry-point).

Starting with v0.7.12, the first configuration check or service request migrates the saved official URL from `https://asynx.llmapi.site/api` to `https://asynx.llmapi.io/api`. Keep your API key. If you signed in through the old domain, sign in again once. If `ASYNX_BASE_URL` points to the old address, unset it or change it to the new URL. Self-hosted URLs stay unchanged. Retry a failed download with the original task ID using `wait "<id>"` to avoid generating the result again.

## API and maintenance

Use [Task API](https://docs.llmapi.io/en/guide/quickstart-asynx) for your own services or tools. [MCP](https://docs.llmapi.io/en/guide/asynx-mcp) is an optional remote integration.

See the [Chinese README](README.md#维护固定契约) for contract imports, runtime packaging and validation commands. Read the installed CLI's help for supported parameters and query the service for current model capabilities and account pricing.
