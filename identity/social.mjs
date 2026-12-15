import { createHash } from 'node:crypto'
import { createRemoteJWKSet, jwtVerify } from 'jose'
import { random } from './accounts.mjs'

const endpoints = {
  google: ['https://accounts.google.com/o/oauth2/v2/auth', 'https://oauth2.googleapis.com/token', 'openid'],
  yandex: ['https://oauth.yandex.ru/authorize', 'https://oauth.yandex.ru/token', 'login:info'],
}
const keys = createRemoteJWKSet(new URL('https://www.googleapis.com/oauth2/v3/certs'))
export const challenge = (value) => createHash('sha256').update(value).digest('base64url')

export function socialProviders(issuer, env, request = fetch, googleKeys = keys) {
  const providers = new Map()
  async function json(url, options) {
    const response = await request(url, {
      ...options,
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    })
    if (!response.ok) throw Error('Provider failed')
    return response.json()
  }
  for (const [name, [authorize, token, scope]] of Object.entries(endpoints)) {
    const client_id = env[name.toUpperCase() + '_CLIENT_ID']
    const client_secret = env[name.toUpperCase() + '_CLIENT_SECRET']
    if (!client_id && !client_secret) continue
    if (!client_id || !client_secret) throw Error('Incomplete social credentials')
    const redirect_uri = issuer + '/login/' + name
    providers.set(name, {
      start(uid) {
        const flow = {
          uid,
          name,
          verifier: random(),
          nonce: random(),
          state: random(),
          expires: Date.now() + 300000,
        }
        const params = new URLSearchParams({
          client_id,
          redirect_uri,
          scope,
          response_type: 'code',
          state: flow.state,
          code_challenge: challenge(flow.verifier),
          code_challenge_method: 'S256',
        })
        if (name === 'google') params.set('nonce', flow.nonce)
        return { flow, url: authorize + '?' + params }
      },
      async identify(flow, code) {
        const data = await json(token, {
          method: 'POST',
          body: new URLSearchParams({
            grant_type: 'authorization_code',
            code,
            code_verifier: flow.verifier,
            client_id,
            client_secret,
            redirect_uri,
          }),
        })
        if (name === 'google') {
          const { payload } = await jwtVerify(data.id_token, googleKeys, {
            algorithms: ['RS256'],
            issuer: ['https://accounts.google.com', 'accounts.google.com'],
            audience: client_id,
            requiredClaims: ['exp', 'iat', 'sub', 'nonce'],
            maxTokenAge: 600,
          })
          if (
            payload.nonce !== flow.nonce ||
            (payload.azp && payload.azp !== client_id) ||
            typeof payload.sub !== 'string' ||
            !payload.sub
          )
            throw Error('Invalid Google identity')
          return payload.sub
        }
        if (!data.access_token) throw Error('No token')
        const profile = await json('https://login.yandex.ru/info?format=json', {
          headers: { Authorization: 'OAuth ' + data.access_token },
        })
        if (profile.client_id !== client_id || typeof profile.id !== 'string' || !profile.id)
          throw Error('Invalid Yandex identity')
        return profile.id
      },
    })
  }
  return providers
}
