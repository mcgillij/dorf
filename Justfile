# Build / run tasks for the DORF Godot desktop pet.
# The bot stack lives in client/ (see client/Justfile).

set shell := ["bash", "-uc"]

# Must match export_presets.cfg preset.0.name
preset := "Linux"
export_path := "dist/dorf.x86_64"

# List all tasks
@default:
    just --list

# Export the desktop pet headlessly to ./dist (preset "Linux").
# Needs the dorf api stack up (cd client && just up) to be useful.
@export:
    mkdir -p dist
    godot --headless --export-release {{preset}} {{export_path}}
    @echo "exported: {{export_path}} (+ console wrapper dorf.sh)"

# Remove build artifacts; `just export` regenerates everything.
@clean:
    rm -rf dist
    @echo "cleaned dist/"

# Run the exported pet directly
@run binary="dist/dorf.x86_64":
    chmod +x {{binary}}
    {{binary}}

# --- stack delegation (the pet needs the dorf api on :8100) -----------------

# Start the whole stack (redis + whisper containers, worker, bot, api),
# wait for the endpoints, and print the status of every component.
@up:
    cd client && ./startup
    just ready
    just status

# Stop everything, including the redis and whisper containers
@down:
    cd client && ./kill

# Full restart: stop and start every service, then show status.
# Use this instead of client/'s `just restart`, which only restarts the
# app processes and leaves redis/whisper containers as they are.
@restart:
    just down
    just up

# Component status (redis, whisper, model, bot, worker, api).
# Exits non-zero when something is unhealthy.
@status:
    cd client && poetry run python -m scripts.check_stack

# Wait for the API's Redis check and configured Whisper endpoint.
@ready timeout="30":
    cd client && poetry run python -m scripts.check_stack --ready {{quote(timeout)}}

# Sanity-check the stack (redis/whisper/model/bot/worker/api)
@check:
    cd client && just check
