# Telegram-бот (заявки + управление аккаунтами AuthMe)

## Что умеет

- Кнопки: **О сервере**, **Отправить заявку**, **Удалить свой аккаунт**, **Сменить пароль**.
- **О сервере**: показывает название, версию, IP и описание из `.env`.
- **Отправить заявку**: бот спрашивает по шагам ник, пароль, чем планируете заниматься; заявка уходит администраторам (в личку). Админ нажимает «Принять» → бот выполняет `authme register <nick> <pass>` через RCON и уведомляет пользователя. «Отклонить» → уведомление пользователю.
- **Удалить свой аккаунт** / **Сменить пароль**: пользователь вводит ник и данные; бот выполняет команды AuthMe через RCON (`authme unregister`, `authme changepassword`). Есть простая привязка «tg user → ник» после принятой заявки (чтобы не удалять чужое по ошибке в обычном потоке).

> Важно: выполнение команд идёт от имени консоли/RCON (права серверные). Ограничения «только OP может создать второй аккаунт» в полном виде нужно дорабатывать под вашу политику; сейчас бот выполняет команды по запросу пользователя/админа согласно логике выше.

## Установка (Windows, Python 3.10+ рекомендуется)

```bash
cd bot
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Заполните `.env`:

- `TELEGRAM_BOT_TOKEN` — токен от @BotFather
- `BOT_ADMINS` — Telegram user ID админов через запятую (узнать можно через @userinfobot)
- `SERVER_NAME`, `SERVER_VERSION`, `SERVER_IP`, `SERVER_DESCRIPTION`
- `RCON_HOST`, `RCON_PORT`, `RCON_PASSWORD` — из `../server/server.properties` (`rcon.password`, `rcon.port`, обычно `127.0.0.1` если бот на том же ПК)

## Запуск

```bash
cd bot
.venv\Scripts\activate
python bot.py
```

Держите запущенным сервер Minecraft и включённым RCON (`enable-rcon=true` в `server.properties`).

## Прокси (если Telegram API недоступен)

Если при запуске бот падает с `telegram.error.TimedOut` / `httpx.ConnectTimeout`, значит нет доступа к `api.telegram.org`. Укажите прокси в `.env`:

```
PROXY_URL=socks5://127.0.0.1:1080
# или
PROXY_URL=http://user:pass@host:port
```

Поддерживаются `http://`, `https://`, `socks5://`, `socks5h://` (для SOCKS установлен `socksio`). Если `PROXY_URL` пустой, бот подключается напрямую.

## Если провайдер блокирует IP Telegram

Симптом: `httpx.ConnectError: All connection attempts failed` или `TimedOut`, хотя интернет есть. DNS `api.telegram.org` может отдавать заблокированный IP.

На Windows можно прописать рабочий IP в hosts (файл `C:\Windows\System32\drivers\etc\hosts`, нужны права администратора):

```
149.154.167.220 api.telegram.org
```

После этого выполните `ipconfig /flushdns`. Бот при старте сам проверяет доступные IP и печатает выбранный (`Telegram API IP: ...`); при необходимости можно зафиксировать IP через `TELEGRAM_API_IP` в `.env`.

## Данные

Заявки и привязки сохраняются в `data.json` (рядом с `bot.py` по умолчанию, настраивается `DATA_FILE`).
