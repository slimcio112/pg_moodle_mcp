# pg-moodle-mcp

Serwer MCP **tylko do odczytu** dla **eNauczanie PG** (Moodle Politechniki Gdańskiej, `enauczanie.pg.edu.pl`).
Pozwala Claude (albo innemu klientowi MCP) sprawdzać terminy, oceny, zadania, quizy, ogłoszenia z forów,
zawartość kursów i czytać pliki z kursów (PDF-y z wykładów, listy zadań).

Na bazie [Konticjusz/mim_moodle_mcp](https://github.com/Konticjusz/mim_moodle_mcp) (Moodle MIM UW), przerobione pod PG.

> **Bezpieczeństwo.** Token z aplikacji mobilnej Moodle pozwala technicznie także *zapisywać*
> (oddawać zadania, wysyłać wiadomości, rozwiązywać quizy, a nawet zalogować się do strony jako Ty).
> Ten serwer ma twardą listę dozwolonych funkcji (`READ_ONLY_FUNCTIONS` w `moodle.py`)
> i blokuje wszystko inne **zanim** cokolwiek zostanie wysłane. Pliki pobiera wyłącznie
> z tej samej instancji eNauczania. Token trzymaj tylko w `.env` i nigdy go nie udostępniaj.

---

## Narzędzia MCP (17)

| Narzędzie | Co robi |
|---|---|
| `get_whats_new` | Zbiorczo: nowe oceny, ogłoszenia, zmiany w kursach, powiadomienia, najbliższe terminy |
| `get_account_info` | Twoje konto, wersja Moodle, dostępne funkcje |
| `list_courses` | Kursy (bieżące / przyszłe / zakończone / ulubione) |
| `get_upcoming_events`, `get_action_events`, `get_calendar_month` | Kalendarz i terminy |
| `list_assignments`, `get_assignment_status` | Zadania, status oddania, ocena i komentarz prowadzącego |
| `list_quizzes` | Quizy i ich terminy |
| `get_course_grades`, `get_grade_items` | Oceny: ogólne i szczegółowe w kursie |
| `list_forums`, `list_forum_discussions`, `get_discussion_posts` | Fora i ogłoszenia |
| `get_course_contents` | Sekcje i materiały kursu (z adresami plików) |
| `read_course_file` | **Nowe:** odczyt tekstu z pliku kursu (PDF, TXT, TeX, HTML, kod) |
| `get_notifications` | Powiadomienia (dzwonek) – nigdy nie oznacza ich jako przeczytane |

---

## Instalacja na Windows (tryb lokalny z Claude Desktop)

Wymagania: **Python 3.11+** (`python --version`).

### 1. Zainstaluj
W folderze projektu uruchom **`install.bat`** (dwuklik). Utworzy `.venv`, zainstaluje zależności
i skopiuje `.env.example` do `.env`.

Ręcznie, to samo:
```bat
python -m venv .venv
.venv\Scripts\python -m pip install -e .
copy .env.example .env
```

### 2. Zaloguj się (zdobądź token)
```bat
.venv\Scripts\pg-moodle-mcp login
```
1. Zaloguj się w przeglądarce na https://enauczanie.pg.edu.pl/2025 przez Moja PG.
2. Otwórz F12 → **Network**, zaznacz **Persist Logs** (Firefox) / **Preserve log** (Chrome).
3. Otwórz w tej samej karcie link wypisany przez komendę.
4. Przeglądarka pokaże błąd typu „adres nie został zrozumiany” – **to dobrze**.
   W Network kliknij żądanie `launch.php` → **Response Headers** → **Location**
   i skopiuj wartość `moodlemobile://token=...`.
5. Wklej ją w terminalu (nie będzie widoczna). Możesz też wkleić sam ciąg po `token=`
   albo już odkodowany `podpis:::token`.

Komenda sprawdzi token i zapisze `MOODLE_URL` oraz `MOODLE_TOKEN` w `.env`.

### 3. Sprawdź
```bat
.venv\Scripts\pg-moodle-mcp doctor
```
Wypisze, które funkcje są dostępne (`[OK]`) na Twoim koncie.

### 4. Podłącz do Claude Desktop
```bat
.venv\Scripts\pg-moodle-mcp claude-config
```
Wypisze gotowy fragment JSON z poprawnymi ścieżkami. W Claude Desktop:
**Settings → Developer → Edit Config** i wklej wpis `enauczanie-pg` do sekcji `mcpServers`
(jeśli plik ma już inne serwery, dodaj tylko ten jeden wpis). Zapisz i **zrestartuj Claude Desktop**.

Przykład (ścieżki będą Twoje):
```json
{
  "mcpServers": {
    "enauczanie-pg": {
      "command": "C:\\Users\\...\\enauczanie-mcp\\.venv\\Scripts\\pg-moodle-mcp.exe",
      "args": ["serve", "--transport", "stdio", "--env-file", "C:\\Users\\...\\enauczanie-mcp\\.env"]
    }
  }
}
```

W trybie `stdio` Claude sam uruchamia serwer, gdy go potrzebuje – nic nie działa w tle,
nic nie jest wystawione do sieci, nie potrzeba `MCP_API_KEY`.

Przykładowe pytania: *„Co mam do oddania w tym tygodniu?”*, *„Czy są nowe oceny?”*,
*„Streść ostatnie ogłoszenia z analizy funkcjonalnej”*, *„Przeczytaj listę zadań 5 z AF i pomóż mi z zadaniem 2”*.

---

## Strażnik nowości (powiadomienia w tle)

`pg-moodle-mcp watch` co 15 minut sprawdza eNauczanie i pokazuje **powiadomienie Windows**, gdy pojawi się:
nowy plik lub materiał w kursie, nowa ocena w dzienniku, nowy wpis/odpowiedź na forum (ogłoszenia!),
nowe zadanie albo zmieniony termin. Kliknięcie powiadomienia otwiera stronę w przeglądarce.
Nie używa żadnego modelu AI i niczego nie zmienia w Moodle.

```bat
:: test - jedno sprawdzenie (pierwsze tylko zapisuje stan początkowy)
.venv\Scripts\pg-moodle-mcp watch --once

:: uruchom w tle teraz i przy każdym logowaniu do Windows
.venv\Scripts\pg-moodle-mcp watch-install

:: testowe powiadomienie
.venv\Scripts\pg-moodle-mcp watch --test-notify

:: zatrzymaj działającego w tle / wyłącz też autostart
.venv\Scripts\pg-moodle-mcp watch-stop
.venv\Scripts\pg-moodle-mcp watch-uninstall
```

- Działa tylko, gdy komputer jest włączony; po włączeniu nadrabia wszystko, co pojawiło się w międzyczasie.
- Stan i log: `%USERPROFILE%\.config\pg-moodle-mcp\` (`watch_state.json`, `watch.log`).
- Interwał: `WATCH_INTERVAL_MINUTES` w `.env`. Tylko wybrane kursy: `watch --courses 7352,7703`.
- Gdy token wygaśnie, dostaniesz powiadomienie z prośbą o `pg-moodle-mcp login`.
- Na Raspberry Pi: ustaw `NTFY_URL` w `.env` (aplikacja **ntfy** na telefonie) i uruchom
  usługę `pg-moodle-watch` z `docker-compose.yml`.

---

## Nowy rok akademicki

Każdy rok to osobna instancja (`/2025`, potem pewnie `/2026`). Wtedy:
1. zmień `MOODLE_URL` w `.env`,
2. uruchom ponownie `pg-moodle-mcp login` (token jest przypisany do instancji),
3. zrestartuj Claude Desktop.

Token może też po pewnym czasie wygasnąć – objaw: błąd `invalidtoken`. Rozwiązanie: ponowny `login`.

---

## Przeniesienie na Raspberry Pi (24/7)

Kod się nie zmienia – zmienia się tylko tryb uruchomienia (HTTP zamiast stdio) i `.env`.

1. Skopiuj folder projektu na Pi **bez** `.venv` (zostanie zbudowany od nowa). `.env` możesz skopiować – token działa wszędzie.
2. W `.env` na Pi ustaw:
   ```
   MCP_API_KEY=<wynik: pg-moodle-mcp gen-key>
   MCP_BIND_ADDR=0.0.0.0
   MCP_ALLOWED_HOSTS=<nazwa-pi>,<nazwa-pi>.<twoj-tailnet>.ts.net
   ```
3. Uruchom:
   - **Docker:** `docker compose up -d` (autostart dzięki `restart: unless-stopped`), albo
   - **systemd:** `uv sync` lub `python -m venv .venv && .venv/bin/pip install -e .`,
     potem `deploy/pg-moodle-mcp.service` → `/etc/systemd/system/` (podmień `YOUR_LINUX_USER`),
     `sudo systemctl enable --now pg-moodle-mcp`.
4. Dostęp spoza domu: **Tailscale** na Pi i na komputerze. **Nie** przekierowuj portów w routerze.
5. Klient łączy się z `http://<pi>:8000/mcp` z nagłówkiem `Authorization: Bearer <MCP_API_KEY>`.

Serwer odmówi startu w trybie HTTP poza localhostem bez `MCP_API_KEY`.

---

## Dla deweloperów

```bat
.venv\Scripts\python -m pip install pytest pytest-asyncio respx ruff
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
```

Struktura:
- `src/pg_moodle_mcp/moodle.py` – klient REST, lista dozwolonych funkcji, bezpieczne pobieranie plików
- `src/pg_moodle_mcp/server.py` – definicje narzędzi MCP
- `src/pg_moodle_mcp/files.py` – wyciąganie tekstu z PDF/TXT/HTML
- `src/pg_moodle_mcp/auth.py` – dekodowanie tokenu z `moodlemobile://token=...`
- `src/pg_moodle_mcp/config.py` – konfiguracja (`.env` → zmienne środowiskowe)

Dodając nowe narzędzie, dopisz funkcję Moodle do `READ_ONLY_FUNCTIONS` **tylko jeśli jest
wyłącznie odczytem** (żadnych `*_save_*`, `*_submit_*`, `*_send_*`, `*_view_*`, `*_mark_*`).
