// === Constants & State ===
const DEFAULTS = {
  rpcUrl: 'http://localhost:16800/jsonrpc',
  rpcSecret: '',
  minFileSize: 0,
  excludedExtensions: [],
  enabled: true
};
const RPC_TIMEOUT_MS = 8000;
const VIDEO_SITES = ['youtube.com', 'youtu.be', 'twitter.com', 'x.com', 'facebook.com', 'instagram.com',
  'tiktok.com', 'reddit.com', 'vimeo.com', 'twitch.tv', 'linkedin.com'];
let state = { ...DEFAULTS };
let motrixCache = { promise: null, timestamp: 0, TTL: 10000 };
const userInitiatedDownloads = new Set(); // URLs user explicitly triggered

// === Settings Management ===
// The service worker can be woken by a download before storage has answered,
// so anything that needs the settings awaits this first.
const settingsReady = chrome.storage.local.get(DEFAULTS).then((items) => Object.assign(state, items));

chrome.storage.onChanged.addListener((changes, namespace) => {
  if (namespace !== 'local') return;
  for (const key of Object.keys(DEFAULTS)) {
    if (changes[key]) state[key] = changes[key].newValue ?? DEFAULTS[key];
  }
  if (changes.rpcUrl || changes.rpcSecret) motrixCache.timestamp = 0;
});

/** True when the URL's host is one of the domains or a subdomain of one. */
function hostMatches(url, domains) {
  try {
    const host = new URL(url).hostname;
    return domains.some(d => host === d || host.endsWith('.' + d));
  } catch {
    return false;
  }
}

// === RPC Helper ===
const withToken = (params) => state.rpcSecret ? [`token:${state.rpcSecret}`, ...params] : params;

/**
 * Sends a JSON-RPC request to Motrix.
 * @param {string} method The RPC method to call.
 * @param {Array} params Parameters for the RPC method.
 * @returns {Promise<any>} The result from Motrix.
 */
async function sendRPC(method, params = []) {
  await settingsReady;
  let response;
  try {
    response = await fetch(state.rpcUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: Date.now().toString(),
        method,
        // system.* methods take no token of their own; their nested calls carry it
        params: method.startsWith('aria2.') ? withToken(params) : params
      }),
      signal: AbortSignal.timeout(RPC_TIMEOUT_MS)
    });
  } catch (e) {
    throw new Error(`Cannot reach Motrix at ${state.rpcUrl} — is it running?`);
  }

  // aria2 reports errors as HTTP 400 with the reason in the JSON body, so read the body first
  const data = await response.json().catch(() => null);
  if (data?.error) {
    throw new Error(data.error.message === 'Unauthorized'
      ? 'Motrix rejected the RPC secret — set it in the extension options'
      : data.error.message);
  }
  if (!response.ok || !data) {
    throw new Error(`RPC request failed: ${response.status} ${response.statusText}`);
  }
  return data.result;
}

// === Motrix Connection (cached) ===
/**
 * Checks if Motrix is running, caching the result.
 * @returns {Promise<boolean>} True if running, false otherwise.
 */
async function isMotrixRunning() {
  const now = Date.now();
  if (motrixCache.promise && now - motrixCache.timestamp < motrixCache.TTL) {
    return motrixCache.promise;
  }

  motrixCache.promise = (async () => {
    let running = false;
    try {
      running = !!(await sendRPC("aria2.getVersion"));
    } catch (e) {}
    updateBadge(running);
    return running;
  })();
  motrixCache.timestamp = now;

  return motrixCache.promise;
}

/** Motrix's download directory plus a category subfolder, or null when Motrix cannot be asked. */
async function downloadDir(subfolder) {
  try {
    const { dir } = await sendRPC('aria2.getGlobalOption');
    if (!dir) return null;
    const separator = dir.includes('\\') ? '\\' : '/';
    return dir.endsWith(separator) ? `${dir}${subfolder}` : `${dir}${separator}${subfolder}`;
  } catch (e) {
    console.warn("Failed to read Motrix download dir:", e);
    return null;
  }
}

// === Native Host (yt-dlp / ffmpeg bridge) ===
function nativeMessage(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendNativeMessage('com.motrix.ytdlp', message, (response) => {
      if (chrome.runtime.lastError) {
        resolve({ success: false, error: chrome.runtime.lastError.message });
      } else {
        resolve(response);
      }
    });
  });
}

function resolveWithYtDlp(url, action = 'get_best') {
  return nativeMessage({ url, action });
}

async function askUserConfirmation(message) {
  try {
    const tabs = await chrome.tabs.query({active: true, currentWindow: true});
    if (tabs && tabs.length > 0) {
      const results = await chrome.scripting.executeScript({
        target: { tabId: tabs[0].id },
        func: (msg) => window.confirm(msg),
        args: [message]
      });
      if (results && results.length > 0) {
        return results[0].result;
      }
    }
  } catch (e) {
    console.error("Confirmation error:", e);
  }
  return true;
}

/** Hands a stream aria2 cannot assemble (HLS) to yt-dlp, which downloads it outside Motrix. */
async function startBackgroundDownload(url, filename, { format_id = null, referer = '' } = {}) {
  const dir = await downloadDir('Videos');
  const where = dir || 'your Downloads/Videos folder';
  const confirmed = await askUserConfirmation(`Motrix cannot process this stream natively.\n\nDo you want the extension's background engine to download this video directly to ${where} instead?`);
  if (!confirmed) {
    return { success: false, error: 'User cancelled background download' };
  }

  const response = await nativeMessage({
    action: 'download_hls_background',
    url,
    filename: filename || 'video',
    format_id,
    referer,
    dir
  });
  if (!response?.success) {
    return { success: false, error: response?.error || 'Background downloader is not available' };
  }

  chrome.notifications.create({
    type: 'basic',
    iconUrl: 'icons/icon48.png',
    title: 'Background Download Started',
    message: `Motrix cannot merge HLS chunks, so this video is being downloaded to ${where} by the extension's background engine.`
  });
  return { success: true, message: 'Downloading in background' };
}

// === Download to Motrix ===
/**
 * Sends a download URL to Motrix.
 * @param {string} url The URL to download.
 * @param {string} filename The suggested filename.
 * @param {string} referer The referring page URL.
 * @param {Object} extra From "Fetch Qualities": the yt-dlp format_id, the request headers yt-dlp
 *   got the URL with, and for video-only formats the audio stream ({url, ext}) to merge in.
 */
async function sendToMotrix(url, filename, referer, { format_id = null, audio = null, headers = null } = {}) {
  try {
    // If the URL is already a direct googlevideo.com CDN link (e.g. from "Fetch Qualities"),
    // it was already resolved by yt-dlp. Send it straight to Motrix — Motrix CAN download these.
    const isAlreadyResolvedCdn = /googlevideo\.com\/videoplayback/i.test(url);

    // If it's an HLS stream (m3u8 or ISM), Motrix's aria2 engine cannot merge the chunks properly.
    const isHlsOrPlaylist = !isAlreadyResolvedCdn && (/\.m3u8(\?|$)/i.test(url) || /\.ism(\?|$|\/)/i.test(url) || url.includes('/playlist/vid/'));

    if (isHlsOrPlaylist) {
      // LinkedIn's public (logged-out) post HTML carries a direct MP4 that Motrix CAN download.
      const linkedin = hostMatches(referer, ['linkedin.com'])
        ? await nativeMessage({ action: 'get_linkedin_mp4', url: referer, post_url: referer, filename: filename || 'linkedin_video' })
        : null;
      if (linkedin?.success && linkedin.direct_url) {
        url = linkedin.direct_url;
        filename = linkedin.filename || filename;
      } else {
        // A quality picked from "Fetch Qualities" only means something to yt-dlp on the page it came from.
        return await startBackgroundDownload(format_id && referer ? referer : url, filename, { format_id, referer });
      }
    }

    const options = { header: [] };
    if (referer) options.header.push(`Referer: ${referer}`);

    // Pass the download URL's own cookies to Motrix (fixes 403s on login-gated files).
    // Never the referring page's: those are another site's session and would leak to this host.
    try {
      const cookies = /^https?:/i.test(url) ? await chrome.cookies.getAll({ url }) : [];
      if (cookies.length > 0) {
        options.header.push(`Cookie: ${cookies.map(c => `${c.name}=${c.value}`).join('; ')}`);
      }
    } catch (e) {}

    // Ask yt-dlp only about pages of video sites, never about a media file that happens to be
    // linked from one. A blob: URL means nothing outside its page, so resolve the page instead.
    const isDirectMedia = /\.(mp4|webm|mkv|mp3|m4a|ts|jpe?g|png|gif|webp)(\?|$)/i.test(url);
    const resolveTarget = url.startsWith('blob:') ? referer : url;
    if (!isAlreadyResolvedCdn && !isDirectMedia && hostMatches(resolveTarget, VIDEO_SITES)) {
      const ytResponse = await resolveWithYtDlp(resolveTarget);
      if (ytResponse?.success) {
        url = ytResponse.direct_url || url;
        filename = ytResponse.filename || filename;
        headers = ytResponse.headers || headers;
        audio = ytResponse.audio || null;
      }
    }

    if (!/^(https?|ftp|magnet):/i.test(url)) {
      throw new Error('This video is a stream without a direct URL — use "Fetch Qualities" instead.');
    }

    const isGoogleVideo = hostMatches(url, ['googlevideo.com']);
    if (headers && Object.keys(headers).length > 0) {
      const resolved = Object.entries(headers).map(([k, v]) => `${k}: ${v}`);
      // YouTube's CDN rejects a request that mixes yt-dlp's client headers with browser
      // cookies, so there they replace ours instead of joining them. It also wants an Origin.
      options.header = isGoogleVideo
        ? [...resolved, 'Origin: https://www.youtube.com']
        : options.header.concat(resolved);
    } else if (isGoogleVideo) {
      options.header = [
        'User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36',
        'Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language: en-us,en;q=0.5',
        'Sec-Fetch-Mode: navigate',
        'Origin: https://www.youtube.com'
      ];
    }

    // Fallback: still no usable filename? Try the active tab title, then timestamp.
    if (!filename || filename === 'videoplayback' || filename === 'videoplayback.mp4' || filename === 'videoplayback.webm') {
      try {
        const tabs = await chrome.tabs.query({active: true, currentWindow: true});
        let cleanTitle = (tabs?.[0]?.title || '').replace(/[\\/:*?"<>|]/g, '').trim();
        if (cleanTitle.endsWith(' - YouTube')) cleanTitle = cleanTitle.replace(' - YouTube', '');
        if (cleanTitle && cleanTitle.toLowerCase() !== 'youtube') {
          let ext = '.mp4';
          if (url.includes('mime=video%2Fwebm') || url.includes('mime=video/webm')) ext = '.webm';
          filename = cleanTitle + ext;
        } else {
          filename = `videoplayback_${Date.now()}.mp4`;
        }
      } catch (e) {
        filename = `videoplayback_${Date.now()}.mp4`;
      }
    }

    if (filename) options.out = filename;

    // Determine category based on extension
    let subfolder = 'Others';
    const extMatch = filename ? filename.match(/\.([^.]+)$/) : url.match(/\.([^.?]+)(?:\?|$)/);
    if (extMatch) {
      const ext = extMatch[1].toLowerCase();
      if (['mp4', 'webm', 'mkv', 'avi', 'mov', 'flv', 'ts'].includes(ext)) {
        subfolder = 'Videos';
      } else if (['jpg', 'jpeg', 'png', 'gif', 'webp', 'svg', 'bmp'].includes(ext)) {
        subfolder = 'Images';
      } else if (['mp3', 'wav', 'm4a', 'flac', 'ogg'].includes(ext)) {
        subfolder = 'Audio';
      } else if (['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'md'].includes(ext)) {
        subfolder = 'Documents';
      } else if (['zip', 'rar', '7z', 'tar', 'gz', 'bz2'].includes(ext)) {
        subfolder = 'Archives';
      } else if (['exe', 'msi', 'dmg', 'apk', 'deb', 'rpm'].includes(ext)) {
        subfolder = 'Programs';
      }
    }
    const dir = await downloadDir(subfolder);
    if (dir) options.dir = dir;

    // Aria2 drops options.out if the URL redirects (e.g. googlevideo.com CDNs)
    if (/googlevideo\.com\/videoplayback/i.test(url)) {
      const redirectResponse = await resolveWithYtDlp(url, 'resolve_redirect');
      if (redirectResponse?.success && redirectResponse.final_url) {
        url = redirectResponse.final_url;
      }
    }

    let merging = false;
    if (audio?.url) {
      // Video-only stream: queue the audio next to it and let the native host mux them when
      // both finish. One multicall, because plain aria2 and the Motrix fork (which opens its
      // Add Task dialog for a lone addUri) both queue it untouched and return the real GIDs.
      const audioOut = `${filename.replace(/\.[^.]+$/, '')}.audio.${audio.ext}`;
      const results = await sendRPC('system.multicall', [[
        { methodName: 'aria2.addUri', params: withToken([[url], options]) },
        { methodName: 'aria2.addUri', params: withToken([[audio.url], { ...options, out: audioOut }]) }
      ]]);
      const [video_gid, audio_gid] = results.map(r => Array.isArray(r) ? r[0] : null);
      if (!video_gid || !audio_gid) {
        throw new Error(results.find(r => r?.message)?.message || 'Motrix rejected the download');
      }
      const job = await nativeMessage({ action: 'merge_when_done', rpc_url: state.rpcUrl, secret: state.rpcSecret, video_gid, audio_gid });
      merging = !!job?.success;
    } else {
      await sendRPC('aria2.addUri', [[url], options]);
    }

    await addToHistory({
      url,
      filename: filename || url.split('/').pop()?.split('?')[0] || 'Unknown',
      timestamp: Date.now(),
      status: 'sent'
    });

    chrome.notifications.create({
      type: 'basic',
      iconUrl: 'icons/icon48.png',
      title: 'Sent to Motrix',
      message: audio?.url
        ? (merging
          ? `Downloading ${filename}: video and audio are fetched separately and merged when both finish.`
          : `Downloading ${filename} as separate video and audio files (could not start the merge step).`)
        : `Successfully started downloading ${filename || 'file'}.`
    });

    return { success: true, merging };
  } catch (error) {
    console.error('Failed to send to Motrix:', error);
    chrome.notifications.create({
      type: 'basic',
      iconUrl: 'icons/icon48.png',
      title: 'Motrix Error',
      message: `Failed to start download: ${error.message}`
    });
    return { success: false, error: error.message };
  }
}

// === Download History ===
/**
 * Adds an entry to the download history.
 * @param {Object} entry The history entry to add.
 */
async function addToHistory(entry) {
  const result = await chrome.storage.local.get({ history: [] });
  const history = [entry, ...result.history].slice(0, 50);
  await chrome.storage.local.set({ history });
}

// === Badge Status ===
/**
 * Updates the extension badge based on Motrix status.
 * @param {boolean} running True if Motrix is running.
 */
function updateBadge(running) {
  if (running) {
    chrome.action.setBadgeText({ text: '✓' });
    chrome.action.setBadgeBackgroundColor({ color: '#4caf50' });
  } else {
    chrome.action.setBadgeText({ text: '✗' });
    chrome.action.setBadgeBackgroundColor({ color: '#f44336' });
  }
}

// Track user navigations for intent
chrome.webNavigation.onBeforeNavigate.addListener((details) => {
  if (details.frameId === 0) {
    userInitiatedDownloads.add(details.url);
    setTimeout(() => userInitiatedDownloads.delete(details.url), 5000);
  }
});

// === Download Interception (with user-intent guard) ===
chrome.downloads.onCreated.addListener(async (item) => {
  // Fix Manifest V3 race condition: background script might wake up and trigger this listener
  // before the asynchronous storage load finishes. We must await the latest state from storage.
  const storedState = await chrome.storage.local.get({
    enabled: DEFAULTS.enabled,
    minFileSize: DEFAULTS.minFileSize,
    excludedExtensions: DEFAULTS.excludedExtensions
  });

  if (!storedState.enabled) return;
  
  if (storedState.minFileSize > 0 && item.fileSize > 0 && item.fileSize < storedState.minFileSize * 1024 * 1024) {
    return;
  }

  const url = item.url || item.finalUrl;
  
  const ext = url.split('?')[0].split('.').pop().toLowerCase();
  if (storedState.excludedExtensions && storedState.excludedExtensions.includes(ext)) {
    return;
  }

  // Check if URL is in userInitiatedDownloads or if it came from user gesture
  // IMPORTANT: If the download was NOT user-initiated, do NOT intercept
  if (!userInitiatedDownloads.has(url)) {
    return;
  }

  try {
    const running = await isMotrixRunning();
    if (running) {
      // Cancel browser download
      try {
        await chrome.downloads.cancel(item.id);
        await chrome.downloads.erase({ id: item.id });
      } catch (err) {
        console.error('Failed to cancel download:', err);
      }
      
      // Attempt to get referer and title from active tab
      let referer = '';
      let pageTitle = '';
      try {
        const tabs = await chrome.tabs.query({active: true, currentWindow: true});
        if (tabs && tabs.length > 0) {
          referer = tabs[0].url;
          pageTitle = tabs[0].title;
        }
      } catch (e) {
         // ignore
      }

      let filename = '';
      if (item.filename) {
        // ALWAYS prefer the filename the browser determined (from headers or content-disposition)
        filename = item.filename.split(/[\\/]/).pop();
      }
      
      // Fallback to URL extraction
      if (!filename) {
        filename = decodeURIComponent(url.split('/').pop()?.split('?')[0] || '');
      }

      // If the filename has no extension, try to infer it from the mime type
      if (filename && !filename.includes('.') && item.mime) {
         const mimeMap = { 
           'application/pdf': '.pdf', 
           'image/jpeg': '.jpg', 
           'image/png': '.png', 
           'video/mp4': '.mp4', 
           'application/zip': '.zip',
           'application/x-rar-compressed': '.rar',
           'application/octet-stream': '' 
         };
         if (mimeMap[item.mime]) {
           filename += mimeMap[item.mime];
         }
      }
      
      // If the filename is generic (like videoplayback), try to use the page title
      if (filename === 'videoplayback' || filename === 'videoplayback.mp4' || filename === 'videoplayback.webm' || !filename) {
        if (pageTitle) {
          let cleanTitle = pageTitle.replace(/[\\/:*?"<>|]/g, '').trim();
          if (cleanTitle.endsWith(' - YouTube')) cleanTitle = cleanTitle.replace(' - YouTube', '');
          let ext = '.mp4';
          if (item.mime === 'video/webm' || url.includes('mime=video%2Fwebm') || url.includes('mime=video/webm')) {
            ext = '.webm';
          }
          filename = cleanTitle + ext;
        } else {
          filename = `videoplayback_${Date.now()}.mp4`;
        }
      }

      // Use finalUrl if available (after redirects), otherwise fallback to initial URL
      const finalDownloadUrl = item.finalUrl || url;
      await sendToMotrix(finalDownloadUrl, filename, referer);
    }
  } catch (err) {
    console.error('Error during download interception:', err);
  }
});

// === Context Menu ===
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "send-to-motrix-link",
    title: "Download with Motrix",
    contexts: ["link", "image", "video", "audio"]
  });
  chrome.contextMenus.create({
    id: "send-page-to-motrix",
    title: "Send page URL to Motrix",
    contexts: ["page"]
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "send-to-motrix-link") {
    const url = info.linkUrl || info.srcUrl;
    if (url) {
      userInitiatedDownloads.add(url);
      let filename = decodeURIComponent(url.split('/').pop()?.split('?')[0] || '');
      
      if (filename === 'videoplayback' || !filename) {
        let cleanTitle = (tab?.title || '').replace(/[\\/:*?"<>|]/g, '').trim();
        if (cleanTitle.endsWith(' - YouTube')) cleanTitle = cleanTitle.replace(' - YouTube', '');
        if (cleanTitle) {
          filename = cleanTitle + '.mp4';
        } else {
          filename = `videoplayback_${Date.now()}.mp4`;
        }
      }
      
      await sendToMotrix(url, filename, tab?.url || '');
    }
  }

  if (info.menuItemId === "send-page-to-motrix") {
    const url = info.pageUrl || tab?.url;
    if (url) {
      userInitiatedDownloads.add(url);
      await sendToMotrix(url, '', tab?.url || '');
    }
  }
});

// === Message Handler (from popup & content scripts) ===
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === 'check-motrix') {
    isMotrixRunning().then(sendResponse);
    return true;
  }
  
  if (msg.type === 'send-to-motrix' || msg.type === 'download-video') {
    const referer = msg.referer || (sender.tab ? sender.tab.url : '');
    const url = msg.url;
    if (url) {
      userInitiatedDownloads.add(url);
      sendToMotrix(url, msg.filename, referer, { format_id: msg.format_id, audio: msg.audio, headers: msg.headers })
        .then(result => sendResponse(result));
      return true;
    }
  }

  if (msg.type === 'get-history') {
    chrome.storage.local.get({ history: [] }).then(result => sendResponse(result.history));
    return true;
  }

  if (msg.type === 'get-ytdlp-formats') {
    nativeMessage({ action: 'get_formats', url: msg.url }).then(sendResponse);
    return true;
  }

  if (msg.type === 'get-sniffed-media') {
    const tabId = sender.tab ? sender.tab.id : -1;
    if (tabId >= 0 && sniffedMedia.has(tabId)) {
      sendResponse(Array.from(sniffedMedia.get(tabId)));
    } else {
      sendResponse([]);
    }
    return false; // synchronous
  }
});

// === Periodic Status Check ===
// isMotrixRunning() refreshes the badge itself, so the popup's check keeps it current too.
setInterval(isMotrixRunning, 30000);

// Initial check
isMotrixRunning();

// === Media URL Sniffer ===
const sniffedMedia = new Map();

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    // Look for media types, common streaming extensions, or specific CDN patterns like LinkedIn's
    const isLinkedInStream = details.url.includes('dms.licdn.com/playlist/') || details.url.includes('/sc/media/');
    if (details.type === 'media' || details.url.includes('.m3u8') || details.url.includes('.mp4') || isLinkedInStream) {
      const ext = details.url.split('?')[0].split('.').pop().toLowerCase();
      // Ignore tiny fragments, we want the manifest or main mp4
      if (['m3u8', 'mp4', 'mkv', 'flv'].includes(ext) || details.type === 'media' || isLinkedInStream) {
        // Only keep manifest/playlist/mp4 (ignore .m4s or chunk streams to avoid clutter)
        if (!details.url.includes('.m4s') && !details.url.includes('seg-') && !details.url.includes('webvtt') && !details.url.includes('caption')) {
          const tabId = details.tabId;
          if (tabId >= 0) {
            if (!sniffedMedia.has(tabId)) sniffedMedia.set(tabId, new Set());
            sniffedMedia.get(tabId).add(details.url);
          }
        }
      }
    }
  },
  { urls: ['<all_urls>'] }
);

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === 'loading') {
    sniffedMedia.delete(tabId);
  }
});
