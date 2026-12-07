/* Local, dependency-free table sorting. Missing values remain last in either direction. */
(() => {
  document.querySelectorAll('[data-sortable]').forEach(table => {
    table.querySelectorAll('th button').forEach((button, index) => {
      button.addEventListener('click', () => {
        const header = button.parentElement;
        const direction = header.getAttribute('aria-sort') === 'ascending' ? -1 : 1;
        table.querySelectorAll('th').forEach(th => th.setAttribute('aria-sort', 'none'));
        header.setAttribute('aria-sort', direction === 1 ? 'ascending' : 'descending');
        const rows = Array.from(table.tBodies[0].rows);
        rows.sort((a, b) => {
          const x = a.cells[index].dataset.sort, y = b.cells[index].dataset.sort;
          if (!x || !y) return !x === !y ? 0 : !x ? 1 : -1;
          return direction * (Number.isFinite(Number(x)) && Number.isFinite(Number(y))
            ? Number(x) - Number(y) : x.localeCompare(y));
        });
        rows.forEach(row => table.tBodies[0].appendChild(row));
      });
    });
  });
})();
