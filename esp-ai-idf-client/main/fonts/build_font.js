/**
 * 用 lv_font_conv 的内部 API 生成 LVGL 字体。
 *
 * 不直接走 CLI，是因为 GB2312 6763 字 + 符号会超过 Windows 命令行长度限制。
 * 用法：node build_font.js <symbols.txt> <output.c>
 * 依赖：npm i -g lv_font_conv（通过 NODE_PATH 找到全局包）
 */
'use strict';

const fs = require('fs');
const path = require('path');

const convert = require('lv_font_conv/lib/convert');

(async () => {
  const [symbolsFile, outFile] = process.argv.slice(2);
  if (!symbolsFile || !outFile) {
    console.error('usage: node build_font.js <symbols.txt> <output.c>');
    process.exit(2);
  }

  const fontPath = path.join(__dirname, 'AlibabaPuHuiTi-3-55-Regular.ttf');
  const symbols = fs.readFileSync(symbolsFile, 'utf8');

  const args = {
    font: [{
      source_path: fontPath,
      source_bin: fs.readFileSync(fontPath),
      ranges: [{ symbols }],
    }],
    size: 16,
    bpp: 4,
    no_kerning: true,
    format: 'lvgl',
    output: outFile,
    lv_include: 'lvgl.h',
    opts_string: '',
  };

  const files = await convert(args);
  for (const [name, data] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(name), { recursive: true });
    fs.writeFileSync(name, data);
    console.log(`written: ${name} (${(data.length / 1024 / 1024).toFixed(2)} MB)`);
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
