# Практикум по развёртыванию SportsPulse

**Задача** — собрать один и тот же SportsPulse сначала в Minikube, затем в OpenShift Sandbox. У каждого стенда своя БД, свои ключи и своё имя ресурсов. Сохраните написанные YAML, результаты проверок и короткий журнал двух поломок, которые вы диагностировали и устранили.

Стартовый комплект содержит Service, PVC и PostgreSQL для Minikube. Миграции, API, фоновые процессы и внешний вход в приложение — ваша часть. Здесь используется обычный образ из `backend/Dockerfile` и та же точка входа, что на рабочем сайте.

Выполняйте команды в Bash из корня репозитория. На Windows откройте терминал WSL и перейдите в проект командой ниже. На Linux перейдите в каталог своего клона. Проверьте, что `python3`, `minikube`, `kubectl`, `docker` и `oc` доступны из этого терминала. Секреты храните в домашнем каталоге Linux.

```bash
# Путь к проекту в WSL
cd /mnt/c/Projects/sportspulse-demo
```

```text
браузер → Ingress или Route → Service API → Deployment API
                                           │
Job миграций и справочника ───────────┐    │
Deployment сборщика новостей ─────────┼────┴→ Service PostgreSQL → PostgreSQL → PVC
CronJob составов ──────────────────────┤
Deployment доставки (дополнительно) ────┘
```

## 1. Minikube

При использовании Docker Desktop запустите Linux engine и включите интеграцию с вашим дистрибутивом WSL. Перед запуском Minikube убедитесь, что `docker info` работает из того же терминала. Учебный профиль называется `sportnews-lab`.

```bash
docker info --format '{{.OSType}}'
minikube start -p sportnews-lab --driver=docker
kubectl --context=sportnews-lab create namespace sportnews-lab
minikube -p sportnews-lab image build -t sportnews-lab:01 backend
```

### База данных

Создайте отдельные файлы секретов вне Git. Генератор репозитория использует `SPORTNEWS_APP` для имени сервиса БД. Возьмите из него `db.env` и `auth.env`.

```bash
umask 077
minikube_secrets="$HOME/sportnews-lab-secrets/minikube"
SPORTNEWS_APP=lab python3 scripts/openshift_manifest.py secrets --directory "$minikube_secrets"
kubectl --context=sportnews-lab -n sportnews-lab create secret generic lab-db \
  --from-env-file="$minikube_secrets/db.env"
kubectl --context=sportnews-lab -n sportnews-lab create secret generic lab-auth \
  --from-env-file="$minikube_secrets/auth.env"
kubectl --context=sportnews-lab -n sportnews-lab apply -f deploy/lab/minikube/
kubectl --context=sportnews-lab -n sportnews-lab rollout status statefulset/lab-db --timeout=180s
kubectl --context=sportnews-lab -n sportnews-lab get pvc,endpointslice,pods
```

Должны появиться привязанный PVC, готовый `lab-db-0` и endpoint БД. Если PVC в `Pending`, проверьте StorageClass и события PVC. Если БД работает, а endpoint отсутствует, сравните selector Service с labels Pod. PostgreSQL остаётся внутри кластера.

### Соберите API

Пишите YAML в своём рабочем каталоге. Для каждого готового файла сначала выполните проверку на сервере, подставив путь к своему манифесту.

```bash
manifest="$HOME/sportnews-lab-manifests/minikube/migrate.yaml"
kubectl --context=sportnews-lab -n sportnews-lab apply --dry-run=server -f "$manifest"
```

| Что собрать | Условия приёмки |
|---|---|
| ConfigMap `lab-config` | `APP_ENV=staging`, `AUTH_ORIGIN=https://sportnews.test:8443`, `PUBLIC_HOSTS` содержит JSON-строку массива `["sportnews.test"]`. Значение Host для проб — `sportnews.test`. |
| Job `lab-migrate` | Образ `sportnews-lab:01`, `imagePullPolicy: IfNotPresent`, `envFrom` с `lab-db`, `restartPolicy: Never`, лимит попыток и времени. Команда `["sh", "-ec", "alembic upgrade head && python -m app.seed_reference"]`. Job завершился, в журнале есть результат загрузки справочника. |
| Deployment `lab-api` | Тот же образ и политика загрузки, `envFrom` с `lab-db`, `lab-auth`, `lab-config`. Используйте штатный CMD образа (порт 8000). Настройте requests/limits, readiness на `/health/ready` и liveness на `/health/live`. Обе пробы отправляют нужный Host. |
| Service `lab-api` | ClusterIP, порт сервиса 80, targetPort 8000. Должен появиться endpoint готового API. |
| PVC фотографий — отдельное упражнение | Установите `NEWS_PHOTO_DIR` в путь монтирования. Сначала проверьте простой запуск со штатным `/tmp`, затем добейтесь чтения и записи тома от UID процесса. С одним RWO-томом оставьте одну реплику и используйте `Recreate` для упражнений с обновлением. |

Запускайте API после успешной миграции. В одном терминале оставьте работать port-forward.

```bash
kubectl --context=sportnews-lab -n sportnews-lab port-forward svc/lab-api 8080:80
```

В другом терминале откройте корень проекта и запустите проверку.

```bash
python3 deploy/lab/smoke.py http://127.0.0.1:8080 --host sportnews.test
```

Проверка охватывает PostgreSQL, ревизию схемы, HTML, CSS, кириллический шрифт, каталог и ленту. Личный API отвечает 403 при прямом HTTP. Для проверки входа нужен HTTPS. Без SMTP и заполненного новостного источника ручная проверка ограничена гостевым каталогом и пустой лентой.

**Упражнение по HTTPS.** Поставьте Ingress-контроллер, используйте host `sportnews.test`, backend `lab-api:80` и Secret типа `kubernetes.io/tls` с локальным сертификатом на это имя. Для проверки из WSL пробросьте HTTPS-порт контроллера на `127.0.0.1:8443` и добавьте соответствие `127.0.0.1 sportnews.test` в `/etc/hosts` внутри WSL. Настройте прокси-заголовки Uvicorn от доверенного контроллера. Укажите PEM-файл своего CA. Гостевой запрос к личному API должен дать 401. Для эксперимента с SMTP используйте отдельного отправителя и свой тестовый ящик. [Драйвер Minikube](https://minikube.sigs.k8s.io/docs/drivers/docker/) · [Настройка почты SportsPulse](../../docs/email.md)

```bash
ca_file="$HOME/sportnews-lab-secrets/minikube/ca.pem"
python3 deploy/lab/smoke.py https://sportnews.test:8443 --ca-file "$ca_file"
```

### Подключите фоновые процессы

| Компонент | Команда и проверка |
|---|---|
| Сборщик новостей | Deployment с `python -m app.news.pipeline serve --sport hockey`, DB Secret и `APP_ENV=staging`. Проверьте записи циклов и `python -m app.news.pipeline status --sport hockey` внутри Pod. Для проверки реального источника добавьте `--telegram --allow-network --limit 300` на одном стенде за раз. Проверьте время последней успешной попытки и допуски источников. |
| Составы | CronJob `lab-rosters` с `python -m app.roster_worker once --network --daily --force --hours 24`, DB Secret и `APP_ENV=staging`. Поставьте `schedule: "0 4 * * *"`, `timeZone: Europe/Moscow`, `concurrencyPolicy: Forbid`. Создайте ручной Job командой ниже. Сверьте логи и `python -m app.roster_worker status`. При отказе внешнего источника зафиксируйте ошибку и время последнего успеха. |
| Доставка | Дополнительный Deployment с `python -m app.delivery.worker serve --telegram` и отдельным секретом учебного бота. Начните с `TELEGRAM_DELIVERY_ENABLED=false`. Проверяйте журнал и `python -m app.delivery.worker status`. Для отправки сводки подключите тот же секрет к API, настройте webhook `/api/v1/telegram/webhook` на HTTPS Route, свяжите свой чат через кабинет и включите доставку в конфигурации. |

```bash
kubectl --context=sportnews-lab -n sportnews-lab create job "lab-rosters-check-$(date +%s)" \
  --from=cronjob/lab-rosters
```

После тренировки профиль можно остановить командой `minikube stop -p sportnews-lab`. Так PVC сохранится для упражнений с восстановлением.

## 2. OpenShift Sandbox

Перенесите свои манифесты в учебный набор для Sandbox. В Sandbox может быть доступен только выданный проект, поэтому используйте имена с префиксом `lab-`, согласованные labels и отдельные Secret/PVC. Используйте учебный namespace или отдельный префикс в выданном проекте.

### Проект, секреты и образ

После входа через `oc` проверьте имя проекта и квоты. Выполняйте команды Sandbox в одном терминале. В новом терминале заново задайте переменные из нужного блока.

```bash
sandbox_ns="$(oc project -q)"
printf 'Проект Sandbox: %s\n' "${sandbox_ns:?Сначала войдите через oc и выберите проект}"
oc -n "$sandbox_ns" get quota,limitrange
```

Продолжайте после проверки имени проекта.

```bash
umask 077
sandbox_secrets="$HOME/sportnews-lab-secrets/sandbox"
SPORTNEWS_APP=lab python3 scripts/openshift_manifest.py secrets --directory "$sandbox_secrets"
oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" create secret generic lab-db \
  --from-env-file="$sandbox_secrets/db.env"
oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" create secret generic lab-auth \
  --from-env-file="$sandbox_secrets/auth.env"

oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" new-build --name=lab-app --binary --strategy=docker
oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" start-build lab-app --from-dir=backend --follow
sandbox_image="$(oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" \
  get istag lab-app:latest -o jsonpath='{.image.dockerImageReference}')"
printf 'Образ для Job и Deployment: %s\n' "${sandbox_image:?Дождитесь успешной сборки}"
```

Подставьте полученный digest в Job и Deployment. Если сборка упёрлась в квоту, посмотрите события Build и лимиты проекта.

### Route и запуск компонентов

Создайте Route `lab-api` на Service `lab-api` с edge TLS и перенаправлением HTTP на HTTPS. После применения Route получите значения для ConfigMap и проб.

```bash
route_host="$(oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" get route lab-api -o jsonpath='{.spec.host}')"
printf 'AUTH_ORIGIN=https://%s\nPUBLIC_HOSTS=["%s"]\n' "${route_host:?Сначала создайте Route}" "$route_host"
```

Используйте hostname Route в пробах. Для Uvicorn настройте доверие к прокси и ограничьте вход к API через NetworkPolicy по образцу проекта. После изменения ConfigMap обновите Pod, чтобы он получил новые переменные окружения.

Проверьте свои манифесты на сервере. Например, для Job миграций:

```bash
manifest="$HOME/sportnews-lab-manifests/sandbox/migrate.yaml"
oc -n "${sandbox_ns:?Сначала проверьте проект Sandbox}" apply --dry-run=server -f "$manifest"
```

Применяйте компоненты по порядку: БД, Job миграций, API, фоновые процессы. Проверьте БД и API под фактическими UID. Через `oc describe pod` разберите отказы SCC, ошибки подключения PVC и падения процесса. Убедитесь, что API читает статику и может записать файл в каталог фотографий. Подберите requests и limits с учётом квоты.

```bash
python3 deploy/lab/smoke.py "https://${route_host:?Сначала получите адрес Route}"
```

Откройте каталог в браузере. Пустая гостевая лента допустима для источников с ограничением MEMBER.

Если нужна подсказка, выведите [эталонный манифест](../../scripts/openshift_manifest.py) в терминал и сравните отдельные объекты со своими. У эталона PVC на 20 ГиБ, собственные имена и дополнительные зависимости. [Действующая инструкция OpenShift](../../docs/openshift.md)

```bash
SPORTNEWS_APP=lab python3 scripts/openshift_manifest.py render \
  --namespace "${sandbox_ns:?Сначала проверьте проект Sandbox}" \
  --host "${route_host:?Сначала получите адрес Route}" \
  --image "${sandbox_image:?Сначала соберите образ}"
```

## 3. Практика сопровождения

| Навык | Задание и результат |
|---|---|
| Диагностика Kubernetes | В учебном namespace по очереди поставьте неправильный selector Service, Host в readiness и имя образа. По `get endpointslice`, `describe pod`, Events и `logs --previous` отличите три причины и верните рабочую конфигурацию. |
| PostgreSQL и миграции | На учебной БД сделайте `pg_dump -Fc`. Восстановите архив в отдельную БД через `pg_restore`. Наведите на неё отдельный тестовый API, проверьте readiness, количество клубов и `alembic current`. Запишите время восстановления. |
| CI и контейнеры | На отдельной ветке расширьте [существующий workflow](../../.github/workflows/ci.yaml). Добавьте валидацию своих манифестов и проверку образа. Для SQL-тестов используйте `compose.test.yaml` и базу с суффиксом `_test`. Сохраните digest как результат сборки. |
| Релиз и откат | Измените заметную строку интерфейса, соберите новый тег, обновите Deployment, проверьте сайт и вернитесь к предыдущему digest. В обоих состояниях должен проходить smoke. Для упражнения с откатом образа выбирайте версии с одной ревизией схемы. |
| Мониторинг и нагрузка | В Minikube соберите длительность запросов и процент 5xx, а для воркеров — возраст последней успешной обработки. Прогоните k6 или Locust по публичному каталогу и ленте на нескольких ступенях нагрузки. Сопоставьте p95 с CPU, памятью и состоянием Pod. |
| Безопасность и конфигурация | Оставьте БД внутренним Service, запретите прямой доступ из постороннего учебного Pod с помощью NetworkPolicy и проверьте, что API продолжает работать. Поставьте Secret для SMTP только в API и научитесь обновлять его с контролируемым rollout. |
| Автоматизация | После ручной сборки оформите свои YAML в Kustomize base и два overlay. В Minikube меняются локальное имя образа и Ingress, в Sandbox — digest, Route и требования к ресурсам. Сравните результат `kubectl kustomize` перед применением. |

Итог практики — два развёртывания из одного исходного кода, манифесты с вашими решениями, проверенный откат и восстановление БД в отдельном окружении.
