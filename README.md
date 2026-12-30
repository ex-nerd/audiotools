# audiotools

A rather outdated collection of miscellaneous audio utility scripts for
maintaining a clean digital audio library.

The tools in this project work on audiobook/audio files — cleaning up metadata,
splitting into multi-disc volumes, etc.

## Installation

This project uses [uv](https://docs.astral.sh/uv/) for dependency management and
[mise](https://mise.jdx.dev/) for task running. Python 3.15+ is required.

```sh
# Install uv (if needed), then bootstrap this repo
mise install
```

To install the console scripts (`buildm4b`, `extract_overdrive_chapters`,
`fixm4a`, `fixm4b`) editable into your local uv tool environment:

```sh
mise run install
```

To uninstall them:

```sh
mise run uninstall
```

## Managing this repository

All development tooling runs through mise tasks:

- `mise run check` — type-check with `ty`
- `mise run lint` — lint (and auto-fix) with Ruff
- `mise run format` — format code with Ruff
- `mise run test` — run the pytest suite
- `mise run clean` — remove build/cache artifacts
- `mise run verify` — clean, check, lint, format, and test
