# Harness v3: projekt (2026-12-20)

Autor: orkiestrator L0 (Opus 5.5). Wejścia: dokument właściciela `~/Downloads/agent-orchestration-harness.md`, audyt A1–A4 i dwie niezależne recenzje R1 (Codex Astra) i R2 (Gemini Carbon). Wszystkie są w `~/.lintel-agents/2026-12-20/reports/`.
Status: **projekt do akceptacji**. Po akceptacji zamrażamy go i wdrażamy w dwóch blokach.

---

## 0. Cel

Właściciel robi tylko trzy rzeczy:
1. pisze pomysł w Linearze;
2. odpowiada na pytania przy specyfikacji (decyzje wizualne zawsze z podglądem);
3. testuje gotową paczkę i zgłasza uwagi.

Całą resztę robi system: kolejkę, specyfikację, implementację, review, QA, merge, wznawianie po awarii i pilnowanie limitów. Zasada nadrzędna (za R1): **system ma niezawodnie doprowadzić jeden ticket do testowalnego buildu**, także po restarcie Maca i po wyczerpaniu limitu. Dopiero potem zwiększamy równoległość.

## 1. Co zmieniamy względem dokumentu wejściowego

| Dokument mówił | Jak jest naprawdę / co robimy |
|---|---|
| `herdr agent start --kind …` | Warstwą wykonawczą jest `hc` (herdr-core 0.1.23, nowszy niż TUI `herdr`, który u Ciebie nawet nie działa). Komendy z dokumentu nie zadziałają. |
| Zbudować od zera `models.yaml`, `spawn-agent`, `check-quota`… | Rozszerzamy działający launcher, ledger, blokady i liczniki. Przenosimy je do repo i porządkujemy. |
| `om-harness` jako mechanizm dispatchu | `om-harness` jest „stage-only”: nie robi commitów ani PR, a jako wykonawcę przyjmuje tylko Codexa. Zostaje opcjonalnie do recenzji. |
| Równoległe worktree na jeden PR, integracja na końcu | Pętla OM jest ściśle sekwencyjna: jedna gałąź, jeden worktree, push po każdym kroku. **Zasada: 1 PR = 1 worktree = 1 właściciel.** Równolegle idą osobne tickety. |
| Pod-orkiestratorzy L1, klasy S0–S4 | Na start wycięte. Tory L1 z 18–20.12 gubiły reguły i wymagały ręcznego przekazywania kolejki. Wrócą, jeśli pomiar pokaże potrzebę. |
| 20 ról, ok. 25 modeli, listy zapasowych modeli | 6 profili (sekcja 4). Wycinamy modele zdominowane, czyli droższe w limicie i nie lepsze. |
| Progi 50/70/85/95% od zużycia | Regulator tempa: zużycie względem upływu czasu do resetu, rezerwacja limitu dla agentów w trakcie startu i stała rezerwa dla właściciela. Sztywne progi marnują końcówkę tygodnia. |
| Gemini Helium/DeepSeek do QA | QA Lintela to natywna aplikacja macOS (`Lintel-QA.app`, zrzuty w obu motywach). `om-auto-qa-pr` obsługuje tylko przeglądarkę, a modele Go nie mogą oglądać zrzutów. QA = Sonnet 5.5 z blokadą QA. |
| Codex jako główny wykonawca | Piaskownica Codexa nie zbuduje Swifta, więc Codex nie robi kodu aplikacji. Robi web, skrypty i review. |
| Benchmark 10 zadań × 4 orkiestratory | Przepaliłby kilka dni limitów bez dowiezienia żadnej funkcji. Zamiast tego mierzymy na bieżącej pracy (ledger v2). |
| Linear to pomyłka (A3) | Nieprawda. Linear jest źródłem intencji i decyzji, GitHub źródłem stanu technicznego PR. Potrzebny jest most między nimi. |
| Brak: watchdog, kolejka, paczka do testu | To jest właściwy brak. Bez tego nie ma autonomii (sekcja 3, Blok B). |

## 2. Architektura

```
Właściciel ──► Linear (pomysł, decyzje, odbiór)
                  ▲   │ most (deterministyczny)
                  │   ▼
            ┌──────────────────────────────┐
            │ ah-supervisor (launchd, 5 min,│  bez LLM: uzgadnia stan, budzi L0,
            │ bez modeli)                   │  kolejka, powiadomienia, sprzątanie
            └──────────────┬───────────────┘
                           │ ah launch (jedna bramka każdego startu)
                           ▼
                L0 orkiestrator (Claude, hc) ── pipeline OM (om-auto-*)
                           │
         ┌───────────┬─────┴──────┬──────────────┐
      Claude       Codex     agy (Gemini)   Go (Claude Code / opencode)
                           ▼
              GitHub: PR, CI, review, QA, merge ──► paczka odbiorcza dla właściciela
```

Podział odpowiedzialności:
- **Linear:** co budujemy i dlaczego, decyzje właściciela, odbiór.
- **GitHub i Open Mercato:** stan techniczny (PR, claimy, etykiety, CI, review, QA). Nie zmieniamy skilli OM: SDLC tego zabrania, a skille są przypięte lockfile'em.
- **`ah` (nowe repo):** deterministyczna mechanika. Starty, limity, stan, liczniki, sprzątanie, powiadomienia, most Linear↔GitHub.
- **L0 (LLM):** tylko osąd. Plan, podział, briefy, ocena wyników, rozmowa z właścicielem.

### 2.1 Repo `mjozefiak/agent-harness` (prywatne)

```
agent-harness/
  bin/ah                    # jeden punkt wejścia (Python stdlib, bez zależności)
  ah/
    launch.py  usage.py  budget.py  state.py  ledger.py  worktree.py
    reap.py  notify.py  supervisor.py  linear_bridge.py  qa_package.py
    adapters/  claude.py  claude_go.py  codex.py  agy.py  opencode.py
  config/
    providers.toml          # konta, przełączniki, liczniki, blokady dopłat
    models.toml             # rejestr modeli: koszt wobec limitu, jakość, dozwolone role
    policy.toml             # profile ról, regulator tempa, rezerwy, limity rund
    repos/lintel.toml       # ścieżki, gh, sloty buildów, QA, walidacja, chronione checkouty
    repos/lintel-web.toml
  templates/brief-rules.md  # zasady doklejane automatycznie do każdego briefu
  skills/orchestrate/SKILL.md  # instrukcja L0 (zastępuje ORCHESTRATOR-PROMPT)
  launchd/                  # plist nadzorcy i rutyn
  tests/                    # testy jednostkowe + scenariusze odbioru (sekcja 6)
  docs/
```

- **Stan zostaje lokalnie** w `~/.lintel-agents`: `state.db` (SQLite: runy, próby, rezerwacje, decyzje, powiadomienia), `ledger.jsonl` (dziennik zdarzeń), briefy, raporty, blokady.
- **Instalacja:** symlink `bin/ah` do `~/.local/bin`. Skill trafia do `~/.claude/skills/orchestrate`.
- **Zgodność wstecz:** `lintel-launch` zostaje cienką nakładką na `ah launch` do końca pilota. Kopie `.bak-*` znikają, bo historię przejmuje git.

## 3. Komponenty

### Blok A: fundament (bezpieczny start każdego agenta)

**A1. `ah launch`: jedna bramka dla wszystkich startów** (agentów, rutyn, ponowień, delegacji).
- Adaptery: `claude`, `claude-go`, `codex`, `agy` (tylko Gemini), `opencode` (zawsze z `-m`, nigdy bez modelu). Szablony komend sprawdził A2.
- **Każdy agent startuje interaktywnie jako dziecko terminala orkiestratora.** Tylko wtedy zgłasza status (OSC 7501) i jest widoczny w UI Herdr. Tryby `-p`/`codex exec` są zakazane dla agentów. Sprawdzone 20.12: `codex --no-daemon … "zadanie"` i `agy --model … -i "zadanie"` zgłaszają working/done/blocked. Recenzenci w trybie `-p` byli w UI niewidoczni. Pytanie `agy` o zaufanie nowego folderu launcher rozwiązuje z góry. Nadzorca (B1) budzi orkiestratora, ale agentów zawsze uruchamia orkiestrator, więc powiązanie rodzic→dziecko się nie gubi.
- Zamiar startu zapisywany jest w `state.db` **przed** `hc run`: `run_id`, `attempt_id`, `task_id`, worktree, commit bazowy, właściciel blokady. Po starcie uzupełnia się adres terminala. Dzięki temu awaria między krokami nie zostawia agenta, o którym system nie wie.
- Zasady (zakaz pkill, raport, zamykanie, zakaz innych agentów u wykonawcy) **dokleja launcher** z `templates/brief-rules.md`. Nie zależą od pamięci orkiestratora.
- Lista dozwolonych zmiennych środowiskowych: `GH_CONFIG_DIR`, `PATH`, konto. Odmowa startu w głównych checkoutach.
- `agy` zapisujący pliki dostaje `--mode accept-edits` (bez tego po cichu odrzuca zapisy). Nazwa modelu z sufiksem effortu nigdy nie idzie razem z `--effort`.
- Nowe katalogi są z góry oznaczane jako zaufane, żeby agent w tle nie utknął na pytaniu o zaufanie.

**A2. `ah usage` i strażnik budżetu.**
- Jeden odczyt wszystkich okien: Claude (5 h, tydzień, podlimit Fable), Codex (5 h, tydzień, kredyty), Gemini (5 h, tydzień), Go (5 h, tydzień, **miesiąc**). Brak odczytu któregokolwiek wymaganego okna = odmowa startu. Dziś brak tygodniowego odczytu Claude liczy się jako 0%.
- **Regulator tempa:** start dozwolony, gdy prognoza do resetu (zużycie + rezerwacje + koszt dokończenia) mieści się w celu, np. 95%, minus rezerwa właściciela. Rezerwacje są atomowe w SQLite, więc kilku agentów nie przebije progu naraz, jak 19.12.
- Go: zadania wsadowe na DeepSeek omijają godziny z mnożnikiem ×2 (dni robocze 02–05 i 07–11 czasu polskiego). Twardy stop przy miesiącu ≥ 98%, bo nie widać, czy w konsoli jest włączone „Use balance”.
- **Blokada dopłat** przed każdym startem:
  - Claude: `extra_usage.is_enabled == false`;
  - Codex: `has_credits == false`;
  - agy: `useG1Credits != true` i brak `GEMINI_API_KEY`;
  - opencode: zawsze jawny model.
  
  Niepotwierdzony sposób rozliczenia blokuje daną trasę.
- **Przełącznik stage24:** `ah account stage24 on|off`. Domyślnie wyłączony. Włączenie wymaga odczytu `extra_usage.is_enabled == false` na żywo. Naprawiamy też obecny błąd z plikiem `.off-…`.

**A3. Ledger v2.**
- Zdarzenia `start`, `end`, `outcome` z identyfikatorami `run_id`, `attempt_id`, `task_id` (nazwy się powtarzają: jedna wystąpiła 33 razy).
- Pola: czas, wynik (zaakceptowany, odrzucony, eskalowany, porzucony), liczba rund review, stan liczników przed i po, harness, wersja CLI, znormalizowana nazwa modelu.
- Miara do porównań: **punkty limitu na zaakceptowany wynik**, liczone z serii, nie z pojedynczego zadania.

**A4. `ah done` i `ah wait`.**
- Raport w ustalonym formacie: plik plus powiadomienie rodzica. Adres rodzica pochodzi z `state.db`, nie z wpisanego na sztywno `t42`.
- `ah wait` czeka po `run_id` i etykietach, a nie po `--children`. Działa więc także po restarcie L0, gdy agenci z `--outlive-parent` wypadają z jego dzieci.

**A5. Bezpieczne sprzątanie.**
- Usuwane są tylko worktree utworzone przez dany run (zapis w `state.db`), po sprawdzeniu, że nie ma niewypchniętych commitów ani żywego terminala.
- Nowe worktree powstają z `--recurse-submodules` (GRDBCipher).
- Strażnik dysku: poniżej 25 GB wolnego czyści `.build/` w scalonych worktree (18.12 zostało 119 MiB).
- Zamykanie terminali po raporcie.

**A6. Routing v3.** Rejestr i polityka z sekcji 4 w plikach `config/`. Progi i budżety nie są już ustawiane przez zmienne środowiskowe.

### Blok B: autonomia (właściciel tylko wymyśla i testuje)

**B1. `ah-supervisor`: nadzorca w launchd co 5 minut, bez wywołań modeli.**
- Uzgadnia stan: `state.db` ↔ `hc ls` ↔ git ↔ GitHub (PR, locki OM) ↔ Linear.
- Gdy L0 nie żyje, skończył mu się kontekst albo minęło `resume_at` po resecie limitu, budzi go z plikiem wznowienia.
- Zadanie czekające na odblokowany ekran (QA) albo na limit odkłada i bierze inne.
- Przejmuje rolę nieżywych dziś rutyn launchd. Rutyny wracają przez tę samą bramkę `ah launch`.

**B2. Most Linear ↔ GitHub i kolejka.**
- Stany ticketu: `pomysł → spec (czeka na odpowiedź) → spec zatwierdzona → w realizacji → build do testu → odebrany / poprawki`.
- Trwałe powiązanie LIN ↔ GH#. Obsługiwane: edycja, anulowanie, ponowne otwarcie, zależności „blocks”. Kolejność: aktywny cykl, potem ścieżka krytyczna.
- Pułapki znane z 18–20.12 obsłużone w kodzie: `linear api` kończy się kodem 0 przy błędach GraphQL, a odpowiedź na komentarz wymaga `--reply-to`.

**B3. Rejestr decyzji.**
- Decyzja zapisywana jest w Linearze (komentarz pod ticketem) i w `state.db` (wersja specyfikacji, czas). Kopia tekstowa trafia do repo projektu (`.ai/decisions/`), dzięki czemu widzą ją wszystkie 4 klienty, nie tylko Claude z pamięcią.
- Zmiana zatwierdzonego zakresu unieważnia zgodę.

**B4. Pytania bez blokowania.**
- Pytanie produktowe oznacza ticket jako „czeka na decyzję” (`state.db`). L0 zadaje je w terminalu: zbiorczo, z rekomendacją, a przy UI z podglądem. Do czasu odpowiedzi **od razu bierze kolejny ticket**.
- Zbiorczy digest dwa razy dziennie. Powiadomienie macOS tylko dla decyzji blokujących, z deduplikacją. Po przekroczeniu limitu 3 dziennie kolejne trafiają do digestu, nie znikają.

**B5. Paczka odbiorcza.**
- Po zamknięciu bloku w Linearze (np. LIN-124–131), albo na żądanie dla pojedynczej funkcji, system składa paczkę:
  - `Lintel-QA.app` z odizolowanym profilem i weryfikacją `codesign`;
  - stały podgląd `lintel-web`;
  - kartę testową: co się zmieniło, scenariusze, zrzuty w jasnym i ciemnym motywie, SHA.
- Właściciel klika w Linearze „Akceptuję” albo „Zgłaszam problem”. Problem staje się ticketem poprawki.

**B6. Skill `orchestrate` dla L0.** Zastępuje `ORCHESTRATOR-PROMPT.md`. Zawiera:
- równoległość tylko między ticketami;
- deleguje całe etapy pipeline'u OM (implementacja, review, QA) zamiast pojedynczych kroków `PLAN.md`. Dispatch kroków wróci po rozwiązaniu błędu z SHA w OM (R1: `commit --amend` zmienia SHA wpisany w ten sam commit);
- **wspólny budżet ponowień na ticket:** łącznie dla wszystkich warstw (rescue OM, retry klienta, eskalacja, autofix);
- **limit 3 rund review→fix**, potem eskalacja albo zatrzymanie z diagnozą. PR #418 miał 14–15 rund;
- L0 nie zmienia kontraktów produktowych jako „decyzji technicznych” (dwa sprostowania z 18.12).

## 4. Routing v3 (profile)

Na podstawie A4: koszt liczony wobec limitu subskrypcji, nie ceny API.

| Profil | Pierwszy wybór | Gdy brak limitu / eskalacja | Uwagi |
|---|---|---|---|
| L0 orkiestrator | Claude Opus 5.5 high | — | Tylko Claude ma Agent, AskUserQuestion i hooki, których potrzebują skille OM. A/B z innymi dopiero w pilocie. |
| Spec | Opus 5.5 high | Fable 5.2 (po sprawdzeniu `/model`, podlimit 50% tygodnia) | Fable ma ocenę równą Opus (AA 58). Płatne doliczanie (extra usage) na koncie prywatnym jest wyłączone. |
| Worker: aplikacja (Swift) | Go `deepseek-v4.1-flash` poza godzinami ×2 | Gemini Neon/Helium przez `agy`, potem Go `glm-5.3`, potem Sonnet 5.5 | Gemini jako worker to nowa pula. Do sprawdzenia w pilocie, czy buduje Swift poza piaskownicą. |
| Worker: web, skrypty, dane | Codex `gpt-6.2-sol` | `gpt-6.3-astra` dla trudnych | Sol i Astra kosztują w limicie Plus prawie tyle samo, więc wybieramy po jakości. Sol zostaje do typowej pracy. |
| Review | Opus 5.5 high (wymóg SDLC dla automatycznej akceptacji QA) | + Codex `gpt-6.3-astra` dla `risk-high` (inna rodzina) | Limit 3 rund. Gemini Carbon jako trzeci głos przy sporach. |
| QA aplikacji | Sonnet 5.5 + `lintel-qa-lock` | — | Wymaga odblokowanego Maca. Nadzorca odkłada QA, gdy ekran jest zablokowany. |
| Research, długi kontekst | Gemini 4 Neon (`agy`, 512K) | Sonnet 5.5 | Tylko odczyt. |
| Rutyny, triage, podsumowania | Go `hy4-flash` | Codex `gpt-6-luna`, Go `deepseek-v4.1-flash` | Najtańsze w limicie. |

**Wycięte jako zdominowane:** `gpt-6.2-astra`, `gpt-6-astra`, `gpt-6.1/6-sol`, `kimi-k3`, `glm-5.4`, warianty `*-fast`, `gpt-5.6-luna`. `kimi-k3.1-pro` (25 razy droższy w Go niż DeepSeek) jest tylko eskalacją. Claude z `agy` nie jest używany (decyzja właściciela).

**Kalibracja z dzisiaj** (do ledgera v2):
- 4 agentów audytu na Sonnecie przez ok. 15 min: Claude 5 h +5 pkt, tydzień +1;
- jedna recenzja Codex Astra high: 5 h +11 pkt, tydzień +2;
- jedna recenzja Gemini Carbon high: 5 h ok. +15 pkt, tydzień ok. +4.

Gemini jest mocny, ale okno 5 h ma ciasne.

## 5. Plan wdrożenia

| Blok | Zawartość | Wykonawcy | Odbiór |
|---|---|---|---|
| **A: fundament** | Repo z historią; `ah launch` z 5 adapterami; `ah usage`, strażnik i blokada dopłat; przełącznik stage24; ledger v2 i `state.db`; `ah done/wait`; bezpieczne sprzątanie; routing v3 w `config/`; `lintel-launch` jako nakładka | Implementacja: Codex Sol/Astra (Python, poza Swiftem). Review: Opus + Gemini Carbon. Testy na sucho i na żywo | Scenariusze 1–3 z sekcji 6 |
| **B: autonomia** | Nadzorca w launchd; most Linear↔GitHub z kolejką; rejestr decyzji; pytania bez blokowania i digest; paczka odbiorcza; skill `orchestrate`; budżet ponowień; rutyny przez bramkę | Jak w A. Most Lineara i paczkę testuje Sonnet na prawdziwym tickecie | Scenariusze 4–6 |
| **Pilot** | Ok. tydzień zwykłej pracy na nowym systemie. A/B Go w Claude Code kontra opencode **po resecie Go 26.12** (ten sam model, te same zadania, kolejność klientów na zmianę). Poprawka routingu według ledgera v2 | — | Raport z liczbami. Decyzja o przełączeniu na stałe |

W czasie budowy obecny system działa dalej bez zmian. Bloki są duże, ale każdy kończy się odbiorem na scenariuszach, a nie na deklaracji agenta.

## 6. Kryteria odbioru (scenariusze, za R1)

1. Wyczerpany miesiąc Go przy wolnym oknie 5 h, brak odczytu tygodnia Claude i wyłączone stage24: niedozwolone starty są **zablokowane**.
2. Awaria między startem terminala a zapisem w ledgerze nie powoduje ponownego wykonania tej samej zmiany. Dwukrotne podjęcie ticketu daje jeden proces i jeden PR.
3. Restart L0 w trakcie pracy: nadzorca odnajduje żywych agentów, a L0 wznawia pracę bez dublowania.
4. Zmiana specyfikacji, nowy commit po QA albo spóźniona odpowiedź właściciela nie pozwalają użyć nieaktualnej zgody.
5. Zablokowany Mac odkłada QA i system pracuje nad innym ticketem. Po odblokowaniu QA rusza, a właściciel dostaje działającą paczkę bez ręcznego uruchamiania narzędzi.
6. Powtarzający się błąd kończy się kontrolowanym zatrzymaniem z zachowanymi dowodami i **jednym** użytecznym powiadomieniem.

## 7. Decyzje właściciela (2026-12-20)

1. **Automerge:** stała polityka. Zielone CI, niezależne review i QA wystarczą do merge bez ręcznego zatwierdzania kolejki. Wymaga zmiany `SDLC.md` przez PR w Bloku B.
2. **Testy:** paczka odbiorcza na blok w Linearze. Pojedyncza funkcja tylko na żądanie.
3. **Kanał decyzji: terminal, jak dziś** (AskUserQuestion w sesji L0). Pytanie nie blokuje kolejki: L0 odkłada ticket i bierze kolejny, a pytania zbiera w paczki. Decyzja trafia do rejestru (`state.db` i `.ai/decisions/`), a do Lineara tylko jako zapis pod ticketem. Powiadomienia macOS bez zmian.
4. **Review Opus:** na start obowiązkowy. Po pilocie wolno go zastąpić Codexem Astra, jeśli pokażą to liczby z ledgera.
5. **Osierocone claimy:** system zwalnia własne automatycznie, po sprawdzeniu terminala, gita i PR. Każde zwolnienie trafia do raportu.
6. **Rezerwa Claude:** 15%, czyli agenci do 85% okna (5 h i tydzień).
7. **opencode:** logowanie kluczem Go od razu (konfiguracja bez wysyłania sekretów do logów), test A/B po resecie Go 26.12.

Do sprawdzenia przez właściciela: czy „Use balance” w konsoli OpenCode Go jest wyłączone; przy włączaniu stage24: czy extra usage jest wyłączone.

## 8. Decyzje techniczne (podjęte przez L0, do wglądu)

- Python 3 tylko z biblioteką standardową (na Macu jest 3.9.6) i SQLite (`sqlite3` 3.54). Bez demonów poza launchd.
- Nazwa CLI: `ah` (wolna w PATH).
- Konwencja per repo w `config/repos/*.toml`. Lintel i lintel-web są pierwszymi wpisami, ale nic w kodzie nie jest przypięte do Lintela.
- `om-harness` z niezacommitowaną konfiguracją Codexa: zostaje bez zmian (R2: jest już na `origin/main`; do potwierdzenia przy Bloku A).
- Wynik `models-eval` (LIN-52) dotyczy funkcji produktu, nie harnessu. Poza zakresem.
