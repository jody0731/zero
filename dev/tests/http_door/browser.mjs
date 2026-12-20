// Shared Playwright browser launcher for HTTP door and Web UI tests.
import { accessSync, constants } from 'node:fs';
import { createRequire } from 'node:module';
import { delimiter, join } from 'node:path';

const require = createRequire(import.meta.url);
export const { chromium } = require('playwright');

const EXECUTABLE_NAMES = [
  'google-chrome-stable',
  'google-chrome',
  'chromium',
  'chromium-browser',
];

const FALLBACK_DIRS = ['/usr/bin', '/usr/local/bin'];

function isExecutable(filePath) {
  if (!filePath) return false;
  try {
    accessSync(filePath, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function findExecutable() {
  if (process.env.BROWSER_EXECUTABLE) return process.env.BROWSER_EXECUTABLE;
  try {
    const bundled = chromium.executablePath();
    if (isExecutable(bundled)) return bundled;
  } catch {}
  const searchDirs = [
    ...(process.env.PATH ? process.env.PATH.split(delimiter) : []),
    ...FALLBACK_DIRS,
  ];
  for (const dir of searchDirs) {
    if (!dir) continue;
    for (const name of EXECUTABLE_NAMES) {
      const candidate = join(dir, name);
      if (isExecutable(candidate)) return candidate;
    }
  }
  return undefined;
}

export async function launchBrowser(options = {}) {
  const executablePath = options.executablePath ?? findExecutable();
  return chromium.launch({
    headless: true,
    ...options,
    ...(executablePath ? { executablePath } : {}),
  });
}
