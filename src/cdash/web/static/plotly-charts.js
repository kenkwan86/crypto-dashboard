/* Renders every <div class="pchart" data-fig='{"data":…,"layout":…}'> with Plotly, in the page's
   dark theme. "@name" strings in a figure are theme tokens: var(--name) from app.css. */
(function () {
  if (!window.Plotly) return;
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue("--" + name).trim();
  const resolve = (x) =>
    typeof x === "string" && x[0] === "@" ? v(x.slice(1)) || x
      : Array.isArray(x) ? x.map(resolve)
        : x && typeof x === "object"
          ? Object.fromEntries(Object.entries(x).map(([k, y]) => [k, resolve(y)])) : x;
  const merge = (a, b) => {
    const out = { ...a };
    for (const [k, y] of Object.entries(b || {})) {
      out[k] = y && typeof y === "object" && !Array.isArray(y) && a[k] && typeof a[k] === "object"
        ? merge(a[k], y) : y;
    }
    return out;
  };
  const axis = {
    gridcolor: v("line"), linecolor: v("line-2"), zerolinecolor: v("line-2"),
    tickfont: { color: v("dim") }, title: { font: { color: v("mut"), size: 10 } },
    automargin: true,
  };
  const theme = {
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: v("ground"),
    font: { family: v("mono"), size: 11, color: v("dim") },
    margin: { l: 56, r: 24, t: 30, b: 36 },
    xaxis: axis, yaxis: axis, yaxis2: { ...axis, gridcolor: "rgba(0,0,0,0)" },
    hoverlabel: { bgcolor: v("panel-2"), bordercolor: v("line-2"),
                  font: { family: v("mono"), color: v("fg"), size: 11 } },
    legend: { font: { color: v("dim") } },
  };
  const selector = {
    bgcolor: v("panel-2"), activecolor: v("line-2"), bordercolor: v("line-2"), borderwidth: 1,
    font: { color: v("fg"), size: 10 }, x: 0, y: 1.02, yanchor: "bottom",
  };
  const config = { responsive: true, displayModeBar: false, scrollZoom: false };
  document.querySelectorAll(".pchart[data-fig]").forEach((el) => {
    const fig = resolve(JSON.parse(el.dataset.fig));
    const layout = merge(theme, fig.layout);
    layout.dragmode = false;
    if (layout.xaxis && layout.xaxis.rangeselector) {
      layout.xaxis.rangeselector = merge(selector, layout.xaxis.rangeselector);
    }
    el.textContent = "";
    Plotly.newPlot(el, fig.data, layout, config);
  });
})();
