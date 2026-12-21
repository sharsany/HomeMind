# HomeMind

HomeMind is a Home Assistant integration that learns how your home is used and
suggests automations for it. It watches the devices you choose, finds patterns
between them, and uses an AI engine (local or cloud) to turn those patterns
into automations, which it adds only after you approve them.

> Example: bedroom motion after midnight is almost always followed by the
> bathroom light turning on within 20 seconds. HomeMind spots the pattern and
> offers to automate it.

**Status: v0.8.0, testing.** All four phases are in: setup wizard, device
checklist, learning settings, AI engine connection, event recording, pattern
finding, and AI-reviewed suggestions you accept or reject.

## Roadmap

| Phase | What | Status |
|---|---|---|
| 1 | Setup wizard, device discovery, device checklist, learning settings, "Run analysis now" | Done |
| 2 | AI engine connection (Ollama, any OpenAI-compatible API: SGLang, vLLM, Grok, Perplexity, OpenAI) with a connection test | Done |
| 3 | Event history store (up to 90 days) and local pattern detection | Done |
| 4 | AI review of patterns, suggestions you accept or reject, automation creation | Done |

## Install (for testers)

### With HACS (recommended, tells you about updates)

HACS is built into Home Assistant as the Marketplace since 2026.11.

1. Open HACS, click the three-dot menu at the top right, then **Custom
   repositories**.
2. Add `https://github.com/sharsany/HomeMind` with type **Integration**.
3. Find **HomeMind**, download it, and restart Home Assistant.

### With the install script

1. In Home Assistant, open the **Terminal & SSH** add-on.
2. Run:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/sharsany/HomeMind/main/install.sh | sh -s -- --restart
   ```

   It downloads the latest version into `config/custom_components/homemind`
   and restarts Home Assistant. Leave off `-- --restart` to restart later
   yourself. Run the same command again to update.

   To install a specific version, add `--ref v0.7.0` after `--`.

### By hand

Copy `custom_components/homemind` into your Home Assistant
`config/custom_components/` folder (for example over the Samba share), then
restart Home Assistant.

### Then set it up

1. Go to **Settings > Devices & services > Add integration** and search for **HomeMind**.
2. Tick the devices HomeMind should learn from. Motion, door and presence
   sensors, lights, switches and locks are ticked for you.
3. Choose **Past data considered** (1 to 90 days), **Frequency of analysis** and
   **Suggestions per analysis** (1 to 100, default 10), and whether to show the
   **HomeMind dashboard** (on by default).
4. Choose your **AI engine**, or **Set up later**. HomeMind checks the address,
   lists the server's models, and sends a short test message before saving.

   | Engine | Address | API key |
   |---|---|---|
   | SGLang / vLLM / LM Studio | `http://<server>:<port>/v1` | Usually none |
   | Ollama | `http://<server>:11434/v1` | None |
   | xAI Grok | `https://api.x.ai/v1` | Yes |
   | Perplexity | `https://api.perplexity.ai` | Yes (type the model, e.g. `sonar`) |
   | OpenAI | `https://api.openai.com/v1` | Yes |

   Local engines keep everything on your network. Cloud engines only receive
   short pattern summaries, never your raw history.

To change your choices later, open the HomeMind integration and click
**Configure**, then pick **Devices and learning settings** or **AI engine**.

## What it adds

### The HomeMind dashboard

**HomeMind** appears in the sidebar as soon as it's set up. Its dashboard has:

- **Analysis**: status, last analysis, AI engine, token usage, and a **Run
  analysis now** button.
- **Suggestions**: how many are waiting (tap it to open Repairs), the titles
  of waiting and skipped suggestions, and what the last analysis found.
- **Sensors HomeMind created** and **Automations from HomeMind**: everything
  you accepted. They appear here by themselves.
- **Learning**: events recorded, devices and entities, and a link to change
  HomeMind's settings.

It's built fresh each time you open it, so it can't be edited there. To make
your own version, add the same entities to one of your dashboards; they're all
on the **HomeMind** device. To hide it, turn off **Show the HomeMind dashboard** under
Configure. If you already have a dashboard at `/homemind`, HomeMind leaves it
alone and doesn't add its own.


A **HomeMind** device with:

- **Run analysis now**: a button that starts an analysis immediately.
- **Status**: idle or analyzing.
- **Last analysis**: when the last analysis finished.
- **AI engine**: the model in use, or "Not configured".
- **Patterns found**: candidate automations from the last analysis, described
  in plain English in its attributes.
- **Events recorded**: how many device changes HomeMind has stored.
- **Suggestions**: how many suggestions are waiting for your answer.
- **Token usage**: AI tokens the last finished analysis used, split into input,
  output and reasoning in its attributes, with the number of AI calls. Counts
  come from the AI engine; a call that timed out isn't included.

## Suggestions

After each analysis, HomeMind sends each new pattern (up to your limit) to
your AI engine with a short description: device names, areas, how often it
happened and the automation it would create. The AI decides whether it is
worth suggesting, and writes a title, an explanation and anything to watch
out for. It declines coincidences and anything unsafe, like unlocking doors.

Suggestions appear under **Settings > Repairs** as "HomeMind suggestion: ...".
Open one to see what HomeMind noticed and the automation it would add, then
choose:

- **Add this automation**: HomeMind adds it to `automations.yaml` (the same
  file the automation editor uses) and reloads automations. It appears under
  Settings > Automations, named "HomeMind: ...", where you can change or
  delete it.
- **Skip for 7 days**: the suggestion disappears from Repairs for a week and
  then comes back. Meanwhile it no longer counts toward the waiting AI
  ideas, so the next analysis can suggest other things. The Suggestions
  sensor lists skipped ones under `skipped_for_now`.
- **No thanks**: HomeMind won't suggest that pattern again.

The automation itself is built by fixed rules, not by the AI, so it is always
valid. Patterns that "A then B" only act when B isn't already in that state.

### AI ideas

The pattern finder is strict: it only passes on strong patterns that nothing
handles yet. So on every analysis HomeMind also sends the AI engine a short
summary of the whole home (about 8 KB): each selected device with its area,
how often it changes, its busiest hours, how often it changes at night, how
long it usually stays on or open, and what usually causes the change; what
already runs on an automation or a precise schedule; weaker links between
devices; and what was already suggested.

The AI proposes automations and new sensors, together at most the number you
set under **Suggestions per analysis**. It may find fewer. Each
suggestion in Settings > Repairs shows:

- what it would do;
- **why consider it**: the effort, energy or worry it saves;
- **what the AI saw in your data**: the numbers it based the idea on;
- **what HomeMind measured**: HomeMind checks the idea against your recorded
  data itself, so you don't have to take the AI's word for it;
- anything worth knowing before you accept.

HomeMind checks each idea before showing it: the devices must exist and be
something it can switch (not settings like status LEDs), and unsafe actions
are never built. While as many AI ideas as your limit are waiting, HomeMind
doesn't ask for more.

Ideas that repeat an earlier one (the same device within an hour of the same
time, or the same sensor rule over the same devices) are left out, and so are
ideas your data contradicts: the trigger happened 20 times or more and the
target never followed. So a run can end with few or no new suggestions. The
Suggestions sensor says what happened under `last_ai_result`.

Reasoning models sometimes think until they run out of tokens and never
answer. With a local OpenAI-compatible server (SGLang, vLLM), HomeMind then
asks again with thinking turned off.

A reasoning model can take a while for this (often 4 to 15 minutes on a
local server); the Status sensor shows "analyzing" meanwhile.

### New sensors

The AI can also propose new binary sensors that combine your devices, for
example:

| Rule | Example |
|---|---|
| Several sensors active together, optionally only at certain hours | "Night activity": 2 or more motion or door sensors within 10 minutes between 00:00 and 05:00 |
| Something on or open for too long | "Garage door left open": open for more than 15 minutes |
| Any of a group on | "Exterior lights on" |
| All of a group off | "All downstairs lights off" |

The AI only picks the rule and fills in devices and numbers; HomeMind never
runs code the AI wrote. Before you decide, HomeMind replays the rule over
your history, e.g. "would have turned on 10 times, on 7 different days,
usually for about 31 minutes".

Choose **Create this sensor** and it appears on the HomeMind device, e.g.
`binary_sensor.homemind_garage_door_left_open`. Its `rule` attribute says what
it watches. Use it in your own automations, for example to send a phone
notification when it turns on.

Without an AI engine, suggestions still appear, with HomeMind's own
description instead of the AI's.

## How pattern finding works

HomeMind records every on/off and named-state change of the devices you
selected (motion, doors, lights, switches, locks, media players, ...) in
`config/homemind_<id>.db`, keeping 90 days. On first start it imports what
Home Assistant's recorder already has, so the first analysis has data.

Each analysis looks for two kinds of pattern in the last *Past data
considered* days:

- **A then B**: "when bedroom motion turns on at night, the bathroom light
  turns on about 15 seconds later (18 of 20 times)". B must be something an
  automation can control, and must follow A far more often than chance.
- **Daily routine**: "the hall light turns on about 20 minutes after sunset
  (19 of 20 days)", matched against the clock, sunrise and sunset.

It leaves out what is already handled:

- changes made by an existing Home Assistant automation;
- patterns covered by an automation that uses both devices;
- anything that runs like clockwork (within about a minute and a half of a
  fixed time, sunrise or sunset). That is a schedule somewhere else, such as
  Node-RED or a device's own app, not people.

All of this runs on your Home Assistant. The AI engine only ever receives
the short pattern summaries described below.
- **Devices learned from** and **Entities learned from**: diagnostic counts.

## Development

Requires Python 3.13.

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install pytest-homeassistant-custom-component ruff aiohttp
.\scripts\test.ps1          # runs pytest; works on Windows too
.venv\Scripts\python -m ruff check .
```

### Preview the checklist against a real Home Assistant (read-only)

1. In Home Assistant, open your profile, go to the **Security** tab, and create a **Long-lived access token**.
2. Copy `.env.example` to `.env` and paste the token in. Git ignores `.env`.
3. Run:

```powershell
.venv\Scripts\python scripts\inventory.py
```

The script only reads the device, entity and area registries and the current
states. It never changes anything.
