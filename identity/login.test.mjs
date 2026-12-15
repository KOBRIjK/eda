import test from 'node:test'
import assert from 'node:assert/strict'
import { once } from 'node:events'
import { createPublicKey } from 'node:crypto'
import { jwtVerify, SignJWT, generateKeyPair } from 'jose'
import { createApp, issuer, origin } from './app.mjs'
import { initial, addUser, accounts, random, binding } from './accounts.mjs'
import { challenge, socialProviders } from './social.mjs'

const config = initial()
const email = 'person@example.org',
  password = random()
await addUser(config, email, password)
config.users[0].google = binding(config, 'google', '123')
config.users[0].yandex = binding(config, 'yandex', '456')
const google = await generateKeyPair('RS256')
let nonce
const providers = socialProviders(
  issuer,
  {
    GOOGLE_CLIENT_ID: 'g',
    GOOGLE_CLIENT_SECRET: random(),
    YANDEX_CLIENT_ID: 'y',
    YANDEX_CLIENT_SECRET: random(),
  },
  async (url, options) => {
    if (url.includes('googleapis')) {
      const id_token = await new SignJWT({ nonce })
        .setProtectedHeader({ alg: 'RS256' })
        .setSubject('123')
        .setIssuedAt()
        .setExpirationTime('5m')
        .setAudience('g')
        .setIssuer('https://accounts.google.com')
        .sign(google.privateKey)
      return Response.json({ id_token })
    }
    if (url.startsWith('https://login.yandex.ru/')) {
      assert.ok(options.headers.Authorization.startsWith('OAuth '))
      return Response.json({ client_id: 'y', id: '456' })
    }
    return Response.json({ access_token: random() })
  },
  google.publicKey,
)

async function browser(t) {
  const server = createApp(config, providers).listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => server.close())
  const jar = new Map()
  return async (path, form, source = issuer) => {
    const url = new URL(path, issuer)
    assert.equal(url.origin, issuer)
    const headers = {
      'X-Forwarded-Proto': 'https',
      'X-Forwarded-Host': url.host,
      ...(url.pathname === '/token' ? {} : { Origin: source }),
      Cookie: [...jar.values()]
        .filter((c) => url.pathname.startsWith(c.path))
        .map((c) => c.value)
        .join('; '),
    }
    const res = await fetch('http://127.0.0.1:' + server.address().port + url.pathname + url.search, {
      headers,
      redirect: 'manual',
      method: form ? 'POST' : 'GET',
      body: form ? new URLSearchParams(form) : undefined,
    })
    for (const raw of res.headers.getSetCookie()) {
      const value = raw.split(';')[0]
      jar.set(value.split('=')[0], { value, path: raw.match(/; path=([^;]+)/i)?.[1] ?? '/' })
    }
    const body = await res.text()
    return {
      body,
      status: res.status,
      next: res.headers.get('location'),
      uid: body.match(/name="uid" value="([^"]+)"/)?.[1],
    }
  }
}
function start(verifier) {
  return {
    client_id: 'eda-account',
    resource: origin + '/mcp',
    redirect_uri: origin + '/account/callback',
    state: random(),
    response_type: 'code',
    scope: 'eda:access eda:data',
    code_challenge: challenge(verifier),
    code_challenge_method: 'S256',
  }
}
for (const action of ['password', 'google', 'yandex'])
  test(action + ' to Eda', async (t) => {
    const visit = await browser(t)
    const verifier = random(),
      params = start(verifier)
    let r = await visit('/auth?' + new URLSearchParams(params))
    assert.equal(r.status, 303, 'authorize')
    r = await visit(r.next)
    assert.ok(r.uid, 'login')
    const uid = r.uid
    if (action === 'password') {
      assert.equal(
        (await visit('/login', { action, email, password, uid }, 'https://example.org')).status,
        400,
      )
      assert.equal((await visit('/login', { action, email, password: 'wrong', uid })).status, 401)
      r = await visit('/login', { action, email, password, uid })
    } else {
      r = await visit('/login', { action, uid })
      const dest = new URL(r.next)
      nonce = dest.searchParams.get('nonce')
      assert.equal(dest.searchParams.get('redirect_uri'), issuer + '/login/' + action)
      const callback = '/login/' + action + '?code=test&state='
      assert.equal((await visit(callback + 'wrong')).status, 400)
      r = await visit(callback + dest.searchParams.get('state'))
      assert.equal((await visit(callback + dest.searchParams.get('state'))).status, 400)
    }
    assert.ok(r.next, 'resume')
    r = await visit(r.next)
    assert.ok(r.next, 'consent redirect')
    r = await visit(r.next)
    assert.ok(r.uid, 'consent')
    r = await visit('/login', { uid: r.uid, action: 'allow' })
    assert.ok(r.next, 'consent resume')
    r = await visit(r.next)
    const dest = new URL(r.next)
    assert.ok(dest.searchParams.has('code'), 'authorization code')
    const form = {
      client_id: params.client_id,
      redirect_uri: params.redirect_uri,
      resource: params.resource,
      code_verifier: verifier,
      code: dest.searchParams.get('code'),
      grant_type: 'authorization_code',
    }
    r = await visit('/token', form)
    assert.equal(r.status, 200, 'token')
    const { payload, protectedHeader } = await jwtVerify(
      JSON.parse(r.body).access_token,
      createPublicKey({ key: config.key, format: 'jwk' }),
      { algorithms: ['RS256'], issuer, audience: params.resource, typ: 'at+jwt' },
    )
    assert.ok(
      payload.sub === config.users[0].id && payload.email_verified === true && payload.email === email,
    )
    assert.equal(payload.client_id, params.client_id)
    assert.equal(protectedHeader.kid, config.key.kid)
    assert.equal(payload.aud, origin + '/mcp')
    assert.equal(payload.scope, params.scope)
    assert.equal((await visit('/token', form)).status, 400)
  })
test('unlinked identities and duplicate bindings', () => {
  assert.throws(() => accounts({ ...config, users: [{ ...config.users[0], verifiedByAdmin: false }] }))
  assert.equal(accounts(config).social('google', '456').user, undefined)
  assert.throws(() => accounts({ ...config, users: [...config.users, ...config.users] }))
})
test('reject incorrect nonce', async () => {
  nonce = 'wrong'
  const p = providers.get('google')
  await assert.rejects(p.identify(p.start('uid').flow, 'test'))
})
test('discovery and public signing keys on the Eda host', async (t) => {
  const visit = await browser(t)
  for (const path of ['/.well-known/oauth-authorization-server', '/.well-known/openid-configuration']) {
    const meta = JSON.parse((await visit(path)).body)
    assert.equal(meta.issuer, origin)
    assert.equal(meta.authorization_endpoint, origin + '/auth')
    assert.equal(meta.token_endpoint, origin + '/token')
    assert.equal(meta.jwks_uri, origin + '/jwks')
  }
  const { keys } = JSON.parse((await visit('/jwks')).body)
  assert.ok(keys.some((k) => k.kid === config.key.kid))
  assert.ok(keys.every((k) => !k.d && !k.p))
})
test('deny wrong resources, redirect and missing PKCE', async (t) => {
  const visit = await browser(t)
  for (const changes of [
    { resource: origin + '/lavka/mcp' },
    { resource: 'https://example.org/mcp' },
    { redirect_uri: origin + '/other' },
    { code_challenge: '', code_challenge_method: '' },
  ]) {
    const res = await visit('/auth?' + new URLSearchParams({ ...start(random()), ...changes }))
    assert.ok(res.status === 400 || (res.next && new URL(res.next, origin).searchParams.has('error')))
  }
})
test('no social configuration hides both buttons', () => {
  assert.equal(socialProviders(issuer, {}).size, 0)
  assert.throws(() => socialProviders(issuer, { GOOGLE_CLIENT_ID: 'g' }))
})
