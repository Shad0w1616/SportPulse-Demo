# SportsPulse в Minikube

Эта инструкция запускает полноценный API SportsPulse с PostgreSQL. Первый запуск создаёт БД, применяет миграции и загружает справочник клубов. Для просмотра каталога хватает HTTP через `port-forward`. Для проверки личного кабинета предусмотрен HTTPS через Ingress.

## Подготовьте Bash

На Windows откройте профиль своего дистрибутива WSL в Windows Terminal и запустите `bash`. Запустите Docker Desktop в режиме Linux-контейнеров и включите интеграцию с этим дистрибутивом. В WSL диск `C:` доступен по пути `/mnt/c`. Если в пути к репозиторию есть пробелы, заключите его в кавычки при переходе через `cd`. [Драйвер Docker для Minikube](https://minikube.sigs.k8s.io/docs/drivers/docker/)

В Linux или WSL перейдите в корень репозитория и выполните проверку. Первая строка должна вывести версию Bash, остальные — пути к программам. Minikube сам подберёт kubectl для своего кластера.

```bash
printf '%s\n' "${BASH_VERSION:?Откройте Bash}"
command -v minikube docker python3
```

## 1. Соберите образ и запустите приложение

```bash
(
  set -euo pipefail
  docker info --format '{{.OSType}}'
  minikube start -p sportnews-lab --driver=docker --keep-context
  minikube -p sportnews-lab image build -t sportspulse:minikube ./backend

  k=(minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab)
  "${k[@]}" create namespace sportnews-lab --dry-run=client -o yaml | "${k[@]}" apply -f -

  umask 077
  secrets_dir="$HOME/sportspulse-secrets/minikube"
  if [[ ! -s "$secrets_dir/db.env" || ! -s "$secrets_dir/auth.env" ]]; then
    SPORTNEWS_APP=lab python3 scripts/openshift_manifest.py secrets --directory "$secrets_dir"
  fi
  for component in db auth; do
    existing=$("${k[@]}" get secret "lab-$component" --ignore-not-found -o name)
    if [[ -z "$existing" ]]; then
      "${k[@]}" create secret generic "lab-$component" --from-env-file="$secrets_dir/$component.env"
    fi
  done

  "${k[@]}" apply -f deploy/minikube/database/
  "${k[@]}" rollout status statefulset/lab-db --timeout=180s
  migration=$("${k[@]}" create -f deploy/minikube/migrate.yaml -o name)
  if ! "${k[@]}" wait --for=condition=complete "$migration" --timeout=270s; then
    "${k[@]}" describe "$migration"
    "${k[@]}" logs "$migration" --all-containers=true
    exit 1
  fi
  "${k[@]}" logs "$migration"
  "${k[@]}" apply -k deploy/minikube/app
  "${k[@]}" rollout status deployment/lab-api --timeout=180s
  "${k[@]}" rollout status deployment/lab-news --timeout=180s
  "${k[@]}" get pods,svc,pvc,cronjob
)
```

Секреты остаются в домашнем каталоге и переиспользуются при повторном запуске. Сохраняйте пароль БД, пока используется тот же PVC. PostgreSQL хранит данные на томе; фото кешируются внутри Pod API и будут загружены заново после его замены.

## 2. Откройте сайт и проверьте готовность

В первом терминале оставьте открытым проброс порта.

```bash
minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab port-forward svc/lab-api 8080:80
```

Откройте [каталог на localhost](http://localhost:8080/#catalog). Во втором терминале проверьте API.

```bash
python3 deploy/lab/smoke.py http://localhost:8080
```

Карточки клубов доступны сразу. Лента сначала может быть пустой. `/health/ready` проверяет БД и ревизию Alembic. Личный API по прямому HTTP возвращает 403. По HTTPS запрос гостя возвращает 401.

Если порт занят, пробросьте, например, `18080:80` и замените порт в браузере и команде проверки.

## 3. Подключите HTTPS через Ingress

Нужны Helm и OpenSSL. Добавьте запись `127.0.0.1 sportspulse.test` в файл `/etc/hosts` машины, где запускаете smoke-проверку. Для браузера Windows при запуске Minikube в WSL добавьте ту же запись в файл hosts Windows и проверьте, что Windows видит проброшенный из WSL порт.

```bash
(
  set -euo pipefail
  k=(minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab)

  helm repo add traefik https://traefik.github.io/charts --force-update
  helm upgrade --install traefik traefik/traefik \
    --kube-context sportnews-lab --namespace sportnews-ingress --create-namespace \
    --version 43.2.0 -f deploy/minikube/https/traefik-values.yaml \
    --wait --timeout 5m

  umask 077
  tls_dir="$HOME/sportspulse-secrets/minikube-tls"
  mkdir -p "$tls_dir"
  if [[ ! -s "$tls_dir/tls.crt" || ! -s "$tls_dir/tls.key" ]]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 90 \
      -subj '/CN=sportspulse.test' -addext 'subjectAltName=DNS:sportspulse.test' \
      -keyout "$tls_dir/tls.key" -out "$tls_dir/tls.crt"
  fi
  "${k[@]}" create secret tls lab-tls --cert="$tls_dir/tls.crt" --key="$tls_dir/tls.key" \
    --dry-run=client -o yaml | "${k[@]}" apply -f -

  "${k[@]}" apply -k deploy/minikube/https
  pod_cidr=$("${k[@]}" get nodes -o jsonpath='{.items[0].spec.podCIDR}')
  "${k[@]}" set env deployment/lab-api "FORWARDED_ALLOW_IPS=${pod_cidr:?Pod CIDR не найден}"
  "${k[@]}" rollout status deployment/lab-api --timeout=180s
  "${k[@]}" get ingress
)
```

Traefik завершает TLS и передаёт схему HTTPS приложению. В этом одноузловом профиле Uvicorn доверяет прокси-заголовкам из подсети Pod. Подсеть подходит для выделенного локального кластера. [Установка Traefik](https://doc.traefik.io/traefik/getting-started/kubernetes/) · [Настройки Uvicorn](https://www.uvicorn.org/settings/)

В первом терминале пробросьте HTTPS-порт Traefik.

```bash
minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-ingress port-forward svc/traefik 8443:443
```

Во втором запустите проверку, передав локальный сертификат. Чтобы открыть сайт без предупреждений браузера, добавьте этот сертификат в доверенные на машине с браузером.

```bash
python3 deploy/lab/smoke.py https://sportspulse.test:8443 \
  --ca-file "$HOME/sportspulse-secrets/minikube-tls/tls.crt"
```

## 4. Подключите внешние сервисы при необходимости

Выполняйте блоки по отдельности. Для каждого используйте отдельные учебные учётные данные. После повторного применения базовых манифестов верните нужные настройки воркеров.

- **Почта.** Создайте `lab-smtp` из собственного env-файла. API подключает этот Secret при запуске. Используйте адрес подтверждённого отправителя и HTTPS. [Параметры SMTP](../../docs/email.md)
- **Новости.** Deployment `lab-news` запускается локально. Для опроса Telegram явно добавьте флаги `--telegram --allow-network` в команду. Источники с ограничением MEMBER видны подтверждённым участникам.
- **Составы.** CronJob изначально приостановлен. Можно проверить один запуск вручную, а затем включить ежедневное обновление в 04:00 по Москве.
- **Доставка.** Deployment `lab-delivery` имеет ноль реплик. Для отправки создайте `lab-telegram`, подключите свой бот и доступный Telegram HTTPS webhook, затем запустите одну реплику. Локальный `sportspulse.test` недоступен Telegram. [Контракт API](../../docs/api-contract.md)

```bash
k=(minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab)
```

### SMTP

```bash
"${k[@]}" create secret generic lab-smtp --from-env-file="$HOME/sportspulse-secrets/smtp.env"
"${k[@]}" rollout restart deployment/lab-api
```

### Сбор Telegram-публикаций

```bash
"${k[@]}" patch deployment lab-news --type=strategic -p \
  '{"spec":{"template":{"spec":{"containers":[{"name":"news","command":["python","-m","app.news.pipeline","serve","--sport","hockey","--telegram","--allow-network","--limit","300"]}]}}}}'
```

### Обновление составов

```bash
roster_job="lab-rosters-check-$(date +%s)"
"${k[@]}" create job "$roster_job" --from=cronjob/lab-rosters
"${k[@]}" wait --for=condition=complete "job/$roster_job" --timeout=930s &&
  "${k[@]}" logs "job/$roster_job" &&
  "${k[@]}" patch cronjob lab-rosters --type=merge -p '{"spec":{"suspend":false}}'
```

### Доставка Telegram

После настройки внешнего webhook в env-файле задайте `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET` и `TELEGRAM_DELIVERY_ENABLED=true`. Если нужны сводки со ссылками, укажите `TELEGRAM_DIGEST_MODE=link` и используйте доступный получателям `AUTH_ORIGIN`.

```bash
"${k[@]}" create secret generic lab-telegram --from-env-file="$HOME/sportspulse-secrets/telegram.env"
"${k[@]}" rollout restart deployment/lab-api
"${k[@]}" scale deployment/lab-delivery --replicas=1
"${k[@]}" rollout status deployment/lab-delivery --timeout=180s
```

## 5. Обновите образ

При изменении кода соберите образ и запустите Job миграций перед перезапуском API. Эти команды пригодятся и после настройки HTTPS: они используют текущие Ingress и ConfigMap. Для миграций с изменением схемы сначала сделайте резервную копию БД. [Порядок обновления и отката](../../docs/openshift.md)

```bash
(
  set -euo pipefail
  k=(minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab)
  minikube -p sportnews-lab image build -t sportspulse:minikube ./backend
  migration=$("${k[@]}" create -f deploy/minikube/migrate.yaml -o name)
  "${k[@]}" wait --for=condition=complete "$migration" --timeout=270s
  "${k[@]}" rollout restart deployment/lab-api deployment/lab-news
  "${k[@]}" rollout status deployment/lab-api --timeout=180s
  "${k[@]}" rollout status deployment/lab-news --timeout=180s
)
```

Если отдельно включали `lab-delivery`, перезапустите и его. Новые задания CronJob запустятся с собранным образом.

## 6. Посмотрите логи и остановите стенд

```bash
k=(minikube -p sportnews-lab kubectl -- --context=sportnews-lab -n sportnews-lab)
"${k[@]}" get pods,jobs,pvc,events
"${k[@]}" logs deployment/lab-api --tail=80
"${k[@]}" logs deployment/lab-news --tail=80
"${k[@]}" exec deployment/lab-news -- python -m app.news.pipeline status --sport hockey
minikube stop -p sportnews-lab
```

При `ErrImageNeverPull` проверьте образ командой `minikube -p sportnews-lab image ls`. При `Pending` у PVC проверьте StorageClass и события. При ошибке 400 после переключения на Ingress проверьте hostname в адресе, настройках и пробах. После `minikube stop` том PostgreSQL сохраняется. Инструкция для второго окружения находится в [руководстве OpenShift](../../docs/openshift.md).
