Schaltfläche für eine Aktion; der Text sagt genau, was passiert.

**Varianten** (`class="g-btn g-btn--…"`):

- `--primary`: die eine Hauptaktion eines Bereichs, Füllung `brand-strong`, Text `on-brand`. Höchstens eine je Panel.
- `--secondary`: weitere Aktionen, Text `brand-text`, Rahmen `line-strong`.
- `--ghost`: Abbrechen, Schließen, Aktionen in Tabellenzeilen.
- `--danger`: Löschen und Entfernen; immer mit Rückfrage oder Rückgängig.
- `--sm`: 32 px hoch, in Tabellen und Kopfzeilen von Panels.

**Der Nutzer liefert:** `<button>` (oder `<a>` für Navigation) und den Text als Verb im Infinitiv: „Import starten“, „Jetzt aktualisieren“, nicht „OK“ oder „Absenden“. Während einer Aktion `disabled` und Text in der Verlaufsform („Läuft …“).

**Nicht:** zwei Primär-Buttons nebeneinander; Icons ohne Text; Pfeile hinter dem Text.
