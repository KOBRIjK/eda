import Koa from 'koa'
import { bodyParser } from '@koa/bodyparser'
import { Provider, errors } from 'oidc-provider'
import { accounts } from './accounts.mjs'
import { socialProviders } from './social.mjs'
import { page } from './page.mjs'

export const origin = 'https://eda.ibiskander.ru'
export const issuer = origin
const resources = new Map([
  [origin + '/mcp', 'eda:access eda:data eda:fatsecret'],
  [origin + '/lavka/mcp', 'eda:lavka'],
])

function client(id, redirects) {
  if (
    !/^[\w-]+$/.test(id) ||
    !redirects.length ||
    !redirects.every((url) => new URL(url).protocol === 'https:' && !new URL(url).hash)
  )
    throw Error('Invalid client')
  return {
    client_id: id,
    redirect_uris: redirects,
    token_endpoint_auth_method: 'none',
    response_types: ['code'],
    grant_types: ['authorization_code'],
  }
}

export function createApp(config, social = socialProviders(issuer, process.env)) {
  const users = accounts(config)
  const find = (id) => config.users.find((user) => user.id === id)
  const provider = new Provider(issuer, {
    clients: [
      client('eda-account', [origin + '/account/callback', origin + '/fatsecret/login']),
      ...config.clients.map((c) => client(c.id, c.redirects)),
    ],
    jwks: { keys: [config.key] },
    cookies: {
      keys: [config.cookieKey],
      names: {
        session: '__Host-eda-login',
        interaction: '__Secure-eda-interaction',
        resume: '__Secure-eda-resume',
      },
      short: { secure: true, httpOnly: true, sameSite: 'lax' },
      long: { secure: true, httpOnly: true, sameSite: 'lax', path: '/' },
    },
    responseTypes: ['code'],
    pkce: { required: () => true },
    allowOmittingSingleRegisteredRedirectUri: false,
    interactions: { url: () => '/login' },
    ttl: { Interaction: 600, Session: 1800, Grant: 1800, AuthorizationCode: 60, AccessToken: 600 },
    features: {
      devInteractions: { enabled: false },
      dPoP: { enabled: false },
      pushedAuthorizationRequests: { enabled: false },
      userinfo: { enabled: false },
      resourceIndicators: {
        enabled: true,
        getResourceServerInfo(ctx, resource, client) {
          if (
            !resources.has(resource) ||
            (client.clientId === 'eda-account' && resource !== origin + '/mcp')
          )
            throw new errors.InvalidTarget()
          return {
            scope: resources.get(resource),
            audience: resource,
            accessTokenFormat: 'jwt',
            accessTokenTTL: 600,
            jwt: { sign: { alg: 'RS256' } },
          }
        },
      },
    },
    async findAccount(ctx, id) {
      if (find(id)) return { accountId: id, claims: async () => ({ sub: id }) }
    },
    async extraTokenClaims(ctx, token) {
      const user = find(token.accountId)
      if (!user || !token.aud) throw Error('Invalid account or resource')
      return { email: user.email, email_verified: user.verifiedByAdmin }
    },
    async renderError(ctx) {
      ctx.type = 'html'
      ctx.body = page('error')
    },
  })
  provider.proxy = true
  const serve = provider.callback()
  const app = new Koa({ proxy: true, silent: true })
  const parse = bodyParser({ enableTypes: ['form'], formLimit: '4kb' })
  const pending = new Map()
  app.use(async (ctx) => {
    ctx.set('Cache-Control', 'no-store')
    ctx.set('Referrer-Policy', 'no-referrer')
    ctx.set(
      'Content-Security-Policy',
      "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
    )
    ctx.set('X-Content-Type-Options', 'nosniff')
    try {
      if (ctx.protocol + '://' + ctx.host !== issuer) ctx.throw(400)
      if (ctx.path === '/login' && ctx.method === 'GET' && !ctx.cookies.get('__Secure-eda-interaction')) {
        ctx.redirect('/account')
        return
      }
      if (ctx.path !== '/login' && !ctx.path.startsWith('/login/')) {
        ctx.respond = false
        return await serve(ctx.req, ctx.res)
      }
      const { uid, prompt, params, session, grantId } = await provider.interactionDetails(ctx.req, ctx.res)
      if (!resources.has(params.resource)) ctx.throw(400)
      const finish = async (result) => {
        ctx.respond = false
        await provider.interactionFinished(ctx.req, ctx.res, result, {
          mergeWithLastSubmission: !!result.consent,
        })
      }
      const show = (type, extra = {}) => {
        ctx.type = 'html'
        ctx.body = page(type, { uid, params, providers: [...social.keys()], ...extra })
      }
      if (ctx.method === 'GET' && ctx.path === '/login') return show(prompt.name)
      let user
      if (ctx.method === 'GET' && prompt.name === 'login') {
        const name = ctx.path.slice('/login/'.length)
        const { code, state } = ctx.query
        const flow = pending.get(state)
        if (
          !flow ||
          flow.uid !== uid ||
          flow.name !== name ||
          flow.expires < Date.now() ||
          typeof code !== 'string' ||
          !code
        )
          ctx.throw(400)
        pending.delete(state)
        const subject = await social.get(name).identify(flow, code)
        const match = users.social(name, subject)
        if (!match.user) return show('unbound', { code: match.code })
        user = match.user
      } else {
        if (
          ctx.method !== 'POST' ||
          ctx.path !== '/login' ||
          ctx.get('Origin') !== issuer ||
          !ctx.is('application/x-www-form-urlencoded')
        )
          ctx.throw(400)
        await parse(ctx, async () => {})
        const body = ctx.request.body
        if (body.uid !== uid) ctx.throw(400)
        if (body.action === 'cancel') return await finish({ error: 'access_denied' })
        if (prompt.name === 'consent' && body.action === 'allow') {
          const grant = grantId
            ? await provider.Grant.find(grantId)
            : new provider.Grant({ accountId: session.accountId, clientId: params.client_id })
          const { missingResourceScopes, missingOIDCScope } = prompt.details
          if (missingOIDCScope) grant.addOIDCScope(missingOIDCScope.join(' '))
          for (const [resource, scopes] of Object.entries(missingResourceScopes ?? {})) {
            if (resource !== params.resource) ctx.throw(400)
            grant.addResourceScope(resource, scopes.join(' '))
          }
          return await finish({ consent: { grantId: await grant.save() } })
        }
        if (prompt.name !== 'login') ctx.throw(400)
        if (social.has(body.action)) {
          for (const [key, flow] of pending)
            if (flow.expires < Date.now() || flow.uid === uid) pending.delete(key)
          if (pending.size >= 1000) ctx.throw(429)
          const { flow, url } = social.get(body.action).start(uid)
          pending.set(flow.state, flow)
          ctx.redirect(url)
          ctx.status = 303
          return
        }
        if (
          body.action !== 'password' ||
          typeof body.password !== 'string' ||
          typeof body.email !== 'string'
        )
          ctx.throw(400)
        user = await users.password(body.email, body.password)
        if (!user) {
          ctx.status = 401
          return show('login', { failed: true })
        }
      }
      await finish({ login: { accountId: user.id } })
    } catch {
      if (ctx.headerSent) return
      ctx.respond = true
      ctx.status = 400
      ctx.type = 'html'
      ctx.body = page('error')
    }
  })
  return app
}
