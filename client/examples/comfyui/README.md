# Example ComfyUI assets

These are sanitized examples of the optional ComfyUI files the image commands
expect in `client/`:

- `war_waifus.json` → `client/war_waifus.json` (text/image generation workflow)
- `input_spack.json` → `client/input_spack.json` (attachment workflow)
- `checkpoints.json` → `client/checkpoints.json` (checkpoint + sampler settings)
- `waifu_prompts.json` → `client/waifu_prompts.json` (random prompts)

Export your own workflows from ComfyUI in **API format**, keep the node IDs
used by `bot/sdcog.py`, and copy the files into `client/`. Local workflows are
git-ignored; only these sanitized examples are tracked.
