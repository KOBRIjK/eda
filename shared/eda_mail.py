"""Send one committed guest invitation using the dedicated Gmail mailbox."""
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html import escape


def enabled():
    return (os.environ.get('EDA_REGISTRATION_ENABLED') == '1'
            and bool(os.environ.get('EDA_GMAIL_ADDRESS') and os.environ.get('EDA_GMAIL_APP_PASSWORD')))


def invitation(sender, recipient, origin, code):
    if not re.fullmatch(r'https://[A-Za-z0-9.-]+(:[0-9]+)?', origin) or not re.fullmatch('[a-f0-9]{64}', code):
        raise ValueError('Invalid invitation')
    register = origin + '/auth/register#' + code
    login = origin + '/account'
    message = EmailMessage()
    message['Subject'] = 'Вас пригласили в Eda'
    message['From'] = f'Eda <{sender}>'
    message['To'] = recipient
    message['Date'] = formatdate(localtime=False)
    message['Message-ID'] = make_msgid(domain=sender.rsplit('@', 1)[-1])
    intro = 'Для первого входа у вас есть 7 дней. Выберите один из двух способов.'
    steps = ('Придумайте пароль от 14 до 256 символов и повторите его. '
             'Откройте личный кабинет и нажмите «Разрешить». В следующий раз вводите эту почту и пароль Eda.')
    social = ('Если это основная почта Google или Яндекс ID, можно сразу нажать «Войти» '
              'в личном кабинете, выбрать этот аккаунт и разрешить доступ.')
    privacy = ('Ссылка на регистрацию одноразовая. Не пересылайте письмо. '
               'Если вы не ожидали приглашения, просто проигнорируйте его.')
    message.set_content(f"""Вас пригласили в Eda

{intro}

Регистрация по почте
{register}
{steps}

Вход через Google или Яндекс ID
{login}
{social}

{privacy}
""")
    message.add_alternative(f"""<!doctype html><html lang="ru"><body>
<div style="font:16px/1.55 Arial,sans-serif;color:#153b32;max-width:520px;margin:auto;padding:20px">
<h1 style="font-size:26px">Вас пригласили в Eda</h1>
<p>{intro}</p>
<h2 style="font-size:19px">Регистрация по почте</h2>
<p>{steps}</p>
<p><a style="display:inline-block;padding:12px 20px;background:#126149;color:white;border-radius:10px;text-decoration:none"
href="{escape(register)}">Зарегистрироваться</a></p>
<h2 style="font-size:19px">Вход через Google или Яндекс ID</h2>
<p>{social}</p>
<p><a style="color:#126149" href="{escape(login)}">Открыть личный кабинет</a></p>
<p style="font-size:14px;color:#50695f">{privacy}</p>
</div></body></html>""", subtype='html')
    return message


def send_invitation(recipient, origin, code):
    # SMTP errors may include the address, message or authentication data.
    # Never log them or retry an ambiguous submission.
    try:
        from eda_invites import normalize_email
        sender = normalize_email(os.environ['EDA_GMAIL_ADDRESS'])
        password = os.environ['EDA_GMAIL_APP_PASSWORD'].replace(' ', '')
        recipient = normalize_email(recipient)
        message = invitation(sender, recipient, origin, code)
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=8, context=ssl.create_default_context()) as smtp:
            smtp.login(sender, password)
            return not smtp.send_message(message, from_addr=sender, to_addrs=[recipient])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False
