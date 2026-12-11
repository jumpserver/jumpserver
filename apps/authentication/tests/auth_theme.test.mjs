import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import vm from 'node:vm'

const themeScript = readFileSync(new URL('../../static/js/auth-theme.js', import.meta.url), 'utf8')

function createElement(attrs = {}) {
  const listeners = new Map()
  const classes = new Set()
  const attributes = { ...attrs }
  const style = {}
  const element = {
    attributes,
    style,
    textContent: attrs['data-theme-label'] || '',
    focused: false,
    children: [],
    classList: {
      add(name) { classes.add(name) },
      remove(name) { classes.delete(name) },
      contains(name) { return classes.has(name) },
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) {
            classes.delete(name)
            return false
          }
          classes.add(name)
          return true
        }
        if (force) {
          classes.add(name)
          return true
        }
        classes.delete(name)
        return false
      }
    },
    setAttribute(key, value) { attributes[key] = String(value) },
    getAttribute(key) { return Object.prototype.hasOwnProperty.call(attributes, key) ? attributes[key] : null },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, [])
      listeners.get(type).push(fn)
    },
    dispatch(type, evt = {}) {
      const event = {
        preventDefault() {},
        stopPropagation() {},
        target: element,
        ...evt
      }
      for (const fn of listeners.get(type) || []) {
        fn.call(element, event)
      }
    },
    focus() { this.focused = true },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null
    },
    querySelectorAll(selector) {
      if (selector === '[data-theme-toggle]') return this.children.filter(c => c.getAttribute('data-theme-toggle') !== null)
      if (selector === '[data-theme-option]') return this.children.filter(c => c.getAttribute('data-theme-option') !== null)
      return []
    },
    closest(selector) {
      if (selector === '[data-theme-switcher]' && attributes['data-theme-switcher'] !== undefined) {
        return element
      }
      return null
    }
  }
  return element
}

function createEnvironment({ prefersDark = false, stored = null, throwStorage = false, withSwitcher = true } = {}) {
  const storageMap = new Map()
  if (stored !== null) storageMap.set('theme', stored)

  const mediaListeners = []
  const windowListeners = new Map()
  const documentListeners = new Map()

  const root = createElement()
  const switcher = withSwitcher ? createElement({ 'data-theme-switcher': '' }) : null
  const toggle = withSwitcher ? createElement({ 'data-theme-toggle': '', 'data-base-title': 'Theme', 'aria-expanded': 'false' }) : null
  const options = withSwitcher ? [
    createElement({ 'data-theme-option': 'light', 'data-theme-label': 'Light' }),
    createElement({ 'data-theme-option': 'dark', 'data-theme-label': 'Dark' }),
    createElement({ 'data-theme-option': 'auto', 'data-theme-label': 'System' })
  ] : []
  if (switcher) {
    switcher.children = [toggle, ...options]
  }

  const mql = {
    matches: prefersDark,
    addEventListener(type, fn) {
      if (type === 'change') mediaListeners.push(fn)
    }
  }

  const localStorage = throwStorage ? {
    getItem() { throw new Error('denied') },
    setItem() { throw new Error('denied') },
    removeItem() { throw new Error('denied') }
  } : {
    getItem(key) { return storageMap.has(key) ? storageMap.get(key) : null },
    setItem(key, value) { storageMap.set(key, String(value)) },
    removeItem(key) { storageMap.delete(key) }
  }

  const document = {
    readyState: 'complete',
    documentElement: root,
    querySelectorAll(selector) {
      if (selector === '[data-theme-switcher]') return switcher ? [switcher] : []
      return []
    },
    addEventListener(type, fn) {
      if (!documentListeners.has(type)) documentListeners.set(type, [])
      documentListeners.get(type).push(fn)
    },
    dispatch(type, evt = {}) {
      for (const fn of documentListeners.get(type) || []) fn(evt)
    }
  }

  const windowObj = {
    document,
    localStorage,
    matchMedia() { return mql },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, [])
      windowListeners.get(type).push(fn)
    },
    dispatch(type, evt = {}) {
      for (const fn of windowListeners.get(type) || []) fn(evt)
    }
  }
  windowObj.window = windowObj

  const context = vm.createContext(windowObj)
  vm.runInContext(themeScript, context)

  return {
    api: windowObj.JmsAuthTheme,
    root,
    switcher,
    toggle,
    options,
    storageMap,
    document,
    window: windowObj,
    setSystemDark(value) {
      mql.matches = value
      for (const fn of mediaListeners) fn({ matches: value })
    }
  }
}

test('defaults to light and stores theme=light to match Lina', () => {
  const env = createEnvironment({ prefersDark: true })
  assert.equal(env.api.STORAGE_KEY, 'theme')
  assert.equal(env.root.getAttribute('data-theme'), 'light')
  assert.equal(env.root.getAttribute('data-theme-preference'), 'light')
  assert.equal(env.root.classList.contains('dark'), false)
  assert.equal(env.root.style.colorScheme, 'light')
  assert.equal(env.storageMap.get('theme'), 'light')
})

test('auto mode persists theme=auto and follows prefers-color-scheme live', () => {
  const env = createEnvironment({ prefersDark: true, stored: 'auto' })
  assert.equal(env.root.getAttribute('data-theme'), 'dark')
  assert.equal(env.root.getAttribute('data-theme-preference'), 'auto')
  assert.equal(env.root.classList.contains('dark'), true)
  assert.equal(env.root.style.colorScheme, 'dark')
  assert.equal(env.storageMap.get('theme'), 'auto')

  env.setSystemDark(false)
  assert.equal(env.root.getAttribute('data-theme'), 'light')
  assert.equal(env.root.getAttribute('data-theme-preference'), 'auto')
  assert.equal(env.root.classList.contains('dark'), false)
  assert.equal(env.root.style.colorScheme, 'light')
  assert.equal(env.storageMap.get('theme'), 'auto')
})

test('persists light, dark, and auto choices under the shared theme key', () => {
  const env = createEnvironment({ prefersDark: true })
  env.api.setPreference('dark')
  assert.equal(env.root.getAttribute('data-theme'), 'dark')
  assert.equal(env.root.getAttribute('data-theme-preference'), 'dark')
  assert.equal(env.root.classList.contains('dark'), true)
  assert.equal(env.storageMap.get('theme'), 'dark')

  // System change should not override an explicit manual preference.
  env.setSystemDark(false)
  assert.equal(env.root.getAttribute('data-theme'), 'dark')

  env.api.setPreference('auto')
  assert.equal(env.storageMap.get('theme'), 'auto')
  assert.equal(env.root.getAttribute('data-theme'), 'light')
  assert.equal(env.root.classList.contains('dark'), false)

  env.setSystemDark(true)
  assert.equal(env.root.getAttribute('data-theme'), 'dark')
  assert.equal(env.root.classList.contains('dark'), true)
})

test('falls back safely to light when localStorage is unavailable or contains invalid values', () => {
  const blocked = createEnvironment({ prefersDark: true, throwStorage: true })
  assert.equal(blocked.root.getAttribute('data-theme'), 'light')
  assert.equal(blocked.api.getPreference(), 'light')
  blocked.api.setPreference('dark')
  assert.equal(blocked.root.getAttribute('data-theme'), 'dark')

  const invalid = createEnvironment({ prefersDark: true, stored: 'system' })
  assert.equal(invalid.root.getAttribute('data-theme'), 'light')
  assert.equal(invalid.root.getAttribute('data-theme-preference'), 'light')
  assert.equal(invalid.storageMap.get('theme'), 'light')
})

test('switcher dropdown toggles, selects options, closes on Escape/outside click, and syncs storage events', () => {
  const env = createEnvironment({ prefersDark: false })
  assert.equal(env.options[0].getAttribute('aria-checked'), 'true')
  assert.equal(env.toggle.getAttribute('title'), 'Theme: Light')

  env.toggle.dispatch('click')
  assert.equal(env.switcher.classList.contains('is-open'), true)
  assert.equal(env.toggle.getAttribute('aria-expanded'), 'true')

  env.options[1].dispatch('click')
  assert.equal(env.root.getAttribute('data-theme'), 'dark')
  assert.equal(env.storageMap.get('theme'), 'dark')
  assert.equal(env.switcher.classList.contains('is-open'), false)
  assert.equal(env.options[1].getAttribute('aria-checked'), 'true')
  assert.equal(env.options[0].getAttribute('aria-checked'), 'false')
  assert.equal(env.toggle.getAttribute('title'), 'Theme: Dark')
  assert.equal(env.toggle.focused, true)

  env.toggle.dispatch('click')
  env.options[2].dispatch('click')
  assert.equal(env.storageMap.get('theme'), 'auto')
  assert.equal(env.options[2].getAttribute('aria-checked'), 'true')
  assert.equal(env.toggle.getAttribute('title'), 'Theme: System')

  env.toggle.dispatch('click')
  assert.equal(env.switcher.classList.contains('is-open'), true)
  env.document.dispatch('keydown', { key: 'Escape' })
  assert.equal(env.switcher.classList.contains('is-open'), false)

  env.toggle.dispatch('click')
  env.document.dispatch('click', { target: createElement() })
  assert.equal(env.switcher.classList.contains('is-open'), false)

  env.storageMap.set('theme', 'dark')
  env.window.dispatch('storage', { key: 'theme' })
  assert.equal(env.root.getAttribute('data-theme'), 'dark')
  assert.equal(env.options[1].getAttribute('aria-checked'), 'true')
})

test('all login-related templates include theme assets or shared base templates', () => {
  const head = readFileSync(new URL('../../templates/_head_css_js.html', import.meta.url), 'utf8')
  assert.match(head, /js\/auth-theme\.js/)
  assert.match(head, /css\/auth-theme\.css/)

  const switcher = readFileSync(new URL('../../templates/_theme_switcher.html', import.meta.url), 'utf8')
  assert.match(switcher, /data-theme-option="light"/)
  assert.match(switcher, /data-theme-option="dark"/)
  assert.match(switcher, /data-theme-option="auto"/)

  const baseTemplates = [
    '../../templates/_base_only_content.html',
    '../../templates/_base_double_screen.html',
    '../../templates/_without_nav_base.html',
    '../templates/authentication/login.html',
    '../templates/authentication/login_ukey.html',
    '../templates/authentication/login_wait_confirm.html',
    '../templates/authentication/agent_authorize.html',
    '../templates/authentication/user_agreement_zh.html',
    '../templates/authentication/user_agreement_en.html',
    '../templates/authentication/user_agreement_ee_zh.html',
    '../templates/authentication/user_agreement_ee_en.html',
    '../templates/authentication/privacy_policy_zh.html',
    '../templates/authentication/privacy_policy_en.html'
  ]
  for (const relPath of baseTemplates) {
    const content = readFileSync(new URL(relPath, import.meta.url), 'utf8')
    assert.match(content, /_theme_switcher\.html/, `${relPath} should render theme switcher`)
  }
  const passkey = readFileSync(new URL('../templates/authentication/passkey.html', import.meta.url), 'utf8')
  assert.match(passkey, /js\/auth-theme\.js/)
  assert.match(passkey, /css\/auth-theme\.css/)
})
