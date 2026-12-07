# Proxmox Manager

Self-hosted веб-панель для управления Proxmox VE, виртуальными машинами, обновлениями и автоматизацией с помощью Ansible и Bash.

Интерфейс доступен на русском и английском языках. Язык можно переключить в панели; язык по умолчанию задаётся переменной `VITE_DEFAULT_LANGUAGE` в `.env` (`ru` или `en`). 

## Возможности

- Обзор узла Proxmox, ресурсов и виртуальных машин; запуск, остановка, перезапуск, удаление и преобразование остановленной VM в шаблон.
- Создание VM с настройкой VMID, IP, CPU, памяти, диска, cloud-init, swap, пакетов и, при необходимости, ISO.
- Создание VM из Proxmox-шаблона с поддержкой чистого диска.
- Инвентаризация VM, поиск и сортировка.
- Обновление пакетов гостевых систем и Proxmox VE с логом выполнения, итоговой информацией о версиях и проверкой необходимости перезагрузки.
- Обновление пакетов Ubuntu, Debian и Astra Linux. Для Ubuntu также доступен переход на следующий LTS-выпуск. Сценарий Astra обновляет пакеты из настроенных репозиториев, но не выполняет переход на другой выпуск Astra.
- Запуск Bash-скриптов на выбранных работающих VM или на узле Proxmox; вывод результата и лог доступны в интерфейсе.
- Редактор Ansible playbook-ов и Bash-скриптов, управление файлами и папками.
- История задач, потоковые логи, роли пользователей и настройка разрешений.
- Хранение конфигурации Proxmox и секретов в PostgreSQL; секреты панели шифруются ключом Fernet.

## Требования

- Linux-машина, на которой установлен Docker Engine и Docker Compose plugin.
- Доступ с Docker-машины к Proxmox VE по HTTPS/API и SSH.
- Proxmox API-токен с правами, необходимыми для операций, которые будут выполняться панелью.
- Для клонирования VM — подготовленный QEMU-шаблон Proxmox с VMID в диапазоне `9000–9999` (начинается на `9`). Шаблон должен быть помечен как Template в Proxmox и доступен выбранному узлу/хранилищу.

Выберите этот источник в режиме **Создать VM → VM на основе шаблона**. Панель резервирует VMID диапазона `9000–9999` для шаблонов и VM, создаваемых на их основе; для обычных VM используется другой диапазон.

## Настройка переменных окружения

Скопируйте пример и откройте файл для редактирования:

```bash
cp .env.example .env
nano .env
```

Сгенерируйте значения по очереди:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
```

Вставьте результаты соответственно в `SECRET_KEY`, `ENCRYPTION_KEY` и `POSTGRES_PASSWORD`. Один и тот же пароль базы данных укажите в `POSTGRES_PASSWORD` и внутри `DATABASE_URL`. Также задайте непустой пароль администратора:

```dotenv
SECRET_KEY=сюда_первое_значение
ENCRYPTION_KEY=сюда_второе_значение
ADMIN_USERNAME=admin
ADMIN_PASSWORD=задайте_свой_пароль
POSTGRES_PASSWORD=сюда_третье_значение
DATABASE_URL=postgresql+psycopg://proxmox:сюда_третье_значение@db:5432/proxmox
```

Остальные параметры, например `REDIS_URL`, `ANSIBLE_ROOT`, `MAX_PARALLEL_JOBS` и `VITE_DEFAULT_LANGUAGE`, уже имеют значения по умолчанию в `.env.example`. Можно оставить их без изменений.

Не публикуйте `.env`, приватные SSH-ключи и секреты в Git. Сохраните `ENCRYPTION_KEY`: без него невозможно расшифровать сохранённые в базе токены и ключи. Резервируйте ключ вместе с базой данных.

## SSH-ключ для узла Proxmox

Создайте ключ в PEM-формате **на Linux-машине, где запущен проект**:

```bash
ssh-keygen -t rsa -b 3072 -m PEM -f ~/.ssh/proxmox_manager_ansible -N ""
```

Добавьте публичную часть на Proxmox. Замените пользователя и адрес на свои:

```bash
ssh-copy-id -i ~/.ssh/proxmox_manager_ansible.pub proxmox-admin@192.168.0.165
```

Проверьте подключение с этой же Linux-машины(после пропишите exit):

```bash
ssh -i ~/.ssh/proxmox_manager_ansible -o IdentitiesOnly=yes proxmox-admin@192.168.0.165
```
```bash
exit
```

После успешной проверки откройте **Настройки → Подключение Proxmox** и вставьте содержимое приватного ключа с сервера где установлен ProxmoxManager:

```bash
cat ~/.ssh/proxmox_manager_ansible
```

Вставьте полный текст от `-----BEGIN RSA PRIVATE KEY-----` до `-----END RSA PRIVATE KEY-----`, без кавычек и Markdown-ограждений. Приватный ключ хранится в базе в зашифрованном виде; worker временно записывает его в файл только на время выполнения задачи.

## Запуск

Из корневой папки проекта выполните:

```bash
docker compose up -d --build
```

Если пользователь Linux не входит в группу Docker, добавьте `sudo`:

```bash
sudo docker compose up -d --build
```

Проверьте состояние контейнеров:

```bash
docker compose ps
docker compose logs -f api worker
```

Откройте панель по адресу `http://АДРЕС_СЕРВЕРА:8080`. API доступен на порту `8001`; документация API — `http://АДРЕС_СЕРВЕРА:8001/docs`.

Для остановки контейнеров используйте `docker compose down`. Не добавляйте `-v`, если не хотите удалить том PostgreSQL с данными.

## Первичная настройка панели

Войдите, используя `ADMIN_USERNAME` и `ADMIN_PASSWORD` из `.env`. Затем в **Настройки → Подключение Proxmox** заполните:

| Поле | Что указать |
| --- | --- |
| URL Proxmox | Адрес API, например `https://192.168.0.165:8006` |
| SSH узел | IP-адрес или имя узла, доступное из контейнера; используется для SSH и Ansible |
| Узел Proxmox | Точное имя узла из Proxmox, например `pve-node` |
| API пользователь | Пользователь, которому принадлежит API-токен, например `root@pam` |
| SSH пользователь | Linux-пользователь на узле Proxmox, например `proxmox-admin` |
| ID токена и секрет токена | ID и секрет созданного в Proxmox API-токена |
| SSH приватный ключ | Полное содержимое созданного выше приватного ключа |
| Пароль sudo для Ansible | Пароль SSH-пользователя, если для sudo на узле требуется пароль |

Нажмите проверку подключения и сохраните настройки. Для самоподписанного сертификата Proxmox отключите проверку TLS-сертификата в настройках. В обычной сети предпочтительно установить доверенный сертификат и оставить проверку включённой.

### Создание пользователя и API-токена в Proxmox

Создайте отдельную учётную запись для панели, чтобы не использовать личный аккаунт:

1. В веб-интерфейсе Proxmox выберите **Datacenter → Permissions → Users → Add**.
2. Укажите имя, например `proxmox-manager`, выберите realm **Proxmox VE authentication server (pve)** и задайте пароль. Получится пользователь `proxmox-manager@pve`.
3. Откройте **Datacenter → Permissions → API Tokens → Add**. Выберите пользователя `proxmox-manager@pve`, задайте Token ID, например `manager`, и оставьте включённым **Privilege Separation**.
4. Скопируйте показанный Proxmox **Secret** сразу после создания токена: повторно посмотреть его нельзя. Идентификатор токена будет `proxmox-manager@pve!manager`.
5. В **Datacenter → Permissions** добавьте разрешение для пользователя: Path `/`, User `proxmox-manager@pve`, Role `PVEAdmin`, Propagate включён.
6. Добавьте ещё одно разрешение для API-токена: Path `/`, API Token `proxmox-manager@pve!manager`, Role `PVEAdmin`, Propagate включён.
7. В настройках панели заполните **API пользователь** значением `proxmox-manager@pve`, **ID токена** — `manager`, **Секрет токена** — скопированным секретом.

При включённом **Privilege Separation** эффективные права токена ограничены одновременно правами владельца и ACL самого токена, поэтому разрешение назначается обоим. Роль `PVEAdmin` на пути `/` разрешает управление VM и хранилищами во всём кластере и является широким доступом. Для более строгой модели создайте собственную роль с нужными привилегиями и ограничьте Path конкретными узлами, VM и хранилищами; затем проверьте все используемые функции панели. Подробнее: [Proxmox VE Administration Guide — API tokens and permissions](https://pve.proxmox.com/pve-docs/pve-admin-guide.pdf).

Чтобы обновлять или запускать скрипты на гостевых VM, настройте для них SSH-доступ в разделе **Настройки → SSH-учётные данные VM** либо через форму настройки SSH в соответствующем разделе. Укажите IP, SSH-пользователя и пароль или закрытый ключ для выбранных VM. Убедитесь, что эти данные разрешают вход на саму VM.

## Шаблон VM с VMID 9***

Для клонирования подготовьте в Proxmox QEMU VM, настройте её и преобразуйте в Template. Назначьте ей VMID от `9000` до `9999`; такие VMID панель использует для поиска источников шаблона и резервирует этот диапазон в интерфейсе.

Шаблон должен находиться на доступном узлу хранилище. Проверьте, что API-токен имеет доступ к VM и хранилищу, а настройки Proxmox и SSH заполнены. После этого выберите **Создать VM → VM на основе шаблона** и укажите источник из списка.

## Обновления и выполнение сценариев

### Обновление систем

В разделе **Обновления** выберите гостевые VM или узел Proxmox и нужное действие:

- **Обновление пакетов** устанавливает доступные пакетные обновления. Для гостевых систем поддерживаются Ubuntu, Debian и Astra Linux.
- **Обновление ОС** для Ubuntu выполняет переход на следующий доступный LTS-выпуск. Для Astra Linux текущий сценарий обновляет пакеты из настроенных репозиториев, но не меняет выпуск системы.
- **Обновление Proxmox VE** обновляет пакеты из репозиториев, настроенных на узле.

Для гостевых VM Ansible подключается по SSH с сохранёнными учётными данными. Для операций на Proxmox используются SSH-настройки узла. Логи отображаются по мере выполнения; в итоговом сообщении выводятся результат, время и необходимость перезагрузки. Некоторые действия могут перезагрузить гостевую VM, если система сообщает о необходимости.

### Ansible playbook-и и Bash-скрипты

В разделе **Сценарии и скрипты** можно создавать и редактировать папки и файлы. Ansible playbook-и сохраняются в дереве `ansible/`; редактор запускает поддерживаемые YAML playbook-и. Bash-скрипты, которые должны появляться в разделе **Скрипты**, сохраняйте в `ansible/Bash/` или её подпапках.

В разделе **Скрипты** выберите Bash-файл, одну или несколько работающих VM либо узел Proxmox и запустите выполнение. Перед первым запуском на VM сохраните её SSH-доступ в панели. Результат команды, STDOUT и ошибки выполнения показываются в журнале задачи.

Playbook-и и скрипты выполняются с доступом, заданным SSH-учётными данными и `become` внутри playbook-а. Запускайте только файлы, содержимому которых доверяете.

## Основные сервисы и порты

| Сервис | Назначение | Порт на хосте |
| --- | --- | --- |
| `web` | Веб-интерфейс | `8080` |
| `api` | REST API и WebSocket логов | `8001` |
| `worker` | Выполнение Ansible через Celery | Внутренний |
| `db` | PostgreSQL | `5432` |
| `redis` | Очередь задач и поток логов | Внутренний |

Не открывайте PostgreSQL и API наружу без необходимости. Настройте firewall, используйте уникальные секреты и ограничьте Proxmox API-токен минимально необходимыми правами.

## Языки интерфейса

Доступны **Русский** и **English**. Можно выбрать язык в верхней панели после входа или на экране входа. Язык по умолчанию для новых браузеров задаётся в `.env`:

```dotenv
VITE_DEFAULT_LANGUAGE=en
```

После изменения пересоберите веб-сервис:

```bash
docker compose up -d --build web
```

Ранее сохранённый выбор языка в браузере имеет приоритет над значением по умолчанию.

---

# Proxmox Manager

A self-hosted web panel for managing Proxmox VE, virtual machines, updates, and automation with Ansible and Bash.

The interface supports Russian and English. You can switch languages in the panel. The default language is configured with `VITE_DEFAULT_LANGUAGE` in `.env` (`ru` or `en`). A language previously saved in the browser takes precedence.

## Features

- Overview of Proxmox nodes, resources, and VMs; start, stop, restart, delete, and convert a stopped VM into a template.
- Create VMs with configurable VMID, IP address, CPU, memory, disk, cloud-init, swap, packages, and optional ISO.
- Create VMs by cloning an existing Proxmox template, including the clean-disk option.
- VM inventory with search and sorting.
- Update guest systems and Proxmox VE packages. Task logs, version summaries, and reboot-required status are shown in the interface.
- Update packages on Ubuntu, Debian, and Astra Linux. Ubuntu can also be upgraded to the next available LTS release. The current Astra workflow updates packages from configured repositories; it does not perform a release upgrade.
- Run Bash scripts on selected running VMs or on the Proxmox node and view command output and logs.
- Edit Ansible playbooks and Bash scripts, and manage files and folders.
- Task history, streaming logs, user roles, and configurable permissions.
- Store Proxmox configuration and secrets in PostgreSQL. Panel secrets are encrypted with a Fernet key.

## Requirements

- A Linux machine with Docker Engine and the Docker Compose plugin.
- Network connectivity from the Docker host to Proxmox VE over HTTPS/API and SSH.
- A Proxmox API token with permissions for the operations you want the panel to perform.
- To clone VMs, a prepared QEMU template in Proxmox with a VMID in the `9000–9999` range (starting with `9`). The VM must be marked as a Proxmox Template and be accessible to the selected node and storage.

Select the template in **Create VM → VM based on a template**. The panel reserves VMIDs `9000–9999` for templates and VMs created from templates; regular VMs use a different range.

## Configure environment variables

Copy the example file and edit it:

```bash
cp .env.example .env
nano .env
```

Generate the values in order:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
```

Use the outputs for `SECRET_KEY`, `ENCRYPTION_KEY`, and `POSTGRES_PASSWORD`, respectively. Use the same database password in both `POSTGRES_PASSWORD` and `DATABASE_URL`. Set a unique administrator password as well:

```dotenv
SECRET_KEY=first_generated_value
ENCRYPTION_KEY=second_generated_value
ADMIN_USERNAME=admin
ADMIN_PASSWORD=choose_a_strong_password
POSTGRES_PASSWORD=third_generated_value
DATABASE_URL=postgresql+psycopg://proxmox:third_generated_value@db:5432/proxmox
```

Other variables, including `REDIS_URL`, `ANSIBLE_ROOT`, `MAX_PARALLEL_JOBS`, and `VITE_DEFAULT_LANGUAGE`, have defaults in `.env.example` and can usually be left unchanged.

Never publish `.env`, private SSH keys, or secrets to Git. Keep a backup of `ENCRYPTION_KEY`: without it, secrets stored in the database cannot be decrypted. Back up this key together with the database.

## Create an SSH key for the Proxmox node

Create a PEM-format key **on the Linux machine running the project**:

```bash
ssh-keygen -t rsa -b 3072 -m PEM -f ~/.ssh/proxmox_manager_ansible -N ""
```

Install its public key on Proxmox. Replace the example user and address with yours:

```bash
ssh-copy-id -i ~/.ssh/proxmox_manager_ansible.pub proxmox-admin@192.168.0.165
```

Test the connection from the same Linux machine:

```bash
ssh -i ~/.ssh/proxmox_manager_ansible -o IdentitiesOnly=yes proxmox-admin@192.168.0.165
```

After the connection succeeds, open **Settings → Proxmox connection** and paste the private key:

```bash
cat ~/.ssh/proxmox_manager_ansible
```

Paste the complete text from `-----BEGIN RSA PRIVATE KEY-----` to `-----END RSA PRIVATE KEY-----`, without quotes or Markdown fences. The key is stored encrypted in the database; the worker writes it to a temporary file only while a task is running.

## Start the application

From the project root, run:

```bash
docker compose up -d --build
```

If your Linux user is not in the Docker group, use `sudo`:

```bash
sudo docker compose up -d --build
```

Check the containers:

```bash
docker compose ps
docker compose logs -f api worker
```

Open the panel at `http://SERVER_ADDRESS:8080`. The API is exposed on port `8001`; API documentation is available at `http://SERVER_ADDRESS:8001/docs`.

Stop the containers with `docker compose down`. Do not add `-v` unless you intend to delete the PostgreSQL data volume.

## Configure the panel

Sign in with `ADMIN_USERNAME` and `ADMIN_PASSWORD` from `.env`. Then open **Settings → Proxmox connection** and fill in:

| Field | Value |
| --- | --- |
| Proxmox URL | API address, for example `https://192.168.0.165:8006` |
| SSH host | Node IP address or hostname reachable from the container |
| Proxmox node | Exact Proxmox node name, for example `pve-node` |
| API user | Owner of the API token, for example `proxmox-manager@pve` |
| SSH user | Linux account on the Proxmox node, for example `proxmox-admin` |
| Token ID and token secret | ID and secret of the API token created in Proxmox |
| SSH private key | Full contents of the PEM private key created above |
| Ansible sudo password | SSH user's password, if sudo on the node requires one |

Test the connection and save the settings. For a self-signed Proxmox certificate, disable TLS certificate verification in the settings. In a normal network, use a trusted certificate and keep verification enabled.

### Create a Proxmox API user and token

Create a dedicated account for the panel instead of using your personal account:

1. In the Proxmox web interface, open **Datacenter → Permissions → Users → Add**.
2. Enter a username such as `proxmox-manager`, select the **Proxmox VE authentication server (pve)** realm, and set a strong password. The user ID will be `proxmox-manager@pve`.
3. Open **Datacenter → Permissions → API Tokens → Add**. Select `proxmox-manager@pve`, set a Token ID such as `manager`, and leave **Privilege Separation** enabled.
4. Copy the displayed token **Secret** immediately after creation. Proxmox will not show it again. The token ID is `proxmox-manager@pve!manager`.
5. Under **Datacenter → Permissions**, add a permission for the user: Path `/`, User `proxmox-manager@pve`, Role `PVEAdmin`, with Propagate enabled.
6. Add another permission for the API token: Path `/`, API Token `proxmox-manager@pve!manager`, Role `PVEAdmin`, with Propagate enabled.
7. In the panel settings, enter `proxmox-manager@pve` as **API user**, `manager` as **Token ID**, and the copied value as **Token secret**.

With **Privilege Separation** enabled, the token's effective privileges are limited by both the owner's permissions and the token's ACL, so grant access to both. `PVEAdmin` at path `/` provides broad management access across the cluster. For a stricter setup, create a custom role and limit its path to the required nodes, VMs, and storage; then verify every panel operation. See the [Proxmox VE Administration Guide](https://pve.proxmox.com/pve-docs/pve-admin-guide.pdf).

To update or run scripts on guest VMs, configure their SSH access in **Settings → VM SSH credentials** or in the SSH setup form in the relevant section. Provide each VM's IP, SSH username, and password or private key. Make sure the credentials permit SSH login to the guest itself.

## VM template with a 9*** VMID

Prepare a QEMU VM in Proxmox, configure it, and convert it to a Template. Assign it a VMID from `9000` to `9999`. The panel uses this range to find template sources and reserves it for templates and template-based VMs.

The template must be on storage accessible to the node. Make sure the API token can access the VM and storage, and that the Proxmox and SSH settings are configured. Then select the source in **Create VM → VM based on a template**.

## Updates and automation

### System updates

In **Updates**, select guest VMs or the Proxmox node and choose an operation:

- **Update packages** installs available package updates. Guest package updates support Ubuntu, Debian, and Astra Linux.
- **Upgrade OS** upgrades Ubuntu to the next available LTS release. For Astra Linux, the current workflow updates packages from configured repositories but does not change the OS release.
- **Update Proxmox VE** updates packages from repositories configured on the node.

For guest VMs, Ansible connects over SSH using the credentials saved in the panel. Node operations use the Proxmox SSH settings. Logs stream as the task runs; the final summary includes the result, elapsed time, and reboot-required status. Some guest operations reboot a VM if the operating system reports that a reboot is required.

### Ansible playbooks and Bash scripts

Use **Scenarios and scripts** to create and edit folders and files. Ansible playbooks are stored in the `ansible/` tree, and supported YAML playbooks can be run from the editor. Save Bash scripts under `ansible/Bash/` or one of its subfolders to make them available in **Scripts**.

In **Scripts**, choose a Bash file, select one or more running VMs or the Proxmox node, and run it. Save SSH credentials for guest VMs before the first run. The task log displays command output, STDOUT, and execution errors.

Playbooks and scripts run with the access provided by their SSH credentials and any `become` settings in the playbook. Run only files whose contents you trust.

## Services and ports

| Service | Purpose | Host port |
| --- | --- | --- |
| `web` | Web interface | `8080` |
| `api` | REST API and WebSocket task logs | `8001` |
| `worker` | Runs Ansible tasks through Celery | Internal |
| `db` | PostgreSQL | `5432` |
| `redis` | Task queue and log streaming | Internal |

Do not expose PostgreSQL or the API publicly unless required. Configure a firewall, use unique secrets, and grant the Proxmox API token only the permissions the panel needs.

## Interface languages

The interface supports **Russian** and **English**. Select a language in the top bar or on the sign-in screen. Set the default for new browsers in `.env`:

```dotenv
VITE_DEFAULT_LANGUAGE=en
```

Rebuild the web service after changing this value:

```bash
docker compose up -d --build web
```

A language choice already saved in the browser takes precedence over the configured default.

## License

Add a license file before publishing if you want to specify the terms for using and distributing this project.
