'use strict';

const fs = require('fs');
const path = require('path');
const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');

const DEFAULT_LOOKBACK_SECONDS = 3 * 24 * 60 * 60; // 3 days
const STATE_OVERLAP_SECONDS = 7200; // 2 hours
const INITIAL_FETCH_LIMIT = 80;
const MAX_FETCH_LIMIT = 1000;
const DOWNLOAD_TIMEOUT_MS = 60000;
const DOWNLOAD_SLEEP_MS = 500;
const READY_SYNC_WAIT_MS = 30000;
const MAX_DOWNLOAD_RETRIES = 3;
const ALLOWED_EXT_REGEX = /\.(pdf|pptx|docx)$/i;

/**
 * Formats a Unix timestamp (seconds) as local YYYY-MM-DD HH:MM:SS.
 * @param {number} unixSeconds
 * @returns {string}
 */
function formatLocalTs(unixSeconds) {
  if (!unixSeconds || !Number.isFinite(unixSeconds)) {
    return 'unknown';
  }
  const d = new Date(unixSeconds * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

const DEFAULT_STATE_FILE = path.resolve(__dirname, '../state/sync_state.json');
const INBOX_DIR = path.resolve(__dirname, '../WA_Inbox');

/**
 * Sleeps for the specified duration in milliseconds.
 * @param {number} ms
 * @returns {Promise<void>}
 */
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Parses CLI arguments: --global-cutoff <unix_seconds> and --state-file <path>.
 * Supports both `--flag value` and `--flag=value`.
 * @param {string[]} argv
 * @returns {{ globalCutoff: number, stateFile: string }}
 */
function parseArgs(argv) {
  let globalCutoff = Math.floor(Date.now() / 1000) - DEFAULT_LOOKBACK_SECONDS;
  let stateFile = DEFAULT_STATE_FILE;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];

    if (arg === '--global-cutoff' || arg.startsWith('--global-cutoff=')) {
      const rawVal = arg.includes('=') ? arg.slice(arg.indexOf('=') + 1) : argv[++i];
      if (rawVal === undefined || rawVal === '') {
        throw new Error('Missing value for --global-cutoff');
      }
      const parsed = Number(rawVal);
      if (!Number.isFinite(parsed) || parsed < 0) {
        throw new Error(`Invalid --global-cutoff value: "${rawVal}"`);
      }
      globalCutoff = Math.floor(parsed);
    } else if (arg === '--state-file' || arg.startsWith('--state-file=')) {
      const rawPath = arg.includes('=') ? arg.slice(arg.indexOf('=') + 1) : argv[++i];
      if (!rawPath) {
        throw new Error('Missing value for --state-file');
      }
      stateFile = path.resolve(rawPath);
    }
  }

  return { globalCutoff, stateFile };
}

/**
 * Loads per-chat last-seen timestamps from the state file if it exists.
 * Supports either `{ "<chatId>": <ts> }` or `{ "chats": { "<chatId>": <ts> } }`.
 * @param {string} stateFilePath
 * @returns {Record<string, number>}
 */
function loadStateFile(stateFilePath) {
  if (!fs.existsSync(stateFilePath)) {
    return {};
  }

  const raw = fs.readFileSync(stateFilePath, 'utf8').trim();
  if (!raw) {
    return {};
  }

  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    console.warn(`[WARN] Failed to parse state file "${stateFilePath}": ${err.message}`);
    return {};
  }

  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return {};
  }

  const source =
    parsed.chats && typeof parsed.chats === 'object' && !Array.isArray(parsed.chats)
      ? parsed.chats
      : parsed;

  const result = {};
  for (const [chatId, ts] of Object.entries(source)) {
    if (typeof ts === 'number' && Number.isFinite(ts)) {
      result[chatId] = ts;
    }
  }

  return result;
}

/**
 * Loads per-message retry counts from the state file if present.
 * @param {string} stateFilePath
 * @returns {Record<string, number>}
 */
function loadRetryState(stateFilePath) {
  if (!fs.existsSync(stateFilePath)) {
    return {};
  }
  try {
    const parsed = JSON.parse(fs.readFileSync(stateFilePath, 'utf8').trim() || '{}');
    if (!parsed || typeof parsed !== 'object' || !parsed.retries || typeof parsed.retries !== 'object') {
      return {};
    }
    const result = {};
    for (const [msgId, count] of Object.entries(parsed.retries)) {
      if (typeof count === 'number' && Number.isFinite(count) && count > 0) {
        result[msgId] = Math.floor(count);
      }
    }
    return result;
  } catch {
    return {};
  }
}

/**
 * Strips Windows-disallowed filename characters (\ / : * ? " < > |).
 * @param {string} name
 * @param {string} [fallback='unknown']
 * @returns {string}
 */
function sanitizeName(name, fallback = 'unknown') {
  const cleaned = String(name || '')
    .replace(/[\\/:*?"<>|]/g, '')
    .trim();
  return cleaned || fallback;
}

/**
 * Fetches messages for a chat starting at limit 80 and doubling up to 1000
 * while the oldest fetched message is still newer than chatCutoff.
 * @param {import('whatsapp-web.js').Chat} chat
 * @param {number} chatCutoff
 * @returns {Promise<import('whatsapp-web.js').Message[]>}
 */
async function fetchMessagesForChat(chat, chatCutoff) {
  let limit = INITIAL_FETCH_LIMIT;
  let messages = [];

  while (true) {
    messages = await chat.fetchMessages({ limit });
    if (!Array.isArray(messages) || messages.length === 0) {
      return [];
    }

    if (messages.length < limit || limit >= MAX_FETCH_LIMIT) {
      break;
    }

    let oldestTs = Infinity;
    for (const msg of messages) {
      if (typeof msg.timestamp === 'number' && msg.timestamp < oldestTs) {
        oldestTs = msg.timestamp;
      }
    }

    if (oldestTs !== Infinity && oldestTs > chatCutoff) {
      limit = Math.min(limit * 2, MAX_FETCH_LIMIT);
    } else {
      break;
    }
  }

  return messages;
}

/**
 * Wraps message.downloadMedia() with a timeout using Promise.race.
 * @param {import('whatsapp-web.js').Message} msg
 * @param {number} [timeoutMs=DOWNLOAD_TIMEOUT_MS]
 * @returns {Promise<import('whatsapp-web.js').MessageMedia|undefined>}
 */
async function downloadMediaWithTimeout(msg, timeoutMs = DOWNLOAD_TIMEOUT_MS) {
  let timerId;
  const timeoutPromise = new Promise((_, reject) => {
    timerId = setTimeout(() => {
      reject(new Error(`Timeout after ${timeoutMs}ms`));
    }, timeoutMs);
  });

  try {
    return await Promise.race([msg.downloadMedia(), timeoutPromise]);
  } finally {
    clearTimeout(timerId);
  }
}

/**
 * Syncs eligible document attachments across chats into WA_Inbox.
 * @param {import('whatsapp-web.js').Client} client
 * @param {number} globalCutoff
 * @param {Record<string, number>} perChatState
 * @param {{ inboxDir?: string, sleepMs?: number, downloadTimeoutMs?: number }} [options]
 * @returns {Promise<{ downloaded: number, expired: number, chats: Record<string, number> }>}
 */
async function syncChats(client, globalCutoff, perChatState, options = {}) {
  const inboxDir = options.inboxDir || INBOX_DIR;
  const sleepMs = options.sleepMs !== undefined ? options.sleepMs : DOWNLOAD_SLEEP_MS;
  const downloadTimeoutMs =
    options.downloadTimeoutMs !== undefined ? options.downloadTimeoutMs : DOWNLOAD_TIMEOUT_MS;
  const retryCounts = { ...(options.retryState || {}) };

  fs.mkdirSync(inboxDir, { recursive: true });

  const chats = await client.getChats();
  let downloaded = 0;
  let expired = 0;
  let failed = 0;
  let checkedChats = 0;
  const chatTimestamps = {};

  for (const chat of chats) {
    const chatId = chat && chat.id && chat.id._serialized ? chat.id._serialized : '';
    if (!chatId) {
      continue;
    }

    const savedTs = Object.prototype.hasOwnProperty.call(perChatState, chatId)
      ? perChatState[chatId]
      : null;
    const chatCutoff =
      savedTs !== null && typeof savedTs === 'number' && Number.isFinite(savedTs)
        ? savedTs - STATE_OVERLAP_SECONDS
        : globalCutoff;

    const chatTs = typeof chat.timestamp === 'number' ? chat.timestamp : 0;

    // Apply 3-day globalCutoff only to brand-new chats; known chats use their own chatCutoff
    if (savedTs === null && chatTs < globalCutoff) {
      continue;
    }

    if (chatTs < chatCutoff) {
      continue;
    }

    checkedChats += 1;
    const messages = await fetchMessagesForChat(chat, chatCutoff);

    let newestTs = 0;
    for (const msg of messages) {
      if (typeof msg.timestamp === 'number' && msg.timestamp > newestTs) {
        newestTs = msg.timestamp;
      }
    }
    if (newestTs === 0 && chatTs > 0) {
      newestTs = chatTs;
    }

    const safeChat = sanitizeName(chat.name || chatId, 'unknown_chat');
    let chatDownloaded = 0;
    let chatExpired = 0;
    let chatFailed = 0;
    let earliestFailureTs = Infinity;

    for (const msg of messages) {
      const rawFilename =
        msg._data && typeof msg._data.filename === 'string' ? msg._data.filename.trim() : '';

      if (
        typeof msg.timestamp !== 'number' ||
        msg.timestamp <= chatCutoff ||
        !msg.hasMedia ||
        msg.type !== 'document' ||
        !ALLOWED_EXT_REGEX.test(rawFilename)
      ) {
        continue;
      }

      const msgId =
        msg.id && msg.id._serialized
          ? msg.id._serialized
          : `${chatId}:${msg.timestamp}:${rawFilename}`;

      if ((retryCounts[msgId] || 0) >= MAX_DOWNLOAD_RETRIES) {
        continue;
      }

      const recordFailure = (label, reasonText, isExpired) => {
        const nextCount = (retryCounts[msgId] || 0) + 1;
        retryCounts[msgId] = nextCount;
        if (isExpired) {
          expired += 1;
          chatExpired += 1;
        } else {
          failed += 1;
          chatFailed += 1;
        }
        if (nextCount >= MAX_DOWNLOAD_RETRIES) {
          console.log(
            `[SKIPPED_PERMANENT] ${rawFilename} (failed ${nextCount} times: ${reasonText}; won't block future syncs)`,
          );
        } else {
          console.log(
            `[${label}] ${chatId} ${rawFilename} (attempt ${nextCount}/${MAX_DOWNLOAD_RETRIES}: ${reasonText})`,
          );
          if (msg.timestamp < earliestFailureTs) earliestFailureTs = msg.timestamp;
        }
      };

      let media;
      try {
        media = await downloadMediaWithTimeout(msg, downloadTimeoutMs);
      } catch (err) {
        recordFailure('SKIPPED_EXPIRED', err && err.message ? err.message : String(err), true);
        continue;
      }

      if (!media || !media.data) {
        recordFailure('SKIPPED_EXPIRED', 'media undefined', true);
        continue;
      }

      const safeFilename = sanitizeName(rawFilename, 'document');
      const outputFilename = `${safeChat}__${msg.timestamp}__${safeFilename}`;
      const outputPath = path.join(inboxDir, outputFilename);

      try {
        fs.writeFileSync(outputPath, Buffer.from(media.data, 'base64'));
        delete retryCounts[msgId];
        downloaded += 1;
        chatDownloaded += 1;
      } catch (writeErr) {
        recordFailure(
          'DOWNLOAD FAILED',
          writeErr && writeErr.message ? writeErr.message : String(writeErr),
          false,
        );
        continue;
      }

      if (sleepMs > 0) {
        await sleep(sleepMs);
      }
    }

    if (chatExpired === 0 && chatFailed === 0) {
      if (newestTs > 0) {
        chatTimestamps[chatId] = newestTs;
      }
    } else {
      if (earliestFailureTs !== Infinity) {
        const safeCheckpoint = Math.max(0, earliestFailureTs - 1);
        if (safeCheckpoint > (savedTs || 0)) {
          chatTimestamps[chatId] = safeCheckpoint;
        }
        console.log(
          `[WARN] ${safeChat}: keeping checkpoint before failed/expired download so it can retry next run.`,
        );
      } else if (newestTs > 0) {
        chatTimestamps[chatId] = newestTs;
      }
    }

    if (chatDownloaded > 0 || chatExpired > 0 || chatFailed > 0) {
      console.log(
        `[CHAT] ${safeChat} (from ${formatLocalTs(chatCutoff)}, newest ${formatLocalTs(newestTs)}): downloaded=${chatDownloaded}, expired=${chatExpired}, failed=${chatFailed}`,
      );
    }
  }

  console.log(`[SYNC] Checked ${checkedChats} active chat(s).`);

  return {
    downloaded,
    expired,
    failed,
    chats: chatTimestamps,
    retries: retryCounts,
  };
}

/**
 * Resolves a Chromium-based browser executable path for Puppeteer on Windows
 * when Puppeteer's bundled Chrome executable is missing.
 * @returns {string|undefined}
 */
function resolveExecutablePath() {
  const envPath = process.env.PUPPETEER_EXECUTABLE_PATH;
  if (envPath && fs.existsSync(envPath)) {
    return envPath;
  }

  try {
    const puppeteer = require('puppeteer');
    const bundled = puppeteer.executablePath();
    if (bundled && fs.existsSync(bundled)) {
      return bundled;
    }
  } catch {
    // Fall through to system browser checks
  }

  const candidates = [
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    process.env.LOCALAPPDATA
      ? path.join(process.env.LOCALAPPDATA, 'Google', 'Chrome', 'Application', 'chrome.exe')
      : null,
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  ].filter(Boolean);

  for (const candidate of candidates) {
    try {
      if (fs.existsSync(candidate)) {
        return candidate;
      }
    } catch {
      // Ignore permission errors on inaccessible paths
    }
  }

  return undefined;
}

/**
 * Maps known Puppeteer/WhatsApp errors to user-friendly messages and exit codes.
 * Exit codes: 2 = offline/network, 3 = browser missing, 4 = auth/logout, 5 = browser crash, 1 = other.
 * @param {unknown} err
 * @returns {{ code: number, tag: string, message: string, hint: string }}
 */
function classifyFetcherError(err) {
  const raw = err && err.message ? String(err.message) : String(err || 'Unknown error');
  const upper = raw.toUpperCase();

  const networkMarkers = [
    'ERR_INTERNET_DISCONNECTED',
    'ERR_NAME_NOT_RESOLVED',
    'ERR_CONNECTION_TIMED_OUT',
    'ERR_CONNECTION_REFUSED',
    'ERR_CONNECTION_RESET',
    'ERR_NETWORK_CHANGED',
    'ERR_PROXY_CONNECTION_FAILED',
    'ERR_TIMED_OUT',
    'ENOTFOUND',
    'EAI_AGAIN',
    'ECONNREFUSED',
    'ETIMEDOUT',
  ];
  if (networkMarkers.some((m) => upper.includes(m))) {
    return {
      code: 2,
      tag: '[OFFLINE]',
      message: 'No internet connection or WhatsApp Web is unreachable.',
      hint: 'Check your Wi-Fi, VPN, or proxy settings (try opening https://web.whatsapp.com/ in Edge) and run sync_notes.bat again.',
    };
  }

  if (upper.includes('NO CHROME OR MICROSOFT EDGE EXECUTABLE FOUND')) {
    return {
      code: 3,
      tag: '[BROWSER MISSING]',
      message: 'Chrome or Microsoft Edge was not found on this PC.',
      hint: 'Install Google Chrome or Microsoft Edge, or set PUPPETEER_EXECUTABLE_PATH.',
    };
  }

  if (
    upper.includes('AUTHENTICATION FAILURE') ||
    upper.includes('LOGOUT') ||
    upper.includes('CONFLICT')
  ) {
    return {
      code: 4,
      tag: '[AUTH ERROR]',
      message: 'WhatsApp session was logged out or authentication failed.',
      hint: 'Re-run sync_notes.bat to scan the QR code again (if it keeps failing, delete the .wwebjs_auth folder).',
    };
  }

  if (
    upper.includes('TARGET CLOSED') ||
    upper.includes('SESSION CLOSED') ||
    upper.includes('PROTOCOL ERROR') ||
    upper.includes('BROWSER HAS DISCONNECTED')
  ) {
    return {
      code: 5,
      tag: '[BROWSER ERROR]',
      message: 'The background browser closed unexpectedly while connecting to WhatsApp Web.',
      hint: 'Close any stuck Edge/Chrome background processes and run sync_notes.bat again.',
    };
  }

  return {
    code: 1,
    tag: '[ERROR]',
    message: raw,
    hint: '',
  };
}

/**
 * Entry point: initializes WhatsApp Web client, executes sync on ready,
 * logs FETCH_RESULT_JSON, destroys client in finally, and exits cleanly.
 */
async function main() {
  let exitCode = 0;
  let client = null;

  try {
    const { globalCutoff, stateFile } = parseArgs(process.argv.slice(2));
    const perChatState = loadStateFile(stateFile);
    const retryState = loadRetryState(stateFile);
    const executablePath = resolveExecutablePath();
    if (!executablePath) {
      throw new Error('No Chrome or Microsoft Edge executable found.');
    }

    const puppeteerOpts = {
      headless: true,
      args: ['--no-sandbox', '--disable-setuid-sandbox'],
      executablePath,
    };

    client = new Client({
      authStrategy: new LocalAuth({ dataPath: './.wwebjs_auth' }),
      puppeteer: puppeteerOpts,
    });

    await new Promise((resolve, reject) => {
      let settled = false;
      const finish = (err) => {
        if (settled) return;
        settled = true;
        if (err) reject(err);
        else resolve();
      };

      client.on('qr', (qr) => {
        console.log('[QR] Scan QR code to authenticate:');
        qrcode.generate(qr, { small: true });
      });

      client.on('authenticated', () => {
        console.log('[AUTH] Client authenticated.');
      });

      client.on('auth_failure', (message) => {
        finish(new Error(`Authentication failure: ${message}`));
      });

      client.on('disconnected', (reason) => {
        finish(new Error(`Client disconnected: ${reason}`));
      });

      client.once('ready', async () => {
        console.log(
          `[READY] WhatsApp Web client is ready. Waiting ${READY_SYNC_WAIT_MS / 1000}s for chats to sync...`,
        );
        try {
          await sleep(READY_SYNC_WAIT_MS);
          console.log(
            `[SYNC] Scanning chats (new chats from ${formatLocalTs(globalCutoff)}, known chats from saved_time - 2h)...`,
          );
          const result = await syncChats(client, globalCutoff, perChatState, { retryState });
          if (result.downloaded === 0 && result.expired === 0 && result.failed === 0) {
            console.log(
              '[SYNC] No new documents (.pdf, .pptx, .docx) found in WhatsApp chats since last sync.',
            );
          } else {
            if (result.downloaded > 0) {
              console.log(`[SYNC] Downloaded ${result.downloaded} new file(s) to WA_Inbox.`);
            }
            if (result.expired > 0) {
              console.log(
                `[WARN] ${result.expired} file(s) could not be downloaded (media expired on WhatsApp or timed out).`,
              );
            }
            if (result.failed > 0) {
              console.log(`[WARN] ${result.failed} file(s) failed to save to disk.`);
            }
          }
          console.log(`FETCH_RESULT_JSON:${JSON.stringify(result)}`);
          finish();
        } catch (err) {
          finish(err);
        }
      });

      client.initialize().catch(finish);
    });
  } catch (err) {
    const info = classifyFetcherError(err);
    console.error(`${info.tag} ${info.message}`);
    if (info.hint) {
      console.error(`[HINT] ${info.hint}`);
    }
    exitCode = info.code;
  } finally {
    if (client) {
      try {
        await client.destroy();
      } catch (destroyErr) {
        console.error(
          '[WARN] Error destroying client:',
          destroyErr && destroyErr.message ? destroyErr.message : destroyErr,
        );
      }
    }
  }

  process.exit(exitCode);
}

if (require.main === module) {
  main();
}

module.exports = {
  parseArgs,
  loadStateFile,
  loadRetryState,
  sanitizeName,
  fetchMessagesForChat,
  downloadMediaWithTimeout,
  syncChats,
  classifyFetcherError,
  INBOX_DIR,
  DEFAULT_STATE_FILE,
};
