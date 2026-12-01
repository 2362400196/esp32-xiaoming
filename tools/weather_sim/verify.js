// 校验：预览台里那套 JS 公式 与 服务端 sky_model.py 算出来的是否逐点一致。
// 任何一边改了公式/关键帧而忘了同步，这里会立刻报出来。
//   node tools/weather_sim/verify.js
//
// 走 /sdk/weather/sim/timeline 拿整条时间轴（一次请求 49 个点），
// 避免逐小时请求撞服务端限流（429 Too many requests）。
const fs = require('fs');
const path = require('path');

const TPL = path.join(__dirname, 'studio.template.html');
const BASE = 'http://127.0.0.1:8088/sdk/weather/sim';
const DATE = '2026-11-29';

function loadModel() {
  const html = fs.readFileSync(TPL, 'utf8');
  const start = html.indexOf('const SKY_XE');
  const end = html.indexOf('/* ── 资源');
  if (start < 0 || end < 0) throw new Error('没截到公式区段（模板结构变了？）');
  const factory = new Function(html.slice(start, end) + '\nreturn {skyCalc, dayLength, doyOf};');
  return factory();
}

(async () => {
  const m = loadModel();
  let bad = 0, checked = 0;
  const rows = [];
  const note = (s) => { if (rows.length < 24) rows.push(s); };

  for (const icon of ['sun', 'moon', 'rain', 'snow', 'fog', 'sun_cloud']) {
    const url = `${BASE}/timeline?step=0.5&date=${DATE}&icon=${icon}`;
    const resp = await fetch(url);
    const body = await resp.json();
    if (!body.points) {
      console.log(`✗ ${url} → HTTP ${resp.status} ${JSON.stringify(body).slice(0, 160)}`);
      process.exit(1);
    }

    for (const p of body.points) {
      const h = p.hour;
      const js = m.skyCalc(h, 333, icon);
      const pairs = [
        ['sky_color', js.sky.color, p.sky_color],
        ['sky_opa', js.sky.opa, p.sky_opa],
        ['sun.x', js.sun.up ? js.sun.x : null, p.sun ? p.sun.x : null],
        ['sun.y', js.sun.up ? js.sun.y : null, p.sun ? p.sun.y : null],
        ['moon.x', js.moon.up ? js.moon.x : null, p.moon ? p.moon.x : null],
        ['moon.y', js.moon.up ? js.moon.y : null, p.moon ? p.moon.y : null],
      ];
      checked += pairs.length;
      for (const [name, a, b] of pairs) {
        if (String(a) !== String(b)) { bad++; note(`${icon} h=${h} ${name}: JS=${a} PY=${b}`); }
      }
    }
  }

  // 遮罩浓度（tint.opa）不进 timeline，单独抽 3 个时刻核对
  for (const [h, icon] of [[12, 'rain'], [21, 'storm'], [18.5, 'fog']]) {
    const js = m.skyCalc(h, 333, icon);
    const body = await (await fetch(`${BASE}?hour=${h}&icon=${icon}&date=${DATE}`)).json();
    const py = body.sky.tint.opa;
    checked++;
    if (js.tint.opa !== py) { bad++; note(`${icon} h=${h} tint.opa: JS=${js.tint.opa} PY=${py}`); }
  }

  if (bad) {
    console.log(`✗ ${bad} / ${checked} 项不一致：`);
    rows.forEach(r => console.log('  ' + r));
    process.exit(1);
  }
  console.log(`✓ ${checked} 项逐点一致（6 种天气 × 49 个时刻 + 3 处遮罩浓度）`);
})();
