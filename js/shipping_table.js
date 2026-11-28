// Read one rendered table in a single snapshot; MUI inserts rows before filling cells.
const normalized = value => (value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/\s+/g, ' ').trim().toLowerCase();
for (const table of document.querySelectorAll('table')) {
  if (!table.getClientRects().length || table.closest('[hidden], [aria-hidden="true"]')) continue;
  const headers = Array.from(table.querySelectorAll('thead th')).map(cell => normalized(cell.textContent));
  const trackingColumn = headers.findIndex(value => /^(no\.?|numero|n[°º])\s*(de\s*)?rastreo$/.test(value));
  if (trackingColumn < 0) continue;
  const column = name => headers.findIndex(value => value === name);
  const get = (cells, name) => (cells[column(name)]?.textContent || '').trim();
  const shipments = [];
  for (const row of table.querySelectorAll('tbody tr')) {
    const cells = Array.from(row.querySelectorAll('td'));
    const guide = (cells[trackingColumn]?.textContent || '').replace(/\s+/g, '').trim();
    // A placeholder or partially hydrated row is not shipping information yet.
    if (!/^[a-z0-9][a-z0-9-]{4,119}$/i.test(guide) || !/\d/.test(guide)) return [];
    const urlCell = cells[column('url de rastreo')];
    shipments.push({
      carrier: get(cells, 'transportista').replace(/_MKP$/i, ''),
      tracking_number: guide,
      guide_status: get(cells, 'estado de la guia'),
      guide_type: get(cells, 'tipo de guia'),
      tracking_url: urlCell?.querySelector('a[href]')?.href || '',
      logistics_charge_status: get(cells, 'estado cobro logistico')
    });
  }
  return shipments;
}
return [];
