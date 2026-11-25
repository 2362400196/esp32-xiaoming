// 用 lv_font_conv 库生成 22px 常用字集中文字体（阅读用大字体）
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

const js = "C:/nvm4w/nodejs/node_modules/lv_font_conv/lv_font_conv.js";
const src = fs.readFileSync("C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/fonts/gen_font_c.sh", "utf8");
const m = src.match(/--symbols\s+"((?:[^"\\]|\\.)*)"/);
if (!m) throw new Error("symbols not found");
const symbols = m[1].replace(/\\"/g, '"').replace(/[\r\n]+$/, "");
console.log("symbols len =", symbols.length);

const args = [
  js,
  "--font", "C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/fonts/AlibabaPuHuiTi-3-55-Regular.ttf",
  "--size", "22",
  "--bpp", "4",
  "--format", "lvgl",
  "--lv-include", "lvgl.h",
  "--no-kerning",
  "--lv-fallback", "font_puhui_16_4",
  "--symbols", symbols,
  "-o", "C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/fonts/font_puhui_22_4.c",
];
execFileSync("node", args, { maxBuffer: 64 * 1024 * 1024 });
console.log("written font_puhui_22_4.c",
  fs.statSync("C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/fonts/font_puhui_22_4.c").size, "bytes");
