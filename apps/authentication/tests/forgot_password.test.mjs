import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import vm from 'node:vm'

const forgotTemplate = readFileSync(
  new URL('../../users/templates/users/forgot_password.html', import.meta.url), 'utf8'
)
const forgotScript = forgotTemplate.match(/<script>([\s\S]*?)<\/script>/)[1]
  .replace("{% url 'api-auth:reset-password-code' %}", '/api/v1/authentication/password/reset-code/')
  .replace(/{% trans (['"])(.*?)\1 %}/g, (_, quote, text) => text)

const challengeTemplate = readFileSync(
  new URL('../../templates/_send_challenge_js.html', import.meta.url), 'utf8'
)
const challengeScript = challengeTemplate.match(/<script>([\s\S]*?)<\/script>/)[1]
  .replace(/{{ wait_label\|escapejs }}/g, 'Wait: ')
  .replace(/{{ sent_message\|escapejs }}/g, 'The verification code has been sent')
  .replace(/{{ retry_message\|escapejs }}/g, 'Please try again')

function forgotPage({
  search = '?token=ABC', origin = 'https://jumpserver.example',
  email = 'forgot_user@example.com', sms = '', formType = 'email', countryCode = '+86'
} = {}) {
  const requests = []
  const elements = new Map()
  const values = {
    '#email': email,
    '#sms': sms,
    '#country_code': countryCode,
    'input[name="form_type"]': formType
  }

  function $(selector) {
    if (typeof selector === 'function') {
      return { on() { return this } }
    }
    if (!elements.has(selector)) {
      let value = values[selector] || ''
      elements.set(selector, {
        on() { return this },
        hide() { return this },
        show() { return this },
        prop() { return this },
        is() { return false },
        val(next) {
          if (next === undefined) return value
          value = next
          return this
        }
      })
    }
    return elements.get(selector)
  }

  const toastr = { error() {} }
  const window = {
    location: {
      search, origin,
      replace(url) { window.location.replaced = url }
    }
  }
  const context = vm.createContext({
    $,
    window,
    URL,
    unescape,
    encodeURIComponent,
    toastr,
    requestChallengeCode(button, url, data, options) {
      requests.push({ button, url, data, options })
    }
  })
  vm.runInContext(forgotScript, context)
  return { context, requests, window }
}

test('the forgot-password send button preserves the encoded token', () => {
  const page = forgotPage({ search: '?token=A%26B' })
  page.context.sendChallengeCode({})
  assert.equal(page.requests.length, 1)
  assert.equal(
    page.requests[0].url,
    '/api/v1/authentication/password/reset-code/?token=A%26B'
  )
})

test('token_invalid only redirects to same-origin URLs', () => {
  const page = forgotPage()
  for (const redirectUrl of [
    '//evil.example/', '/\\evil.example/', 'https://evil.example/', 'javascript:alert(1)'
  ]) {
    page.context.sendChallengeCode({})
    const handled = page.requests.at(-1).options.onError({
      code: 'token_invalid', redirect_url: redirectUrl
    })
    assert.equal(handled, undefined)
    assert.equal(page.window.location.replaced, undefined)
  }

  page.context.sendChallengeCode({})
  const request = page.requests.at(-1)
  assert.equal(request.options.onError({
    code: 'other_error', redirect_url: '/core/auth/password/forget/previewing/'
  }), undefined)
  assert.equal(page.window.location.replaced, undefined)

  assert.equal(request.options.onError({
    code: 'token_invalid', redirect_url: '/core/auth/password/forget/previewing/'
  }), true)
  assert.equal(
    page.window.location.replaced,
    'https://jumpserver.example/core/auth/password/forget/previewing/'
  )
})

function challengePage() {
  const requests = []
  const notifications = []
  const button = {
    disabled: false,
    childNodes: [],
    closest() {
      return { nextElementSibling: null, after() {} }
    }
  }
  const toastr = {
    error(message) { notifications.push(['error', message]) },
    success(message) { notifications.push(['success', message]) }
  }
  const window = { toastr }
  const context = vm.createContext({
    window,
    toastr,
    document: { createElement() { return { textContent: '', setAttribute() {}, after() {} } } },
    requestApi(props) { requests.push(props) },
    setTimeout() { return 1 }
  })
  vm.runInContext(challengeScript, context)
  return { context, requests, notifications, button }
}

test('the shared challenge helper keeps its options hook optional', () => {
  const noHook = challengePage()
  noHook.context.requestChallengeCode(noHook.button, '/url', {})
  noHook.requests[0].error('Raw error', { detail: 'Bad code' })
  assert.equal(noHook.button.disabled, false)
  assert.deepEqual(noHook.notifications, [['error', 'Bad code']])

  const handled = challengePage()
  let received
  handled.context.requestChallengeCode(handled.button, '/url', {}, {
    onError(response, text) {
      received = [response, text]
      return true
    }
  })
  handled.requests[0].error('Raw error', { detail: 'Bad code' })
  assert.deepEqual(received, [{ detail: 'Bad code' }, 'Raw error'])
  assert.equal(handled.button.disabled, true)
  assert.deepEqual(handled.notifications, [])

  const fallback = challengePage()
  fallback.context.requestChallengeCode(fallback.button, '/url', {}, {
    onError() { return false }
  })
  fallback.requests[0].error('Raw error', { msg: 'Try later' })
  assert.equal(fallback.button.disabled, false)
  assert.deepEqual(fallback.notifications, [['error', 'Try later']])
})
