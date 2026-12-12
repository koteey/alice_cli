# Alice CLI (`alice_cli`)

Консольный клиент для общения с Алисой и прямого синтеза речи (TTS) через протокол Яндекс UniProxy (`wss://uniproxy.alice.yandex.net/uni.ws`) с использованием данных вашей Яндекс Станции.

Написан на чистом Python (только стандартная библиотека, без `pip install`).

## Возможности

- Интерактивный диалог и одиночные запросы к Алисе в классическом режиме (`2017`, `Vins.TextInput`) с получением текста и озвучки (`Ogg Opus`, 48 кГц).
- Режим **Алиса Про / YandexGPT** (`--pro`, бинарный протокол `b"AAPI"` Protobuf) — генерация текста, кода, историй и озвучка голосом Алисы.
- Прямой синтез речи произвольного текста (`--tts`, событие `TTS.Generate`) любым голосом Яндекса (`shitova.gpu`, `jane`, `oksana`, `ermil`, `zahar` и др.).
- Автоматическое переподключение к серверу при обрыве WebSocket/TLS-соединения.
- Автовоспроизведение ответов через `ffplay`, `mpv` или системный плеер (`--play`).
- Скрипты автовыгрузки токенов и конфигурации с колонки по SSH (`fetch_config.bat` / `fetch_config.sh`).

## Требования

- Python 3.10+
- Для воспроизведения с флагом `--play`: `ffplay` (из `ffmpeg`) или `mpv` в `PATH`
- SSH-доступ к колонке (для автоматической выгрузки `alice_config.json`)
- Прямой доступ к `uniproxy.alice.yandex.net` (без VPN/прокси, блокирующих трафик до Яндекса)

## Быстрый старт

### 1. Получите `alice_config.json` с колонки

Откройте `fetch_config.bat` (Windows) или `fetch_config.sh` (Linux/macOS) и укажите в переменной `alice` вашу команду SSH-подключения (по умолчанию `ssh midi`):

- **Windows:**
  ```bat
  fetch_config.bat
  ```
- **Linux / macOS:**
  ```sh
  chmod +x fetch_config.sh
  ./fetch_config.sh
  ```

Скрипт подключится к колонке, достанет `auth_token`, `device_id`, `oauth_token` и параметры прошивки, и сохранит их в `alice_config.json` (этот файл добавлен в `.gitignore` и не должен попадать в публичный репозиторий).

Также можно переопределять токен и ID устройства через переменные окружения `ALICE_OAUTH_TOKEN` и `ALICE_DEVICE_ID`.

### 2. Использование

**Интерактивный чат с озвучкой и воспроизведением:**
```bash
python alice_cli.py --play
```

**Одиночный вопрос Алисе:**
```bash
python alice_cli.py "Сколько километров до Луны?" -o answer.ogg --play
```

**Только текст (без скачивания аудио):**
```bash
python alice_cli.py "Сколько будет 123 * 45?" --no-audio
```

**Режим Алиса Про / YandexGPT (`--pro`):**
```bash
python alice_cli.py --pro --play
python alice_cli.py --pro "Напиши простой калькулятор на python" --no-audio
python alice_cli.py --pro "Придумай короткую историю про кота в космосе" -o story.ogg --play
```

**Прямой синтез речи (TTS) для произвольного текста:**
```bash
python alice_cli.py --tts "Привет! Это синтез речи голосом Алисы." -o tts.ogg --play
```

**Интерактивный TTS-режим (вводите текст — получаете озвучку):**
```bash
python alice_cli.py --tts --play
```

**Выбор голоса:**
```bash
python alice_cli.py --tts "Проверка другого голоса" --voice ermil --play
```

## Флаги CLI

| Флаг | Описание |
|---|---|
| `prompt` | Текст запроса или фраза для `--tts` (если не указан — интерактивный режим) |
| `-c`, `--config` | Путь к конфигу (по умолчанию `alice_config.json` рядом со скриптом) |
| `-o`, `--output` | Имя выходного `.ogg` файла (по умолчанию `alice_reply.ogg` / `alice_reply_N.ogg`) |
| `--tts` | Режим прямого синтеза речи (`TTS.Generate`) без диалога |
| `--pro` | Режим Алиса Про / YandexGPT через бинарный протокол `b"AAPI"` |
| `--voice` | Голос TTS (по умолчанию `shitova.gpu`) |
| `--no-audio` | Не запрашивать аудиопоток в диалоге с Алисой |
| `--play` | Автоматически воспроизводить сохранённый `.ogg` |

## Доступные голоса (`--voice`)

Проверено через `TTS.Generate` на UniProxy (работает и в `--tts`, и в `--pro`, и в классическом режиме):

| Голос | Описание |
|---|---|
| `shitova.gpu` / `shitova` | Алиса (по умолчанию) |
| `oksana` | Женский |
| `jane` | Женский |
| `omazh` | Женский |
| `alyss` | Женский (en) |
| `zahar` | Мужской |
| `ermil` | Мужской |
| `anton_samokhvalov` | Мужской |
