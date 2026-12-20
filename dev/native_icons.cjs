// Rebuild the shortcut, dock, taskbar and tray artwork from the same O.
// Run with Node 22.12+ from a development checkout.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { crc32, deflateSync } = require("node:zlib");
const root = path.resolve(__dirname, "..");
const output = process.argv[2] || root;
const svg = fs.readFileSync(path.join(root, "apps/web_ui/favicon-dark-still.svg"), "utf8");
// Grid positions are ten SVG units apart. The central dot is at (36, 46).
const grid = new Map();
const dots = svg.split('<g class="dot-ring">')[1];
for (const [, x, y] of dots.matchAll(/<circle cx="(\d+)" cy="(\d+)"/g)) {
  grid.set((Number(y) - 46) + (Number(x) - 36) / 10, grid.size);
}
if (grid.size !== 16) throw new Error("Expected a 16-dot ring");

// A neutral tile keeps the comet visible against both light and dark desktops.
// Leave out the background dots at the smallest sizes.
function draw(side, step = 0) {
  const pitch = side / (side === 16 ? 8 : side < 32 ? 8.3 : 9.25);
  const radius = side <= 24 ? .488 : .445;
  const corner = side * .224;
  const inset = side * .498 - corner;
  const rim = Math.min(side * .01 + .52, 2.2);
  const samples = side < 64 ? 10 : side < 128 ? 6 : 3;
  const trail = Array.from({ length: 16 }, (_, i) => {
    const shade = ((step - i + 16) % 16 / 15) ** 1.25;
    return [255 - 108 * shade, 97 - 41 * shade, 87 - 35 * shade];
  });
  const pixels = Buffer.alloc(side * side * 4);
  for (let y = 0; y < side; y++) for (let x = 0; x < side; x++) {
    let n = 0, red = 0, green = 0, blue = 0;
    for (let sy = 0; sy < samples; sy++) for (let sx = 0; sx < samples; sx++) {
      const u = x + (sx + .5) / samples - side / 2;
      const v = y + (sy + .5) / samples - side / 2;
      const edge = Math.hypot(Math.max(Math.abs(u) - inset, 0), Math.max(Math.abs(v) - inset, 0));
      if (edge > corner) continue;
      const col = u / pitch, row = v / pitch;
      const dx = Math.round(col), dy = Math.round(row);
      const lit = trail[grid.get(10 * dy + dx)];
      let color = edge > corner - rim ? [77, 75, 77] : [25, 25, 28];
      if ((lit || (side >= 24 && Math.max(Math.abs(dx), Math.abs(dy)) <= 3))
          && Math.hypot(col - dx, row - dy) <= (lit ? radius : .34)) {
        color = lit || [55, 54, 58];
      }
      red += color[0];
      green += color[1];
      blue += color[2];
      n++;
    }
    if (n) pixels.set([red / n, green / n, blue / n, n * 255 / samples ** 2].map(Math.round),
      (y * side + x) * 4);
  }
  return pixels;
}

function word(value) {
  const bytes = Buffer.alloc(4);
  bytes.writeUInt32BE(value);
  return bytes;
}

function chunk(name, data) {
  const bytes = Buffer.concat([Buffer.from(name), data]);
  return Buffer.concat([word(data.length), bytes, word(crc32(bytes))]);
}

function png(width, height, pixels) {
  const stride = 4 * width;
  const scan = Buffer.alloc((stride + 1) * height);
  for (let y = 0; y < height; y++) pixels.copy(scan, y * (stride + 1) + 1, y * stride, (y + 1) * stride);
  const header = Buffer.concat([word(width), word(height), Buffer.from([8, 6, 0, 0, 0])]);
  return Buffer.concat([Buffer.from("89504e470d0a1a0a", "hex"), chunk("IHDR", header),
    chunk("IDAT", deflateSync(scan, { level: 9 })), chunk("IEND", Buffer.alloc(0))]);
}

function windows(sizes, images) {
  const table = Buffer.alloc(6 + sizes.length * 16);
  table.writeUInt16LE(1, 2);
  table.writeUInt16LE(sizes.length, 4);
  let offset = table.length;
  sizes.forEach((side, i) => {
    const entry = 6 + 16 * i;
    table[entry] = table[entry + 1] = side % 256;
    table.writeUInt16LE(1, entry + 4);
    table.writeUInt16LE(32, entry + 6);
    table.writeUInt32LE(images[side].length, entry + 8);
    table.writeUInt32LE(offset, entry + 12);
    offset += images[side].length;
  });
  return Buffer.concat([table, ...sizes.map(side => images[side])]);
}

function mac(images) {
  const sizes = { icp4: 16, icp5: 32, icp6: 64, ic07: 128, ic08: 256, ic09: 512, ic10: 1024,
    ic11: 32, ic12: 64, ic13: 256, ic14: 512 };
  const block = (name, data) => Buffer.concat([Buffer.from(name), word(data.length + 8), data]);
  return block("icns", Buffer.concat(Object.entries(sizes).map(([key, side]) => block(key, images[side]))));
}

function tray() {
  const width = 16 * 64, height = 16 + 32 + 48 + 64;
  const pixels = Buffer.alloc(width * height * 4);
  let top = 0;
  for (const side of [16, 32, 48, 64]) {
    for (let i = 0; i < 16; i++) {
      const frame = draw(side, i);
      for (let y = 0; y < side; y++) {
        frame.copy(pixels, ((top + y) * width + side * i) * 4, y * side * 4, (y + 1) * side * 4);
      }
    }
    top += side;
  }
  return png(width, height, pixels);
}

const sizes = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256];
const images = Object.fromEntries([...sizes, 512, 1024].map(side => [side, png(side, side, draw(side))]));
for (const [name, bytes] of [
  ["packaging/icon.png", images[1024]],
  ["packaging/icon.ico", windows(sizes, images)],
  ["packaging/icon.icns", mac(images)],
  ["apps/desktop/tray.png", tray()],
]) {
  const target = path.join(output, name);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, bytes);
}
