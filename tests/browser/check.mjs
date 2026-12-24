// node check.mjs [page] : drives the page in Chromium against mock_gateway.py, one browser per group
import { spawn } from 'node:child_process';
import { rmSync, mkdtempSync, writeFileSync, mkdirSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
const H = import.meta.dirname,
  page = process.argv[2] || H + '/../../static/index.html',
  only = process.argv[3];
mkdirSync(H + '/out', { recursive: true });
const W = (ms) => new Promise((r) => setTimeout(r, ms));
let bad = 0,
  good = 0;
const freePort = () =>
  new Promise((done) => {
    const probe = createServer().listen(0, '127.0.0.1', () => {
      const { port } = probe.address();
      probe.close(() => done(port));
    });
  });
async function session(w, h, mobile) {
  const port = await freePort(),
    debugPort = await freePort();
  const srv = spawn('python3', [H + '/mock_gateway.py', port, page], {
    stdio: ['ignore', 'ignore', 'inherit'],
  });
  const prof = mkdtempSync(tmpdir() + '/cam-');
  const br = spawn(
    'chromium',
    [
      '--headless=new',
      '--no-sandbox',
      '--disable-gpu',
      '--hide-scrollbars',
      '--autoplay-policy=no-user-gesture-required',
      '--mute-audio',
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
      '--password-store=basic',
      '--remote-debugging-port=' + debugPort,
      '--user-data-dir=' + prof,
      'about:blank',
    ],
    { stdio: 'ignore' },
  );
  const kill = () => {
    srv.kill();
    // Chromium's children can still write for a moment after it exits.
    br.once('exit', () =>
      setTimeout(() => rmSync(prof, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }), 400),
    );
    br.kill();
  };
  let t;
  for (let i = 0; i < 80 && !t; i++) {
    await W(200);
    t = await fetch(`http://127.0.0.1:${debugPort}/json`)
      .then((r) => r.json())
      .then((l) => l.find((x) => x.type == 'page'))
      .catch(() => 0);
  }
  const ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((r) => (ws.onopen = r));
  let id = 0;
  const wait = {},
    errs = [],
    ext = [],
    dialogs = [];
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.id) wait[m.id]?.(m);
    if (m.method == 'Runtime.exceptionThrown')
      errs.push(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text);
    if (
      m.method == 'Network.requestWillBeSent' &&
      !/^(data|blob|about)|127\.0\.0\.1/.test(m.params.request.url)
    )
      ext.push(m.params.request.url);
    if (m.method == 'Page.javascriptDialogOpening') {
      dialogs.push(m.params.message);
      cmd('Page.handleJavaScriptDialog', { accept: true });
    }
  };
  const cmd = (method, params = {}) =>
    new Promise((r, no) => {
      const k = setTimeout(
        () => no(Error('no answer: ' + method + ' ' + (params.expression || '').slice(180, 330))),
        15000,
      );
      wait[++id] = (m) => {
        clearTimeout(k);
        r(m.result || m);
      };
      ws.send(JSON.stringify({ id, method, params }));
    });
  for (const d of ['Runtime', 'Network', 'Page']) await cmd(d + '.enable');
  await cmd('Emulation.setDeviceMetricsOverride', {
    width: w,
    height: h,
    deviceScaleFactor: mobile ? 2 : 1,
    mobile: !!mobile,
  });
  const ev = async (x) => {
    const r = await cmd('Runtime.evaluate', {
      expression: `(async()=>{const $=i=>document.getElementById(i),q=s=>document.querySelector(s),qa=s=>[...document.querySelectorAll(s)],vis=e=>!!e&&e.checkVisibility({visibilityProperty:true,opacityProperty:true});return (${x})})()`,
      awaitPromise: true,
      returnByValue: true,
      userGesture: true,
    });
    if (r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description + ' in ' + x);
    return r.result?.value;
  };
  const ctl = (b) =>
    fetch(`http://127.0.0.1:${port}/_ctl`, { method: 'POST', body: JSON.stringify(b || {}) }).then((r) =>
      r.json(),
    );
  const until = async (x, ms = 5000) => {
    for (const e = Date.now() + ms; Date.now() < e; await W(80)) if (await ev(x)) return true;
    return false;
  };
  const box = (s) =>
    ev(
      `(()=>{const e=q(${JSON.stringify(s)});e.scrollIntoView({block:'nearest'});const b=e.getBoundingClientRect();return [b.x+b.width/2,b.y+b.height/2]})()`,
    );
  const mouse = (type, p, x = {}) =>
    cmd('Input.dispatchMouseEvent', {
      type,
      x: p[0],
      y: p[1],
      button: 'left',
      buttons: type == 'mouseReleased' ? 0 : 1,
      clickCount: 1,
      ...x,
    });
  const click = async (s) => {
    const p = await box(s);
    await mouse('mousePressed', p);
    await mouse('mouseReleased', p);
  };
  const key = async (k, type) => {
    const c = { Escape: 27, ArrowUp: 38, Enter: 13 }[k];
    for (const y of type ? [type] : ['keyDown', 'keyUp'])
      await cmd('Input.dispatchKeyEvent', {
        type: y,
        key: k,
        code: k,
        windowsVirtualKeyCode: c,
        ...(k == 'Enter' && y == 'keyDown' ? { text: '\r' } : {}),
      });
  };
  const open = async () => {
    await cmd('Page.navigate', { url: `http://127.0.0.1:${port}/` });
    await until(`document.readyState=='complete'||$('groups')`);
    return until(`$('groups')&&qa('.shot').length`);
  };
  const shot = async (n) =>
    writeFileSync(
      `${H}/out/${n}.png`,
      Buffer.from((await cmd('Page.captureScreenshot', { format: 'png' })).data, 'base64'),
    );
  return { ev, ctl, until, click, mouse, box, key, open, shot, cmd, kill, errs, ext, dialogs };
}
const G = {
  async live(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    let l = (await s.ctl()).log,
      i = (p) => l.findIndex((x) => x.p.endsWith(p));
    ok(
      'SD dates finish before live',
      l.findIndex((x) => x.m == 'DONE' && x.p.endsWith('sd/dates')) >= 0 &&
        l.findIndex((x) => x.m == 'DONE') < i('/live'),
    );
    ok('live shows frames', await s.ev(`$('live').naturalWidth>0`));
    await s.shot('live');
    await s.ctl({ clear: 1 });
    await s.click('#save');
    ok('snapshot confirmed', await s.until(`vis($('toast'))&&/sav/i.test($('toast').textContent)`));
    l = await s.ctl();
    ok('snapshot keeps live', l.live == 1 && l.log.some((x) => x.p.endsWith('snapshot') && x.q.save == '1'));
    await s.click('#audio-toggle');
    await W(800);
    l = await s.ctl();
    ok('audio starts with live kept', l.live == 1 && l.log.some((x) => x.p.endsWith('audio-live')));
    await s.ctl({ clear: 1 });
    await s.ev(`($('record').click(),$('record').click(),1)`);
    await W(700);
    await s.shot('recording');
    ok('countdown visible', await s.ev(`vis($('countdown'))`));
    await W(3500);
    l = await s.ctl();
    const c = l.log.filter((x) => x.m == 'POST' && x.p.endsWith('/clip'));
    ok('double click records once', c.length == 1);
    ok('recording succeeded', await s.ev(`!vis($('countdown'))&&!vis($('error'))`));
    ok('live resumes after clip', l.live == 1);
    ok(
      'audio stopped for clip',
      l.log.some((x) => x.m == 'END'),
    );
    await s.ctl({ fail: { snapshot: 502 } });
    await s.click('#save');
    ok('error banner', await s.until(`vis($('error'))&&$('error').textContent.length>15`));
    await s.shot('error');
    await s.ctl({ fail: {} });
    await s.click('#save');
    ok('next action clears error', await s.until(`!vis($('error'))`));
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(500);
    ok('leaving Live frees camera', (await s.ctl()).live == 0);
    await s.ev(`q('[data-v=v-cam]').click()`);
    await W(900);
    ok('returning resumes live', (await s.ctl()).live == 1);
    await s.ev(`$('record').click()`);
    await W(300);
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(3500);
    ok('clip ending off Live does not resume', (await s.ctl()).live == 0);
  },
  async poll(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    await s.until(`$('dot').textContent=='Live'`);
    await s.ctl({ fail: { '/dev/list': 503 } });
    await s.ev(`pollState().then(()=>1)`);
    ok(
      'one failed status check keeps the picture',
      await s.ev(`vis($('live'))&&!vis($('live-state'))&&$('dot').textContent=='Live'`),
    );
    await s.ev(`pollState().then(()=>1)`);
    ok(
      'two in a row report offline',
      await s.ev(`!vis($('live'))&&/offline/i.test($('live-state').textContent)`),
    );
    await s.ctl({ fail: {}, clear: 1 });
    await s.ev(`pollState().then(()=>1)`);
    ok(
      'recovery opens a new stream',
      (await s.until(`vis($('live'))&&$('live').naturalWidth>0&&$('dot').textContent=='Live'`, 8000)) &&
        (await s.ctl()).log.some((x) => x.p.endsWith('/live')),
    );
    await s.ev(`pollState().then(()=>1)`);
    await s.ev(`q('[data-v=v-rpi]').click()`);
    ok(
      'own live is not reported as another viewer, got ' + (await s.ev(`$('dot').textContent`)),
      await s.ev(`$('dot').textContent=='Online'`),
    );
    ok(
      'all clip thumbnails draw',
      await s.until(`qa('.shot video').length>3&&qa('.shot video').every(v=>v.readyState>=2)`, 9000),
    );
    await s.shot('recordings-loaded');
  },
  async stall(s, ok) {
    const dot = () => s.ev(`$('dot').textContent`);
    const live = () => s.until(`$('dot').textContent=='Live'&&!vis($('stall'))`, 8000);
    const paused = () => s.until(`$('dot').textContent=='Picture paused'&&vis($('stall'))`, 4500);
    const clean = () => s.ev(`!vis($('stall'))&&$('dot').textContent!='Picture paused'`);
    const asked = async (p) => (await s.ctl()).log.filter((x) => x.p.endsWith(p)).length;
    // No background pollState, so only this group's own calls can count towards offline.
    await s.cmd('Page.addScriptToEvaluateOnNewDocument', {
      source: 'const every=setInterval;window.setInterval=(f,ms)=>ms==10000?0:every(f,ms)',
    });
    await s.open();
    ok('Live while the picture plays', (await live()) && (await asked('/live')) == 1);
    await s.ctl({ stall: true });
    ok('a stall says Picture paused within 4 s', await paused());
    ok(
      'the frozen picture stays, with no banner, overlay or announcement',
      await s.ev(
        `vis($('live'))&&$('live').naturalWidth>0&&!vis($('error'))&&!vis($('toast'))&&!vis($('live-state'))&&$('dot').dataset.state=='busy'&&!$('stall').closest('[aria-live],[role=status],[role=alert]')`,
      ),
    );
    ok(
      'the caption counts the pause',
      await s.until(`/^Picture paused for [3-9] s\\. Waiting for the camera\\.$/.test($('stall').textContent)`),
    );
    ok(
      'the caption is a top corner, inside the picture, clear of the pad',
      await s.ev(
        `(([c,f,p])=>c.left>=f.left&&c.right<=f.right&&c.top>=f.top&&c.bottom<f.top+f.height/3&&(c.right<p.left||c.bottom<p.top))(['stall','live','pad'].map(i=>$(i).getBoundingClientRect()))`,
      ),
    );
    await s.shot('stall');
    await s.ctl({ stall: false });
    ok('frames resume: Live, caption gone, same stream', (await live()) && (await asked('/live')) == 1);

    await s.ctl({ stall: true });
    await paused();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    ok('leaving Live during a stall drops the caption', await clean());
    await s.ctl({ stall: false });
    await s.ev(`q('[data-v=v-cam]').click()`);
    ok('and Live works on return', (await live()) && (await s.ev(`$('live').naturalWidth>0`)));

    await s.ctl({ stall: true });
    await paused();
    await s.ev(`$('record').click()`);
    ok('recording during a stall drops the caption', (await clean()) && (await s.ev(`vis($('countdown'))`)));
    await s.ctl({ stall: false });
    ok('and the clip is recorded, then Live', (await live()) && !(await s.ev(`vis($('error'))`)));

    await s.ctl({ stall: true });
    await paused();
    // A look at another tab must not turn a paused picture back into Live.
    await s.ev(
      `(window.said=[],new MutationObserver(()=>said.push($('dot').textContent)).observe($('dot'),{childList:true}),1)`,
    );
    const hide = (h) =>
      s.ev(
        `(Object.defineProperty(document,'hidden',{configurable:true,get:()=>${h}}),document.dispatchEvent(new Event('visibilitychange')),1)`,
      );
    await hide(true);
    await W(1200);
    await s.ctl({ end: 1, clear: 1 });
    await W(400);
    await hide(false);
    ok('an ended stream is reopened soon', await s.until(`cam.liveState=='connecting'`, 4000));
    const said = await s.ev(`said`);
    ok('and never says Live before that, got ' + [...new Set(said)], said.length > 0 && !said.includes('Live'));
    await s.ctl({ stall: false });
    ok('Live is back with frames', (await live()) && (await s.ctl()).live == 1);

    await s.ctl({ slow: { '/dev/list': 2.5 }, clear: 1 });
    await W(4600);
    const at = (await s.ctl()).log.filter((x) => x.p.endsWith('/dev/list')).map((x) => x.t);
    ok('a slow status reply is not asked twice at once', at.length > 1 && at.every((t, i) => !i || t - at[i - 1] > 2400));

    await s.ctl({ slow: {}, noage: true, stall: true, clear: 1 });
    await W(3500);
    ok('a gateway without frame_age stays Live', (await dot()) == 'Live' && (await clean()));

    await s.ctl({ noage: false, stall: false });
    await live();
    await s.ctl({ fail: { '/dev/list': 503 }, clear: 1 });
    await s.ev(`pollState().then(()=>1)`);
    await W(3300);
    ok(
      'failed age checks do not count towards offline',
      (await asked('/dev/list')) >= 3 &&
        (await s.ev(`cam.pollFailures==1&&vis($('live'))&&$('dot').textContent=='Live'`)),
    );
  },
  async recovery(s, ok) {
    const live = () => s.until(`$('live').naturalWidth>0&&$('dot').textContent=='Live'`, 8000);
    await s.open();
    await live();
    await s.ctl({ end: 1, clear: 1 });
    await W(400);
    ok('mock really ended the stream', (await s.ctl()).live == 0);
    await s.ev(`pollState().then(()=>1)`);
    await W(3500);
    ok('silently ended stream is reopened', (await s.ctl()).live == 1 && (await live()));
    await s.ctl({ clear: 1 });
    await s.ev(`pollState().then(()=>1)`);
    await W(2500);
    ok('healthy stream is left alone', !(await s.ctl()).log.some((x) => x.p.endsWith('/live')));
    await s.ev(`$('record').click()`);
    await W(500);
    await s.ev(`pollState().then(()=>1)`);
    ok('poll during clip saw the clip', await s.ev(`cam.gatewayBusy=='clip'`));
    ok(
      'status is Live once live returns, got ' + (await s.ev(`$('dot').textContent`)),
      (await s.until(`cam.liveState=='streaming'&&!cam.ops.length`, 8000)) &&
        (await s.ev(`$('dot').textContent=='Live'`)),
    );
    const on = `qa('#cal button:not(:disabled)')`;
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(400);
    await s.ctl({ slow: { 'sd/files': 1.5 } });
    await s.ev(`(${on}.at(-1).click(),1)`);
    await W(200);
    await s.ev(`(${on}.at(-2).click(),1)`);
    await W(200);
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(2200);
    await s.ctl({ slow: {} });
    await s.ev(`q('[data-v=v-sd]').click()`);
    ok('queued SD day loads on return', await s.until(`qa('#dayclips button').length>1`, 4000));
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(500);
    await s.ctl({ slow: { '/dev/shots?day': 1.5 } });
    await s.ev(`($('day-filter').selectedIndex=1,$('day-filter').onchange(),1)`);
    await W(200);
    await s.ctl({ slow: {}, fail: { '/dev/shots?day': 500 } });
    await s.ev(`(fetchShots({background:true}),1)`);
    await W(200);
    await s.ctl({ fail: {}, slow: {} });
    await W(3200);
    ok('background refresh does not cancel a day filter', await s.ev(`qa('.shot[data-name]').length>0`));
    ok('no camera conflicts', !(await s.ctl()).conflicts.length);
  },
  async hidden(s, ok) {
    const hide = (h) =>
        s.ev(
          `(Object.defineProperty(document,'hidden',{configurable:true,get:()=>${h}}),document.dispatchEvent(new Event('visibilitychange')),1)`,
        ),
      n = async () => (await s.ctl()).live;
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    ok('released after a minute', await s.ev(`HIDDEN_RELEASE_MS==60000`));
    await s.ev(`(HIDDEN_RELEASE_MS=600,1)`);
    await hide(true);
    await W(200);
    await hide(false);
    await W(900);
    ok('a short look away keeps live', (await n()) == 1);
    await hide(true);
    await W(1200);
    ok('background tab frees the camera', (await n()) == 0);
    await s.ev(`pollState().then(()=>1)`);
    await W(500);
    ok('polling does not take it back', (await n()) == 0);
    await hide(false);
    ok(
      'live returns with the tab',
      (await s.until(`$('live').naturalWidth>0&&cam.liveState=='streaming'`)) && (await n()) == 1,
    );
    await s.click('#audio-toggle');
    await W(600);
    await hide(true);
    await W(1500);
    ok('sound keeps live', (await n()) == 1);
    await s.ev(`(stopAudio(),1)`);
    await W(1300);
    ok('freed once sound stops', (await n()) == 0);
    await hide(false);
    await W(600);
    await s.ev(`$('record').click()`);
    await W(300);
    await hide(true);
    await W(3500);
    ok('clip ending in a background tab does not resume live', (await n()) == 0);
    await hide(false);
    await W(800);
    ok('live back after that', (await n()) == 1);
    await s.ev(`$('cfg-toggle').click()`);
    await W(300);
    ok(
      'version shown in settings',
      await s.ev(`vis($('cfg-version'))&&/abc1234/.test($('cfg-version').textContent)`),
    );
    await s.ev(`(window.dispatchEvent(new Event('pagehide')),1)`);
    await W(500);
    ok('leaving the page frees the camera', (await n()) == 0);
    await s.ev(`(window.dispatchEvent(new Event('pageshow')),1)`);
    ok('coming back resumes live', (await s.until(`cam.liveState=='streaming'`)) && (await n()) == 1);
    ok('no camera conflicts', !(await s.ctl()).conflicts.length);
  },
  async noise(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    ok('noise filter on by default', await s.ev(`liveAudio.reduceNoise&&$('cfg-noise').checked`));
    // 6 s of rumble, 10 Hz ticks and hiss; a "voice" of 4 syllables a second in the last 2 s.
    const m = await s.ev(`(() => {
      let seed = 1;
      const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647) * 2 - 1;
      const n = 48000, noise = new Float32Array(n), voice = new Float32Array(n);
      for (let i = 0; i < n; i++) {
        noise[i] = 0.03 * Math.sin(2 * Math.PI * 90 * i / 8000) + 0.01 * rnd() + (i % 819 < 60 ? 0.05 * Math.sin(2 * Math.PI * 150 * i / 8000) : 0);
        if (i >= 32000) for (const h of [500, 1000, 1500, 2500]) voice[i] += 0.04 * Math.sin(2 * Math.PI * h * i / 8000) * Math.max(0, Math.sin(2 * Math.PI * 4 * i / 8000));
      }
      const go = (x, sizes) => {
        const f = noiseReducer(), out = [];
        for (let k = 0, j = 0; k < n; j++) { const z = sizes[j % sizes.length]; for (const v of f(x.subarray(k, k + z))) out.push(v); k += z; }
        return out;
      };
      const rms = (x, a, b) => Math.sqrt(x.slice(a, b).reduce((t, v) => t + v * v, 0) / (b - a));
      const db = (a, b) => 20 * Math.log10(a / b);
      const mix = noise.map((v, i) => v + voice[i]);
      const a = go(mix, [480]), b = go(mix, [37, 1, 960, 500]);
      return {
        noise: db(rms(a, 16000, 31000), rms(mix, 16000, 31000)),
        voice: db(rms(a, 32500, 47500), rms(voice, 32500, 47500)),
        finite: a.every(Number.isFinite),
        same: a.length === b.length && a.every((v, i) => v === b[i]),
        late: n - a.length,
        silence: go(new Float32Array(n), [480]).every((v) => v === 0),
      };
    })()`);
    ok(`noise at least 15 dB lower (${m.noise.toFixed(1)} dB)`, m.noise < -15);
    ok(`voice stays within 3 dB (${m.voice.toFixed(1)} dB)`, Math.abs(m.voice) < 3);
    ok('packet sizes do not change the result', m.finite && m.same && m.late < 256);
    ok('silence stays silent', m.silence);

    const heard = (on) => `(() => {
      const keep = [liveAudio.ctx, liveAudio._scheduleSlice];
      let peak = 0, count = 0;
      liveAudio.ctx = { currentTime: 0, sampleRate: 8000 };
      liveAudio._scheduleSlice = (x) => { count += x.length; for (const v of x) peak = Math.max(peak, Math.abs(v)); };
      const pcm = new Int16Array(480);
      for (let k = 0; k < 40; k++) { for (let i = 0; i < 480; i++) pcm[i] = 8000 * Math.sin(2 * Math.PI * 100 * (k * 480 + i) / 8000); if (k === 20) peak = 0; liveAudio._push(new Uint8Array(pcm.buffer)); }
      [liveAudio.ctx, liveAudio._scheduleSlice] = keep;
      return [peak, count];
    })()`;
    const [low] = await s.ev(heard());
    await s.ev(`$('cfg-toggle').click()`);
    await s.until(`vis($('cfg-noise'))`);
    await s.shot('noise');
    await s.click('#cfg-noise');
    const [full, count] = await s.ev(heard());
    ok(`switch changes the sound at once (${low.toFixed(3)} to ${full.toFixed(3)})`, low < 0.02 && full > 0.2 && count === 19200);
    ok('switch sends nothing to the gateway', !(await s.ctl()).log.some((x) => x.m === 'POST' && x.p === '/dev/settings'));
    await s.open();
    ok('off is remembered', await s.ev(`!liveAudio.reduceNoise&&!$('cfg-noise').checked`));
    await s.ev(`($('cfg-noise').click(),1)`);
    await s.open();
    ok('on is remembered', await s.ev(`liveAudio.reduceNoise&&$('cfg-noise').checked`));
  },
  async retry(s, ok) {
    await s.ctl({ fail: { '/live': 503 } });
    await s.open();
    await s.until(`cam.liveState=='failed'`, 9500);
    const a = (await s.ctl()).log.filter((x) => x.p.endsWith('/live')).length;
    ok('initial try plus 3 retries, got ' + a, a == 4);
    await s.shot('offline');
    ok('failure explained', await s.ev(`/reload|try/i.test(q('main').innerText)`));
    await s.ctl({ fail: {} });
    await s.ev(`$('reload-live').click()`);
    await W(1000);
    ok('Reload recovers', (await s.ctl()).live == 1);

    // The camera comes back by itself: so must the picture.
    const lives = async () => (await s.ctl()).log.filter((x) => x.p.endsWith('/live')).length;
    await s.ctl({ fail: { '/live': 503 } });
    await s.ev(`$('reload-live').click()`);
    ok('gives up again', await s.until(`cam.liveState=='failed'`, 9000));
    const before = await lives();
    await s.ev(`pollState()`);
    await W(400);
    ok('a later status check tries once more', (await lives()) == before + 1);
    ok(
      'failed try keeps the explanation on screen',
      await s.ev(`vis($('live-state'))&&vis($('live-retry-btn'))&&!vis($('live'))`),
    );
    await s.ctl({ fail: {} });
    ok(
      'live comes back without a click',
      (await s.until(`cam.liveState=='streaming'&&vis($('live'))`, 13000)) && (await s.ctl()).live == 1,
    );
    ok('no camera conflicts', !(await s.ctl()).conflicts.length);
  },
  async ptz(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    await W(300);
    const ptz = async () => (await s.ctl()).log.filter((x) => x.p.endsWith('/ptz'));
    const b = (d) => s.box(`#pad [data-dir="${d}"]`);
    await s.ctl({ clear: 1 });
    let p = await b(1);
    await s.mouse('mousePressed', p);
    await W(1300);
    await s.mouse('mouseReleased', p);
    await W(700);
    let n = await ptz();
    await W(900);
    ok('hold repeats, got ' + n.length, n.length >= 2 && n.length <= 8);
    ok('stops on release', (await ptz()).length == n.length);
    ok(
      'uses saved step',
      n.every((x) => +x.q.ms == 200 && x.q.dir == '1'),
    );
    await s.ctl({ clear: 1 });
    await s.mouse('mousePressed', p);
    await W(100);
    await s.mouse('mouseMoved', [5, 300]);
    await s.mouse('mouseReleased', [5, 300]);
    await W(400);
    n = (await ptz()).length;
    await W(1200);
    ok('release outside stops', (await ptz()).length == n);
    await s.ctl({ clear: 1 });
    await s.mouse('mousePressed', p);
    await W(100);
    await s.ev(`(window.dispatchEvent(new Event('blur')),1)`);
    await W(300);
    n = (await ptz()).length;
    await W(1200);
    ok('window blur stops', (await ptz()).length == n);
    await s.mouse('mouseReleased', p);
    await s.ctl({ clear: 1 });
    await s.click('#pad [data-dir="0"]');
    await W(300);
    n = await ptz();
    ok('calibrate sent once', n.length == 1 && n[0].q.ms == '80' && n[0].q.dir == '0');
    await s.ctl({ clear: 1 });
    await s.ev(`($('pad').querySelector('[data-dir="3"]').focus(),1)`);
    await s.key('Enter');
    await W(400);
    n = await ptz();
    ok('Enter moves up once, got ' + n.length, n.length == 1 && n[0].q.dir == '3');
    await s.ctl({ clear: 1 });
    await s.key('ArrowUp', 'keyDown');
    await W(900);
    await s.key('ArrowUp', 'keyUp');
    await W(500);
    n = (await ptz()).length;
    await W(900);
    ok('arrow key hold moves then stops, got ' + n, n >= 1 && (await ptz()).length == n);
    await s.ev(`($('cfg-toggle').click(),1)`);
    await W(500);
    await s.ev(`($('cfg-ptzstep').value=1000,$('cfg-save').click(),1)`);
    await W(700);
    await s.ev(`($('settings').hidden||$('cfg-toggle').click(),1)`);
    await W(300);
    await s.ctl({ clear: 1 });
    p = await b(2);
    await s.mouse('mousePressed', p);
    await W(2600);
    await s.mouse('mouseReleased', p);
    n = await ptz();
    ok(
      '1000 ms steps never overlap',
      n.length >= 2 && n.every((x, i) => !i || x.t - n[i - 1].t >= 980) && n[0].q.ms == '1000',
    );
    await W(1200);
    await s.ev(`(PTZ_TIMEOUT_MS=500,1)`);
    await s.ctl({ clear: 1, slow: { '/ptz': 3 } });
    await s.click('#pad [data-dir="0"]');
    await W(900);
    ok('lost reply is reported', await s.ev(`vis($('error'))`));
    await s.ctl({ slow: {}, clear: 1 });
    await s.click('#pad [data-dir="0"]');
    await W(400);
    ok('pad works after a lost reply', (await ptz()).length == 1);
  },
  async settings(s, ok) {
    await s.open();
    await s.click('#cfg-toggle');
    await s.until(`vis($('settings'))&&$('cfg-clipsec').value=='10'`);
    await W(200);
    await s.shot('settings');
    ok(
      'values loaded',
      await s.ev(`$('cfg-ptzstep').value=='200'&&$('cfg-enabled').checked&&$('cfg-mode').value=='clips'`),
    );
    ok(
      'every field labelled',
      await s.ev(
        `qa('#settings input,#settings select').every(e=>e.labels.length||e.getAttribute('aria-label'))`,
      ),
    );
    ok(
      'PTZ clear of the panel',
      await s.ev(`$('pad').getBoundingClientRect().right<=$('settings').getBoundingClientRect().left+1`),
    );
    await s.ctl({ clear: 1 });
    await s.ev(`($('cfg-clipsec').value=999,$('cfg-save').click(),1)`);
    await W(400);
    ok('invalid value not sent', !(await s.ctl()).log.some((x) => x.m == 'POST' && x.p == '/dev/settings'));
    await s.ev(
      `($('cfg-clipsec').value=15,$('cfg-night').value='on',$('cfg-tg').checked=true,$('cfg-save').click(),1)`,
    );
    await W(700);
    const l = await s.ctl(),
      b = JSON.parse(l.log.find((x) => x.m == 'POST' && x.p == '/dev/settings')?.body || '{}');
    ok(
      'all 14 settings sent',
      Object.keys(b).length == 14 &&
        b.clip_sec === 15 &&
        b.telegram_enabled === true &&
        b.night_ir_mode === 'on' &&
        b.alert_start_hour === 0,
    );
    ok(
      'night vision applied',
      l.log.some((x) => x.p.endsWith('/ir') && x.q.on == '1'),
    );
    ok('saving keeps live', l.live == 1);
    await s.ctl({ clear: 1 });
    await s.click('#cfg-tg-test');
    await W(1500);
    const k = await s.ctl();
    ok('test alert frees then resumes live', k.log.some((x) => x.p.endsWith('alerts/test')) && k.live == 1);
    ok('test result shown', await s.ev(`/sent/i.test($('settings').innerText)`));
    await s.ev(`($('cfg-enabled').checked||$('cfg-enabled').click(),$('cfg-enabled').click(),1)`);
    ok('auto fields hide when off', await s.ev(`!vis($('cfg-clipsec'))`));
    await s.ev(`($('cfg-ptzstep').focus(),1)`);
    await s.key('Escape');
    await W(300);
    ok(
      'Escape closes and returns focus',
      await s.ev(`!vis($('settings'))&&document.activeElement.id=='cfg-toggle'`),
    );
  },
  async gallery(s, ok) {
    await s.open();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(900);
    const N = 'qa(".shot").length';
    ok('13 items, got ' + (await s.ev(N)), (await s.ev(N)) == 13);
    await s.shot('recordings-idle');
    ok('selection bar hidden', await s.ev(`!vis($('selbar'))`));
    await s.ev(`(q('.shot[data-name$=".mp4"] .open').click(),1)`);
    ok('viewer opens', await s.until(`$('viewer').open`));
    await W(500);
    ok('video plays with controls', await s.ev(`(v=>v&&v.controls&&!v.error)(q('#viewer video'))`));
    await s.shot('viewer');
    await s.key('Escape');
    await W(300);
    ok(
      'Escape stops playback, no selection',
      await s.ev(`!$('viewer').open&&!(q('#viewer video')&&!q('#viewer video').paused)&&!vis($('selbar'))`),
    );
    await s.ev(`(q('.shot[data-name$=".avi"] .open').click(),1)`);
    await W(300);
    ok('avi offers download', await s.ev(`!!q('#viewer a[download]')`));
    await s.key('Escape');
    const c = { face: 3, file: 1 };
    for (const f in c) {
      await s.ev(`(q('#tools [data-f=${f}]').click(),1)`);
      await W(500);
      ok(`filter ${f}, got ` + (await s.ev(N)), (await s.ev(N)) == c[f]);
    }
    await s.ev(`(q('#tools [data-f=all]').click(),1)`);
    await W(400);
    const days = await s.ev(`[...$('day-filter').options].map(o=>o.value)`);
    ok('All days plus 3', days.length == 4);
    await s.ev(
      `($('day-filter').value=${JSON.stringify(days[2])},$('day-filter').dispatchEvent(new Event('change',{bubbles:true})),1)`,
    );
    await W(500);
    const d = await s.ev(N);
    ok('day filter works, got ' + d, d > 0 && d < 13 && (await s.ev(`$('day-filter').options.length==4`)));
    await s.ev(`($('sort').value='big',$('sort').dispatchEvent(new Event('change',{bubbles:true})),1)`);
    await W(500);
    ok('sorting keeps the day', (await s.ev(N)) == d);
    await s.ctl({
      add:
        'ap-camera-' +
        new Date(Date.now() - new Date().getTimezoneOffset() * 6e4)
          .toISOString()
          .slice(0, 10)
          .replaceAll('-', '') +
        '-235959-auto.jpg',
    });
    await W(10800);
    ok('refresh keeps the day', (await s.ev(N)) == d);
    await s.ev(
      `($('day-filter').selectedIndex=0,$('day-filter').dispatchEvent(new Event('change',{bubbles:true})),1)`,
    );
    await W(500);
    ok('refresh finds new item', (await s.ev(N)) == 14);
    await s.ev(`($('sort').value='new',$('sort').dispatchEvent(new Event('change',{bubbles:true})),1)`);
    await W(400);
    await s.ev(`(qa('.shot input[type=checkbox]').slice(1,3).forEach(e=>e.click()),1)`);
    await W(200);
    ok('two selected', await s.ev(`vis($('selbar'))&&/2/.test($('selbar').innerText)`));
    await s.shot('recordings');
    await s.ctl({ fail: { 'manual.jpg': 500 } });
    await s.ev(`($('selall').click(),1)`);
    await W(200);
    await s.ev(`($('del').click(),1)`);
    await W(1200);
    const left = (await s.ctl()).shots.length;
    ok('delete asks first', s.dialogs.length == 1 || (await s.ev(`!!q('dialog[open]')`)));
    ok(
      'failed deletes reported and kept selected, left ' + left,
      left == 3 &&
        (await s.ev(`vis($('error'))&&/3/.test($('error').innerText)&&qa('.shot input:checked').length==3`)),
    );
    await s.ctl({ fail: {}, shots: {} });
    await s.ev(`($('selclear').click(),q('#tools [data-f=all]').click(),1)`);
    await W(700);
    ok('empty state', await s.until(`qa('.shot').length==0&&$('groups').innerText.trim().length>10`, 11000));
    await s.shot('empty');
  },
  async sd(s, ok) {
    await s.open();
    await W(400);
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(500);
    ok('live off on SD tab', (await s.ctl()).live == 0);
    const on = `qa('#cal button:not(:disabled)')`;
    ok('days enabled', await s.ev(on + '.length>0'));
    await s.ev(`(${on}.at(-1).click(),1)`);
    ok('files listed', await s.until(`qa('#dayclips button').length>2`));
    ok(
      'day marked for screen readers',
      await s.ev(`!!q('#cal [aria-pressed=true]')&&!!q('#cal button').getAttribute('aria-label')`),
    );
    await s.ev(`(qa('#dayclips button')[1].click(),1)`);
    ok('saved to Pi shown', await s.until(`/saved to pi/i.test($('dayclips').innerText)`));
    await s.shot('sd');
    await s.ctl({ fail: { 'sd/download': 502 } });
    await s.ev(`(q('#dayclips button:not(:disabled)').click(),1)`);
    ok('failure visible on this tab', await s.until(`vis($('error'))`));
    await s.ctl({ fail: {} });
    await s.ctl({ slow: { 'sd/files?date=': 0 } });
    await s.ev(`($('mprev').click(),$('mnext').click(),1)`);
    await W(300);
    const ds = await s.ev(on + '.length');
    if (ds > 1) {
      const a = await s.ev(on + `.at(-1).textContent`),
        b = await s.ev(on + `.at(-2).textContent`);
      await s.ctl({ slow: { 'sd/files': 1 } });
      await s.ev(`(${on}.at(-1).click(),1)`);
      await W(300);
      await s.ctl({ slow: {} });
      await s.ev(`(${on}.at(-2)?.click(),1)`);
      await W(2200);
      ok(
        'slow answer ignored',
        (await s.ev(`q('#cal [aria-pressed=true]').textContent`)) == b ||
          (await s.ev(`q('#cal [aria-pressed=true]').textContent`)) == a,
      );
    }
  },
  async sdfail(s, ok) {
    await s.ctl({ fail: { 'sd/dates': 503 } });
    await s.open();
    await W(300);
    await s.ctl({ fail: {} });
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(900);
    const n = `qa('#cal button:not(:disabled)').length`;
    if (!(await s.ev(n)))
      await s.ev(`(qa('#v-sd button').find(b=>/try|retry|reload/i.test(b.textContent))?.click(),1)`);
    ok('SD dates recover after a failed start', await s.until(n + '>0'));
  },
  async races(s, ok) {
    const go = (v) => s.ev(`q('[data-v=v-${v}]').click()`),
      conf = async (m) => {
        const c = (await s.ctl()).conflicts;
        ok(m + (c.length ? ' ' + c[0] : ''), !c.length);
      };
    await s.ctl({ slow: { 'sd/dates': 1.5 } });
    await s.cmd('Page.navigate', { url: 'about:blank' });
    const o = s.open();
    for (let i = 0; i < 60 && !(await s.ctl()).log.some((x) => x.p.endsWith('sd/dates')); i++) await W(50);
    await W(150);
    await go('rpi').catch(() => {});
    await W(150);
    await go('cam').catch(() => {});
    await o;
    await W(2600);
    await conf('boot: live waits for SD dates to finish');
    ok('live runs after boot', (await s.ctl()).live == 1);
    await s.ctl({ slow: { 'sd/files': 1.2 }, clear: 1 });
    await go('sd');
    await W(400);
    await s.ev(`(qa('#cal button:not(:disabled)').at(-1).click(),1)`);
    await W(200);
    await go('cam');
    await W(500);
    ok(
      'Live explains the wait',
      await s.ev(`!$('live').naturalWidth||!vis($('live'))?$('v-cam').innerText.trim().length>25:false`),
    );
    await s.shot('waiting');
    await W(2400);
    await conf('SD listing never overlaps live');
    ok('live returns after SD listing', (await s.ctl()).live == 1);
    await s.ctl({ slow: { 'sd/download': 1 }, clear: 1 });
    await go('sd');
    await W(400);
    await s.ev(`(qa('#cal button:not(:disabled)').at(-1).click(),1)`);
    await s.until(`qa('#dayclips button').length>2`);
    await s.ev(`(qa('#dayclips button').slice(0,2).forEach(b=>b.click()),1)`);
    await W(150);
    await go('cam');
    await W(4200);
    await conf('SD downloads never overlap');
    ok('live returns after download', (await s.ctl()).live == 1);
    await s.ctl({ slow: {}, clear: 1 });
    await s.ev(`$('record').click()`);
    await W(400);
    const p = await s.box('#pad [data-dir="1"]');
    await s.mouse('mousePressed', p);
    await W(200);
    await s.mouse('mouseReleased', p);
    ok('no movement while recording', !(await s.ctl()).log.some((x) => x.p.endsWith('/ptz')));
    await go('sd');
    await W(200);
    await s.ev(`(qa('#cal button:not(:disabled)').at(-1)?.click(),1)`);
    await W(3500);
    await conf('SD work waits for the clip');
    await go('cam');
    await W(1500);
    ok(
      'no blank frame on return',
      (await s.ctl()).live == 1 || (await s.ev(`$('v-cam').innerText.length>60`)),
    );
  },
  async safety(s, ok) {
    await s.open();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(600);
    await s.ctl({ fail: { 'day=': 503 }, clear: 1 });
    await s.ev(
      `($('day-filter').selectedIndex=2,$('day-filter').dispatchEvent(new Event('change',{bubbles:true})),1)`,
    );
    await W(700);
    const n = await s.ev(`qa('.shot').length`),
      days = await s.ev(`new Set(qa('.shot').map(e=>e.dataset.name.match(/\\d{8}/)[0])).size`);
    ok(`failed day change leaves no other days on screen (${n} tiles)`, n == 0 || days == 1);
    await s.ev(`($('selall').click(),$('del').click(),1)`);
    await W(700);
    ok(
      'nothing deleted from other days',
      new Set((await s.ctl()).log.filter((x) => x.m == 'DELETE').map((x) => x.p.match(/\d{8}/)[0])).size <= 1,
    );
    await s.ctl({ reset: 1 });
    await s.open();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(600);
    await s.ev(`(q('.shot input').click(),1)`);
    await s.ctl({ slow: { DELETE: 0 } });
    await s.ev(
      `(window.__f=fetch,window.fetch=(u,o)=>{const r=__f(u,o);if(o&&o.method=='DELETE')window.__gone=1;return window.__gone&&/shots(\\?|$)/.test(u)?Promise.reject(Error('down')):r},$('del').click(),1)`,
    );
    await W(900);
    ok(
      'deleted item leaves the screen even if refresh fails',
      await s.ev(`qa('.shot').length==12&&!vis($('selbar'))`),
    );
    const mine = { snap_retention_days: 0, telegram_enabled: true, facewatch_enabled: false };
    await s.ctl({ reset: 1, set: mine, fail: { '/settings': 503 } });
    await s.open();
    await s.ev(`q('[data-v=v-cam]').click()`);
    await s.click('#cfg-toggle');
    await W(500);
    await s.ctl({ fail: {} });
    await s.ev(`($('cfg-save').click(),1)`);
    await W(500);
    const t = (await s.ctl()).settings;
    ok(
      'failed read cannot overwrite settings',
      t.snap_retention_days === 0 && t.telegram_enabled === true && t.facewatch_enabled === false,
    );
    ok(
      'panel offers a retry',
      await s.ev(`!!qa('#settings button').find(b=>vis(b)&&/try again|retry/i.test(b.textContent))`),
    );
    await s.shot('settings-error');
    await s.ev(`(qa('#settings button').find(b=>vis(b)&&/try again|retry/i.test(b.textContent))?.click(),1)`);
    ok(
      'retry loads the real values',
      await s.until(`$('cfg-retention').value==='0'&&$('cfg-tg').checked&&!$('cfg-save').disabled`),
    );
    await s.ev(`$('settings').hidden||$('cfg-toggle').click()`);
    await s.ctl({ clear: 1, slow: {} });
    await s.ev(`(Element.prototype.setPointerCapture=()=>{throw Error('no')},1)`);
    await W(300);
    const p = await s.box('#pad [data-dir="1"]');
    await s.mouse('mousePressed', p);
    await W(100);
    await s.mouse('mouseMoved', [300, 200]);
    await s.mouse('mouseReleased', [300, 200]);
    await W(500);
    const a = (await s.ctl()).log.filter((x) => x.p.endsWith('/ptz')).length;
    await W(900);
    const b = (await s.ctl()).log.filter((x) => x.p.endsWith('/ptz')).length;
    ok(`stops without pointer capture (${a},${b})`, a == b && a >= 1);
    // Timed in the page: arrival times at the server also include delivery delays.
    await s.ev(
      `(window.__sent=[],window.__f=fetch,window.fetch=(u,o)=>{if(/\\/ptz\\?/.test(u))__sent.push(performance.now());return __f(u,o)},1)`,
    );
    await s.click('#pad [data-dir="1"]');
    await s.click('#pad [data-dir="2"]');
    await W(1200);
    const l = await s.ev(`(window.fetch=__f,__sent)`),
      gap = Math.round(l[1] - l[0]);
    ok(`quick opposite taps do not overlap (${l.length} moves, ${gap} ms apart)`, l.length == 2 && gap >= 195);
    await s.ctl({ clear: 1 });
    await s.ev(`(q('#pad [data-dir="3"]').click(),1)`);
    await W(700);
    ok('screen reader click moves once', (await s.ctl()).log.filter((x) => x.p.endsWith('/ptz')).length == 1);
    await s.ctl({ clear: 1 });
    await s.click('#pad [data-dir="3"]');
    await W(900);
    ok('mouse click moves once', (await s.ctl()).log.filter((x) => x.p.endsWith('/ptz')).length == 1);
  },
  async sdsaved(s, ok) {
    await s.open();
    const day = () => s.ev(`(qa('#cal button:not(:disabled)').at(-1).click(),1)`);
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(500);
    await day();
    await s.until(`qa('#dayclips button').length>2`);
    const n = await s.ev(`qa('#dayclips button').length`);
    ok(
      'save buttons have different names',
      await s.ev(
        `new Set(qa('#dayclips button').map(b=>b.getAttribute('aria-label')||b.textContent)).size==qa('#dayclips button').length`,
      ),
    );
    await s.ev(`(q('#dayclips button').click(),1)`);
    await s.until(`/saved to pi/i.test($('dayclips').innerText)`);
    const f = (await s.ctl()).shots.find((x) => x.includes('-sd-') && x.endsWith('.mp4'));
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await s.until(`!!q('.shot[data-name="${f}"]')`, 12000);
    await s.ev(`(q('.shot[data-name="${f}"] input').click(),$('del').click(),1)`);
    await W(900);
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(400);
    await day();
    await W(900);
    ok('deleted copy can be saved again', (await s.ev(`qa('#dayclips button').length`)) == n);
    await s.ctl({ add: f.replace('.mp4', '-part.avi') });
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(11000);
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(300);
    await day();
    await W(900);
    ok('partial file is not called saved', (await s.ev(`qa('#dayclips button').length`)) == n);
    const rows = () => s.ev(`$('dayclips').innerText`);
    const save = () => s.ev(`(q('#dayclips button:not(:disabled)').click(),1)`);
    const toast = (re) => s.until(`${re}.test($('toast').textContent)`, 4000);
    await s.until(`q('#dayclips button:not(:disabled)')`);
    await s.ctl({ sd_flaw: '-gaps' });
    await save();
    ok('toast tells gaps and missing KB', await toast('/-gaps\\.mp4 to Pi with gaps, 5 KB missing/'));
    ok('row says saved with gaps', /saved with gaps/i.test(await rows()));
    await s.until(`q('#dayclips button:not(:disabled)')`);
    await s.ctl({ sd_flaw: '-part' });
    await save();
    ok('toast tells cut short and missing KB', await toast('/-part\\.mp4 to Pi, cut short, 5 KB missing/'));
    await s.open();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await s.until(`!!q('.shot[data-name*="-gaps"]')`, 12000);
    const tile = (x) => s.ev(`q('.shot[data-name*="${x}"]').textContent`);
    ok('tile says gaps', (await tile('-gaps')).includes('From SD, gaps'));
    ok('tile says cut short', (await tile('-part')).includes('From SD, cut short'));
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(500);
    await day();
    ok('row still says gaps after reload', await s.until(`/saved with gaps/i.test($('dayclips').innerText)`));
    ok('cut short can be saved again', (await s.ev(`qa('#dayclips button').length`)) == n - 1);
    const gaps = (await s.ctl()).shots.find((x) => x.includes('-gaps'));
    await s.ctl({ add: gaps.replace('-gaps', '') });
    await s.ev(`refreshAllPiShots().then(()=>1)`);
    ok('a whole copy wins over one with gaps', !/with gaps/i.test(await rows()) && /saved to pi/i.test(await rows()));
  },
  async many(s, ok) {
    const shots = {};
    for (let i = 0; i < 360; i++)
      shots[
        `ap-camera-20261201-${String(100000 + ((i * 60) % 5000) + i * 100).slice(0, 6)}-${i + 1}-auto.mp4`
      ] = 'p1';
    await s.ctl({ shots });
    await s.open();
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(500);
    const c = await s.ev(`qa('.shot').length`);
    for (let i = 0; i <= 12; i++) {
      await s.ev(
        `(e=>{e.scrollTop=e.scrollHeight*${i / 12};return 1})(qa('main,main *,html').filter(e=>e.scrollHeight>e.clientHeight+200&&/auto|scroll/.test(getComputedStyle(e).overflowY)).at(-1)||document.scrollingElement)`,
      );
      await W(200);
    }
    await W(600);
    const v = await s.ev(`qa('.shot video').filter(v=>v.getAttribute('src')).length`);
    ok(`clip previews stay bounded: ${v} of ${c}`, c > 300 && v > 0 && v <= 80);
  },
  async phonesafe(s, ok) {
    await s.ctl({ fail: { '/settings': 503 } });
    await s.open();
    await s.ev(`$('cfg-toggle').click()`);
    await W(700);
    ok(
      'settings error visible inside the panel',
      await s.ev(`/could not|failed|try again/i.test($('settings').innerText)`),
    );
    await s.shot('phone-settings-error');
    await s.ctl({ fail: {} });
    let out = 0;
    for (let i = 0; i < 30; i++) {
      await s.cmd('Input.dispatchKeyEvent', {
        type: 'keyDown',
        key: 'Tab',
        code: 'Tab',
        windowsVirtualKeyCode: 9,
        modifiers: i < 8 ? 8 : 0,
      });
      await s.cmd('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'Tab',
        code: 'Tab',
        windowsVirtualKeyCode: 9,
      });
      if (
        await s.ev(`document.activeElement!=document.body&&!$('settings').contains(document.activeElement)`)
      )
        out++;
    }
    ok('focus stays in the panel', !out);
    await s.key('Escape');
    await W(300);
    ok(
      'page usable after closing',
      await s.ev(`!vis($('settings'))&&!q('main').closest('[inert]')&&!$('pad').closest('[inert]')`),
    );
  },
  async status(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    ok('Live while live shows', await s.ev(`/live/i.test($('dot').textContent)`));
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(10800);
    ok('not "Live" on Recordings', await s.ev(`!/^live$/i.test($('dot').textContent.trim())`));
    await s.ctl({ slow: {} });
  },
  async phone(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    await W(300);
    await s.shot('phone-live');
    // A short screen (browser bars showing): the page scrolls, the picture must not cover the buttons.
    for (const [w, hgt] of [[360, 560], [360, 644], [412, 700]]) {
      await s.cmd('Emulation.setDeviceMetricsOverride', { width: w, height: hgt, deviceScaleFactor: 2, mobile: true });
      await W(200);
      const g = await s.ev(`(() => { const r = (e) => q(e).getBoundingClientRect(), f = r('.frame'), t = r('.tools'), p = r('#pad'), v = q('#v-cam');
        v.scrollTop = 1e5; const last = r('#pad').bottom, nav = r('#tabs').top; v.scrollTop = 0;
        return { tools: t.top - f.bottom, pad: p.top - t.bottom, end: nav - last }; })()`);
      ok(`${w}x${hgt}: picture, buttons and pad do not overlap (${Math.round(g.tools)}, ${Math.round(g.pad)}, ${Math.round(g.end)} px)`, g.tools >= 8 && g.pad >= 8 && g.end >= 8);
    }
    await s.shot('phone-short');
    await s.cmd('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
    const wide = async (v) =>
      ok(
        'no sideways scroll: ' + v,
        await s.ev(
          `document.scrollingElement.scrollWidth<=390&&qa('button,select,input').filter(vis).every(e=>e.closest('#tools')||(r=>r.left>=-1&&r.right<=391)(e.getBoundingClientRect()))`,
        ),
      );
    await wide('live');
    const small = `qa('button,select').filter(vis).filter(e=>{const r=e.getBoundingClientRect();return r.height<43.5||r.width<40}).map(e=>e.id||e.className||e.textContent)`;
    let x = await s.ev(small);
    ok('touch targets on Live ' + x, !x.length);
    await s.ev(`$('cfg-toggle').click()`);
    await W(500);
    await s.shot('phone-settings');
    await wide('settings');
    ok(
      'settings fill the screen, focus inside',
      await s.ev(
        `$('settings').getBoundingClientRect().width>=389&&$('settings').contains(document.activeElement)`,
      ),
    );
    ok(
      '16px inputs',
      await s.ev(
        `qa('#settings input[type=number],#settings select').every(e=>parseFloat(getComputedStyle(e).fontSize)>=16)`,
      ),
    );
    await s.key('Escape');
    await s.ev(`q('[data-v=v-rpi]').click()`);
    await W(900);
    await s.ev(`(qa('.shot input')[1].click(),1)`);
    await W(200);
    await s.shot('phone-recordings');
    await wide('recordings');
    ok(
      'sort and day share a row',
      await s.ev(
        `Math.abs($('sort').getBoundingClientRect().top-$('day-filter').getBoundingClientRect().top)<3`,
      ),
    );
    await s.ev(`q('[data-v=v-sd]').click()`);
    await W(400);
    await s.shot('phone-sd');
    await wide('SD');
  },
  async sound(s, ok) {
    await s.open();
    await s.until(`$('live').naturalWidth>0`);
    ok(
      'sound is off by default',
      await s.ev(
        `$('audio-toggle').getAttribute('aria-pressed')==='false' && typeof liveAudio==='object' && !liveAudio.isOn()`,
      ),
    );
    // The checks below play steady tones, which the noise filter is meant to turn down.
    await s.ev(`liveAudio.setReduceNoise(false)`);

    // Install a recording AudioContext wrapper (real-time clock) for end-to-end HTTP tone test.
    await s.ctl({ audio_tone: 3000, clear: 1 });
    await s.ev(`(() => {
      const t0 = performance.now();
      window.__rec = { sources: [], resumes: 0, suspends: 0, ctx: null };
      class RecordingAudioContext {
        constructor() {
          this.sampleRate = 48000;
          this.state = 'suspended';
          this.destination = { kind: 'dest' };
          window.__rec.ctx = this;
        }
        get currentTime() { return (performance.now() - t0) / 1000; }
        resume() { this.state = 'running'; window.__rec.resumes++; return Promise.resolve(); }
        suspend() { this.state = 'suspended'; window.__rec.suspends++; return Promise.resolve(); }
        createBuffer(ch, len, rate) {
          const data = new Float32Array(len);
          return {
            numberOfChannels: ch,
            length: len,
            sampleRate: rate,
            duration: len / rate,
            getChannelData: () => data,
          };
        }
        createBufferSource() {
          const ctx = this;
          const rec = {
            start: null, end: null, rate: 0, data: null,
            stopCalled: false, stopArg: null, stopAt: null, disconnected: false,
            listeners: {},
          };
          return {
            buffer: null,
            connect() {},
            disconnect() { rec.disconnected = true; },
            addEventListener(ev, fn) { (rec.listeners[ev] = rec.listeners[ev] || []).push(fn); },
            removeEventListener(ev, fn) {
              const a = rec.listeners[ev]; if (!a) return;
              const i = a.indexOf(fn); if (i !== -1) a.splice(i, 1);
            },
            start(t) {
              rec.start = t;
              rec.rate = this.buffer.sampleRate;
              rec.data = new Float32Array(this.buffer.getChannelData(0));
              rec.end = t + rec.data.length / rec.rate;
              window.__rec.sources.push(rec);
            },
            stop(t) {
              if (!rec.stopCalled) {
                rec.stopCalled = true;
                rec.stopArg = t;
                rec.stopAt = ctx.currentTime;
              }
            },
          };
        }
      }
      window.AudioContext = RecordingAudioContext;
      window.webkitAudioContext = RecordingAudioContext;
      return 1;
    })()`);

    await s.click('#audio-toggle');
    await s.until(
      `window.__rec.sources.reduce((n, r) => n + (r.data ? r.data.length : 0), 0) >= 16000`,
      5000,
    );
    let st = await s.ctl();
    ok(
      'HTTP tone starts with live kept',
      st.live == 1 &&
        st.log.some((x) => x.p.endsWith('/audio-live')) &&
        (await s.ev(`liveAudio.isOn() === true && $('audio-toggle').getAttribute('aria-pressed') === 'true'`)),
    );
    const dupStart = await s.ev(`(() => {
      const sessBefore = liveAudio.session;
      const activeBefore = window.__rec.sources.filter(r => !r.stopCalled);
      liveAudio.start();
      return {
        sameSession: liveAudio.session === sessBefore,
        noneStopped: activeBefore.length > 0 && activeBefore.every(r => !r.stopCalled && !r.disconnected),
      };
    })()`);
    ok(
      'duplicate liveAudio.start() while on is a no-op',
      dupStart.sameSession && dupStart.noneStopped,
    );
    const httpRes = await s.ev(`(() => {
      const before = window.__rec.sources.filter(r => !r.stopCalled);
      $('audio-toggle').click();
      const stoppedAll = before.length > 0 && before.every(r => r.stopCalled && r.stopArg === 0 && r.disconnected);
      const isOff = liveAudio.isOn() === false && $('audio-toggle').getAttribute('aria-pressed') === 'false';
      const srcs = window.__rec.sources.filter(r => r.data && r.data.length > 0);
      if (!srcs.length) return { stoppedAll, isOff, count: 0, snr: -99, len: 0 };
      const rate = srcs[0].rate;
      const total = srcs.reduce((n, r) => n + r.data.length, 0);
      const buf = new Float32Array(total);
      let pos = 0;
      for (const r of srcs) { buf.set(r.data, pos); pos += r.data.length; }
      const skip = Math.round(rate * 0.02);
      const trimEnd = Math.min(total, total - Math.round(rate * 0.005));
      const w = 2 * Math.PI * 3000 / rate;
      let cc = 0, ss = 0, cs = 0, yc = 0, ys = 0;
      for (let i = skip; i < trimEnd; i++) {
        const c = Math.cos(w * i), s = Math.sin(w * i), y = buf[i];
        cc += c * c; ss += s * s; cs += c * s; yc += y * c; ys += y * s;
      }
      const det = cc * ss - cs * cs;
      const a = (ss * yc - cs * ys) / det;
      const b = (cc * ys - cs * yc) / det;
      let sp = 0, ep = 0;
      for (let i = skip; i < trimEnd; i++) {
        const fit = a * Math.cos(w * i) + b * Math.sin(w * i);
        const e = buf[i] - fit;
        sp += fit * fit; ep += e * e;
      }
      const snr = 10 * Math.log10(sp / Math.max(ep, 1e-18));
      return { stoppedAll, isOff, count: srcs.length, snr: +snr.toFixed(2), len: total };
    })()`);
    ok(
      `mute stops every queued source synchronously (count=${httpRes.count})`,
      httpRes.stoppedAll && httpRes.isOff,
    );
    ok(
      `HTTP 3 kHz tone SNR >= 35 dB (got ${httpRes.snr} dB, samples=${httpRes.len})`,
      httpRes.len >= 12000 && httpRes.snr >= 35,
    );
    await s.ctl({ audio_tone: 0 });

    // Synthetic weak-WiFi jitter replay, stall+burst catch-up, and continuous 48 kHz / 44.1 kHz resampling tests.
    const sim = await s.ev(`(() => {
      function makeFakeCtx(rate) {
        const ctx = {
          sampleRate: rate,
          currentTime: 0,
          state: 'running',
          destination: { kind: 'dest' },
          sources: [],
          createBuffer(ch, len, r) {
            const data = new Float32Array(len);
            return {
              numberOfChannels: ch, length: len, sampleRate: r, duration: len / r,
              getChannelData: () => data,
            };
          },
          createBufferSource() {
            const rec = {
              arrival: ctx.currentTime, start: null, end: null, rate: 0,
              data: null, stopCalled: false, stopArg: null, stopAt: null, disconnected: false,
            };
            return {
              buffer: null,
              connect() {},
              disconnect() { rec.disconnected = true; },
              addEventListener() {},
              removeEventListener() {},
              start(t) {
                rec.start = t;
                rec.rate = this.buffer.sampleRate;
                rec.data = new Float32Array(this.buffer.getChannelData(0));
                rec.end = t + rec.data.length / rec.rate;
                ctx.sources.push(rec);
              },
              stop(t) {
                if (!rec.stopCalled) {
                  rec.stopCalled = true;
                  rec.stopArg = t;
                  rec.stopAt = ctx.currentTime;
                }
              },
            };
          },
          suspend() { ctx.state = 'suspended'; return Promise.resolve(); },
          resume() { ctx.state = 'running'; return Promise.resolve(); },
        };
        return ctx;
      }

      function attachLiveAudio(rate) {
        liveAudio.stop();
        const ctx = makeFakeCtx(rate);
        liveAudio.ctx = ctx;
        liveAudio.on = true;
        liveAudio.nextTime = 0;
        liveAudio.headerLeft = 44;
        liveAudio.carryByte = null;
        if (typeof liveAudio._resetResampler === 'function') liveAudio._resetResampler();
        return ctx;
      }

      function countOverlaps(sources) {
        const events = [];
        for (const r of sources) {
          const effEnd = r.stopCalled ? Math.min(r.end, Math.max(r.start, r.stopAt)) : r.end;
          if (effEnd <= r.start + 1e-6) continue;
          events.push([r.start, 1]);
          events.push([effEnd, -1]);
        }
        // Process ends before starts at the exact same timestamp (contiguous playback is not overlap).
        events.sort((a, b) => (Math.abs(a[0] - b[0]) > 1e-7 ? a[0] - b[0] : a[1] - b[1]));
        let cur = 0, maxCur = 0;
        for (const e of events) { cur += e[1]; if (cur > maxCur) maxCur = cur; }
        return maxCur > 1 ? maxCur - 1 : 0;
      }

      function wavHeader() {
        const h = new Uint8Array(44);
        const dv = new DataView(h.buffer);
        h.set([82,73,70,70], 0); dv.setUint32(4, 0x7fffffff, true);
        h.set([87,65,86,69,102,109,116,32], 8);
        dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
        dv.setUint32(24, 8000, true); dv.setUint32(28, 16000, true);
        dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
        h.set([100,97,116,97], 36); dv.setUint32(40, 0x7fffffff, true);
        return h;
      }

      function sinePcmBytes(nSamples, freq, amp, startIdx) {
        const b = new Uint8Array(nSamples * 2);
        const dv = new DataView(b.buffer);
        for (let i = 0; i < nSamples; i++) {
          const v = Math.round(amp * Math.sin(2 * Math.PI * freq * ((startIdx || 0) + i) / 8000));
          dv.setInt16(i * 2, v, true);
        }
        return b;
      }

      function analyzeTone(ctx, freq, seams) {
        const rate = ctx.sampleRate;
        const total = ctx.sources.reduce((s, r) => s + r.data.length, 0);
        const buf = new Float32Array(total);
        let pos = 0;
        for (const r of ctx.sources) { buf.set(r.data, pos); pos += r.data.length; }
        const skip = Math.round(rate * 0.02);
        const end = total - Math.round(rate * 0.01);
        const w = 2 * Math.PI * freq / rate;
        let cc = 0, ss = 0, cs = 0, yc = 0, ys = 0;
        for (let i = skip; i < end; i++) {
          const c = Math.cos(w * i), s = Math.sin(w * i), y = buf[i];
          cc += c * c; ss += s * s; cs += c * s; yc += y * c; ys += y * s;
        }
        const det = cc * ss - cs * cs;
        const a = (ss * yc - cs * ys) / det;
        const b = (cc * ys - cs * yc) / det;
        let sp = 0, ep = 0;
        for (let i = skip; i < end; i++) {
          const fit = a * Math.cos(w * i) + b * Math.sin(w * i);
          const e = buf[i] - fit;
          sp += fit * fit; ep += e * e;
        }
        const snr = 10 * Math.log10(sp / Math.max(ep, 1e-18));
        let maxSeamErr = 0;
        for (const idx of seams) {
          if (idx < skip || idx >= end) continue;
          const fit = a * Math.cos(w * idx) + b * Math.sin(w * idx);
          const err = Math.abs(buf[idx] - fit);
          if (err > maxSeamErr) maxSeamErr = err;
        }
        return { snr: +snr.toFixed(2), maxSeamErr: +maxSeamErr.toFixed(5), total };
      }

      // 1. Deterministic 47 s weak-WiFi arrival trace (744 x 60 ms packets + 12 hiccups + one 2.0 s stall).
      // Escalating single-packet hiccups (0.09..0.19 s) plus one 2.0 s stall model the
      // report §4 failure mode where the old 50 ms floor repeatedly inserts premature silence.
      const hicIdx = [40, 85, 130, 175, 220, 265, 310, 440, 490, 540, 590, 640];
      const STALL_PKT = 380, STALL_SEC = 2.0;
      const arrivals = [];
      let stallOffset = 0;
      for (let i = 0; i < 744; i++) {
        if (i === STALL_PKT) stallOffset += STALL_SEC;
        let a = i * 0.060 + stallOffset;
        const k = hicIdx.indexOf(i);
        if (k !== -1) a += 0.09 + k * 0.009;
        if (i > 0 && a < arrivals[i - 1]) a = arrivals[i - 1];
        arrivals.push(+a.toFixed(6));
      }

      // Old 50 ms floor policy simulation on identical arrival trace.
      let oldNext = 0, oldGaps = 0;
      for (const a of arrivals) {
        let s = Math.max(oldNext, a + 0.05);
        if (s > a + 1.0) s = a + 0.05;
        if (oldNext > 0 && s > oldNext + 1e-4) oldGaps++;
        oldNext = s + 0.060;
      }

      // Replay through real liveAudio._push at 48 kHz.
      const pkt = sinePcmBytes(480, 1000, 12000, 0);
      function replayJitter(cushionSec) {
        const savedCushion = liveAudio.CUSHION_SEC;
        try {
          liveAudio.CUSHION_SEC = cushionSec;
          const jCtx = attachLiveAudio(48000);
          jCtx.currentTime = 0;
          liveAudio._push(wavHeader());
          let leadSum = 0, leadCnt = 0, maxLead = 0;
          let newGaps = 0, prematureGaps = 0, prevEnd = 0;
          for (let i = 0; i < arrivals.length; i++) {
            const a = arrivals[i];
            jCtx.currentTime = a;
            const beforeLen = jCtx.sources.length;
            liveAudio._push(pkt);
            for (let k = beforeLen; k < jCtx.sources.length; k++) {
              const r = jCtx.sources[k];
              if (prevEnd > 0 && r.start > prevEnd + 1e-4) {
                newGaps++;
                if (prevEnd > a + liveAudio.MIN_LEAD_SEC + 1e-6) prematureGaps++;
              }
              prevEnd = r.end;
              const lead = r.end - a;
              leadSum += lead; leadCnt++;
              if (lead > maxLead) maxLead = lead;
            }
          }
          return {
            durationSec: arrivals[arrivals.length - 1],
            oldGaps,
            newGaps,
            prematureGaps,
            overlaps: countOverlaps(jCtx.sources),
            avgLead: +(leadSum / Math.max(1, leadCnt)).toFixed(4),
            maxLead: +maxLead.toFixed(4),
          };
        } finally {
          liveAudio.CUSHION_SEC = savedCushion;
        }
      }
      const jitter = replayJitter(liveAudio.CUSHION_SEC);
      jitter.gaps150 = replayJitter(0.15).newGaps;

      // 2a. Stall (2.0 s) + burst of 30 rapid 60 ms packets arriving over 15 ms.
      const bCtx = attachLiveAudio(48000);
      bCtx.currentTime = 0;
      liveAudio._push(wavHeader());
      for (let i = 0; i < 6; i++) { bCtx.currentTime = i * 0.06; liveAudio._push(pkt); }
      const tBurstStart = 0.36 + 2.0;
      for (let i = 0; i < 30; i++) {
        bCtx.currentTime = tBurstStart + i * 0.0005;
        liveAudio._push(pkt);
      }
      const bActive = bCtx.sources.filter(r => !r.stopCalled);
      const burstLag = bActive.length ? Math.max(...bActive.map(r => r.end)) - bCtx.currentTime : 0;
      const burst = {
        overlaps: countOverlaps(bCtx.sources),
        finalLag: +burstLag.toFixed(4),
        activeCount: bActive.length,
      };

      // 2b. Stall (2.0 s) + single coalesced 1.8 s (28,800-byte) read.
      const cCtx = attachLiveAudio(48000);
      cCtx.currentTime = 0;
      liveAudio._push(wavHeader());
      for (let i = 0; i < 6; i++) { cCtx.currentTime = i * 0.06; liveAudio._push(pkt); }
      cCtx.currentTime = 0.36 + 2.0;
      liveAudio._push(sinePcmBytes(14400, 1000, 12000, 0));
      const cActive = cCtx.sources.filter(r => !r.stopCalled);
      const coalLag = cActive.length ? Math.max(...cActive.map(r => r.end)) - cCtx.currentTime : 0;
      const coalesced = {
        overlaps: countOverlaps(cCtx.sources),
        finalLag: +coalLag.toFixed(4),
        activeCount: cActive.length,
      };

      // 2c. M1 regression: ~100 ms queued + single 300 ms coalesced read fits within 500 ms cap.
      const qCtx = attachLiveAudio(48000);
      qCtx.currentTime = 0;
      liveAudio._push(wavHeader());
      liveAudio._push(pkt);
      qCtx.currentTime = 0.18;
      liveAudio._push(sinePcmBytes(2400, 1000, 12000, 480));
      const qStopped = qCtx.sources.filter(r => r.stopCalled).length;
      let qGaps = 0, qPrevEnd = 0;
      for (const r of qCtx.sources) {
        if (qPrevEnd > 0 && r.start > qPrevEnd + 1e-4) qGaps++;
        qPrevEnd = r.end;
      }
      const qActive = qCtx.sources.filter(r => !r.stopCalled);
      const qLag = qActive.length ? Math.max(...qActive.map(r => r.end)) - qCtx.currentTime : 0;
      const queuedFit = {
        gaps: qGaps,
        stoppedCount: qStopped,
        overlaps: countOverlaps(qCtx.sources),
        finalLag: +qLag.toFixed(4),
        activeCount: qActive.length,
      };

      // 3. Continuous resampling at 48 kHz and 44.1 kHz across hostile splits.
      function runResampleTest(rate) {
        const rCtx = attachLiveAudio(rate);
        const hdr = wavHeader();
        const hdrSplits = [10, 17, 17];
        let hp = 0;
        rCtx.currentTime = 0;
        for (const sz of hdrSplits) {
          liveAudio._push(hdr.subarray(hp, hp + sz));
          hp += sz;
        }
        const total8k = 9600; // 1.2 s
        const pcm = sinePcmBytes(total8k, 3000, 30000, 0);
        const chunkSizes = [3, 15, 275, 960, 1601, 7, 421];
        const seams = [];
        let p = 0, ci = 0, carryBytes = 0, outCount = 0;
        let tNow = 0;
        while (p < pcm.length) {
          const sz = Math.min(chunkSizes[ci % chunkSizes.length], pcm.length - p);
          const ch = pcm.subarray(p, p + sz);
          p += sz; ci++;
          const prevSrcLen = rCtx.sources.length;
          // Advance clock by processed PCM duration so we test resampling without cap-drops.
          const totalBytes = ch.length + carryBytes;
          const fullSamples = Math.floor(totalBytes / 2);
          carryBytes = totalBytes % 2;
          tNow += fullSamples / 8000;
          rCtx.currentTime = tNow;
          liveAudio._push(ch);
          for (let k = prevSrcLen; k < rCtx.sources.length; k++) outCount += rCtx.sources[k].data.length;
          if (rCtx.sources.length > prevSrcLen) seams.push(outCount);
        }
        const overlaps = countOverlaps(rCtx.sources);
        const res = analyzeTone(rCtx, 3000, seams.slice(0, -1));
        const expected = Math.floor((total8k - 12 - 1) * rate / 8000) + 1;
        return { ...res, overlaps, expected, driftSamples: Math.abs(res.total - expected) };
      }

      const rs48 = runResampleTest(48000);
      const rs44 = runResampleTest(44100);
      liveAudio.stop();
      liveAudio.ctx = null;
      return { jitter, burst, coalesced, queuedFit, rs48, rs44, minLeadSec: liveAudio.MIN_LEAD_SEC };
    })()`);

    ok(
      `old 50 ms floor has >= 10 gaps on weak-WiFi trace (got ${sim.jitter.oldGaps})`,
      sim.jitter.oldGaps >= 10,
    );
    ok(
      `liveAudio cuts gaps to 1 with 0 premature gaps & beats 150 ms cushion (new=${sim.jitter.newGaps}, gaps150=${sim.jitter.gaps150}, premature=${sim.jitter.prematureGaps}, old=${sim.jitter.oldGaps})`,
      sim.minLeadSec === 0.005 &&
        sim.jitter.newGaps === 1 &&
        sim.jitter.prematureGaps === 0 &&
        sim.jitter.gaps150 > sim.jitter.newGaps,
    );
    ok(
      `weak-WiFi replay has 0 overlaps & bounded lead (overlaps=${sim.jitter.overlaps}, avg=${sim.jitter.avgLead}s, max=${sim.jitter.maxLead}s)`,
      sim.jitter.overlaps === 0 && sim.jitter.avgLead < 0.5 && sim.jitter.maxLead <= 0.501,
    );
    ok(
      `stall+burst catch-up has 0 overlaps & lag <= 0.501s (overlaps=${sim.burst.overlaps}, lag=${sim.burst.finalLag}s)`,
      sim.burst.overlaps === 0 && sim.burst.finalLag <= 0.501 && sim.burst.activeCount > 0,
    );
    ok(
      `stall+coalesced read has 0 overlaps & lag <= 0.501s (overlaps=${sim.coalesced.overlaps}, lag=${sim.coalesced.finalLag}s)`,
      sim.coalesced.overlaps === 0 && sim.coalesced.finalLag <= 0.501 && sim.coalesced.activeCount > 0,
    );
    ok(
      `queued 100 ms + 300 ms coalesced read plays continuously with 0 gaps/stops/overlaps (gaps=${sim.queuedFit.gaps}, stopped=${sim.queuedFit.stoppedCount}, overlaps=${sim.queuedFit.overlaps}, lag=${sim.queuedFit.finalLag}s)`,
      sim.queuedFit.gaps === 0 &&
        sim.queuedFit.stoppedCount === 0 &&
        sim.queuedFit.overlaps === 0 &&
        sim.queuedFit.finalLag <= 0.501 &&
        sim.queuedFit.activeCount > 0,
    );
    ok(
      `48 kHz hostile-split 3 kHz SNR >= 40 dB, seam < 0.01, drift <= 2 (snr=${sim.rs48.snr} dB, seam=${sim.rs48.maxSeamErr}, drift=${sim.rs48.driftSamples})`,
      sim.rs48.snr >= 40 && sim.rs48.maxSeamErr < 0.01 && sim.rs48.overlaps === 0 && sim.rs48.driftSamples <= 2,
    );
    ok(
      `44.1 kHz hostile-split 3 kHz SNR >= 40 dB, seam < 0.01, drift <= 2 (snr=${sim.rs44.snr} dB, seam=${sim.rs44.maxSeamErr}, drift=${sim.rs44.driftSamples})`,
      sim.rs44.snr >= 40 && sim.rs44.maxSeamErr < 0.01 && sim.rs44.overlaps === 0 && sim.rs44.driftSamples <= 2,
    );

    // Lifecycle invariants: 409 error handling & stopping on SD tab switch.
    await s.ctl({ fail: { 'audio-live': 409 }, clear: 1 });
    await s.click('#audio-toggle');
    ok(
      '409 on audio-live shows error and resets sound off',
      await s.until(
        `vis($('error')) && liveAudio.isOn() === false && $('audio-toggle').getAttribute('aria-pressed') === 'false'`,
      ),
    );
    await s.ctl({ fail: {}, audio_tone: 3000, clear: 1 });
    await s.ev(`(window.__rec.sources.length = 0, 1)`);
    await s.click('#audio-toggle');
    await s.until(`liveAudio.isOn() === true && window.__rec.sources.length > 0`);
    const sdStop = await s.ev(`(() => {
      const before = window.__rec.sources.filter(r => !r.stopCalled);
      q('[data-v=v-sd]').click();
      return {
        off: liveAudio.isOn() === false && $('audio-toggle').getAttribute('aria-pressed') === 'false',
        stoppedAll: before.length > 0 && before.every(r => r.stopCalled && r.stopArg === 0),
      };
    })()`);
    ok('switching to SD tab stops sound immediately', sdStop.off && sdStop.stoppedAll);
  },
  async talk(s, ok) {
    const reqs = async () => (await s.ctl()).log.filter((x) => x.p.endsWith('/talk'));
    const reqUntil = async (test, ms = 4000) => {
      for (const e = Date.now() + ms; Date.now() < e; await W(80)) if (test(await reqs())) return true;
      return false;
    };
    const quiet = async () => {
      await W(300);
      const a = (await reqs()).length;
      await W(700);
      return a == (await reqs()).length;
    };
    const spy = () =>
      s.ev(`(()=>{window.__tracks=[];const g=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        window.__gum=c=>g(c).then(m=>{__tracks.push(...m.getTracks());return m});
        navigator.mediaDevices.getUserMedia=c=>__gum(c);return 1})()`);
    const streaming = () => s.until(`cam.liveState==='streaming'&&!$('talk').disabled`, 8000);
    const ended = `__tracks.length>0&&__tracks.every(t=>t.readyState==='ended')`;
    const idle = `talk.state==='idle'&&$('talk-pill').hidden&&$('talk').getAttribute('aria-pressed')==='false'&&!$('talk').classList.contains('talking')`;
    const reset = async () => {
      await s.ctl({ clear: 1, talk_busy: 0, talk_drop: 0, talk_429: 0 });
      await s.ev(`(__tracks.length=0,clearError(),$('toast').hidden=true,$('toast').textContent='',1)`);
    };
    const press = async () => {
      const p = await s.box('#talk');
      await s.mouse('mousePressed', p);
      return () => s.mouse('mouseReleased', p);
    };
    const hold = async () => {
      await streaming();
      await reset();
      const up = await press();
      const sending = (await s.until(`talk.state==='talking'`)) && (await reqUntil((l) => l.length > 0));
      return { up, sending };
    };

    // Plain HTTP: the button explains itself instead of doing nothing.
    const insecure = await s.cmd('Page.addScriptToEvaluateOnNewDocument', {
      source: `Object.defineProperty(window,'isSecureContext',{get:()=>false,configurable:true})`,
    });
    await s.open();
    await s.until(`cam.liveState==='streaming'`);
    ok(
      'plain HTTP keeps the talk button visible and marked unavailable',
      await s.ev(
        `vis($('talk'))&&!$('talk').disabled&&$('talk').getAttribute('aria-disabled')==='true'&&/secure page/.test($('talk').getAttribute('aria-label'))&&$('talk').title===$('talk').getAttribute('aria-label')`,
      ),
    );
    await s.ctl({ clear: 1 });
    await s.click('#talk');
    ok(
      'plain HTTP click explains https and where the steps are',
      await s.until(`vis($('error'))&&/https/.test($('error').textContent)&&/docs\\/npm-cam-route\\.md/.test($('error').textContent)`),
    );
    ok('plain HTTP sends no audio', (await quiet()) && (await reqs()).length == 0);
    await s.cmd('Page.removeScriptToEvaluateOnNewDocument', { identifier: insecure.identifier });

    await s.open();
    await spy();
    await streaming();
    ok(
      'secure page offers hold to talk between sound and reload',
      await s.ev(
        `!$('talk').hasAttribute('aria-disabled')&&$('talk').title==='Hold to talk'&&$('talk').previousElementSibling.id==='audio-toggle'&&$('talk').nextElementSibling.id==='reload-live'`,
      ),
    );
    const talkType = await s.ev(
      `fetch('dev/ap-camera/talk?id=x',{method:'POST',headers:{'Content-Type':'text/plain'},body:'xx'}).then(r=>r.json().then(j=>({status:r.status,error:j.error})))`,
    );
    ok(
      'talk refuses other content types like the gateway',
      talkType.status === 415 && talkType.error === 'bad-content-type',
    );
    const talkEnd = await s.ev(
      `fetch('dev/ap-camera/talk?id=x&end=1',{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:''}).then(r=>r.json())`,
    );
    ok(
      'an empty end=1 with an id reports ended',
      talkEnd.sent === 0 && talkEnd.dropped === 0 && talkEnd.ended === true,
    );

    // Normal hold and release.
    let h = await hold();
    ok(
      'holding shows the button on and announces it',
      await s.ev(
        `$('talk').classList.contains('talking')&&$('talk').getAttribute('aria-pressed')==='true'&&/Talking/.test($('talk-sr').textContent)`,
      ),
    );
    ok('capture runs in an AudioWorklet', await s.ev(`talk.nodes.some((n)=>n instanceof AudioWorkletNode)`));
    ok('pill counts down', await s.until(`/^Talking · \\d+ s left$/.test($('talk-pill').textContent)`));
    const place = await s.ev(`(()=>{$('stall').textContent='Picture paused for 59 s. Waiting for the camera.';$('stall').hidden=false;
      const r=e=>e.getBoundingClientRect(),p=r($('talk-pill')),f=r(q('.frame')),
      hit=e=>{const b=r(e);return p.left<b.right&&p.right>b.left&&p.top<b.bottom&&p.bottom>b.top};
      const out={inside:p.left>=f.left&&p.right<=f.right&&p.top>=f.top&&p.bottom<=f.bottom,right:f.right-p.right,top:p.top-f.top,stall:hit($('stall')),pad:hit($('pad'))};
      $('stall').hidden=true;return out})()`);
    ok(
      `pill sits top right of the picture, clear of the stall note and pad ${JSON.stringify(place)}`,
      place.inside && place.right <= 10 && place.top <= 10 && !place.stall && !place.pad,
    );
    await s.shot('talking');
    await W(1200);
    await h.up();
    const released = await s.until(`${idle}&&${ended}`);
    ok('release turns the button off and ends every track', h.sending && released);
    const finished = await reqUntil((l) => l.some((x) => x.q.end == '1'));
    ok('release sends end=1', finished);
    let st = await s.ctl();
    const chunks = st.talk_chunks;
    ok(
      `audio arrives as even, non-silent PCM with one talk id (${chunks.length} chunks, ${st.talk_bytes} B)`,
      chunks.length >= 4 &&
        chunks.every((c) => c.bytes % 2 == 0 && c.id == chunks[0].id) &&
        chunks.slice(0, -1).every((c) => c.bytes == 3840) &&
        chunks.some((c) => c.peak > 500),
    );
    const span = chunks.at(-1).t - chunks[0].t;
    const rate = Math.round(((st.talk_bytes - 3840) / span) * 1000);
    ok(`audio is paced as 8 kHz s16le (about 16000 B/s, got ${rate})`, rate > 12000 && rate < 20000);
    ok('nothing is sent after release', await quiet());
    ok('release announces the stop', await s.ev(`/Stopped/.test($('talk-sr').textContent)&&!vis($('error'))`));

    // Talk volume: chosen in Settings, used from the next hold, kept on the device.
    const loudest = async () => {
      const t = await hold();
      await W(900);
      await t.up();
      await s.until(idle);
      return Math.max(...(await s.ctl()).talk_chunks.map((c) => c.peak));
    };
    const loud = await loudest();
    await s.ev(`($('cfg-toggle').click(),1)`);
    await s.until(`vis($('cfg-talkvol'))`);
    ok('talk volume starts at full', await s.ev(`$('cfg-talkvol').value==='1'&&talk.volume===1`));
    await s.shot('talk-volume');
    await s.ev(`($('cfg-talkvol').value='0.25',$('cfg-talkvol').dispatchEvent(new Event('change')),$('cfg-toggle').click(),1)`);
    const soft = await loudest();
    ok(`low talk volume sends a quarter of the level (${loud} to ${soft})`, soft > 100 && Math.abs(soft / loud - 0.25) < 0.05);
    await s.open();
    await spy();
    await streaming();
    ok('talk volume is remembered', await s.ev(`$('cfg-talkvol').value==='0.25'&&talk.volume===0.25`));
    await s.ev(`(localStorage.setItem('cam-talk-volume','loud'),1)`);
    await s.open();
    await spy();
    await streaming();
    ok('an unknown stored volume means full', await s.ev(`$('cfg-talkvol').value==='1'&&talk.volume===1`));
    await s.ev(`(localStorage.removeItem('cam-talk-volume'),1)`);

    // Taps and synthetic clicks only say how to use it.
    await reset();
    const tapUp = await press();
    await tapUp();
    ok('quick tap says to hold', await s.until(`vis($('toast'))&&$('toast').textContent==='Hold the button to talk'`));
    ok('quick tap sends nothing', (await quiet()) && (await reqs()).length == 0);
    await s.until(idle);
    await reset();
    await s.ev(`($('talk').click(),1)`);
    ok('synthetic click says to hold', await s.until(`$('toast').textContent==='Hold the button to talk'`, 1000));
    ok('synthetic click opens nothing', await s.ev(`__tracks.length===0&&talk.state==='idle'`));

    // Released while the permission prompt is still up.
    await reset();
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>new Promise(r=>window.__grant=r).then(()=>__gum(c)),1)`);
    let up = await press();
    await s.until(`$('talk-pill').textContent==='Opening microphone…'&&vis($('talk-pill'))`);
    await W(400);
    await up();
    ok('releasing while the microphone opens turns the button off', await s.ev(idle));
    await s.ev(`(__grant(),1)`);
    ok(
      'a late microphone is closed at once and says it is ready',
      await s.until(`${ended}&&$('toast').textContent==='Microphone ready. Hold to talk.'`),
    );
    ok('a late microphone sends nothing', (await quiet()) && (await reqs()).length == 0);
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>__gum(c),1)`);

    // Losing focus while the permission prompt is up also says it is ready.
    await reset();
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>new Promise(r=>window.__grant=r).then(()=>__gum(c)),1)`);
    up = await press();
    await s.until(`$('talk-pill').textContent==='Opening microphone…'&&vis($('talk-pill'))`);
    await s.ev(`(window.dispatchEvent(new Event('blur')),1)`);
    await W(1100);
    await s.ev(`(__grant(),1)`);
    ok(
      'a blur during opening still says the microphone is ready',
      await s.until(`${ended}&&$('toast').textContent==='Microphone ready. Hold to talk.'`),
    );
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>__gum(c),1)`);
    await up();

    // Refused microphone.
    await reset();
    await s.ev(`(navigator.mediaDevices.getUserMedia=()=>Promise.reject(new DOMException('no','NotAllowedError')),1)`);
    up = await press();
    ok('refused microphone says how to allow it', await s.until(`vis($('error'))&&/blocked/.test($('error').textContent)&&${idle}`));
    await up();
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>__gum(c),1)`);

    // Live sound is muted locally while talking, never stopped.
    await s.click('#audio-toggle');
    await s.until(`liveAudio.isOn()&&liveAudio.sources.length>0`);
    h = await hold();
    await W(400);
    ok(
      'live sound is muted while talking and stays on',
      await s.ev(`liveAudio.muted===true&&liveAudio.sources.length===0&&liveAudio.isOn()&&$('audio-toggle').getAttribute('aria-pressed')==='true'`),
    );
    await h.up();
    ok('sound stays muted just after release', await s.ev(`(await new Promise(r=>setTimeout(r,200)),liveAudio.muted===true)`));
    ok('sound returns after release', await s.until(`liveAudio.muted===false&&liveAudio.sources.length>0`, 2000));
    await s.click('#audio-toggle');

    // Every other way out ends the tracks and stops sending.
    const stopsOn = async (name, trigger, { restore, error, noEnd } = {}) => {
      h = await hold();
      await trigger();
      const stopped = await s.until(`${idle}&&${ended}`, 4000);
      ok(`${name} ends the tracks and stops sending`, h.sending && stopped && (await quiet()));
      if (error) ok(`${name} explains what happened`, await s.until(`vis($('error'))&&${error}.test($('error').textContent)`, 1000));
      if (noEnd) ok(`${name} sends no trailing end=1`, (await reqs()).every((x) => x.q.end != '1'));
      await h.up();
      if (restore) await s.ev(restore);
    };
    const run = (x) => () => s.ev(x);
    await stopsOn(
      'hiding the page',
      run(`(Object.defineProperty(document,'hidden',{get:()=>true,configurable:true}),document.dispatchEvent(new Event('visibilitychange')),1)`),
      { restore: `(delete document.hidden,document.dispatchEvent(new Event('visibilitychange')),1)` },
    );
    await stopsOn('window blur', run(`(window.dispatchEvent(new Event('blur')),1)`));
    await stopsOn('switching to Recordings', run(`(q('[data-v=v-rpi]').click(),1)`), {
      restore: `(q('[data-v=v-cam]').click(),1)`,
    });
    await stopsOn('starting a camera operation', run(`(window.__op=cam.beginOp('clip','Testing'),1)`), {
      restore: `(cam.endOp(__op),1)`,
    });
    await stopsOn('a live picture error', run(`($('live').dispatchEvent(new Event('error')),1)`));
    await stopsOn('pagehide', run(`(window.dispatchEvent(new Event('pagehide')),1)`), {
      restore: `(cam.parked=false,cam.syncAll(),1)`,
    });
    await stopsOn('409 no-live', () => s.ctl({ talk_busy: 0, fail: { '/talk': 409 } }), { error: `/needs live video/`, noEnd: true });
    await s.ctl({ fail: {} });
    await stopsOn('503 talk-busy', () => s.ctl({ talk_busy: 1 }), { error: `/Someone else is talking/`, noEnd: true });
    await stopsOn('429 too-long', () => s.ctl({ talk_429: 1 }), { error: `/Talk limit reached/`, noEnd: true });
    await stopsOn('a server error', () => s.ctl({ fail: { '/talk': 500 } }), { error: `/HTTP 500/` });
    await s.ctl({ fail: {} });
    await stopsOn('only dropped packets for a second', () => s.ctl({ talk_drop: 1 }), { error: `/camera is not receiving/` });
    await s.ctl({ talk_drop: 0 });
    // On a slow device the click can arrive well after the release.
    ok(
      'a late click after a press is not taken for a tap',
      await s.ev(
        `(async()=>{const b=$('talk'),fire=(t)=>b.dispatchEvent(new PointerEvent(t,{pointerId:77,bubbles:true,button:0}));$('toast').textContent='';fire('pointerdown');await new Promise(r=>setTimeout(r,350));fire('pointerup');await new Promise(r=>setTimeout(r,60));b.click();return $('toast').textContent!=='Hold the button to talk'})()`,
      ),
    );
    await W(600);
    await s.ev(`(talk.MAX_HOLD_MS=600,1)`);
    await stopsOn('the hold limit', async () => {});
    ok('the hold limit says to hold again', await s.ev(`$('toast').textContent==='Stopped after 30 s. Hold again to keep talking.'`));
    await s.ev(`(talk.MAX_HOLD_MS=30000,1)`);
    await stopsOn('losing the microphone', run(`(__tracks[0].dispatchEvent(new Event('ended')),1)`));

    // A prior hold's draining end=1 is cancelled if live goes while the next mic opens.
    await streaming();
    await reset();
    await s.ev(`(talk.upload=null,1)`);
    await s.ctl({ slow: { '/talk': 0.8 } });
    const up1 = await press();
    const draining = (await s.until(`talk.state==='talking'`)) && (await reqUntil((l) => l.length > 0));
    await up1();
    ok(
      'a slow release leaves end=1 draining',
      draining && (await reqUntil((l) => l.some((x) => x.q.end === '1'))),
    );
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>new Promise(()=>{}),1)`);
    const up2 = await press();
    await s.until(`talk.state==='opening'`);
    const cancelMs = await s.ev(
      `(async()=>{const d=talk.upload.done,t=performance.now();talk.stop('live-error');await d;return Math.round(performance.now()-t)})()`,
    );
    ok(`live stop during opening cancels the prior upload (${cancelMs} ms)`, cancelMs < 400);
    await up2();
    await s.ev(`(navigator.mediaDevices.getUserMedia=c=>__gum(c),1)`);
    await s.ctl({ slow: {} });
    await streaming();
    await reset();

    // Keyboard hold.
    const space = (type) =>
      s.cmd('Input.dispatchKeyEvent', {
        type,
        key: ' ',
        code: 'Space',
        windowsVirtualKeyCode: 32,
        ...(type == 'keyDown' ? { text: ' ' } : {}),
      });
    await s.ev(`($('talk').focus(),1)`);
    await space('keyDown');
    const keySending = await reqUntil((l) => l.length > 0);
    await space('keyUp');
    ok('holding Space talks and releasing it stops', keySending && (await s.until(`${idle}&&${ended}`)));
    ok('keyboard release sends end=1 and no toast', (await reqUntil((l) => l.some((x) => x.q.end == '1'))) && (await s.ev(`!vis($('toast'))`)));

    // Without AudioWorklet the older capture node does the same job.
    await s.ev(`(Object.defineProperty(AudioContext.prototype,'audioWorklet',{get:()=>undefined,configurable:true}),1)`);
    h = await hold();
    const older = await s.ev(`talk.nodes.some((n)=>n instanceof ScriptProcessorNode)`);
    await W(600);
    await h.up();
    st = await s.ctl();
    ok(
      `fallback capture sends audio without AudioWorklet (${st.talk_bytes} B)`,
      h.sending && older && st.talk_chunks.some((c) => c.peak > 500),
    );
    await s.ev(`(delete AudioContext.prototype.audioWorklet,1)`);

    // The downsampler keeps length and shape across uneven blocks.
    for (const inRate of [48000, 44100]) {
      const r = await s.ev(`(()=>{const out=[],push=talkDownsampler(${inRate},8000,160,b=>out.push(...b));
        const x=new Float32Array(${inRate});for(let i=0;i<x.length;i++)x[i]=.5*Math.sin(2*Math.PI*440*i/${inRate});
        for(let i=0,n=0;i<x.length;n++){const k=[128,4096,1,333][n%4];push(x.subarray(i,i+k));i+=k}
        let worst=0;out.forEach((v,i)=>{worst=Math.max(worst,Math.abs(v/32768-.5*Math.sin(2*Math.PI*440*i/8000)))});
        return {n:out.length,worst}})()`);
      ok(`${inRate} Hz downsamples to 8 kHz (n=${r.n}, worst=${r.worst.toFixed(4)})`, r.n >= 7840 && r.n <= 8000 && r.worst < 0.01);
    }

    // The toolbar still fits with the new button.
    for (const [w, ht, mobile] of [
      [721, 800, false],
      [390, 844, true],
    ]) {
      await s.cmd('Emulation.setDeviceMetricsOverride', { width: w, height: ht, deviceScaleFactor: 1, mobile });
      if (!mobile) await s.ev(`($('settings').hidden&&$('cfg-toggle').click(),1)`);
      else await s.ev(`($('settings').hidden||$('settings-close').click(),1)`);
      await W(200);
      const fit = await s.ev(`(()=>{const t=q('.tools'),r=e=>e.getBoundingClientRect(),limit=${mobile}?innerWidth:r($('settings')).left;
        const b=qa('.tools .btn').map(r);return {inner:innerWidth,limit,right:Math.max(...b.map(x=>x.right)),left:Math.min(...b.map(x=>x.left)),
        scroll:t.scrollWidth,client:t.clientWidth,doc:document.documentElement.scrollWidth,stageLeft:r(q('.stage')).left}})()`);
      ok(
        `toolbar fits at ${w}px${mobile ? '' : ' with Settings open'} ${JSON.stringify(fit)}`,
        fit.inner == w && fit.right <= fit.limit && fit.left >= fit.stageLeft && fit.scroll <= fit.client && fit.doc <= w,
      );
      await s.shot('talk-' + w);
    }
  },
};
const names = Object.keys(G).filter((k) => !only || only.split(',').includes(k));
let q = [...names];
await Promise.all(
  [0, 1, 2, 3].map(async () => {
    for (let j; (j = q.shift());) {
      const n = j,
        out = [],
        ph = n.startsWith('phone');
      let s;
      try {
        s = await session(ph ? 390 : 1280, ph ? 844 : 800, ph);
        await G[n](s, (m, v) => {
          v ? good++ : bad++;
          out.push((v ? '  ok   ' : '  FAIL ') + m);
        });
        for (const [m, l] of [
          ['no script errors', s.errs],
          ['no outside requests', s.ext],
        ]) {
          l.length ? bad++ : good++;
          out.push((l.length ? '  FAIL ' : '  ok   ') + m + ' ' + l.slice(0, 3).join(' | '));
        }
      } catch (e) {
        bad++;
        out.push('  FAIL crashed: ' + e.message);
      } finally {
        s?.kill();
      }
      console.log(n + '\n' + out.join('\n'));
    }
  }),
);
console.log(`\n${good} ok, ${bad} failed`);
await W(1500);
process.exit(bad ? 1 : 0);
