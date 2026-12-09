/* Minimal dependency-free chart layer for the session viewer.
 *
 * Forms (dataviz method):
 *   line(mount, opts)   - change-over-time; 1 club = single line + end label,
 *                         2+ clubs = a colored line per club + legend chips,
 *                         hover crosshair over the shared shot axis
 *   shotMap(mount, pts) - dispersion scatter; color × shape per club
 *                         (composite encoding, so identity is never
 *                         color-alone), distance grid, per-mark hover
 * Marks use --viz-club-* tokens; text and grid stay in ink tokens; one axis
 * per chart. Hover everywhere there is a plot.
 */
(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";
  var tooltip = document.getElementById("viz-tooltip");

  function el(tag, attrs, text) {
    var node = document.createElementNS(NS, tag);
    for (var k in attrs) node.setAttribute(k, attrs[k]);
    if (text != null) node.textContent = text;
    return node;
  }
  function fmt(v, d) { return v == null ? "–" : v.toFixed(d == null ? 1 : d); }
  function clubColor(slot) { return "var(--viz-club-" + (slot % 8) + ")"; }
  function showTip(html, ev) {
    tooltip.innerHTML = html;
    tooltip.style.opacity = "1";
    var pad = 12, w = tooltip.offsetWidth, h = tooltip.offsetHeight;
    var x = ev.clientX + pad, y = ev.clientY + pad;
    if (x + w > window.innerWidth - 8) x = ev.clientX - w - pad;
    if (y + h > window.innerHeight - 8) y = ev.clientY - h - pad;
    tooltip.style.left = x + "px";
    tooltip.style.top = y + "px";
  }
  function hideTip() { tooltip.style.opacity = "0"; }
  document.addEventListener("mouseleave", hideTip);

  function niceTicks(min, max, count) {
    if (max === min) { max = min + 1; }
    var span = max - min, step = Math.pow(10, Math.floor(Math.log10(span / count)));
    var err = (span / count) / step;
    if (err >= 7.5) step *= 10; else if (err >= 3.5) step *= 5; else if (err >= 1.5) step *= 2;
    var ticks = [], v = Math.ceil(min / step) * step;
    for (; v <= max + step * 1e-6; v += step) ticks.push(+v.toFixed(10));
    return ticks;
  }

  function legendChips(series) {
    if (!series.length || series.length === 1 && !series[0].club) return null;
    var div = document.createElement("div");
    div.className = "legend";
    series.forEach(function (s) {
      var chip = document.createElement("span");
      chip.className = "chip";
      chip.innerHTML = '<i style="background:' + clubColor(s.slot) + '"></i>';
      chip.appendChild(document.createTextNode(s.club || "all shots"));
      div.appendChild(chip);
    });
    return div;
  }

  /* ---- line chart (one or more club series) ---- */
  function line(mount, opts) {
    var series = opts.series;
    // index → shot numbers/values flattened across series
    var allNs = [];
    series.forEach(function (s) { s.ns.forEach(function (n) { if (allNs.indexOf(n) === -1) allNs.push(n); }); });
    allNs.sort(function (a, b) { return a - b; });
    var xIndex = {}; allNs.forEach(function (n, i) { xIndex[n] = i; });

    var W = 480, H = 230, L = 48, R = 14, T = 12, B = 30;
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, class: "viz-svg", role: "img" });
    var vmax = -Infinity, vmin = Infinity;
    series.forEach(function (s) { s.values.forEach(function (v) { vmax = Math.max(vmax, v); vmin = Math.min(vmin, v); }); });
    var pad = (vmax - vmin) * 0.08 || Math.abs(vmax) * 0.08 || 1;
    var y1 = vmin - pad, y2 = vmax + pad;
    function X(i) {
      if (allNs.length === 1) return L + (W - L - R) / 2;
      return L + ((W - L - R) * i) / (allNs.length - 1);
    }
    function Y(v) { return T + (H - T - B) * (1 - (v - y1) / (y2 - y1)); }
    var ticks = niceTicks(y1, y2, 4).filter(function (t) { return t >= y1 && t <= y2; });
    ticks.forEach(function (t) {
      svg.appendChild(el("line", { x1: L, x2: W - R, y1: Y(t), y2: Y(t), stroke: "var(--viz-grid)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: L - 6, y: Y(t) + 3.5, "text-anchor": "end", "font-size": 11 }, fmt(t, opts.decimals)));
    });
    svg.appendChild(el("line", { x1: L, x2: W - R, y1: H - B, y2: H - B, stroke: "var(--axis)", "stroke-width": 1 }));
    var skip = Math.ceil(allNs.length / 12);
    allNs.forEach(function (n, i) {
      if (i % skip === 0 || i === allNs.length - 1)
        svg.appendChild(el("text", { x: X(i), y: H - 8, "text-anchor": "middle", "font-size": 11 }, String(n)));
    });

    var chips = legendChips(series);
    if (chips) mount.appendChild(chips);

    var lastLabels = [];
    series.forEach(function (s) {
      var pts = s.ns.map(function (n) { return { x: X(xIndex[n]), y: Y(s.values[s.ns.indexOf(n)]) }; });
      svg.appendChild(el("path", { d: pts.map(function (p, i) { return (i ? "L" : "M") + p.x + " " + p.y; }).join(" "),
                                    class: "viz-line", style: "stroke:" + clubColor(s.slot) }));
      pts.forEach(function (p) {
        svg.appendChild(el("circle", { cx: p.x, cy: p.y, r: 3.5, class: "viz-point", style: "fill:" + clubColor(s.slot) }));
      });
      if (series.length === 1) {
        // single series: selective direct label at line end
        lastLabels.push(el("text", { x: pts[pts.length - 1].x - 6, y: pts[pts.length - 1].y - 8,
          "text-anchor": "end", "font-size": 11.5, "font-weight": 600, fill: "var(--ink)" },
          fmt(s.values[s.values.length - 1], opts.decimals) + (opts.unit ? " " + opts.unit : "")));
      } else {
        // multi-series: club name at line end (text wears ink, mark wears hue)
        lastLabels.push(el("text", { x: pts[pts.length - 1].x - 6, y: pts[pts.length - 1].y - 8,
          "text-anchor": "end", "font-size": 11.5, "font-weight": 600 },
          s.club + " " + fmt(s.values[s.values.length - 1], opts.decimals)));
        lastLabels[lastLabels.length - 1].setAttribute("fill", "var(--ink)");
      }
    });
    lastLabels.forEach(function (t) { svg.appendChild(t); });

    // crosshair + nearest-point tooltip across series
    var halo = el("line", { class: "viz-crosshair", x1: 0, x2: 0, y1: T, y2: H - B, visibility: "hidden" });
    var haloDot = el("circle", { r: 5, class: "viz-crosshair-dot", visibility: "hidden" });
    svg.appendChild(halo); svg.appendChild(haloDot);
    var hit = el("rect", { x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent" });
    hit.addEventListener("mousemove", function (ev) {
      var rect = svg.getBoundingClientRect();
      var mx = ((ev.clientX - rect.left) / rect.width) * W;
      var i = 0, best = Infinity;
      allNs.forEach(function (_, j) {
        var d = Math.abs(X(j) - mx);
        if (d < best) { best = d; i = j; }
      });
      halo.setAttribute("x1", X(i)); halo.setAttribute("x2", X(i));
      halo.setAttribute("visibility", "visible");
      var shotN = allNs[i];
      var rows = "<b>Shot " + shotN + "</b>";
      series.forEach(function (s) {
        var idx = s.ns.indexOf(shotN);
        if (idx === -1) return;
        var v = s.values[idx];
        haloDot.setAttribute("cx", X(i)); haloDot.setAttribute("cy", Y(v));
        haloDot.setAttribute("visibility", "visible");
        haloDot.style.fill = clubColor(s.slot);
        rows += '<div class="tt-row"><span>' + (s.club || "all shots") + "</span><span><b>" +
          fmt(v, opts.decimals) + (opts.unit ? " " + opts.unit : "") + "</b></span></div>";
      });
      showTip(rows, ev);
    });
    hit.addEventListener("mouseleave", function () {
      halo.setAttribute("visibility", "hidden");
      haloDot.setAttribute("visibility", "hidden");
      hideTip();
    });
    svg.appendChild(hit);
    mount.appendChild(svg);
  }

  /* ---- shot map (dispersion; color × shape per club) ---- */
  var SHAPES = ["circle", "diamond", "triangle", "square"];
  function marker(kind, x, y, r, color) {
    switch (kind) {
      case "diamond": return el("path", { d: "M" + x + " " + (y - r) + " L" + (x + r) + " " + y + " L" + x + " " + (y + r) + " L" + (x - r) + " " + y + " Z", class: "viz-shape", style: "fill:" + color + ";stroke:var(--card);stroke-width:2" });
      case "triangle": return el("path", { d: "M" + x + " " + (y - r * 1.2) + " L" + (x + r) + " " + (y + r * 0.75) + " L" + (x - r) + " " + (y + r * 0.75) + " Z", class: "viz-shape", style: "fill:" + color + ";stroke:var(--card);stroke-width:2" });
      case "square": return el("rect", { x: x - r * 0.9, y: y - r * 0.9, width: r * 1.8, height: r * 1.8, rx: 2, class: "viz-shape", style: "fill:" + color + ";stroke:var(--card);stroke-width:2" });
      default: return el("circle", { cx: x, cy: y, r: r, class: "viz-shape", style: "fill:" + color + ";stroke:var(--card);stroke-width:2" });
    }
  }
  function shotMap(mount, points) {
    if (!points.length) return;
    var W = 300, H = 470, L = 40, R = 40, T = 16, B = 34;
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, class: "viz-svg", role: "img" });
    var carries = points.map(function (p) { return p.carry; });
    var lats = points.map(function (p) { return p.lateral; });
    var yMax = Math.max.apply(null, carries);
    var y0 = Math.max(0, Math.min.apply(null, carries) - 25);
    var y1 = Math.ceil((yMax + 25) / 50) * 50;
    var latMax = Math.max(25, Math.max.apply(null, lats.map(Math.abs)) + 6);
    function Y(c) { return T + (H - T - B) * (1 - (c - y0) / (y1 - y0)); }
    function X(l) { return W / 2 + (l / latMax) * ((W - L - R) / 2); }
    for (var c = Math.ceil(y0 / 50) * 50; c <= y1; c += 50) {
      svg.appendChild(el("line", { x1: L, x2: W - R, y1: Y(c), y2: Y(c), stroke: c % 100 === 0 ? "var(--viz-grid)" : "var(--line)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: 6, y: Y(c) + 3.5, "font-size": 11 }, c + " yd"));
    }
    svg.appendChild(el("line", { x1: W / 2, x2: W / 2, y1: T, y2: H - B, stroke: "var(--axis)", "stroke-width": 1.5 }));
    svg.appendChild(el("line", { x1: L, x2: L, y1: T, y2: H - B, stroke: "var(--line)" }));
    svg.appendChild(el("line", { x1: W - R, x2: W - R, y1: T, y2: H - B, stroke: "var(--line)" }));
    svg.appendChild(el("text", { x: L, y: H - 8, "text-anchor": "middle", "font-size": 11 }, "L"));
    svg.appendChild(el("text", { x: W - R, y: H - 8, "text-anchor": "middle", "font-size": 11 }, "R"));
    // session-average crosshair (neutral ink: it is context, not a series)
    var mC = carries.reduce(function (a, b) { return a + b; }, 0) / carries.length;
    var mL = lats.reduce(function (a, b) { return a + b; }, 0) / lats.length;
    var cx = X(mL), cy = Y(mC);
    svg.appendChild(el("circle", { cx: cx, cy: cy, r: 10, fill: "none", stroke: "var(--axis)", "stroke-width": 1.5 }));
    svg.appendChild(el("line", { x1: cx - 14, x2: cx + 14, y1: cy, y2: cy, stroke: "var(--axis)", "stroke-width": 1.5 }));
    svg.appendChild(el("line", { x1: cx, x2: cx, y1: cy - 14, y2: cy + 14, stroke: "var(--axis)", "stroke-width": 1.5 }));
    svg.appendChild(el("text", { x: cx, y: cy - 18, "text-anchor": "middle", "font-size": 11.5, "font-weight": 600, fill: "var(--ink)" }, fmt(mC, 1) + " avg"));
    // club legend (identity channel alongside color+shape)
    var clubsSeen = [];
    points.forEach(function (p) {
      if (clubsSeen.indexOf(p.club) === -1) clubsSeen.push(p.club);
    });
    if (clubsSeen.length > 1 && clubsSeen.some(Boolean)) {
      var legend = document.createElement("div");
      legend.className = "legend";
      clubsSeen.forEach(function (club) {
        var slot = (points.find(function (p) { return p.club === club; }) || {}).slot || 0;
        var chip = document.createElement("span");
        chip.className = "chip";
        chip.innerHTML = '<i style="background:' + clubColor(slot) + '"></i>';
        chip.appendChild(document.createTextNode(club || "no club"));
        legend.appendChild(chip);
      });
      mount.appendChild(legend);
    }
    points.forEach(function (p) {
      var color = clubColor(p.slot || 0);
      var kind = SHAPES[(p.slot || 0) % 4];
      var x = X(p.lateral), y = Y(p.carry);
      var dot = marker(kind, x, y, 6.5, color);
      var hit = el("circle", { cx: x, cy: y, r: 15, class: "viz-hit" });
      var lat = p.lateral >= 0 ? "R +" : "L −";
      var rows = "<b>Shot " + p.n + (p.club ? " · " + p.club : "") + "</b>" +
        '<div class="tt-row"><span>Carry</span><span><b>' + fmt(p.carry) + " yd</b></span></div>" +
        '<div class="tt-row"><span>Offline</span><span><b>' + lat + fmt(Math.abs(p.lateral), 1) + " yd</b></span></div>" +
        (p.ball_speed != null ? '<div class="tt-row"><span>Ball speed</span><span>' + fmt(p.ball_speed) + " mph</span></div>" : "") +
        (p.smash != null ? '<div class="tt-row"><span>Smash</span><span>' + fmt(p.smash, 2) + "</span></div>" : "") +
        (p.launch != null ? '<div class="tt-row"><span>Launch</span><span>' + fmt(p.launch) + "°</span></div>" : "") +
        (p.spin != null ? '<div class="tt-row"><span>Spin</span><span>' + Math.round(p.spin) + " rpm</span></div>" : "");
      hit.addEventListener("mousemove", function (ev) { showTip(rows, ev); });
      hit.addEventListener("mouseleave", hideTip);
      svg.appendChild(dot); svg.appendChild(hit);
    });
    mount.appendChild(svg);
  }

  window.VIZ = { line: line, shotMap: shotMap, fmt: fmt };
})();
