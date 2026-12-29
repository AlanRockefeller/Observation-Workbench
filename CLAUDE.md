# Observation Workbench: notes for Claude

PySide6 desktop app for studying and identifying iNaturalist observations.

## Testing
- pytest isn't installed. Run the suite with
  `.venv/bin/python -m unittest discover -s tests`.
- Qt tests need `QT_QPA_PLATFORM=offscreen`.
- Two tests also fail on `main`; don't chase them as regressions:
  - `test_bulk_provisional_target_changes …test_source_change_only_posts_without_changed_dialog`
  - `test_observation_url_queries …test_loader_fetches_observations_for_url_mode`

## Linting
- There's no ruff config in the repo, and nothing runs ruff for you: neither
  `build-release.sh` nor the release workflow lints.
- The home ruff config is much stricter, so use `uvx ruff check --isolated` on
  the files you touched and compare with the same files on `main`.

## iNaturalist safety
- Identify writes go through the durable journal (`IdentifyActionManager` in
  `services/identify_actions.py`); don't add direct write paths.
- Never post to iNaturalist from scripts, tests or tool runs. Reads only.
- Use the client's generic User-Agent `Observation-Workbench/1.0` and its shared
  rate limiter. Keep the user's login, email and tokens out of API requests.

## Running
- The desktop launcher (`~/.local/share/applications/observation-workbench.desktop`)
  runs `start.sh` from this working tree, so it always runs whatever branch is
  checked out.

## Conventions
- When an Identify key binding changes, update `ui/identify_shortcuts.py` (the
  in-app help) and the README shortcut table together.

## Taxonomic papers
- To turn a paper's name changes into Identify action plans, use the
  `paper-to-plan` skill (`.claude/skills/paper-to-plan/`).
