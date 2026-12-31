# Сервер для друзів (Oracle, безкоштовно)

Ваш ПК готує відео, а сервер лише зберігає й роздає його. Сторінка керування, cookies та джерела
відео лишаються на ПК. Готові відео грають, навіть коли ПК вимкнений.

## 1. Скрипт із вашим ключем (на ПК)

У теці `vrc-link`:

    python3 hosting/publish.py setup

Команда створить файл `data/hosting/oracle-cloud-init.sh`. Потрібні `rsync` та `openssh`.
Файл `data/hosting/id_ed25519` секретний, нікому його не надсилайте.

## 2. Мережа і порти (в Oracle Cloud)

Мережу треба створити до сервера: якщо зробити її просто у формі сервера, публічну адресу не ввімкнути.

1. Networking → Virtual Cloud Networks → Actions → **Start VCN Wizard** → «Create VCN with Internet
   Connectivity». Потрібна лише назва, решту лишіть як є.
2. Відкрийте нову мережу → Security → **Default Security List** → Add Ingress Rules. Source CIDR `0.0.0.0/0`,
   IP Protocol TCP, Destination Port Range `80,443`.

## 3. Сервер (в Oracle Cloud)

Compute → Instances → Create instance. Назви кнопок можуть трохи відрізнятися.

1. **Image:** Canonical Ubuntu 24.04 (не Minimal).
2. **Shape:** Ampere → VM.Standard.A1.Flex, 2 OCPU і 12 ГБ. Має бути позначка «Always Free-eligible».
   Якщо пише «Out of capacity», спробуйте іншу Availability domain, 1 OCPU і 6 ГБ або пізніше. Запасний
   варіант: VM.Standard.E2.1.Micro (Specialty and previous generation), він слабший і має до 50 Мбіт/с.
3. **Advanced options → Management → Initialization script:** вставте весь вміст файлу з кроку 1.
4. **Networking:** мережа з кроку 2, її публічна підмережа, «Automatically assign public IPv4 address» увімкнено.
5. **SSH keys:** «Generate a key pair for me» і збережіть приватний ключ, або вставте свій публічний.
   Цей ключ потрібен лише для ремонту.
6. **Boot volume:** «Specify a custom boot volume size», 100 ГБ. Безкоштовно всього 200 ГБ.

## 4. Під'єднати (на ПК)

Приблизно за 5 хвилин після створення, з адресою «Public IP address» сервера:

    python3 hosting/publish.py connect 203.0.113.5

Після цього запущена програма (`./start.sh`) сама вивантажує готові відео. На картці видно, коли посилання
вже працює для друзів: довге відео можна вмикати ще до кінця вивантаження. Відео, видалене у програмі,
зникає і з сервера.
Вивантажити все без запуску програми: `python3 hosting/publish.py`.

## Якщо щось не так

- **Не відповідає через 10 хвилин.** Перевірте порти з кроку 2. Журнал налаштування на сервері:
  `sudo cat /var/log/cloud-init-output.log`.
- **Безкоштовний сервер зупинили.** Oracle може забирати сервери, які майже нічого не роблять.
  Відео лишаються на ПК: створіть сервер знову і повторіть крок 4.
- **Друзі не бачать відео.** Кожен має увімкнути «Allow Untrusted URLs». У публічних світах чужі адреси
  працюють, лише якщо творець світу додав їх у «Video Player Allowed Domains».
