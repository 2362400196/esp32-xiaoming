---
home: true
config:
  - type: doc-hero
    full: true
    hero:
      name: 小明同学
      text: 服务端 · 客户端 · App · 硬件
      tagline: 一站式 AI 语音解决方案
      image:
        src: /images/hero/esp32-diagram.png
        alt: ESP32 外设连接示意
      actions:
        - theme: brand
          text: 快速开始
          link: /guide/server/get-started
          icon: material-symbols:rocket-launch
        - theme: alt
          text: 全功能总览
          link: /guide/features
          suffixIcon: material-symbols:grid-view
        - theme: alt
          text: 项目简介
          link: /guide/intro
          suffixIcon: material-symbols:info-outline
  - type: features
    title: 五大组件
    description: 覆盖语音交互全链路
    features:
      - title: 服务端
        icon: 🖥️
        details: FastAPI + asyncio 语音后端，ASR → LLM → TTS 全链路流式处理
        link: /guide/server/get-started
        linkText: 了解详情 →
      - title: 客户端
        icon: 📟
        details: ESP32-S3/C3 ESP-IDF 固件，I2S 音频、TFT 彩屏、EEUI 动效引擎
        link: /guide/client/flash
        linkText: 了解详情 →
      - title: App
        icon: 📱
        details: uni-app 跨平台移动控制端，BLE 配网、设备管理、语音控制
      - title: Web 控制台
        icon: 🗔
        details: Vue 3 管理后台，设备/好友/表情/本领/插件市场/固件与计费
      - title: 硬件
        icon: 🔧
        details: ESP32-S3/S3 面包板/AI-VOX3/C3 多板型，屏幕与编解码可配
        link: /guide/client/wiring
        linkText: 了解详情 →
  - type: features
    title: 核心特性
    description: 为什么选择 小明同学
    features:
      - title: 全链路流式
        icon: ⚡
        details: ASR → LLM → TTS 流式处理，端到端低延迟，支持实时打断
      - title: 多厂商支持
        icon: 🏭
        details: 火山引擎/腾讯云/阿里云/讯飞 ASR，火山引擎 TTS，DeepSeek/GPT 等 LLM
      - title: 插件生态
        icon: 🔌
        details: manifest + @tool 插件体系，17 个内置插件 82 个工具，另有 MCP 与 Lua 扩展
      - title: 多设备管理
        icon: 👥
        details: 每设备独立 LLM Key、音色、系统提示词、插件与 MCP 配置
      - title: 设备互打
        icon: ☎️
        details: 好友对讲、双向音频中继、家庭留言板，两台设备直接通话
      - title: 一键配网
        icon: 📶
        details: BLE + AP 双模式配网，App 端一键配置
pageLayout: home
title: Home
---
