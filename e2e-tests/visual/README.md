# Screenshot tests of the admin

These tests compare the appearance of a few admin pages with the screenshots in `screenshots/`. They are meant for finding
unintended changes when changing the admin's styles or upgrading Wagtail. CI does not run them.

The tests start their own server on port 8010. It uses the database `watch_visual`, which `seed.py` fills with made-up
data, and `visual.env` instead of your `.env`. Don't add real data to the seed: the screenshots are public.

## Setup

In the repository root, with the Python environment active:

```shell
createdb watch_visual
cd e2e-tests
pnpm install
pnpm exec playwright install chromium
```

The first run takes a few minutes, as it runs all migrations. If the server doesn't start, see
`test-results/visual-server.log`.

The React views come from the closed-source extensions. After changing them, run `pnpm build` in
`private/extensions/client`, as the tests use the built files.

## Usage

In `e2e-tests/`:

```shell
pnpm visual                      # Compare with the saved screenshots
pnpm exec playwright show-report # Look at the differences
pnpm visual:update               # Save new screenshots after an intended change
```

Text looks different on each operating system, so there is a set of screenshots for each platform; the file names end in
`-darwin` for macOS. If your platform has none, first create them with `pnpm visual:update` from an unchanged checkout.

The seed only fills an empty database. After changing `seed.py`, run `dropdb watch_visual && createdb watch_visual`.
