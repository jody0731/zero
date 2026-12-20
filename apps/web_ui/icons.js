/* A single stroke grid keeps workbench actions legible in either theme. */

const paths = {
  pin: "M14 3l7 7-3 1-4 4-1 5-9-9 5-1 4-4z M9 15l-6 6",
  code: "M7 7l-5 5 5 5 M17 7l5 5-5 5 M14 4l-4 16",
  copy: "M9 9h11v12H9z M15 6V3H4v12h2",
  health: "M2 12h5l3-8 4 16 3-8h5",
  status: "M5 20v-4 M10 20v-8 M15 20V8 M20 20V4",
  forward: "M13 5l7 7-7 7 M4 12h16",
  info: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0 M12 11v5 M12 7.5v.5",
  attach: "M8 12.5l7-7a3.6 3.6 0 0 1 5 5l-9.3 9.3a5.25 5.25 0 0 1-7.4-7.4L13 2.7 M17 8l-8.2 8.3a1.8 1.8 0 0 1-2.6-2.6L14 6",
  mic: "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0z M5 10v1a7 7 0 0 0 14 0v-1 M12 18v4 M9 22h6",
  stop: "M5 5h14v14H5z",
  chevron: "M9 5l7 7-7 7",
  down: "M5 9l7 7 7-7",
  back: "M11 5l-7 7 7 7 M4 12h16",
  check: "M4 12l5 5L20 6",
  search: "M4 10a6.5 6.5 0 1 1 13 0 6.5 6.5 0 1 1-13 0 M15.5 15l5 5",
  more: "M5 12h.02 M12 12h.02 M19 12h.02",
  folder: "M3 5a1 1 0 0 1 1-1h5l2.5 3H20a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z",
  send: "M12 20V4 M5 11l7-7 7 7",
  link: "M10 14l4-4 M7 11l-2 2a4.2 4.2 0 1 0 6 6l2-2 M11 7l2-2a4.2 4.2 0 1 1 6 6l-2 2",
  archive: "M4 9h16v11H4z M3 4h18v5H3z M9 13h6",
  trash: "M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7 M14 10v7",
  key: "M13 7a4 4 0 1 0 8 0 4 4 0 1 0-8 0 M14 10L3 21 M5 19l-2-2 M8 16l-2-2",
  accounts: "M8 11a4 4 0 1 1 8 0a4 4 0 0 1-8 0 M5 20a7 6 0 0 1 14 0 M2 12a10 10 0 1 1 20 0a10 10 0 1 1-20 0",
  models: "M4 6l8-4 8 4-8 4z M4 11l8 4 8-4 M4 16l8 4 8-4",
  advanced: "M3 6l5 5-5 5 M11 17h10",
  overview: "M3 4h18v16H3z M3 10h18 M10 10v10",
  orchestration: "M9 3h6v5H9z M12 8v4 M5 16v-4h14v4 M2 16h6v5H2z M16 16h6v5h-6z",
  tasks: "M3 4h18v16H3z M7 9l3 3-3 3 M13 15h4",
  files: "M2.5 6a2 2 0 0 1 2-2H9l2 3h8.5a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-15a2 2 0 0 1-2-2z M2.5 10h19",
  desktop: "M3 4h18v13H3z M12 17v3 M8 21h8 M5 12h6v3H5z",
  expand: "M4 9V4h5 M15 4h5v5 M20 15v5h-5 M9 20H4v-5",
  shrink: "M9 4v5H4 M15 4v5h5 M20 15h-5v5 M9 20v-5H4",
  collapse: "M3 4h18v16H3z M15 4v16 M8 9l3 3-3 3",
  open: "M3 4h18v16H3z M15 4v16 M10 9l-3 3 3 3",
  workshop: "M3 16l11-11 5 5L8 21H3z M12 7l5 5 M18 3h3v3 M13 21h8 M3 6h5 M5.5 3.5v5",
  settings: "M3 7h3 M10 7h11 M3 17h11 M18 17h3 M6 7a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M14 17a2 2 0 1 0 4 0a2 2 0 1 0-4 0",
  branch: "M6 3v12 M6 15a3 3 0 1 0 0 6a3 3 0 1 0 0-6 M18 3a3 3 0 1 0 0 6a3 3 0 1 0 0-6 M18 9c0 5-6 4-9 7",
  home: "M3 11l9-8 9 8v9H3z M9 20v-7h6v7",
  history: "M3 9a9 9 0 1 1 0 6 M3 4v5h5 M12 7v5l4 2",
  new: "M5 12h14 M12 5v14",
  chat: "M3 4h18v13H9l-6 4z M7 9h10 M7 13h6",
  edit: "M4 16L16 4l4 4L8 20H4z M14 6l4 4",
  remove: "M5 5l14 14M19 5L5 19",
  file: "M5 3h9l5 5v13H5z M14 3v6h5 M9 13h6 M9 17h5",
  diff: "M3 4h18v16H3z M12 4v16 M5 12h5 M7.5 9.5v5 M14 12h5",
  refresh: "M4 9A8 8 0 0 1 18 6l2 2 M20 3v5h-5 M20 15a8 8 0 0 1-14 3l-2-2 M4 21v-5h5",
  play: "M6 3l14 9-14 9z",
};

export function icon(name, size = 17) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  const path = document.createElementNS(namespace, "path");
  path.setAttribute("d", paths[name] || paths.overview);
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", size);
  svg.setAttribute("height", size);
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", name === "more" ? "3.5" : "1.65");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");
  svg.append(path);
  return svg;
}

// The ring follows the original wordmark's 10-unit grid. The glyph stays
// still as the light moves clockwise through its sixteen dots.
export function dotRing(wordmark = false) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.classList.add("dot-ring");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("viewBox", wordmark ? "0 0 252 92" : "-9 1 90 90");
  const ring = [[36, 16], [46, 16], [56, 26], [56, 36], [56, 46], [56, 56], [56, 66], [46, 76],
    [36, 76], [26, 76], [16, 66], [16, 56], [16, 46], [16, 36], [16, 26], [26, 16]];
  ring.forEach(([x, y]) => {
    const dot = document.createElementNS(ns, "circle");
    dot.setAttribute("cx", x + (wordmark ? 180 : 0));
    dot.setAttribute("cy", y);
    dot.setAttribute("r", 4.45);
    svg.append(dot);
  });
  return svg;
}

export function decorate(button, name) {
  button.prepend(icon(name));
  return button;
}
