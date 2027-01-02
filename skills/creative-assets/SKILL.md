---
name: creative-assets
description: Use when making, checking, resizing or uploading the App Store product page header or search results image (creative assets, iOS 27 and later) — including the 5244×2950 universal image, safe areas, "header art", hero or banner images for a product page, or the Asset Library.
---

# Product page header and search results art

## Overview

iOS 27 and iPadOS 27 show a **header** at the top of the product page and an image in
**search results**. Both are optional; without a search image, screenshots and previews show there.
One **universal** image can fill both. Toolkit: `$T` = `<this skill's base directory>/../../toolkit`.
Uploading requires asc:setup.

## 1. Choose the files — with the user

| File | Size | Safe area (w×h at x, y) | Format |
|---|---|---|---|
| `universal.png` — both places, start here | 5244×2950 | 1402×962 at 1921, 660 | PNG |
| `header.png` | 3840×1646 | 1646×661 at 1097, 493 | PNG |
| `search.png` | 1920×1280 to 3840×2560 | 2168×1030 at 836, 765 (largest size) | PNG or JPEG |

No alpha channel in any. Split them when the search image should show the app itself while the
header sets a mood. Apple also takes videos (5–30 s, 30 or 60 fps); add those in App Store Connect.

## 2. Design

Apple's guidance: https://developer.apple.com/app-store/asset-best-practices/ (templates for
Figma, Photoshop, Pixelmator and Sketch are linked there).

- **One idea.** The focal point fits inside the safe area; everything outside is atmosphere that can
  be cropped anywhere. The universal safe area is small and sits *above* center.
- **Search results are small.** View the art at about 370 points wide before settling.
- **Match the icon and screenshots**: same colors, type and shapes. Say what the app is at a glance.
- **Leave out** prices, web addresses, © symbols, award claims, other platforms' names, and anything
  not suitable for ages 4 and up. Text, if any, is one short phrase, localized per locale. The app's
  name already appears beside the art.
- Offer two or three different ideas, each shown whole *and* cropped, and let the user pick.

**Drawing it in code** suits apps with simple shapes. Write one HTML page with a body of exactly
5244×2950, then:

```sh
profile="$(mktemp -d)"
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --hide-scrollbars \
  --disable-extensions --user-data-dir="$profile" --force-device-scale-factor=1 --window-size=5244,2950 \
  --screenshot="$PWD/universal.png" "file://$PWD/universal.html"
rm -rf "$profile"
python3 $T/images.py flatten universal.png      # Chrome may write an alpha channel
```

Only render HTML written for this, never a page from somewhere else. Keep the source beside the export. If the art shows the product's content (a puzzle, a
calculation, a map), make sure it is *right*.

## 3. Check

```sh
python3 $T/creative_assets.py --check           # size, format, alpha; no credentials needed
python3 $T/creative_assets.py --guides /tmp/g   # safe area outlined: look at every one
```

## 4. Upload

Files go in `<paths.creative>/` (default `marketing/creative`), or `<locale>/` inside it for a
localized one. Then:

```sh
python3 $T/creative_assets.py                   # dry run — show the user
python3 $T/creative_assets.py --apply           # fills empty places
python3 $T/creative_assets.py --apply --replace # swaps what is there
```

Then look at App Store Connect's product page preview, which shows the real crops.

## Common mistakes

| Symptom | Cause |
|---|---|
| Subject cut off on iPhone | Outside the safe area, or centered vertically (the safe area is higher) |
| JPEG refused | Only the search results image may be JPEG |
| Looks fine large, mush in search | Too much detail; fewer, bigger shapes |
| Not visible on a device | It needs iOS 27 or later |
