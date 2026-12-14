# Matter Inventory

A small Home Assistant app that keeps the pairing codes of your Matter devices in one place.

## Why

Matter codes are always in an annoying spot: on the device itself, under the battery cover, on a card that goes missing or on packaging that's long gone. Needing the code means taking the device off the wall or prying it open, and a paper notebook gets lost or is never up to date.

## What it does

- Imports your Matter devices from Home Assistant (name, vendor, model, serial, MAC, IPs, network). These values are read-only.
- Reads the QR code from uploaded photos, no camera scanning needed. Codes get validated and duplicates are caught.
- The printed pairing code stays blurred until you type it in from the sticker and it matches the QR code.
- Keeps a photo archive per device and shows a clean QR code you can print.
- Devices that disappear from Home Assistant stay in the list. Nothing is ever deleted unless you do it.
- Live filters on the left, plus a marker for devices that still have no QR code.

## Install

1. Add `https://github.com/The-May/ha-addons` as a repository in the app store.
2. Install and start **Matter Inventory**. It shows up in the sidebar and uses Home Assistant's login.
3. Hit **Sync** to import your devices, then upload a photo of each sticker.

No URL or token needed, it talks to Home Assistant through the Supervisor.

## Data

Everything, photos included, is in one file: `/config/ha-matter-inventory.db`. It's part of normal HA backups, and putting it back restores everything. It contains your pairing codes, so treat backups accordingly.

amd64 only for now.
