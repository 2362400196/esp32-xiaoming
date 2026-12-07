import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发/预览服务器到后端的代理。
// 静态图片目录（壁纸）必须单独列出来：CSS background-image 是浏览器直接发的请求，
// 不会走 /api，没代理就会落到 Vite 自己身上返回 index.html，
// 浏览器当图片解码失败 → 界面一片空白（图其实已经传上去了）。
const API_TARGET = 'http://192.168.31.176:8088'

const proxy = {
  '/api': { target: API_TARGET, changeOrigin: true, timeout: 60000 },
  '/admin-wallpapers': { target: API_TARGET, changeOrigin: true },
  '/ui-wallpapers': { target: API_TARGET, changeOrigin: true },
  '/emos': { target: API_TARGET, changeOrigin: true },
  '/health': { target: API_TARGET, changeOrigin: true },
  '/ws': { target: 'ws://192.168.31.176:8088', ws: true, changeOrigin: true }
}

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy
  },
  // vite preview 也要能取到后端图片，否则打包后本地预览同样是空白
  preview: {
    port: 4173,
    proxy
  }
})
