import fs from 'node:fs'
import { plumeTheme } from 'vuepress-theme-plume'
import { defineUserConfig } from 'vuepress'
import { viteBundler } from '@vuepress/bundler-vite'

export default defineUserConfig({
  lang: 'zh-CN',

  title: '小明同学',
  description: '小明同学智能语音助手 - 服务端 · 客户端 · 硬件',

  theme: plumeTheme({
    // 关闭自动 frontmatter 写入：新版默认会给每个 md 注入
    // permalink（随机串）、createTime、title，会改变现有 URL 并污染源文件
    autoFrontmatter: false,

    navbar: [
      { text: '首页', link: '/' },
      { text: '用户文档', link: '/guide/intro' },
      { text: '开发者文档', link: '/dev/api' },
      { text: '插件开发', link: '/plugin/plugin-dev' },
      { text: 'Lua 开发', link: '/lua/lua-support' },
    ],
    sidebar: {
      '/guide/': [
        {
          text: '项目',
          collapsed: false,
          items: [
            { text: '项目简介', link: '/guide/intro' },
            { text: '全功能总览', link: '/guide/features' },
          ],
        },
        {
          text: '客户端',
          collapsed: false,
          items: [
            { text: '默认接线', link: '/guide/client/wiring' },
            { text: '烧录固件', link: '/guide/client/flash' },
          ],
        },
        {
          text: '服务端',
          collapsed: false,
          items: [
            { text: '快速开始', link: '/guide/server/get-started' },
            { text: '最小配置', link: '/guide/server/config' },
          ],
        },
        {
          text: 'App 操作',
          collapsed: false,
          items: [
            { text: '操作指南', link: '/guide/app/guide' },
            { text: '自动化规则', link: '/guide/app/automation' },
          ],
        },
      ],
      '/dev/': [
        {
          text: '客户端 · IDF',
          collapsed: false,
          items: [
            { text: 'IDF 客户端简介', link: '/dev/client/idf-intro' },
            { text: '编译固件', link: '/dev/client/idf-compile' },
            { text: 'menuconfig 配置说明', link: '/dev/client/idf-menuconfig' },
            { text: '固件指令参考', link: '/dev/client/idf-commands' },
            { text: '切换开发板', link: '/dev/client/idf-board-switch' },
            { text: '适配自己的开发板', link: '/dev/client/idf-board-adaptation' },
            { text: 'ES8311 开发指南', link: '/dev/client/idf-es8311' },
          ],
        },
        {
          text: '服务端',
          collapsed: false,
          items: [
            { text: '简介', link: '/dev/server/intro' },
            { text: '配置文档', link: '/dev/server/config' },
            { text: '会话引擎与状态机', link: '/dev/server/session-engine' },
            { text: 'Pipeline 流式处理', link: '/dev/server/pipeline' },
            { text: '记忆系统', link: '/dev/server/memory-system' },
            { text: '本领库（技能系统）', link: '/dev/server/skill-system' },
            { text: '数据库设计', link: '/dev/server/database' },
            { text: 'WebSocket 通信', link: '/dev/server/ws' },
            { text: '音乐播放协议', link: '/dev/music' },
            { text: '服务端编程接口', link: '/dev/server/sdk' },
            { text: '权限体系（角色与 API 分级）', link: '/dev/server/permissions' },
            { text: 'MCP 工具集成', link: '/dev/server/mcp' },
            { text: '扩展 ASR/LLM/TTS', link: '/dev/server/extend' },
            { text: 'API 文档', link: '/dev/api' },
          ],
        },
      ],
      '/plugin/': [
        {
          text: '入门',
          collapsed: false,
          items: [
            { text: '插件开发教程', link: '/plugin/plugin-dev' },
            { text: '编写第一个插件', link: '/plugin/writing-first-plugin' },
            { text: '插件示例合集（可直接测试）', link: '/plugin/plugin-examples' },
          ],
        },
        {
          text: '功能进阶',
          collapsed: false,
          items: [
            { text: '插件 UI 开发', link: '/plugin/plugin-ui' },
            { text: '生命周期与事件', link: '/plugin/lifecycle-events' },
          ],
        },
        {
          text: '语音服务插件',
          collapsed: false,
          items: [
            { text: 'ASR 插件教程', link: '/plugin/asr-plugin' },
            { text: 'TTS 插件教程', link: '/plugin/tts-plugin' },
            { text: 'LLM 插件教程', link: '/plugin/llm-plugin' },
          ],
        },
        {
          text: 'SDK 参考',
          collapsed: false,
          items: [
            { text: '公共工具库（Plugin SDK）', link: '/plugin/plugin-sdk' },
            { text: '插件沙箱机制', link: '/plugin/sandbox' },
          ],
        },
      ],
      '/lua/': [
        {
          text: '设备端 Lua',
          collapsed: false,
          items: [
            { text: 'Lua 能力总览', link: '/lua/lua-support' },
            { text: '设备能力调用（device 模块）', link: '/lua/lua-device' },
            { text: 'Lua 示例合集（可直接测试）', link: '/lua/lua-examples' },
            { text: '模块 API 参考', link: '/lua/lua-capabilities' },
          ],
        },
      ],
    },
  }),

  bundler: viteBundler({
    vuePluginOptions: {
      script: {
        fs: {
          fileExists: (file) => fs.existsSync(file),
          readFile: (file) => fs.readFileSync(file, 'utf-8'),
        },
      },
    },
  }),
})
