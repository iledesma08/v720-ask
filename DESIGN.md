---
name: Camera
description: Quiet, dense control page for one home camera.
colors:
  background: "#000000"
  surface: "#111111"
  raised: "#1b1b1b"
  stage: "#0a0a0a"
  foreground: "#f5f5f5"
  muted: "#a3a3a3"
  disabled: "#737373"
  border: "rgb(255 255 255 / 8%)"
  input: "rgb(255 255 255 / 14%)"
  accent: "oklch(0.571 0.21 264)"
  success: "#34d399"
  error: "#f87171"
typography:
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, 'Inter Variable', 'Segoe UI', system-ui, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.45
  title:
    fontSize: "14px"
    fontWeight: 600
  caption:
    fontSize: "12px"
  secondary:
    fontSize: "13px"
  phoneInput:
    fontSize: "16px"
  countdown:
    fontSize: "28px"
rounded:
  xs: "2px"
  sm: "4px"
  md: "8px"
  lg: "10px"
  xl: "12px"
spacing:
  sm: "8px"
  md: "12px"
  lg: "16px"
---

## Overview

The picture is the page. Controls stay quiet until needed. The look follows T3 Code: neutral greys on black, hairline borders, one blue. Dark only, because the camera is mostly checked at night and the image should be the brightest thing on screen.

## Colors

Blue marks the main action, the current selection and switches that are on. Navigation and filters use white and grey. Green and red only report state, always next to text.

## Typography

One system font, no web fonts. Hierarchy comes from weight and colour, not size. Times and counts use tabular figures. Sentence case everywhere. Phone inputs are 16px so the browser does not zoom in on focus. Only the recording countdown uses 28px.

## Layout

- Live: the picture fills the available height at 4:3, with one toolbar below it. Movement controls sit over its lower right corner.
- Settings open in a side panel and never move the picture's controls out of reach.
- Recordings: dense grid grouped by day. Selection actions appear only while something is selected.
- At 720px and below: navigation moves to the bottom, movement controls go below the picture, settings fill the screen, and controls are at least 44px tall.

## Elevation & Depth

Flat. Only the floating selection bar and the toast have a drop shadow.

## Shapes

Controls use 8px corners, thumbnails 4px. Switches use 10px, the floating selection bar 12px and the countdown line 2px. Lists are rows separated by lines, not boxes.

## Components

Buttons come in three kinds: primary (one per view or panel), outlined and ghost. Icon buttons need an accessible name and a tooltip. Icons are inline SVG from Lucide, 2px stroke.

## Do's and Don'ts

- Do name controls by what they do: "Save to Pi", not "Download".
- Do say how to recover in every error.
- Don't nest bordered boxes.
- Don't use emoji or Unicode symbols as icons.
- Don't load fonts, scripts or images from other sites: the page must work without internet.
