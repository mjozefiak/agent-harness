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
