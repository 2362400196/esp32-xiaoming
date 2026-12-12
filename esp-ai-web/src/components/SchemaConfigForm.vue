<template>
  <div class="schema-form">
    <div v-for="f in fields" :key="f.key" class="block">
      <!-- 开关 -->
      <div v-if="f.type === 'toggle'" class="toggle-row">
        <div class="toggle-label">
          <p class="toggle-title">{{ f.label }}</p>
          <p v-if="f.help" class="toggle-sub">{{ f.help }}</p>
        </div>
        <button class="ios-toggle" :class="{ on: !!val(f) }" @click="set(f.key, !val(f))">
          <span class="knob"></span>
        </button>
      </div>

      <!-- 其余类型 -->
      <template v-else>
        <p class="block-label">
          {{ f.label }}
          <span v-if="f.required" class="req">*</span>
        </p>

        <select v-if="f.type === 'select'" class="input"
          :value="val(f)" @change="set(f.key, $event.target.value)">
          <option v-for="o in (f.options || [])" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>

        <textarea v-else-if="f.type === 'textarea'" class="input schema-textarea"
          :placeholder="f.placeholder || ''" :value="val(f)"
          @input="set(f.key, $event.target.value)"></textarea>

        <input v-else-if="f.type === 'number'" class="input" type="number"
          :min="f.min" :max="f.max" :step="f.step ?? 1"
          :placeholder="f.placeholder || ''" :value="val(f)"
          @input="set(f.key, $event.target.value === '' ? null : Number($event.target.value))" />

        <div v-else-if="f.type === 'password'" class="input-wrap">
          <input class="input input-inner" :type="revealed[f.key] ? 'text' : 'password'"
            :placeholder="f.placeholder || ''" :value="val(f)"
            @input="set(f.key, $event.target.value)" />
          <button class="eye-btn" type="button" @click="revealed[f.key] = !revealed[f.key]">
            <span class="eye-icon" :class="{ off: !revealed[f.key] }">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />
              </svg>
            </span>
          </button>
        </div>

        <input v-else class="input" type="text"
          :placeholder="f.placeholder || ''" :value="val(f)"
          @input="set(f.key, $event.target.value)" />

        <p v-if="f.help" class="form-tip">{{ f.help }}</p>
      </template>
    </div>
  </div>
</template>

<script setup>
/**
 * 按插件声明的 config_schema 渲染配置表单。
 *
 * 字段格式见后端 src/use_cases/provider_schemas.py 文件头：
 * {key, label, type, placeholder, help, secret, required, default, options, min, max, step}
 *
 * 组件本身不认识任何具体 provider —— 插件声明什么就渲染什么，
 * 这样新插件（腾讯/千问/讯飞…）做出来后不用改前端。
 */
import { reactive } from 'vue'

const props = defineProps({
  fields: { type: Array, default: () => [] },
  modelValue: { type: Object, default: () => ({}) },
})
const emit = defineEmits(['update:modelValue'])

const revealed = reactive({})

function val(f) {
  const v = props.modelValue?.[f.key]
  if (v === undefined || v === null || v === '') return f.default ?? ''
  return v
}

function set(key, value) {
  emit('update:modelValue', { ...(props.modelValue || {}), [key]: value })
}
</script>

<style scoped>
.block { margin-bottom: 14px; }
.block-label { font-size: 12px; font-weight: 700; color: var(--text-sub); margin-bottom: 8px; display: flex; align-items: center; gap: 4px; }
.req { color: #ef4444; font-weight: 700; }
.input { width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 13px; color: var(--text-main);
  background: var(--glass-bg-strong); border: 1px solid var(--glass-border); border-radius: 10px; outline: none;
  transition: border-color 0.2s var(--ease); font-family: inherit; }
.input:focus { border-color: var(--mint); }
.schema-textarea { min-height: 80px; resize: vertical; }
.input-wrap { position: relative; }
.input-inner { padding-right: 38px; }
.eye-btn { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); border: none; background: transparent;
  cursor: pointer; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center;
  color: var(--text-dim); border-radius: 6px; }
.eye-btn:hover { color: var(--text-main); }
.eye-icon.off { opacity: 0.45; }
.form-tip { font-size: 11px; color: var(--text-dim); margin-top: 6px; line-height: 1.5; }
.toggle-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.toggle-title { font-size: 13px; font-weight: 600; color: var(--text-main); }
.toggle-sub { font-size: 11px; color: var(--text-dim); margin-top: 2px; }
.ios-toggle { width: 46px; height: 26px; border-radius: 999px; border: 1px solid var(--glass-border);
  background: var(--glass-bg-strong); position: relative; cursor: pointer; transition: all 0.22s var(--ease);
  flex-shrink: 0; padding: 0; }
.ios-toggle.on { background: var(--mint); border-color: var(--mint); }
.knob { position: absolute; top: 2px; left: 2px; width: 20px; height: 20px; border-radius: 50%;
  background: #fff; transition: transform 0.22s var(--ease); display: block; }
.ios-toggle.on .knob { transform: translateX(20px); }
</style>
