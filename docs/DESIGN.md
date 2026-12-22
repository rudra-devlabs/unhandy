---
name: free-drive Session Viewer
description: Midnight-blue enamel replay and telemetry inspection workbench for Gemini 4 Live desktop sessions.
world: "wayfinding-cartography-signage-midnight-transit-diagram"
colors:
  midnight-shell: "#091322"
  midnight-ground: "#0E1B2E"
  enamel-surface: "#13243C"
  enamel-elevated: "#182E4C"
  enamel-active: "#1D385E"
  video-well: "#060E19"
  border-seam: "#223859"
  border-focus: "#32507B"
  porcelain-ink: "#F3F6FA"
  porcelain-secondary: "#A9C0DE"
  porcelain-muted: "#8BA7CC"
  signal-ai: "#38BDF8"
  signal-user: "#818CF8"
  signal-ok: "#22C55E"
  signal-snap: "#F59E0B"
  signal-error: "#EF4444"
typography:
  heading:
    fontFamily: "IBM Plex Sans, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 600
    lineHeight: 1.4
    letterSpacing: "-0.02em"
  body:
    fontFamily: "IBM Plex Sans, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "0em"
  telemetry:
    fontFamily: "IBM Plex Mono, monospace"
    fontSize: "0.75rem"
    fontWeight: 500
    lineHeight: 1.45
    letterSpacing: "0.02em"
rounded:
  sm: "4px"
  md: "6px"
  lg: "10px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "14px"
  lg: "16px"
components:
  button-primary:
    backgroundColor: "{colors.signal-ai}"
    textColor: "{colors.video-well}"
    rounded: "{rounded.md}"
    padding: "6px 13px"
  speed-pill:
    backgroundColor: "{colors.midnight-ground}"
    textColor: "{colors.porcelain-secondary}"
    rounded: "{rounded.sm}"
    padding: "4px 8px"
  speed-pill-active:
    backgroundColor: "{colors.signal-ai}"
    textColor: "{colors.video-well}"
    rounded: "{rounded.sm}"
    padding: "4px 8px"
  ledger-row:
    backgroundColor: "{colors.midnight-ground}"
    textColor: "{colors.porcelain-ink}"
    padding: "11px 14px"
---

## Overview

**Creative North Star: "Midnight Enamel Telemetry Ledger"**

The `free-drive` session viewer applies the graphic discipline of a midnight-blue enamel transit diagram (`wayfinding-cartography-signage-midnight-transit-diagram`) to a post-run desktop-agent debugging workbench. Bright Windows desktop video recordings rest without glare inside a deep navy theater stage while every user turn, live voice transcript, executed tool call, UIA semantic snap shift, and interruption alert speaks through high-contrast porcelain ink and four dedicated route colors.

**Key Characteristics:**
- Committed midnight-blue enamel surfaces paired with blue-tinted porcelain secondary typography rather than neutral gray.
- Uncropped desktop screen playback paired symmetrically against flush, hairline-divided message and tool-call ledger columns.
- Interchange station cue ticks mapped along the video scrub track so frame-zero-calibrated tool executions and interruptions are navigable at a glance.

## Colors

All colors derive from the midnight-enamel palette and tabular signal channels defined in the token frontmatter.

- **Primary & Signal Channels:** Cobalt (`signal-ai`) owns playback progress, AI dialogue, and active selection focus. Indigo (`signal-user`) marks user prompts and speech. Emerald (`signal-ok`) confirms successful tool completion. Amber (`signal-snap`) highlights UIA semantic snap adjustments and target reticles. Scarlet (`signal-error`) flags barge-in interruptions and failed tool calls.
- **Surfaces & Ink Hierarchy:** Top header (`midnight-shell`), base ground (`midnight-ground`), and video well (`video-well`) absorb contrast behind bright screen captures, while porcelain primary text (`porcelain-ink`) and blue-tinted secondary inks (`porcelain-secondary`, `porcelain-muted`) preserve legibility above 4.5:1 without introducing gray haze.

**The Hue-Tinted Ink Rule.** Secondary and muted labels on midnight-blue enamel stay tinted from the blue porcelain spectrum and never fall back to neutral gray.

**The Route-Color Honesty Rule.** Green, amber, sky, indigo, and scarlet inks carry strict stream and state meaning; decorative borders and ambient glows never borrow those hues.

## Typography

Self-hosted `IBM Plex Sans` handles human dialogue, panel headings, and interface labels, while `IBM Plex Mono` with tabular numerals anchors elapsed timecodes, frame indices, token counts, execution latencies, pixel coordinates, and expandable JSON payloads.

**The No-Tiny-Copy Rule.** Body transcripts render at 14px and all secondary telemetry metadata stays at or above 12px so dense columns remain scannable on high-DPI displays.

**The Machine-Voice Separation Rule.** Monospace typography is reserved strictly for clocks, counts, coordinates, tool identifiers, and raw JSON; spoken and typed conversation copy stays in crisp sans.

## Layout

Desktop viewports divide cleanly beneath a fixed 52px top bar: a dedicated video playback stage with transport controls and speed presets on the left, balanced against an equal 50/50 side-by-side split on the right for **Live Messages** and **Agent Tool Calls**. Below 1120px, the stage stacks cleanly above the split telemetry columns; below 720px, both telemetry columns stack vertically without horizontal scrolling.

**The Ledger Flush Rule.** Telemetry feeds use full-width rows separated by 1px seam hairlines rather than stacked or nested cards, keeping high turn volumes scannable within a single viewport.

## Elevation & Depth

Hierarchy relies on tonal step separation (`midnight-shell` -> `midnight-ground` -> `enamel-surface` -> `enamel-active`) and crisp 1px seam borders rather than blurred drop shadows. Only active hover tooltips and video click reticles carry crisp offset depth shadows over underlying video frames.

## Shapes

Containers use subtle architectural radii (`lg` for the video stage and transport deck, `md` for buttons and selectors, `sm` for inline speed pills and metric badges) while flush telemetry ledger rows stay sharp-edged (`0px`) inside scrollable columns.

## Components

- **Playback Speed Strip (`speed-pill`, `speed-pill-active`):** Segmented speed presets (`0.25x`, `0.5x`, `1x`, `1.5x`, `2x`, `4x`) wired directly to `<video>.playbackRate` and `[` / `]` keyboard shortcuts.
- **Interchange Scrub Rail:** Interactive timeline bar embedding color-coded station cue ticks at tool execution and interruption timestamps (`signal-ok`, `signal-snap`, `signal-error`) with hover callouts and click-to-seek.
- **Ledger Row (`ledger-row`):** Flush hairline-ruled row with leading vector icon, tabular timestamp, click-to-seek binding, flat tinted UIA snap delta strip when snapped, and native `<details>` raw JSON disclosure.

## Do's and Don'ts

- **Do** calibrate log event timestamps against `FRAME #0001` and `ffconcat.txt` durations so scrubbing and active-row highlights remain aligned with `stream.mp4`.
- **Do** keep custom scrollbars, selection highlights, focus rings, and click reticles themed to the midnight-enamel palette.
- **Don't** place one-sided vertical accent bars on rounded boxes or nest bordered cards inside ledger rows.
- **Don't** drop below 12px font sizing for timestamps, snap deltas, or metadata lines.
