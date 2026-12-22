# Sprawy na Blok B

Źródło: review PR #2, rundy 3 i 4 (`r-int4`). Limit rund review osiągnięty, więc PR #2 **wyłącza** sprzątanie
zamiast je utwardzać: `ah reap --apply` i `ah disk --apply` kończą się odmową
`reap apply disabled until Block B (see docs/FOLLOWUPS.md)` (kod `reap.apply`, `disk.apply`
i `_purge` zostaje, ich testy są oznaczone `skip` z tym samym powodem). Plany (`ah reap`, `ah disk`) działają.
Przed włączeniem `--apply` trzeba zamknąć wszystkie punkty 1–6 poniżej.

## Do zamknięcia przed włączeniem `--apply`

1. **Reap może przenieść metadane innego, aktywnego worktree** (r-int4 pkt 1; `ah/reap.py`
   `_tree_checks`, `_remove`, `_to_trash`). Dwa czyste, wypchnięte worktree A i B tego samego repo,
   zamknięte runy, żywy terminal w B. Po skopiowaniu pliku `A/.git` do B rejestr checkoutu nadal podaje
   gałąź A; plan dopuszcza A i odmawia B z powodu terminala. W apply do `_to_trash` trafia drzewo A razem
   z **gitdir B**, więc drugi rename zabiera B indeks, HEAD i magazyn modułów, a kontrola aktywności
   obejmuje tylko ścieżkę A. Wymagane: zgodność dwustronnego wskazania (`<worktree>/.git` ↔ `gitdir`)
   i rzeczywistej gałęzi jak w `ah/commit.py` (manifest, symbolic-ref), kontrola aktywności także dla
   gitdir, test, że oba katalogi Git zostają na miejscu.
2. **Wszystko, co zostaje w koszu, musi mieć udokumentowane pochodzenie** (r-int4 pkt 4; `_expired_trash`,
   `_purge`). Dziś wpis bez `trash.json` pod starą datą dostaje `safe=True`, a apply robi `rmtree` całego
   katalogu (np. świeża robocza kopia z odzyskiwania). Do tego retencja liczona z samej daty UTC pozwala
   usunąć wpis po 6 dobach i sekundzie przy retencji 7 dni. Wymagane: weryfikacja pochodzenia wpisu
   i pełnego czasu `trashed` z `trash.json` przy planie i przy apply; obce i niedokończone wpisy zostają.
3. **Lokalna adnotacja tagu submodułu ginie z koszem** (r-int4 pkt 6; `_submodules`, `_check_module_store`).
   Jedyna kopia obiektu tagu leży w przenoszonym `gitdir/modules`; `rev-list` widzi niewypchnięty commit,
   ale nie samą adnotację. Wymagane: brak dowodu publikacji tagu = zachować magazyn modułu; test z tagiem
   z adnotacją na już wypchniętym HEAD (obecny test „local tag” dodaje jeszcze niewypchnięty commit).
4. **`ah disk` usuwa nieśledzone `.build` bez retencji** przy presji dyskowej (`ah/disk.py` `_remove`).
   Wymagane: przenoszenie do kosza z retencją albo wyraźna zgoda właściciela na natychmiastowe usunięcie
   z listą katalogów; test przy braku metadanych.
5. **`reap` powinien uznawać gałąź scaloną do `origin/main` za bezpieczną mimo braku upstreamu**
   (gałąź bez wypchniętego upstreamu, ale z commitami osiągalnymi z `origin/main`, dziś zostaje jako
   „niewypchnięta”).
6. **Sprzątanie `inbox/<id>`**: katalogi skrzynki zakończonych prób zostają na stałe. Po wciągnięciu
   raportu i upływie retencji trzeba je przenosić do kosza (nie usuwać) razem z `done.rejected`.

## Pozostałe

7. **[major] Prywatna kopia raportu przy ingest** (r-int4, uwaga dodatkowa; `ah/inbox.py`, `ah/done.py`).
   Raporty leżą we wspólnym `reports/` i pozostają edytowalne: dwie próby mogą wskazać ten sam plik,
   a treść może się zmienić po odbiorze (stan przechowuje tylko ścieżkę). Przy odbiorze zapisać
   prywatną kopię (z hashem) w `private/`, poza zasięgiem agenta, i do audytu używać jej.
   Sam tekst raportu nie ustala celu push.
8. **[minor] Push poza `dispatch.lock`** (`ah/commit.py`; `docs/CONTRACTS.md` opisuje to wprost, ale
   brief B mówił inaczej). Test `tests/test_commit.py` sprawdza blokadę tylko przy `add`. Push używa
   przypiętego SHA, więc ryzyko jest małe; do ustalenia, czy kontrakt ma zostać, czy push ma wejść pod blokadę.
9. **Katalog raportów w obrębie `AH_STATE_DIR`**: domyślny `policy.reports_root`
   (`~/.lintel-agents/reports/<data>`) leży pod domyślnym katalogiem stanu, więc launcher wyłącza z zakazu
   zapisu w katalogu stanu wyłącznie poddrzewo `<state dir>/reports`. Czystsze jest umieszczenie raportów
   poza katalogiem stanu; wtedy wyjątek można usunąć (`ah/launch.py` `_check_write_dirs`).

## Accepted risk at merge of PR #2 (orchestrator decision, 2026-12-21)
- **Codex write dirs: swap between check and use (r-int6 #2).** A directory in `reports_root` replaced by a symlink after the check and before the client starts can redirect `--add-dir`. Outside the threat model for Block A: a sandboxed Codex agent has write access only inside `reports/<date>` and its own `inbox/<id>`, not to their parents, so it cannot perform the swap; unsandboxed clients are not bounded by this check at all. Block B: create and hold the directories via `openat`/`O_NOFOLLOW` descriptors, or give each attempt a private report dir created under a root-owned-by-harness parent; add race regression tests.
- **First start with `reports_root` under the state dir and no `reports/` yet** refuses before `mkdir` (r-int6 follow-up). Workaround: `mkdir ~/.lintel-agents/reports` once at install.

## B-bridge (review PR #5, round 1)

- **Tracker moved to Linear** (decision of 2026-12-21, round 2): `ah bridge push`, the `ah:linear`
  marker and every GitHub read of the bridge were removed; `ah bridge sync` only reads Linear and
  writes the local `state.db`. Any future GitHub write (issue edit/close) needs its own design.
- A comment posted to Linear for a decision or answer that is rejected in the final transaction (the spec or QA
  head moved while publishing) stays in Linear; the CLI reports its id but nothing retracts it.
- Retry after a refused decision file *after* a posted comment (not the symlink case, which is checked
  first) posts a second comment.

## B-pkg (paczka odbiorcza, skill orchestrate)

10. **Źródło ticketów z mostu.** Rozwiązane w Bloku C przez `qa_package.BridgeSource`.
    Lokalna tabela `tickets` nie zawiera ścieżek artefaktów QA. Do ustalenia pozostaje źródło zrzutów.
11. **Odroczone paczki.** W Bloku C nadzorca sprawdza ekran, slot buildu i blokadę QA.
    Po sygnale `READY` L0 ponawia polecenie (`docs/CONTRACTS.md`).
12. **Numery migracji.** Rozwiązane przy scalaniu (2026-12-21): v5 = B-sup, v6 = B-bridge, v7 = B-pkg;
    `tests/test_migration_order.py` pilnuje kolejności.
13. **Nieweryfikowane na żywo** (nie budowałem ani nie uruchamiałem aplikacji): kod wyjścia `Lintel-QA --qa
    --qa-quit-after N` (0 przy czystym zamknięciu), współdziałanie `--qa-data-root` z `--qa-persistent-settings`
    w `launch.command`, ścieżka `DIST_DIR`/`dist/Lintel-QA.app` przy `CONFIGURATION=debug`. Wyłącznik: `pkg.smoke = false`.
14. **Zrzuty w karcie.** Karta kopiuje zrzuty z artefaktów QA tak, jak leżą; `docs/qa.md` każe obejrzeć je przed
    publikacją (ścieżki domowe, nazwa konta, host). Paczka jest lokalna, ale zanim ktoś wklei kartę do Lineara,
    trzeba to sprawdzić. Automatyczne wykrywanie takich danych poza zakresem.
15. **Worktree paczki.** Od Bloku C zajęty slot nie tworzy worktree. Run `pkg/…` zamyka się po kompilacji,
    również przy błędzie. Do czasu włączenia sprzątania katalogi i `.build/` zostają na dysku.
    Do rozważenia ponowne użycie drzewa po odroczeniu QA.
16. **Podgląd `lintel-web`.** Adres bierze się z `Ticket.preview_url` albo `pkg.preview_url`; w repo nie znalazłem
    udokumentowanego sposobu hostowania podglądu, więc bez źródła karta pisze „brak”.
17. **Przyciski „Akceptuję / Zgłaszam problem”** w Linearze należą do mostu (B-bridge); karta tylko opisuje, co zrobić.

## B-sup po Bloku C

18. **Budzenie L0.** Sprawdzić na żywo, czy `READY` budzi bezczynną sesję w `hc` 0.1.23.
    Testy z atrapą potwierdzają wysłanie wiadomości.
19. **Identyfikatory odroczeń.** `supervisor.defer()` odrzuca `:` i `#` w `task_id`.
    Ustalić zasady ręcznego odraczania paczek bez kolizji z automatycznymi wpisami `block:…` i `pr:…#…`.

## PR #7, runda 2 (zasada „fail closed” po resecie Codexa)

20. **Automatyczne odświeżanie licznika Codexa.** Po resecie okna `budget.check` odmawia i wskazuje ręczne
    `codex exec --skip-git-repo-check -s read-only -m gpt-6.2-sol "Reply with the single word: ok"`.
    `ah` powinien wykonywać to minimalne wywołanie sam (z limitem częstotliwości) zamiast czekać na człowieka.
21. **Próba trwająca przez reset tygodnia.** Koszt próby, która zaczęła się przed resetem week i trwała po nim,
    nie liczy się do tempa nowego dnia (blocker 2 z `r-c-harness-2`): baseline nowego tygodnia ustawia dopiero
    pierwszy świeży odczyt. Dotyczy każdej próby, której koszt trafił do pierwszego świeżego odczytu
    (`r-c-harness-3`: dwie równoległe rezerwacje przed resetem przeszły obie); limit 95% nadal działa.
22. **Niedoszacowanie rezerwacji w otwartym oknie przy granicy.** Start po zwolnieniu rezerwacji, której
    faktyczne zużycie przekroczyło szacunek, odpada już po zasadzie „fail closed” (stary odczyt po zwolnieniu
    jest odrzucany). Ryzyko niedoszacowania zostaje dla aktywnych rezerwacji przy granicy 95%.
    Ustalić wymagany zapas albo świeży pomiar przy granicy.

## PR #7, runda 3 (scalone z tymi pozycjami; wyścig sprzed PR, obecny już w `c8203f5`)

23. **Reset w trakcie `budget.check` (priorytet: wysoki).** `ah/budget.py` bierze `now_dt` przed transakcjami,
    skanem rolloutów i estymacją, a reset sprawdza tym samym czasem. Gdy reset wypada w tych ~150 ms, start
    dostaje zgodę na starym rolloucie, a `pace_snapshots` zapisuje wygasły tydzień (`r-c-harness-3`, bloker 1,
    odtworzenie przez CLI). Tak samo między decyzją a `record_intent` w `launch` (np. opóźnienie w `trust.prepare`).
    Naprawa: w produkcji odczytać czas ponownie po ostatnim odczycie danych i blokadach; sprawdzać ważność próbki
    pod blokadą zapisu snapshotu i w transakcji zapisu intencji, przerywać z instrukcją odświeżenia; testy
    z przesunięciem zegara (brak snapshotu, brak intencji, brak `hc run`).
24. **`pace.snapshot` ufa `meta.stale_reset`.** Bezpośrednie `pace.snapshot(..., codex.read(), ...)` po resecie
    zapisze wygasły tydzień; obecni wywołujący idą przez `effective_meter`. Współdzielić warunek czasowy.
25. **Martwe `limited_window`** w `ah/meters/codex.py:125–130` (jest w publicznym JSON — sprawdzić zgodność przed usunięciem).
26. **Dokumentacja budżetu.** `docs/CONTRACTS.md:134–140,300–302` — drugi, niepełny opis szacowania (tylko domyślne
    dostawcy; historia wymaga ≥3 przyrostów na okno). `docs/USAGE.md:94–105`, `skills/orchestrate/SKILL.md:121–125`
    sugerują `resume_at` przy każdej odmowie — po resecie Codexa jest puste.
27. **Ułamki sekund w resecie.** `ah/meters/codex.py:34`, `ah/meters/common.py:40–45,76–78` obcinają ułamki;
    przy resecie 10:00:00,800 i odczycie 10:00:00,100 reset staje się 10:00:00 i odczyt nie jest „sprzed resetu”.
    Sprawdzić, czy prawdziwy Codex wysyła ułamkowe terminy.

## Zalecenia Anthropic o koszcie i jakości (2026-12-22)

Źródło: https://claude.com/resources/articles/reducing-cost-and-improving-performance-with-claude-platform
Artykuł liczy koszt API i mierzy tylko modele Claude. My płacimy abonamentem i mamy czterech dostawców, więc
bierzemy zasady ogólne, a liczb nie przenosimy.

Przyjęte: ocena każdej próby (`ah verdict`) i `ah ledger stats --by-effort`, dla wszystkich dostawców; model i effort
stałe w trakcie sesji agenta; briefy wskazują pliki zamiast wklejać ich treść.
Odrzucone: narzędzie advisor, batch, ustawienia cache i kompakcji (tylko API); rezygnacja z review innym modelem
(artykuł tego nie bada, a u nas review znajdowało prawdziwe błędy).

28. **Dobór effort na podstawie ocen.** Dziś prawie wszystko działa na `high`. Po co najmniej 10 ocenionych próbach
    na rolę porównać `medium` z `high`, zaczynając od `worker-app` i `qa` na Sonnet 5.6. Review, spec i L0 zostają
    na `high`, dopóki dane nie pokażą, że niższy poziom nie przepuszcza błędów. Zmiana `[profiles]` wymaga zgody właściciela.
29. **Odchudzenie instrukcji.** Przejrzeć `skills/orchestrate/SKILL.md` i `templates/brief-rules.md` po pilocie: usunąć
    powtórzenia i opisy obejść dla starszych modeli. Zasady bezpieczeństwa zostają. `brief-rules.md` czytają też
    Codex, Gemini i modele Go, więc zmianę sprawdzić na każdym z nich, nie tylko na Claude.
30. **Szacunki dla 5.6.** Opus 5.6 i Sonnet 5.6 używają domyślnej rezerwacji Anthropic (5 / 1). Porównać z licznikami
    po pierwszych próbach i w razie potrzeby dodać `[budget.model_reservation]`.
