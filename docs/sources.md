# Права и происхождение источников

22.11.2026 клубный пул Telegram дополнен 66 каналами для 22 клубов.
У каждого нового канала проверены публичная лента, тематика и аудитория
от 1000 подписчиков. Список, счётчики и дата проверки —
[в отчёте по каналам](telegram-channels.md). Привязка к командам, допуски
MEMBER и отдельные ограничения доставки сохранены. Смешанные спортивные
каналы принимаются только с хоккейным контекстом публикации.

Дополнение 19.11.2026: мобильная выдача содержит устаревшие привязки клубов.
Для участников подтверждённого обмена первичным источником служит сообщение
КХЛ от 18.11.2026: https://www.khl.ru/news/2026/11/18/568731.html.
Проверенные фактические переходы учитываются отдельно от передачи прав;
свидетельства и даты хранятся в `verified-roster-transfers.json`. Сетевая
доступность API не приравнивается к фактической свежести состава.

19.11.2026 для ежедневных составов выбран отдельный публичный JSON-сервис
мобильных данных: `https://khl.api.webcaster.pro/api/khl_mobile/teams_v2.json`
и `players_v2_light.json`, параметр `locale=ru`. Проверены HTTP 200 для robots,
команд и игроков, 22 клуба и 590 действующих игроков; свободные агенты исключены.
robots.txt разрешает запросы используемого User-Agent `SportsPulse/0.1`.
Источник не требует ключа. Документированная квота не установлена: приложение
ограничено одним нормальным сбором в сутки и ограниченными повторами с Retry-After.
Это отдельный API, а не обход отказа `www.khl.ru`. Хранятся минимальные
профессиональные сведения для подтверждённых аккаунтов; разрешение на открытое
переиздание/рассылку не заявляется. Детали — [ежедневные составы](rosters.md).

Ниже сохранены результаты проверки источников от 16.11.2026. Это исторические
наблюдения, а не новые разрешения на сбор, показ или рассылку.
Публичность приложения не меняет условия правообладателей.

Поля `local_only`, состояние LOCAL_ONLY и `allow_store/display/delivery` —
ограничения данных общей схемы. PUBLIC видит разрешённые публичные материалы;
MEMBER даёт подтверждённому аккаунту доступ к сохранённым наблюдениям и подборкам.
DELIVERY и EXPORT не наследуют этот допуск. Существующий сборщик соблюдает
отказы, robots, Retry-After и ограничения частоты. Новые источники требуют
проверки официального API/лицензии и фиксации условий.

| Candidate / data | Exact public endpoint | Technical feasibility observed | Published access / content terms checked 2026-11-16 | Automated use permitted? | Attribution, retention, auth/quotas | Risk and decision |
|---|---|---|---|---|---|---|
| KHL official news and league catalog | News: <https://www.khl.ru/news/>; club directory: <https://www.khl.ru/clubs/> | Both public pages render in the research browser and expose news/catalog content. No feed/API endpoint or automated request was tested. | [KHL site terms](https://www.khl.ru/upload/documents/terms_of_use_ru.pdf), especially §§4.1–4.2: site materials are protected; reproduction, distribution, publication or public presentation requires prior written company consent. | **No / HOLD.** No API or explicit automated-access permission found during this review; written permission is needed before reuse. | Terms do not state an ingestion quota, API credentials, or a metadata retention license. Attribution requirements must be agreed with KHL. | Strong candidate for authoritative KHL catalog/news, but copyright and automation permission are not granted by public visibility. Contact KHL rights holder. |
| Sport-Express hockey RSS | RSS directory: <https://www.sport-express.ru/company/rss/>; advertised hockey feed: <https://www.sport-express.ru/services/materials/news/hockey/se/> | RSS directory renders and explicitly advertises a hockey RSS feed. Following its link reached an XML response type (`application/xml`), which the research browser could not parse; feed contents and cadence therefore remain unverified. No polling was performed. | [User agreement / legal rules](https://www.sport-express.ru/company/usematerial/): states that use of robots or automated means to access the site requires written administration permission; intellectual-property content may not be reused without prior permission unless expressly stated. Direct page fetch returned 403 in the research browser; the published text was available in search indexing. | **No / HOLD.** An advertised RSS feed is not, by itself, confirmation that automated ingestion or onward display is licensed. Ask the publisher to confirm that the hockey feed may be polled and its fields retained/displayed. | RSS is presented as announcements of new materials. No public quota, authentication scheme, retention duration, or reuse license for feed items was found. Attribute to Sport-Express and link originals if later authorized. | Best technical candidate for a news feed; legal scope is unclear and robot access is explicitly permission-gated. Do not fetch until written permission or a feed license is confirmed. |
| ХК «Спартак» official roster/staff and news | Roster: <https://spartak.ru/team/?lang=ru>; staff: <https://spartak.ru/trainers/>; copyright page: <https://shop.spartak.ru/about/copyright/> | Official roster and staff pages are publicly indexed/rendered in the research browser; club news is available under <https://spartak.ru/news/>. No automated endpoint or request was tested. | [Club copyright notice](https://shop.spartak.ru/about/copyright/) says site materials are exclusive-rights objects, automated extraction by services is prohibited without official permission, and citation of official club announcements requires a direct link to spartak.ru. | **No / HOLD** for automated extraction. Contact the club for explicit permission/API or a roster data license. | Direct linking is required when citing official announcements. No API, quota, or retention license was found. For people data, limit any future import to fields and purposes explicitly permitted by the club and applicable rules. | Excellent authoritative candidate for the Phase-1 real club entity and future roster verification, but its notice expressly disallows automated extraction absent official permission. |
