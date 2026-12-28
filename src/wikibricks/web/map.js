// The map: groups of linked pages as a chart, with one selected topic and its connections.
"use strict";
(() => {
  const canvas = document.querySelector("#map");
  const chart = canvas?.parentElement;
  if (!canvas) return;
  const pen = canvas.getContext("2d");
  const foot = document.querySelector(".chart-foot");
  const panel = document.querySelector("#topic");
  const overview = panel.innerHTML;
  const state = document.querySelector("#map-state");
  const input = document.querySelector("#wiki-search");
  const found = document.querySelector("#found");
  const still = matchMedia("(prefers-reduced-motion:reduce)");
  const TURN = Math.PI * (3 - Math.sqrt(5)); // the golden angle spreads points evenly
  const KINDS = { mentions: "mentions", related: "related", extends: "extends", contradicts: "contradicts", supersedes: "replaces", cites: "cites" };

  let pages = [], links = [], groups = [], sessions = [];
  let selected = -1, hovered = null, extent = null;
  let view = { x: 0, y: 0, k: 1 }, minimum = 0.1, flight = 0, queued = false, colour = {};

  const cut = (text, length) => (text.length > length ? text.slice(0, length).replace(/\s+\S*$/, "") + "…" : text);
  const twoLines = (text) => {
    if (text.length <= 22) return [text];
    const words = text.split(" ");
    let first = words.shift();
    while (words.length && (first + " " + words[0]).length <= 22) first += " " + words.shift();
    return words.length ? [first, cut(words.join(" "), 24)] : [first];
  };
  const pageUrl = (path) => "/page/" + path.split("/").map(encodeURIComponent).join("/");
  const mapUrl = (page) => "/?page=" + encodeURIComponent(page.path);

  function element(tag, properties = {}, ...children) {
    const node = Object.assign(document.createElement(tag), properties);
    node.append(...children);
    return node;
  }

  /* Layout: deterministic, so the same wiki always gives the same chart. */

  function distances(members, near) {
    return members.map((start) => {
      const steps = new Map([[start, 0]]);
      for (const at of steps.keys()) for (const next of near[at]) if (!steps.has(next)) steps.set(next, steps.get(at) + 1);
      return members.map((member) => steps.get(member) ?? 4);
    });
  }

  function placeGroup(group, near) {
    const members = [...group.members].sort((a, b) => pages[b].weight - pages[a].weight || a - b);
    const steps = distances(members, near);
    const order = members.map((_, i) => i).sort((a, b) => steps[0][a] - steps[0][b] || a - b);
    const spot = [];
    order.forEach((i, rank) => (spot[i] = [Math.sqrt(rank) * Math.cos(rank * TURN), Math.sqrt(rank) * Math.sin(rank * TURN)]));
    // Stress majorization: distance on the chart follows distance in links.
    for (let round = 0; round < 60; round++) {
      for (let i = 0; i < spot.length; i++) {
        let sum = 0, x = 0, y = 0;
        for (let j = 0; j < spot.length; j++) {
          if (i === j) continue;
          const dx = spot[i][0] - spot[j][0], dy = spot[i][1] - spot[j][1], length = Math.hypot(dx, dy) || 1e-3;
          const step = steps[i][j], weight = 1 / (step * step);
          sum += weight;
          x += weight * (spot[j][0] + (step * dx) / length);
          y += weight * (spot[j][1] + (step * dy) / length);
        }
        if (sum) spot[i] = [x / sum, y / sum];
      }
    }
    const reach = Math.max(...spot.map(([x, y]) => Math.hypot(x, y)), 1e-3);
    // One far page would squeeze the rest into the middle, so the inner ones move out a little.
    for (const point of spot) {
      const r = Math.hypot(...point) || 1e-3, scale = (group.r * 0.88 * (r / reach) ** 0.65) / r;
      point[0] *= scale; point[1] *= scale;
    }
    for (let round = 0; round < 120; round++) {
      for (let i = 0; i < spot.length; i++) for (let j = 0; j < i; j++) {
        const dx = spot[i][0] - spot[j][0], dy = spot[i][1] - spot[j][1], length = Math.hypot(dx, dy) || 1e-3;
        const overlap = pages[members[i]].r + pages[members[j]].r + 7 - length;
        if (overlap <= 0) continue;
        const push = (overlap / length) * 0.3;
        spot[i][0] += dx * push; spot[i][1] += dy * push; spot[j][0] -= dx * push; spot[j][1] -= dy * push;
      }
    }
    members.forEach((member, i) => { pages[member].x = group.x + spot[i][0]; pages[member].y = group.y + spot[i][1]; });
  }

  function placeEverything() {
    const near = pages.map(() => new Set());
    const between = groups.map(() => groups.map(() => 0));
    for (const { a, b } of links) {
      near[a].add(b); near[b].add(a);
      const [from, to] = [pages[a].group, pages[b].group];
      if (from !== null && to !== null && from !== to) { between[from][to]++; between[to][from]++; }
    }
    // The chart fills the screen it opens on: wide on a desk, tall on a phone.
    const tall = size().h > size().w, [wide, high] = tall ? [60, 90] : [90, 60], [pullX, pullY] = tall ? [0.994, 0.9975] : [0.9975, 0.994];
    groups.forEach((group, i) => {
      group.r = 26 + 17 * Math.sqrt(group.size);
      group.x = Math.cos(i * TURN) * wide * Math.sqrt(i + 0.3);
      group.y = Math.sin(i * TURN) * high * Math.sqrt(i + 0.3);
    });
    for (let round = 0; round < 900; round++) {
      for (let i = 0; i < groups.length; i++) for (let j = 0; j < i; j++) {
        const a = groups[i], b = groups[j], dx = a.x - b.x, dy = a.y - b.y, length = Math.hypot(dx, dy) || 1e-3;
        const gap = length - (a.r + b.r) * 1.1 - 72; // room for a name between two groups
        const move = gap < 0 ? -gap * 0.4 : round < 600 ? -gap * Math.min(between[i][j], 6) * 0.0009 : 0;
        a.x += (dx / length) * move; a.y += (dy / length) * move; b.x -= (dx / length) * move; b.y -= (dy / length) * move;
      }
      if (round < 600) for (const group of groups) { group.x *= pullX; group.y *= pullY; }
    }
    groups.forEach((group) => placeGroup(group, near));
    const reach = Math.max(120, ...groups.map((group) => Math.hypot(group.x, group.y) + group.r));
    const loose = pages.filter((page) => page.group === null).sort((a, b) => b.weight - a.weight);
    const placed = new Set();
    let turn = 0;
    for (const page of loose) {
      if (placed.has(page)) continue;
      const r = groups.length ? Math.sqrt((reach + 45) ** 2 + turn * 2600) : 44 * Math.sqrt(turn + 0.5);
      const x = r * Math.cos(turn * TURN), y = r * Math.sin(turn * TURN);
      turn++;
      // Pages linked only to each other stay side by side.
      const together = new Set([pages.indexOf(page)]);
      for (const at of together) for (const next of near[at]) if (pages[next].group === null) together.add(next);
      [...together].forEach((at, i) => { pages[at].x = x + i * 26; pages[at].y = y + (i % 2) * 12; placed.add(pages[at]); });
    }
    const shapes = groups.length ? groups : loose.map((page) => ({ x: page.x, y: page.y, r: 40 }));
    extent = {
      left: Math.min(...shapes.map((s) => s.x - s.r)), right: Math.max(...shapes.map((s) => s.x + s.r)),
      top: Math.min(...shapes.map((s) => s.y - s.r)), bottom: Math.max(...shapes.map((s) => s.y + s.r)),
    };
    for (const page of pages) page.sessions.forEach((session, i) => {
      const r = page.r + 3.5 + 1.7 * Math.sqrt(i);
      session.x = page.x + r * Math.cos(i * TURN); session.y = page.y + r * Math.sin(i * TURN);
    });
  }

  /* Camera */

  const size = () => ({ w: chart.clientWidth, h: chart.clientHeight });
  const toScreen = (point) => [(point.x - view.x) * view.k + size().w / 2, (point.y - view.y) * view.k + size().h / 2];
  const clamp = (k) => Math.min(9, Math.max(minimum, k));

  function wholeMap() {
    const { w, h } = size(), above = 46, below = foot.offsetHeight + 46; // room for names, the key and the buttons
    const k = Math.min(2.5, (w - 16) / (extent.right - extent.left), (h - above - below) / (extent.bottom - extent.top));
    return { x: (extent.left + extent.right) / 2, y: (extent.top + extent.bottom) / 2 + (below - above) / 2 / k, k };
  }

  // The topic together with everything it is connected to.
  function around(i) {
    const points = [pages[i], ...pages[i].links.map((link) => pages[link.other])], { w, h } = size();
    const xs = points.map((point) => point.x), ys = points.map((point) => point.y);
    const [left, right, top, bottom] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    const k = Math.min(2.2, (w * 0.72) / (right - left || 1), (h * 0.72) / (bottom - top || 1));
    return { x: (left + right) / 2, y: (top + bottom) / 2, k: clamp(k) };
  }

  function fly(target) {
    cancelAnimationFrame(flight);
    if (still.matches || document.hidden) { view = target; draw(); return; }
    const from = { ...view }, began = performance.now();
    const step = (now) => {
      const t = Math.min(1, (now - began) / 420), e = 1 - 2 ** (-10 * t) * (1 - t);
      view = { x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e, k: from.k * (target.k / from.k) ** e };
      draw();
      if (t < 1) flight = requestAnimationFrame(step);
    };
    flight = requestAnimationFrame(step);
  }

  function zoomBy(factor, x = size().w / 2, y = size().h / 2, animate = false) {
    const k = clamp(view.k * factor), dx = x - size().w / 2, dy = y - size().h / 2;
    const target = { x: view.x + dx / view.k - dx / k, y: view.y + dy / view.k - dy / k, k };
    if (animate) fly(target); else { cancelAnimationFrame(flight); view = target; paint(); }
  }

  /* Drawing */

  function readColours() {
    const style = getComputedStyle(document.documentElement);
    for (const name of ["ground", "tint", "ink", "muted", "edge", "cross", "session", "finder", "group-name"]) colour[name] = style.getPropertyValue("--" + name).trim();
  }

  function paint() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; draw(); });
  }

  const dot = (page) => page.r * Math.min(view.k, 0.75 + view.k * 0.3);

  function disc(x, y, r, fill) { pen.beginPath(); pen.arc(x, y, r, 0, 7); pen.fillStyle = fill; pen.fill(); }

  function draw() {
    const { w, h } = size(), ratio = devicePixelRatio || 1;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
      canvas.width = Math.round(w * ratio); canvas.height = Math.round(h * ratio);
    }
    pen.setTransform(ratio, 0, 0, ratio, 0, 0);
    pen.clearRect(0, 0, w, h);
    const near = new Set(selected < 0 ? [] : pages[selected].links.map((link) => link.other));
    for (const group of groups) { const [x, y] = toScreen(group); disc(x, y, group.r * 1.1 * view.k, colour.tint); }

    for (const hot of [false, true]) for (const link of links) {
      if ((link.a === selected || link.b === selected) !== hot) continue;
      const [x1, y1] = toScreen(pages[link.a]), [x2, y2] = toScreen(pages[link.b]);
      pen.beginPath(); pen.moveTo(x1, y1); pen.lineTo(x2, y2);
      pen.strokeStyle = hot ? colour.finder : pages[link.a].group === pages[link.b].group ? colour.edge : colour.cross;
      pen.lineWidth = hot ? 1.7 : pages[link.a].group === pages[link.b].group ? 0.9 : 0.7;
      pen.stroke();
    }

    const shown = (x, y, pad = 60) => x > -pad && y > -pad && x < w + pad && y < h + pad;
    const each = view.k < 1.6 ? 14 : 200, star = Math.min(3.2, 0.55 + view.k * 0.42);
    pages.forEach((page, i) => {
      const [x, y] = toScreen(page);
      if (!shown(x, y)) return;
      for (const session of page.sessions.slice(0, each)) { const [sx, sy] = toScreen(session); disc(sx, sy, star, colour.session); }
      disc(x, y, dot(page) + 1, colour.ground);
      disc(x, y, dot(page), near.has(i) ? colour.finder : page.group === null ? colour.muted : colour.ink);
    });
    if (selected >= 0) {
      const [x, y] = toScreen(pages[selected]);
      pen.beginPath(); pen.arc(x, y, dot(pages[selected]) + 6, 0, 7);
      pen.strokeStyle = colour.finder; pen.lineWidth = 2.4; pen.stroke();
    }

    // Names: placed by importance; a name that would cover another one waits for a closer look.
    const edge = canvas.getBoundingClientRect(), marks = [];
    const taken = [...foot.children].map((part) => part.getBoundingClientRect()).filter((box) => box.width)
      .map((box) => [box.left - edge.left, box.top - edge.top, box.right - edge.left, box.bottom - edge.top]); // the key and the buttons
    pages.forEach((page, i) => {
      const [x, y] = toScreen(page), r = dot(page) + 1;
      if (shown(x, y)) marks.push({ i, group: page.group, main: i === selected || near.has(i), box: [x - r, y - r, x + r, y + r] });
    });
    const crosses = (a, b) => a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];
    pen.lineJoin = "round";
    const name = (lines, x, y, font, fill, halo, { centred, force, avoid = [] } = {}) => {
      pen.font = font;
      const widths = lines.map((line) => pen.measureText(line).width), width = Math.max(...widths);
      const height = parseFloat(font.match(/([\d.]+)px/)[1]);
      let left = centred ? x - width / 2 : x;
      if (centred && x > 0 && x < w) left = Math.max(8, Math.min(left, w - width - 8));
      const box = [left - 3, y - height * (1.05 * lines.length - 0.05), left + width + 3, y + 4];
      if (!force && (!shown(left, y, 0) && !shown(left + width, y, 0))) return false;
      if (!force && (taken.some((other) => crosses(box, other)) || avoid.some((mark) => crosses(box, mark.box)))) return false;
      taken.push(box);
      if (force) { pen.fillStyle = halo; pen.fillRect(box[0], box[1], box[2] - box[0], box[3] - box[1]); }
      pen.lineWidth = 3.5; pen.strokeStyle = halo; pen.fillStyle = fill;
      lines.forEach((line, i) => {
        const from = centred ? left + (width - widths[i]) / 2 : left, base = y - (lines.length - 1 - i) * height * 1.05;
        pen.strokeText(line, from, base); pen.fillText(line, from, base);
      });
      return true;
    };
    const label = (i, force, strong) => {
      const [x, y] = toScreen(pages[i]);
      if (!shown(x, y, 0)) return;
      const text = cut(pages[i].label, view.k > 2.4 ? 60 : 36), gap = dot(pages[i]) + (i === selected ? 11 : 5);
      const font = `${strong ? 600 : 400} ${strong ? 14 : 13}px "Source Sans 3",sans-serif`;
      pen.font = font;
      const width = pen.measureText(text).width, right = [x + gap, y + 4], left = [x - gap - width, y + 4], below = [x - width / 2, y + gap + 12];
      const spots = (x + gap + width > w - 6 ? [left, below] : [right, left, below]).filter(([from]) => from > 4 && from + width < w - 4);
      // Next to a selected topic only its own dots must stay visible; elsewhere every dot must.
      const avoid = marks.filter((mark) => mark.i !== i && (mark.main || !(strong || near.has(i))));
      const put = (spot, must) => name([text], ...spot, font, strong ? colour.finder : colour.ink, pages[i].group === null ? colour.ground : colour.tint, { force: must, avoid });
      if (!force) return spots.some((spot) => put(spot, false));
      const free = ([from, base]) => !avoid.some((mark) => crosses([from - 3, base - 14, from + width + 3, base + 4], mark.box));
      put(spots.find(free) ?? spots[0] ?? right, true);
    };
    if (selected >= 0) label(selected, true, true);
    if (hovered && hovered.page !== undefined && hovered.page !== selected) label(hovered.page, true, true);
    if (hovered?.session) { const [x, y] = toScreen(hovered.session); name([cut(hovered.session.title, 60)], x + 8, y + 4, '600 14px "Source Sans 3",sans-serif', colour.finder, colour.ground, { force: true }); }
    for (const [index, group] of groups.entries()) {
      const height = Math.round(Math.min(30, (12.5 + Math.sqrt(group.size) * 1.3) * Math.min(1, 0.45 + view.k) * Math.max(1, view.k ** 0.35)));
      const [x, middle] = toScreen(group), r = group.r * 1.1 * view.k, names = [twoLines(group.name), [cut(group.name, 25)], [group.name.slice(0, 16).trim() + "…"]];
      const avoid = marks.filter((mark) => mark.main || (mark.group !== null && mark.group !== index));
      const under = (lines) => middle + r + height * lines.length;
      const alone = (y) => groups.every((other) => { const [ox, oy] = toScreen(other); return other === group || Math.hypot(ox - x, oy - y) > other.r * 1.1 * view.k + 24; });
      const spots = names.flatMap((lines) => [[lines, middle - r - 5], ...(alone(under(lines)) ? [[lines, under(lines)]] : [])]);
      // The largest groups always get a name, even if it has to cover a small dot next door.
      const tries = [avoid, ...(index < 5 ? [[]] : [])].flatMap((dots) => spots.map((spot) => [...spot, dots]));
      for (const [lines, y, dots] of tries) {
        if (y > 12 && y < h - foot.offsetHeight - 14 && name(lines, x, y, `italic 400 ${height}px "Source Serif 4",serif`, colour["group-name"], colour.ground, { centred: true, avoid: dots })) break;
      }
    }
    for (const i of near) label(i, false, false);
    const limit = view.k < 0.9 ? groups.length : view.k < 1.6 ? 70 : pages.length;
    for (const i of ranked.slice(0, limit)) if (i !== selected && !near.has(i) && !(groups[pages[i].group]?.hub === i && view.k < 1.4)) label(i, false, false);
  }

  let ranked = [];

  /* Topic panel */

  function list(rows, limit) {
    const items = element("ul"), box = element("div", {}, items);
    const add = (part) => items.append(...part.map((row) => element("li", {}, element("small", { textContent: row.note }), row.link)));
    add(rows.slice(0, limit));
    if (rows.length > limit) {
      const more = element("button", { type: "button", className: "more", textContent: `Show all ${rows.length}` });
      more.onclick = () => { add(rows.slice(limit)); more.remove(); };
      box.append(more);
    }
    return box;
  }

  function heading(text, count) { return element("h3", {}, text + " ", element("span", { textContent: count })); }

  function showTopic(i) {
    const page = pages[i], group = groups[page.group];
    const kind = page.path.startsWith("topics/") ? "Topic" : page.path.startsWith("projects/") ? "Project page" : page.path.startsWith("guides/") ? "Guide" : "Synthesis";
    const parts = [
      element("h1", { textContent: page.label, tabIndex: -1 }),
      element("p", { className: "meta", textContent: `${kind}${group ? " in " + group.name : ""}, updated ${page.updated.replaceAll("-", "\u2011")}` }),
    ];
    if (page.summary) parts.push(element("p", { textContent: page.summary }));
    const closer = element("button", { type: "button", className: "button", textContent: "Zoom to topic" });
    closer.onclick = () => fly({ x: page.x, y: page.y, k: Math.max(view.k, 3.2) });
    parts.push(element("p", { className: "actions" }, element("a", { className: "button primary", href: pageUrl(page.path), textContent: "Read page" }), closer));
    if (page.links.length) {
      const rows = [...page.links].sort((a, b) => (a.kind === "mentions") - (b.kind === "mentions") || pages[b.other].weight - pages[a.other].weight);
      parts.push(heading("Connected to", rows.length), list(rows.map((link) => {
        const anchor = element("a", { href: mapUrl(pages[link.other]), textContent: pages[link.other].label });
        anchor.dataset.page = pages[link.other].path;
        return { note: KINDS[link.kind] ?? link.kind, link: anchor };
      }), 12));
    } else parts.push(heading("Connected to", 0), element("p", { className: "meta", textContent: "No page links here yet. Links appear as agents curate this topic." }));
    parts.push(heading("Sessions", page.sessions.length));
    parts.push(page.sessions.length
      ? list(page.sessions.map((session) => ({ note: session.date, link: element("a", { href: pageUrl(session.path), title: session.harness, textContent: cut(session.title, 90) }) })), 8)
      : element("p", { className: "meta", textContent: "No session is filed under this page." }));
    panel.replaceChildren(...parts);
    panel.scrollTop = 0;
  }

  function select(i, { move = true, record = true, focus = false } = {}) {
    selected = i;
    if (i < 0) panel.innerHTML = overview; else showTopic(i);
    if (focus) panel.querySelector("h1").focus({ preventScroll: true }); // the link that was followed is gone
    for (const anchor of document.querySelectorAll(".groups a[aria-current]")) anchor.removeAttribute("aria-current");
    if (i >= 0) {
      const anchor = document.querySelector(`.groups a[data-page="${CSS.escape(pages[i].path)}"]`);
      anchor?.setAttribute("aria-current", "true");
      const folder = anchor?.closest("details");
      if (folder && !folder.open) { for (const other of document.querySelectorAll(".groups details[open]")) other.open = false; folder.open = true; }
      const box = document.querySelector(".groups");
      if (anchor && box.scrollHeight > box.clientHeight) {
        const away = anchor.getBoundingClientRect().top - box.getBoundingClientRect().top;
        if (away < 0 || away > box.clientHeight - 40) box.scrollTop += away - box.clientHeight / 2;
      }
      if (chart.getBoundingClientRect().bottom < 120) chart.scrollIntoView({ block: "start" }); // small screens
    }
    document.title = (i < 0 ? "Map" : pages[i].label) + " · WikiBricks";
    if (record) history.pushState(null, "", i < 0 ? "/" : mapUrl(pages[i]));
    if (i >= 0 && move) {
      const frame = around(i), { w, h } = size();
      const seen = [pages[i], ...pages[i].links.map((link) => pages[link.other])].every((page) => {
        const [x, y] = toScreen(page);
        return x > 30 && x < w - 60 && y > 30 && y < h - 60;
      });
      if (!seen || view.k < frame.k * 0.75) return fly(frame);
    }
    draw();
  }

  /* Pointer and keyboard */

  function hit(x, y) {
    let best = null, reach = 9;
    pages.forEach((page, i) => {
      const [px, py] = toScreen(page), away = Math.hypot(px - x, py - y) - dot(page);
      if (away < reach) { reach = away; best = { page: i }; }
    });
    if (view.k > 2 && reach > 1) {
      reach = Math.min(reach, 6);
      for (const session of sessions) { const [sx, sy] = toScreen(session), away = Math.hypot(sx - x, sy - y); if (away < reach) { reach = away; best = { session }; } }
    }
    return best;
  }

  const fingers = new Map();
  let travelled = 0;
  canvas.addEventListener("pointerdown", (event) => {
    canvas.setPointerCapture(event.pointerId); fingers.set(event.pointerId, [event.offsetX, event.offsetY]);
    if (fingers.size === 1) travelled = 0;
  });
  canvas.addEventListener("pointermove", (event) => {
    const before = fingers.get(event.pointerId), now = [event.offsetX, event.offsetY];
    if (!before) {
      const target = hit(...now);
      if (target?.page !== hovered?.page || target?.session !== hovered?.session) { hovered = target; chart.classList.toggle("over", !!target); paint(); }
      return;
    }
    cancelAnimationFrame(flight);
    travelled += Math.hypot(now[0] - before[0], now[1] - before[1]);
    if (fingers.size === 2) {
      const other = [...fingers].find(([id]) => id !== event.pointerId)[1];
      const gap = (point) => Math.hypot(point[0] - other[0], point[1] - other[1]);
      zoomBy(gap(now) / (gap(before) || 1), (now[0] + other[0]) / 2, (now[1] + other[1]) / 2);
    } else if (travelled > 4) {
      chart.classList.add("drag");
      view.x -= (now[0] - before[0]) / view.k; view.y -= (now[1] - before[1]) / view.k; paint();
    }
    fingers.set(event.pointerId, now);
  });
  const release = (event) => {
    const click = event.type === "pointerup" && fingers.size === 1 && travelled <= 4;
    fingers.delete(event.pointerId); chart.classList.remove("drag");
    if (!click) return;
    const target = hit(event.offsetX, event.offsetY);
    if (target?.session) location.href = pageUrl(target.session.path);
    else if (target) select(target.page, { move: false });
    else if (selected >= 0) select(-1);
  };
  canvas.addEventListener("pointerup", release);
  canvas.addEventListener("pointercancel", release);
  canvas.addEventListener("pointerleave", () => { if (hovered) { hovered = null; paint(); } });
  canvas.addEventListener("wheel", (event) => { event.preventDefault(); zoomBy(Math.exp(-event.deltaY * (event.ctrlKey ? 0.012 : 0.0022)), event.offsetX, event.offsetY); }, { passive: false });
  canvas.addEventListener("keydown", (event) => {
    const step = 70 / view.k;
    const move = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[event.key];
    if (move) { view.x += move[0]; view.y += move[1]; paint(); }
    else if (event.key === "+" || event.key === "=") zoomBy(1.4, undefined, undefined, true);
    else if (event.key === "-") zoomBy(1 / 1.4, undefined, undefined, true);
    else if (event.key === "0") fly(wholeMap());
    else if (event.key === "Escape" && selected >= 0) select(-1);
    else return;
    event.preventDefault();
  });
  document.querySelector("#zoom-in").onclick = () => zoomBy(1.6, undefined, undefined, true);
  document.querySelector("#zoom-out").onclick = () => zoomBy(1 / 1.6, undefined, undefined, true);
  document.querySelector("#zoom-all").onclick = () => fly(wholeMap());

  document.addEventListener("click", (event) => {
    const anchor = event.target.closest("a[data-page]");
    if (!anchor || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const i = pages.findIndex((page) => page.path === anchor.dataset.page);
    if (i < 0) return;
    event.preventDefault();
    select(i, { focus: panel.contains(anchor) });
  });
  for (const folder of document.querySelectorAll(".groups details[data-group]")) folder.querySelector("summary").addEventListener("click", () => {
    const group = groups[Number(folder.dataset.group)];
    if (!group || folder.open) return;
    for (const other of document.querySelectorAll(".groups details[open]")) other.open = false;
    const { w, h } = size();
    fly({ x: group.x, y: group.y, k: clamp(Math.min(3, (Math.min(w, h) * 0.42) / group.r)) });
  });
  addEventListener("popstate", () => fromAddress(true));

  /* Search: titles here, full text on the search page */

  let options = [], active = -1;
  function suggest() {
    const words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const matches = (text) => words.every((word) => text.includes(word));
    options = [];
    if (words.length) {
      for (const i of ranked) if (matches((pages[i].title + " " + pages[i].path).toLowerCase())) options.push({ text: pages[i].label, note: groups[pages[i].group]?.name ?? "few or no links", run: () => select(i, { focus: true }) });
      options = options.slice(0, 8);
      for (const session of sessions) { if (options.length >= 13) break; if (matches(session.title.toLowerCase())) options.push({ text: session.title, note: "session " + session.date, run: () => (location.href = pageUrl(session.path)) }); }
      options.push({ text: `Search all text for “${input.value.trim()}”`, note: "", run: () => input.form.submit() });
    }
    active = words.length ? 0 : -1;
    showOptions();
  }
  function showOptions() {
    found.replaceChildren(...options.map((option, i) => {
      const row = element("li", { id: "found-" + i, role: "option" }, element("span", { textContent: option.text }), element("small", { textContent: cut(option.note, 28) }));
      row.setAttribute("aria-selected", i === active);
      row.onpointerdown = (event) => { event.preventDefault(); choose(i); };
      return row;
    }));
    found.hidden = !options.length;
    input.setAttribute("aria-expanded", !found.hidden);
    if (active >= 0) { input.setAttribute("aria-activedescendant", "found-" + active); found.children[active].scrollIntoView({ block: "nearest" }); }
    else input.removeAttribute("aria-activedescendant");
  }
  function choose(i) { const { run } = options[i]; input.blur(); run(); }
  input.addEventListener("input", suggest);
  input.addEventListener("focus", suggest);
  input.addEventListener("blur", () => { options = []; active = -1; showOptions(); });
  input.addEventListener("keydown", (event) => {
    if (!options.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") active = (active + (event.key === "ArrowDown" ? 1 : options.length - 1)) % options.length;
    else if (event.key === "Enter") { event.preventDefault(); return choose(active); }
    else if (event.key === "Escape") { options = []; active = -1; }
    else return;
    event.preventDefault(); showOptions();
  });
  addEventListener("keydown", (event) => { if (event.key === "/" && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) { event.preventDefault(); input.focus(); } });

  /* Start */

  function fromAddress(move) {
    const query = new URLSearchParams(location.search), path = query.get("page") ?? query.get("focus");
    const i = path ? pages.findIndex((page) => page.path === path) : -1;
    select(i, { move, record: false });
  }

  async function start() {
    const response = await fetch("/map.json");
    if (!response.ok) throw new Error(response.status);
    const data = await response.json();
    sessions = data.sessions; // those without a page are only in the search
    pages = data.pages.map((page) => ({ ...page, links: [], sessions: [] }));
    links = data.links.map(([a, b, kind]) => ({ a, b, kind }));
    for (const { a, b, kind } of links) { pages[a].links.push({ other: b, kind }); pages[b].links.push({ other: a, kind }); }
    for (const session of sessions) pages[session.page]?.sessions.push(session);
    for (const page of pages) { page.weight = page.links.length * 2 + page.sessions.length; page.r = 1.6 + 1.05 * Math.sqrt(page.weight); }
    groups = data.groups.map((group, i) => ({ ...group, members: pages.flatMap((page, j) => (page.group === i ? [j] : [])) }));
    ranked = pages.map((_, i) => i).sort((a, b) => pages[b].weight - pages[a].weight || a - b);
    if (!pages.length) return;
    await Promise.all(['14px "Source Sans 3"', '600 14px "Source Sans 3"', 'italic 20px "Source Serif 4"'].map((font) => document.fonts.load(font)));
    readColours();
    placeEverything();
    view = wholeMap(); minimum = view.k * 0.45;
    state.hidden = true;
    fromAddress(true);
    new ResizeObserver(() => { minimum = wholeMap().k * 0.45; paint(); }).observe(chart);
    matchMedia("(prefers-color-scheme:dark)").addEventListener("change", () => { readColours(); draw(); });
  }
  start().catch((error) => { state.hidden = false; state.textContent = `The map could not be loaded (${error.message}). Reload this page, or use the list of groups.`; });
})();
