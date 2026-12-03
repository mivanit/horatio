# Themes

A theme is one CSS file in this folder, `themes/<name>.css`. The **Theme** picker
in the toolbar lists every theme here; each browser remembers its own choice
(localStorage key `horatioTheme`). **Default** means no theme file.

Built-in themes have readable names and four palette swatches, grouped into
Everyday, Retro, Cinematic and Accessibility. Additional theme files appear under
Custom. The picker scrolls on short screens; arrow keys, Home and End move between
options, Enter selects, and Escape closes it and returns focus to the trigger.
Tabbing past either end also closes the picker and returns focus. Long custom
names wrap in the list and truncate in the toolbar to fit narrow screens.
Display names do not change filenames or saved theme IDs.

- **Name**: letters, digits, `_` and `-` only, and not `default`. Other files
  are ignored.
- **Loading**: the page loads the theme right after `static/style.css` and
  before any script runs, because the scripts read colors from CSS once at
  startup. Choosing a theme therefore reloads the page.
- **Adding one**: on Linux, drop the file here; it shows up in the picker
  straight away. On OpenWrt, add it here and rerun `lua/install-openwrt.sh`, which
  copies themes into `www/themes/` and writes the list (symlinks are copied as
  files, since uhttpd won't serve them).
- **Iterating**: a plain reload shows an edit. The Linux server sends themes
  with `Cache-Control: no-cache`; on OpenWrt, rerunning the installer gives
  theme URLs a new version stamp.

## Shipped themes

All themes use local styling and installed fonts; none downloads artwork or fonts.

| Theme ID | Appearance |
| --- | --- |
| `default` | Dark monochrome surfaces, colorful data |
| `light` | The default layout on white |
| `parchment` | Warm ivory, dark ink, teal and rust |
| `amber` | Crisp amber terminal, without glow or blinking |
| `slate` | Layered navy-gray surfaces with cool chart colors |
| `daybreak` | Retro glass, glossy blue-green title bars and raised controls |
| `pixel-desk` | Early desktop, striped titles, stippled background and square controls |
| `tabtop` | Warm gray panels with yellow title tabs |
| `ripple` | Liquid-glass-inspired highlights, translucent frames and floating controls |
| `wiretap` | Numbered violet modules, acid-green accents and chunky workstation controls |
| `vector` | Luminous double frames, hard corners and segmented usage bars on black |
| `afterglow` | Charcoal panels, thin cyan seams, quiet controls and larger headline readings |
| `classic` | Beveled gray windows, navy title bars and a teal desktop |
| `high-contrast` | Black and white, heavier edges and larger labels |
| `print` | Black ink on white, no motion; reports, printing and e-ink |
| `phosphor` | Green-screen terminal with scanlines and glow |

Ripple approximates glass with static gradients, asymmetric borders and inset
shadows. Only small floating popups use a modest backdrop blur; there are no
displacement maps, animated filters, extra scripts or per-card backdrop filters.
Its popup fill remains readable without blur. Daybreak uses backdrop blur where
supported and an opaque fallback otherwise. Both keep charts and tables opaque
and respect `prefers-reduced-transparency`.

Classic places controls and refresh timers in a blue gradient bar, followed by
a pale-blue title/readings strip, both contained inside the beveled frame.

Wiretap, Vector and Afterglow use static CSS borders, gradients and small edge
shadows. Text and chart traces stay sharp; there are no extra animations,
backdrop filters, downloaded fonts or artwork. Warning and error frames retain
their status colors, even when the decorative palette uses several accents.

## Checking themes

The normal test suite checks variables, small-text/value-scale contrast, theme
discovery, palette previews against their CSS, and JavaScript behavior. The real-browser check uses Node
18+ and an installed Chromium-family browser, with no browser automation package.
It runs the synthetic demo on a temporary loopback port, never the live backend.
The Checks workflow enables it in the Python 3.13 job using the runner's Chrome
and the checksum-verified Chart.js asset from the existing demo builder. Other
Python versions do not repeat this browser-only work. Locally it remains opt-in:

```sh
HORATIO_BROWSER=/path/to/chromium uv run --locked pytest tests/frontend/test_browser_themes.py -q -s
```

Use an actual browser executable, not a desktop launcher. When `HORATIO_BROWSER`
is unset, pytest skips this one test. If configured but missing or broken, it
fails. Containers that cannot use Chromium's sandbox can explicitly set
`HORATIO_BROWSER_NO_SANDBOX=1` for this local fixture.

The test uses the pinned `static/chart.umd.min.js` from an existing installation
and checks its SHA-256. For a fresh checkout, build the demo once with
`docs/build-demo.sh /tmp/horatio-demo`, then set
`HORATIO_CHARTJS=/tmp/horatio-demo/static/chart.umd.min.js`. The test itself never
downloads dependencies or accesses real metrics.

Every discovered theme is checked at 360, 420, 768, 1024 and 1480px widths,
including live, history and plugin charts, actual stylesheet loading, picker
entries, keyboard focus, overflow, warning/error states, and motion preferences.
It also checks picker groups, swatches, arrow/Home/End navigation, Escape focus
restoration, and scrolling to the final option on a 568×320 landscape screen.
The grid uses one column through 900px and at most two through 1200px, preserving
a saved one-column choice and restoring the requested count on larger screens.
Classic frame geometry, its status field and focus ring, and Ripple's low-cost/reduced-transparency
behavior have dedicated checks. Screenshots and a JSON report go under pytest's
temporary test directory; `-s` prints its location. Screenshots aid review;
assertions check behavior and geometry rather than comparing time-varying pixels.

## Variables

The full list, grouped and commented, is the `:root` block at the top of
[`static/style.css`](../static/style.css); that block is the reference. A
theme overrides any of them in its own `:root`. Every color in the stylesheet
comes from these variables. Tinted backgrounds (warning and error highlights)
are mixed from the status colors with `color-mix()`, so they follow
automatically.

Groups:

- **Backgrounds** (`--bg-*`), **borders** (`--border-*`), **text** (`--text-*`).
- **Status** (`--color-success`, `--color-error`, `--color-warning`, ...).
- **Chart series** (`--color-download`, `--color-gpu`, `--color-ping-0..2`, ...).
- **Typography**: `--font-family` (the page and the chart text).
- **Shape**: `--radius-xs` to `--radius-xl`, `--shadow-color`.
- **Charts**: `--chart-font-size` and `--chart-radius`, unitless numbers
  (write `12`, not `12px`).
- **Motion**: `--motion-enabled: 0` disables numeric interpolation and chart
  tooltip fades (Print uses this). Pair it with CSS animation/transition
  overrides for a theme that must never animate. All themes respect the system
  `prefers-reduced-motion` setting for CSS effects and numeric interpolation;
  chart tooltip motion is set when the page loads.
- **Value scales** (`--scale-*`): the colors for "how much" on the CPU core
  bars and the process table's numbers. Load, CPU and rates blend
  `--scale-low` → `--scale-mid` → `--scale-high`; a rate under 1 KB/s is
  `--scale-idle`; CPU time and threads blend `--scale-info-low` →
  `--scale-info-high`; memory uses `--scale-mem-0` to `--scale-mem-7`, one per
  size step. Blends need colors the canvas can read as RGB (hex, `rgb()`,
  names).
- **`color-scheme`**: `dark` by default; a light theme sets `light` so that
  native inputs and scrollbars match.

Any CSS color syntax works (`#abc`, `rgb()`, names, `color-mix()`): the
charts normalise colors before adding transparency.

## What only variables reach

- **Charts** are drawn on canvas, so selectors can't style them. Lines,
  fills, grid lines, ticks, tooltips and chart fonts follow the chart-series,
  `--border-color`, `--text-*`, `--bg-card`, `--font-family` and `--chart-*`
  variables.
- **Colors set inline from JS**: legend dots, drive usage bars, the power
  legend, and status text all follow variables. A selector can still override
  them, but needs `!important`.

## Selectors

The stylesheet uses classes, almost no ids, and no `!important`; fonts are
set only on `body` (everything else inherits). Useful groups when restyling
shapes rather than colors:

- **Cards**: `.card`, `.card-header`, `.card h2`, `.card-header .value`,
  `.chart-container`, `.history-card`.
- **Toolbar**: `.top-controls`, `.toolbar-left`, `.toolbar-right`, `h1`,
  `.poll-label`, `.status`.
- **Buttons**: `.reset-btn`, `.dropdown-trigger`, `.dropdown-trigger-small`,
  `.toggle-btn`, `.history-btn`, `.history-icon-btn`, `.history-close-btn`,
  `.history-refresh-btn`, `.history-settings-btn`, `.mode-toggle-btn`,
  `.refresh-btn`, `.refresh-btn-small`, `.trace-btn`, `.unit-toggle-btn`,
  `.range-toggle`. Use `.card-toolbar button` to cover every card control,
  including info, hide and width buttons, and its hover/pressed/expanded states.
- **Popups and tooltips**: `.dropdown-picker` (with `.dropdown-picker-item`),
  `.history-settings-popup`, `.status-tooltip`, `.toast`, and `#ping-tooltip`,
  the one tooltip every hover text, chart and bar on the page uses.
- **Inputs**: `input`, `select`, `.dropdown-picker-input`,
  `.history-range-input`, `.history-settings-input`.
- **Tables and bars**: `.table-container`, `.data-table th`, `.data-table td`,
  `.drive-usage-bar-container`, `.segment-bar` (height: `--segment-bar-height`),
  and the state badges `.hw-pill` with `.hw-pill-ok`, `-warn`, `-bad`, `-info`
  and `-muted`.

To square every corner, including round dots and pills,
`*, *::before, *::after { border-radius: 0 !important; }` is fine.

## Not themeable

- The favicon.
- The terminal view (`/text`, `tui.py`).
