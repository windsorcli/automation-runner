# automation-runner

A Python runtime and Helm chart that run small user routines. A routine
reacts to MQTT messages and publishes commands.

The repo has no release yet.

## Development

Install [uv](https://docs.astral.sh/uv/). Then run these commands:

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Build the image with `docker build -t automation-runner-python .`.

## License

[MPL-2.0](LICENSE)
