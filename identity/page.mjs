const escape = (text) =>
  String(text)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')

export function page(type, { uid, params, providers = [], failed, code } = {}) {
  const hidden = '<input type="hidden" name="uid" value="' + escape(uid) + '">'
  const button = (action, text) => '<button name="action" value="' + action + '">' + text + '</button>'
  const form = (body) => '<form method="post" action="/login">' + hidden + body + '</form>'
  let body = '<h1>Вход не завершён</h1><p>Вернитесь в приложение и начните вход заново.</p>'
  if (type === 'login') {
    body =
      '<h1>Войти в Eda</h1>' +
      (failed ? '<p role="alert">Проверьте почту и пароль.</p>' : '') +
      form(
        '<label>Почта<input name="email" type="email" autocomplete="username" required></label>' +
          '<label>Пароль<input name="password" type="password" autocomplete="current-password" maxlength="256" required></label>' +
          button('password', 'Войти'),
      ) +
      (providers.length
        ? '<p>или через привязанный аккаунт</p>' +
          form(providers.map((p) => button(p, p === 'yandex' ? 'Яндекс ID' : 'Google')).join(''))
        : '')
  } else if (type === 'consent') {
    body =
      '<h1>Разрешить доступ?</h1><p>Приложение <b>' +
      escape(params.client_id) +
      '</b></p><p>' +
      escape(params.resource) +
      '</p><p>' +
      escape(params.scope) +
      '</p>' +
      form(button('allow', 'Разрешить') + button('cancel', 'Отмена'))
  } else if (type === 'unbound') {
    body =
      '<h1>Аккаунт не привязан</h1><p>Передайте этот код администратору после подтверждения личности. Сам код не даёт доступа.</p><code>' +
      escape(code) +
      '</code>'
  }
  return (
    '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<title>Вход · Eda</title><style>body{margin:0;background:#f4f4ed;color:#153b32;font:16px system-ui;display:grid;min-height:100svh;place-items:center}main{box-sizing:border-box;width:min(92vw,420px);padding:32px;background:white;border-radius:22px;box-shadow:0 12px 50px #19372110;overflow-wrap:anywhere}h1{font-size:28px}label,button,input{display:block;width:100%;box-sizing:border-box}input,button{padding:13px;border:1px solid #acbdb4;border-radius:10px;font:inherit;margin:6px 0 16px}button{background:white;color:inherit;cursor:pointer;font-weight:600}button[value=password],button[value=allow]{background:#126149;color:white}p{line-height:1.55}small{font-weight:bold;letter-spacing:3px}[role=alert]{color:#a13828}</style>' +
    '<main><small>EDA</small>' +
    body +
    '</main></html>'
  )
}
