# -*- coding: utf-8 -*-
import io, sys

P = r"C:/Users/23624/Desktop/esp32-xiaoming/tools/weather_sim/studio.template.html"
src = io.open(P, encoding="utf-8").read()
n = 0

def sub(old, new, tag):
    global src, n
    if old not in src:
        print("FAIL [" + tag + "]")
        sys.exit(1)
    src = src.replace(old, new, 1)
    n += 1
    print("  ok " + tag)

sub(
"""function textShadowed(ctx, s, x, y){
  ctx.fillStyle = C_SHADOW;
  ctx.fillText(s, x+1, y+1);
  ctx.fillStyle = C_TEXT;
  ctx.fillText(s, x, y);
}""",
"""function textShadowed(ctx, s, x, y, main, sh){
  ctx.fillStyle = sh || C_SHADOW;
  ctx.fillText(s, x+1, y+1);
  ctx.fillStyle = main || C_TEXT;
  ctx.fillText(s, x, y);
}

/* 浅底配色：与固件 C_TEXT_LT / C_TEXT_LT2 同值 */
const C_TEXT_LT = '#16212D', C_TEXT_LT2 = '#33424F';

function lumOf(c){
  const r = (c>>16)&255, g = (c>>8)&255, b = c&255;
  return (r*299 + g*587 + b*114) / 1000;
}

/* 与固件 bg_is_light() 同一套估法：底图 130 -> 天光 -> 天气遮罩，阈值 145。
   雾 166、雪 162 越过线；阴 135、晴 130 不到线，仍走白字。 */
function bgIsLight(sk){
  let bg = 130;
  const as = sk.sky.opa / 255;
  bg = bg*(1-as) + lumOf(sk.sky.color)*as;
  const at = sk.tint.opa / 255;
  bg = bg*(1-at) + lumOf(sk.tint.color)*at;
  return bg >= 145;
}""", "阴影函数+亮度判定")

sub(
"""  if (withText){
    ctx.textBaseline = 'top';
    ctx.textAlign = 'left';

    ctx.font = `16px ${FONT_UI}`;
    textShadowed(ctx, '西安', 14, 10);""",
"""  if (withText){
    ctx.textBaseline = 'top';
    ctx.textAlign = 'left';

    /* 奶白背景（雾/雪）上白字糊成一片，整页翻成深字 + 白描边 */
    const lightBg = bgIsLight(sk);
    const cMain = lightBg ? C_TEXT_LT  : C_TEXT;
    const cDim  = lightBg ? C_TEXT_LT2 : C_DIM;
    const cSh   = lightBg ? 'rgba(255,255,255,.43)' : C_SHADOW;

    ctx.font = `16px ${FONT_UI}`;
    textShadowed(ctx, '西安', 14, 10, cMain, cSh);""", "颜色变量")

sub("    textShadowed(ctx, fmtClock(hour), 226, 10);",
    "    textShadowed(ctx, fmtClock(hour), 226, 10, cMain, cSh);", "时间")
sub("    textShadowed(ctx, t + '\u00b0', 12, 22);",
    "    textShadowed(ctx, t + '\u00b0', 12, 22, cMain, cSh);", "大温度")

sub(
"""    ctx.fillStyle = C_DIM;
    ctx.fillText('体感 ' + (t-2) + '°', 15, 93);""",
"""    ctx.fillStyle = cDim;
    ctx.fillText('体感 ' + (t-2) + '°', 15, 93);""", "体感")

sub(
"""      ctx.fillStyle = 'rgba(255,255,255,.45)';
      ctx.fillRect(cols[i]-8, 118, 1, 32);
      ctx.fillStyle = C_DIM;
      ctx.fillText(titles[i], cols[i]+30, 116);
      textShadowed(ctx, vals[i], cols[i]+30, 136);""",
"""      ctx.fillStyle = lightBg ? 'rgba(22,33,45,.38)' : 'rgba(255,255,255,.45)';
      ctx.fillRect(cols[i]-8, 118, 1, 32);
      ctx.fillStyle = cDim;
      ctx.fillText(titles[i], cols[i]+30, 116);
      textShadowed(ctx, vals[i], cols[i]+30, 136, cMain, cSh);""", "三列")

sub(
"""    /* 雾天背景是一片奶白，白卡片会化掉 —— 转深色玻璃，白字才立得住 */
    const darkCard = icon === 'fog';
    for (let i=0;i<3;i++){
      ctx.beginPath(); ctx.roundRect(cardX[i], 182, 68, 52, 12);
      ctx.fillStyle = darkCard ? hex2css(0x2A3742, 76/255) : hex2css(0xFFFDF4, 56/255);
      ctx.fill();
      ctx.strokeStyle = darkCard ? 'rgba(255,255,255,.22)' : 'rgba(255,255,255,.28)';
      ctx.lineWidth = 1; ctx.stroke();
      ctx.fillStyle = C_DIM;
      ctx.fillText(labels[i], cardX[i]+34, 189);
      const ct = Math.round(15 + 7*Math.cos(2*Math.PI*(ch[i]-14.5)/24));
      textShadowed(ctx, ct + '° 晴', cardX[i]+34, 209);
    }""",
"""    /* 卡片一律奶白底 + 深字：白卡片配白字在雾天等于什么都没写。
       浅底时把不透明度提上去，否则奶白叠奶白连卡边都看不出来。 */
    for (let i=0;i<3;i++){
      ctx.beginPath(); ctx.roundRect(cardX[i], 182, 68, 52, 12);
      ctx.fillStyle = hex2css(0xFFFDF4, (lightBg ? 150 : 96)/255);
      ctx.fill();
      ctx.strokeStyle = lightBg ? 'rgba(22,33,45,.16)' : 'rgba(255,255,255,.28)';
      ctx.lineWidth = 1; ctx.stroke();
      ctx.fillStyle = C_TEXT_LT2;
      ctx.fillText(labels[i], cardX[i]+34, 189);
      const ct = Math.round(15 + 7*Math.cos(2*Math.PI*(ch[i]-14.5)/24));
      ctx.fillStyle = C_TEXT_LT;
      ctx.fillText(ct + '° 晴', cardX[i]+34, 209);
    }""", "卡片")

io.open(P, "w", encoding="utf-8", newline="").write(src)
print("OK: %d 处" % n)
