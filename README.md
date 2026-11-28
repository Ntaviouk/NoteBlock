<p align="center"><img src="assets/logo.png" width="160"></p>

<h1 align="center">NoteBlock</h1>

Discord-бот для відтворення музики в голосових каналах. Приймає посилання на YouTube, SoundCloud і Spotify або просто назву пісні (тоді шукає на YouTube). Працює через слеш-команди.

## Команди

| Команда | Що робить |
|---|---|
| `/play <посилання або назва>` | Додає трек, альбом чи плейлист у чергу. Ти маєш бути в голосовому каналі. Бот під'єднується до нього і запускає відтворення. |
| `/skip` | Пропускає поточний трек. |
| `/queue` | Показує поточний трек і перші 10 треків черги. |
| `/stop` | Зупиняє музику, очищає чергу і виходить із каналу. |

Підтримувані джерела:

- YouTube (відео, `music.youtube.com`, плейлисти) і SoundCloud: через yt-dlp.
- Текстовий запит без посилання: береться перший результат пошуку YouTube.
- Spotify (треки, альбоми, плейлисти): Spotify не дозволяє стрімити аудіо, тому бот читає з нього виконавця і назву та шукає звук на YouTube за запитом «виконавець + назва». Збіг не завжди ідеальний.
  - Окремі треки працюють без жодних ключів.
  - Для альбомів і плейлистів потрібні `SPOTIFY_CLIENT_ID` і `SPOTIFY_CLIENT_SECRET` (отримати на <https://developer.spotify.com/dashboard>).
- З одного посилання додається до 100 треків.
- Бот сам виходить з каналу, якщо черга порожня 5 хвилин, або коли в каналі не лишилося людей.
- Якщо бот уже грає в одному каналі, в інший він не піде, поки не закінчить.

## Створення бота в Discord Developer Portal

1. Відкрий <https://discord.com/developers/applications> і натисни **New Application**.
2. У розділі **Bot** натисни **Reset Token** і скопіюй токен. Це значення `DISCORD_TOKEN`, нікому його не показуй.
3. Privileged Gateway Intents вмикати не потрібно.
4. Запроси бота на сервер за посиланням (підстав `CLIENT_ID` зі сторінки **General Information**, поле Application ID):

   ```
   https://discord.com/oauth2/authorize?client_id=CLIENT_ID&scope=bot+applications.commands&permissions=3165184
   ```

   `permissions=3165184` це сума прав: View Channel (1024) + Send Messages (2048) + Embed Links (16384) + Connect (1048576) + Speak (2097152).

Аватар бот ставить сам із `assets/logo.png` при запуску, якщо в нього ще немає аватара.

## Локальний запуск

Потрібно:

- Python 3.11+
- FFmpeg у `PATH`. На Windows: `winget install Gyan.FFmpeg`.
- Необов'язково: [deno](https://deno.com), який yt-dlp використовує для роботи з YouTube.

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env
# відкрий .env і впиши DISCORD_TOKEN (та за потреби інші змінні)

python -m noteblock
```

Змінні `.env`:

| Змінна | Обов'язкова | Призначення |
|---|---|---|
| `DISCORD_TOKEN` | так | Токен бота. |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | ні | Потрібні для альбомів і плейлистів Spotify. |
| `DEV_GUILD_ID` | ні | ID сервера для миттєвої синхронізації слеш-команд. |
| `YTDLP_COOKIES` | ні | Вміст `cookies.txt` (формат Netscape), якщо YouTube блокує сервер. |

Глобальна синхронізація слеш-команд може тривати до години. Якщо вказати `DEV_GUILD_ID`, команди синхронізуються на цей сервер одразу. Під час розробки це зручніше, але тоді команди реєструються лише на ньому. На проді залиши змінну порожньою.

## Деплой на Heroku

Бот працює як worker-процес (без web dyno) у Docker-контейнері. Збірка описана в `Dockerfile` і `heroku.yml`. Безкоштовного тарифу в Heroku немає, потрібен платний dyno (Eco або Basic).

Одноразове налаштування:

1. Створи застосунок і переведи його на контейнерний стек:

   ```bash
   heroku create my-noteblock
   heroku stack:set container -a my-noteblock
   ```

2. Задай змінні середовища через Dashboard (Settings → Config Vars) або командою:

   ```bash
   heroku config:set -a my-noteblock \
     DISCORD_TOKEN=... \
     SPOTIFY_CLIENT_ID=... \
     SPOTIFY_CLIENT_SECRET=...
   ```

   `SPOTIFY_*` і `YTDLP_COOKIES` необов'язкові. Для багаторядкових cookies зручніше Dashboard.
3. Отримай довгоживучий API-ключ:

   ```bash
   heroku authorizations:create
   ```

   Значення `Token` з виводу це `HEROKU_API_KEY`.
4. У GitHub-репозиторії відкрий Settings → Secrets and variables → Actions і додай секрети:
   - `HEROKU_API_KEY`: токен із попереднього кроку;
   - `HEROKU_APP_NAME`: назва застосунку (`my-noteblock`).

Після цього кожен push у `main` запускає workflow **CI/CD** (`.github/workflows/deploy.yml`):

1. перевірка: ruff, перевірка імпортів, збірка Docker-образу;
2. деплой на Heroku через `git push`;
3. `heroku ps:scale worker=1`, тобто worker запускається автоматично.

Логи: `heroku logs --tail -a my-noteblock`.

## Підключення GitHub-репозиторію

Створи порожній репозиторій на GitHub (без README і `.gitignore`) і виконай:

```bash
git remote add origin <url-репозиторію>
git push -u origin main
```

Не забудь додати секрети `HEROKU_API_KEY` і `HEROKU_APP_NAME` (див. вище), інакше деплой у CI/CD завершиться помилкою.

## Проблеми та рішення

**YouTube: «Sign in to confirm you're not a bot».** YouTube часто блокує IP дата-центрів, зокрема Heroku. Експортуй cookies зі свого браузера в `cookies.txt` у форматі Netscape (наприклад, розширенням «Get cookies.txt LOCALLY»), будучи залогіненим у YouTube. Встав увесь вміст файлу в змінну `YTDLP_COOKIES`. Краще користуватися окремим акаунтом, бо cookies дають доступ до акаунта. Через час cookies можуть застаріти, тоді експортуй їх заново.

**Spotify: помилка на плейлисті.** Бот пише «Spotify не віддав дані (приватний плейлист?)». Приватні плейлисти та алгоритмічні/редакційні плейлисти Spotify (Daily Mix, Discover Weekly тощо) недоступні через публічний API. Зроби плейлист публічним або скопіюй його в свій. Для альбомів і плейлистів перевір також, що задані обидва ключі `SPOTIFY_CLIENT_ID` і `SPOTIFY_CLIENT_SECRET`.

**Слеш-команди не з'являються.**
- Глобальна синхронізація займає до години. Для швидкої перевірки встанови `DEV_GUILD_ID`.
- Бота могли запросити без `applications.commands`. Запроси його ще раз за посиланням із розділу про створення бота.
- Перезапусти клієнт Discord (Ctrl+R).

**Бот не підключається до голосового каналу.** Перевір, що в нього є права Connect і Speak на цей канал, а на машині встановлено FFmpeg (у Docker-образі він уже є).
