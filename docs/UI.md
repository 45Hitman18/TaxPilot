# TaxPilot UI Design System (Newspaper & Government Gazette Theme)

## Architecture
TaxPilot uses a fully offline, server-rendered UI built with Jinja2, HTMX, and modular CSS (no CDN, no external fonts, no JS frameworks), styled in an authoritative **newspaper & government-gazette broadsheet** aesthetic (warm newsprint parchment, double-rule serif mastheads, official stamp-style status badges, and tabular ledger tables).

### Stylesheets (`app/web/static/css/`)
- `tokens.css`: CSS custom properties for neutral greys, primary blue-teal accent (`--accent`), semantic colors (`success`, `warning`, `error`, `info`), 4px spacing scale (`--space-1`..`--space-12`), radius, 2-level shadows, type scale (`12`..`30px`), z-index layers, and `@media (prefers-color-scheme: dark)` dark-mode overrides.
- `base.css`: CSS reset, system sans & monospace font stacks, tabular numerals (`.num`, `.mono`), visible `:focus-visible` outlines, `.skip-link`, and `prefers-reduced-motion` support.
- `components.css`: App shell (collapsible `.sidebar`, `.topbar`, `.breadcrumb`), `.card`, `.btn` variants (`primary`, `secondary`, `danger`, `ghost`, `.btn-sm`, `.is-loading`), form controls, `.badge` status/severity pills, `.stat-card`, sticky-header `.table-wrap` tables, `.tabs`, `.modal-backdrop`, `.toast-region`, `.progress-bar`, and `.empty-state`.
- `pages.css`: Upload `.dropzone`, two-column `.split-detail` review layout (sticky document preview on left, stacks vertically below `900px`), `.login-shell`, and A4-landscape `@media print` rules.

### Icons & Jinja Macros
- `app/web/static/icons.svg`: Inline SVG `<symbol>` sprite.
- `app/web/templates/macros/ui.html`: `icon(name, size, cls)`, `status_badge(status)`, `severity_badge(severity)`, and `empty_state(...)`.
- Template filters in `app/main.py`: `inr` (Indian grouping `₹1,23,456.00`), `date_table` (`DD-MM-YYYY`), and `datetime_detail` (`12 Dec 2026, 4:30 pm`).

### Developer Styleguide
Set `DEBUG=true` in the environment and visit `/_styleguide` to inspect all buttons, badges, alerts, and empty states.
