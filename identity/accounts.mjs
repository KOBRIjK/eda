import {
  generateKeyPairSync,
  randomBytes,
  randomUUID,
  scrypt,
  timingSafeEqual,
  createHmac,
} from 'node:crypto'
import { promisify } from 'node:util'
import { readFileSync, writeFileSync } from 'node:fs'

export const random = () => randomBytes(32).toString('base64url')
const derive = (password, salt) =>
  promisify(scrypt)(password, salt, 64, { N: 131072, r: 8, p: 1, maxmem: 192 * 1024 ** 2 })

export function initial() {
  const { privateKey } = generateKeyPairSync('rsa', { modulusLength: 3072 })
  return {
    key: { ...privateKey.export({ format: 'jwk' }), kid: randomUUID(), alg: 'RS256', use: 'sig' },
    cookieKey: random(),
    bindingKey: random(),
    users: [],
    clients: [],
  }
}

export async function addUser(config, email, password) {
  email = email.trim().toLowerCase()
  if (
    email.length > 254 ||
    !/^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}$/.test(email) ||
    password.length < 14 ||
    password.length > 256 ||
    config.users.some((u) => u.email === email)
  )
    throw Error('Invalid profile')
  const salt = random()
  config.users.push({
    id: randomUUID(), email, verifiedByAdmin: true, salt,
    hash: (await derive(password, salt)).toString('hex'),
  })
}

// The administrator must confirm mailbox ownership before adding a profile.
// Never match a social login to a local profile by email.
export function binding(config, provider, subject) {
  return createHmac('sha256', config.bindingKey)
    .update(provider + ':' + subject)
    .digest('hex')
}

export function accounts(config) {
  const links = new Map()
  for (const user of config.users) {
    if (user.verifiedByAdmin !== true) throw Error('Unconfirmed email')
    for (const name of ['google', 'yandex']) {
      if (!user[name]) continue
      if (!/^[a-f0-9]{64}$/.test(user[name]) || links.has(user[name])) throw Error('Invalid binding')
      links.set(user[name], user)
    }
  }
  let active = 0
  let attempts = 0,
    reset = 0
  return {
    social(name, subject) {
      const code = binding(config, name, subject)
      return { user: links.get(code), code }
    },
    async password(email, password) {
      if (Date.now() >= reset) {
        attempts = 0
        reset = Date.now() + 60000
      }
      if (++attempts > 30 || active >= 2) throw Error('Busy')
      active++
      try {
        const user = config.users.find((u) => u.email === email.trim().toLowerCase())
        const key = await derive(password, user?.salt ?? config.bindingKey)
        if (timingSafeEqual(key, Buffer.from(user?.hash ?? '00'.repeat(64), 'hex'))) return user
      } finally {
        active--
      }
    },
  }
}

export const load = (path) => JSON.parse(readFileSync(path, 'utf8'))
export const saveNew = (path, data) =>
  writeFileSync(path, JSON.stringify(data, null, 2) + '\n', { flag: 'wx', mode: 0o600 })
