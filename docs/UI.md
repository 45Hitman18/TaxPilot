# TaxPilot UI Design System ("Ledger Paper")

## Architecture
TaxPilot uses a fully offline, light-only, server-rendered UI built with Jinja2, HTMX, and modular CSS (no CDN, no external fonts, no JS frameworks).

### Stylesheets (`app/web/static/css/`)
- `tokens.css`: `color-scheme: light`, self-hosted `@font-face` declarations for **IBM Plex Sans** (400, 500, 600) and **IBM Plex Mono** (400, 500) with `font-display: swap`, neutral paper tokens (`--paper: #FFFFFF`, `--paper-2: #F7F6F2`, `--ink: #111111`, `--ink-2: #55554F`, `--ink-3: #8A8A82`, `--rule: #E4E2DA`, `--rule-strong: #111111`), single `--marigold: #F2B01E` / `--marigold-soft: #FFF4D1` accent, and muted semantic colors.
- `base.css`: Explicit white `html`/`body` with a `2px` top black rule, `14px/1.5` IBM Plex Sans body, `28px` semibold page titles, `12px` uppercase labels, `2px --ink` + `2px --marigold` offset focus rings, `150ms` transitions, `.marigold-highlight` marker underline, `.skip-link`, and `prefers-reduced-motion` support.
- `components.css`: Fixed-position `248px` `--paper-2` sidebar (with black `G` logo mark, client switcher, active black nav item + `3px` marigold left bar), white topbar with breadcrumb and search input, crisp buttons, styled `<select>` chevrons, 1px-bordered cards, compact stat cards with `3px` semantic bottom rules, 22px status badges with 6px dots, hairline horizontal tables, modals, and toasts.
- `pages.css`: Upload dropzone with custom `"Choose files"` button, two-column sticky review viewer (`--paper-2` canvas + white sheet, `EDITED` tags, sticky bottom bar), and A4-landscape `@media print` stylesheet.

### Self-Hosted Fonts (`app/web/static/fonts/`)
- `ibm-plex-sans-latin-{400,500,600}-normal.woff2`
- `ibm-plex-mono-latin-{400,500}-normal.woff2`
- `OFL-LICENSE.txt`

### Developer Styleguide
Set `DEBUG=true` in the environment and visit `/_styleguide` to inspect all buttons, badges, alerts, and empty states.
