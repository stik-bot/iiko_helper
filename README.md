# iiko Knowledge Bot

Telegram bot on `aiogram` that:

- answers iiko questions;
- uses `Gemini` for text and image-based questions;
- accepts photos with tests, screenshots, and tasks;
- uses a local iiko knowledge base plus Gemini;
- accepts payment receipt screenshots and issues one-time site activation codes;
- can use local certification materials synced from iiko iSpring Learn.

## Features

- text Q&A about iiko;
- photo test analysis, including questions with multiple answer options;
- Russian-language answers;
- source links in replies;
- extended local context from iiko certification materials;
- `/pay` flow for site subscriptions: card instructions, receipt upload, one-time code, and `/payment/activate` API;
- ready for local run and Render deploy.

## Commands

- `/start`
- `/help`
- `/sources`
- `/pay`

## Local Run

```powershell
python -m pip install -r requirements.txt
python bot.py
```

## Environment Variables

- `BOT_TOKEN` or `TELEGRAM_BOT_TOKEN`
- `GEMINI_API_KEY`
- `GEMINI_MODEL`
- `LOG_PATH`
- `LOG_LEVEL`
- `STORAGE_DIR`
- `KNOWLEDGE_BASE_PATH`
- `WEBHOOK_BASE_URL`
- `WEBHOOK_PATH`
- `PAYMENT_CARD_NUMBER`
- `PAYMENT_PRICE_UZS`
- `PAYMENT_BOT_USERNAME`
- `PAYMENT_SITE_URL`
- `ISPRING_LOGIN` (optional, for syncing certification materials)
- `ISPRING_PASSWORD` (optional, for syncing certification materials)

## Site Payment Flow

The static site opens Telegram with:

```text
https://t.me/<PAYMENT_BOT_USERNAME>?start=site_payment
```

The bot marks the user as waiting for a receipt. After the user sends a receipt screenshot or file, the bot creates a code like `VV-1A2B3C4D`.

The site activates that code through the bot web service:

```http
POST /payment/activate
Content-Type: application/json

{"code":"VV-1A2B3C4D"}
```

Codes are one-time use and grant 30 days of access. The site also reads `/payment/config` so the bot username and price stay in sync with Render environment variables.

## Sync Certification Materials

To refresh the local certification knowledge from iiko iSpring Learn:

```powershell
$env:ISPRING_LOGIN="your_login"
$env:ISPRING_PASSWORD="your_password"
python scripts/sync_ispring_certification.py
```

The script writes the synced dataset to `knowledge/ispring_certification.json`.

## Render Deploy

The project is prepared for Render as a web service.

- build command: `pip install -r requirements.txt`
- start command: `python bot.py`
- service type: `web`

The bot also starts a tiny health endpoint on `PORT` for Render, while the Telegram polling keeps running in the same process.

On Render, it is better to use Telegram webhook mode instead of long polling.
Set:

- `WEBHOOK_BASE_URL=https://iiko-helper-bot.onrender.com`
- `WEBHOOK_PATH=/telegram/webhook`

Configuration is included in [render.yaml](./render.yaml).

Required environment variables on Render:

- `BOT_TOKEN`
- `GEMINI_API_KEY`
- `GEMINI_MODEL=gemini-2.5-flash-lite`
- `LOG_LEVEL=INFO`
- `LOG_PATH=logs/iiko_knowledge_bot.log`
- `STORAGE_DIR=storage`
- `KNOWLEDGE_BASE_PATH=knowledge/iiko_sources.json`
- `PAYMENT_CARD_NUMBER=9860160602619274`
- `PAYMENT_PRICE_UZS=1000`
- `PAYMENT_BOT_USERNAME=Sct_xo_Payment_BOT`
- `PAYMENT_SITE_URL=https://vedavector-iiko.netlify.app`

## Административные ваучеры (локальный пилот)

Резервный выпуск выключен без полной конфигурации и недоступен в polling.
Владелец сервиса должен отдельно настроить следующие параметры на тестовом
развёртывании:

- Сгенерировать уникальный случайный seed не менее 20 байт и сохранить его в
  формате Base32 в менеджере секретов как `PAYMENT_RESERVE_TOTP_SECRET`.
  На доверенном устройстве добавить этот seed в аутентификатор как TOTP
  с SHA-1, 6 цифрами и периодом 30 секунд. Использовать системное время.
  Seed, QR и конфигурацию никому не пересылать через Telegram.
- Выбрать ASCII-селектор в `PAYMENT_RESERVE_SELECTOR` (регистр букв может быть смешанным). Селектор запускает только
  сеанс. Его нельзя использовать вместо подтверждения доступа.
- Настроить отдельный случайный `TELEGRAM_WEBHOOK_SECRET`. Тот же секрет
  передаётся при регистрации webhook и проверяется до чтения JSON.
  Использовать только заранее проверенный личный чат с ботом.
- Задать `PAYMENT_RESERVE_DSN` из менеджера секретов. Используется PostgreSQL
  с одним указанным хостом и TLS `verify-full`. Если корневому сертификату
  нужна отдельная настройка, передайте `sslrootcert` в DSN. SQLite используется
  только в локальной тестовой фикстуре.
- Отдельно применить [схему](migrations/001_admin_vouchers.sql) в постоянной БД
  от имени владельца схемы. Рабочей роли нужны `USAGE` на схему и только права
  чтения и изменения строк в указанных таблицах по списку `OPERATIONS` в
  адаптере. Приложение не создаёт схему и отключает выпуск и погашение, если
  постоянные таблицы, версия, права или подключение не прошли проверку.
  Проверить сохранность при перезапуске, включая уже использованный TOTP и
  погашенные ваучеры.

Любой личный чат может начать двухминутный сеанс, привязанный к отправителю
и чату. Для подтверждения повторите ту же команду с текущим шестизначным
TOTP после пробела. Самостоятельный числовой ввод не подтверждает сеанс. Код подтверждения
принимается один раз на весь бот. Ограничения пилота — три попытки на сеанс,
двенадцать попыток за пять минут на бот и четыре выпуска за час.
TOTP и текст команды не логируются. Административный ваучер виден только
в подтвердившем личном чате с защитой от пересылки и хранится на сервере как отпечаток.

Публичная форма сайта продолжает отправлять `{code}` в `/payment/activate`.
Административный ваучер погашается атомарно один раз, в течение десяти минут.
Контракт ответа остаётся прежним и выдаёт срок 30 дней с момента погашения.
Платёж или квитанция при этом не создаются. Это право предъявителя, которое
можно передать. Его нужно хранить как секрет. Текущий сайт применяет срок
в браузере. У него нет подтверждённой учётной записи для переноса доступа
или надёжного продления уже начатого срока, поэтому срок не суммируется
с остатком из данных браузера.

Проверка в активированной Python-venv с установленными зависимостями:

```powershell
python -I -B -S tests/test_reserve_issuance.py
```

По умолчанию `PAYMENT_RESERVE_DB_MODE=postgres` требует `fsync=on`.
Для уже проверенной БД на Neon AWS задайте `PAYMENT_RESERVE_DB_MODE=neon`
и прямой endpoint `ep-….<region>.aws.neon.tech` без `-pooler`. Режим
требует сервер PostgreSQL 18 или новее, libpq 16 или новее, SNI, системные
корневые сертификаты и TLS `verify-full`. Для этой ветки WAL долговечен
благодаря Safekeepers, поэтому локальный `fsync` compute не используется
как критерий. Проверки `synchronous_commit=on`, схемы, постоянных таблиц
и прав сохраняются. [Хранилище Neon](https://neon.com/storage)
[Проверка TLS Neon](https://neon.com/docs/connect/connect-securely)

Офлайн-проверка адаптера с заглушкой драйвера:

```powershell
python -I -B -S tests/test_reserve_postgres.py
```

Для настоящей проверки используйте только пустую локальную БД
`vedavector_voucher_test` с настроенным TLS и доверенным сертификатом для
`localhost`. Примените SQL к этой БД как владелец схемы. Установленный при
настройке локальный psql можно вызвать так:

```powershell
psql -h localhost -d vedavector_voucher_test -v ON_ERROR_STOP=1 -f migrations/001_admin_vouchers.sql
```

Передайте отдельный локальный DSN в `VOUCHER_TEST_POSTGRES_DSN` из менеджера
секретов. Тест принимает только loopback и это точное имя БД. Запустите ту же
команду тестов с установленным psycopg. Фикстура ограничивает работу пустой
схемой, записывает только вымышленные данные, проверяет одновременный выпуск,
погашение и повторное открытие. Для повторного полного прогона используйте
новую пустую тестовую БД.
