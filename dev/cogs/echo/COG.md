---
type: cog [0.1]
name: echo
description: The dev fake Cog that answers with its input, published and installed by digest in dev/README.md.
version: "0.1.0"
manifest: pixi.toml
manifest_schema: openteams/cog-manifest [0.1]
---

# echo

A fake Cog: its worker answers `run` with its input. `make cog-publish COG=echo` publishes it to the dev
registry with this card, so the catalog indexes it and `make cog-install` can install it by digest.
