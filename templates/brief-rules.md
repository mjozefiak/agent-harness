# Zasady wykonania briefu

- Pracuj we wskazanym worktree poza scratchpadem. Nie modyfikuj głównych checkoutów ani nie zapisuj w nich plików roboczych.
- Zatrzymuj wyłącznie własne procesy po PID albo własny terminal po dokładnym adresie. Nie używaj `pkill`, `killall` ani potoku `pgrep | kill`.
- Uruchamiaj innych agentów wyłącznie wtedy, gdy brief wyraźnie na to pozwala.
- Nie wypisuj sekretów. Trzymaj je poza raportem, promptami, logami i stanem.
- W piaskownicy (`AH_SANDBOXED=1`, Codex) `ah done` nie zapisuje stanu, tylko zostawia raport w skrzynce `$AH_STATE_DIR/inbox/<id>/`; orkiestrator wciąga go poleceniem `ah wait`, `ah reap` lub `ah commit`. Raport musi leżeć w katalogu raportów z briefu.
- Zapisz raport w miejscu wskazanym w briefie i zgłoś go przez `"$AH_BIN" done --status completed --report "ścieżka-do-raportu"`. Użyj statusu `blocked` przy blokadzie lub `failed` przy niepowodzeniu. Użyj absolutnej ścieżki z polecenia startowego (również w `AH_BIN`). Launcher przekazuje `AH_ATTEMPT_ID` i `AH_STATE_DIR`. Możesz też wskazać identyfikator próby jako argument `ah done`.
- Rola `research`: czytaj i szukaj, nie zmieniaj repozytorium ani niczego poza raportem. To zasada briefu, a nie ograniczenie piaskownicy: zapis raportu i `ah done` są zawsze dozwolone.
- Codex w worktree (piaskownica `workspace-write` nie pozwala zapisać `.git`) nie wykonuje `git add`, `git commit` ani `git push`. Edytuje pliki, kończy `ah done`, a w raporcie podaje w osobnej linii `Proponowany commit: <komunikat>`. Commit (i opcjonalnie push) wykonuje potem orkiestrator poleceniem `ah commit` poza piaskownicą. Nie próbuj obchodzić piaskownicy ani zmieniać konfiguracji gita.
