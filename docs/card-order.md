# Card order

The optional `card_order` list in dashboard `config.json` sets the host's default
layout. It works with both the Python and Lua backends. Reload the dashboard
after editing the list.

```json
"card_order": ["plugin-nas.main", "cpu", "mem", "containers", "history:cpu"]
```

Use card keys, not titles: built-ins use their `data-card-id` (such as `cpu`),
plugins use `plugin-<entry>.<card>` (or `plugin-<entry>` for a pending entry),
and history uses `history:<metric>`. Extra history views have their own
`history:<instance>` keys. Configuring a history position does not open the view.

Placement uses browser-saved keys first, then configured keys, then the normal
card order. Unlisted cards keep their normal relative order. Duplicate and
malformed keys are ignored. Valid keys for unavailable cards are kept so a
plugin can return to its configured or saved position. Plugin defaults follow
the server's current card list, even when cards first arrive in different polls.

Dragging cards saves a browser override. Existing saved layouts remain in force;
**Reset Layout** removes that override and restores the configured order. Reset
retains its existing other effects: it closes history views and resets widths,
open panels, sorting, visibility overrides, and history length.

Opening history does not save an override for the whole layout. **+ view** saves
an `after` reference to its source view so the new view remains beside it after
reload. Explicit browser or configured placement for that view takes precedence.
Missing or cyclic references fall back to normal placement. Explicitly closing
an extra view removes its saved placement, width, Info state, and references to
it. Temporarily unavailable plugin views keep their saved settings.
