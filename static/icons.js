// Small, consistently sized SVGs keep every control on the same baseline.
function cardIcon(name) {
  const paths = {
    drag: '<circle cx="6" cy="4" r="1"/><circle cx="12" cy="4" r="1"/><circle cx="6" cy="9" r="1"/><circle cx="12" cy="9" r="1"/><circle cx="6" cy="14" r="1"/><circle cx="12" cy="14" r="1"/>',
    history: '<path d="M4 4v10M14 4v10M4 9h10"/>',
    // A camera: ZFS snapshot history, beside the pool history "H" on one card.
    snapshots: '<path d="M2 6h3l1.5-2h5L13 6h3v8H2z"/><circle cx="9" cy="10" r="2.5"/>',
    close: '<path d="m5 5 8 8M13 5l-8 8"/>',
    info: '<circle cx="9" cy="9" r="7"/><path d="M9 8v5M9 5v.5"/>',
    refresh: '<path d="M15 4v4h-4M3 14v-4h4M4 6a6 6 0 0 1 10-1l1 3M14 12a6 6 0 0 1-10 1l-1-3"/>',
    // Columns with arrows out to their edges: fit the table's columns.
    fit: '<path d="M2 3v12M9 3v12M16 3v12M4 9h3M11 9h3M6 7l1 2-1 2M12 7l-1 2 1 2"/>',
    width: '<rect x="2" y="4" width="14" height="10" rx="1"/><path d="m6 7-2 2 2 2m6-4 2 2-2 2"/>',
  };
  return `<svg viewBox="0 0 18 18" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]}</svg>`;
}
