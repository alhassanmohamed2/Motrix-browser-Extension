// Tests for background.js against a stubbed `chrome` and a fake aria2 RPC server.
// Run: node --test test/
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');

const rpcCalls = [];      // JSON-RPC requests the extension sent
const nativeCalls = [];   // messages the extension sent to the native host
let nativeReply = () => ({ success: false, error: 'no host' });
let cookieJar = {};       // url -> cookies the browser holds for it
const settings = { rpcSecret: 's3cret' };

const server = http.createServer((req, res) => {
  let body = '';
  req.on('data', (c) => { body += c; });
  req.on('end', () => {
    const rpc = JSON.parse(body);
    rpcCalls.push(rpc);
    const result = {
      'aria2.getVersion': { version: '1.36.0' },
      'aria2.getGlobalOption': { dir: '/home/u/Downloads' },
      'aria2.addUri': 'gid-single',
      'system.multicall': [['gid-video'], ['gid-audio']]
    }[rpc.method];
    res.end(JSON.stringify({ id: rpc.id, jsonrpc: '2.0', result }));
  });
});

const listener = { addListener() {} };
globalThis.chrome = {
  storage: {
    local: {
      get: async (defaults) => ({ ...defaults, ...settings }),
      set: async () => {}
    },
    onChanged: listener
  },
  runtime: {
    lastError: undefined,
    onInstalled: listener,
    onMessage: listener,
    sendNativeMessage: (hostName, message, cb) => { nativeCalls.push(message); cb(nativeReply(message)); }
  },
  cookies: { getAll: async ({ url }) => cookieJar[url] || [] },
  tabs: { query: async () => [{ id: 1, title: 'Tab title', url: 'https://example.com/' }], onUpdated: listener },
  scripting: { executeScript: async () => [{ result: true }] },
  notifications: { create() {} },
  action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
  webNavigation: { onBeforeNavigate: listener },
  downloads: { onCreated: listener },
  contextMenus: { create() {}, onClicked: listener },
  webRequest: { onHeadersReceived: listener }
};
globalThis.setInterval = () => {}; // the badge poll would keep the test process alive

test.before(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  settings.rpcUrl = `http://127.0.0.1:${server.address().port}/jsonrpc`;
  vm.runInThisContext(fs.readFileSync(path.join(__dirname, '..', 'background.js'), 'utf8'));
});
test.after(() => server.close());
test.beforeEach(() => {
  rpcCalls.length = 0;
  nativeCalls.length = 0;
  cookieJar = {};
  nativeReply = () => ({ success: false, error: 'no host' });
});

const added = () => rpcCalls.find((c) => c.method === 'aria2.addUri');

test('plain file: token first, category subfolder, referer header', async () => {
  const result = await sendToMotrix('https://files.example/report.pdf', 'report.pdf', 'https://example.com/page');
  assert.strictEqual(result.success, true);
  const [token, uris, options] = added().params;
  assert.strictEqual(token, 'token:s3cret');
  assert.deepStrictEqual(uris, ['https://files.example/report.pdf']);
  assert.strictEqual(options.out, 'report.pdf');
  assert.strictEqual(options.dir, '/home/u/Downloads/Documents');
  assert.deepStrictEqual(options.header, ['Referer: https://example.com/page']);
  assert.strictEqual(nativeCalls.length, 0);
});

test("only the download URL's cookies are sent, never the referring page's", async () => {
  cookieJar = {
    'https://www.linkedin.com/feed/': [{ name: 'li_at', value: 'SESSION' }],
    'https://cdn.other/file.zip': [{ name: 'dl', value: '1' }]
  };
  await sendToMotrix('https://cdn.other/file.zip', 'file.zip', 'https://www.linkedin.com/feed/');
  const cookieHeaders = added().params[2].header.filter((h) => h.startsWith('Cookie:'));
  assert.deepStrictEqual(cookieHeaders, ['Cookie: dl=1']);
});

test('a media file linked from a video site is not handed to yt-dlp', async () => {
  await sendToMotrix('https://video.twimg.com/clip.mp4', 'clip.mp4', 'https://x.com/user/status/1');
  await sendToMotrix('https://i.ytimg.com/vi/abc/hq.jpg', 'hq.jpg', 'https://www.youtube.com/watch?v=abc');
  assert.strictEqual(nativeCalls.length, 0);
});

test('hosts that merely contain a video site name are not video sites', async () => {
  await sendToMotrix('https://www.dropbox.com/s/abc/setup', 'setup', 'https://evil.example/?youtube.com');
  assert.strictEqual(nativeCalls.length, 0);
  assert.deepStrictEqual(added().params[1], ['https://www.dropbox.com/s/abc/setup']);
});

test('the linked video page is resolved, not the page the link sits on', async () => {
  nativeReply = (m) => (m.action === 'get_best'
    ? { success: true, direct_url: 'https://cdn.example/other.mp4', filename: 'Other.mp4', headers: { 'User-Agent': 'yt' } }
    : { success: false });
  await sendToMotrix('https://www.youtube.com/watch?v=OTHER', '', 'https://www.youtube.com/watch?v=CURRENT');
  assert.strictEqual(nativeCalls[0].url, 'https://www.youtube.com/watch?v=OTHER');
  assert.strictEqual(added().params[2].out, 'Other.mp4');
});

test('video-only format: video and audio go in one multicall and a merge job is started', async () => {
  nativeReply = (m) => ({ success: m.action === 'merge_when_done', final_url: m.url });
  const video = 'https://rr1.googlevideo.com/videoplayback?itag=137';
  const result = await sendToMotrix(video, 'Clip.mp4', 'https://www.youtube.com/watch?v=abc', {
    format_id: '137',
    audio: { url: 'https://rr1.googlevideo.com/videoplayback?itag=140', ext: 'm4a' },
    headers: { 'User-Agent': 'yt-client' }
  });
  assert.deepStrictEqual(result, { success: true, merging: true });
  assert.strictEqual(added(), undefined, 'a lone addUri would open the Motrix fork dialog twice');

  const [videoCall, audioCall] = rpcCalls.find((c) => c.method === 'system.multicall').params[0];
  assert.deepStrictEqual(videoCall.params.slice(0, 2), ['token:s3cret', [video]]);
  assert.strictEqual(videoCall.params[2].out, 'Clip.mp4');
  assert.strictEqual(audioCall.params[2].out, 'Clip.audio.m4a');
  assert.strictEqual(audioCall.params[2].dir, '/home/u/Downloads/Videos');
  assert.deepStrictEqual(videoCall.params[2].header, ['User-Agent: yt-client', 'Origin: https://www.youtube.com']);

  const job = nativeCalls.find((m) => m.action === 'merge_when_done');
  assert.deepStrictEqual([job.video_gid, job.audio_gid, job.secret], ['gid-video', 'gid-audio', 's3cret']);
});

test('HLS quality picked from the list downloads the page with that format in the background', async () => {
  nativeReply = () => ({ success: true });
  const result = await sendToMotrix('https://cdn.example/master.m3u8', 'Stream.mp4', 'https://vimeo.com/123', { format_id: 'hls-720' });
  assert.strictEqual(result.message, 'Downloading in background');
  const job = nativeCalls.find((m) => m.action === 'download_hls_background');
  assert.deepStrictEqual([job.url, job.format_id, job.dir], ['https://vimeo.com/123', 'hls-720', '/home/u/Downloads/Videos']);
  assert.strictEqual(added(), undefined);
});

test('a missing native host is reported instead of claimed as a started download', async () => {
  const result = await sendToMotrix('https://cdn.example/master.m3u8', 'Stream.mp4', 'https://example.com/');
  assert.deepStrictEqual(result, { success: false, error: 'no host' });
});

test('blob URLs outside video sites fail with guidance instead of reaching aria2', async () => {
  const result = await sendToMotrix('blob:https://example.com/1234', 'video', 'https://example.com/');
  assert.strictEqual(result.success, false);
  assert.match(result.error, /Fetch Qualities/);
  assert.strictEqual(added(), undefined);
});

test('unreachable Motrix gives a readable error', async () => {
  state.rpcUrl = 'http://127.0.0.1:1/jsonrpc';
  try {
    await assert.rejects(sendRPC('aria2.getVersion'), /Cannot reach Motrix at http:\/\/127\.0\.0\.1:1\/jsonrpc/);
  } finally {
    state.rpcUrl = settings.rpcUrl;
  }
});
