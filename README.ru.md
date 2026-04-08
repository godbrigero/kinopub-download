# Kinopub Downloader

Скачивайте видео с Kino.pub через расширение Comet, а сам процесс загрузки будет продолжаться в фоне через локальный Python worker.

Проверено только в браузере Comet.

## Что Нужно

- Python 3
- `ffmpeg`, установленный и доступный из терминала
- браузер Comet
- активная сессия Kino.pub в Comet

## 1. Установка

Откройте Terminal и выполните:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 -m pip install -r requirements.txt
```

## 2. Запуск Worker

Оставьте эту команду запущенной в отдельном окне терминала:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 download_video.py serve
```

Если worker запущен правильно, в расширении будет показано `Worker · online`.

## 3. Загрузка Расширения В Comet

1. Откройте страницу расширений в Comet.
2. Включите `Developer Mode`.
3. Нажмите `Load unpacked`.
4. Выберите папку:

```text
/Users/godbrigero/Downloads/kinopub-download/extension
```

## 4. Как Скачать Видео

1. Откройте страницу фильма или серии на Kino.pub в Comet.
2. Откройте popup расширения `Kinopub Downloader`.
3. Дождитесь, пока информация о текущей странице загрузится.
4. Выберите нужную аудиодорожку.
5. Нажмите `Add To Queue`.

Подготовка обычно занимает около 5 секунд.

Держите popup открытым, пока элемент не появится во вкладке `Queue`. После этого popup можно закрыть, а элемент останется в очереди worker.

## 5. Как Смотреть Прогресс

Откройте расширение и перейдите во вкладку `Queue`.

По умолчанию очередь стоит на паузе.

Когда будете готовы, нажмите `Start Queue`.

После этого worker будет скачивать не больше 2 элементов одновременно.

Там можно:

- видеть активные загрузки
- видеть progress bar
- запускать и ставить очередь на паузу
- останавливать задание
- смотреть уже завершённые файлы

Пауза очереди не прерывает уже идущие загрузки. Она только не даёт стартовать новым.

## 6. Если Загрузку Нужно Возобновить

Иногда ссылка на поток устаревает. В этом случае элемент будет показан как `needs source tab`.

Чтобы возобновить:

1. Снова откройте ту же страницу на Kino.pub.
2. Откройте расширение на этой странице.
3. Нажмите `Resume Download`.

## 7. Куда Сохраняются Файлы

Файлы сохраняются сюда:

```text
/Users/godbrigero/Downloads/kinopub-download/downloads
```

Фильмы сохраняются в отдельную папку.

Пример:

```text
downloads/Movie Title (2026)/Movie Title (2026).mkv
```

Сериалы группируются по названию и сезону.

Пример:

```text
downloads/Show Title/Season 01/Show Title - S01E02 - Episode Name.mkv
```

## 8. Настройки

Кнопка `Settings` находится прямо внутри popup расширения.

Там можно изменить:

- адрес worker
- команду, которая показывается, если worker не запущен

Обычно значения по умолчанию менять не нужно.

## 9. Как Собрать Production-Пакет Расширения

Если вам нужна упакованная версия расширения, выполните:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 download_video.py build-extension
```

Будут созданы:

- production-копия расширения в `dist/kinopub-downloader-extension`
- zip-архив в `dist/kinopub-downloader-extension.zip`

Также можно указать свою папку для вывода:

```bash
python3 download_video.py build-extension --output-dir /path/to/output
```

## Быстрое Решение Проблем

Если popup показывает `Worker · offline`:

- убедитесь, что команда `python3 download_video.py serve` всё ещё запущена

Если текущая страница не распознаётся:

- один раз обновите страницу Kino.pub
- снова откройте popup

Если выбралась не та аудиодорожка:

- снова откройте страницу фильма
- выберите другую дорожку
- добавьте элемент в очередь заново
