import { initial, addUser, load, saveNew, accounts } from './accounts.mjs'

const [, , command, email, provider, code] = process.argv
const path = (process.env.EDA_IDENTITY_DIR || 'identity-private') + '/config.json'
process.umask(0o077)
try {
  if (command === 'init') {
    saveNew(path, initial())
  } else {
    const config = load(path)
    if (command === 'add' && provider === '--verified') {
      if (process.stdin.isTTY) throw Error()
      let password = ''
      process.stdin.setEncoding('utf8')
      for await (const chunk of process.stdin) password += chunk
      await addUser(config, email, password.replace(/\r?\n$/, ''))
    } else if (command === 'bind' && ['google', 'yandex'].includes(provider) && code) {
      const user = config.users.find((u) => u.email === email)
      if (!user || user[provider]) throw Error()
      user[provider] = code
      accounts(config)
    } else throw Error()
    saveNew(path + '.new', config)
  }
} catch {
  console.error('Проверьте параметры, каталог, уникальность профиля и наличие целевого файла.')
  process.exitCode = 1
}
